# Free VPN for Android

The Android app: Free VPN's own screens on top of the VPN engine of
[OpenVPN for Android](https://github.com/schwabe/ics-openvpn) by Arne Schwabe.

## What it does

- Server list from VPN Gate. Every server goes through the same safety filter as the
  Windows app, which keeps only connection settings.
- **Quick Connect** connects to the closest server: the app pings every server from your
  phone when the list loads and tries the lowest ping first. Servers that worked before are
  marked with a ★ and count as 30 ms closer.
- **Everything** or **Discord only**. Discord only uses Android's per-app VPN: only
  the Discord app (`com.discord`) goes through the VPN, and everything else keeps the
  normal connection. Servers in countries that block Discord (`DISCORD_BLOCKED` in
  `FreeVpn.kt`, the same list as in `FreeVPN.pyw`) are hidden and never used in this mode.
- Each connection is one profile holding up to 5 servers. The engine moves to the next
  one by itself if one doesn't answer, and reconnects after network changes. If a
  server refuses the connection (VPN Gate servers do when they're busy), the app moves
  on to the next ones, up to 5 refusals in a row, like the PC app.
- Starts with the phone (optional) and reconnects after an update. For "always on",
  use Android's Always-on VPN setting.
- Updates itself from this repository's releases (`FreeVPN.apk`). Android asks you to
  confirm, and only accepts an update signed with the same key.

## How it's built

GitHub builds it (`.github/workflows/build.yml`, jobs `android` and `android-emulator`):

1. Check out the engine at the commit in `ENGINE_COMMIT`, with its submodules.
2. `apply_overlay.py` copies `overlay/` into it (Free VPN's Kotlin code, screens, texts,
   icon and tests). It then sets the app's ID (`io.github.poseidondream.freevpn`), name,
   icon and version. The version is `APP_VERSION` from `FreeVPN.pyw`, so the Windows and
   Android apps share one version number. It also makes Free VPN's screen the one the
   launcher opens; the engine's own screens stay reachable under "Advanced".
3. `./gradlew assembleUiOvpn2Release`, then Free VPN's unit tests (`overlay/main/src/test`).
4. `emulator_test.sh` runs the app on an Android 14 emulator. It must start, load the
   server list and not crash. It also tries a real connection and takes screenshots.

To update the engine, change `ENGINE_COMMIT`. If the engine changed in a way that one of
`apply_overlay.py`'s edits no longer fits, the build stops with a clear error.

## Signing

Releases are signed with the key in the repository secrets `ANDROID_KEYSTORE_BASE64`
(the `.jks` file, base64-encoded) and `ANDROID_KEYSTORE_PASSWORD`, with alias `freevpn`.
Without them the build uses a throwaway key and the APK is not published, because
updates only install over an app signed with the same key. **Keep a copy of the key:**
if it's lost, the next version can't update existing installs, and people would have to
uninstall and reinstall.

## License

The engine is OpenVPN for Android, Copyright (c) 2012-2022 Arne Schwabe, distributed
under the GNU GPL v2 with additional terms (its third-party parts, such as OpenVPN and
OpenSSL, have their own licenses); see the engine's `doc/LICENSE.txt`. The Android app
includes it, so the Android app as a whole is distributed under those terms, and its
complete source is this folder plus the engine commit named in `ENGINE_COMMIT`.
