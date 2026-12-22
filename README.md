# Free VPN

Free public VPN servers on Windows, Android and iPhone, either for everything or for
**Discord only** (games keep your normal, fast connection).

![Free VPN connected in Discord-only mode](docs/discord-only.png)

- **Servers:** [VPN Gate](https://www.vpngate.net/en/), a free research project at the
  University of Tsukuba, Japan. Volunteers around the world run the servers.
- **Connection:** made by [OpenVPN](https://openvpn.net/community-downloads/), the free,
  official open-source VPN client, which you install once.
- No account, no sign-up, no payment.

## Download

**Easiest:** open **[poseidondream.github.io/VPN-Poseidon](https://poseidondream.github.io/VPN-Poseidon/)**
on your phone or computer. It shows the download for your device first, with a picture of
each install step; on a computer, scan its QR code to open it on your phone. That's the
link to share.

### Windows

**1. Install OpenVPN (free): [download OpenVPN](https://openvpn.net/community-downloads/).**
Pick the Windows 64-bit installer (the `.msi` file) and run it with the default options. You
don't need an OpenVPN account.

**2. Download Free VPN:** open **[Releases](../../releases/latest)** and get one of these:

| File | What it is |
| --- | --- |
| `FreeVPN.exe` | The app as a single program. |
| `FreeVPN.zip` | The Python version. Also needs Python; see `README.txt` inside. |

Then follow [README.txt](README.txt): it covers setup, Discord-only mode, starting with
Windows, the icon next to the clock and troubleshooting.

### Android

On your phone, open the [download page](https://poseidondream.github.io/VPN-Poseidon/) and tap
**Download for Android** (or download **[FreeVPN.apk](../../releases/latest/download/FreeVPN.apk)**
here) and open it. Android asks once to allow installing apps from your browser; say yes. The
page shows each step with a picture. Then:

1. Open Free VPN and choose **Everything** or **Discord only**.
2. Tap the round button. The first time, Android asks to allow a VPN: tap **OK**.

In the menu (⋮), **Settings** has *Start with the phone* and *Connect when Free VPN
opens*. Free VPN updates itself: when there's a new version, tap **Update now**.
Details are in [android/README.md](android/README.md).

### iPhone

Apple only lets paid developers install VPN apps, so on iPhone Free VPN uses the free,
official **OpenVPN Connect** app with Free VPN's server list: open
**[poseidondream.github.io/VPN-Poseidon](https://poseidondream.github.io/VPN-Poseidon/)**
in Safari and follow the three iPhone steps. The servers are refreshed every hour.
On iPhone everything goes through the VPN (Discord-only needs Android or Windows).

## Features

- Connects to the closest server (the lowest ping from your computer or phone), or pick
  a country or a server yourself
- On Windows: a world map with the ping to every country. Click a dot to choose it
- **Everything** or **Discord only** (routes just Discord through the VPN, and never uses a
  server in a country that blocks Discord, such as Russia or Turkey). On Windows it
  checks that Discord answers, and goes on to the next server if it doesn't
- Remembers the servers that worked (marked ★) and prefers them
- Reconnects by itself if the connection drops
- Icon next to the clock; the X button asks before closing
- Starts with Windows and opens right away (optional), connects by itself in the mode you
  picked, e.g. Discord only (optional)
- Updates itself: on Windows a new release installs by itself (after a 15-second
  warning; Settings > Update automatically), on Android it's a one-tap update
- Light and dark look, sharp on high-DPI screens

## Privacy, honestly

Good for unblocking sites and hiding your IP from the websites you visit. Not for
anything where your safety depends on privacy: VPN Gate's volunteers keep connection
logs for at least two weeks.

## For developers

`FreeVPN.pyw` is the whole Windows app (Python standard library only). The Android app
is in [`android/`](android/README.md) and the download site (GitHub Pages) in `phone/`. The tests are in
[`tests/`](tests/README.md); GitHub runs them on Windows for every push
(see `.github/workflows/build.yml`). To release a new version, raise `APP_VERSION` in
`FreeVPN.pyw` and merge it into `main`: once the Windows tests pass, GitHub publishes release
`v<version>` with `FreeVPN.exe`, `FreeVPN.zip` and `FreeVPN.pyw`, and running copies of the
app install it by themselves (Windows) or offer it as an update (Android).
