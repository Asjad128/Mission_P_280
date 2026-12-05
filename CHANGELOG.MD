# Changelog

All notable changes to P280 Display. Format follows [Keep a Changelog](https://keepachangelog.com/),
versions follow [Semantic Versioning](https://semver.org/) (see VERSIONING.md).

## [Unreleased]
- Planning the v3 architecture (see docs/ARCHITECTURE-v3.md). No code yet.

## [2.0.0] - release candidate, not yet verified on real hardware
Everything below was built and unit-tested without the tablet or a Windows PC. Run the
hardware checklist in VERSIONING.md before tagging the final v2.0.0.

### Added
- **Wi-Fi connection mode** (no USB debugging, no adb). The app shows its address and a PIN;
  the PC proves it knows the PIN with a challenge-response (HMAC-SHA256), 5 wrong PINs lock the
  tablet for a minute. Tray: Connection menu and an address/PIN dialog. App: "Allow connections
  over Wi-Fi", "Make a new PIN", and a Wi-Fi lock that keeps the radio awake while enabled.
- **Adaptive quality** (off by default): steps frame rate / quality / bitrate cap down when
  delay, dropped frames or a slow link are detected, and back up when calm.
- **Tablet screen size handshake**: the app reports its screen size; `auto_size` (off by default)
  makes the sender use it.
- **Packaging**: PyInstaller spec (tray exe + sender exe), bundled adb lookup, settings and log in
  `%APPDATA%\P280Display` for the packaged build, `requirements.txt`, tag-driven release workflow.
- App launcher icon; `--version` on the sender; the version in the tray menu and the log.

### Changed
- The streaming no longer starts when the tray starts: click the tray icon to start.
- The app accepts connections from other devices on the network **only** after the PIN check
  (the USB/adb route, which arrives from the tablet itself, needs no PIN). v1 accepted anyone.
- The sender exits with code 1 on problems that retrying cannot fix, and the tray keeps the
  real error message instead of "Stopped".
- Java source level 7 -> 8 (JDK 20+ no longer compiles level 7). Versions come from the build.
p
### Removed
- `H264Decoder.java` (unused).

## [1.0.0] - baseline
USB-only version as it worked before v2: DXcam capture, H.264 (GPU or CPU) over `adb forward`,
MediaCodec decoding on the tablet, Windows touch injection, cursor overlay, screen picker,
tray with presets. Tag this from the commit that was on GitHub before the v2 changes.