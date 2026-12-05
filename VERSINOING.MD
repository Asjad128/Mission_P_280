# Versioning and releases

## Numbers
`MAJOR.MINOR.PATCH`, e.g. `2.0.1`.

| Change | Bump | Example |
|---|---|---|
| Wire protocol stops being compatible (old app or old PC program no longer works with the new one) | MAJOR | v2 -> v3 |
| New feature, still compatible | MINOR | 2.0 -> 2.1 |
| Bug fix | PATCH | 2.0.0 -> 2.0.1 |
| A build to test before it is final | `-rcN` suffix | 2.0.0-rc1 |

The version lives in three places that must agree. The release workflow refuses a tag that
does not match them:
`VERSION`, `windows/version.py` (`__version__`), and the tag itself (`v2.0.0`).
The APK takes its version from the tag during a release build (default in `app/build.gradle`).

The wire protocol has its own number (`PROTOCOL_VERSION`, see docs/PROTOCOL-v2.md). Keep it
unchanged for MINOR and PATCH releases.

## Branches
- `main`: the latest released, working state. Never commit untested work here.
- `release/2.0` ... : where a version is prepared, tested and fixed (rc1, rc2 ...).
- `v3-dev` ... : long experiments, such as the v3 architecture. `main` stays on v2 until it is ready.
- `fix/...`, `feature/...`: short branches for single changes; merge them into the branch above.

## Tags (never move or delete a pushed tag)
- `v1.0.0`  the state before the v2 changes
- `v2.0.0-rc1`, `v2.0.0-rc2` ...  candidates (published as pre-releases)
- `v2.0.0`  the tested release

## Release steps
1. Update `VERSION` and `windows/version.py`, add a section to `CHANGELOG.md`.
2. Commit on the release branch, then `git tag -a v2.0.0-rc1 -m "..."` and `git push origin <branch> --tags`.
3. Download the pre-release from GitHub and run the hardware checklist below.
4. Problems: fix on the release branch, tag `rc2`. Repeat.
5. All good: merge to `main` with `--no-ff`, tag `v2.0.0`, push.

## Signing the APK
- A release build is signed with your own key. Create it once:
  1. `keytool -genkeypair -v -keystore release.jks -alias p280 -keyalg RSA -keysize 2048 -validity 10000`
  2. Encode it: `base64 -w0 release.jks` (Git Bash), or in PowerShell
     `[Convert]::ToBase64String([IO.File]::ReadAllBytes("release.jks")) | Set-Clipboard` (copies it to the clipboard).
  3. In the GitHub repository: Settings > Secrets and variables > Actions, add `KEYSTORE_B64` (the encoded text),
     `KEYSTORE_PASSWORD`, `KEY_ALIAS` (p280) and `KEY_PASSWORD`.
  Every later version signed with the same key installs OVER the old one and keeps the app's settings.
  `.gitignore` already keeps `release.jks` and `release.b64` out of git.
- Without those secrets the workflow builds a debug-signed APK (`...-debug.apk`) so the release is still
  installable. GitHub makes a new debug key on every run, so uninstall the old app before installing it.
- Back up the key file. If it is lost, the next version cannot be installed over the old ones.

## Hardware checklist (v2)
- [ ] APK installs over the old one (same signing key) and starts; About shows 2.0.0
- [ ] USB: plug in, click the tray icon, picture and touch work (as in v1)
- [ ] USB: unplug and replug, it reconnects by itself
- [ ] Wi-Fi: switch on in the app, enter address and PIN in the tray, picture and touch work
- [ ] Wi-Fi: wrong PIN shows a red tray icon with "wrong PIN"
- [ ] Adaptive quality on: stays at step 0 on a calm link, steps down when Wi-Fi is made slow
- [ ] Packaged build: `P280Display.exe` starts without Python, finds the bundled adb, writes its settings to `%APPDATA%\P280Display`
- [ ] "Start with Windows" starts the tray (not the stream)

## Hotfix for a released version while v3 is in progress
`git checkout -b release/2.0.x v2.0.0`, fix, tag `v2.0.1`, merge the fix into `main` and `v3-dev`.