"""
P280 virtual monitor -> tablet sender (video out, touch in).

Pipeline : DXcam capture -> fit/rotate -> JPEG -> TCP (through adb forward)
Touch in : tablet sends 16-byte TCH1 packets on the same socket -> gestures -> SendInput
"""

import argparse
import ctypes
import hashlib
import hmac
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from fractions import Fraction

import cv2
import dxcam
import numpy as np

try:
    from version import __version__, PROTOCOL_VERSION
except ImportError:                 # running a loose copy of this file
    __version__, PROTOCOL_VERSION = "dev", 2


# --------------------------------------------------
# DPI AWARENESS (must happen before any monitor / metric query)
# --------------------------------------------------
# Without this, GetMonitorInfo / GetSystemMetrics return "virtualized" values on
# scaled displays and the injected mouse position lands in the wrong place.

def enable_dpi_awareness():
    try:
        if ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except (AttributeError, OSError):
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except (AttributeError, OSError):
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except (AttributeError, OSError):
        pass


enable_dpi_awareness()


# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

ADB = "adb"                             # full path to adb.exe, or "adb" = look next to this program, then on PATH
ADB_SERIAL = ""                         # empty = the first USB tablet adb finds; or the serial from `adb devices`
ADB_POLL_SECONDS = 1.5                  # how often to look for the tablet while waiting
ADB_RECONNECT_AFTER = 3.0               # tablet "offline" this long -> ask adb to reconnect it
ADB_RESTART_AFTER = 10.0                # still offline -> restart the adb server
PORT = 27183

# How the PC reaches the tablet:
#   "usb":  through adb and the USB cable (USB debugging must be on in the tablet)
#   "wifi": straight over the network to WIFI_HOST. No adb, no USB debugging. In the app, switch on
#           "Allow connections over Wi-Fi": the waiting screen then shows the tablet's address and PIN.
CONNECTION = "usb"
WIFI_HOST = ""                          # the tablet's IP address, e.g. 192.168.1.23
WIFI_PIN = ""                           # the 6-digit PIN shown on the tablet

# None = auto-detect the P280 virtual monitor by resolution. Override with --device / --output.
DEVICE_IDX = None
OUTPUT_IDX = None

# Frame sent to the tablet (always landscape, matches the tablet screen).
WIDTH = 800
HEIGHT = 480
AUTO_SIZE = False           # True: use the screen size the tablet reports (needs the newer APK;
                            # capped at 1280 wide). False: use WIDTH x HEIGHT above.

# "auto": rotate ccw only when the captured frame is portrait. Also: "ccw", "cw", "none".
ROTATION = "auto"

# "letterbox" keeps proportions (black bars), "stretch" fills the frame.
FIT_MODE = "letterbox"

# Video
FPS = 30                    # capture and send rate
CODEC = "h264"              # "h264" (hardware decoded on the tablet) or "jpeg" (old path)
ENCODER = "auto"            # auto = GPU if one works (NVIDIA / Intel / AMD), else CPU
                            # or force one: libx264 | h264_nvenc | h264_qsv | h264_amf
H264_CRF = 23               # lower = sharper, bigger. 20-26 is a good range
ENCODER_THREADS = 0         # CPU encoder threads. 0 = automatic: half the logical cores, 1-4.
                            # (python sender.py --list-encoders measures what is fastest here)
H264_KEYFRAME_SECONDS = 2   # periodic keyframe (safety net, the tablet can also request one)
H264_MAX_KBPS = 12000       # peak bitrate cap (keeps keyframes from spiking)
JPEG_QUALITY = 50           # only used with --codec jpeg
SEND_BUFFER = 64 * 1024     # small on purpose: a big socket buffer is just extra latency

# Touch behaviour
LONG_PRESS_SECONDS = 0.65       # hold still this long -> right click
DRAG_THRESHOLD_PX = 12          # monitor pixels of travel before a tap becomes a drag
DOUBLE_TAP_SECONDS = 0.45       # two taps this close in time ...
DOUBLE_TAP_SLOP_PX = 24         # ... and this close in space are snapped to one point
SCROLL_PIXELS_PER_NOTCH = 50.0  # two-finger travel per wheel notch
NATURAL_SCROLL = True           # True: content follows the fingers (phone style)

# Which screen to mirror: "device:output:WxH:primary" as written by the tray, or "" = automatic
# (the display that has one of the tablet's resolutions).
SCREEN = ""

# Input
TOUCH_ENABLED = True            # False = view only: touches are received and ignored
INPUT_MODE = "touch"            # "touch": real Windows touch injection (default; pinch, native
                                #          scroll). Falls back to the mouse if Windows refuses it.
                                # "mouse": gestures -> mouse clicks / drags / wheel
FOCUS_ON_TAP = True             # bring the tapped window to the front first, like a real click
CLICK_HOLD_SECONDS = 0.03       # how long a click stays pressed (0-length clicks are dropped by some apps)

# Cursor overlay (DXcam does not capture the mouse pointer)
CURSOR_OVERLAY = True
CURSOR_SCALE = 1.5          # sprite size multiplier; the tablet frame is smaller than the monitor

# Efficiency
DISABLE_POWER_THROTTLING = True # opt out of Windows "efficiency mode" (EcoQoS). A windowless
                                # background process gets pushed onto slow cores, which made
                                # encoding ~5x slower. ON by default.
BOOST = False                   # high process priority. OFF by default: it can delay adb and
                                # the display driver, and the line above does the real work
CAPTURE_MODE = "video"          # "video": DXcam capture thread (default)
                                # "grab":  our own paced loop, lowest CPU, skips unchanged frames
IDLE_KEEPALIVE_SECONDS = 0.25   # grab mode: resend an unchanged screen at least this often
GRAB_TAIL_FRAMES = 4            # grab mode: after a change keep sending this many frames at full
                                # rate. The tablet's decoder holds the newest frame until the next
                                # one arrives, so without a "tail" every change shows up late.
DXCAM_BUFFER_FRAMES = 8         # DXcam's default is 64 frames (~190 MB at 1280x768!)

# Reliability
KEEP_AWAKE = True               # stop Windows sleeping while streaming
CAPTURE_STALL_SECONDS = 5       # restart DXcam if no frame arrives for this long
RX_TIMEOUT_SECONDS = 8.0        # drop the link if the tablet is silent this long

# Adaptive quality: when latency or dropped frames pile up, step the frame rate and
# quality down; when things are calm again, step back up (slowly).
ADAPTIVE = False
ADAPTIVE_LATENCY_MS = 120       # "too slow" above this (raised automatically if this PC / tablet
                                # is slower than that even when everything is calm)
BITRATE_SCALE = 1.0             # internal: the adaptive controller scales the bitrate caps with it

DEBUG_TOUCH = False


# --------------------------------------------------
# TOUCH PACKET PROTOCOL
# --------------------------------------------------

# TCH1 | action:u8 | pointer_id:u8 | reserved:u16 | x:f32 | y:f32   (big-endian, 16 bytes)
TOUCH_PACKET = struct.Struct("!4sBBHff")

TOUCH_HELLO, TOUCH_DOWN, TOUCH_MOVE, TOUCH_UP, TOUCH_CANCEL, TOUCH_KEYFRAME, TOUCH_PING, TOUCH_PONG, \
    TOUCH_STATS = range(9)      # STATS: x = decoder latency ms, y = decode FPS, pointer = dropped
                                # HELLO: x, y = the tablet's screen size in pixels (0 from an old app)
TOUCH_NAMES = {0: "HELLO", 1: "DOWN", 2: "MOVE", 3: "UP", 4: "CANCEL", 5: "KEYFRAME", 6: "PING", 7: "PONG", 8: "STATS"}

# PC -> tablet video packets:  length:u32 | type:u8 | flags:u8 | reserved:u16 | payload
#   CONFIG payload: width:u16 height:u16 sps_len:u16 pps_len:u16 | SPS | PPS  (Annex-B, with start codes)
#   H264   payload: one access unit (Annex-B).  flags bit0 = keyframe
#   JPEG   payload: one JPEG image
VIDEO_HEADER = struct.Struct(">IBBH")
PKT_CONFIG, PKT_H264, PKT_JPEG, PKT_PING, PKT_CONTROL = 1, 2, 3, 4, 5
# PING payload: seq:u32, answered with TOUCH_PONG(x=seq)
# CONTROL payload: code:u8 value:u8.  code 1 = touch input enabled (value 1/0): the tablet shows "view only"
CONTROL_TOUCH = 1
FLAG_KEYFRAME = 1
PKT_AUTH = 6               # Wi-Fi mode: HMAC-SHA256(PIN, challenge), the answer to the tablet's challenge


# --------------------------------------------------
# GEOMETRY: fit + rotate for sending, and the exact inverse for touch
# --------------------------------------------------
# GEOMETRY-BEGIN

def resolve_rotation(src_w, src_h):
    if ROTATION == "auto":
        return "ccw" if src_h > src_w else "none"
    return ROTATION


def fit_to_canvas(img, target_w, target_h):
    h, w = img.shape[:2]

    if (w, h) == (target_w, target_h):
        return img

    if FIT_MODE == "stretch":
        return cv2.resize(img, (target_w, target_h), interpolation=cv2.INTER_LINEAR)

    scale = min(target_w / w, target_h / h)
    new_w = min(target_w, max(1, round(w * scale)))
    new_h = min(target_h, max(1, round(h * scale)))

    resized = cv2.resize(img, (new_w, new_h), interpolation=cv2.INTER_LINEAR)

    top = (target_h - new_h) // 2
    bottom = target_h - new_h - top
    left = (target_w - new_w) // 2
    right = target_w - new_w - left

    return cv2.copyMakeBorder(
        resized, top, bottom, left, right,
        cv2.BORDER_CONSTANT, value=(0, 0, 0)
    )


def prepare_frame(frame):
    """Fit the captured frame and rotate it into a WIDTH x HEIGHT landscape frame.

    When rotating, the source is fitted into a portrait canvas (HEIGHT x WIDTH)
    first and then rotated, so the resize works on the source."""
    src_h, src_w = frame.shape[:2]
    mode = resolve_rotation(src_w, src_h)

    if mode == "none":
        return fit_to_canvas(frame, WIDTH, HEIGHT), mode

    portrait = fit_to_canvas(frame, HEIGHT, WIDTH)
    code = (cv2.ROTATE_90_COUNTERCLOCKWISE if mode == "ccw"
            else cv2.ROTATE_90_CLOCKWISE)
    return cv2.rotate(portrait, code), mode


def tablet_to_source(nx, ny, src_w, src_h):
    """Map a normalized tablet touch (0..1 over the WIDTH x HEIGHT frame) back to a
    normalized position (u, v) on the captured monitor. Undoes rotation AND letterbox.
    Returns None if the touch is on a black bar."""
    mode = resolve_rotation(src_w, src_h)
    fx, fy = nx * WIDTH, ny * HEIGHT

    if mode == "none":
        canvas_w, canvas_h = WIDTH, HEIGHT
        cx, cy = fx, fy
    elif mode == "ccw":
        canvas_w, canvas_h = HEIGHT, WIDTH
        cx, cy = HEIGHT - fy, fx
    else:  # cw
        canvas_w, canvas_h = HEIGHT, WIDTH
        cx, cy = fy, WIDTH - fx

    if FIT_MODE == "letterbox":
        scale = min(canvas_w / src_w, canvas_h / src_h)
        content_w = src_w * scale
        content_h = src_h * scale
        pad_x = (canvas_w - content_w) / 2.0
        pad_y = (canvas_h - content_h) / 2.0
        u = (cx - pad_x) / content_w
        v = (cy - pad_y) / content_h
        tolerance = 0.01
        if not (-tolerance <= u <= 1 + tolerance and -tolerance <= v <= 1 + tolerance):
            return None
    else:
        u = cx / canvas_w
        v = cy / canvas_h

    return min(1.0, max(0.0, u)), min(1.0, max(0.0, v))

# GEOMETRY-END


class FramePreparer:
    """Same result as prepare_frame(), without allocating anything per frame.

    The old path allocated a resized frame, a bordered frame and a rotated
    frame every time (plus a full-size copy for the cursor): well over 100 MB/s
    of allocate-and-free at 30 FPS. Here all buffers are created once.
    The cursor is drawn into the resized picture BEFORE rotation, so it needs
    no rotation maths of its own and can never leave marks on the black bars.
    """

    SLOTS = 4        # rotating output buffers: the stream thread may still hold an older one

    def __init__(self):
        self.key = None

    def _configure(self, src_w, src_h):
        mode = resolve_rotation(src_w, src_h)
        rotating = mode != "none"
        canvas_w, canvas_h = (HEIGHT, WIDTH) if rotating else (WIDTH, HEIGHT)

        if FIT_MODE == "stretch":
            new_w, new_h = canvas_w, canvas_h
        else:
            scale = min(canvas_w / src_w, canvas_h / src_h)
            new_w = min(canvas_w, max(1, round(src_w * scale)))
            new_h = min(canvas_h, max(1, round(src_h * scale)))

        self.mode = mode
        self.rotating = rotating
        self.size = (new_w, new_h)
        self.offset = ((canvas_w - new_w) // 2, (canvas_h - new_h) // 2)
        self.exact = (src_w, src_h) == (canvas_w, canvas_h)
        self.rotate_code = (cv2.ROTATE_90_COUNTERCLOCKWISE if mode == "ccw"
                            else cv2.ROTATE_90_CLOCKWISE)

        slots = 1 if rotating else self.SLOTS
        self.canvases = [np.zeros((canvas_h, canvas_w, 3), np.uint8) for _ in range(slots)]
        self.outputs = ([np.zeros((HEIGHT, WIDTH, 3), np.uint8) for _ in range(self.SLOTS)]
                        if rotating else self.canvases)
        self.index = 0
        self.key = (src_w, src_h, WIDTH, HEIGHT, ROTATION, FIT_MODE)

    def prepare(self, frame, overlay=None, mouse=None):
        """Returns (frame_for_the_tablet, rotation_mode). The returned array is one of a
        few reused buffers, so treat it as read-only and short-lived."""
        src_h, src_w = frame.shape[:2]
        if self.key != (src_w, src_h, WIDTH, HEIGHT, ROTATION, FIT_MODE):
            self._configure(src_w, src_h)

        self.index = (self.index + 1) % self.SLOTS
        canvas = self.canvases[0 if self.rotating else self.index]

        left, top = self.offset
        new_w, new_h = self.size
        region = canvas[top:top + new_h, left:left + new_w]

        if self.exact:
            np.copyto(region, frame)
        else:
            cv2.resize(frame, (new_w, new_h), dst=region, interpolation=cv2.INTER_LINEAR)

        if overlay is not None:
            overlay.draw(region, mouse)

        if self.rotating:
            out = self.outputs[self.index]
            cv2.rotate(canvas, self.rotate_code, dst=out)
            return out, self.mode
        return canvas, self.mode



# --------------------------------------------------
# CONFIG FILE (sender_config.json)
# --------------------------------------------------
# Order of precedence: built-in defaults < config file < command line.
# Normally the tray writes this file. Create one by hand with:
#     python sender.py --fps 30 --crf 22 --write-config
# Location: next to this script; for the packaged program: %APPDATA%\P280Display
# CONFIG-FILE-BEGIN

CONFIG_FIELDS = {
    "adb": ("ADB", str),
    "connection": ("CONNECTION", str),
    "wifi_host": ("WIFI_HOST", str),
    "wifi_pin": ("WIFI_PIN", str),
    "serial": ("ADB_SERIAL", str),
    "port": ("PORT", int),
    "device": ("DEVICE_IDX", int),
    "output": ("OUTPUT_IDX", int),
    "width": ("WIDTH", int),
    "height": ("HEIGHT", int),
    "auto_size": ("AUTO_SIZE", bool),
    "adaptive": ("ADAPTIVE", bool),
    "adaptive_latency_ms": ("ADAPTIVE_LATENCY_MS", int),
    "rotation": ("ROTATION", str),
    "fit_mode": ("FIT_MODE", str),
    "fps": ("FPS", int),
    "codec": ("CODEC", str),
    "encoder": ("ENCODER", str),
    "crf": ("H264_CRF", int),
    "encoder_threads": ("ENCODER_THREADS", int),
    "max_kbps": ("H264_MAX_KBPS", int),
    "keyframe_seconds": ("H264_KEYFRAME_SECONDS", int),
    "jpeg_quality": ("JPEG_QUALITY", int),
    "cursor": ("CURSOR_OVERLAY", bool),
    "cursor_scale": ("CURSOR_SCALE", float),
    "natural_scroll": ("NATURAL_SCROLL", bool),
    "drag_threshold_px": ("DRAG_THRESHOLD_PX", int),
    "long_press_seconds": ("LONG_PRESS_SECONDS", float),
    "scroll_pixels_per_notch": ("SCROLL_PIXELS_PER_NOTCH", float),
    "screen": ("SCREEN", str),
    "touch_enabled": ("TOUCH_ENABLED", bool),
    "input_mode": ("INPUT_MODE", str),
    "focus_on_tap": ("FOCUS_ON_TAP", bool),
    "click_hold_seconds": ("CLICK_HOLD_SECONDS", float),
    "keep_awake": ("KEEP_AWAKE", bool),
    "boost": ("BOOST", bool),
    "disable_power_throttling": ("DISABLE_POWER_THROTTLING", bool),
    "capture_mode": ("CAPTURE_MODE", str),
    "idle_keepalive_seconds": ("IDLE_KEEPALIVE_SECONDS", float),
    "grab_tail_frames": ("GRAB_TAIL_FRAMES", int),
    "dxcam_buffer_frames": ("DXCAM_BUFFER_FRAMES", int),
    "capture_stall_seconds": ("CAPTURE_STALL_SECONDS", float),
    "rx_timeout_seconds": ("RX_TIMEOUT_SECONDS", float),
}


def default_config_path():
    if getattr(sys, "frozen", False):
        base = os.path.join(os.environ.get("APPDATA") or os.path.dirname(sys.executable),
                            "P280Display")
        return os.path.join(base, "sender_config.json")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "sender_config.json")


def _cast(value, caster):
    if value is None:
        return None
    if caster is bool:
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    return caster(value)


def load_config(path):
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)

    unknown = []
    for key, value in data.items():
        if key.startswith("_"):
            continue                              # "_comment" style keys
        field = CONFIG_FIELDS.get(key)
        if field is None:
            unknown.append(key)
            continue
        name, caster = field
        try:
            globals()[name] = _cast(value, caster)
        except (TypeError, ValueError):
            print(f"Config: bad value for '{key}': {value!r} (ignored)")

    if unknown:
        print("Config: ignoring unknown keys:", ", ".join(unknown))


def dump_config():
    return {key: globals()[name] for key, (name, _caster) in CONFIG_FIELDS.items()}

# CONFIG-FILE-END


# --------------------------------------------------
# WINDOWS MOUSE INJECTION
# --------------------------------------------------

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)   # defined once, up here: several sections set argtypes on it

INPUT_MOUSE = 0
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN = 76, 77
SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 78, 79

ULONG_PTR = wintypes.WPARAM


class RECT(ctypes.Structure):
    _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                ("right", wintypes.LONG), ("bottom", wintypes.LONG)]


class MONITORINFOEX(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT), ("rcWork", RECT),
                ("dwFlags", wintypes.DWORD), ("szDevice", wintypes.WCHAR * 32)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", INPUTUNION)]


MONITORENUMPROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL, wintypes.HANDLE, wintypes.HANDLE,
    ctypes.POINTER(RECT), wintypes.LPARAM
)

user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MONITORINFOEX)]
user32.GetMonitorInfoW.restype = wintypes.BOOL
user32.EnumDisplayMonitors.argtypes = [
    wintypes.HANDLE, ctypes.c_void_p, MONITORENUMPROC, wintypes.LPARAM
]
user32.EnumDisplayMonitors.restype = wintypes.BOOL


def find_monitor_by_device_name(device_name):
    """Return (left, top, width, height) of the monitor with this \\\\.\\DISPLAYn name."""
    found = []

    def callback(hmonitor, hdc, rect, data):
        info = MONITORINFOEX()
        info.cbSize = ctypes.sizeof(info)
        if user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
            if info.szDevice.casefold() == device_name.casefold():
                r = info.rcMonitor
                found.append((r.left, r.top, r.right - r.left, r.bottom - r.top))
        return True

    user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(callback), 0)

    if len(found) != 1:
        raise RuntimeError(
            f"Could not uniquely identify Windows monitor '{device_name}'. Found: {found}"
        )
    return found[0]


class WindowsMouse:

    def __init__(self, camera, device_idx, output_idx):
        dxgi_output = getattr(camera, "_output", None)
        if dxgi_output is None:
            raise RuntimeError("Could not access the selected DXcam output.")

        device_name = getattr(dxgi_output, "devicename", None)
        if not device_name:
            desc = getattr(dxgi_output, "desc", None)
            device_name = getattr(desc, "DeviceName", None) if desc is not None else None
        if not device_name:
            raise RuntimeError(
                "DXcam did not expose the selected monitor's Windows device name."
            )

        self.device_name = device_name
        self._camera = camera
        self._layout = None
        self.layout_checked_at = 0.0
        self._last_layout_warning = float("-inf")      # "long ago", whatever the clock reads
        self._last_pointer_warning = float("-inf")
        self._last_target = None
        self.refresh_monitor()

        # Size of the captured frame (decides rotation / letterbox). Starts as the
        # monitor size and is replaced by the real frame size once known.
        self.src_w = self.monitor_width
        self.src_h = self.monitor_height

        print(f"Mouse target: Device {device_idx}, Output {output_idx} -> {device_name} | "
              f"{self.monitor_width}x{self.monitor_height} at "
              f"({self.monitor_left}, {self.monitor_top})")

    def _current_device_name(self):
        """DXcam can re-attach to the output after a display change; ask it again."""
        output = getattr(self._camera, "_output", None)
        name = getattr(output, "devicename", None) if output is not None else None
        return name or self.device_name

    def refresh_monitor(self):
        """Re-read where the tablet's screen is. Returns True if anything changed.
        Raises RuntimeError if Windows no longer has that monitor."""
        name = self._current_device_name()
        rect = find_monitor_by_device_name(name)
        metrics = (user32.GetSystemMetrics(SM_XVIRTUALSCREEN),
                   user32.GetSystemMetrics(SM_YVIRTUALSCREEN),
                   user32.GetSystemMetrics(SM_CXVIRTUALSCREEN),
                   user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))

        changed = self._layout is not None and self._layout != (name, rect, metrics)
        self._layout = (name, rect, metrics)
        self.device_name = name
        (self.monitor_left, self.monitor_top, self.monitor_width, self.monitor_height) = rect
        (self.virtual_left, self.virtual_top, self.virtual_width, self.virtual_height) = metrics
        return changed

    def refresh_if_stale(self, max_age=0.5):
        """Called at the start of every touch. Windows can rearrange monitors at any time
        (display re-enumerated, docking, wake from sleep); a stale layout sends clicks to
        the wrong screen while everything else looks fine."""
        now = time.monotonic()
        if now - self.layout_checked_at < max_age:
            return
        self.layout_checked_at = now

        try:
            if self.refresh_monitor():
                print(f"Display layout changed: {self.device_name} is now "
                      f"{self.monitor_width}x{self.monitor_height} at "
                      f"({self.monitor_left}, {self.monitor_top}). Touch mapping updated.")
        except RuntimeError as error:
            if now - self._last_layout_warning > 10.0:
                self._last_layout_warning = now
                print("Touch: the tablet's display is not part of the Windows desktop right now "
                      f"({error}). Check Windows display settings / the virtual display driver.")

    def check_pointer(self, x, y):
        """After we moved the pointer to (x, y): is it really there? If not, the layout
        probably changed (or something confines the pointer). Re-read it on the next touch."""
        point = POINT()
        if not user32.GetCursorPos(ctypes.byref(point)):
            return True
        if abs(point.x - x) <= 3 and abs(point.y - y) <= 3:
            return True

        self.layout_checked_at = 0.0
        now = time.monotonic()
        if now - self._last_pointer_warning > 5.0:
            self._last_pointer_warning = now
            print(f"Touch: pointer is at ({point.x}, {point.y}) but should be at "
                  f"({x:.0f}, {y:.0f}). Display layout changed or the pointer is confined; "
                  f"re-reading the layout.")
        return False

    def release_buttons(self):
        """A previous run that was killed mid-drag can leave a mouse button 'down'."""
        for flags in (MOUSEEVENTF_LEFTUP, MOUSEEVENTF_RIGHTUP):
            try:
                self._send(0, 0, 0, flags)
            except OSError:
                pass

    def set_source_size(self, width, height):
        self.src_w, self.src_h = width, height

    def map_frame_coordinates(self, nx, ny):
        """Normalized tablet coordinates -> absolute desktop pixel, or None on a black bar."""
        uv = tablet_to_source(nx, ny, self.src_w, self.src_h)
        if uv is None:
            return None
        u, v = uv
        # width-1 / height-1: the last valid pixel, never the neighbouring monitor.
        return (self.monitor_left + u * (self.monitor_width - 1),
                self.monitor_top + v * (self.monitor_height - 1))

    def _send(self, dx, dy, data, flags):
        event = INPUT(type=INPUT_MOUSE,
                      mi=MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, 0))
        if user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(INPUT)) != 1:
            raise ctypes.WinError(ctypes.get_last_error())

    def move_to(self, screen_x, screen_y):
        ax = round((screen_x - self.virtual_left) * 65535 / max(1, self.virtual_width - 1))
        ay = round((screen_y - self.virtual_top) * 65535 / max(1, self.virtual_height - 1))
        ax = min(65535, max(0, ax))
        ay = min(65535, max(0, ay))
        self._send(ax, ay, 0,
                   MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK)

    def left_down(self):
        self._send(0, 0, 0, MOUSEEVENTF_LEFTDOWN)

    def left_up(self):
        self._send(0, 0, 0, MOUSEEVENTF_LEFTUP)

    def left_click(self):
        self.left_down()
        time.sleep(CLICK_HOLD_SECONDS)
        self.left_up()

    def right_click(self):
        self._send(0, 0, 0, MOUSEEVENTF_RIGHTDOWN)
        time.sleep(CLICK_HOLD_SECONDS)
        self._send(0, 0, 0, MOUSEEVENTF_RIGHTUP)

    def prepare_target(self, x, y):
        """At touch-down: bring the window under the finger to the front (what a real click
        does) and write down in the log what the tap is aimed at, so "touch does nothing" can
        be explained: unfocused window, administrator window, wrong screen..."""
        try:
            info = describe_window_at(int(x), int(y))
        except Exception:
            return
        if info is None:
            return

        focused = info["root"] == info["foreground"]
        if info["elevated"] and not we_are_administrator():
            if self._last_target != ("elevated", info["root"]):
                self._last_target = ("elevated", info["root"])
                print(f"Touch: {info['name']} \"{info['title']}\" runs as administrator, so Windows "
                      f"ignores clicks from this program. Start the sender as administrator.")
            return

        if FOCUS_ON_TAP and not focused and info["bringable"]:
            try:
                bring_to_front(info["root"], info["foreground"])
            except Exception:
                pass

        key = ("window", info["root"], focused)
        if key != self._last_target:
            self._last_target = key
            state = "focused" if focused else "not focused" + (", brought to front" if FOCUS_ON_TAP and info["bringable"] else "")
            print(f"Tap on {info['name']} \"{info['title']}\" ({state})")

    def scroll(self, delta):
        if delta:
            self._send(0, 0, delta, MOUSEEVENTF_WHEEL)


# --------------------------------------------------
# CURSOR OVERLAY
# --------------------------------------------------
# DXcam never captures the pointer, so the tablet would show no cursor.
# The real Windows cursor (any shape: arrow, I-beam, hand, resize...) is
# rendered once per shape, cached, and blended into each captured frame
# BEFORE fit/rotate, so it scales and rotates together with the desktop.
# CURSOR-COMPOSE-BEGIN

class CursorSprite:
    """premult: HxWx3 float32 (BGR, already multiplied by alpha)
    alpha: HxWx1 float32 0..1
    invert: HxW bool, pixels that invert whatever is underneath (I-beam)"""

    def __init__(self, premult, alpha, invert, hot_x, hot_y):
        self.premult = premult
        self.alpha = alpha
        self.invert = invert
        self.hot_x = hot_x
        self.hot_y = hot_y
        self.height, self.width = alpha.shape[:2]


def composite_sprite(frame, sprite, x, y):
    """Blend the sprite into frame (BGR uint8) with its top-left at (x, y). In place."""
    frame_h, frame_w = frame.shape[:2]

    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(frame_w, x + sprite.width), min(frame_h, y + sprite.height)
    if x1 <= x0 or y1 <= y0:
        return

    sx0, sy0 = x0 - x, y0 - y
    sx1, sy1 = sx0 + (x1 - x0), sy0 + (y1 - y0)

    region = frame[y0:y1, x0:x1]
    out = region.astype(np.float32)

    invert = sprite.invert[sy0:sy1, sx0:sx1]
    if invert.any():
        out[invert] = 255.0 - out[invert]

    alpha = sprite.alpha[sy0:sy1, sx0:sx1]
    out = sprite.premult[sy0:sy1, sx0:sx1] + out * (1.0 - alpha)
    region[:] = np.clip(out, 0, 255).astype(np.uint8)


def sprite_from_renders(black, white, hot_x, hot_y, scale=1.0):
    """Build a sprite from the cursor drawn on black and on white (BGRA uint8).
    black = colour*alpha ; white = colour*alpha + 255*(1-alpha)  ->  alpha, colour."""
    black_bgr = black[..., :3].astype(np.float32)
    white_bgr = white[..., :3].astype(np.float32)

    diff = (white_bgr - black_bgr).mean(axis=2)          # = 255 * (1 - alpha)
    invert = diff < -128.0                                # drawn brighter on black: XOR pixel
    alpha = np.clip(1.0 - diff / 255.0, 0.0, 1.0)
    alpha[invert] = 0.0

    premult = np.clip(black_bgr, 0.0, 255.0)
    premult[invert] = 0.0
    premult *= (alpha > 0.0)[..., None]

    if abs(scale - 1.0) > 0.01:
        height, width = alpha.shape
        new_w = max(1, round(width * scale))
        new_h = max(1, round(height * scale))
        premult = cv2.resize(premult, (new_w, new_h), interpolation=cv2.INTER_LINEAR)
        alpha = cv2.resize(alpha, (new_w, new_h), interpolation=cv2.INTER_LINEAR)
        invert = cv2.resize(invert.astype(np.uint8), (new_w, new_h),
                            interpolation=cv2.INTER_NEAREST) > 0
        hot_x, hot_y = round(hot_x * scale), round(hot_y * scale)

    return CursorSprite(premult.astype(np.float32),
                        alpha[..., None].astype(np.float32),
                        invert, hot_x, hot_y)

# CURSOR-COMPOSE-END


gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

CURSOR_SHOWING = 0x0001
DI_NORMAL = 0x0003


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class CURSORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("hCursor", wintypes.HANDLE), ("ptScreenPos", POINT)]


class ICONINFO(ctypes.Structure):
    _fields_ = [("fIcon", wintypes.BOOL), ("xHotspot", wintypes.DWORD),
                ("yHotspot", wintypes.DWORD), ("hbmMask", wintypes.HANDLE),
                ("hbmColor", wintypes.HANDLE)]


class BITMAP(ctypes.Structure):
    _fields_ = [("bmType", wintypes.LONG), ("bmWidth", wintypes.LONG),
                ("bmHeight", wintypes.LONG), ("bmWidthBytes", wintypes.LONG),
                ("bmPlanes", wintypes.WORD), ("bmBitsPixel", wintypes.WORD),
                ("bmBits", ctypes.c_void_p)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD)]


user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.GetCursorInfo.argtypes = [ctypes.POINTER(CURSORINFO)]
user32.GetCursorInfo.restype = wintypes.BOOL
user32.GetIconInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(ICONINFO)]
user32.GetIconInfo.restype = wintypes.BOOL
user32.DrawIconEx.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_int, wintypes.HANDLE,
                              ctypes.c_int, ctypes.c_int, wintypes.UINT, wintypes.HANDLE,
                              wintypes.UINT]
user32.DrawIconEx.restype = wintypes.BOOL
user32.GetDC.argtypes = [wintypes.HANDLE]
user32.GetDC.restype = wintypes.HANDLE
user32.ReleaseDC.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
user32.ReleaseDC.restype = ctypes.c_int
gdi32.CreateCompatibleDC.argtypes = [wintypes.HANDLE]
gdi32.CreateCompatibleDC.restype = wintypes.HANDLE
gdi32.DeleteDC.argtypes = [wintypes.HANDLE]
gdi32.DeleteDC.restype = wintypes.BOOL
gdi32.CreateDIBSection.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.UINT,
                                   ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE,
                                   wintypes.DWORD]
gdi32.CreateDIBSection.restype = wintypes.HANDLE
gdi32.SelectObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
gdi32.SelectObject.restype = wintypes.HANDLE
gdi32.DeleteObject.argtypes = [wintypes.HANDLE]
gdi32.DeleteObject.restype = wintypes.BOOL
gdi32.GetObjectW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p]
gdi32.GetObjectW.restype = ctypes.c_int
gdi32.GdiFlush.argtypes = []
gdi32.GdiFlush.restype = wintypes.BOOL


class CursorOverlay:
    """Draws the real Windows pointer into the (already resized) picture.
    Shapes are rendered once; per frame this is one GetCursorInfo call and a
    blend of a ~30x30 pixel sprite."""

    MAX_CACHED = 64

    def __init__(self, scale):
        self.scale = scale
        self.raw = {}           # handle -> (black render, white render, hot_x, hot_y)
        self.sprites = {}       # (handle, scale) -> CursorSprite
        self.info = CURSORINFO()
        self.info.cbSize = ctypes.sizeof(CURSORINFO)

    def poll(self):
        """(handle, x, y) in screen pixels, or None if the pointer is hidden.
        Cheap; also used to notice pointer changes when the screen itself is static."""
        info = self.info
        if not user32.GetCursorInfo(ctypes.byref(info)):
            return None
        if not (info.flags & CURSOR_SHOWING) or not info.hCursor:
            return None
        return (int(info.hCursor), info.ptScreenPos.x, info.ptScreenPos.y)

    def _render_raw(self, hcursor):
        icon = ICONINFO()
        if not user32.GetIconInfo(hcursor, ctypes.byref(icon)):
            return None

        try:
            source = icon.hbmColor or icon.hbmMask
            bitmap = BITMAP()
            gdi32.GetObjectW(source, ctypes.sizeof(BITMAP), ctypes.byref(bitmap))
            width = bitmap.bmWidth
            # Monochrome cursors keep AND+XOR masks stacked in one bitmap.
            height = bitmap.bmHeight if icon.hbmColor else bitmap.bmHeight // 2
            hot_x, hot_y = icon.xHotspot, icon.yHotspot
        finally:
            if icon.hbmColor:
                gdi32.DeleteObject(icon.hbmColor)
            if icon.hbmMask:
                gdi32.DeleteObject(icon.hbmMask)

        if width <= 0 or height <= 0 or width > 256 or height > 256:
            return None

        screen_dc = user32.GetDC(None)
        memory_dc = gdi32.CreateCompatibleDC(screen_dc)
        header = BITMAPINFOHEADER()
        header.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        header.biWidth = width
        header.biHeight = -height          # top-down
        header.biPlanes = 1
        header.biBitCount = 32
        bits = ctypes.c_void_p()
        dib = gdi32.CreateDIBSection(screen_dc, ctypes.byref(header), 0,
                                     ctypes.byref(bits), None, 0)
        previous = gdi32.SelectObject(memory_dc, dib)
        size = width * height * 4

        def render(fill):
            ctypes.memset(bits, fill, size)
            user32.DrawIconEx(memory_dc, 0, 0, hcursor, width, height, 0, None, DI_NORMAL)
            gdi32.GdiFlush()
            raw = (ctypes.c_ubyte * size).from_address(bits.value)
            return np.frombuffer(raw, dtype=np.uint8).reshape(height, width, 4).copy()

        try:
            black = render(0x00)
            white = render(0xFF)
        finally:
            gdi32.SelectObject(memory_dc, previous)
            gdi32.DeleteObject(dib)
            gdi32.DeleteDC(memory_dc)
            user32.ReleaseDC(None, screen_dc)

        return black, white, hot_x, hot_y

    def _sprite(self, handle, scale):
        key = (handle, round(scale, 2))
        sprite = self.sprites.get(key)
        if sprite is not None:
            return sprite

        raw = self.raw.get(handle)
        if raw is None:
            raw = self._render_raw(handle)
            if raw is None:
                return None
            if len(self.raw) >= self.MAX_CACHED:
                self.raw.clear()
                self.sprites.clear()
            self.raw[handle] = raw

        if len(self.sprites) >= self.MAX_CACHED * 2:
            self.sprites.clear()
        black, white, hot_x, hot_y = raw
        sprite = sprite_from_renders(black, white, hot_x, hot_y, scale)
        self.sprites[key] = sprite
        return sprite

    def draw(self, region, mouse):
        """Blend the pointer into `region`, the resized picture (BGR, in place).
        `region` is a view of a reused buffer that is rewritten every frame,
        so nothing needs copying and no trail can remain."""
        current = self.poll()
        if current is None:
            return
        handle, screen_x, screen_y = current

        region_h, region_w = region.shape[:2]
        # monitor pixels -> picture pixels, times the user's size setting
        factor = region_w / mouse.monitor_width
        sprite = self._sprite(handle, self.scale * factor)
        if sprite is None:
            return

        x = (screen_x - mouse.monitor_left) * factor
        y = (screen_y - mouse.monitor_top) * region_h / mouse.monitor_height
        composite_sprite(region, sprite, round(x) - sprite.hot_x, round(y) - sprite.hot_y)


class SafeOverlay:
    """A broken cursor must never break streaming: disable it after the first error."""

    def __init__(self, inner):
        self.inner = inner
        self.enabled = True

    def poll(self):
        if not self.enabled:
            return None
        try:
            return self.inner.poll()
        except Exception:
            return None

    def draw(self, region, mouse):
        if not self.enabled:
            return
        try:
            self.inner.draw(region, mouse)
        except Exception as error:
            print("Cursor overlay disabled:", error)
            self.enabled = False


# --------------------------------------------------
# WINDOW TARGETING
# --------------------------------------------------

advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

user32.WindowFromPoint.argtypes = [POINT]
user32.WindowFromPoint.restype = wintypes.HANDLE
user32.GetAncestor.argtypes = [wintypes.HANDLE, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HANDLE
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HANDLE
user32.GetWindowThreadProcessId.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetWindowTextW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetClassNameW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.IsWindowVisible.argtypes = [wintypes.HANDLE]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.IsIconic.argtypes = [wintypes.HANDLE]
user32.IsIconic.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HANDLE, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.SetForegroundWindow.argtypes = [wintypes.HANDLE]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.AttachThreadInput.restype = wintypes.BOOL
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.GetCurrentThreadId.restype = wintypes.DWORD
kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                ctypes.POINTER(wintypes.DWORD)]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
advapi32.OpenProcessToken.restype = wintypes.BOOL
advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                         wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
advapi32.GetTokenInformation.restype = wintypes.BOOL

GA_ROOT = 2
SW_RESTORE = 9
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TokenElevation = 20
ERROR_ACCESS_DENIED = 5
# Windows that must not be "brought to front" by a tap: the desktop and the taskbars.
SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}


def we_are_administrator():
    try:
        return bool(shell32.IsUserAnAdmin())
    except Exception:
        return False


def process_details(pid):
    """(executable name, runs_as_administrator). If Windows refuses to even open the
    process token we assume it is elevated: that is what 'access denied' means here."""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return f"pid {pid}", True
    try:
        buffer = ctypes.create_unicode_buffer(260)
        size = wintypes.DWORD(260)
        name = f"pid {pid}"
        if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            name = os.path.basename(buffer.value)

        token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(handle, TOKEN_QUERY, ctypes.byref(token)):
            return name, ctypes.get_last_error() == ERROR_ACCESS_DENIED
        try:
            elevation = wintypes.DWORD(0)
            returned = wintypes.DWORD(0)
            if advapi32.GetTokenInformation(token, TokenElevation, ctypes.byref(elevation),
                                            ctypes.sizeof(elevation), ctypes.byref(returned)):
                return name, bool(elevation.value)
            return name, False
        finally:
            kernel32.CloseHandle(token)
    finally:
        kernel32.CloseHandle(handle)


def describe_window_at(x, y):
    """What is under this screen position? None if nothing usable."""
    hwnd = user32.WindowFromPoint(POINT(x, y))
    if not hwnd:
        return None
    root = user32.GetAncestor(hwnd, GA_ROOT) or hwnd

    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(root, ctypes.byref(pid))
    name, elevated = process_details(pid.value)

    title = ctypes.create_unicode_buffer(80)
    user32.GetWindowTextW(root, title, 80)
    window_class = ctypes.create_unicode_buffer(64)
    user32.GetClassNameW(root, window_class, 64)

    return {
        "root": int(root),
        "foreground": int(user32.GetForegroundWindow() or 0),
        "name": name,
        "title": title.value[:60],
        "elevated": elevated,
        "bringable": bool(user32.IsWindowVisible(root)) and window_class.value not in SHELL_CLASSES,
    }


def bring_to_front(root, foreground):
    """SetForegroundWindow is refused for background programs ("foreground lock"). Sharing
    the foreground thread's input state for a moment is the standard way around that."""
    if user32.IsIconic(root):
        user32.ShowWindow(root, SW_RESTORE)
    if user32.SetForegroundWindow(root):
        return True

    me = kernel32.GetCurrentThreadId()
    theirs = user32.GetWindowThreadProcessId(foreground, None) if foreground else 0
    if theirs and theirs != me:
        user32.AttachThreadInput(me, theirs, True)
        try:
            return bool(user32.SetForegroundWindow(root))
        finally:
            user32.AttachThreadInput(me, theirs, False)
    return False


# --------------------------------------------------
# WINDOWS TOUCH INJECTION (INPUT_MODE = touch)
# --------------------------------------------------
# Instead of emulating a mouse, hand Windows real touch contacts. Apps then see a
# touchscreen: native scrolling, pinch zoom, press-and-hold = right click, no hover,
# no dependence on where "the mouse" is or which window has focus.
# Sizes use fixed-width types so the layout matches the Windows headers exactly.

PT_TOUCH = 2
POINTER_FLAG_INRANGE = 0x00000002
POINTER_FLAG_INCONTACT = 0x00000004
POINTER_FLAG_CANCELED = 0x00008000
POINTER_FLAG_DOWN = 0x00010000
POINTER_FLAG_UPDATE = 0x00020000
POINTER_FLAG_UP = 0x00040000
TOUCH_MASK_CONTACTAREA = 0x1
TOUCH_MASK_ORIENTATION = 0x2
TOUCH_MASK_PRESSURE = 0x4
TOUCH_FEEDBACK_NONE = 3
MAX_CONTACTS = 10
TOUCH_KEEPALIVE_SECONDS = 0.1


class TouchPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_int32), ("y", ctypes.c_int32)]


class TouchRect(ctypes.Structure):
    _fields_ = [("left", ctypes.c_int32), ("top", ctypes.c_int32),
                ("right", ctypes.c_int32), ("bottom", ctypes.c_int32)]


class POINTER_INFO(ctypes.Structure):
    _fields_ = [("pointerType", ctypes.c_uint32), ("pointerId", ctypes.c_uint32),
                ("frameId", ctypes.c_uint32), ("pointerFlags", ctypes.c_uint32),
                ("sourceDevice", ctypes.c_void_p), ("hwndTarget", ctypes.c_void_p),
                ("ptPixelLocation", TouchPoint), ("ptHimetricLocation", TouchPoint),
                ("ptPixelLocationRaw", TouchPoint), ("ptHimetricLocationRaw", TouchPoint),
                ("dwTime", ctypes.c_uint32), ("historyCount", ctypes.c_uint32),
                ("InputData", ctypes.c_int32), ("dwKeyStates", ctypes.c_uint32),
                ("PerformanceCount", ctypes.c_uint64), ("ButtonChangeType", ctypes.c_int32)]


class POINTER_TOUCH_INFO(ctypes.Structure):
    _fields_ = [("pointerInfo", POINTER_INFO), ("touchFlags", ctypes.c_uint32),
                ("touchMask", ctypes.c_uint32), ("rcContact", TouchRect),
                ("rcContactRaw", TouchRect), ("orientation", ctypes.c_uint32),
                ("pressure", ctypes.c_uint32)]


try:
    user32.InitializeTouchInjection.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    user32.InitializeTouchInjection.restype = wintypes.BOOL
    user32.InjectTouchInput.argtypes = [ctypes.c_uint32, ctypes.POINTER(POINTER_TOUCH_INFO)]
    user32.InjectTouchInput.restype = wintypes.BOOL
except AttributeError:
    pass                                    # Windows without touch injection (before 8)


class TouchInjector:
    """Same interface as TouchGestureHandler, but forwards raw contacts."""

    def __init__(self, mouse, on_failure=None):
        if not user32.InitializeTouchInjection(MAX_CONTACTS, TOUCH_FEEDBACK_NONE):
            raise ctypes.WinError(ctypes.get_last_error())
        self.mouse = mouse
        self.on_failure = on_failure
        self.lock = threading.RLock()
        self.contacts = {}              # slot -> [x, y, phase]  phase: down | update | up | cancel
        self.failures = 0
        self.keepalive = None

    # ---- frames ----

    def _frame(self):
        items = list(self.contacts.items())
        frame = (POINTER_TOUCH_INFO * len(items))()
        for index, (slot, (x, y, phase)) in enumerate(items):
            touch = frame[index]
            info = touch.pointerInfo
            info.pointerType = PT_TOUCH
            info.pointerId = slot
            if phase == "down":
                info.pointerFlags = POINTER_FLAG_DOWN | POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT
            elif phase == "update":
                info.pointerFlags = POINTER_FLAG_UPDATE | POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT
            elif phase == "up":
                info.pointerFlags = POINTER_FLAG_UP
            else:                       # cancel
                info.pointerFlags = POINTER_FLAG_UP | POINTER_FLAG_CANCELED
            px, py = int(round(x)), int(round(y))
            info.ptPixelLocation.x = px
            info.ptPixelLocation.y = py
            touch.touchMask = TOUCH_MASK_CONTACTAREA | TOUCH_MASK_ORIENTATION | TOUCH_MASK_PRESSURE
            touch.rcContact.left, touch.rcContact.top = px - 2, py - 2
            touch.rcContact.right, touch.rcContact.bottom = px + 2, py + 2
            touch.orientation = 90
            touch.pressure = 32000
        return frame, len(items)

    def _inject(self):
        if not self.contacts:
            return
        frame, count = self._frame()
        ok = user32.InjectTouchInput(count, frame)

        for slot in list(self.contacts):
            phase = self.contacts[slot][2]
            if phase == "down":
                self.contacts[slot][2] = "update"
            elif phase in ("up", "cancel"):
                del self.contacts[slot]

        if ok:
            self.failures = 0
            return
        self.failures += 1
        error = ctypes.get_last_error()
        report_input_error(OSError(f"InjectTouchInput failed, error {error}"))
        if self.failures >= 3 and self.on_failure is not None:
            callback, self.on_failure = self.on_failure, None
            callback(error)

    def _keepalive_loop(self):
        # A finger that stays still still has to "report", otherwise press-and-hold
        # (right click) and long gestures can be dropped by Windows.
        while not stop_event.wait(TOUCH_KEEPALIVE_SECONDS):
            with self.lock:
                if not self.contacts:
                    self.keepalive = None
                    return
                self._inject()

    # ---- events (same names as TouchGestureHandler) ----

    def handle(self, action, pointer_id, nx, ny):
        slot = pointer_id % MAX_CONTACTS
        with self.lock:
            if action == TOUCH_CANCEL:
                self.handle_cancel()
                return
            if action == TOUCH_DOWN:
                self.mouse.refresh_if_stale()
            mapped = self.mouse.map_frame_coordinates(nx, ny)
            if mapped is None:
                return

            if action == TOUCH_DOWN:
                self.contacts[slot] = [mapped[0], mapped[1], "down"]
            elif slot in self.contacts and action == TOUCH_MOVE:
                self.contacts[slot][0:2] = mapped
            elif slot in self.contacts and action == TOUCH_UP:
                self.contacts[slot][0:2] = mapped
                self.contacts[slot][2] = "up"
            else:
                return

            self._inject()
            if self.contacts and (self.keepalive is None or not self.keepalive.is_alive()):
                self.keepalive = threading.Thread(target=self._keepalive_loop, daemon=True,
                                                  name="TouchKeepalive")
                self.keepalive.start()

    def handle_cancel(self):
        with self.lock:
            for contact in self.contacts.values():
                contact[2] = "cancel"
            self._inject()
            self.contacts.clear()
        print("Gesture: Cancelled")

    def abort(self):
        with self.lock:
            self.contacts.clear()

    def reset(self):
        self.abort()


# --------------------------------------------------
# TOUCH GESTURES
# --------------------------------------------------
#   1 finger, tap            -> left click (double tap = double click)
#   1 finger, move           -> left-button drag
#   1 finger, hold still     -> right click
#   2+ fingers, move up/down -> mouse wheel

_last_input_error = float("-inf")


def report_input_error(error):
    """SendInput is refused on the lock screen, on UAC prompts and for windows
    running as administrator. Say so, but at most every few seconds."""
    global _last_input_error
    now = time.monotonic()
    if now - _last_input_error > 5.0:
        _last_input_error = now
        print(f"Touch input blocked ({error}): lock screen, UAC prompt or an "
              f"administrator window is in front. Run the sender as administrator "
              f"to control those.")


def _distance(a, b):
    return ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2) ** 0.5


class TouchGestureHandler:

    def __init__(self, mouse):
        self.mouse = mouse
        self.lock = threading.RLock()
        self.long_press_timer = None
        self.last_tap_time = 0.0
        self.last_tap_pos = None
        self.reset()

    # ---- state ----

    def reset(self):
        self.cancel_long_press()
        self.active = {}              # pointer_id -> (nx, ny)
        self.mode = "idle"            # idle | single | ignored | multi
        self.primary_id = None
        self.start = None             # desktop position where the finger landed
        self.last = None
        self.dragging = False
        self.long_press_fired = False
        self.multi_last = None
        self.scroll_remainder = 0.0

    def cancel_long_press(self):
        if self.long_press_timer is not None:
            self.long_press_timer.cancel()
            self.long_press_timer = None

    def start_long_press(self):
        self.cancel_long_press()
        self.long_press_timer = threading.Timer(LONG_PRESS_SECONDS, self.fire_long_press)
        self.long_press_timer.daemon = True
        self.long_press_timer.start()

    def fire_long_press(self):
        with self.lock:
            if (self.mode != "single" or self.primary_id not in self.active
                    or self.dragging or self.long_press_fired or self.start is None):
                return
            try:
                self.mouse.move_to(*self.start)
                self.mouse.right_click()
            except OSError as error:
                report_input_error(error)
                self.reset()
                return
            self.long_press_fired = True
            print("Gesture: Right click")

    def snap_to_previous_tap(self, pos):
        """Make the two taps of a double-tap land on exactly the same pixel."""
        if (self.last_tap_pos is not None
                and time.monotonic() - self.last_tap_time < DOUBLE_TAP_SECONDS
                and _distance(pos, self.last_tap_pos) <= DOUBLE_TAP_SLOP_PX):
            return self.last_tap_pos
        return pos

    def centroid(self):
        points = [p for p in (self.mouse.map_frame_coordinates(nx, ny)
                              for nx, ny in self.active.values()) if p is not None]
        if len(points) < 2:
            return None
        return (sum(p[0] for p in points) / len(points),
                sum(p[1] for p in points) / len(points))

    # ---- events ----

    def handle_down(self, pointer_id, nx, ny):
        self.active[pointer_id] = (nx, ny)

        if len(self.active) == 1:
            self.primary_id = pointer_id
            self.dragging = False
            self.long_press_fired = False
            self.mouse.refresh_if_stale()
            mapped = self.mouse.map_frame_coordinates(nx, ny)
            if mapped is None:                   # landed on a letterbox bar
                self.mode = "ignored"
                return
            self.mode = "single"
            self.start = self.last = self.snap_to_previous_tap(mapped)
            self.mouse.move_to(*self.start)
            self.mouse.prepare_target(*self.start)
            self.start_long_press()
            return

        # Second finger: switch to scrolling.
        self.cancel_long_press()
        if self.dragging:
            self.mouse.left_up()
        self.dragging = False
        self.mode = "multi"
        self.primary_id = None
        self.multi_last = self.centroid()
        self.scroll_remainder = 0.0
        if self.multi_last is not None:
            self.mouse.move_to(*self.multi_last)   # wheel acts under the cursor
        print("Gesture: Scroll")

    def handle_move(self, pointer_id, nx, ny):
        if pointer_id not in self.active:
            return
        self.active[pointer_id] = (nx, ny)

        if self.mode == "single" and pointer_id == self.primary_id:
            mapped = self.mouse.map_frame_coordinates(nx, ny)
            if mapped is None:
                return
            self.last = mapped

            if not self.dragging:
                if self.long_press_fired:
                    return                        # after a right click, ignore wobble
                if _distance(mapped, self.start) < DRAG_THRESHOLD_PX:
                    return                        # keep the cursor still so taps stay accurate
                self.cancel_long_press()
                self.mouse.move_to(*self.start)
                self.mouse.left_down()
                self.dragging = True
                print("Gesture: Drag")

            self.mouse.move_to(*mapped)

        elif self.mode == "multi":
            centroid = self.centroid()
            if centroid is None:
                self.multi_last = None
                return
            if self.multi_last is not None:
                delta_y = centroid[1] - self.multi_last[1]
                direction = 1.0 if NATURAL_SCROLL else -1.0
                self.scroll_remainder += direction * delta_y * 120.0 / SCROLL_PIXELS_PER_NOTCH
                whole = int(self.scroll_remainder)
                if whole:
                    self.mouse.scroll(whole)
                    self.scroll_remainder -= whole
            self.multi_last = centroid

    def handle_up(self, pointer_id, nx, ny):
        if pointer_id not in self.active:
            return

        if self.mode == "single" and pointer_id == self.primary_id:
            self.cancel_long_press()
            if self.dragging:
                self.mouse.left_up()
                print("Gesture: Drag end")
            elif not self.long_press_fired:
                self.mouse.check_pointer(*self.start)    # should already be there since touch-down
                self.mouse.move_to(*self.start)
                self.mouse.left_click()
                self.last_tap_time = time.monotonic()
                self.last_tap_pos = self.start
                print("Gesture: Click")

        self.active.pop(pointer_id, None)
        if not self.active:
            self.reset()

    def abort(self):
        """Forget the current gesture without touching the mouse (injection failed)."""
        with self.lock:
            self.reset()

    def handle_cancel(self):
        with self.lock:
            if self.dragging:
                self.mouse.left_up()
            self.reset()
        print("Gesture: Cancelled")

    def handle(self, action, pointer_id, nx, ny):
        with self.lock:
            if action == TOUCH_DOWN:
                self.handle_down(pointer_id, nx, ny)
            elif action == TOUCH_MOVE:
                self.handle_move(pointer_id, nx, ny)
            elif action == TOUCH_UP:
                self.handle_up(pointer_id, nx, ny)
            elif action == TOUCH_CANCEL:
                self.handle_cancel()


# --------------------------------------------------
# SHARED STATE
# --------------------------------------------------

stop_event = threading.Event()
condition = threading.Condition()
stats_lock = threading.Lock()
force_keyframe = threading.Event()
control_event = threading.Event()   # something the tablet should be told (touch on/off)
hello_event = threading.Event()     # the tablet's HELLO packet has arrived
fatal_exit = threading.Event()      # a problem that restarting cannot fix: the program exits with code 1
tablet_info = {"size": None}        # screen size reported in HELLO, None from an old app

latest_frame = None         # newest capture, already fitted/rotated to WIDTH x HEIGHT
latest_frame_time = 0.0     # perf_counter() when it was captured
frame_generation = 0

ping_times = {}             # seq -> time sent (for the link round-trip measurement)
last_rtt_ms = 0.0
tablet_stats = {"fps": 0.0, "latency_ms": 0.0, "dropped": 0, "time": 0.0}

stats = {
    "captured": 0, "encoded": 0, "sent": 0, "skipped": 0,
    "wait_ms": 0.0, "prep_ms": 0.0, "encode_ms": 0.0, "send_ms": 0.0, "pipe_ms": 0.0,
    "bytes": 0,
}

mouse_controller = None
gesture_handler = None
cursor_overlay = None
adaptive = None             # AdaptiveQuality, when switched on


# --------------------------------------------------
# PROCESS PERFORMANCE
# --------------------------------------------------
# Two separate switches, because they do different things:
#  DISABLE_POWER_THROTTLING (on):  Windows treats a process without a visible
#      window as background work and runs it on slow cores / low clocks. Measured
#      here: Prep 10-22 ms and Encode 20-38 ms throttled vs 4-6 / 6-8 ms normally.
#  BOOST (off): high process priority. Can also delay other programs (adb, the
#      display driver), so it is opt-in:  --boost on  /  "boost": true

psapi = ctypes.WinDLL("psapi", use_last_error=True)

kernel32.GetCurrentProcess.restype = wintypes.HANDLE
kernel32.GetCurrentThread.restype = wintypes.HANDLE
kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.SetPriorityClass.restype = wintypes.BOOL
kernel32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
kernel32.SetThreadPriority.restype = wintypes.BOOL
kernel32.SetThreadExecutionState.argtypes = [wintypes.DWORD]
kernel32.SetThreadExecutionState.restype = wintypes.DWORD
kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE
kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
kernel32.GetProcessTimes.restype = wintypes.BOOL

HIGH_PRIORITY_CLASS = 0x00000080
THREAD_PRIORITY_ABOVE_NORMAL = 1
ProcessPowerThrottling = 4
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002
ERROR_ALREADY_EXISTS = 183


class PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):
    _fields_ = [("Version", wintypes.ULONG), ("ControlMask", wintypes.ULONG),
                ("StateMask", wintypes.ULONG)]


class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]


psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS),
                                       wintypes.DWORD]
psapi.GetProcessMemoryInfo.restype = wintypes.BOOL


def process_memory_mb():
    """Working set of this process (what Task Manager shows as Memory)."""
    try:
        counters = PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        if psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(),
                                      ctypes.byref(counters), counters.cb):
            return counters.WorkingSetSize / 1048576.0
    except Exception:
        pass
    return 0.0


def process_cpu_seconds():
    """Total CPU time used by this process so far (all threads)."""
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if kernel32.GetProcessTimes(kernel32.GetCurrentProcess(),
                                    *[ctypes.byref(t) for t in times]):
            def seconds(t):
                return ((t.dwHighDateTime << 32) | t.dwLowDateTime) / 1e7
            return seconds(times[2]) + seconds(times[3])    # kernel + user
    except Exception:
        pass
    return 0.0


_mutex_handle = None


def another_sender_running():
    """Two senders would fight over the same USB port and double the CPU and RAM use."""
    global _mutex_handle
    try:
        _mutex_handle = kernel32.CreateMutexW(None, False, "Local\\P280DisplaySender")
        return ctypes.get_last_error() == ERROR_ALREADY_EXISTS
    except Exception:
        return False


def disable_power_throttling():
    """Opt out of EcoQoS. Returns a short description of what Windows accepted, or None.
    Windows 11 additionally ignores timeBeginPeriod() for background processes
    (0x4), which ruins frame pacing, so that is requested too when supported."""
    process = kernel32.GetCurrentProcess()
    try:
        kernel32.SetProcessInformation.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel32.SetProcessInformation.restype = wintypes.BOOL
    except AttributeError:
        return None                         # Windows older than 10 1709

    # ControlMask picks the behaviours we override; StateMask=0 means "do not throttle".
    for mask, label in ((0x1 | 0x4, "efficiency mode + timer resolution"),
                        (0x1, "efficiency mode")):
        state = PROCESS_POWER_THROTTLING_STATE(1, mask, 0)
        if kernel32.SetProcessInformation(process, ProcessPowerThrottling,
                                          ctypes.byref(state), ctypes.sizeof(state)):
            return label
    return None


def apply_power_settings():
    process = kernel32.GetCurrentProcess()

    if DISABLE_POWER_THROTTLING:
        applied = disable_power_throttling()
        if applied:
            print(f"Power throttling: disabled ({applied})")
        else:
            print("Power throttling: could not be changed on this Windows version")

    if BOOST and kernel32.SetPriorityClass(process, HIGH_PRIORITY_CLASS):
        print("Process priority: high")

    if KEEP_AWAKE:
        kernel32.SetThreadExecutionState(
            ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)


def release_boost():
    if KEEP_AWAKE:
        kernel32.SetThreadExecutionState(ES_CONTINUOUS)


def raise_thread_priority():
    if not BOOST:
        return
    try:
        kernel32.SetThreadPriority(kernel32.GetCurrentThread(), THREAD_PRIORITY_ABOVE_NORMAL)
    except Exception:
        pass


# --------------------------------------------------
# WINDOWS TIMER RESOLUTION
# --------------------------------------------------

winmm = ctypes.WinDLL("winmm", use_last_error=True)
winmm.timeBeginPeriod.argtypes = [wintypes.UINT]
winmm.timeBeginPeriod.restype = wintypes.UINT
winmm.timeEndPeriod.argtypes = [wintypes.UINT]
winmm.timeEndPeriod.restype = wintypes.UINT


def enable_high_resolution_timer():
    result = winmm.timeBeginPeriod(1)
    if result != 0:
        raise RuntimeError(f"timeBeginPeriod failed with error: {result}")
    print("Windows timer resolution: 1 ms")
    return True


def disable_high_resolution_timer():
    result = winmm.timeEndPeriod(1)
    if result != 0:
        print(f"Warning: timeEndPeriod returned {result}")


# --------------------------------------------------
# USB / ADB
# --------------------------------------------------

def resolve_adb():
    """The adb to run: the configured path, then one bundled next to this program
    (platform-tools folder or adb.exe), then whatever is on PATH."""
    here = os.path.dirname(sys.executable if getattr(sys, "frozen", False)
                           else os.path.abspath(__file__))
    for candidate in (ADB, os.path.join(here, "platform-tools", "adb.exe"),
                      os.path.join(here, "adb.exe")):
        if candidate and os.path.isfile(candidate):
            return candidate
    return shutil.which("adb") or ADB


CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_adb_missing_reported = False


def run_adb(*args, timeout=8):
    """(exit code, output). Never raises, never hangs, never leaves a console window.
    stdin is closed so adb cannot wait for input, and a timeout kills it without
    blocking on any pipe a background adb server may still hold open."""
    try:
        process = subprocess.Popen(
            [resolve_adb(), *args], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", creationflags=CREATE_NO_WINDOW)
    except OSError:
        return -1, ""
    try:
        output, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.communicate(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        return -2, ""
    return process.returncode, output or ""


def ensure_adb_server():
    """Start the adb server if it is not running, WITHOUT it inheriting our pipes.
    (A server started by a command whose output we are capturing keeps those pipes
    open, which used to make the first adb call after boot hang or fail.)"""
    global _adb_missing_reported
    try:
        process = subprocess.Popen(
            [resolve_adb(), "start-server"], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW)
    except OSError:
        if not _adb_missing_reported:
            _adb_missing_reported = True
            print(f"Cannot run adb ({resolve_adb()}). Set \"adb\" in sender_config.json to the "
                  f"full path of adb.exe, or add adb to your PATH.")
        return False
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        return False
    return process.returncode == 0


def adb_devices():
    """[(serial, state)] from `adb devices`: state is device / offline / unauthorized / ..."""
    code, output = run_adb("devices")
    devices = []
    for line in output.splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) >= 2:
            devices.append((parts[0], parts[1]))
    return devices


def pick_device(devices):
    """The serial to use, or None. Prefers a USB tablet over emulators and Wi-Fi entries."""
    ready = [serial for serial, state in devices if state == "device"]
    if ADB_SERIAL:
        return ADB_SERIAL if ADB_SERIAL in ready else None
    usb = [serial for serial in ready if ":" not in serial and not serial.startswith("emulator-")]
    return (usb or ready or [None])[0]


def describe_devices(devices):
    states = {state for _serial, state in devices}
    if ADB_SERIAL and ADB_SERIAL not in [serial for serial, _state in devices]:
        return f"Waiting for the tablet with serial {ADB_SERIAL} (not listed by adb)..."
    if not devices:
        return "Waiting for the tablet... plug in USB and enable USB debugging."
    if "unauthorized" in states:
        return ("The tablet is asking to allow USB debugging: tap OK on the tablet "
                "(tick 'Always allow from this computer').")
    if "offline" in states:
        return "The tablet is listed as 'offline'. Trying to reconnect it..."
    return "Tablet is not ready (adb says: " + ", ".join(sorted(states)) + ")."


def setup_usb(serial, quiet=False):
    run_adb("-s", serial, "forward", "--remove", f"tcp:{PORT}")
    code, output = run_adb("-s", serial, "forward", f"tcp:{PORT}", f"tcp:{PORT}")
    if code != 0:
        raise RuntimeError("adb forward failed: " + output.strip()[:100])
    if not quiet:
        print(f"USB forwarding ready ({serial}).")


def wait_for_tablet(quiet=False):
    """Block until adb sees the tablet, then (re)create the port forward.
    Port forwards are lost whenever the cable is unplugged, so this runs at start-up
    and again after every dropped connection.

    A tablet that is plugged in but listed 'offline' (typical after the adb server
    was restarted by another tool) used to need a manual replug. Now: ask adb to
    reconnect it, then restart the adb server, and only then ask for a replug."""
    last_message = None
    offline_since = None
    reconnect_tried = restart_tried = told_replug = False

    while not stop_event.is_set():
        if not ensure_adb_server():
            stop_event.wait(ADB_POLL_SECONDS * 2)
            continue

        devices = adb_devices()
        serial = pick_device(devices)
        if serial:
            try:
                setup_usb(serial, quiet=quiet)
                return True
            except RuntimeError as error:
                print(error)
        else:
            message = describe_devices(devices)
            if message != last_message:
                print(message)
                last_message = message

            if any(state == "offline" for _serial, state in devices):
                if offline_since is None:
                    offline_since = time.monotonic()
                waited = time.monotonic() - offline_since

                if waited >= ADB_RECONNECT_AFTER and not reconnect_tried:
                    reconnect_tried = True
                    run_adb("reconnect", "offline")
                elif waited >= ADB_RESTART_AFTER and not restart_tried:
                    restart_tried = True
                    print("Still offline: restarting the adb server...")
                    run_adb("kill-server")
                elif waited >= ADB_RESTART_AFTER * 2.5 and not told_replug:
                    told_replug = True
                    print("Still offline: unplug and replug the cable, or switch USB debugging "
                          "off and on again in the tablet's developer options.")
            else:
                offline_since = None
                reconnect_tried = restart_tried = told_replug = False

        stop_event.wait(ADB_POLL_SECONDS)

    return False


def wait_for_link(quiet=False):
    """USB: wait for the tablet in adb and rebuild the port forward. Wi-Fi: nothing to prepare."""
    if CONNECTION == "wifi":
        return not stop_event.is_set()
    return wait_for_tablet(quiet)


def recv_blocking(sock, size, timeout):
    """Read exactly `size` bytes within `timeout` seconds. Raises OSError if the tablet is silent
    or closes the connection."""
    sock.settimeout(timeout)
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError("the tablet closed the connection")
        data.extend(chunk)
    return bytes(data)


def authenticate_wifi(sock):
    """Answer the tablet's PIN challenge (the PIN itself is never sent).
    Returns None when accepted, otherwise "closed" | "old" | "pin" | "locked"."""
    try:
        magic = recv_blocking(sock, 4, 4.0)
        if magic == b"LOCK":            # too many wrong PINs: the tablet refuses for a while
            return "locked"
        if magic != b"AUTH":
            return "old"                # an app without Wi-Fi support starts with its own packet
        nonce = recv_blocking(sock, 16, 4.0)
    except OSError:
        return "closed"
    proof = hmac.new(WIFI_PIN.strip().encode("utf-8"), nonce, hashlib.sha256).digest()
    try:
        send_packet(sock, PKT_AUTH, proof)
        reply = recv_blocking(sock, 5, 5.0)
    except OSError:
        return "closed"
    if reply[:4] != b"AUTH":
        return "old"
    return {0: None, 2: "locked"}.get(reply[4], "pin")


WIFI_PROBLEMS = {
    "pin": "Stream error: wrong PIN. Enter the PIN that the tablet shows (tray: Connection > Wi-Fi address and PIN).",
    "locked": "Stream error: the tablet refuses connections for a minute after too many wrong PINs. Try again later.",
    "old": "Stream error: the app on the tablet is too old for Wi-Fi mode. Install the newer app.",
}


def connect_receiver():
    wifi = CONNECTION == "wifi"
    host = WIFI_HOST.strip() if wifi else "127.0.0.1"
    while not stop_event.is_set():
        try:
            sock = socket.create_connection((host, PORT), timeout=5)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SEND_BUFFER)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if wifi:
                problem = authenticate_wifi(sock)
                if problem == "closed":
                    sock.close()
                    print(f"Waiting for Android receiver at {host}: the tablet closed the connection "
                          f"(is 'Allow connections over Wi-Fi' switched on in the app?)")
                    stop_event.wait(3.0)
                    continue
                if problem:
                    sock.close()
                    print(WIFI_PROBLEMS[problem])
                    fatal_exit.set()
                    stop_event.set()
                    return None
            sock.settimeout(2)
            print("Android receiver connected.")
            return sock
        except OSError as error:
            print("Waiting for Android receiver" + (f" at {host}:" if wifi else ":"), error)
            wait_for_link(quiet=True)           # USB: cable replugged? forward lost?
            stop_event.wait(1.5)
    return None


# --------------------------------------------------
# CAPTURE
# --------------------------------------------------
# Two modes:
#   video (default): DXcam runs its own capture thread, we read the newest frame.
#   grab:            we call camera.grab() on our own clock. No DXcam thread, no
#                    frame ring buffer, and when nothing on screen changed we do
#                    no work at all (just a keep-alive a few times a second).
# Either way, the picture is fitted/rotated into reused buffers right here.

capture_info = {"size": None, "logged": False}
frame_preparer = FramePreparer()


def publish_frame(raw, captured_at, wait_ms=0.0):
    global latest_frame, latest_frame_time, frame_generation

    prep_start = time.perf_counter()
    small, applied = frame_preparer.prepare(raw, cursor_overlay, mouse_controller)
    prep_ms = (time.perf_counter() - prep_start) * 1000

    src_h, src_w = raw.shape[:2]
    if (src_w, src_h) != capture_info["size"]:
        if capture_info["size"] is not None and mouse_controller is not None:
            print(f"Capture size changed to {src_w}x{src_h}")
            try:
                mouse_controller.refresh_monitor()
            except Exception as error:
                print("Monitor refresh failed:", error)
        capture_info["size"] = (src_w, src_h)
    if mouse_controller is not None:
        mouse_controller.set_source_size(src_w, src_h)

    if not capture_info["logged"]:
        capture_info["logged"] = True
        out_h, out_w = small.shape[:2]
        print(f"Source frame: {src_w}x{src_h} | rotation applied: {applied} | "
              f"sent frame: {out_w}x{out_h}")

    with condition:
        latest_frame = small
        latest_frame_time = captured_at
        frame_generation += 1
        condition.notify_all()

    with stats_lock:
        stats["captured"] += 1
        stats["wait_ms"] += wait_ms
        stats["prep_ms"] += prep_ms


def capture_worker(camera):
    """CAPTURE_MODE = video"""
    raise_thread_priority()

    try:
        while not stop_event.is_set():
            start = time.perf_counter()
            frame = camera.get_latest_frame()
            captured_at = time.perf_counter()

            if frame is None:
                stop_event.wait(0.001)
                continue

            publish_frame(frame, captured_at, (captured_at - start) * 1000)

    except Exception as error:
        print("DXcam capture error:", error)
        stop_event.set()

    finally:
        with condition:
            condition.notify_all()


def grab_capture_worker(camera):
    """CAPTURE_MODE = grab"""
    raise_thread_priority()

    interval = 1.0 / FPS
    next_tick = time.perf_counter()
    last_raw = None
    last_pointer = None
    last_publish = 0.0
    tail = 0
    failures = 0

    try:
        while not stop_event.is_set():
            try:
                raw = camera.grab()             # None when the screen did not change
                failures = 0
            except Exception as error:          # DXcam normally recovers by itself
                failures += 1
                if failures in (1, 10, 100):
                    print("DXcam grab error:", error)
                stop_event.wait(0.5)
                continue

            now = time.perf_counter()
            changed = raw is not None
            if changed:
                last_raw = raw

            # The pointer moving is not a screen change as far as DXGI is concerned.
            pointer = cursor_overlay.poll() if cursor_overlay is not None else None
            if pointer != last_pointer:
                last_pointer = pointer
                changed = True

            # Send on change, for a few frames afterwards (to flush the tablet's decoder,
            # see GRAB_TAIL_FRAMES), and as a slow keep-alive when nothing happens.
            send = changed or tail > 0 or now - last_publish >= IDLE_KEEPALIVE_SECONDS
            if changed:
                tail = GRAB_TAIL_FRAMES
            elif tail > 0:
                tail -= 1

            if last_raw is not None and send:
                publish_frame(last_raw, now)
                last_publish = now

            next_tick += interval
            delay = next_tick - time.perf_counter()
            if delay > 0:
                stop_event.wait(delay)
            else:
                next_tick = time.perf_counter()  # fell behind: do not try to catch up

    except Exception as error:
        print("DXcam capture error:", error)
        stop_event.set()

    finally:
        with condition:
            condition.notify_all()


def capture_watchdog(camera):
    """Backstop for DXcam: it recovers from most lock-screen / UAC / resolution
    changes by itself, but if frames stop arriving for a while we restart it."""
    seen = frame_generation
    changed_at = time.monotonic()

    while not stop_event.wait(1.0):
        if frame_generation != seen:
            seen = frame_generation
            changed_at = time.monotonic()
            continue

        if time.monotonic() - changed_at < CAPTURE_STALL_SECONDS:
            continue

        print(f"No frames for {CAPTURE_STALL_SECONDS:.0f} s, restarting capture...")
        try:
            camera.stop()
        except Exception as error:
            print("Capture stop warning:", error)
        stop_event.wait(0.5)
        try:
            camera.start(target_fps=FPS, video_mode=True)
        except Exception as error:
            print("Capture restart failed (will retry):", error)
        changed_at = time.monotonic()


# --------------------------------------------------
# H.264 ENCODER
# --------------------------------------------------
# H264-BEGIN

START_CODE = b"\x00\x00\x00\x01"


def split_annexb(data):
    """Split an Annex-B byte stream into NAL units (start codes removed)."""
    starts = []
    index = data.find(b"\x00\x00\x01")
    while index != -1:
        starts.append(index + 3)
        index = data.find(b"\x00\x00\x01", index + 3)

    nals = []
    for i, begin in enumerate(starts):
        end = starts[i + 1] - 3 if i + 1 < len(starts) else len(data)
        nal = data[begin:end].rstrip(b"\x00")
        if nal:
            nals.append(nal)
    return nals


def build_config_payload(access_unit, width, height):
    """Pull SPS (type 7) and PPS (type 8) out of an access unit."""
    sps = pps = None
    for nal in split_annexb(access_unit):
        nal_type = nal[0] & 0x1F
        if nal_type == 7 and sps is None:
            sps = START_CODE + nal
        elif nal_type == 8 and pps is None:
            pps = START_CODE + nal
    if sps is None or pps is None:
        return None
    return struct.pack(">HHHH", width, height, len(sps), len(pps)) + sps + pps


def avcc_to_annexb(extradata):
    """avcC (length-prefixed) decoder config -> Annex-B SPS+PPS with start codes."""
    try:
        out = b""
        count_sps = extradata[5] & 0x1F
        pos = 6
        for _ in range(count_sps):
            size = (extradata[pos] << 8) | extradata[pos + 1]
            out += START_CODE + extradata[pos + 2:pos + 2 + size]
            pos += 2 + size
        count_pps = extradata[pos]
        pos += 1
        for _ in range(count_pps):
            size = (extradata[pos] << 8) | extradata[pos + 1]
            out += START_CODE + extradata[pos + 2:pos + 2 + size]
            pos += 2 + size
        return out
    except IndexError:
        return b""


def extract_config(extradata, access_unit, width, height):
    """SPS/PPS for the tablet: from the first keyframe if the encoder repeats them
    in-band (x264, NVENC), otherwise from the encoder's extradata (QSV, AMF)."""
    payload = build_config_payload(access_unit, width, height)
    if payload is None and extradata:
        data = avcc_to_annexb(extradata) if extradata[:1] == b"\x01" else extradata
        payload = build_config_payload(data, width, height)
    return payload


HW_ENCODERS = ("h264_nvenc", "h264_qsv", "h264_amf")
HW_PIXEL_FORMAT = {"h264_nvenc": "yuv420p", "h264_qsv": "nv12", "h264_amf": "nv12"}
HW_PROFILE = {"h264_nvenc": "baseline", "h264_qsv": "baseline", "h264_amf": "constrained_baseline"}
HW_OPTIONS = {          # lowest-latency settings; unknown names are ignored by FFmpeg
    "h264_nvenc": {"preset": "p1", "tune": "ull", "zerolatency": "1", "delay": "0",
                   "rc": "vbr", "forced-idr": "1"},
    "h264_qsv": {"preset": "veryfast", "look_ahead": "0", "async_depth": "1", "forced_idr": "1"},
    "h264_amf": {"usage": "ultralowlatency", "quality": "speed", "rc": "vbr_latency",
                 "forced_idr": "1", "header_insertion_mode": "idr"},
}


class H264Encoder:
    """Low-latency H.264: no B-frames, one packet per frame, IDR on demand.
    Software (libx264) or GPU (NVENC / Quick Sync / AMF)."""

    def __init__(self, name, width, height, fps, crf, baseline=True, minimal=False, threads=1):
        import av
        from av.video.frame import PictureType

        self.av = av
        self.picture_i = PictureType.I
        self.name = name
        self.pts = 0

        ctx = av.CodecContext.create(name, "w")
        ctx.width = width
        ctx.height = height
        ctx.pix_fmt = HW_PIXEL_FORMAT.get(name, "yuv420p")
        ctx.time_base = Fraction(1, fps)
        ctx.framerate = Fraction(fps, 1)
        ctx.gop_size = max(1, fps * H264_KEYFRAME_SECONDS)
        ctx.max_b_frames = 0

        if name == "libx264":
            # >1 thread = sliced threading (zerolatency): one frame is split into
            # slices that are encoded in parallel, so latency drops too.
            ctx.thread_count = max(1, threads)
            self.yuv = np.empty((height * 3 // 2, width), np.uint8)
            maxrate = max(500, int(H264_MAX_KBPS * BITRATE_SCALE))
            ctx.options = {
                "preset": "ultrafast",
                "tune": "zerolatency",
                "profile": "baseline",
                "crf": str(crf),
                "forced-idr": "1",
                "x264-params": (
                    f"keyint={ctx.gop_size}:min-keyint={ctx.gop_size}:scenecut=0:"
                    f"repeat-headers=1:vbv-maxrate={maxrate}:"
                    f"vbv-bufsize={maxrate // fps * 2}"
                ),
            }
        else:
            ctx.bit_rate = int(min(H264_MAX_KBPS, 8000) * BITRATE_SCALE) * 1000
            options = {} if minimal else dict(HW_OPTIONS.get(name, {}))
            if baseline:
                options["profile"] = HW_PROFILE.get(name, "baseline")
            ctx.options = options

        ctx.open()
        self.ctx = ctx
        self.extradata = bytes(ctx.extradata) if ctx.extradata else b""

    def encode(self, bgr, key=False):
        """Returns a list of (bytes, is_keyframe). PyAV converts bgr24 to the
        pixel format the encoder wants (nv12 for QSV/AMF)."""
        if self.name == "libx264":
            # OpenCV's SIMD converter is faster than FFmpeg's generic scaler on slow CPUs.
            cv2.cvtColor(bgr, cv2.COLOR_BGR2YUV_I420, dst=self.yuv)
            frame = self.av.VideoFrame.from_ndarray(self.yuv, format="yuv420p")
        else:
            frame = self.av.VideoFrame.from_ndarray(bgr, format="bgr24")
        frame.pts = self.pts
        self.pts += 1
        if key:
            frame.pict_type = self.picture_i
        return [(bytes(packet), bool(packet.is_keyframe))
                for packet in self.ctx.encode(frame)]

# H264-END


_encoder_choice = None      # (name, baseline, minimal, threads), decided once per run


def benchmark_frames(count=30):
    """Desktop-like test pictures: text plus a moving block."""
    frames = []
    for i in range(count):
        img = np.full((HEIGHT, WIDTH, 3), 235, np.uint8)
        for row in range(0, HEIGHT, 24):
            cv2.putText(img, f"desktop text line {row}", (10, row + 16),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, (20, 20, 20), 1)
        cv2.rectangle(img, (i * 20 % 700, 200), (i * 20 % 700 + 80, 260), (200, 60, 60), -1)
        frames.append(img)
    return frames


def time_encoder(encoder, frames, warmup=6, count=30):
    """Average and worst-5% milliseconds per frame."""
    for i in range(warmup):
        encoder.encode(frames[i % len(frames)], key=(i == 0))
    times = []
    for i in range(count):
        start = time.perf_counter()
        encoder.encode(frames[i % len(frames)])
        times.append((time.perf_counter() - start) * 1000)
    times.sort()
    return sum(times) / len(times), times[int(len(times) * 0.95)]


def pick_thread_count(report=None):
    """Fastest x264 thread count on THIS machine. A candidate has to be at least 15%
    faster than a smaller one to win, because extra threads also cost CPU time."""
    cores = os.cpu_count() or 1
    candidates = [1] + [n for n in (2, 4) if n <= cores]
    frames = benchmark_frames()
    best_n, best_ms = 1, None

    for n in candidates:
        try:
            average, worst = time_encoder(
                H264Encoder("libx264", WIDTH, HEIGHT, FPS, H264_CRF, True, False, n), frames)
        except Exception:
            continue
        if report:
            report(n, average, worst)
        if best_ms is None or average < best_ms * 0.85:
            best_n, best_ms = n, average
    return best_n


def probe_encoder(name, baseline, minimal, threads=1):
    """(ok, reason). Opens the encoder, feeds it frames until it produces a keyframe,
    and checks that we can get SPS/PPS out of it. A GPU that is missing, busy or
    refuses the settings fails here instead of in the middle of a stream."""
    try:
        encoder = H264Encoder(name, WIDTH, HEIGHT, FPS, H264_CRF, baseline, minimal, threads)
        frame = np.zeros((HEIGHT, WIDTH, 3), np.uint8)
        for i in range(24):
            frame[:, :, 1] = (i * 9) % 255
            for data, is_key in encoder.encode(frame, key=(i == 0)):
                if is_key:
                    if extract_config(encoder.extradata, data, WIDTH, HEIGHT) is None:
                        return False, "no SPS/PPS in the stream"
                    return True, ""
        return False, "no keyframe produced"
    except Exception as error:
        return False, str(error).split("\n")[0][:70]


def default_thread_count():
    """Half the logical cores (they are usually hyper-threads), between 1 and 4. Measuring at
    start-up gave different answers on every run because the PC is busy at that moment."""
    return min(4, max(1, (os.cpu_count() or 2) // 2))


def cpu_threads():
    return ENCODER_THREADS if ENCODER_THREADS > 0 else default_thread_count()


def select_encoder():
    if ENCODER == "auto":
        names = list(HW_ENCODERS) + ["libx264"]
    elif ENCODER == "libx264":
        names = ["libx264"]
    else:
        names = [ENCODER, "libx264"]

    for name in names:
        # strictest settings first, then relax: profile, then all tuning options
        attempts = [(True, False)] if name == "libx264" else [(True, False), (False, False), (False, True)]
        reason = ""
        for baseline, minimal in attempts:
            ok, reason = probe_encoder(name, baseline, minimal)
            if ok:
                threads = cpu_threads() if name == "libx264" else 1
                return (name, baseline, minimal, threads)
        print(f"Encoder {name}: not usable ({reason})")

    raise RuntimeError("No H.264 encoder could be opened. Install PyAV: pip install av")


def create_encoder():
    global _encoder_choice
    if _encoder_choice is None:
        _encoder_choice = select_encoder()
    name, baseline, minimal, threads = _encoder_choice
    encoder = H264Encoder(name, WIDTH, HEIGHT, FPS, H264_CRF, baseline, minimal, threads)
    if name == "libx264":
        print(f"H.264 encoder: libx264 (CPU, {threads} thread{'s' if threads != 1 else ''})")
    else:
        print(f"H.264 encoder: {name} (GPU)")
    return encoder


def fall_back_to_cpu_encoder():
    global _encoder_choice
    _encoder_choice = ("libx264", True, False, cpu_threads())


def benchmark_encoders():
    """python sender.py --list-encoders [--boost on]

    Measures what this PC can do, with the same power settings the real run uses,
    so two runs (with and without --boost on) show whether priority matters here."""
    print(f"Testing at {WIDTH}x{HEIGHT}, {FPS} FPS target | CPU cores: {os.cpu_count()}")
    apply_power_settings()
    try:
        import av
    except ImportError:
        print("PyAV is not installed:  pip install av")
        return

    # --- the per-frame work that is NOT the encoder ---
    big = np.random.randint(0, 255, (768, 1280, 3), dtype=np.uint8)
    small = np.empty((HEIGHT, WIDTH, 3), np.uint8)
    yuv = np.empty((HEIGHT * 3 // 2, WIDTH), np.uint8)

    def measure(function, runs=40):
        function()
        start = time.perf_counter()
        for _ in range(runs):
            function()
        return (time.perf_counter() - start) * 1000 / runs

    resize_ms = measure(lambda: cv2.resize(big, (WIDTH, HEIGHT), dst=small))
    convert_ms = measure(lambda: cv2.cvtColor(small, cv2.COLOR_BGR2YUV_I420, dst=yuv))
    print(f"  resize 1280x768 -> {WIDTH}x{HEIGHT}: {resize_ms:5.1f} ms")
    print(f"  colour conversion:        {convert_ms:5.1f} ms")

    # --- encoders ---
    frames = benchmark_frames()
    best_encode = None
    for name in list(HW_ENCODERS) + ["libx264"]:
        label = {"h264_nvenc": "NVIDIA", "h264_qsv": "Intel Quick Sync",
                 "h264_amf": "AMD", "libx264": "CPU"}[name]
        try:
            av.codec.Codec(name, "w")
        except Exception:
            print(f"  {name:11s} ({label}): not included in this PyAV build")
            continue

        settings = None
        reason = ""
        attempts = [(True, False)] if name == "libx264" else [(True, False), (False, False), (False, True)]
        for baseline, minimal in attempts:
            ok, reason = probe_encoder(name, baseline, minimal)
            if ok:
                settings = (baseline, minimal)
                break
        if settings is None:
            print(f"  {name:11s} ({label}): not usable - {reason}")
            continue

        if name == "libx264":
            def report(threads, average, worst):
                print(f"  libx264 (CPU) with {threads} thread{'s' if threads != 1 else ' '}: "
                      f"avg {average:5.1f} ms | worst 5% {worst:5.1f} ms")
                nonlocal best_encode
                if best_encode is None or average < best_encode:
                    best_encode = average
            fastest = pick_thread_count(report)
            default = default_thread_count()
            print(f"  -> fastest here: {fastest} thread{'s' if fastest != 1 else ''} | "
                  f"automatic setting uses: {default}"
                  + ("" if fastest == default else f"  (to use {fastest}: --encoder-threads {fastest})"))
        else:
            encoder = H264Encoder(name, WIDTH, HEIGHT, FPS, H264_CRF, *settings)
            average, worst = time_encoder(encoder, frames)
            print(f"  {name:11s} ({label}): works | avg {average:5.1f} ms | worst 5% {worst:5.1f} ms")
            if best_encode is None or average < best_encode:
                best_encode = average

    # --- what that means ---
    if best_encode is not None:
        # capture+resize runs in one thread, convert+encode in another
        stage = max(resize_ms + 3.0, convert_ms + best_encode)       # +3: screen capture itself
        limit = 1000.0 / stage
        usable = [f for f in (60, 30, 24, 20, 15) if f <= limit * 0.85] or [15]
        print(f"This PC can probably sustain about {limit:.0f} FPS. "
              f"Suggested setting: {usable[0]} FPS (--fps {usable[0]})")
    try:
        print("Automatic mode would use:", select_encoder()[0])
    except RuntimeError as error:
        print(error)
    release_boost()


# --------------------------------------------------
# ADAPTIVE QUALITY
# --------------------------------------------------
# Watches what the tablet and this PC report once a second and moves along a ladder of
# steps (frame rate, quality, bitrate cap):
#   - congested (latency high, frames dropped, encoder or link too slow) for 3 seconds
#     in a row -> one step down
#   - calm for 15 seconds in a row -> one step up. If that step up has to be undone
#     within a minute, the next wait is doubled (no ping-pong).
# "Latency" is the same estimate the stats line shows. The first seconds after connecting
# measure what is normal for THIS PC and tablet, and the limits are raised if needed.
# A quality change re-creates the encoder (the tablet restarts its decoder: a short blink).
# A frame-rate change only skips frames and is invisible.
# ADAPTIVE-BEGIN

class AdaptiveQuality:

    TICK_SECONDS = 1.0
    WARMUP_TICKS = 8
    DOWN_AFTER = 3
    UP_AFTER = 15
    MIN_DOWN_GAP = 4.0
    MIN_UP_GAP = 20.0
    MAX_CRF = 38

    def __init__(self, base_fps, base_crf, latency_ms):
        self.base_fps = max(1, int(base_fps))
        self.base_crf = int(base_crf)
        self.configured_high = float(latency_ms)
        self.ladder = self._build_ladder()
        self.lock = threading.Lock()
        self.encoder_dirty = threading.Event()
        self.reset()

    def _build_ladder(self):
        f, c = self.base_fps, self.base_crf
        steps = [(f, c, 1.0),
                 (f, c + 3, 0.75),
                 (min(f, 24), c + 3, 0.75),
                 (min(f, 24), c + 6, 0.55),
                 (min(f, 15), c + 8, 0.40)]
        ladder = []
        for fps, crf, scale in steps:
            step = (fps, min(self.MAX_CRF, crf), scale)
            if not ladder or step != ladder[-1]:
                ladder.append(step)
        return ladder

    @staticmethod
    def _empty():
        return {"frames": 0, "pipe": 0.0, "encode": 0.0, "send": 0.0}

    def reset(self):
        """A new connection starts from the best step and measures the baseline again.
        The caller creates the encoder right afterwards, so nothing is marked dirty."""
        global H264_CRF, BITRATE_SCALE
        with self.lock:
            self.acc = self._empty()
        self.level = 0
        self.credit = 1.0
        self.warmup = []
        self.high = self.configured_high
        self.low = self.configured_high * 0.5
        self.congested_ticks = 0
        self.healthy_ticks = 0
        self.up_wait = self.UP_AFTER
        self.last_change = time.monotonic()
        self.last_up = None
        self.last_stats_time = 0.0
        self.recent_drops = 0
        _fps, H264_CRF, BITRATE_SCALE = self.ladder[0]
        self.encoder_dirty.clear()

    @property
    def send_fps(self):
        return self.ladder[self.level][0]

    def consume_dirty(self):
        if self.encoder_dirty.is_set():
            self.encoder_dirty.clear()
            return True
        return False

    # ---- called from the stream thread ----

    def admit(self, gap):
        """Frame-rate step: True if this captured frame should be encoded and sent.
        gap = seconds since the last frame that was sent. After a pause the first frame always
        goes out at once, so a lower frame rate never adds delay to a single change."""
        fps = self.send_fps
        if fps >= self.base_fps:
            return True
        if gap > 2.5 / fps:
            self.credit = 1.0
        self.credit = min(2.0, self.credit + fps / self.base_fps)
        if self.credit >= 1.0:
            self.credit -= 1.0
            return True
        return False

    def record(self, pipe_ms, encode_ms, send_ms):
        with self.lock:
            acc = self.acc
            acc["frames"] += 1
            acc["pipe"] += pipe_ms
            acc["encode"] += encode_ms
            acc["send"] += send_ms

    # ---- called from the controller thread, once per TICK_SECONDS ----

    def tick(self):
        with self.lock:
            acc, self.acc = self.acc, self._empty()
        frames = acc["frames"]
        if frames < 3:
            return                                  # idle screen: nothing to judge
        now = time.monotonic()
        interval = 1000.0 / self.send_fps           # milliseconds per frame at this step
        pipe = acc["pipe"] / frames
        encode = acc["encode"] / frames
        send = acc["send"] / frames

        fresh = now - tablet_stats["time"] < 6.0
        decoder = tablet_stats["latency_ms"] if fresh else 0.0
        estimate = pipe + last_rtt_ms / 2.0 + decoder
        if fresh and tablet_stats["time"] != self.last_stats_time:
            self.last_stats_time = tablet_stats["time"]
            self.recent_drops = tablet_stats["dropped"]     # per report interval, held until the next
        elif not fresh:
            self.recent_drops = 0
        drops = self.recent_drops

        busy = encode > 0.85 * interval or send > 0.6 * interval or drops >= 5
        slow = False
        if self.warmup is not None:
            if not busy:
                self.warmup.append(estimate)
            if len(self.warmup) >= self.WARMUP_TICKS:
                base = sorted(self.warmup)[len(self.warmup) // 2]
                self.high = max(self.configured_high, base * 1.8 + 25.0)
                self.low = min(self.high * 0.8, max(self.configured_high * 0.5, base * 1.25 + 10.0))
                self.warmup = None
                print(f"Adaptive: normal delay here is {base:.0f} ms "
                      f"(slow above {self.high:.0f} ms, calm below {self.low:.0f} ms)")
        else:
            slow = estimate > self.high

        congested = slow or busy
        healthy = (self.warmup is None and not busy and estimate < self.low
                   and encode < 0.5 * interval and send < 0.3 * interval and drops == 0)

        if congested:
            self.congested_ticks += 1
            self.healthy_ticks = 0
        elif healthy:
            self.healthy_ticks += 1
            self.congested_ticks = 0
        else:
            self.congested_ticks = 0
            self.healthy_ticks = 0

        top = len(self.ladder) - 1
        if (congested and self.congested_ticks >= self.DOWN_AFTER and self.level < top
                and now - self.last_change >= self.MIN_DOWN_GAP):
            if self.last_up is not None and now - self.last_up < 60.0:
                self.up_wait = min(120, self.up_wait * 2)       # that step up did not hold
            if drops >= 5:
                reason = f"{drops} frames dropped"
            elif slow:
                reason = f"delay {estimate:.0f} ms"
            elif encode > 0.85 * interval:
                reason = "the PC cannot encode fast enough"
            else:
                reason = "the link is too slow"
            self._set_level(self.level + 1, reason, now)
        elif (self.healthy_ticks >= self.up_wait and self.level > 0
                and now - self.last_change >= self.MIN_UP_GAP):
            self.last_up = now
            self._set_level(self.level - 1, "calm again", now)
        elif now - self.last_change > 300.0:
            self.up_wait = self.UP_AFTER                        # stable for a long time

    def _set_level(self, level, reason, now):
        global H264_CRF, BITRATE_SCALE
        _fps, old_crf, old_scale = self.ladder[self.level]
        self.level = level
        fps, crf, scale = self.ladder[level]
        H264_CRF, BITRATE_SCALE = crf, scale
        if (crf, scale) != (old_crf, old_scale):
            self.encoder_dirty.set()
        self.last_change = now
        self.congested_ticks = 0
        self.healthy_ticks = 0
        print(f"Adaptive: step {level}/{len(self.ladder) - 1} - {fps} FPS, "
              f"quality {crf} ({reason})")

# ADAPTIVE-END


def adaptive_worker(controller):
    while not stop_event.wait(controller.TICK_SECONDS):
        try:
            controller.tick()
        except Exception as error:
            print("Adaptive quality problem (ignored):", error)


# --------------------------------------------------
# TOUCH RECEIVER
# --------------------------------------------------

last_rx_time = 0.0


def recv_exact(sock, size):
    data = bytearray()

    while len(data) < size and not stop_event.is_set():
        try:
            chunk = sock.recv(size - len(data))
        except socket.timeout:
            # The tablet sends a ping every second, so silence means a dead link.
            if time.monotonic() - last_rx_time > RX_TIMEOUT_SECONDS:
                print("Tablet stopped responding.")
                return None
            continue
        if not chunk:
            return None
        data.extend(chunk)

    return bytes(data) if len(data) == size else None


def touch_reader_worker(sock):
    global last_rx_time, last_rtt_ms
    last_rx_time = time.monotonic()
    print("Touch reader started.")

    try:
        while not stop_event.is_set():
            packet = recv_exact(sock, TOUCH_PACKET.size)
            if packet is None:
                break

            last_rx_time = time.monotonic()
            magic, action, pointer_id, _reserved, x, y = TOUCH_PACKET.unpack(packet)

            if magic != b"TCH1":
                # Stream is out of sync; drop the connection so the sender reconnects.
                print("Invalid touch packet, resetting connection:", magic)
                sock.close()
                break

            if action == TOUCH_HELLO:
                if x >= 64 and y >= 64:             # the newer app reports its screen size
                    tablet_info["size"] = (int(x), int(y))
                hello_event.set()
                print("Touch channel ready: Android handshake received.")
                continue

            if action == TOUCH_PING:
                continue

            if action == TOUCH_STATS:
                tablet_stats.update(fps=y, latency_ms=x, dropped=pointer_id,
                                    time=time.monotonic())
                continue

            if action == TOUCH_PONG:
                sent = ping_times.pop(int(round(x)), None)
                if sent is not None:
                    last_rtt_ms = (time.perf_counter() - sent) * 1000
                continue

            if action == TOUCH_KEYFRAME:
                force_keyframe.set()        # the tablet needs a fresh keyframe
                continue

            if gesture_handler is not None:
                try:
                    gesture_handler.handle(action, pointer_id, x, y)
                except OSError as error:
                    report_input_error(error)
                    gesture_handler.abort()

            if DEBUG_TOUCH and action != TOUCH_MOVE:
                print(f"Touch RX | {TOUCH_NAMES.get(action, action)} | "
                      f"Pointer {pointer_id} | X {x:.4f} | Y {y:.4f}")

    except OSError as error:
        if not stop_event.is_set():
            print("Touch reader error:", error)

    finally:
        if gesture_handler is not None:
            gesture_handler.handle_cancel()
        try:
            sock.close()        # makes the stream thread notice and reconnect right away
        except OSError:
            pass
        print("Touch reader stopped.")


# --------------------------------------------------
# STREAMING (encode + send in one thread)
# --------------------------------------------------
# Encoding and sending happen back to back. If the link is slow, sendall()
# blocks, we simply take a newer capture afterwards: frames are dropped
# BEFORE encoding, so the H.264 stream is always decodable and latency
# cannot build up.

def send_packet(sock, packet_type, data, flags=0):
    sock.sendall(VIDEO_HEADER.pack(len(data), packet_type, flags, 0) + data)


def apply_tablet_size():
    """AUTO_SIZE: use the screen size the tablet reported in its HELLO packet.
    Capped at 1280 wide (CPU cost), and kept even because H.264 needs even sizes.
    An old app reports nothing: then the configured WIDTH x HEIGHT stays."""
    global WIDTH, HEIGHT
    size = tablet_info["size"]
    if not size:
        return
    scale = min(1.0, 1280.0 / size[0])
    width = max(64, int(size[0] * scale) // 2 * 2)
    height = max(64, int(size[1] * scale) // 2 * 2)
    if (width, height) != (WIDTH, HEIGHT):
        print(f"Using the tablet's screen size: {width}x{height}")
        WIDTH, HEIGHT = width, height


def stream_worker():
    raise_thread_priority()
    sock = None
    encoder = None
    config_sent = False
    last_generation = 0
    last_encode_time = 0.0
    last_ping = 0.0
    ping_seq = 0
    min_interval = 0.5 / FPS    # only guards against a capture burst; DXcam already paces to FPS

    while not stop_event.is_set():

        if sock is None:
            sock = connect_receiver()
            if sock is None:
                break
            hello_event.clear()                 # BEFORE the reader thread starts
            tablet_info["size"] = None
            threading.Thread(target=touch_reader_worker, args=(sock,),
                             daemon=True, name="TouchReader").start()
            if AUTO_SIZE and hello_event.wait(1.5):
                apply_tablet_size()
            if adaptive is not None:
                adaptive.reset()                # start from the best step on a new connection
            if CODEC == "h264":
                encoder = create_encoder()      # fresh encoder = SPS/PPS + IDR first
            config_sent = False
            force_keyframe.clear()
            with condition:
                last_generation = frame_generation
            ping_times.clear()
            control_event.set()                 # tell the new connection the touch state

        if adaptive is not None and CODEC == "h264" and adaptive.consume_dirty():
            try:
                encoder = create_encoder()      # new quality step: new SPS/PPS, decoder restarts
                config_sent = False
                force_keyframe.set()
            except Exception as error:
                print("Adaptive: could not change the quality (keeping the current one):", error)

        with condition:
            while frame_generation == last_generation and not stop_event.is_set():
                condition.wait(timeout=0.5)
            if stop_event.is_set():
                break
            frame = latest_frame
            frame_time = latest_frame_time
            generation = frame_generation

        skipped = generation - last_generation - 1
        last_generation = generation

        now = time.perf_counter()
        if now - last_encode_time < min_interval:
            with stats_lock:
                stats["skipped"] += 1
            continue
        if adaptive is not None and not adaptive.admit(now - last_encode_time):
            with stats_lock:
                stats["skipped"] += 1
            continue
        last_encode_time = now

        try:
            encode_start = time.perf_counter()

            if CODEC == "jpeg":
                ok, encoded = cv2.imencode(".jpg", frame,
                                           [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
                units = [(encoded.tobytes(), False)] if ok else []
            else:
                key = force_keyframe.is_set()
                if key:
                    force_keyframe.clear()
                try:
                    units = encoder.encode(frame, key)
                except Exception as error:
                    if encoder.name == "libx264":
                        raise RuntimeError(f"Encoder failed: {error}")
                    print(f"GPU encoder {encoder.name} failed ({error}); switching to the CPU encoder")
                    fall_back_to_cpu_encoder()
                    encoder = create_encoder()
                    config_sent = False      # new SPS/PPS: the tablet restarts its decoder
                    units = []

            encode_ms = (time.perf_counter() - encode_start) * 1000

            send_start = time.perf_counter()
            sent_bytes = 0

            for data, is_key in units:
                if CODEC == "jpeg":
                    send_packet(sock, PKT_JPEG, data)
                else:
                    if not config_sent:
                        if not is_key:
                            continue            # cannot start mid-GOP
                        config = extract_config(encoder.extradata, data, WIDTH, HEIGHT)
                        if config is None:
                            raise RuntimeError("Encoder produced no SPS/PPS")
                        send_packet(sock, PKT_CONFIG, config)
                        config_sent = True
                    send_packet(sock, PKT_H264, data,
                                FLAG_KEYFRAME if is_key else 0)
                sent_bytes += len(data)

            sent_at = time.perf_counter()
            send_ms = (sent_at - send_start) * 1000

            if control_event.is_set():
                control_event.clear()
                send_packet(sock, PKT_CONTROL, bytes([CONTROL_TOUCH, 1 if TOUCH_ENABLED else 0]))

            # Once a second: measure the round trip PC -> adb -> tablet -> PC.
            if time.monotonic() - last_ping >= 1.0:
                last_ping = time.monotonic()
                ping_seq += 1
                if len(ping_times) > 16:
                    ping_times.clear()
                ping_times[ping_seq] = time.perf_counter()
                send_packet(sock, PKT_PING, struct.pack(">I", ping_seq))

            if adaptive is not None:
                adaptive.record((sent_at - frame_time) * 1000, encode_ms, send_ms)

            with stats_lock:
                stats["pipe_ms"] += (sent_at - frame_time) * 1000
                stats["encoded"] += 1
                stats["sent"] += len(units)
                stats["bytes"] += sent_bytes
                stats["encode_ms"] += encode_ms
                stats["send_ms"] += send_ms
                stats["skipped"] += max(0, skipped)

        except OSError as error:
            code = getattr(error, "winerror", None) or error.errno
            if code in (9, 10038, 10053, 10054, 10058):
                print("Connection to the tablet lost.")
            else:
                print("Transmission interrupted:", error)
            sock.close()
            sock = None
            stop_event.wait(1.0)
            wait_for_link(quiet=True)

        except RuntimeError as error:
            print("Stream error:", error)
            fatal_exit.set()
            stop_event.set()

    if sock is not None:
        sock.close()


# --------------------------------------------------
# STATS
# --------------------------------------------------
# Pipe = capture -> fully sent (PC side). RTT = PC -> tablet -> PC over USB.
# CPU is relative to ONE core (100% = one core fully busy).

def report_stats():
    previous = time.perf_counter()
    previous_cpu = process_cpu_seconds()

    while not stop_event.wait(2):
        now = time.perf_counter()
        elapsed = now - previous
        previous = now

        cpu_now = process_cpu_seconds()
        cpu = (cpu_now - previous_cpu) / elapsed * 100.0
        previous_cpu = cpu_now

        with stats_lock:
            v = stats.copy()
            for key in stats:
                stats[key] = 0

        def avg(total, count):
            return total / count if count else 0

        pipe = avg(v['pipe_ms'], v['encoded'])
        if time.monotonic() - tablet_stats["time"] < 6.0:
            decoder = tablet_stats["latency_ms"]
            tablet = (f"Tablet {tablet_stats['fps']:.0f} FPS, decoder {decoder:.0f} ms | "
                      f"Est. latency {pipe + last_rtt_ms / 2 + decoder:.0f} ms | ")
        else:
            tablet = "Tablet: no stats (old app?) | "

        print(f"Capture {v['captured'] / elapsed:.1f} | "
              f"Encode {v['encoded'] / elapsed:.1f} | "
              f"Sent {v['sent'] / elapsed:.1f} FPS | "
              f"Prep {avg(v['prep_ms'], v['captured']):.1f} ms | "
              f"Encode {avg(v['encode_ms'], v['encoded']):.1f} ms | "
              f"Send {avg(v['send_ms'], v['encoded']):.1f} ms | "
              f"Pipe {avg(v['pipe_ms'], v['encoded']):.0f} ms | "
              f"RTT {last_rtt_ms:.0f} ms | " + tablet +
              f"{v['bytes'] * 8 / elapsed / 1e6:.2f} Mbit/s | "
              f"CPU {cpu:.0f}% | RAM {process_memory_mb():.0f} MB | "
              f"Skipped {v['skipped']}" +
              (f" | Step {adaptive.level}/{len(adaptive.ladder) - 1}" if adaptive is not None else ""))


# --------------------------------------------------
# OUTPUT DETECTION
# --------------------------------------------------

P280_MODES = {(1280, 768), (480, 800), (800, 480), (768, 1280)}

OUTPUT_PATTERN = re.compile(
    r"Device\[(\d+)\]\s*Output\[(\d+)\]\s*:\s*Res\s*:\s*\(\s*(\d+)\s*,\s*(\d+)\s*\)"
)


def list_outputs():
    info = dxcam.output_info()
    rows = [tuple(int(v) for v in m.groups()) for m in OUTPUT_PATTERN.finditer(info)]
    return info, rows


OUTPUT_DETAIL = re.compile(r"Device\[(\d+)\]\s*Output\[(\d+)\]\s*:(.*)")
SPEC_PATTERN = re.compile(r"^(\d+):(\d+):(\d+)x(\d+):([01])$")


def describe_outputs(info=None):
    """One dict per DXGI output: device, output, width, height, rotation, primary."""
    if info is None:
        info = dxcam.output_info()
    details = []
    for line in info.splitlines():
        match = OUTPUT_DETAIL.search(line)
        resolution = re.search(r"Res\s*:\s*\(\s*(\d+)\s*,\s*(\d+)\s*\)", line)
        if not match or not resolution:
            continue
        rotation = re.search(r"Rot\s*:\s*(\d+)", line)
        primary = re.search(r"Primary\s*:\s*(True|False)", line, re.I)
        details.append({
            "device": int(match.group(1)), "output": int(match.group(2)),
            "width": int(resolution.group(1)), "height": int(resolution.group(2)),
            "rotation": int(rotation.group(1)) if rotation else 0,
            "primary": bool(primary and primary.group(1).lower() == "true"),
        })
    return details


def windows_monitors():
    """Name, position and size of every monitor as Windows sees them."""
    found = []

    def callback(hmonitor, hdc, rect, data):
        info = MONITORINFOEX()
        info.cbSize = ctypes.sizeof(info)
        if user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
            r = info.rcMonitor
            found.append({"name": info.szDevice, "left": r.left, "top": r.top,
                          "width": r.right - r.left, "height": r.bottom - r.top,
                          "primary": bool(info.dwFlags & 1)})
        return True

    user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(callback), 0)
    return found


def list_screens():
    """What the tray shows in 'Screen to mirror'. Position and Windows name are attached
    when the DXGI output can be matched to exactly one monitor."""
    try:
        monitors = windows_monitors()
    except Exception:
        monitors = []

    screens = []
    for detail in describe_outputs():
        width, height = detail["width"], detail["height"]
        sizes = {(width, height), (height, width)} if detail["rotation"] in (90, 270) else {(width, height)}
        matches = [m for m in monitors
                   if (m["width"], m["height"]) in sizes and m["primary"] == detail["primary"]]

        screen = dict(detail)
        screen["tablet_like"] = (width, height) in P280_MODES
        screen.update(name=None, left=None, top=None)
        if len(matches) == 1:
            screen.update(name=matches[0]["name"], left=matches[0]["left"], top=matches[0]["top"])
        screens.append(screen)
    return screens


def parse_screen_spec(spec):
    match = SPEC_PATTERN.match((spec or "").strip())
    if not match:
        return None
    device, output, width, height, primary = match.groups()
    return {"device": int(device), "output": int(output), "width": int(width),
            "height": int(height), "primary": primary == "1"}


def find_screen(spec, details):
    """The screen the user picked, even if Windows renumbered the outputs since: first the
    same index, then the one with the same size and role, then the only one of that size."""
    same_size = [d for d in details if (d["width"], d["height"]) == (spec["width"], spec["height"])]
    exact = [d for d in same_size if (d["device"], d["output"]) == (spec["device"], spec["output"])]
    if exact:
        return exact[0]
    same_role = [d for d in same_size if d["primary"] == spec["primary"]]
    if len(same_role) == 1:
        return same_role[0]
    return same_size[0] if len(same_size) == 1 else None


def find_p280_output():
    _info, rows = list_outputs()
    for device, output, width, height in rows:
        if (width, height) in P280_MODES:
            return device, output, (width, height)
    return None


def resolve_output_selection():
    info, rows = list_outputs()

    if SCREEN and DEVICE_IDX is None and OUTPUT_IDX is None:
        spec = parse_screen_spec(SCREEN)
        chosen = find_screen(spec, describe_outputs(info)) if spec else None
        if chosen:
            if spec and (chosen["device"], chosen["output"]) != (spec["device"], spec["output"]):
                print(f"The screen you picked is now device {chosen['device']}, output "
                      f"{chosen['output']} (Windows renumbered it): using it.")
            return chosen["device"], chosen["output"], (chosen["width"], chosen["height"])
        print(f"The screen picked in the tray ({SCREEN}) is not available any more: "
              f"using automatic detection.")

    if DEVICE_IDX is None and OUTPUT_IDX is None:
        found = find_p280_output()
        if found is None:
            raise RuntimeError("No P280-compatible DXGI output found.\n" + info)
        return found

    candidates = rows
    if DEVICE_IDX is not None:
        candidates = [r for r in candidates if r[0] == DEVICE_IDX]
    if OUTPUT_IDX is not None:
        candidates = [r for r in candidates if r[1] == OUTPUT_IDX]
    elif DEVICE_IDX is not None:
        candidates = [r for r in candidates if (r[2], r[3]) in P280_MODES]

    if len(candidates) != 1:
        raise RuntimeError(
            "Could not uniquely resolve the DXcam output.\n"
            f"DEVICE_IDX: {DEVICE_IDX}\nOUTPUT_IDX: {OUTPUT_IDX}\n"
            f"Candidates: {candidates}\n\n"
            "Specify both --device and --output if necessary.\n\n"
            f"Available outputs:\n{info}"
        )

    device, output, width, height = candidates[0]
    return device, output, (width, height)


def parse_args():
    parser = argparse.ArgumentParser(
        description="Send the P280 virtual monitor to the tablet over USB.")
    parser.add_argument("--version", action="store_true", help="print the version and exit")
    parser.add_argument("--list", action="store_true",
                        help="print the DXGI outputs DXcam can see and exit")
    parser.add_argument("--device", type=int, help="DXGI adapter index")
    parser.add_argument("--output", type=int, help="DXGI output index")
    parser.add_argument("--rotation", choices=["auto", "ccw", "cw", "none"],
                        help="override ROTATION")
    parser.add_argument("--quality", type=int, help="JPEG quality (--codec jpeg only)")
    parser.add_argument("--codec", choices=["h264", "jpeg"], help="video codec (default h264)")
    parser.add_argument("--list-encoders", action="store_true",
                        help="test which H.264 encoders (CPU / Intel / NVIDIA / AMD) work and how fast")
    parser.add_argument("--encoder",
                        help="auto (default: GPU if available) | libx264 | h264_nvenc | h264_qsv | h264_amf")
    parser.add_argument("--fps", type=int, help="capture/send frame rate (default 30)")
    parser.add_argument("--crf", type=int, help="H.264 quality, lower = sharper (default 23)")
    parser.add_argument("--encoder-threads", type=int,
                        help="CPU encoder threads (default 0 = automatic, half the logical cores)")
    parser.add_argument("--power-throttling", choices=["on", "off"],
                        help="'off' (default) opts out of Windows efficiency-mode throttling")
    parser.add_argument("--list-screens-json", action="store_true",
                        help="print the screens that can be mirrored as JSON (used by the tray) and exit")
    parser.add_argument("--touch", choices=["on", "off"], help="off = view only (default on)")
    parser.add_argument("--input-mode", choices=["mouse", "touch"],
                        help="touch = Windows touch injection (default), mouse = mouse emulation")
    parser.add_argument("--boost", choices=["on", "off"],
                        help="high process priority (default off)")
    parser.add_argument("--capture-mode", choices=["video", "grab"],
                        help="video = DXcam thread (default), grab = paced loop, lowest CPU")
    parser.add_argument("--cursor", choices=["on", "off"], help="draw the mouse pointer (default on)")
    parser.add_argument("--cursor-scale", type=float, help="pointer size multiplier (default 1.5)")
    parser.add_argument("--auto-size", choices=["on", "off"],
                        help="on = use the tablet's own screen size (needs the newer app)")
    parser.add_argument("--adaptive", choices=["on", "off"],
                        help="on = lower quality / frame rate when latency rises, restore when calm (H.264)")
    parser.add_argument("--connection", choices=["usb", "wifi"],
                        help="usb = adb + cable (default), wifi = over the network, no USB debugging")
    parser.add_argument("--wifi-host", help="the tablet's IP address (Wi-Fi mode)")
    parser.add_argument("--wifi-pin", help="the PIN shown on the tablet (Wi-Fi mode)")
    parser.add_argument("--adb", help="path to adb.exe")
    parser.add_argument("--serial", help="adb serial of the tablet (see `adb devices`), if several are attached")
    parser.add_argument("--control-stdin", action="store_true",
                        help="stop when 'quit' arrives on stdin or stdin closes (used by tray.py)")
    parser.add_argument("--config", help="path to a JSON config file (default: sender_config.json)")
    parser.add_argument("--write-config", action="store_true",
                        help="save the current settings to the config file and exit")
    parser.add_argument("--debug-touch", action="store_true",
                        help="print every touch packet received")
    return parser.parse_args()


# --------------------------------------------------
# LAUNCHER CONTROL
# --------------------------------------------------
# tray.py starts this script with --control-stdin and stops it by sending
# "quit" (or by closing the pipe, so we never outlive the launcher).
# STDIN-CONTROL-BEGIN

def fall_back_to_mouse(error_code):
    """Touch injection was refused (older Windows, policy, elevated foreground...)."""
    global gesture_handler
    print(f"Windows touch injection failed (error {error_code}); using mouse emulation instead.")
    gesture_handler = TouchGestureHandler(mouse_controller)


class NullInput:
    """View only: touches still arrive, but nothing is sent to Windows."""

    def handle(self, *args):
        pass

    def handle_cancel(self):
        pass

    def abort(self):
        pass

    def reset(self):
        pass


def set_touch_enabled(enabled):
    """Switch touch on/off while streaming (tray -> stdin), and tell the tablet."""
    global TOUCH_ENABLED, gesture_handler
    TOUCH_ENABLED = enabled
    old, gesture_handler = gesture_handler, None
    if old is not None:
        try:
            old.handle_cancel()                 # lift any finger that is down
        except Exception:
            pass
    if mouse_controller is not None:
        gesture_handler = create_input_handler(mouse_controller)
    control_event.set()


def create_input_handler(mouse):
    if not TOUCH_ENABLED:
        print("Input: off (view only)")
        return NullInput()
    if INPUT_MODE == "touch":
        try:
            handler = TouchInjector(mouse, on_failure=fall_back_to_mouse)
            print("Input: Windows touch injection")
            return handler
        except (OSError, AttributeError) as error:
            print(f"Windows touch injection is not available ({error}); using mouse emulation.")
    handler = TouchGestureHandler(mouse)
    mouse.release_buttons()
    print("Input: mouse emulation")
    return handler


def stdin_control_worker():
    """Commands from the tray, one per line: quit | touch on | touch off"""
    try:
        for line in sys.stdin:
            command = line.strip().lower()
            if command == "quit":
                break
            if command in ("touch on", "touch off"):
                set_touch_enabled(command == "touch on")
    except (OSError, ValueError):
        pass
    stop_event.set()

# STDIN-CONTROL-END


# --------------------------------------------------
# MAIN
# --------------------------------------------------

def main():
    global ROTATION, JPEG_QUALITY, DEVICE_IDX, OUTPUT_IDX, ADB, DEBUG_TOUCH
    global CODEC, ENCODER, FPS, H264_CRF, CURSOR_OVERLAY, CURSOR_SCALE, cursor_overlay
    global BOOST, CAPTURE_MODE, DISABLE_POWER_THROTTLING, ENCODER_THREADS, INPUT_MODE, ADB_SERIAL
    global TOUCH_ENABLED, AUTO_SIZE, ADAPTIVE, adaptive
    global CONNECTION, WIFI_HOST, WIFI_PIN
    global mouse_controller, gesture_handler

    args = parse_args()

    if args.version:
        print(f"P280 Display sender {__version__} (protocol {PROTOCOL_VERSION})")
        return

    if args.list_screens_json:              # before anything else prints: stdout must be pure JSON
        print(json.dumps(list_screens()))
        return

    print(f"P280 Display sender {__version__} (protocol {PROTOCOL_VERSION})")

    config_path = args.config or (default_config_path()
                                  if os.path.isfile(default_config_path()) else None)
    if config_path:
        try:
            load_config(config_path)
            print("Config loaded:", config_path)
        except (OSError, ValueError) as error:
            print(f"Could not read config '{config_path}': {error}")

    if args.list:
        info, _rows = list_outputs()
        print(info)
        print("P280 candidate:", find_p280_output())
        return

    if args.rotation:
        ROTATION = args.rotation
    if args.quality is not None:
        JPEG_QUALITY = args.quality
    if args.device is not None:
        DEVICE_IDX = args.device
    if args.output is not None:
        OUTPUT_IDX = args.output
    if args.codec:
        CODEC = args.codec
    if args.encoder:
        ENCODER = args.encoder
    if args.fps:
        FPS = args.fps
    if args.crf is not None:
        H264_CRF = args.crf
    if args.power_throttling:
        DISABLE_POWER_THROTTLING = args.power_throttling == "off"
    if args.touch:
        TOUCH_ENABLED = args.touch == "on"
    if args.input_mode:
        INPUT_MODE = args.input_mode
    if args.encoder_threads is not None:
        ENCODER_THREADS = args.encoder_threads
    if args.boost:
        BOOST = args.boost == "on"
    if args.capture_mode:
        CAPTURE_MODE = args.capture_mode
    if args.cursor:
        CURSOR_OVERLAY = args.cursor == "on"
    if args.cursor_scale:
        CURSOR_SCALE = args.cursor_scale
    if args.auto_size:
        AUTO_SIZE = args.auto_size == "on"
    if args.adaptive:
        ADAPTIVE = args.adaptive == "on"
    if args.connection:
        CONNECTION = args.connection
    if args.wifi_host:
        WIFI_HOST = args.wifi_host
    if args.wifi_pin:
        WIFI_PIN = args.wifi_pin
    if args.adb:
        ADB = args.adb
    if args.serial:
        ADB_SERIAL = args.serial
    if args.debug_touch:
        DEBUG_TOUCH = True

    if args.list_encoders:
        benchmark_encoders()
        return

    if args.write_config:
        target = args.config or default_config_path()
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as handle:
            json.dump(dump_config(), handle, indent=2)
        print("Config written:", target)
        return

    if another_sender_running():
        print("Another sender is already running (check the tray icon / Task Manager).")
        return 1

    timer_enabled = False
    camera = None
    threads = []

    try:
        if ROTATION not in ("ccw", "cw", "auto", "none"):
            raise RuntimeError(f"Invalid ROTATION '{ROTATION}'.")
        if FIT_MODE not in ("letterbox", "stretch"):
            raise RuntimeError(f"Invalid FIT_MODE '{FIT_MODE}'.")
        if INPUT_MODE not in ("mouse", "touch"):
            raise RuntimeError(f"Invalid INPUT_MODE '{INPUT_MODE}'.")
        if CAPTURE_MODE not in ("video", "grab"):
            raise RuntimeError(f"Invalid CAPTURE_MODE '{CAPTURE_MODE}'.")
        if CODEC not in ("h264", "jpeg"):
            raise RuntimeError(f"Invalid CODEC '{CODEC}'.")
        if CONNECTION not in ("usb", "wifi"):
            raise RuntimeError(f"Invalid CONNECTION '{CONNECTION}'.")
        if not 1 <= FPS <= 120:
            raise RuntimeError("FPS must be between 1 and 120.")
        if not 1 <= JPEG_QUALITY <= 100:
            raise RuntimeError("JPEG_QUALITY must be between 1 and 100.")

        timer_enabled = enable_high_resolution_timer()
        apply_power_settings()
        cv2.setNumThreads(1)
        if CONNECTION == "wifi":
            if not WIFI_HOST.strip():
                raise RuntimeError("Wi-Fi mode needs the tablet's address (wifi_host in the settings).")
            if not WIFI_PIN.strip():
                raise RuntimeError("Wi-Fi mode needs the PIN shown on the tablet (wifi_pin in the settings).")
            print(f"Connection: Wi-Fi to {WIFI_HOST.strip()} (no USB debugging needed)")
        elif not wait_for_tablet():
            return

        device, output, resolution = resolve_output_selection()
        print(f"Selected DXGI output: Device {device}, Output {output}, "
              f"{resolution[0]}x{resolution[1]}")

        try:
            camera = dxcam.create(device_idx=device, output_idx=output, output_color="BGR",
                                  max_buffer_len=DXCAM_BUFFER_FRAMES)
        except TypeError:                       # a DXcam without that option
            camera = dxcam.create(device_idx=device, output_idx=output, output_color="BGR")
        if camera is None:
            raise RuntimeError("DXcam could not initialize the selected virtual display.")

        # Mouse is bound to the same output that is being captured.
        mouse_controller = WindowsMouse(camera, device, output)
        gesture_handler = create_input_handler(mouse_controller)
        if CURSOR_OVERLAY and isinstance(gesture_handler, TouchInjector):
            print("Cursor overlay: off (touch injection does not move the mouse pointer)")
        elif CURSOR_OVERLAY:
            cursor_overlay = SafeOverlay(CursorOverlay(CURSOR_SCALE))

        if CAPTURE_MODE == "video":
            camera.start(target_fps=FPS, video_mode=True)

        print(f"Output: {WIDTH}x{HEIGHT} | Rotation: {ROTATION} | Fit: {FIT_MODE}")
        codec_info = (f"H.264 {ENCODER} CRF {H264_CRF}" if CODEC == "h264"
                      else f"JPEG quality {JPEG_QUALITY}")
        print(f"{FPS} FPS | {codec_info} | capture: {CAPTURE_MODE} | priority boost: {'on' if BOOST else 'off'}")
        print("Touch input: enabled | Cursor overlay:",
              f"on (x{CURSOR_SCALE})" if cursor_overlay is not None else "off")

        if ADAPTIVE:
            if CODEC == "h264":
                adaptive = AdaptiveQuality(FPS, H264_CRF, ADAPTIVE_LATENCY_MS)
                print(f"Adaptive quality: on ({len(adaptive.ladder)} steps from {FPS} FPS / quality {H264_CRF}, "
                      f"slow above {ADAPTIVE_LATENCY_MS} ms)")
            else:
                print("Adaptive quality: works with H.264 only, so it is off")

        capture_target = capture_worker if CAPTURE_MODE == "video" else grab_capture_worker
        threads = [
            threading.Thread(target=capture_target, args=(camera,), daemon=True, name="CaptureWorker"),
            threading.Thread(target=stream_worker, daemon=True, name="StreamWorker"),
            threading.Thread(target=report_stats, daemon=True, name="StatsWorker"),
        ]
        if CAPTURE_MODE == "video":     # grab mode has no DXcam thread that could stall
            threads.append(threading.Thread(target=capture_watchdog, args=(camera,),
                                            daemon=True, name="CaptureWatchdog"))
        if adaptive is not None:
            threads.append(threading.Thread(target=adaptive_worker, args=(adaptive,),
                                            daemon=True, name="AdaptiveWorker"))
        for thread in threads:
            thread.start()

        if args.control_stdin:
            threading.Thread(target=stdin_control_worker, daemon=True,
                             name="StdinControl").start()

        while not stop_event.wait(0.5):
            if not any(t.is_alive() for t in threads[:2]):
                break

    except KeyboardInterrupt:
        print("\nStopping sender...")

    finally:
        stop_event.set()
        with condition:
            condition.notify_all()

        if gesture_handler is not None:
            try:
                gesture_handler.handle_cancel()
            except Exception as error:
                print("Touch cleanup warning:", error)

        if camera is not None:
            try:
                camera.stop()
            except Exception as error:
                print("DXcam cleanup warning:", error)

        for thread in threads:
            thread.join(timeout=2)

        release_boost()
        if timer_enabled:
            disable_high_resolution_timer()

        print("Sender stopped.")

    return 1 if fatal_exit.is_set() else None


if __name__ == "__main__":
    sys.exit(main())