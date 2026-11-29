"""
P280 virtual monitor -> tablet sender (video out, touch in).

Pipeline : DXcam capture -> fit/rotate -> JPEG -> TCP (through adb forward)
Touch in : tablet sends 16-byte TCH1 packets on the same socket -> gestures -> SendInput
"""

import argparse
import ctypes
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

ADB = r"F:\platform-tools\adb.exe"      # falls back to "adb" on PATH if missing
PORT = 27183

# None = auto-detect the P280 virtual monitor by resolution. Override with --device / --output.
DEVICE_IDX = None
OUTPUT_IDX = None

# Frame sent to the tablet (always landscape, matches the tablet screen).
WIDTH = 800
HEIGHT = 480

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
DXCAM_BUFFER_FRAMES = 8         # DXcam's default is 64 frames (~190 MB at 1280x768!)

# Reliability
KEEP_AWAKE = True               # stop Windows sleeping while streaming
CAPTURE_STALL_SECONDS = 5       # restart DXcam if no frame arrives for this long
RX_TIMEOUT_SECONDS = 8.0        # drop the link if the tablet is silent this long

DEBUG_TOUCH = False


# --------------------------------------------------
# TOUCH PACKET PROTOCOL
# --------------------------------------------------

# TCH1 | action:u8 | pointer_id:u8 | reserved:u16 | x:f32 | y:f32   (big-endian, 16 bytes)
TOUCH_PACKET = struct.Struct("!4sBBHff")

TOUCH_HELLO, TOUCH_DOWN, TOUCH_MOVE, TOUCH_UP, TOUCH_CANCEL, TOUCH_KEYFRAME, TOUCH_PING, TOUCH_PONG, \
    TOUCH_STATS = range(9)      # STATS: x = decoder latency ms, y = decode FPS, pointer = dropped
TOUCH_NAMES = {0: "HELLO", 1: "DOWN", 2: "MOVE", 3: "UP", 4: "CANCEL", 5: "KEYFRAME", 6: "PING", 7: "PONG", 8: "STATS"}

# PC -> tablet video packets:  length:u32 | type:u8 | flags:u8 | reserved:u16 | payload
#   CONFIG payload: width:u16 height:u16 sps_len:u16 pps_len:u16 | SPS | PPS  (Annex-B, with start codes)
#   H264   payload: one access unit (Annex-B).  flags bit0 = keyframe
#   JPEG   payload: one JPEG image
VIDEO_HEADER = struct.Struct(">IBBH")
PKT_CONFIG, PKT_H264, PKT_JPEG, PKT_PING = 1, 2, 3, 4   # PING payload: seq:u32, answered with TOUCH_PONG(x=seq)
FLAG_KEYFRAME = 1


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
# CONFIG FILE (sender_config.json next to this script)
# --------------------------------------------------
# Order of precedence: built-in defaults < config file < command line.
# Create one with:  python sender.py --fps 30 --crf 22 --write-config
# CONFIG-FILE-BEGIN

CONFIG_FIELDS = {
    "adb": ("ADB", str),
    "port": ("PORT", int),
    "device": ("DEVICE_IDX", int),
    "output": ("OUTPUT_IDX", int),
    "width": ("WIDTH", int),
    "height": ("HEIGHT", int),
    "rotation": ("ROTATION", str),
    "fit_mode": ("FIT_MODE", str),
    "fps": ("FPS", int),
    "codec": ("CODEC", str),
    "encoder": ("ENCODER", str),
    "crf": ("H264_CRF", int),
    "max_kbps": ("H264_MAX_KBPS", int),
    "keyframe_seconds": ("H264_KEYFRAME_SECONDS", int),
    "jpeg_quality": ("JPEG_QUALITY", int),
    "cursor": ("CURSOR_OVERLAY", bool),
    "cursor_scale": ("CURSOR_SCALE", float),
    "natural_scroll": ("NATURAL_SCROLL", bool),
    "drag_threshold_px": ("DRAG_THRESHOLD_PX", int),
    "long_press_seconds": ("LONG_PRESS_SECONDS", float),
    "scroll_pixels_per_notch": ("SCROLL_PIXELS_PER_NOTCH", float),
    "keep_awake": ("KEEP_AWAKE", bool),
    "boost": ("BOOST", bool),
    "disable_power_throttling": ("DISABLE_POWER_THROTTLING", bool),
    "capture_mode": ("CAPTURE_MODE", str),
    "idle_keepalive_seconds": ("IDLE_KEEPALIVE_SECONDS", float),
    "dxcam_buffer_frames": ("DXCAM_BUFFER_FRAMES", int),
    "capture_stall_seconds": ("CAPTURE_STALL_SECONDS", float),
    "rx_timeout_seconds": ("RX_TIMEOUT_SECONDS", float),
}


def default_config_path():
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
        self.refresh_monitor()

        # Size of the captured frame (decides rotation / letterbox). Starts as the
        # monitor size and is replaced by the real frame size once known.
        self.src_w = self.monitor_width
        self.src_h = self.monitor_height

        print(f"Mouse target: Device {device_idx}, Output {output_idx} -> {device_name} | "
              f"{self.monitor_width}x{self.monitor_height} at "
              f"({self.monitor_left}, {self.monitor_top})")

    def refresh_monitor(self):
        """Re-read the monitor rectangle (resolution or layout changed)."""
        (self.monitor_left, self.monitor_top,
         self.monitor_width, self.monitor_height) = find_monitor_by_device_name(self.device_name)

        self.virtual_left = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
        self.virtual_top = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
        self.virtual_width = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
        self.virtual_height = user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)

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
        self.left_up()

    def right_click(self):
        self._send(0, 0, 0, MOUSEEVENTF_RIGHTDOWN)
        self._send(0, 0, 0, MOUSEEVENTF_RIGHTUP)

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
# TOUCH GESTURES
# --------------------------------------------------
#   1 finger, tap            -> left click (double tap = double click)
#   1 finger, move           -> left-button drag
#   1 finger, hold still     -> right click
#   2+ fingers, move up/down -> mouse wheel

_last_input_error = 0.0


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
            mapped = self.mouse.map_frame_coordinates(nx, ny)
            if mapped is None:                   # landed on a letterbox bar
                self.mode = "ignored"
                return
            self.mode = "single"
            self.start = self.last = self.snap_to_previous_tap(mapped)
            self.mouse.move_to(*self.start)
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


# --------------------------------------------------
# PROCESS PERFORMANCE
# --------------------------------------------------
# Two separate switches, because they do different things:
#  DISABLE_POWER_THROTTLING (on):  Windows treats a process without a visible
#      window as background work and runs it on slow cores / low clocks. Measured
#      here: Prep 10-22 ms and Encode 20-38 ms throttled vs 4-6 / 6-8 ms normally.
#  BOOST (off): high process priority. Can also delay other programs (adb, the
#      display driver), so it is opt-in:  --boost on  /  "boost": true

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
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
    if os.path.isfile(ADB):
        return ADB
    return shutil.which("adb") or ADB


def adb_state():
    try:
        result = subprocess.run([resolve_adb(), "get-state"],
                                capture_output=True, text=True, timeout=5)
        return result.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def setup_usb(quiet=False):
    adb = resolve_adb()

    if adb_state() != "device":
        raise RuntimeError("Tablet not detected by ADB.")

    subprocess.run([adb, "forward", "--remove", f"tcp:{PORT}"], capture_output=True)
    subprocess.run([adb, "forward", f"tcp:{PORT}", f"tcp:{PORT}"],
                   check=True, capture_output=True)
    if not quiet:
        print("USB forwarding ready.")


def wait_for_tablet(quiet=False):
    """Block until adb sees the tablet, then (re)create the port forward.
    Port forwards are lost whenever the cable is unplugged, so this runs at
    startup and again after every dropped connection."""
    announced = False

    while not stop_event.is_set():
        if adb_state() == "device":
            try:
                setup_usb(quiet=quiet)
                return True
            except (OSError, subprocess.SubprocessError, RuntimeError) as error:
                print("adb forward failed:", error)
        elif not announced:
            print("Waiting for the tablet... plug in USB and enable USB debugging.")
            announced = True
        stop_event.wait(1.5)

    return False


def connect_receiver():
    while not stop_event.is_set():
        try:
            sock = socket.create_connection(("127.0.0.1", PORT), timeout=5)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SEND_BUFFER)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.settimeout(2)
            print("Android receiver connected.")
            return sock
        except OSError as error:
            print("Waiting for Android receiver:", error)
            wait_for_tablet(quiet=True)         # cable replugged? forward lost?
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

            if last_raw is not None and (changed or now - last_publish >= IDLE_KEEPALIVE_SECONDS):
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

    def __init__(self, name, width, height, fps, crf, baseline=True, minimal=False):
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
            ctx.thread_count = 1        # one slice, no frame threading delay
            ctx.options = {
                "preset": "ultrafast",
                "tune": "zerolatency",
                "profile": "baseline",
                "crf": str(crf),
                "forced-idr": "1",
                "x264-params": (
                    f"keyint={ctx.gop_size}:min-keyint={ctx.gop_size}:scenecut=0:"
                    f"repeat-headers=1:vbv-maxrate={H264_MAX_KBPS}:"
                    f"vbv-bufsize={H264_MAX_KBPS // fps * 2}"
                ),
            }
        else:
            ctx.bit_rate = min(H264_MAX_KBPS, 8000) * 1000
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
        frame = self.av.VideoFrame.from_ndarray(bgr, format="bgr24")
        frame.pts = self.pts
        self.pts += 1
        if key:
            frame.pict_type = self.picture_i
        return [(bytes(packet), bool(packet.is_keyframe))
                for packet in self.ctx.encode(frame)]

# H264-END


_encoder_choice = None      # (name, baseline, minimal), decided once per run


def probe_encoder(name, baseline, minimal):
    """(ok, reason). Opens the encoder, feeds it frames until it produces a keyframe,
    and checks that we can get SPS/PPS out of it. A GPU that is missing, busy or
    refuses the settings fails here instead of in the middle of a stream."""
    try:
        encoder = H264Encoder(name, WIDTH, HEIGHT, FPS, H264_CRF, baseline, minimal)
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
                return (name, baseline, minimal)
        print(f"Encoder {name}: not usable ({reason})")

    raise RuntimeError("No H.264 encoder could be opened. Install PyAV: pip install av")


def create_encoder():
    global _encoder_choice
    if _encoder_choice is None:
        _encoder_choice = select_encoder()
    name, baseline, minimal = _encoder_choice
    encoder = H264Encoder(name, WIDTH, HEIGHT, FPS, H264_CRF, baseline, minimal)
    print(f"H.264 encoder: {name}" + ("" if name == "libx264" else " (GPU)"))
    return encoder


def fall_back_to_cpu_encoder():
    global _encoder_choice
    _encoder_choice = ("libx264", True, False)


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
            threading.Thread(target=touch_reader_worker, args=(sock,),
                             daemon=True, name="TouchReader").start()
            if CODEC == "h264":
                encoder = create_encoder()      # fresh encoder = SPS/PPS + IDR first
            config_sent = False
            force_keyframe.clear()
            with condition:
                last_generation = frame_generation
            ping_times.clear()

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

            # Once a second: measure the round trip PC -> adb -> tablet -> PC.
            if time.monotonic() - last_ping >= 1.0:
                last_ping = time.monotonic()
                ping_seq += 1
                if len(ping_times) > 16:
                    ping_times.clear()
                ping_times[ping_seq] = time.perf_counter()
                send_packet(sock, PKT_PING, struct.pack(">I", ping_seq))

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
            wait_for_tablet(quiet=True)

        except RuntimeError as error:
            print("Stream error:", error)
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
              f"Skipped {v['skipped']}")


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


def find_p280_output():
    _info, rows = list_outputs()
    for device, output, width, height in rows:
        if (width, height) in P280_MODES:
            return device, output, (width, height)
    return None


def resolve_output_selection():
    info, rows = list_outputs()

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
    parser.add_argument("--list", action="store_true",
                        help="print the DXGI outputs DXcam can see and exit")
    parser.add_argument("--device", type=int, help="DXGI adapter index")
    parser.add_argument("--output", type=int, help="DXGI output index")
    parser.add_argument("--rotation", choices=["auto", "ccw", "cw", "none"],
                        help="override ROTATION")
    parser.add_argument("--quality", type=int, help="JPEG quality (--codec jpeg only)")
    parser.add_argument("--codec", choices=["h264", "jpeg"], help="video codec (default h264)")
    parser.add_argument("--encoder",
                        help="auto (default: GPU if available) | libx264 | h264_nvenc | h264_qsv | h264_amf")
    parser.add_argument("--fps", type=int, help="capture/send frame rate (default 30)")
    parser.add_argument("--crf", type=int, help="H.264 quality, lower = sharper (default 23)")
    parser.add_argument("--power-throttling", choices=["on", "off"],
                        help="'off' (default) opts out of Windows efficiency-mode throttling")
    parser.add_argument("--boost", choices=["on", "off"],
                        help="high process priority (default off)")
    parser.add_argument("--capture-mode", choices=["video", "grab"],
                        help="video = DXcam thread (default), grab = paced loop, lowest CPU")
    parser.add_argument("--cursor", choices=["on", "off"], help="draw the mouse pointer (default on)")
    parser.add_argument("--cursor-scale", type=float, help="pointer size multiplier (default 1.5)")
    parser.add_argument("--adb", help="path to adb.exe")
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

def stdin_control_worker():
    try:
        for line in sys.stdin:
            if line.strip().lower() == "quit":
                break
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
    global BOOST, CAPTURE_MODE, DISABLE_POWER_THROTTLING
    global mouse_controller, gesture_handler

    args = parse_args()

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
    if args.boost:
        BOOST = args.boost == "on"
    if args.capture_mode:
        CAPTURE_MODE = args.capture_mode
    if args.cursor:
        CURSOR_OVERLAY = args.cursor == "on"
    if args.cursor_scale:
        CURSOR_SCALE = args.cursor_scale
    if args.adb:
        ADB = args.adb
    if args.debug_touch:
        DEBUG_TOUCH = True

    if args.write_config:
        target = args.config or default_config_path()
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
        if CAPTURE_MODE not in ("video", "grab"):
            raise RuntimeError(f"Invalid CAPTURE_MODE '{CAPTURE_MODE}'.")
        if CODEC not in ("h264", "jpeg"):
            raise RuntimeError(f"Invalid CODEC '{CODEC}'.")
        if not 1 <= FPS <= 120:
            raise RuntimeError("FPS must be between 1 and 120.")
        if not 1 <= JPEG_QUALITY <= 100:
            raise RuntimeError("JPEG_QUALITY must be between 1 and 100.")

        timer_enabled = enable_high_resolution_timer()
        apply_power_settings()
        cv2.setNumThreads(1)
        if not wait_for_tablet():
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
        gesture_handler = TouchGestureHandler(mouse_controller)
        if CURSOR_OVERLAY:
            cursor_overlay = SafeOverlay(CursorOverlay(CURSOR_SCALE))

        if CAPTURE_MODE == "video":
            camera.start(target_fps=FPS, video_mode=True)

        print(f"Output: {WIDTH}x{HEIGHT} | Rotation: {ROTATION} | Fit: {FIT_MODE}")
        codec_info = (f"H.264 {ENCODER} CRF {H264_CRF}" if CODEC == "h264"
                      else f"JPEG quality {JPEG_QUALITY}")
        print(f"{FPS} FPS | {codec_info} | capture: {CAPTURE_MODE} | priority boost: {'on' if BOOST else 'off'}")
        print("Touch gestures: enabled | Cursor overlay:",
              f"on (x{CURSOR_SCALE})" if CURSOR_OVERLAY else "off")

        capture_target = capture_worker if CAPTURE_MODE == "video" else grab_capture_worker
        threads = [
            threading.Thread(target=capture_target, args=(camera,), daemon=True, name="CaptureWorker"),
            threading.Thread(target=stream_worker, daemon=True, name="StreamWorker"),
            threading.Thread(target=report_stats, daemon=True, name="StatsWorker"),
        ]
        if CAPTURE_MODE == "video":     # grab mode has no DXcam thread that could stall
            threads.append(threading.Thread(target=capture_watchdog, args=(camera,),
                                            daemon=True, name="CaptureWatchdog"))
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


if __name__ == "__main__":
    sys.exit(main())