# Free VPN for Android

The Android app: Free VPN's own screens on top of the VPN engine of
[OpenVPN for Android](https://github.com/schwabe/ics-openvpn) by Arne Schwabe.

## What it does

- Server list from VPN Gate. Every server goes through the same safety filter as the
  Windows app, which keeps only connection settings.
- **Quick Connect** connects to the closest server: the app pings every server from your
  phone when the list loads and tries the lowest ping first. Servers that worked before are
  marked with a ★ and count as 30 ms closer, and VPN Gate's own servers (`public-vpn-…`, at
  the University of Tsukuba) as 60 ms closer: they stay up, while the others are mostly
  volunteers' home PCs.
- **Everything** or **Discord only**. Discord only uses Android's per-app VPN: only
  the Discord app (`com.discord`) goes through the VPN, and everything else keeps the
  normal connection. (Free VPN itself is allowed through it too, only to check that Discord
  still answers. Its own downloads and pings go directly.) Servers in countries that block Discord (`DISCORD_BLOCKED` in
  `FreeVpn.kt`, the same list as in the Windows app) are hidden and never used in this mode.
- Each connection is one profile holding up to 5 servers. The engine moves to the next
  one by itself if one doesn't answer, and reconnects after network changes.
- **It changes the server by itself, also with the screen closed** (`Keeper.kt`, which runs in
  the engine's process): when a server refuses the connection (VPN Gate servers do when they're
  busy), when none of the 5 answers, and when the VPN is up but nothing gets through it any
  more. For that it checks every 30 seconds that Discord (for Everything: the internet)
  answers through the VPN, with the PC app's rules: 3 failed checks in a row, or 4 of the last
  10, mean another server (2 if it hasn't answered at all since connecting). If the phone itself is offline, a check doesn't count.
  After Connect it tries up to 15 servers before it says that none works. While
  connected it gets a new server list every 2 hours, so the next servers are fresh.
  Android allows one VPN at a time, so unlike on the PC there's no second connection ready.
- Starts with the phone (optional) and reconnects after an update. For "always on",
  use Android's Always-on VPN setting.
- Updates itself from this repository's releases (`FreeVPN.apk`). Android asks you to
  confirm, and only accepts an update signed with the same key.

## How to build it

You need Linux, Java 25 and the Android SDK. GitHub can also do it: run the workflow
"Build the Android app" (`.github/workflows/android.yml`), which does these steps:

1. Get the engine at the commit in `ENGINE_COMMIT`, with its submodules, into `engine/`.
2. `python3 android/apply_overlay.py engine android/overlay android/VERSION` copies `overlay/`
   into it (Free VPN's Kotlin code, screens, texts, icon and tests). It then sets the app's ID
   (`io.github.poseidondream.freevpn`), name, icon and version (from `VERSION`). It also makes Free
   VPN's screen the one the launcher opens; the engine's own screens stay reachable under
   "Advanced". A few lines in the engine's service (`OpenVPNService.java`) tell `Keeper.kt` when a
   run starts and ends.
3. In `engine/`: `bash ../android/gradle.sh assembleUiOvpn2Release`. Add `-PfreevpnPlay` for the
   version for Google Play (no updater, fewer permissions).

If the engine changed in a way that one of `apply_overlay.py`'s edits no longer fits, the build
stops with a clear error.

Releases are signed with Free VPN's own key, which isn't public. Android only installs an update
signed with the same key, so remove Free VPN before you install a copy you built yourself.

## License

The engine is OpenVPN for Android, Copyright (c) 2012-2022 Arne Schwabe, distributed
under the GNU GPL v2 with additional terms (its third-party parts, such as OpenVPN and
OpenSSL, have their own licenses); see the engine's `doc/LICENSE.txt`. The Android app
includes it, so the Android app as a whole is distributed under those terms, and its
complete source is this folder plus the engine commit named in `ENGINE_COMMIT`.
