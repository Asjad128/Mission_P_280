"""
P280 Display - tray launcher
============================
Runs sender.py in the background (no console window) and gives you a tray
icon to start/stop it, see what it is doing, and change the common settings.
The sender does NOT start by itself: click the tray icon (or "Start streaming").

    pythonw tray.py        no console window
    python tray.py         same, with a console

Packaged build: P280Display.exe (this tray) + sender.exe in the same folder.

Needs:  pip install pystray pillow
Connection: USB cable (adb, USB debugging) or Wi-Fi (no USB debugging): tray menu > Connection.
Icon colours:  grey = stopped | yellow = waiting | blue = connected |
               green = streaming | orange = reconnecting | red = error
"""

import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import deque

try:
    from version import __version__
except ImportError:                 # running a loose copy of this file
    __version__ = "dev"

APP_NAME = "P280 Display"

# Running from source, or from the PyInstaller build (tray exe + sender.exe side by side).
FROZEN = getattr(sys, "frozen", False)
HERE = os.path.dirname(sys.executable) if FROZEN else os.path.dirname(os.path.abspath(__file__))
# An installed copy may sit in a read-only folder: keep settings and log in %APPDATA%.
DATA = os.path.join(os.environ.get("APPDATA") or HERE, "P280Display") if FROZEN else HERE
try:
    os.makedirs(DATA, exist_ok=True)
except OSError:
    DATA = HERE
SENDER = os.path.join(HERE, "sender.exe" if FROZEN else "sender.py")
CONFIG = os.path.join(DATA, "sender_config.json")
LOG = os.path.join(DATA, "sender.log")
LOG_MAX_BYTES = 2 * 1024 * 1024

# --------------------------------------------------------------------------
# States
# --------------------------------------------------------------------------

STOPPED, STARTING, WAITING_TABLET, WAITING_APP, CONNECTED, STREAMING, \
    RECONNECTING, ERROR = range(8)

STATE_TEXT = {
    STOPPED: "Stopped",
    STARTING: "Starting...",
    WAITING_TABLET: "Waiting for the tablet (plug in USB)",
    WAITING_APP: "Open the app on the tablet",
    CONNECTED: "Connected",
    STREAMING: "Streaming",
    RECONNECTING: "Reconnecting...",
    ERROR: "Error",
}

STATE_COLOR = {
    STOPPED: (130, 130, 130, 255),
    STARTING: (230, 190, 40, 255),
    WAITING_TABLET: (230, 190, 40, 255),
    WAITING_APP: (230, 190, 40, 255),
    CONNECTED: (60, 140, 230, 255),
    STREAMING: (60, 200, 90, 255),
    RECONNECTING: (240, 140, 40, 255),
    ERROR: (220, 60, 60, 255),
}

# First matching rule wins. These match what sender.py prints.
RULES = [
    (re.compile(r"Waiting for the tablet"), WAITING_TABLET),
    (re.compile(r"Waiting for Android receiver"), WAITING_APP),
    (re.compile(r"Android receiver connected"), CONNECTED),
    (re.compile(r"Connection to the tablet lost|Transmission interrupted|"
                r"Tablet stopped responding|Touch reader stopped|No frames for"),
     RECONNECTING),
    (re.compile(r"Stream error|capture error|Traceback|RuntimeError|"
                r"No H\.264 encoder|Could not (read|uniquely)", re.I), ERROR),
]
STATS = re.compile(r"Sent\s+([\d.]+)\s+FPS")
ADAPT = re.compile(r"Adaptive: step (\d+)/(\d+)")


def parse_line(line):
    """Returns (state or None, fps or None) for one line of sender output."""
    match = STATS.search(line)
    if match:
        return None, float(match.group(1))
    for pattern, state in RULES:
        if pattern.search(line):
            return state, None
    return None, None


# --------------------------------------------------------------------------
# The sender process
# --------------------------------------------------------------------------

def sender_python():
    """The sender needs python.exe (console subsystem) so its output can be read,
    even when this launcher itself runs under pythonw.exe."""
    exe = sys.executable
    if os.name == "nt":
        folder, name = os.path.split(exe)
        if name.lower() == "pythonw.exe":
            candidate = os.path.join(folder, "python.exe")
            if os.path.isfile(candidate):
                return candidate
    return exe


def sender_command(*args):
    """Command line that runs the sender: sender.exe when packaged, python sender.py otherwise."""
    if FROZEN:
        return [SENDER, *args]
    return [sender_python(), "-u", SENDER, *args]


def rotate_log():
    try:
        if os.path.getsize(LOG) > LOG_MAX_BYTES:
            os.replace(LOG, LOG + ".old")
    except OSError:
        pass


class SenderProcess:

    def __init__(self, on_change):
        self.on_change = on_change
        self.lock = threading.RLock()
        self.proc = None
        self.state = STOPPED
        self.fps = 0.0
        self.detail = ""
        self.stopping = False
        self.tail = deque(maxlen=6)
        self.stats_lines = 0
        self.step = 0                   # adaptive quality step (0 = best)

    @property
    def running(self):
        proc = self.proc
        return proc is not None and proc.poll() is None

    # ---- state ----

    def _set(self, state=None, fps=None, detail=None):
        with self.lock:
            changed = False
            if state is not None and state != self.state:
                self.state = state
                changed = True
            if fps is not None and round(fps) != round(self.fps):
                changed = True
            if fps is not None:
                self.fps = fps
            if detail is not None:
                self.detail = detail
        if changed:
            self.on_change(self.state, self.status_text())

    def status_text(self):
        text = STATE_TEXT[self.state]
        if self.state == STREAMING:
            text += f" - {self.fps:.0f} FPS"
            if self.step:
                text += f" (reduced, step {self.step})"
        if self.state == ERROR and self.detail:
            text += f": {self.detail}"
        return text[:90]

    # ---- lifecycle ----

    def start(self):
        with self.lock:
            if self.running:
                return
            self.stopping = False
            self.fps = 0.0
            self.detail = ""
            self.tail.clear()
            self.stats_lines = 0
            self.step = 0

        env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
        flags = 0x08000000 if os.name == "nt" else 0       # CREATE_NO_WINDOW
        rotate_log()

        self._set(STARTING)
        try:
            proc = subprocess.Popen(
                sender_command("--control-stdin"),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                cwd=HERE, env=env, creationflags=flags,
                text=True, encoding="utf-8", errors="replace", bufsize=1)
        except OSError as error:
            self._set(ERROR, detail=str(error))
            return

        with self.lock:
            self.proc = proc
        threading.Thread(target=self._read_output, args=(proc,), daemon=True,
                         name="SenderOutput").start()

    def stop(self):
        with self.lock:
            proc = self.proc
            self.stopping = True
        if proc is None or proc.poll() is not None:
            self._set(STOPPED)
            return

        try:                                   # graceful: the sender cleans up after itself
            proc.stdin.write("quit\n")
            proc.stdin.flush()
            proc.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(3)

    def restart(self):
        self.stop()
        time.sleep(0.3)
        self.start()

    def send_command(self, text):
        """Talk to the running sender without restarting it (e.g. "touch off")."""
        with self.lock:
            proc = self.proc
        if proc is None or proc.poll() is not None or proc.stdin is None or proc.stdin.closed:
            return False
        try:
            proc.stdin.write(text + "\n")
            proc.stdin.flush()
            return True
        except (OSError, ValueError):
            return False

    # ---- output ----

    def _read_output(self, proc):
        try:
            with open(LOG, "a", encoding="utf-8") as log:
                log.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} sender started (tray {__version__}) ===\n")
                for raw in proc.stdout:
                    line = raw.rstrip()
                    if not line:
                        continue
                    self.tail.append(line)
                    state, fps = parse_line(line)

                    if fps is not None:
                        self.stats_lines += 1
                        if self.stats_lines % 15 == 1:             # keep the log small
                            log.write(line + "\n")
                    else:
                        log.write(line + "\n")
                    log.flush()

                    adapt = ADAPT.search(line)
                    if adapt:
                        self.step = int(adapt.group(1))
                        self.on_change(self.state, self.status_text())

                    if fps is not None:
                        if fps >= 1.0:
                            self._set(STREAMING, fps=fps)
                        elif self.state == STREAMING:
                            self._set(CONNECTED, fps=0.0)
                    elif state is not None:
                        self._set(state, detail=line[:70] if state == ERROR else None)
        except (OSError, ValueError):
            pass

        code = proc.wait()
        with self.lock:
            requested = self.stopping
            last = self.tail[-1] if self.tail else ""
        if requested or code == 0:
            self._set(STOPPED, fps=0.0)
        else:
            self._set(ERROR, fps=0.0, detail=(self.detail or last or f"exit code {code}")[:70])


# --------------------------------------------------------------------------
# Settings (shared with sender.py through sender_config.json)
# --------------------------------------------------------------------------

DEFAULTS = {"fps": 30, "crf": 23, "cursor": True, "cursor_scale": 1.5,
            "natural_scroll": True, "boost": False, "capture_mode": "video",
            "disable_power_throttling": True, "encoder": "auto",
            "input_mode": "touch", "focus_on_tap": True,
            "touch_enabled": True, "screen": "", "device": None, "output": None,
            "auto_size": False, "adaptive": False,
            "connection": "usb", "wifi_host": "", "wifi_pin": ""}

QUALITY_PRESETS = [
    ("Light  (24 FPS)", {"fps": 24, "crf": 26}),
    ("Balanced  (30 FPS)", {"fps": 30, "crf": 23}),
    ("Sharp  (30 FPS)", {"fps": 30, "crf": 19}),
    ("Fast  (60 FPS, slow tablets stutter)", {"fps": 60, "crf": 23}),
]
POINTER_SIZES = [("Small", 1.0), ("Normal", 1.5), ("Large", 2.0)]


def read_config():
    try:
        with open(CONFIG, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def setting(key):
    return read_config().get(key, DEFAULTS[key])


def update_config(changes):
    data = read_config()
    data.update(changes)
    with open(CONFIG, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)


# --------------------------------------------------------------------------
# Screens (which display to mirror)
# --------------------------------------------------------------------------

def fetch_screens():
    """Ask sender.py which displays exist. None if that failed."""
    try:
        result = subprocess.run(
            sender_command("--list-screens-json"),
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=40, cwd=HERE,
            creationflags=0x08000000 if os.name == "nt" else 0)
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        return json.loads(lines[-1]) if lines else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def screen_spec(screen):
    """The text saved in the settings. Size + role let the sender find the screen again
    if Windows renumbers the outputs."""
    return (f"{screen['device']}:{screen['output']}:{screen['width']}x{screen['height']}:"
            f"{1 if screen['primary'] else 0}")


def selected_screen(screens, saved):
    """Which listed screen the saved setting refers to (same rules as the sender)."""
    parts = saved.split(":") if saved else []
    if len(parts) != 4 or "x" not in parts[2]:
        return None
    try:
        device, output = int(parts[0]), int(parts[1])
        width, height = (int(v) for v in parts[2].split("x"))
        primary = parts[3] == "1"
    except ValueError:
        return None

    same_size = [s for s in screens if (s["width"], s["height"]) == (width, height)]
    for screen in same_size:
        if (screen["device"], screen["output"]) == (device, output):
            return screen
    same_role = [s for s in same_size if s["primary"] == primary]
    if len(same_role) == 1:
        return same_role[0]
    return same_size[0] if len(same_size) == 1 else None


def screen_label(screen, screens):
    match = re.search(r"(\d+)$", screen.get("name") or "")
    title = f"Screen {match.group(1)}" if match else f"Screen {screen['device']}.{screen['output']}"
    notes = []

    if screen["primary"]:
        notes.append("main display")
    else:
        main = next((s for s in screens if s["primary"] and s.get("left") is not None), None)
        if main is not None and screen.get("left") is not None:
            if screen["left"] >= main["left"] + main["width"]:
                notes.append("right of main")
            elif screen["left"] + screen["width"] <= main["left"]:
                notes.append("left of main")
            elif screen["top"] >= main["top"] + main["height"]:
                notes.append("below main")
            elif screen["top"] + screen["height"] <= main["top"]:
                notes.append("above main")
    if screen.get("tablet_like"):
        notes.append("tablet size")

    text = f"{title}: {screen['width']}\u00d7{screen['height']}"
    return text + (f" ({', '.join(notes)})" if notes else "")


# --------------------------------------------------------------------------
# Windows integration
# --------------------------------------------------------------------------

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "P280Display"


def pythonw_path():
    folder, name = os.path.split(sys.executable)
    if name.lower() == "python.exe":
        candidate = os.path.join(folder, "pythonw.exe")
        if os.path.isfile(candidate):
            return candidate
    return sys.executable


def autostart_enabled():
    if os.name != "nt":
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, RUN_NAME)
            return True
    except OSError:
        return False


def set_autostart(enabled):
    if os.name != "nt":
        return
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            if FROZEN:
                command = f'"{sys.executable}"'
            else:
                command = f'"{pythonw_path()}" "{os.path.abspath(__file__)}"'
            winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, command)
        else:
            try:
                winreg.DeleteValue(key, RUN_NAME)
            except OSError:
                pass


def already_running():
    """Two launchers would fight over the same USB port. A named mutex stops that."""
    if os.name != "nt":
        return False
    import ctypes
    ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\P280DisplayTray")
    return ctypes.windll.kernel32.GetLastError() == 183       # ERROR_ALREADY_EXISTS


def open_file(path):
    try:
        if os.name == "nt":
            os.startfile(path)
        else:
            subprocess.Popen(["xdg-open", path])
    except OSError:
        pass


# --------------------------------------------------------------------------
# Tray
# --------------------------------------------------------------------------

def make_icon(state):
    from PIL import Image, ImageDraw
    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((5, 11, 59, 53), radius=7, fill=(35, 35, 35, 255),
                           outline=(235, 235, 235, 255), width=3)
    draw.rounded_rectangle((12, 18, 52, 46), radius=3, fill=STATE_COLOR[state])
    return image


class TrayApp:

    def __init__(self):
        self.sender = SenderProcess(self._on_sender_change)
        self.icon = None
        self.pystray = None
        self.notified_error = False
        self.screens = None             # None = not loaded yet; [] = nothing found
        self.screens_time = 0.0
        self.screens_busy = False

    # ---- helpers ----

    def _async(self, function):
        threading.Thread(target=function, daemon=True).start()

    def _on_sender_change(self, state, text):
        icon = self.icon
        if icon is None:
            return
        try:
            icon.icon = make_icon(state)
            icon.title = f"{APP_NAME} - {text}"[:120]
            icon.update_menu()
            if state == ERROR and not self.notified_error:
                self.notified_error = True
                icon.notify(text, APP_NAME)
            elif state != ERROR:
                self.notified_error = False
        except Exception:
            pass

    def _apply(self, changes):
        """Save settings; if streaming, restart so they take effect."""
        update_config(changes)
        if self.sender.running:
            self._async(self.sender.restart)
        else:
            self._on_sender_change(self.sender.state, self.sender.status_text())

    def _refresh_screens(self):
        """Look for displays in the background; the menu shows the old list meanwhile."""
        if self.screens_busy:
            return
        self.screens_busy = True

        def work():
            try:
                found = fetch_screens()
                self.screens = found if found is not None else (self.screens or [])
                self.screens_time = time.monotonic()
            finally:
                self.screens_busy = False
                if self.icon is not None:
                    try:
                        self.icon.update_menu()
                    except Exception:
                        pass

        self._async(work)

    def _pick_screen(self, screen):
        # device/output are cleared: the screen setting is the single source of truth
        self._apply({"screen": screen_spec(screen) if screen else "",
                     "device": None, "output": None})

    def _screen_items(self):
        Item, Menu = self.pystray.MenuItem, self.pystray.Menu

        def action(screen):
            return lambda icon, item: self._pick_screen(screen)

        def checked(screen):
            return lambda item: (screen is selected_screen(self.screens or [], setting("screen"))
                                 if screen is not None else self._automatic_screen())

        screens = self.screens          # one snapshot: the background load may finish any time
        if screens is None or time.monotonic() - self.screens_time > 60:
            self._refresh_screens()

        items = [Item("Automatic (tablet display)", action(None), checked=checked(None), radio=True)]
        if screens is None:
            items.append(Item("Looking for screens...", None, enabled=False))
        elif not screens:
            items.append(Item("No screens found", None, enabled=False))
        else:
            for screen in screens:
                items.append(Item(screen_label(screen, screens), action(screen),
                                  checked=checked(screen), radio=True))
        items.append(Menu.SEPARATOR)
        items.append(Item("Refresh list", lambda icon, item: self._refresh_screens()))
        return items

    def _automatic_screen(self):
        return (not setting("screen") and setting("device") is None
                and setting("output") is None)

    def _toggle_touch(self):
        """Touch on/off takes effect immediately, without restarting the stream."""
        value = not setting("touch_enabled")
        update_config({"touch_enabled": value})
        if self.sender.running:
            self.sender.send_command("touch on" if value else "touch off")
        self._on_sender_change(self.sender.state, self.sender.status_text())

    def _toggle_stream(self):
        self._async(self.sender.stop if self.sender.running else self.sender.start)

    def _quit(self):
        def work():
            self.sender.stop()
            if self.icon is not None:
                self.icon.stop()
        self._async(work)

    def _open_settings(self):
        if not os.path.exists(CONFIG):
            update_config(dict(DEFAULTS))
        open_file(CONFIG)

    def _open_log(self):
        if os.path.exists(LOG):
            open_file(LOG)

    def _ask_wifi(self):
        """Ask for the tablet's address and PIN (both are shown on the tablet's waiting screen)."""
        def work():
            try:
                import tkinter as tk
                from tkinter import simpledialog
            except ImportError:                     # no Tk: edit the settings file instead
                self._open_settings()
                return
            host = pin = None
            root = tk.Tk()
            root.withdraw()
            try:
                root.attributes("-topmost", True)
                host = simpledialog.askstring(
                    APP_NAME, "Tablet address, as shown on the tablet\n(for example 192.168.1.23):",
                    initialvalue=setting("wifi_host"), parent=root)
                if host is not None:
                    pin = simpledialog.askstring(
                        APP_NAME, "PIN shown on the tablet (6 digits):",
                        initialvalue=setting("wifi_pin"), parent=root)
            finally:
                root.destroy()
            if host is None or pin is None:
                return
            self._apply({"wifi_host": host.strip(), "wifi_pin": pin.strip(), "connection": "wifi"})
        self._async(work)

    def _toggle_autostart(self):
        try:
            set_autostart(not autostart_enabled())
        except OSError:
            pass

    # ---- menu ----

    def build_menu(self):
        Item, Menu = self.pystray.MenuItem, self.pystray.Menu

        # pystray only accepts actions with 0-2 positional arguments, so lambdas with
        # default arguments (v=v) are rejected. These factories avoid that.
        def apply_action(values):
            return lambda icon, item: self._apply(values)

        def quality_checked(values):
            return lambda item: (setting("fps") == values["fps"]
                                 and setting("crf") == values["crf"])

        def size_checked(value):
            return lambda item: abs(float(setting("cursor_scale")) - value) < 0.01

        quality_items = [
            Item(name, apply_action(values), checked=quality_checked(values), radio=True)
            for name, values in QUALITY_PRESETS
        ]
        pointer_items = [
            Item(name, apply_action({"cursor_scale": value}),
                 checked=size_checked(value), radio=True)
            for name, value in POINTER_SIZES
        ]

        return Menu(
            Item(lambda item: self.sender.status_text(), None, enabled=False),
            Item(lambda item: "Stop streaming" if self.sender.running else "Start streaming",
                 lambda icon, item: self._toggle_stream(), default=True),
            Item("Touch input",
                 lambda icon, item: self._toggle_touch(),
                 checked=lambda item: bool(setting("touch_enabled"))),
            Item("Screen to mirror", Menu(lambda: self._screen_items())),
            Item("Connection", Menu(
                Item("USB cable (needs USB debugging)",
                     lambda icon, item: self._apply({"connection": "usb"}),
                     checked=lambda item: setting("connection") != "wifi", radio=True),
                Item("Wi-Fi (no USB debugging)",
                     lambda icon, item: self._apply({"connection": "wifi"}),
                     checked=lambda item: setting("connection") == "wifi", radio=True),
                Menu.SEPARATOR,
                Item("Wi-Fi address and PIN...", lambda icon, item: self._ask_wifi()),
            )),
            Menu.SEPARATOR,
            Item("Quality", Menu(*quality_items)),
            Item("Show mouse pointer",
                 lambda icon, item: self._apply({"cursor": not setting("cursor")}),
                 checked=lambda item: bool(setting("cursor"))),
            Item("Pointer size", Menu(*pointer_items)),
            Item("Input", Menu(
                Item("Windows touch (default)",
                     lambda icon, item: self._apply({"input_mode": "touch"}),
                     checked=lambda item: setting("input_mode") != "mouse", radio=True),
                Item("Mouse emulation",
                     lambda icon, item: self._apply({"input_mode": "mouse"}),
                     checked=lambda item: setting("input_mode") == "mouse", radio=True),
                Menu.SEPARATOR,
                Item("Bring tapped window to front",
                     lambda icon, item: self._apply({"focus_on_tap": not setting("focus_on_tap")}),
                     checked=lambda item: bool(setting("focus_on_tap"))),
            )),
            Item("Natural scrolling",
                 lambda icon, item: self._apply({"natural_scroll": not setting("natural_scroll")}),
                 checked=lambda item: bool(setting("natural_scroll"))),
            Menu.SEPARATOR,
            Item("Performance", Menu(
                Item("Low-CPU capture (skips unchanged frames)",
                     lambda icon, item: self._apply({"capture_mode": "video"
                                                     if setting("capture_mode") == "grab" else "grab"}),
                     checked=lambda item: setting("capture_mode") == "grab"),
                Item("Use GPU video encoder when available",
                     lambda icon, item: self._apply({"encoder": "libx264"
                                                     if setting("encoder") != "libx264" else "auto"}),
                     checked=lambda item: setting("encoder") != "libx264"),
                Item("Disable Windows power throttling (recommended)",
                     lambda icon, item: self._apply({"disable_power_throttling":
                                                     not setting("disable_power_throttling")}),
                     checked=lambda item: bool(setting("disable_power_throttling"))),
                Item("High process priority (boost)",
                     lambda icon, item: self._apply({"boost": not setting("boost")}),
                     checked=lambda item: bool(setting("boost"))),
                Item("Adaptive quality (lower quality when slow)",
                     lambda icon, item: self._apply({"adaptive": not setting("adaptive")}),
                     checked=lambda item: bool(setting("adaptive"))),
                Item("Match the tablet's screen size (needs the new app)",
                     lambda icon, item: self._apply({"auto_size": not setting("auto_size")}),
                     checked=lambda item: bool(setting("auto_size"))),
            )),
            Menu.SEPARATOR,
            Item("Start with Windows", lambda icon, item: self._toggle_autostart(),
                 checked=lambda item: autostart_enabled(),
                 visible=os.name == "nt"),
            Item("Open settings file", lambda icon, item: self._open_settings()),
            Item("Open log", lambda icon, item: self._open_log()),
            Menu.SEPARATOR,
            Item(f"{APP_NAME} {__version__}", None, enabled=False),
            Item("Quit", lambda icon, item: self._quit()),
        )

    def run(self):
        import pystray
        self.pystray = pystray
        self.icon = pystray.Icon("p280display", make_icon(STOPPED), APP_NAME,
                                 self.build_menu())
        # The sender is NOT started here: it starts when you click the tray icon.
        self._refresh_screens()
        self.icon.run()


def main():
    if already_running():
        print("P280 Display is already running (check the tray).")
        return
    TrayApp().run()


if __name__ == "__main__":
    main()