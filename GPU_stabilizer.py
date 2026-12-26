#!/usr/bin/python3
# GPU variant of video_stabilizer.py ("Packages B + C", see GPU_stabilizer_lan.md).
# Author: ejowerks (original), TipoMan9 (2024 improvements), NV12 flow and GPU warp 2026.
#
# The decoded frame never leaves the GPU: vah265dec hands a DMABuf to GL (zero copy, needs GStreamer >= 1.24
# for the DMA_DRM caps that carry the tiling), a GLSL shader warps it and glimagesink shows it. The tracker gets
# a scaled-down copy from vapostproc (960x540 at downSample 0.5), and the CPU only sends back the 2x3 matrix.
# Measured on a Core m3-8100Y tablet: video_stabilizer.py 247% CPU / 44 fps; the display path here ~40% CPU.
#
# Usage and hotkeys are the same as video_stabilizer.py:
#   python3 GPU_stabilizer.py [noosd|qopenhd|msposd]
#   Space/S stabilization on/off, TAB smoothing Fast/Slow, B cropping, Q/Esc quit.

import os
# GL through EGL (needed to import DMABufs) and GLES2, so the "#version 100" shader below links on every GPU.
# The default desktop context here is GL 3.3 core, whose vertex shader does not link with a GLSL 100 fragment shader.
os.environ.setdefault('GST_GL_PLATFORM', 'egl')
os.environ.setdefault('GST_GL_API', 'gles2')

import cv2
import numpy as np
import sys
import subprocess
import time
import signal
import threading
import ctypes

import gi
gi.require_version('Gst', '1.0')
gi.require_version('GstApp', '1.0')
gi.require_version('GstVideo', '1.0')
gi.require_version('Gtk', '3.0')
from gi.repository import Gst, GstApp, GstVideo, Gtk, GLib, GdkX11
from pynput import keyboard
from osd_overlay import wfbOSDWindow
from wfb_osd import wfb_srv_osd

Gst.init(None)
if Gst.version() < (1, 24, 0, 0):
    sys.exit(f"{Gst.version_string()}: GPU_stabilizer.py needs 1.24 or newer (DMA_DRM zero-copy). "
             "Use video_stabilizer.py.")

#################### USER VARS ######################################

# 1 = fullscreen Gtk window, 0 = a normal window of the stream size
showFullScreen = 1

# Resolution used for feature tracking: vapostproc scales the frame on the GPU to this factor of the stream size.
# TAB switches between the two modes: A = downSampleFast + light smoothing, B = downSampleSlow + stronger smoothing.
# Accuracy (offline against a heavy full-res reference, two 8x-zoom clips): 0.5 and 1 give the same result,
# 0.65 vs 0.63 px and 1.00 vs 0.97 px median error, identical jitter after smoothing. goodFeaturesToTrack costs
# ~4x more at 1 (scales with the ROI pixels), see nv12_plan.md.
downSampleFast = 0.5
downSampleSlow = 1
downSample = downSampleFast

# Zoom in so you don't see the frame bouncing around. zoomFactor = 1 for no zoom
zoomFactor = 1

# Smoothing: only the ratio processVar/measVar matters. Lower processVar = smoother, but the picture lags deliberate turns more.
# TAB toggles Fast (processVarFast, lower stabilization latency) and Slow (processVarSlow, smoother).
processVarFast = 0.03
processVarSlow = processVarFast / 2
processVar = processVarFast
measVar = 2

# Region of interest: the portion of the frame actually tracked. The ROI spans from 1/roiDiv to 1-1/roiDiv of each
# dimension, so roiDiv 3.5 = 43% of each side = 18% of the area; 6 = 67% of each side = 44% of the area.
# Performance: tracking cost grows linearly with the ROI area (serial, 1080p at downSample 0.5, i3-1215U):
#   roiDiv 3.5 ~3.0 ms, 4 ~3.4, 5 ~4.5, 6 ~5.3, 8 ~6.2, 12 ~7.2, full frame ~11 ms (GFTT + LK + fit).
# Accuracy: a larger ROI only helps when the centre of the picture has nothing stable to track (water, sky, uniform
# ground). Beach clip (water in the centre): roiDiv 3.5 removes 62% of the shake, 6 -> 66%, full frame 67%
# (a perfect estimator: 67%). Zoom clip with texture in the centre: 67% at every size. Above roiDiv 8 nothing improves
# and maxCorners=400 caps the point count. The outer part of the frame also carries the warp border and lens distortion.
roiDiv = 3.5

# set to 1 to show the ROI rectangle
showrectROI = 0
# show tracking points found in frame
showTrackingPoints = 0

# OpenCV worker threads (0 = OpenCV default = all cores). The workers spin-wait between the short parallel
# regions, so more threads cost more CPU than they save in frame time. With the warp on the GPU only LK is
# parallel (goodFeaturesToTrack is not). Core m3-8100Y tablet, 1080p57, stab on: 2 threads 97-115% CPU, loop
# 13.4-15.6 ms; 4 threads 120-126% CPU, loop 12.2-12.7 ms (more headroom under load). OPENCV_FOR_THREADS_NUM is
# ignored by the distro build.
opencvThreads = 4

# raise to stop the program
AbortNow = False
# Switch on/off
enableStabization = False
# Max deflection of the image as a percentage of screen. Prevents screen going away when video suddenly drops.
max_windows_offset = 0.3
# How much to crop and put a black border so that image bouncing is less visible (B key toggles 0/5)
cropping_percent = 0

if opencvThreads > 0:
    cv2.setNumThreads(opencvThreads)

######################## Video Source ###############################
# Same receive settings as video_stabilizer.py (drop, don't queue, when the PC can't keep up). The decoder output
# stays in GPU memory and goes two ways: the full frame as a DMABuf to the display (the appsink never maps it), and
# a copy scaled by vapostproc into VA memory for the tracker. Both carry the decoder's PTS, which pairs them.
# vah265dec wants byte-stream, hence h265parse. vapostproc's output size is set from the stream caps (see below).
SRC = (
    'udpsrc port=5600 buffer-size=4000000 caps="application/x-rtp, payload=97, media=(string)video, '
    'clock-rate=(int)90000, encoding-name=(string)H265" ! '
    'rtpjitterbuffer latency=50 mode=0 drop-on-latency=true ! '
    'rtph265depay ! h265parse ! vah265dec name=dec ! video/x-raw(memory:DMABuf),format=DMA_DRM ! tee name=t '
    't. ! queue max-size-buffers=1 max-size-bytes=0 max-size-time=0 leaky=downstream ! '
    'appsink name=full emit-signals=true sync=false drop=true max-buffers=2 '
    't. ! queue max-size-buffers=1 max-size-bytes=0 max-size-time=0 leaky=downstream ! vapostproc ! '
    'capsfilter name=smallcaps caps="video/x-raw(memory:VAMemory),format=NV12" ! '
    'appsink name=small sync=false drop=true max-buffers=1'
)
# Display: DMABuf -> GL texture (zero copy) -> warp shader -> text overlay -> screen. The appsrc is leaky with one
# buffer so a slow display can never back the processing loop up. do-timestamp=false keeps the decoder PTS,
# the key under which the processing loop leaves the frame's warp matrix for the shader.
SINK = (
    'appsrc name=src is-live=true format=time do-timestamp=false block=false max-buffers=1 leaky-type=downstream ! '
    'glupload ! glcolorconvert ! video/x-raw(memory:GLMemory),format=RGBA,texture-target=2D ! '
    'glshader name=warp ! overlaycomposition name=ovl ! glimagesink name=vsink sync=false'
)

# The warp: each output pixel samples the input at the inverse affine transform (OpenCV pixel centres, so it
# matches cv2.warpAffine: mean abs 0.35/255 on the same frame). Outside the source and inside the crop margins = black.
WARP_SHADER = '''#version 100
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
uniform float w, h, cropx, cropy;
void main () {
  vec2 p = v_texcoord * vec2(w, h) - 0.5;
  vec2 s = vec2(m00 * p.x + m01 * p.y + m02, m10 * p.x + m11 * p.y + m12);
  vec2 t = (s + 0.5) / vec2(w, h);
  if (t.x < 0.0 || t.x > 1.0 || t.y < 0.0 || t.y > 1.0 ||
      p.x < cropx || p.x > w - 1.0 - cropx || p.y < cropy || p.y > h - 1.0 - cropy)
    gl_FragColor = vec4(0.0, 0.0, 0.0, 1.0);
  else
    gl_FragColor = texture2D(tex, t);
}
'''

# OSD app to start and bring to front on top of the video, empty if none.
# Selected from the command line: no argument = no OSD, 'qopenhd', 'msposd'
OSDexecutable = ""
qOpenHDexecutable = '/home/home/qopenhd25/build-QOpenHD-Desktop_Qt_5_15_2_GCC_64bit-Debug/debug/QOpenHD'
qOpenHDdir = '/home/home/qopenhd25/build-QOpenHD-Desktop_Qt_5_15_2_GCC_64bit-Debug/debug/'

MSPOSDexecutable = [
    "/home/home/src/msposd/msposd",
    "--master", "127.0.0.1:14550",
    "--osd",
    "-r", "10",
    "--ahi", "4",
    "--matrix", "11"
]

sed_commands = (
    "sed -i 's/^qopenhd_primary_video_codec=.*/qopenhd_primary_video_codec=0/' /home/home/.config/OpenHD/QOpenHD.conf &&"
    "sed -i 's/^dev_force_show_full_screen=.*/dev_force_show_full_screen=true/' /home/home/.config/OpenHD/QOpenHD.conf &&"
    "sed -i 's/^qopenhd_primary_video_rtp_input_port=.*/qopenhd_primary_video_rtp_input_port=5599/' /home/home/.config/OpenHD/QOpenHD.conf"
)

######################################################################

# Global key hook handler (same keys as the original)
def on_press(key):
    global AbortNow, enableStabization, cropping_percent, processVar, Q, count, ScaleModeRequest
    try:
        if key.char.lower() == 'q':
            AbortNow = True
        if key.char.lower() == 's':
            enableStabization = not enableStabization
            count = 0  # need to reset the filter
        if key.char.lower() == 'b':
            cropping_percent = 5 if cropping_percent == 0 else 0
            print(f"Cropping : {cropping_percent}")
    except AttributeError:
        print(f'Special key {key} pressed')
        if key == keyboard.Key.space:
            count = 0
            enableStabization = not enableStabization
        if key == keyboard.Key.esc:
            AbortNow = True
        if key == keyboard.Key.tab:
            # Switch mode A (Fast smoothing, downSampleFast) <-> B (Slow smoothing, downSampleSlow).
            # The filter keeps its state so the picture does not jump; the loop applies the scale change.
            processVar = processVarSlow if processVar == processVarFast else processVarFast
            Q = np.array([[processVar] * 3])
            ScaleModeRequest = downSampleSlow if processVar == processVarSlow else downSampleFast
            print(f"Stabilization mode {'B' if processVar == processVarSlow else 'A'}: processVar={processVar} downSample={ScaleModeRequest}")

def on_release(key):
    if key == keyboard.Key.esc:
        return False

listener = keyboard.Listener(on_press=on_press, on_release=on_release)
listener.start()

# Statistics record (unchanged from the original)
class PerfCounter:
    def __init__(self, name, value):
        self.name = name
        self.ttl = value
        self.min = value
        self.max = value
        self.avg = value
        self.count = 1
        self.created = time.time()

    def add(self, value):
        self.count += 1
        if value < self.min:
            self.min = value
        if value > self.max:
            self.max = value
        self.ttl += value
        self.avg = self.ttl / self.count

perfs = {}
lastticks = time.time()
dropped_frames = 0
dropped_frames_screen = 0
showdebug = 1
currentstep = 0
fps = ""
procstart = time.time()
stab_load_screen = 0
stab_load_screen2 = 0
DisplayFPS = 0
unpaired_frames = 0   # small frames whose full-size frame was dropped by the leaky queue (per second)
uniform_misses = 0    # frames that reached the shader without their matrix (per second)
map_failures = 0      # tracker frames that could not be mapped (per second)

# display debug info in console (as the original, plus the GPU path counters)
def i(str, step=0):
    global lastticks, currentstep, procstart, perfs, dropped_frames_screen, dropped_frames, stab_load_screen, stab_load_screen2, fps, DisplayFPS
    global unpaired_frames, uniform_misses, map_failures
    TimeTTL = 0
    if showdebug == 1:
        if step == 1:
            if step in perfs and (time.time() - perfs[step].created) > 1:
                print()
                for index, (key, value) in enumerate(perfs.items()):
                    print(f"{key}" + " : " + value.name[:20].ljust(20) + " min:" + f"{value.min*1000:.1f}"
                          + " max:" + f"{value.max*1000:.1f}".ljust(6) + " avg:" + f"{value.avg*1000:.1f}".ljust(6))
                    if key > 2:  # steps after 2 are frame processing
                        TimeTTL += value.avg * 1000
                print("Image processing TTL(ms):" f"{TimeTTL:.1f}".ljust(6))
                print(f"FPS:{perfs[1].count:.1f}|{DisplayFPS:.1f} dropped:{dropped_frames} unpaired:{unpaired_frames} "
                      f"uniform misses:{uniform_misses} map failures:{map_failures}")
                unpaired_frames = uniform_misses = map_failures = 0
                dropped_frames_screen = dropped_frames
                dropped_frames = 0
                fps = f"{DisplayFPS:.0f}"
                if perfs[1].count - DisplayFPS > 0:
                    dropped_frames_screen = dropped_frames_screen + (perfs[1].count - DisplayFPS)
                DisplayFPS = 0
                fps_count = perfs[1].count
                stab_load_screen = round(100 * (fps_count - perfs[2].avg * 1000) / fps_count, 0)
                stab_load_screen2 = 100 * TimeTTL / (1000 / (fps_count + 1))
                if stab_load_screen2 > 100:
                    stab_load_screen2 = 99
                perfs = {}
            currentstep = 1
            procstart = time.time()
        if step == 0:
            currentstep = currentstep + 1
        elapsed = time.time() - lastticks
        lastticks = time.time()
        if currentstep in perfs:
            perfs[currentstep].add(elapsed)
        else:
            perfs[currentstep] = PerfCounter(str, elapsed)

######################## In-place GstBuffer access ###############################
# python3-gst-1.0 (gst-python) may not be installed, then Gst.Buffer.map() returns a bytes COPY.
# gst_buffer_map() called through ctypes maps the memory in place; hash(buf) is the GstBuffer pointer
# in PyGObject. A check at startup falls back to the copying path if that does not hold.
_gst = ctypes.CDLL('libgstreamer-1.0.so.0')

class _GstMapInfo(ctypes.Structure):
    _fields_ = [('memory', ctypes.c_void_p), ('flags', ctypes.c_int), ('data', ctypes.POINTER(ctypes.c_ubyte)),
                ('size', ctypes.c_size_t), ('maxsize', ctypes.c_size_t),
                ('user_data', ctypes.c_void_p * 4), ('_gst_reserved', ctypes.c_void_p * 4)]

_gst.gst_buffer_map.argtypes = [ctypes.c_void_p, ctypes.POINTER(_GstMapInfo), ctypes.c_int]
_gst.gst_buffer_map.restype = ctypes.c_int
_gst.gst_buffer_unmap.argtypes = [ctypes.c_void_p, ctypes.POINTER(_GstMapInfo)]
GST_MAP_READ = 1

def map_flat(buf, flags):
    """Map buf in place. Returns (mapinfo, flat uint8 numpy view) or None if the buffer can't be mapped."""
    mi = _GstMapInfo()
    if not _gst.gst_buffer_map(hash(buf), ctypes.byref(mi), flags):
        return None
    return mi, np.ctypeslib.as_array(mi.data, shape=(mi.size,))

def unmap(buf, mi):
    _gst.gst_buffer_unmap(hash(buf), ctypes.byref(mi))

def _check_zero_copy():
    try:
        pattern = bytes(range(256)) * 8
        b = Gst.Buffer.new_wrapped(pattern)
        r = map_flat(b, GST_MAP_READ)
        if r is None:
            return False
        mi, flat = r
        ok = flat.size == len(pattern) and bytes(flat) == pattern
        unmap(b, mi)
        return ok
    except Exception as e:
        print(f"zero-copy check failed: {e}")
        return False

ZERO_COPY = _check_zero_copy()
print("GstBuffer access:", "in place (zero copy)" if ZERO_COPY else "COPY (check ctypes mapping)")

def nv12_views(flat, w, h, meta=None):
    """Y (h,w) and UV (h/2,w/2,2) views of a flat NV12 buffer, honouring stride/offset from GstVideoMeta if present."""
    if meta is not None and meta.n_planes == 2:
        y = np.ndarray((h, w), np.uint8, buffer=flat, offset=meta.offset[0], strides=(meta.stride[0], 1))
        uv = np.ndarray((h // 2, w // 2, 2), np.uint8, buffer=flat, offset=meta.offset[1], strides=(meta.stride[1], 2, 1))
        return y, uv
    y = flat[:w * h].reshape(h, w)
    uv = flat[w * h:w * h * 3 // 2].reshape(h // 2, w // 2, 2)
    return y, uv

class InFrame:
    """The scaled-down tracker frame (VA memory, padded: strides come from GstVideoMeta), mapped for reading.
    Call release() before touching the next frame."""
    def __init__(self, sample, w, h):
        self.buf = sample.get_buffer()
        self.sample = sample
        self.mi = None
        self.info = None
        meta = GstVideo.buffer_get_video_meta(self.buf)
        if ZERO_COPY:
            r = map_flat(self.buf, GST_MAP_READ)
            if r is None:
                raise RuntimeError("cannot map input buffer")
            self.mi, flat = r
        else:
            ok, self.info = self.buf.map(Gst.MapFlags.READ)
            flat = np.frombuffer(self.info.data, np.uint8)
        self.Y, self.UV = nv12_views(flat, w, h, meta)

    def release(self):
        if self.mi is not None:
            unmap(self.buf, self.mi)
            self.mi = None
        elif self.info is not None:
            self.buf.unmap(self.info)
            self.info = None
        self.Y = self.UV = None
        self.sample = self.buf = None

######################## Warp matrix -> shader ###############################
# glshader only accepts G_TYPE_FLOAT uniforms (a Python float would be a double and the output turns black),
# hence the structure is parsed from a string with (float) types.
def warp_uniforms(warpM, w, h, cropx=0, cropy=0):
    Minv = cv2.invertAffineTransform(warpM)
    vals = (('m00', Minv[0, 0]), ('m01', Minv[0, 1]), ('m02', Minv[0, 2]),
            ('m10', Minv[1, 0]), ('m11', Minv[1, 1]), ('m12', Minv[1, 2]),
            ('w', w), ('h', h), ('cropx', cropx), ('cropy', cropy))
    return Gst.Structure.new_from_string('uniforms, ' + ', '.join(f'{k}=(float){float(v)!r}' for k, v in vals))

IDENTITY = np.array([[1, 0, 0], [0, 1, 0]], dtype="float")
pending_uniforms = {}   # PTS -> uniforms; filled by the processing loop, taken by the probe in front of the shader

######################## Text overlay ###############################
# Text is rendered once with Cairo (DejaVu Sans Mono, 3px black outline) into premultiplied BGRA patches; the
# patches of the current frame go into one GstVideoOverlayComposition, which glimagesink blends on the GPU.
# The composition is rebuilt only when a string changes (about once per second).
try:
    import cairo
except ImportError:
    cairo = None
text_cache = {}
frame_texts = []           # (str, x, y, colour) of the frame being prepared
overlay_key = None
overlay_comp = None        # read by the overlaycomposition draw callback in the display thread

def _text_patch(str, font_color, outline_color=(0, 0, 0)):
    """Returns (BGRA premultiplied GstBuffer, w, h, baseline)."""
    size = 16
    h = (int(size * 1.5) + 1) & ~1
    base = int(size * 1.1)
    if cairo is None:
        w = len(str) * 10 + 8
        img = np.zeros((h, w, 4), np.uint8)
        cv2.putText(img, str, (3, base), cv2.FONT_HERSHEY_PLAIN, 1.2, (0, 0, 0, 255), 3, cv2.LINE_AA)
        cv2.putText(img, str, (3, base), cv2.FONT_HERSHEY_PLAIN, 1.2, (*font_color, 255), 1, cv2.LINE_AA)
        data = img.tobytes()
    else:
        measure = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1))
        measure.select_font_face("DejaVu Sans Mono"); measure.set_font_size(size)
        w = (int(measure.text_extents(str).x_advance) + 9) & ~1
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h); cr = cairo.Context(surf)
        cr.select_font_face("DejaVu Sans Mono"); cr.set_font_size(size)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.move_to(3, base); cr.text_path(str)
        cr.set_source_rgba(outline_color[2] / 255, outline_color[1] / 255, outline_color[0] / 255, 0.9)
        cr.set_line_width(3); cr.stroke_preserve()
        cr.set_source_rgb(font_color[2] / 255, font_color[1] / 255, font_color[0] / 255); cr.fill()
        surf.flush()
        data = bytes(surf.get_data())   # ARGB32 = premultiplied BGRA in memory, stride w*4
    buf = Gst.Buffer.new_wrapped(data)
    GstVideo.buffer_add_video_meta(buf, GstVideo.VideoFrameFlags.NONE, GstVideo.VideoFormat.BGRA, w, h)
    return buf, w, h, base

def drawtext(str, x, y, font_color=(0, 222, 64)):
    frame_texts.append((str, x, y, font_color))

def _rect(buf, x, y, w, h):
    return GstVideo.VideoOverlayRectangle.new_raw(buf, x, y, w, h, GstVideo.VideoOverlayFormatFlags.PREMULTIPLIED_ALPHA)

def update_overlay(debug=None, frame_w=0, frame_h=0):
    """Rebuild the composition from frame_texts when they changed. debug: BGRA image drawn over the whole frame."""
    global overlay_key, overlay_comp
    key = tuple(frame_texts)
    if key == overlay_key and debug is None:
        return
    rects = []
    for str, x, y, color in frame_texts:
        if (str, color) not in text_cache:
            if len(text_cache) > 300:  # FPS and lag values keep changing
                text_cache.clear()
            text_cache[(str, color)] = _text_patch(str, color)
        buf, w, h, base = text_cache[(str, color)]
        rects.append(_rect(buf, x - 3, y - base, w, h))
    if debug is not None:
        buf = Gst.Buffer.new_wrapped(debug.tobytes())
        GstVideo.buffer_add_video_meta(buf, GstVideo.VideoFrameFlags.NONE, GstVideo.VideoFormat.BGRA,
                                       debug.shape[1], debug.shape[0])
        rects.insert(0, _rect(buf, 0, 0, frame_w, frame_h))   # scaled up to the frame by the GPU
    comp = GstVideo.VideoOverlayComposition.new(rects[0]) if rects else None
    for r in rects[1:]:
        comp.add_rectangle(r)
    overlay_comp = comp
    overlay_key = None if debug is not None else key

def _on_draw(ovl, sample):
    return overlay_comp

def bring_to_foreground(process_id):
    try:
        subprocess.run(["wmctrl", "-ia", str(process_id)])
    except Exception as e:
        print(f"Error bringing window to foreground: {e}")

def Scale_Coordinates(showPts, multiplier):
    if multiplier == 1:
        return showPts
    showPts[:, 0, 0] *= 1 / multiplier
    showPts[:, 0, 1] *= 1 / multiplier
    return showPts

######################## Command line / OSD ###############################
process = None
process_id = None
win = None
if len(sys.argv) >= 2 and sys.argv[1].lower() == "noosd":
    win = wfbOSDWindow()  # link stats window
if len(sys.argv) >= 2 and sys.argv[1].lower() == "qopenhd":
    subprocess.run(sed_commands, shell=True)
    OSDexecutable = qOpenHDexecutable
if len(sys.argv) >= 2 and sys.argv[1].lower() == "msposd":
    OSDexecutable = MSPOSDexecutable
    if os.path.exists('/tmp/wfb_server_started'):
        current_dir = os.path.dirname(os.path.abspath(__file__))
        subprocess.Popen(["python3", os.path.join(current_dir, "wfb_osd.py")])
    else:
        win = wfbOSDWindow(14551)

def start_osd():
    """Started from the Gtk main loop once the first frame is on screen (as the original did after frame 1)."""
    global process, process_id
    if process is None and showFullScreen == 1 and OSDexecutable != "":
        process = subprocess.Popen(OSDexecutable)
        process_id = process.pid
        GLib.timeout_add(1000, lambda: (bring_to_foreground(process_id), False)[1])
    return False

######################## Video window ###############################
class VideoWindow(Gtk.Window):
    def __init__(self):
        super().__init__(type=Gtk.WindowType.TOPLEVEL)
        self.set_title("Stabilized")
        self.set_decorated(False)
        self.set_default_size(1280, 720)
        if showFullScreen == 1:
            self.fullscreen()
        self.area = Gtk.DrawingArea()
        self.add(self.area)
        self.xid = None
        self.area.connect('realize', self._realized)
        self.connect('destroy', self._destroyed)

    def _realized(self, widget):
        w = widget.get_window()
        if not w.ensure_native():
            print("Can't create native window needed for GstVideoOverlay!")
            return
        self.xid = w.get_xid()

    def _destroyed(self, *a):
        global AbortNow
        AbortNow = True
        Gtk.main_quit()

window = VideoWindow()
window.show_all()

######################## Pipelines ###############################
pipeline_in = Gst.parse_launch(SRC)
full_sink = pipeline_in.get_by_name('full')
small_sink = pipeline_in.get_by_name('small')
smallcaps = pipeline_in.get_by_name('smallcaps')
pipeline_out = Gst.parse_launch(SINK)
appsrc = pipeline_out.get_by_name('src')
vsink = pipeline_out.get_by_name('vsink')
warp = pipeline_out.get_by_name('warp')
warp.set_property('fragment', WARP_SHADER)
pipeline_out.get_by_name('ovl').connect('draw', _on_draw)

# The va decoder outputs DMABuf only if every branch declares GstVideoMeta support; appsink does not by itself
# (the handler is only called with emit-signals=true).
def _propose_allocation(sink, query):
    query.add_allocation_meta(GstVideo.video_meta_api_get_type(), None)
    return True

full_sink.connect('propose-allocation', _propose_allocation)

stream_w = stream_h = 0

def set_small_size(scale):
    if stream_w == 0:   # stream size not known yet; the decoder caps probe sets it
        return
    smallcaps.set_property('caps', Gst.Caps.from_string(
        f"video/x-raw(memory:VAMemory),format=NV12,width={int(stream_w * scale) & ~1},height={int(stream_h * scale) & ~1}"))

def _on_decoder_caps(pad, info):
    # The stream size is known from the decoder's caps event, before the first frame reaches vapostproc.
    global stream_w, stream_h
    ev = info.get_event()
    if ev.type == Gst.EventType.CAPS:
        s = ev.parse_caps().get_structure(0)
        w, h = s.get_value('width'), s.get_value('height')
        if (w, h) != (stream_w, stream_h):
            stream_w, stream_h = w, h
            set_small_size(downSample)
    return Gst.PadProbeReturn.OK

pipeline_in.get_by_name('dec').get_static_pad('src').add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, _on_decoder_caps)

decoded_frames = 0   # frames the decoder delivered (probe), to count the ones we did not process

def _count_decoded(pad, info):
    global decoded_frames
    decoded_frames += 1
    return Gst.PadProbeReturn.OK

def _count_displayed(pad, info):
    global DisplayFPS
    DisplayFPS += 1
    return Gst.PadProbeReturn.OK

def _apply_uniforms(pad, info):
    # Runs in the display thread just before the shader gets the frame: the frame's own matrix, by PTS.
    global uniform_misses
    u = pending_uniforms.pop(info.get_buffer().pts, None)
    if u is None:
        uniform_misses += 1   # the shader keeps the previous matrix
    else:
        warp.set_property('uniforms', u)
    return Gst.PadProbeReturn.OK

pipeline_in.get_by_name('t').get_static_pad('sink').add_probe(Gst.PadProbeType.BUFFER, _count_decoded)
vsink.get_static_pad('sink').add_probe(Gst.PadProbeType.BUFFER, _count_displayed)
warp.get_static_pad('sink').add_probe(Gst.PadProbeType.BUFFER, _apply_uniforms)

def _on_bus_error(bus, msg):
    err, dbg = msg.parse_error()
    print(f"GStreamer error: {err.message} ({dbg})")

for p in (pipeline_in, pipeline_out):
    bus = p.get_bus()
    bus.add_signal_watch()
    bus.connect('message::error', _on_bus_error)

######################## Processing loop ###############################
lk_params = dict(winSize=(15, 15), maxLevel=3, criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 10, 0.03))
count = 0
ScaleModeRequest = downSample   # set by the TAB handler, applied by the processing loop between frames
Q = np.array([[processVar] * 3])
R = np.array([[measVar] * 3])
frames_ttl = 0
frame_interval = 1 / 60  # smoothed time between processed frames, used to show the smoothing lag in ms

pending_full = {}   # PTS -> full-size sample not yet matched with its tracker frame

def take_full(pts):
    """The full-size sample with this PTS, or None if the leaky queue dropped it. Older ones are discarded."""
    while pts not in pending_full:
        f = full_sink.try_pull_sample(20 * Gst.MSECOND)
        if f is None:
            break
        fpts = f.get_buffer().pts
        pending_full[fpts] = f
        if fpts > pts:
            break
    f = pending_full.pop(pts, None)
    for k in [k for k in pending_full if k < pts]:
        del pending_full[k]
    return f

def process_loop():
    global AbortNow, count, frames_ttl, dropped_frames, frame_interval, Q, R, downSample, unpaired_frames, map_failures
    x = y = a = 0.0
    last_warp = (IDENTITY, 0, 0)
    X_estimate = np.zeros((1, 3), dtype="float")
    P_estimate = np.ones((1, 3), dtype="float")
    K = None
    prevGray = None
    lastRigidTransform = np.array([[1, 0, 0], [0, 1, 0]], dtype="float")
    started = False
    res_w = res_h = 0
    scale = downSample
    last_loop_time = time.time()
    last_decoded = 0
    print("Waiting for video stream...")

    while not AbortNow:
        i("Frame start", 1)
        startedwaiting4frame = time.time()
        if startedwaiting4frame - last_loop_time < 0.5:  # ignore stream stalls
            frame_interval = 0.95 * frame_interval + 0.05 * (startedwaiting4frame - last_loop_time)
        last_loop_time = startedwaiting4frame

        sample = small_sink.try_pull_sample(200 * Gst.MSECOND)
        if sample is None:
            i("No frame grabbed, trying again...")
            continue
        i("Grabbed")   # step 2 = time waited for a frame
        frames_ttl += 1
        # frames the decoder produced since our last pull that the leaky queues / appsinks threw away
        dropped_frames += max(0, decoded_frames - last_decoded - 1)
        last_decoded = decoded_frames
        pts = sample.get_buffer().pts
        full = take_full(pts)
        i("paired")
        if full is None:
            unpaired_frames += 1
            dropped_frames += 1
            continue

        if not started:
            s = full.get_caps().get_structure(0)
            res_w_orig, res_h_orig = s.get_value('width'), s.get_value('height')
            roi_offset = np.array([int(res_w_orig / roiDiv), int(res_h_orig / roiDiv)])
            appsrc.set_caps(full.get_caps())
            if window.xid is not None:
                vsink.set_window_handle(window.xid)
            warp.set_property('uniforms', warp_uniforms(IDENTITY, res_w_orig, res_h_orig))
            if pipeline_out.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
                print("The GL display pipeline does not start (EGL / GLES2 missing?). Use video_stabilizer.py.")
                AbortNow = True
                break
            started = True
            GLib.idle_add(lambda: (window.set_title(f'Stabilized:{res_w_orig}x{res_h_orig}'), False)[1])
            GLib.idle_add(start_osd)
            print(f"Stream {res_w_orig}x{res_h_orig} DMA_DRM zero copy, tracking on {sample.get_caps().get_structure(0).get_value('width')} px wide")

        if ScaleModeRequest != downSample:
            # Tracking scale changed (TAB): vapostproc renegotiates; the size below follows the first new frame.
            downSample = ScaleModeRequest
            set_small_size(downSample)
        s = sample.get_caps().get_structure(0)
        if (s.get_value('width'), s.get_value('height')) != (res_w, res_h):
            # First frame or new tracking size: new ROI. prevGray is dropped, so the next estimate tracks the new
            # frame against itself (zero motion); the filter state is kept.
            res_w, res_h = s.get_value('width'), s.get_value('height')
            scale = res_w / res_w_orig
            top_left = [int(res_h / roiDiv), int(res_w / roiDiv)]
            bottom_right = [int(res_h - (res_h / roiDiv)), int(res_w - (res_w / roiDiv))]
            prevGray = None

        warpM = IDENTITY
        cropx = cropy = 0
        debug = None
        frame = None
        if enableStabization:
            try:
                frame = InFrame(sample, res_w, res_h)
            except RuntimeError:
                # seen on the first full-size frame after TAB (new vapostproc buffer pool): keep the last correction
                map_failures += 1
                prevGray = None
                warpM, cropx, cropy = last_warp
        if frame is not None:
            i("map small")
            # copy of the ROI, so the VA surface can be unmapped right away
            currGray = np.ascontiguousarray(frame.Y[top_left[0]:bottom_right[0], top_left[1]:bottom_right[1]])
            frame.release()
            i("ROI copy")
            if prevGray is None or prevGray.shape != currGray.shape:
                prevGray = currGray

            prevPts = cv2.goodFeaturesToTrack(prevGray, maxCorners=400, qualityLevel=0.01, minDistance=30 * scale, blockSize=3)
            i("goodFeaturesToTrack")
            m = None
            if prevPts is not None:
                currPts, status, err = cv2.calcOpticalFlowPyrLK(prevGray, currGray, prevPts, None, **lk_params)
                i("calcOpticalFlowPyrLK")
                currPts = Scale_Coordinates(currPts, scale)
                prevPts = Scale_Coordinates(prevPts, scale)
                idx = np.where(status == 1)[0]
                prevPts = prevPts[idx] + roi_offset   # ROI points to full-resolution coordinates
                currPts = currPts[idx] + roi_offset
                if prevPts.size and currPts.size:
                    m, inliers = cv2.estimateAffinePartial2D(prevPts, currPts)
            if m is None:
                m = lastRigidTransform
            lastRigidTransform = m
            dx = m[0, 2]
            dy = m[1, 2]
            da = np.arctan2(m[1, 0], m[0, 0])
            x += dx
            y += dy
            a += da

            # Trying to avoid screen going too far away :)
            if abs(dx) > res_w_orig * max_windows_offset or abs(dy) > res_h_orig * max_windows_offset:
                print(f"Out of view : {dx}:{dy}"); x = y = a = 0.0
                X_estimate = np.zeros((1, 3), dtype="float"); P_estimate = np.ones((1, 3), dtype="float")

            Z = np.array([[x, y, a]], dtype="float")
            if count == 0:
                X_estimate = np.zeros((1, 3), dtype="float")
                P_estimate = np.ones((1, 3), dtype="float")
                x = y = a = 0.0; Z[:] = 0
            else:
                P_predict = P_estimate + Q
                K = P_predict / (P_predict + R)
                X_estimate = X_estimate + K * (Z - X_estimate)
                P_estimate = (np.ones((1, 3), dtype="float") - K) * P_predict
            i("estimated")

            # The correction (smoothed - measured cumulative motion) is applied to the current frame.
            diff_x = X_estimate[0, 0] - x
            diff_y = X_estimate[0, 1] - y
            diff_a = X_estimate[0, 2] - a
            warpM = np.array([[np.cos(diff_a), -np.sin(diff_a), diff_x],
                              [np.sin(diff_a), np.cos(diff_a), diff_y]], dtype="float")
            if zoomFactor != 1:
                T = cv2.getRotationMatrix2D((res_w_orig / 2, res_h_orig / 2), 0, zoomFactor)
                warpM = T @ np.vstack([warpM, [0, 0, 1]])
            if cropping_percent > 0:
                # same effect as the original crop_and_overlay: a black border of cropping_percent, image not moved
                cropx = int(res_w_orig * cropping_percent / 100)
                cropy = int(res_h_orig * cropping_percent / 100)

            if showrectROI == 1 or showTrackingPoints == 1:
                # drawn at half resolution, scaled up by the GPU; coordinates of the unwarped frame as before
                debug = np.zeros((res_h_orig // 2, res_w_orig // 2, 4), np.uint8)
                if showrectROI == 1:
                    cv2.rectangle(debug, (roi_offset[0] // 2, roi_offset[1] // 2),
                                  ((res_w_orig - roi_offset[0]) // 2, (res_h_orig - roi_offset[1]) // 2), (211, 211, 211, 255), 1)
                if showTrackingPoints == 1 and prevPts is not None:
                    for pT in prevPts:
                        cv2.circle(debug, (int(pT[0][0]) // 2, int(pT[0][1]) // 2), 3, (211, 211, 211, 255))
            prevGray = currGray
            last_warp = (warpM, cropx, cropy)

        pending_uniforms[pts] = warp_uniforms(warpM, res_w_orig, res_h_orig, cropx, cropy)
        if len(pending_uniforms) > 8:   # frames the display dropped before the shader
            for k in sorted(pending_uniforms)[:-8]:
                pending_uniforms.pop(k, None)
        i("uniforms")

        PosY = 16
        offsetX = 120
        frame_texts.clear()
        drawtext("FPS:" + fps, 220 + offsetX, PosY)
        if dropped_frames_screen > 0:
            drawtext(f"({dropped_frames_screen})", 286 + offsetX, PosY, (0, 32, 255))
        drawtext(f"@{stab_load_screen:.0f}%", 330 + offsetX, PosY)
        drawtext("Stab:" + ("ON" if enableStabization else "OFF"), 400 + offsetX, PosY,
                 (0, 32, 255) if enableStabization else (0, 128, 192))
        if enableStabization and K is not None:
            # Smoothing lag: how long the stabilized view trails a deliberate turn, (1-K)/K frames for this filter.
            lag_ms = (1 - K[0, 0]) / K[0, 0] * frame_interval * 1000
            mode = "A" if processVar == processVarFast else "B"  # A = Fast, B = Slow (TAB), with the tracking scale
            drawtext(f"{mode}{downSample:g} +{lag_ms:.0f}ms", 490 + offsetX, PosY)
        update_overlay(debug, res_w_orig, res_h_orig)
        i("Frame ready")

        ret = appsrc.push_buffer(full.get_buffer())
        if ret != Gst.FlowReturn.OK:
            print(f"push_buffer: {ret}")
        full = sample = None
        i("Cycle completed")
        count += 1

    pipeline_in.set_state(Gst.State.NULL)
    pipeline_out.set_state(Gst.State.NULL)
    GLib.idle_add(Gtk.main_quit)

pipeline_in.set_state(Gst.State.PLAYING)
worker = threading.Thread(target=process_loop, daemon=True)
worker.start()
try:
    Gtk.main()
except KeyboardInterrupt:
    pass
AbortNow = True
worker.join(timeout=2)
pipeline_in.set_state(Gst.State.NULL)
pipeline_out.set_state(Gst.State.NULL)

if process is not None:
    process.terminate()
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        subprocess.run(['sudo', 'killall -9 qOpenHD'])
        os.killpg(process.pid, signal.SIGKILL)
else:
    print("No OSD process to close!")
print("End.")
