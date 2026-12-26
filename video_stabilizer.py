#!/usr/bin/python3
# NV12 variant of ejo_wfb_stabilizer.py ("Package A", see nv12_plan.md).
# Author: ejowerks (original), TipoMan9 (2024 improvements), NV12 flow 2026.
#
# Frames stay NV12 from the VAAPI decoder to the screen: no BGR conversion, no copy into Python,
# the warp runs on the Y and UV planes and the picture goes to xvimagesink, which uploads NV12
# as a GPU texture. Per-frame memory traffic is about a quarter of the original script.
#
# Usage and hotkeys are the same as ejo_wfb_stabilizer.py:
#   python3 video_stabilizer.py [noosd|qopenhd|msposd]
#   Space/S stabilization on/off, TAB smoothing Fast/Slow, B cropping, Q/Esc quit.

import cv2
import numpy as np
import sys
import os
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

#################### USER VARS ######################################

# 1 = fullscreen Gtk window, 0 = a normal window of the stream size
showFullScreen = 1

# Resolution used for feature tracking (the Y plane is scaled by this factor before the ROI is cut out of it).
# TAB switches between the two modes: A = downSampleFast + light smoothing, B = downSampleSlow + stronger smoothing.
# Performance (1080p, measured 2026-10-10, see nv12_plan.md): the tracking cost is goodFeaturesToTrack + LK and it
# scales with the number of ROI pixels. At 0.5 the resize costs 0.2-0.3 ms and GFTT 1.15 ms (serial); at 1 there is
# no resize but GFTT takes 5.6-5.9 ms, i.e. about 5 ms more per frame (loop 5.2 vs 10.2 ms at 4 OpenCV threads).
# Accuracy (offline against a heavy full-res reference, two 8x-zoom clips): 0.5 and 1 give the same result,
# 0.65 vs 0.63 px and 1.00 vs 0.97 px median error, identical jitter after smoothing. The two scales differ from
# each other by 0.15-0.27 px, less than either one's error. Scaling down loses nothing measurable.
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
# Performance: tracking cost grows linearly with the ROI area (serial, 1080p at downSample 0.5):
#   roiDiv 3.5 ~3.0 ms, 4 ~3.4, 5 ~4.5, 6 ~5.3, 8 ~6.2, 12 ~7.2, full frame ~11 ms (resize + GFTT + LK + fit).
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
# regions, so more threads cost more CPU than they save in frame time. Measured on the i3-1215U (8 threads max),
# 1080p57 replay, stabilization on, whole process: 1 thread 78% CPU / 9.5 ms per frame, 2: 84% / 6.5 ms,
# 4: 103% / 5.2 ms, 8: 126% / 4.2 ms. Only the warps and LK scale with threads; goodFeaturesToTrack does not.
# On a slower CPU with fewer cores 2 is probably the better value. OPENCV_FOR_THREADS_NUM is ignored by this build.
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
# Same receive settings as ejo_wfb_stabilizer.py (drop, don't queue, when the PC can't keep up), but the
# decoder output stays NV12: no videoconvert, the appsink hands the decoder's buffer to the processing loop.
# drop-on-latency is needed here: the appsink makes vaapih265dec download every frame to system memory in its own
# thread (80% CPU under load), so under load the decoder thread itself falls behind and the backlog builds in the
# jitterbuffer. drop-on-latency caps it at `latency` (measured: frames reach the appsink ~55 ms late with 3 memory
# hogs, steady). The cost is that every dropped packet turns the picture green until the next keyframe (0.3-1.5 s).
# render_direct.py does not need it (its decoder thread is light); see the comment at its SRC_RX.
SRC = (
    'udpsrc port=5600 buffer-size=4000000 caps="application/x-rtp, payload=97, media=(string)video, '
    'clock-rate=(int)90000, encoding-name=(string)H265" ! '
    'rtpjitterbuffer latency=50 mode=0 drop-on-latency=true ! '
    'rtph265depay ! vaapih265dec ! queue max-size-buffers=1 max-size-bytes=0 max-size-time=0 leaky=downstream ! '
    'video/x-raw,format=NV12 ! appsink name=sink sync=false drop=true max-buffers=1'
)
# Display: NV12 straight into Xv (GPU does the colour conversion and scaling). The appsrc is leaky with one
# buffer so a slow display can never back the processing loop up.
SINK = (
    'appsrc name=src is-live=true format=time do-timestamp=true block=false max-buffers=1 leaky-type=downstream ! '
    'xvimagesink name=vsink sync=false'
)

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

# display debug info in console (unchanged from the original)
def i(str, step=0):
    global lastticks, currentstep, procstart, perfs, dropped_frames_screen, dropped_frames, stab_load_screen, stab_load_screen2, fps, DisplayFPS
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
                print(f"FPS:{perfs[1].count:.1f}|{DisplayFPS:.1f} dropped:{dropped_frames}")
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
# python3-gst-1.0 (gst-python) is not installed, so Gst.Buffer.map() returns a bytes COPY.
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
GST_MAP_READ, GST_MAP_WRITE = 1, 2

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
print("GstBuffer access:", "in place (zero copy)" if ZERO_COPY else "COPY (install python3-gst-1.0 or check ctypes mapping)")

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
    """The decoder's NV12 buffer, mapped for reading. Call release() before touching the next frame."""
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

class OutFrames:
    """A small ring of NV12 output buffers. The warp writes straight into the mapped buffer, which is then
    pushed to the appsrc without a copy. A buffer still held by the display is skipped (map for writing fails)."""
    def __init__(self, w, h, n=4):
        self.w, self.h = w, h
        self.size = w * h * 3 // 2
        self.bufs = [Gst.Buffer.new_allocate(None, self.size, None) for _ in range(n)]
        self.idx = 0
        self.cur = None
        self.mi = None
        self.copy_arr = None

    def acquire(self):
        """Returns (Y, UV) writable views."""
        if ZERO_COPY:
            for _ in range(len(self.bufs) + 1):
                buf = self.bufs[self.idx]
                self.idx = (self.idx + 1) % len(self.bufs)
                r = map_flat(buf, GST_MAP_WRITE)
                if r is not None:
                    self.cur, (self.mi, flat) = buf, r
                    return nv12_views(flat, self.w, self.h)
                # still referenced by the appsrc queue or the sink: replace it
                self.bufs[(self.idx - 1) % len(self.bufs)] = Gst.Buffer.new_allocate(None, self.size, None)
            raise RuntimeError("no writable output buffer")
        if self.copy_arr is None:
            self.copy_arr = np.empty(self.size, np.uint8)
        return nv12_views(self.copy_arr, self.w, self.h)

    def finish(self):
        """Unmap and return the GstBuffer to push."""
        if ZERO_COPY:
            unmap(self.cur, self.mi)
            buf, self.cur, self.mi = self.cur, None, None
            return buf
        return Gst.Buffer.new_wrapped(self.copy_arr.tobytes())

######################## Text on NV12 ###############################
# Text is rendered once with Cairo (DejaVu Sans Mono, 3px black outline) and cached as premultiplied
# Y and UV patches, so each frame only blends a small patch on the two planes.
try:
    import cairo
except ImportError:
    cairo = None
text_cache = {}

def _text_patch(str, font_color, outline_color=(0, 0, 0)):
    size = 16
    measure = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1))
    measure.select_font_face("DejaVu Sans Mono"); measure.set_font_size(size)
    w = (int(measure.text_extents(str).x_advance) + 9) & ~1
    h = (int(size * 1.5) + 1) & ~1
    base = int(size * 1.1)
    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h); cr = cairo.Context(surf)
    cr.select_font_face("DejaVu Sans Mono"); cr.set_font_size(size)
    cr.set_line_join(cairo.LINE_JOIN_ROUND)
    cr.move_to(3, base); cr.text_path(str)
    cr.set_source_rgba(outline_color[2] / 255, outline_color[1] / 255, outline_color[0] / 255, 0.9)
    cr.set_line_width(3); cr.stroke_preserve()
    cr.set_source_rgb(font_color[2] / 255, font_color[1] / 255, font_color[0] / 255); cr.fill()
    surf.flush()
    bgra = np.ndarray((h, surf.get_stride() // 4, 4), np.uint8, surf.get_data())[:, :w].astype(np.float32)
    B, G, R, A = bgra[:, :, 0], bgra[:, :, 1], bgra[:, :, 2], bgra[:, :, 3]  # premultiplied by A
    a = A / 255
    # limited-range BT.601, premultiplied: the offsets (16, 128) are scaled by alpha too
    y_pre = a * 16 + (0.2568 * R + 0.5041 * G + 0.0979 * B)
    u_pre = a * 128 + (-0.1482 * R - 0.2910 * G + 0.4392 * B)
    v_pre = a * 128 + (0.4392 * R - 0.3678 * G - 0.0714 * B)
    inv_a = 1 - a
    uv_pre = cv2.resize(np.dstack([u_pre, v_pre]), (w // 2, h // 2), interpolation=cv2.INTER_AREA)
    inv_a_uv = cv2.resize(inv_a, (w // 2, h // 2), interpolation=cv2.INTER_AREA)[:, :, None]
    return y_pre, inv_a[:, :, None][:, :, 0], uv_pre, inv_a_uv, base

def drawtext(Y, UV, str, x, y, font_color=(0, 222, 64)):
    if cairo is None:
        cv2.putText(Y, str, (x, y), cv2.FONT_HERSHEY_PLAIN, 1.2, 16, 2, cv2.LINE_AA)
        cv2.putText(Y, str, (x, y), cv2.FONT_HERSHEY_PLAIN, 1.2, 235, 1, cv2.LINE_AA)
        return
    key = (str, font_color)
    if key not in text_cache:
        if len(text_cache) > 300:  # FPS and lag values keep changing
            text_cache.clear()
        text_cache[key] = _text_patch(str, font_color)
    y_pre, inv_a, uv_pre, inv_a_uv, base = text_cache[key]
    ph, pw = y_pre.shape
    top, left = (y - base) & ~1, (x - 3) & ~1       # even, so the UV patch lines up
    ct, cl = max(0, -top), max(0, -left)            # clip at the frame edges
    roi = Y[top + ct:top + ph, left + cl:left + pw]
    h, w = roi.shape
    if h <= 0 or w <= 0:
        return
    roi[:] = roi * inv_a[ct:ct + h, cl:cl + w] + y_pre[ct:ct + h, cl:cl + w]
    roi = UV[(top + ct) // 2:(top + ph) // 2, (left + cl) // 2:(left + pw) // 2]
    h2, w2 = roi.shape[:2]
    roi[:] = roi * inv_a_uv[ct // 2:ct // 2 + h2, cl // 2:cl // 2 + w2] + uv_pre[ct // 2:ct // 2 + h2, cl // 2:cl // 2 + w2]

def blank_margins(Y, UV, margin_percent):
    """Same effect as the original crop_and_overlay: a black border of margin_percent, image not moved."""
    mh = int(Y.shape[0] * margin_percent / 100) & ~1
    mw = int(Y.shape[1] * margin_percent / 100) & ~1
    Y[:mh, :] = 0; Y[-mh:, :] = 0; Y[:, :mw] = 0; Y[:, -mw:] = 0
    UV[:mh // 2, :] = 128; UV[-(mh // 2):, :] = 128; UV[:, :mw // 2] = 128; UV[:, -(mw // 2):] = 128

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
appsink = pipeline_in.get_by_name('sink')
pipeline_out = Gst.parse_launch(SINK)
appsrc = pipeline_out.get_by_name('src')
vsink = pipeline_out.get_by_name('vsink')

decoded_frames = 0   # frames the decoder delivered to the appsink (probe), to count the ones we did not process

def _count_decoded(pad, info):
    global decoded_frames
    decoded_frames += 1
    return Gst.PadProbeReturn.OK

def _count_displayed(pad, info):
    global DisplayFPS
    DisplayFPS += 1
    return Gst.PadProbeReturn.OK

appsink.get_static_pad('sink').add_probe(Gst.PadProbeType.BUFFER, _count_decoded)
vsink.get_static_pad('sink').add_probe(Gst.PadProbeType.BUFFER, _count_displayed)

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

def process_loop():
    global AbortNow, count, frames_ttl, dropped_frames, frame_interval, Q, R, downSample
    x = y = a = 0.0
    X_estimate = np.zeros((1, 3), dtype="float")
    P_estimate = np.ones((1, 3), dtype="float")
    K = None
    prevGray = None
    lastRigidTransform = np.array([[1, 0, 0], [0, 1, 0]], dtype="float")
    out = None
    res_w = res_h = 0
    last_loop_time = time.time()
    last_decoded = 0
    print("Waiting for video stream...")

    while not AbortNow:
        i("Frame start", 1)
        startedwaiting4frame = time.time()
        if startedwaiting4frame - last_loop_time < 0.5:  # ignore stream stalls
            frame_interval = 0.95 * frame_interval + 0.05 * (startedwaiting4frame - last_loop_time)
        last_loop_time = startedwaiting4frame

        sample = appsink.try_pull_sample(200 * Gst.MSECOND)
        if sample is None:
            i("No frame grabbed, trying again...")
            continue
        i("Grabbed")   # step 2 = time waited for a frame
        frames_ttl += 1
        # frames the decoder produced since our last pull that the leaky queue / appsink threw away
        dropped_frames += max(0, decoded_frames - last_decoded - 1)
        last_decoded = decoded_frames

        if out is None:
            s = sample.get_caps().get_structure(0)
            res_w_orig, res_h_orig = s.get_value('width'), s.get_value('height')
            roi_offset = np.array([int(res_w_orig / roiDiv), int(res_h_orig / roiDiv)])
            appsrc.set_caps(Gst.Caps.from_string(f"video/x-raw,format=NV12,width={res_w_orig},height={res_h_orig},framerate=0/1"))
            if window.xid is not None:
                vsink.set_window_handle(window.xid)
            pipeline_out.set_state(Gst.State.PLAYING)
            out = OutFrames(res_w_orig, res_h_orig)
            GLib.idle_add(lambda: (window.set_title(f'Stabilized:{res_w_orig}x{res_h_orig}'), False)[1])
            GLib.idle_add(start_osd)
            print(f"Stream {res_w_orig}x{res_h_orig} NV12")

        if ScaleModeRequest != downSample or res_w == 0:
            # Tracking scale changed (TAB) or first frame: new scaled size and ROI. prevGray is dropped, so the
            # next estimate tracks the new frame against itself (zero motion); the filter state is kept.
            downSample = ScaleModeRequest
            res_w = int(res_w_orig * downSample)
            res_h = int(res_h_orig * downSample)
            top_left = [int(res_h / roiDiv), int(res_w / roiDiv)]
            bottom_right = [int(res_h - (res_h / roiDiv)), int(res_w - (res_w / roiDiv))]
            prevGray = None
        frame = InFrame(sample, res_w_orig, res_h_orig)
        i("retrieved")
        Y, UV = frame.Y, frame.UV
        Yo, UVo = out.acquire()

        if enableStabization:
            small = cv2.resize(Y, (res_w, res_h)) if downSample != 1 else Y   # Y plane is the gray image
            i("resize Y")
            currGray = np.ascontiguousarray(small[top_left[0]:bottom_right[0], top_left[1]:bottom_right[1]])
            i("ROI copy")
            if prevGray is None or prevGray.shape != currGray.shape:
                prevGray = currGray

            prevPts = cv2.goodFeaturesToTrack(prevGray, maxCorners=400, qualityLevel=0.01, minDistance=30 * downSample, blockSize=3)
            i("goodFeaturesToTrack")
            m = None
            if prevPts is not None:
                currPts, status, err = cv2.calcOpticalFlowPyrLK(prevGray, currGray, prevPts, None, **lk_params)
                i("calcOpticalFlowPyrLK")
                if downSample != 1:
                    currPts = Scale_Coordinates(currPts, downSample)
                    prevPts = Scale_Coordinates(prevPts, downSample)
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

            # The correction (smoothed - measured cumulative motion) is applied to the CURRENT frame.
            # The original warped the previous frame with (dx + correction), which showed a one frame older picture.
            diff_x = X_estimate[0, 0] - x
            diff_y = X_estimate[0, 1] - y
            diff_a = X_estimate[0, 2] - a
            warpM = np.array([[np.cos(diff_a), -np.sin(diff_a), diff_x],
                              [np.sin(diff_a), np.cos(diff_a), diff_y]], dtype="float")
            if zoomFactor != 1:
                T = cv2.getRotationMatrix2D((res_w_orig / 2, res_h_orig / 2), 0, zoomFactor)
                warpM = T @ np.vstack([warpM, [0, 0, 1]])
            uvM = warpM.copy()
            uvM[:, 2] /= 2            # the UV plane has half the resolution: same rotation, half the translation
            cv2.warpAffine(Y, warpM, (res_w_orig, res_h_orig), dst=Yo, borderValue=0)
            i("warp Y")
            cv2.warpAffine(UV, uvM, (res_w_orig // 2, res_h_orig // 2), dst=UVo, borderValue=(128, 128, 128, 128))
            i("warp UV")

            if showrectROI == 1:
                cv2.rectangle(Yo, (roi_offset[0], roi_offset[1]), (res_w_orig - roi_offset[0], res_h_orig - roi_offset[1]), 211, 1)
            if showTrackingPoints == 1 and prevPts is not None:
                for pT in prevPts:
                    cv2.circle(Yo, (int(pT[0][0]), int(pT[0][1])), 5, 211)
            if cropping_percent > 0:
                blank_margins(Yo, UVo, cropping_percent)
            prevGray = currGray
        else:
            np.copyto(Yo, Y)
            np.copyto(UVo, UV)
            i("copied")
        frame.release()

        PosY = 16
        offsetX = 120
        drawtext(Yo, UVo, "FPS:" + fps, 220 + offsetX, PosY)
        if dropped_frames_screen > 0:
            drawtext(Yo, UVo, f"({dropped_frames_screen})", 286 + offsetX, PosY, (0, 32, 255))
        drawtext(Yo, UVo, f"@{stab_load_screen:.0f}%", 330 + offsetX, PosY)
        drawtext(Yo, UVo, "Stab:" + ("ON" if enableStabization else "OFF"), 400 + offsetX, PosY,
                 (0, 32, 255) if enableStabization else (0, 128, 192))
        if enableStabization and K is not None:
            # Smoothing lag: how long the stabilized view trails a deliberate turn, (1-K)/K frames for this filter.
            lag_ms = (1 - K[0, 0]) / K[0, 0] * frame_interval * 1000
            mode = "A" if processVar == processVarFast else "B"  # A = Fast, B = Slow (TAB), with the tracking scale
            drawtext(Yo, UVo, f"{mode}{downSample:g} +{lag_ms:.0f}ms", 490 + offsetX, PosY)
        i("Frame ready")

        buf = out.finish()
        ret = appsrc.push_buffer(buf)
        if ret != Gst.FlowReturn.OK:
            print(f"push_buffer: {ret}")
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
