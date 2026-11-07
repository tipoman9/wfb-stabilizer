# render_direct.py receive and display pipeline (2026-11)

What changed in the `SRC` pipeline of `render_direct.py`, why, and the measurements behind it.

## Result

```
receive:  udpsrc buffer-size=4000000 ! rtpjitterbuffer latency=50 mode=0 ! rtph265depay !
Xv:       vaapih265dec ! queue max-size-buffers=1 leaky=downstream ! videoconvert ! xvimagesink
GL:       h265parse ! vah265dec ! queue max-size-buffers=1 leaky=downstream ! glimagesink
```

`select_src()` picks the display path at startup:

| GStreamer | Path | Why |
|---|---|---|
| 1.24 or newer, with `h265parse`, `vah265dec`, `glimagesink` | GL zero-copy | the decoded frame goes to GL as a DMABuf and never touches system memory |
| older | Xv | GL import of the DMABuf is broken before 1.24 (see below) |

- `xv` on the command line forces Xv. `gl` forces GL, but is ignored below 1.24 with a warning.
- For GL the script sets `GST_GL_PLATFORM=egl` and `GST_GL_API=gles2` unless already set in the shell. The DMABuf import needs EGL.
- The choice is printed at startup, e.g. `GStreamer 1.24.2: GL zero-copy display (GStreamer 1.24 or newer)`.

The original pipeline is kept commented in the code, as is the intermediate version with `drop-on-latency`.

## Problem 1: delay grew to seconds under load

Original pipeline:
```
udpsrc ! rtpjitterbuffer latency=100 mode=0 ! rtph265depay ! vaapih265dec ! videoconvert ! xvimagesink sync=false
```

One thread behind the jitterbuffer did everything for each frame: depay, decode, download of the decoded frame from
the GPU, the Xv copy, and waiting for Xorg. Under CPU or memory-bandwidth load (msposd, recorder, NoMachine) that
took longer than one frame interval, and nothing in the chain could skip a frame. The excess frames waited in the
jitterbuffer, which has no size limit (`latency` only sets how long it waits for a missing packet). The delay grew
by the frame-rate shortfall every second and never shrank.

Measured on this PC (i3-1215U) with the replayed 1080p57 clip, 60 s with 2 memory hogs: 0.85 s after 5 s, 9.9 s
after 60 s, 47.6 of 57 fps. With 3 hogs: 4.8 s median after 15 s, up to 8.6 s.

**Fix: a 1-frame leaky queue after the decoder.** It splits the work into two threads:

- decoder thread: depay and hand the frame to the GPU (~10 % CPU). It keeps up with 57 fps even under heavy load.
- display thread: download, Xv copy, Xorg. When it is slow, the queue throws away the older decoded frame.

With this, the jitterbuffer is drained as fast as packets arrive and the delay stays flat.

## Problem 2: green frames for 0.3-1.5 s

Green episodes come from lost packets. A missing packet leaves part of a frame undecoded (zeros, which is green in
NV12), and every following frame that references it carries the damage until the next keyframe. The test clips have
a keyframe every 1.2-1.6 s. A single lost packet sometimes only smears instead.

Two separate causes, measured on the 2-core tablet by counting RTP sequence gaps after the jitterbuffer and
detecting green frames at the sink:

| Pipeline | Cause | Lost packets / green frames per 30 s |
|---|---|---|
| original | the default 208 KB socket buffer holds ~110 ms of a 15 Mbit/s stream; the tablet's receiver stalls for 200-420 ms under load, so the kernel drops packets | idle 62 lost, 173 green; 2 hogs 91 lost, 343 green |
| leaky queue + `drop-on-latency=true latency=50` | the jitterbuffer drops packets itself whenever its output stalls for more than 50 ms: at every pipeline start and under load | 28-70 at every start; 2 hogs 11-28 lost; with extra probe load 88-159 lost, 201 green |
| **current**: leaky queue, 4 MB socket buffer, no `drop-on-latency` | none | **0 lost, 0 green** idle, with 2 hogs, and with 2 hogs plus probe load |

**Fix: `buffer-size=4000000` on udpsrc** (needs `net.core.rmem_max >= 4000000`) **and no `drop-on-latency`.**

## Why drop-on-latency is not used here

`drop-on-latency` only bounds the delay when the thread right behind the jitterbuffer, the decoder thread, falls
behind the stream. That is the case in `ejo_wfb_stabilizer.py` and `video_stabilizer.py`: the appsink makes the
decoder download every frame to system memory itself (80 % CPU under load), and there it caps the delay (~55 ms
with 3 memory hogs). In `render_direct.py` the download happens later, in the display thread, so the jitterbuffer
stays empty and `drop-on-latency` only drops packets during short stalls.

Delay with and without it, 45 s runs, median time until the frame is handed to the display:

| Machine / load | without (current) | with | delay over the 45 s |
|---|---|---|---|
| PC, 2 / 3 / 4 hogs | 26 / 40 / 43 ms | 26 / 40 / 42 ms | flat, both |
| tablet GL, 2 hogs | 13 ms | 12 ms | flat, both |
| tablet Xv, 2 hogs | 20 ms | 25 ms | flat, both |
| tablet GL, 3 hogs (38 fps, badly overloaded) | 95 ms | 38 ms | without: swings 45-190 ms, worst 0.4 s, recovers |

If it is ever needed (a much slower CPU, or heavy work added before the leaky queue), use a latency well above the
normal stalls (pipeline start ~70 ms, overload 200-400 ms), e.g. `latency=300`.

## Display path: why every Xv frame goes through system memory

The decoding is done by the GPU, but xvimagesink only accepts frames in system memory. Every frame is therefore
downloaded (`vaGetImage`, 2.7 ms idle, 13 ms with 3 memory hogs on this PC), copied into the Xv image, and uploaded
to the GPU again by Xorg. On these Intel laptops the GPU has no memory of its own, so all of this competes for the
same RAM bandwidth as everything else.

Alternatives tried:

| Option | GStreamer 1.22 (this PC) | GStreamer 1.24 (tablet) |
|---|---|---|
| `vaapisink` | fails: "could not render surface" (iHD driver, X11) | same |
| `vaapih265dec ! glimagesink` | correct picture, but still one `vaGetImage` per frame, plus an RGBA upload; no better than Xv under load, more CPU | still downloads |
| `vah265dec ! glimagesink` | DMABuf without tiling information: garbled (striped) picture with EGL | **true zero-copy**: DMABuf with DRM modifier, no download, correct picture |
| `vaapih265dec ! identity drop-allocation=true ! queue ! xvimagesink` | moves the download into the decoder thread: 50-53 fps instead of 34-38 with 3 hogs, but 2x the latency under heavy load | no gain on 2 cores |

Tablet (Surface Go 2, m3-8100Y, 2 cores), GL zero-copy vs Xv:

| | Xv | GL zero-copy |
|---|---|---|
| idle CPU, script + Xorg | 45.5 + 27.6 % | 40-42 + 22-24 % |
| 1 hog: CPU, delay | 74 + 27 %, 12 ms | 51 + 18 %, 2.2 ms |
| 2 hogs: fps | 50-52 | 56-57 |

The GL delay figure stops when the buffer swap returns, which does not wait for the GPU to finish; the Xv figure
includes waiting for the decode. Frame rates and CPU are comparable.

## How it was measured

- `replay_stream.py` replays a recorded 1080p57 HEVC clip as the live RTP stream on UDP 5600.
- Load: 2-4 processes copying 64 MB arrays in a loop (memory-bandwidth hogs), the kind of load that hurts this
  hardware most.
- The scripts ran unmodified under a wrapper that added GStreamer pad probes (frame counts, RTP sequence gaps,
  green-frame detection) and an LD_PRELOAD library that timestamps the display calls (`XSync` after
  `XvShmPutImage`, `eglSwapBuffers`) and counts `vaGetImage` / `vaDeriveImage` calls. The wrapper scripts were
  scratch tools and are not in the repo.
- Runs of the variants were interleaved; most numbers are from 2 runs of 15-45 s.

## Not tested yet

- msposd and the wfb-ng stats window stacked over the glimagesink window.
- A live wfb-ng stream (all runs used the replay).
