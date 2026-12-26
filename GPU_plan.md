# GPU stabilizer plan (GPU_stabilizer.py), Packages B + C

Goal: take the warp off the CPU. In video_stabilizer.py (Package A) the warp is the only large serial step
(Y 4.5 ms + UV 2.3 ms of CPU per 1080p frame, 1 thread); tracking (GFTT + LK + fit, ~2.2 ms) stays on the CPU.
video_stabilizer.py stays untouched as the CPU fallback; the new script is a copy with the display path,
warp and text rewritten.

## Prototype findings, 2026-10-25 (this PC: Intel ADL GT2, Mesa 24.1, Ubuntu 23.04, GStreamer 1.22.1)

Run against the replayed 1080p57 clip (replay_stream.py), real udpsrc pipeline:

| check | result |
|---|---|
| GPU warp (glshader, inverse affine) vs cv2.warpAffine on the same frame | match: mean abs 0.3/255 on RGBA, 1.0/255 incl. NV12->RGB conversion, no offset |
| per-frame matrix handoff: dict keyed by PTS, set as uniforms in a probe on the glshader sink pad | 0 misses in 450 frames at 57 fps |
| zero-copy decoder -> GL (DMABuf import) | **broken on 1.22**: vaapih265dec exports all-zero (green) frames, vah265dec / vapostproc frames come out as smeared stripes (tiled surface read as linear; glupload gets DRM-modifier support only in 1.24) |
| NV12 in RAM -> glupload (copy) -> warp -> glimagesink | correct picture, 57 fps |
| text through overlaycomposition ("draw" signal from Python, cached composition) | works, glimagesink composites it on the GPU (meta negotiated, no CPU blend) |
| two appsinks after a tee (full DMABuf + 960x540 small), paired by PTS | 0 unpaired in 460 frames; the small branch must be VAMemory (vapostproc to system memory drops the PTS) |
| GPU warp cost | ~0.3-0.4 ms GPU per pass, ~2% process CPU |

Process CPU at 57 fps, no tracking, same harness (decode, map, Y resize, push):

| display path | CPU |
|---|---|
| none (decode + map only) | 25% |
| appsrc -> xvimagesink, no warp (today's path with stab off) | 28% |
| appsrc -> glupload -> glcolorconvert -> glshader warp -> glimagesink | 44-47% |
| of which: RAM->GL upload +11, colour convert +4, shader + probe +2-5, glimagesink +3 | |

The GL path costs ~17 points more than Xv, but it replaces the CPU warp (~39% at 1 thread, more with the
OpenCV worker threads spinning). Expected whole script with tracking: ~60% vs 78% (1 thread) / 103% (4 threads)
for video_stabilizer.py, loop time ~2.5-3 ms instead of 5.2 ms. Smaller than the zero-copy estimate because on
1.22 the frame still goes GPU -> RAM -> GPU.

GL gotchas found (all needed):
- `GST_GL_PLATFORM=egl`, `GST_GL_API=gles2`: the default context here is GL 3.3 core whose vertex shader is
  `#version 330 core`; a `#version 100` fragment shader does not link with it. GLES2 also makes the same
  shader run on Pi / Mali / NVIDIA EGL.
- glshader ignores double uniforms (a Python float): build the GstStructure from a string with `(float)` types.
  Without that the output is black.
- a capsfilter `video/x-raw(memory:GLMemory),format=RGBA,texture-target=2D` before glshader, otherwise an
  external-oes texture reaches the `sampler2D`.
- appsrc `do-timestamp=false` so the decoder PTS survives as the lookup key (PyGObject cannot set
  `Gst.Buffer.pts` without gst-python).
- vah265dec needs `h265parse` after rtph265depay (it wants byte-stream).

## Two input modes

**Mode R, RAM upload (default; the only one that works on GStreamer 1.22).** Package C without Package B:

```
udpsrc ... vaapih265dec ! leaky queue ! NV12 (RAM) ! appsink          (same SRC as video_stabilizer.py)
   CPU: map in place -> Y resize 0.5 -> GFTT / LK / fit / Kalman -> warpM
   same GstBuffer -> appsrc ! glupload ! glcolorconvert ! RGBA 2D ! glshader name=warp
                            ! overlaycomposition name=ovl ! glimagesink name=vsink sync=false
```

Package B is not used in this mode: the Y plane is already in RAM and the CPU resize costs 0.2 ms.

**Mode Z, zero copy (Packages B + C as originally meant).** Needs a glupload that imports tiled DMABufs
(GStreamer >= 1.24, e.g. Ubuntu 24.04 ships 1.24.2) or a platform whose decoder exports linear buffers.

```
udpsrc ... rtph265depay ! h265parse ! vah265dec ! video/x-raw(memory:DMABuf),format=NV12 ! tee name=t
  t. ! leaky queue ! appsink name=full    (not mapped, only passed on)
  t. ! leaky queue ! vapostproc ! video/x-raw(memory:VAMemory),format=NV12,width=960,height=540 ! appsink name=small
   CPU: map small (stride from GstVideoMeta, 1024 here) -> tracking -> warpM
   full buffer with the same PTS -> the same display pipeline as Mode R
```

Expected: ~25-35% process CPU (measured on the broken-picture path: 13% decode + GL, + 6-11% small copy,
+ 13% tracking).

Mode choice: `gpuMode = "auto" | "ram" | "zerocopy"` in USER VARS. "auto" runs a one-off pixel self-test on the
first frame (zerocopy path through GL scaled to 960x540, gldownload once, compared with the small Y plane;
correlation < 0.9 means garbage -> Mode R). The uploader name is not enough: on 1.22 it reports "Dmabuf" while
the picture is wrong.

## Steps

1. Copy video_stabilizer.py to GPU_stabilizer.py. Keep the command line, hotkeys, USER VARS, Kalman,
   tracking, TAB modes, stats table, OSD start, Gtk window, InFrame / in-place mapping.
2. At the top, before `Gst.init`: `os.environ.setdefault('GST_GL_PLATFORM', 'egl')` and
   `setdefault('GST_GL_API', 'gles2')` (setdefault so they can be overridden from the shell).
3. Display pipeline (replaces SINK, xvimagesink and the `OutFrames` ring):
   `appsrc name=src is-live=true format=time do-timestamp=false block=false max-buffers=1 leaky-type=downstream !
   glupload ! glcolorconvert ! video/x-raw(memory:GLMemory),format=RGBA,texture-target=2D ! glshader name=warp !
   overlaycomposition name=ovl ! glimagesink name=vsink sync=false`.
   appsrc caps are copied from the first sample (`appsrc.set_caps(sample.get_caps())`); window handle as now.
4. Shader: GLSL 100 fragment shader, highp when available. Uniforms: inverse affine `m00..m12` (output pixel ->
   input pixel, OpenCV pixel centres), `w`, `h`, `crop` in pixels. Outside the source or inside the crop margin =
   black. Zoom stays folded into warpM as now; `blank_margins` becomes the `crop` uniform. Stab off = identity.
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
5. Matrix handoff: the processing loop builds the uniform GstStructure
   (`Gst.Structure.new_from_string('uniforms, m00=(float)..., ...')` from `cv2.invertAffineTransform(warpM)`) and
   stores it in a dict under the buffer PTS, then pushes the buffer. A BUFFER probe on the glshader sink pad pops
   the entry and sets `uniforms`. Entries older than 1 s are pruned; a miss keeps the previous matrix and is
   counted in the stats table.
6. Processing loop: drop `out.acquire()`, both `warpAffine` calls, the stab-off `copyto`, `blank_margins`.
   Order per frame: pull sample, map, track, Kalman, store uniforms, release the mapping, push
   `sample.get_buffer()`. The decoder buffer is held by the display pipeline (1 queued + 1 in GL); verified that
   this does not starve the decoder pool at 57 fps.
7. Text: the Cairo text cache renders BGRA premultiplied patches (no Y/UV conversion any more). The processing
   loop rebuilds a `GstVideo.VideoOverlayComposition` (one rectangle per text item) only when a string changes,
   about once per second, and swaps a module variable. The overlaycomposition `draw` callback just returns it.
   Without pycairo: cv2.putText on a BGRA numpy strip, same composition path.
8. Debug drawing (showrectROI, showTrackingPoints): drawn into a half-resolution BGRA overlay rectangle
   (960x540, scaled up by the GPU), rebuilt per frame only while enabled. Coordinates as today (unwarped frame).
9. Stats: decoded-frame probe on the appsink as now; displayed-frame probe on the glimagesink sink pad;
   per-step table loses "warp Y / warp UV / copied", gains "uniforms" and the probe miss count.
10. Mode Z: second SRC string, the PTS pairing of the two appsinks (pull small, drain full until the PTS
    matches, drop older), small-buffer mapping with GstVideoMeta strides (`nv12_views` already handles it),
    the startup self-test, `gpuMode` switch. TAB mode B (downSample 1) in Mode Z: switch the small branch caps to
    full size with a capsfilter change (renegotiation, one frame lost), or stay at 0.5 in Mode Z.
11. If the GL pipeline fails to reach PLAYING (no EGL / GLES2), print a hint to use video_stabilizer.py and exit.

## Size

| part | lines |
|---|---|
| removed: OutFrames, NV12 text blending, blank_margins, warp/copy in the loop, SINK | ~120 |
| added Mode R: GL pipeline, shader, uniforms + probe, overlay composition, debug overlay | ~150-180 |
| added Mode Z: second SRC, pairing, self-test, mode switch | ~100-120 |

Mode R first (testable here, end to end), Mode Z after it, behind the self-test.

## Testing

    python3 replay_stream.py ~/Video/vid2209_1735_40_shaking.mov     # terminal 1
    python3 GPU_stabilizer.py msposd                               # terminal 2, Space = stab on

- Compare the per-second console table, on-screen FPS and dropped count, and process / Xorg CPU with
  video_stabilizer.py under the same load (three interleaved runs as before), on the replay and on the live
  stream with msposd + recorder.
- Visual: colours vs the Xv picture (glcolorconvert colour matrix and range), black borders, cropping (B),
  zoom, text, TAB lag display, ROI / tracking-point debug drawing.
- Not yet tried, settle on the first live run: glimagesink inside the Gtk window via set_window_handle with
  EGL (render_direct.py only used xvimagesink), msposd stacking over it, latency vs video_stabilizer.py.
- Mode Z can only be tested with GStreamer >= 1.24 (this PC: 1.22.1 and Ubuntu 23.04 is end of life, no newer
  packages) or on another platform; on 1.22 "auto" must pick Mode R.

## Other platforms (Mode R needs only GLES2 + EGL; the decoder string changes)

| platform | decoder | Mode Z |
|---|---|---|
| Intel / AMD with Mesa | vaapih265dec (R), vah265dec (Z) | GStreamer >= 1.24 |
| NVIDIA proprietary | nvh265dec, can output GLMemory directly | possible without DMABuf, untested |
| Raspberry Pi / Rockchip | v4l2 / mppvideodec DMABuf | depends on the buffer layout, untested |
