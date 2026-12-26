# NV12 stabilizer plan (video_stabilizer.py)

Goal: keep 1080p at 57-60 fps on slower CPUs. The machine is memory-bandwidth bound, not
compute bound (memory-bandwidth hog +75% on frame time, pure CPU hog +7%), so the plan cuts
the bytes moved per frame rather than the arithmetic. ejo_wfb_stabilizer.py stays untouched as
the working reference; the new script is a copy with the capture, warp, text and display rewritten.

## Where the ~70 MB/frame goes today (1080p, read+write through RAM)

| Pass | MB |
|---|---|
| decoder download NV12 | 3 |
| videoconvert NV12 -> BGR | 9 |
| retrieve() copy into Python | 12 |
| resize BGR for the estimator | 7.5 |
| warpAffine BGR | 12 |
| imshow: Qt convert, X upload, Xorg composite | ~25-30 |

Target after this change: ~15-18 MB/frame (decoder download 3, Y resize 2.5, Y+UV warp 6, Xv upload 3).

## Steps

1. New file `video_stabilizer.py`, same command line, hotkeys, stats table and OSD handling
   as the original. The Kalman filter, feature tracking and tuning variables are copied as they are.
2. Capture: a GStreamer appsink (PyGObject) instead of cv2.VideoCapture. Same udpsrc / jitterbuffer /
   leaky-queue settings; the decoder outputs NV12 and there is no videoconvert. Buffers are mapped in
   place (ctypes call to gst_buffer_map, since python3-gst-1.0 is not installed) so nothing is copied
   into Python. Falls back to a copy if the in-place mapping check fails at startup.
3. Estimator input: the Y plane is the gray image (no cvtColor); the 0.5 downscale runs on 2 MB
   instead of 6 MB. ROI, goodFeaturesToTrack, LK, estimateAffinePartial2D unchanged.
4. Warp: Y and UV planes warped separately with the same matrix, translation and pivot halved for UV,
   UV border value 128 so the edges stay grey, not green. Measured 2.2 ms vs 4.6 ms for BGR.
   The warp is applied to the CURRENT frame with the smoothing correction (X_est - Z) instead of the
   previous frame with (dx + correction): same picture, one frame (~17 ms) less latency.
   Zoom and the B-key cropping are folded into the planes (cropping = blanking the margins).
5. Text: the Cairo text cache produces premultiplied Y and UV patches instead of BGR, blended on
   the two planes. Hershey fallback on the Y plane only if pycairo is missing.
6. Display: appsrc (leaky, 1 buffer, never blocks the processing loop) -> xvimagesink into a Gtk
   fullscreen window (same approach as render_direct.py). The X server's GLAMOR Xv adaptor takes
   NV12 natively. The warp writes straight into the output GstBuffer, so there is no push copy.
7. Stats: decoded-but-not-processed frames are counted by a pad probe on the appsink (replaces the
   grab()-timing skip heuristic; the leaky queue already keeps only the newest frame). Displayed FPS
   comes from a probe on the xvimagesink pad.

## Checks already done on this machine (2026-10-08)

- vaapih265dec -> NV12 appsink negotiates on the real replayed stream: 1920x1080, one packed
  3110400-byte buffer, no padding, no video meta.
- In-place mapping via ctypes works: 0.11 ms/frame vs 0.38 ms for the PyGObject copy.
- xvimagesink shows 1080p60 NV12 directly (Xv adaptor "GLAMOR Textured Video" lists NV12).
- NV12 warp (Y + UV) 2.2 ms vs BGR warp 4.6 ms with rotation in the matrix.

## Testing

    python3 replay_stream.py ~/Video/vid2209_1735_40_shaking.mov     # terminal 1
    python3 video_stabilizer.py msposd                             # terminal 2, Space = stab on

Compare the per-second console table and the on-screen FPS / dropped count with the original
script under the same load (msposd, recorder). Things only a live run settles: the Gtk window vs
msposd stacking, the colours of the text patches, and black (not green) warp borders.

## Later (not in this step)

- Package B: GPU downscale (tee + vaapipostproc) for the estimator copy, saves the Y resize.
- Package C: GPU warp (gltransformation or vaapipostproc crop), removes the remaining full-frame passes.

## Results (2026-10-08, this PC, replayed 1080p57 clip, no OSD, no recorder)

Both scripts hold 57-58 fps unloaded here, so the difference shows in CPU time, not fps:

| | processing loop per frame | script CPU (all threads) | Xorg CPU |
|---|---|---|---|
| ejo_wfb_stabilizer.py | 6.2 ms + display thread (imshow ~9 ms) | 227 % | 19 % |
| video_stabilizer.py | 4.4 ms (gray 0.3, GFTT 1.2, LK 0.5, warp 2.0, text 0.2) | 131 % | 24-26 % |

Script CPU measured over 8 s with stabilization on, three interleaved runs (131 / 227 / 131 %).
The remaining CPU in the new script is the GStreamer threads (decoder download, Xv upload) and
OpenCV's worker threads. Verified visually: colours, black warp borders, text, cropping.
Not yet tested: msposd / qopenhd stacking over the Gtk video window, and a run with the recorder.

## Live FPV stream, 2026-10-08, `msposd` argument, user's normal load (wfb_rx, DVR/audio gstlaunch, ffmpeg recorder, NoMachine)

12 s CPU samples with stabilization on, runs interleaved new / original / new:

| | script CPU | msposd | Xorg | processed fps | dropped |
|---|---|---|---|---|---|
| video_stabilizer.py (run a) | 172 % | 27 % | 44 % | 58-60 | 0 in 16 s |
| ejo_wfb_stabilizer.py | 341 % | 34 % | 43 % | 47-55 | 111 "Skipped frame" in ~30 s |
| video_stabilizer.py (run b) | 179 % | 28 % | 46 % | 58-61 | 1 in 16 s |

Processing loop with stab on: new 7.2 ms (GFTT 1.7, LK 0.9, warp 3.3), original 14.1 ms, both
inflated by the load compared with the unloaded replay runs (4.4 / 6.2 ms).

## Per-step cost, 2026-10-10, replayed 1080p57 clip (vid2209_1735_40_shaking.mov), no OSD, stabilization on

Averages over ~1000 frames from the per-second console tables. "1 thread" is the true CPU cost of each step
(no parallel workers); "8 threads" is the OpenCV default on this PC. Background: NoMachine ~30%, ffmpeg recorder ~6%.

| step | 1 thread, ms | 8 threads, ms |
|---|---|---|
| map input buffer | 0.10 | 0.10 |
| resize Y 0.5 | 0.29 | 0.21 |
| ROI copy | 0.00 | 0.00 |
| goodFeaturesToTrack | 1.15 | 1.08 |
| calcOpticalFlowPyrLK | 0.85 | 0.45 |
| scale points, affine fit, Kalman | 0.20 | 0.20 |
| warp Y | 4.46 | 1.30 |
| warp UV | 2.28 | 0.74 |
| text overlay | 0.17 | 0.12 |
| push to display | 0.02 | 0.00 |
| **loop total** | **9.54** | **4.19** |

Outside the loop, from the per-thread CPU of the process (CPU% / 57.8 fps):
decoder thread (rtpjitterbuffer task: depay, VAAPI decode, surface download) ~2.4 ms/frame (13.7%),
Xv upload in the appsrc thread ~0.7 ms/frame (4.2%), udpsrc + queue ~0.3 ms/frame.
With stabilization off the whole process is 24% CPU.

OpenCV threads vs whole-process CPU (the TBB workers spin-wait between the short parallel regions):

| OpenCV threads | process CPU | loop ms/frame | worker threads busy |
|---|---|---|---|
| 1 | 78% | 9.5 | none |
| 2 | 84% | 6.5 | 1 x 27% |
| 4 | 103% | 5.2 | 3 x 18% |
| 8 (default) | 126% | 4.2 | 7 x 12% |

OPENCV_FOR_THREADS_NUM is ignored by this OpenCV 4.6 build; cv2.setNumThreads() works. The script now has
`opencvThreads` (default 4). The zoom clip (39 fps) gives the same per-step numbers.
The only step that is both large and serial is the warp (6.7 ms of CPU per frame at 1080p); that is what
Package C (GPU warp) would remove. GFTT + LK + fit together cost ~2.2 ms of CPU and do not depend on resolution.

## downSample = 1 (track on the full-resolution Y plane, no resize), 2026-10-10, same clip

| | downSample 0.5 | downSample 1 |
|---|---|---|
| resize Y | 0.21 ms | 0 |
| goodFeaturesToTrack (4 threads / 1 thread) | 1.1 / 1.15 ms | 5.6 / 5.9 ms |
| calcOpticalFlowPyrLK (4 / 1) | 0.5 / 0.85 ms | 0.7 / 1.2 ms |
| loop total, 4 threads | 5.2 ms | 10.2 ms |
| loop total, 1 thread | 9.5 ms | 14.7 ms |
| process CPU, 4 threads | 103% | 138% |
| process CPU, 1 thread | 78% | 110% |

goodFeaturesToTrack is not parallel and scales with ROI pixels (4x). Decision: keep downSample = 0.5
(same tracking accuracy per the offline evaluation, 5 ms less per frame).

## Accuracy: downSample 0.5 vs 1, 2026-10-10, offline on two 8x-zoom clips (1080p, 39 fps, ~580 frames each)

Method (scratchpad accuracy_eval.py): reference motion per frame pair from 3000 corners over the whole
full-res frame, LK 31x31 / 5 levels with a forward-backward check, RANSAC 1 px; the script's exact estimator
(ROI roiDiv 3.5, 400 corners, LK 15x15 / 3 levels, estimateAffinePartial2D) run at both scales on the same
frames; the script's Kalman applied to each; remaining on-screen jitter = RMS of the >2 Hz motion.

| | vid2603_1323_25_8xZoom | | vid0806_1614_27_beach_8xzoom | |
|---|---|---|---|---|
| | downSample 0.5 | downSample 1 | downSample 0.5 | downSample 1 |
| tracked points, median | 231 | 244 | 125 | 137 |
| per-frame error vs reference, median | 0.65 px | 0.63 px | 1.00 px | 0.97 px |
| error p95 | 1.63 px | 1.67 px | 4.74 px | 4.53 px |
| error max | 3.5 px | 3.7 px | 9.8 px | 14.2 px |
| rotation error p95 (px at frame edge) | 0.88 | 0.90 | 2.45 | 2.43 |
| jitter left after smoothing (xy RMS) | 1.57 px | 1.57 px | 4.06 px | 4.09 px |
| shake removed (ideal estimator: 69% / 74%) | 67% | 67% | 62% | 62% |

The two scales disagree with each other by 0.15 px median (zoom clip) and 0.27 px (beach), well below
either one's error against the reference. Error depends on the tracked-point count, not on the scale: on
the beach clip 13% of frames have < 50 points at both scales because the centre ROI is water (error median
2.4 px there vs 0.7 px with > 200 points). Decision stands: downSample 0.5.

Bonus check, beach clip with roiDiv 8 (ROI = 3/4 of the frame instead of 3/7): tracked points 318 / 349,
error median 0.73 / 0.75 px, p95 3.5 / 3.8 px, shake removed 66% / 66% (downSample 0.5 / 1). A larger ROI
helps on low-texture centres where full resolution does not; cost at 0.5 is ~3x the GFTT time (~3.5 ms serial).

## ROI size sweep, 2026-10-10, downSample 0.5, same two clips and reference (scratchpad roi_sweep.py)

ROI spans 1-2/roiDiv of each dimension. Cost = resize + GFTT + LK + fit, single thread, offline.

| roiDiv | ROI area | beach: tracked / err median / p95 / shake removed | zoom: tracked / err median / p95 / removed | cost ms |
|---|---|---|---|---|
| 3.5 (current) | 18% | 125 / 1.00 / 4.74 px / 62% | 231 / 0.65 / 1.63 px / 67% | 3.0-3.9 |
| 4 | 25% | 162 / 0.95 / 4.12 / 63% | 310 / 0.65 / 1.68 / 66% | 3.4-4.4 |
| 5 | 36% | 215 / 0.85 / 3.77 / 65% | 399 / 0.69 / 1.65 / 65% | 4.5-5.6 |
| 6 | 44% | 257 / 0.80 / 3.64 / 66% | 399 / 0.62 / 1.63 / 66% | 5.3-6.3 |
| 8 | 56% | 318 / 0.73 / 3.47 / 66% | 399 / 0.53 / 1.45 / 67% | 6.2-7.0 |
| 12 | 69% | 392 / 0.69 / 3.52 / 67% | 399 / 0.51 / 1.33 / 66% | 7.2-8.0 |
| full frame | 100% | 399 / 0.68 / 3.31 / 67% | 400 / 0.50 / 1.32 / 66% | 11-11.5 |

Recommendation: roiDiv 6. Gets most of the gain on low-texture centres (beach 62% -> 66%, the ceiling is 67%)
for ~+2 ms serial; above 8 nothing improves. maxCorners=400 caps the point count from roiDiv 5 up on
textured scenes.

## TAB modes (2026-10-10)

TAB now switches both the smoothing and the tracking scale: A = processVarFast + downSampleFast (0.5),
B = processVarSlow + downSampleSlow (1). The filter state is kept, the scaled size and ROI are recomputed
between frames and prevGray is dropped (one zero-motion estimate). The overlay shows e.g. "A0.5 +133ms" /
"B1 +197ms". Verified on replay: mode B resize 0, GFTT 5-6.5 ms, 57-58 fps, no drops; back to A GFTT 1.2 ms.
