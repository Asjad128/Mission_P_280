# -*- mode: python ; coding: utf-8 -*-
# Build:  pyinstaller P280Display.spec --noconfirm
# Result: dist/P280Display/P280Display.exe   (tray, no console window)
#         dist/P280Display/sender.exe        (console subsystem, started hidden by the tray)
# Two executables because the tray must read the sender's output through a pipe, and a
# windowless exe has no usable stdout. This mirrors what sender_python() does in dev mode.
from PyInstaller.utils.hooks import collect_all

datas, binaries, hiddenimports = [], [], []
for package in ("dxcam", "comtypes", "av", "pystray"):
    d, b, h = collect_all(package)
    datas += d
    binaries += b
    hiddenimports += h

def analysis(script):
    return Analysis([script], pathex=["."], binaries=binaries, datas=datas,
                    hiddenimports=hiddenimports, noarchive=False)

tray_a = analysis("tray.py")
sender_a = analysis("sender.py")
MERGE((tray_a, "tray", "tray"), (sender_a, "sender", "sender"))   # share libraries

tray_exe = EXE(PYZ(tray_a.pure), tray_a.scripts, [], exclude_binaries=True,
               name="P280Display", console=False)
sender_exe = EXE(PYZ(sender_a.pure), sender_a.scripts, [], exclude_binaries=True,
                 name="sender", console=True)

COLLECT(tray_exe, tray_a.binaries, tray_a.datas,
        sender_exe, sender_a.binaries, sender_a.datas,
        name="P280Display")
