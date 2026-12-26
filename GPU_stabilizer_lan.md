# GPU_stabilizer.py: implementation plan for GStreamer 1.22 (now) and 1.24 (after the upgrade)

## Context

video_stabilizer.py (Package A) spends most of its per-frame CPU on the warp (Y 4.5 ms + UV 2.3 ms of CPU per
1080p frame, single thread). Packages B + C move the warp to the GPU, and with zero-copy also the tracker's
downscale. Prototypes on 2026-10-25 (Intel ADL GT2, Mesa 24.1, Ubuntu 23.04, GStreamer 1.22.1, replayed 1080p57
clip) settled the design:

| check | result on 1.22 |
|---|---|
| GPU warp (glshader, inverse affine) vs cv2.warpAffine on the same frame | match (mean abs 0.3/255 RGBA, 1.0/255 incl. colour conversion) |
| per-frame matrix: dict keyed by PTS, set as uniforms in a glshader sink-pad probe | 0 misses in 450 frames at 57 fps |
| zero-copy decoder -> GL (DMABuf import) | **broken**: vaapih265dec gives zero (green) frames, vah265dec / vapostproc give smeared stripes (tiled surface read as linear) |
| NV12 in RAM -> glupload -> warp -> glimagesink | correct, 57 fps, 44-47% CPU vs 28% for the same feed into xvimagesink (no warp) |
| tee: full DMABuf appsink + 960x540 VAMemory appsink, paired by PTS | 0 unpaired in 460 frames (vapostproc to system memory drops PTS; VAMemory keeps it) |
| text via overlaycomposition, Python draw callback returning a cached composition | composited by glimagesink on the GPU, no CPU blend |
| GPU warp cost | ~0.3-0.4 ms GPU, ~2% process CPU |

So there are two input modes sharing one display pipeline:

- **Mode R (RAM upload)**: works on 1.22. The decoder copies NV12 to RAM as today, the CPU tracks on it, and the
  same buffer is uploaded to GL and warped there. Package C only; Package B is pointless here (Y is already in
  RAM, the CPU resize costs 0.2 ms). Expected ~60% process CPU vs 78% (1 OpenCV thread) / 103% (4 threads) for
  video_stabilizer.py; loop ~2.5-3 ms instead of 5.2 ms.
- **Mode Z (zero copy, real B + C)**: needs GStreamer 1.24. Its DMA_DRM caps carry the DRM modifier (tiling), so
  glupload imports the decoder surface correctly. The full frame stays on the GPU; only a 960x540 image and
  6 floats cross to the CPU. Expected ~25-35% process CPU, CPU-side traffic ~1-2 MB/frame instead of
  ~15-18 MB. This matters because the PC is memory-bandwidth bound.

The user is upgrading to Ubuntu 24.04 (stock GStreamer 1.24.2). Part 1 is built and tested now on 1.22 and
stays in the script as the fallback; Part 2 adds Mode Z after the upgrade.

## Decision (2026-10-26)

Mode Z is the target. Mode R is not implemented for now: this PC (i3-1215U, 1.22) still handles stabilization
with video_stabilizer.py, and on a weak CPU Mode R costs ~40 points more than Mode Z. GPU_stabilizer.py is
Mode Z only, requires GStreamer >= 1.24 and exits with a hint to use video_stabilizer.py otherwise. Part 1 below
is kept for reference only.

## Results on GStreamer 1.24 (2026-10-26, tablet home@192.168.1.21)

Test box: Ubuntu 24.04.5, GStreamer 1.24.2, Core m3-8100Y (2 cores / 4 threads, 5 W), Intel UHD 615, iHD 24.1.
Background load during all runs: ffmpeg ~46%, NoMachine, fpv-tablet. Input: replayed 1080p57 HEVC clip
vid2009_1702_60_4inch_waybeam_15mbit.mov through the real udpsrc pipeline.

| check | result |
|---|---|
| `vah265dec`, `vapostproc`, `glupload` list DMA_DRM | yes; the decoder exports `NV12:0x0100000000000002` (Intel Y-tiled). vah265dec has rank primary+1 on 24.04, vaapih265dec rank none |
| zero-copy picture (decoder -> DMA_DRM -> glupload, EGL + GLES2) | correct (uploader DirectDmabufExternal); on 1.22 the same path gave stripes |
| GPU warp vs cv2.warpAffine on the same frame | mean abs 0.35/255, p99 1.5, no offset |
| tee pairing of the full DMABuf frame and the 960x540 VAMemory frame by PTS | 723 of 723 paired |
| small branch `vapostproc ! VAMemory 960x540` keeps the PTS | yes; buffer is 851968 bytes (padded), so use GstVideoMeta offsets and strides, never a fixed stride |

Two fixes the 1.22 design did not need:
- In 1.24 the va decoder outputs DMABuf only when every downstream branch declares GstVideoMeta support. A plain
  appsink does not ("DMABuf caps negotiated without the mandatory support of VideoMeta", not-negotiated). Fix:
  the full-frame appsink gets `emit-signals=true` and a `propose-allocation` handler that calls
  `query.add_allocation_meta(GstVideo.video_meta_api_get_type(), None)` and returns True. Without
  `emit-signals=true` the handler is never called.
- vah265dec needs `h265parse` after rtph265depay (it wants byte-stream).

CPU, prototypes without tracking, 15 s per run, three interleaved rounds:

| path | process CPU | Xorg |
|---|---|---|
| RAM -> xvimagesink, **no warp at all** (today's display path) | 37-48% | 15-19% |
| Mode R: RAM -> glupload -> GPU warp -> glimagesink | 74-85% | 12-14% |
| **Mode Z**: zero-copy -> GPU warp -> glimagesink, + 960x540 tracker copy | **38-41%** | 13% |

The tablet's copy of video_stabilizer.py with stabilization on: **247% CPU, 44 fps, ~15 dropped frames/s**.
Per step (4 OpenCV threads): warp Y 8.6-9.0 ms, warp UV 4.0-4.2 ms, goodFeaturesToTrack 4.2 ms, LK 3.9 ms,
resize 0.6 ms, fit + Kalman 0.5 ms; total ~22 ms against a 17.5 ms frame budget. Mode Z removes the warp and the
resize: expected loop ~9 ms, 57-58 fps, roughly 100% CPU (estimate, to be measured with the real script).

## Shared design (both versions)

New file `GPU_stabilizer.py`, a copy of video_stabilizer.py; video_stabilizer.py stays untouched as the CPU
reference / fallback. Reused as is from video_stabilizer.py: command line, hotkeys (pynput), USER VARS, Kalman,
tracking (GFTT / LK / estimateAffinePartial2D), TAB modes, `PerfCounter` / `i()` stats table, `start_osd`,
`VideoWindow` (Gtk, `set_window_handle`), `InFrame` / `map_flat` / `nv12_views` (ctypes in-place mapping, strides
from GstVideoMeta), the decoded-frame probe.

- **Environment** before `Gst.init`: `os.environ.setdefault('GST_GL_PLATFORM', 'egl')`,
  `setdefault('GST_GL_API', 'gles2')`. The default context here is GL 3.3 core (vertex shader `#version 330 core`),
  which does not link with a `#version 100` fragment shader; GLES2 also runs on Pi / Mali / NVIDIA EGL.
- **Display pipeline** (replaces SINK / xvimagesink / `OutFrames`):
  `appsrc name=src is-live=true format=time do-timestamp=false block=false max-buffers=1 leaky-type=downstream !
  glupload ! glcolorconvert ! video/x-raw(memory:GLMemory),format=RGBA,texture-target=2D ! glshader name=warp !
  overlaycomposition name=ovl ! glimagesink name=vsink sync=false`.
  `do-timestamp=false` keeps the decoder PTS as the matrix key (PyGObject cannot set `Gst.Buffer.pts` without
  gst-python). The RGBA 2D capsfilter is needed, otherwise an external-oes texture reaches the `sampler2D`.
  appsrc caps are copied from the first sample.
- **Shader** (GLSL 100, verified against cv2.warpAffine): uniforms `m00..m12` = `cv2.invertAffineTransform(warpM)`
  (output pixel -> input pixel, OpenCV pixel centres), `w`, `h`, `crop` (pixels). Outside the source or inside the
  crop margin = black. Zoom stays folded into warpM; `blank_margins` becomes `crop`; stab off = identity.
  ```glsl
  #version 100
  #ifdef GL_ES
  #ifdef GL_FRAGMENT_PRECISION_HIGH
  precision highp float;
  #else
  precision mediump float;
  #endif
  #endif
  varying vec2 v_texcoord;
  uniform sampler2D tex;
  uniform float m00, m01, m02, m10, m11, m12;
  uniform float w, h, crop;
  void main () {
    vec2 p = v_texcoord * vec2(w, h) - 0.5;
    vec2 s = vec2(m00 * p.x + m01 * p.y + m02, m10 * p.x + m11 * p.y + m12);
    vec2 t = (s + 0.5) / vec2(w, h);
    if (t.x < 0.0 || t.x > 1.0 || t.y < 0.0 || t.y > 1.0 ||
        p.x < crop || p.x > w - 1.0 - crop || p.y < crop || p.y > h - 1.0 - crop)
      gl_FragColor = vec4(0.0, 0.0, 0.0, 1.0);
    else
      gl_FragColor = texture2D(tex, t);
  }
  ```
- **Matrix handoff**: the processing loop builds the uniform structure with
  `Gst.Structure.new_from_string('uniforms, m00=(float)..., ...')` (glshader ignores double uniforms; a Python
  float becomes a double and the output turns black), stores it in a dict under the buffer PTS, then pushes the
  buffer. A BUFFER probe on the glshader sink pad pops the entry and sets `uniforms`. Entries older than 1 s are
  pruned; a miss keeps the previous matrix and is counted in the stats table.
- **Text**: the Cairo text cache renders BGRA premultiplied patches (the Y/UV conversion goes away). The loop
  rebuilds a `GstVideo.VideoOverlayComposition` (one `VideoOverlayRectangle.new_raw` per text item) only when a
  string changes, about once per second, and swaps a module variable. The overlaycomposition `draw` callback
  returns it. Without pycairo: cv2.putText on a BGRA numpy strip, same path.
- **Debug drawing** (showrectROI, showTrackingPoints): a 960x540 BGRA overlay rectangle scaled up by the GPU,
  rebuilt per frame only while enabled; coordinates as today.
- **Stats**: displayed-frame probe moves to the glimagesink sink pad; the per-step table loses warp Y / warp UV /
  copied and gains "uniforms" and the probe miss count.
- **Startup failure**: if the GL pipeline does not reach PLAYING (no EGL / GLES2), print a hint to use
  video_stabilizer.py and exit.

## GPU_stabilizer.py results (2026-10-26, tablet, same replay, stabilization on)

Implemented as Mode Z only. 15 s per run, three interleaved rounds, background load as above:

| | process CPU | system CPU (of 400%) | loop | fps | dropped per 10 s |
|---|---|---|---|---|---|
| video_stabilizer.py (tablet copy) | 245-279% | ~350% | 23-27 ms | 36-44 | 147-231 |
| GPU_stabilizer.py, 2 OpenCV threads | 97-115% | 156-189% | 13.4-15.6 ms | 58-59 | 0-5 |
| GPU_stabilizer.py, 4 OpenCV threads (default) | 120-126% | 187-195% | 12.2-12.7 ms | 58-59 | 0-7 |

Round 1 is left out of the table: the GPU runs right after the first video_stabilizer.py run dropped frames
(53-54 fps, loop 12.7-18 ms) with the whole system at 264-304%, probably the 5 W chip still hot from the
previous run (not verified). 4 threads is the default for the headroom under load.

Loop per frame, mode A: wait for the tracker frame, map it 3.0-3.3 ms (2.85 ms wall but only 0.9 ms CPU: mostly
waiting for the vapostproc GPU job), ROI copy 0.4, goodFeaturesToTrack 3.7-4.0, LK 3.9, fit + Kalman 0.4-0.5,
uniforms 0.1, text 0.1 ms. Zero unpaired frames and zero uniform misses in all runs.

Verified on screen (ffmpeg x11grab screenshots): stabilized picture with black borders, B cropping, text overlay
(colours, outline, ON/OFF, lag display), ROI rectangle and tracking points.

TAB (mode B, downSample 1): the first full-size tracker frame after the switch cannot be mapped
("failed to map memory to copy", new vapostproc buffer pool), later ones can; the loop keeps the previous
correction for such a frame and counts it ("map failures" in the console). Mode B costs goodFeaturesToTrack
14-15 ms on this CPU (full-res ROI, serial), so the tablet runs mode B at 45-52 fps with drops; mode A 57-59.

Found on the way:
- `vapostproc` to system memory crashes GStreamer 1.24.2 (GLib tries to allocate ~100 TB), so the tracker frame
  stays in VA memory. GRAY8 output does not negotiate.
- At downSample 1 vapostproc does not pass the decoder's surface through (DMABuf in, VA memory out), so
  `disable-passthrough` is not needed; full-size tracker frames map fine apart from the first one after TAB.
- Not yet tested: the live stream with msposd + recorder (OSD stacking over glimagesink, latency vs
  video_stabilizer.py), and this PC after its upgrade to 24.04.

## Part 1: GStreamer 1.22, Mode R (not implemented, see Decision; kept for reference)

1. Copy the prototypes from the session scratchpad into the repo (`gpu_proto/proto_gpu.py`, `proto_sys.py`,
   `proto_ovl.py`) before the upgrade wipes /tmp; they are the regression checks for Part 2.
2. Create GPU_stabilizer.py from video_stabilizer.py with the environment defaults and the display pipeline,
   shader, probe, overlay and stats from the shared design.
3. Input: SRC unchanged (`vaapih265dec ! leaky queue ! video/x-raw,format=NV12 ! appsink`).
4. Processing loop per frame: pull sample, map in place (`InFrame`), Y resize 0.5, track, Kalman, build and store
   the uniforms, release the mapping, push `sample.get_buffer()` to the appsrc. Remove `out.acquire()`, both
   `warpAffine` calls, the stab-off `copyto` and `blank_margins`. The decoder buffer stays held by the display
   (1 queued + 1 in GL); the prototype showed that this does not starve the decoder at 57 fps.
5. Remove dead code: `OutFrames`, NV12 text blending (`_text_patch` Y/UV part, `drawtext` plane blend),
   `blank_margins`, SINK.
6. Add `gpuMode = "ram"` in USER VARS (only value on 1.22) so Part 2 slots in.
7. Measure and record in GPU_plan.md (the repo copy of this plan): three interleaved replay runs against
   video_stabilizer.py, then the live stream with msposd + recorder. These are also the 1.22 baseline for
   Part 2.

Size: ~120 lines removed, ~150-180 added.

## Part 2: GStreamer 1.24, Mode Z (after the upgrade to Ubuntu 24.04)

Before upgrading: note the custom builds that may need rebuilding (msposd, QOpenHD on Qt 5.15, wfb-ng, the
custom Mesa 24.1; 24.04 ships Mesa 24.0).

Verify first (~1 hour, stop if a step fails; Mode R keeps working either way):
1. `gst-inspect-1.0 --version` = 1.24.2; `gst-inspect-1.0 vah265dec glupload` list `DMA_DRM` in their caps.
2. Snapshot test with filesrc: `vah265dec ! video/x-raw(memory:DMABuf),format=DMA_DRM ! glupload ! glcolorconvert
   ! RGBA 2D ! gldownload ! jpegenc`. The picture must be correct, not stripes.
3. `gpu_proto/proto_gpu.py check` with the SRC caps changed to `format=DMA_DRM`: warp matches cv2.warpAffine on a
   real picture; tee pairing 0 unpaired; the `vapostproc ! VAMemory 960x540` branch keeps PTS.
4. `proto_gpu.py run glimagesink 8` vs `proto_sys.py gl glimagesink 8`: CPU and fps, Mode Z vs Mode R on 1.24.
5. Re-run GPU_stabilizer.py in Mode R on 1.24 (stock Mesa) to confirm nothing regressed.

Steps 1-4 done on the tablet, see "Results on GStreamer 1.24". Step 5 does not apply (no Mode R).

Implement:
6. Mode Z SRC: `udpsrc ... rtph265depay ! h265parse ! vah265dec ! video/x-raw(memory:DMABuf),format=DMA_DRM !
   tee name=t`, then `t. ! leaky queue ! appsink name=full emit-signals=true` (never mapped; propose-allocation
   handler adds GstVideoMeta) and `t. ! leaky queue ! vapostproc ! capsfilter name=smallcaps ! appsink name=small`.
   The smallcaps size (`video/x-raw(memory:VAMemory),format=NV12,width=,height=`) is set from the decoder's caps
   event (pad probe) as stream size x downSample, and changed again by TAB.
7. Pairing: pull small, drain `full` until the same PTS shows up, drop older full samples; count unpaired frames
   in the stats.
8. Tracking input: map the small buffer in place; `nv12_views` with the GstVideoMeta strides (stride 1024 for
   960 wide here); no CPU resize. ROI / roi_offset computed for the 960x540 size, points scaled by 2 as today.
9. Display: push the full buffer (same display pipeline, same probe). appsrc caps from the full sample
   (DMA_DRM with drm-format).
10. No `gpuMode` switch (Mode Z only): a GStreamer version check at startup (< 1.24 -> message pointing to
    video_stabilizer.py, exit).
11. TAB mode B (downSample 1): the smallcaps capsfilter is set to full size (renegotiation); the tracking size is
    read from each small sample's caps, so the ROI follows the first frame of the new size.
12. Update GPU_plan.md with the 1.24 results; Mode Z is the default where the self-test passes.

Size: ~100-120 more lines.

## Verification (both parts)

- Replay: `python3 replay_stream.py ~/Video/vid2209_1735_40_shaking.mov` in one terminal,
  `python3 GPU_stabilizer.py msposd` in another, Space = stab on. Three interleaved runs against
  video_stabilizer.py: per-second console table, on-screen fps / dropped, process + Xorg CPU. On 1.24, both
  `gpuMode` ram and zerocopy.
- Visual: colours vs the Xv picture (glcolorconvert matrix / range), black borders, B cropping, zoom, text,
  TAB lag display, ROI / tracking-point drawing.
- Live stream with msposd + recorder: msposd stacking over the glimagesink window, latency vs
  video_stabilizer.py, no growing lag.
- Stop the replay with `pkill -f "^python3 .*replay_stream"` (a plain `pkill -f replay_stream.py` also
  kills the calling shell).
