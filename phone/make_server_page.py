"""Make Free VPN's download site (published on GitHub Pages).

Usage: python3 phone/make_server_page.py <output folder>
           [--servers-file servers.csv] [--release-file release.json]

It downloads VPN Gate's free server list (or reads a saved copy), runs every
server through the same safety filter as the Windows app (FreeVPN.pyw), asks
GitHub which release is the latest (or reads a saved answer), and writes:
  index.html                   the download page: Android (download button, a QR
                               code for computers, the install steps with
                               pictures), iPhone and Windows
  servers.html                 every server, for OpenVPN Connect on iPhone
  ovpn/FreeVPN-Best.ovpn       one profile with the 5 best servers; OpenVPN
                               Connect moves to the next one if one fails
  ovpn/<Country>-<server>.ovpn one profile per server
  img/                         the app's screenshots (phone/img)
If GitHub doesn't answer, the page still works, without the version and size.
The QR code needs the "segno" package; without it the page has no QR code.
"""
import html
import importlib.machinery
import json
import os
import re
import shutil
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, os.pardir, "FreeVPN.pyw")
REPO = "PoseidonDream/VPN-Poseidon"
OWNER, NAME = REPO.split("/")
SITE_URL = f"https://{OWNER.lower()}.github.io/{NAME}/"
RELEASES_URL = f"https://github.com/{REPO}/releases/latest"
APK_URL = f"https://github.com/{REPO}/releases/latest/download/FreeVPN.apk"
EXE_URL = f"https://github.com/{REPO}/releases/latest/download/FreeVPN.exe"
LATEST_API = f"https://api.github.com/repos/{REPO}/releases/latest"
OPENVPN_CONNECT_URL = "https://apps.apple.com/app/openvpn-connect/id590379981"
OPENVPN_WINDOWS_URL = "https://openvpn.net/community-downloads/"
BEST_COUNT = 5
MAX_SERVERS = 120

app = importlib.machinery.SourceFileLoader("freevpn", APP).load_module()
e = html.escape


def slug(text):
    """Safe for a file name and a URL: letters, digits and dashes only."""
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-")[:60] or "server"


def common_part(config):
    return "\n".join(line for line in config.splitlines()
                     if line and not line.startswith(("remote ", "proto ")))


def best_profile(servers):
    """One config with several servers (same certificates and settings), tried
    in order; server-poll-timeout makes the app move on after 10 seconds."""
    base = common_part(servers[0].config)
    group = [s for s in servers if common_part(s.config) == base][:BEST_COUNT]
    lines = []
    for line in base.splitlines():
        lines.append(line)
        if line.startswith("dev "):
            for s in group:
                remote = next(l for l in s.config.splitlines() if l.startswith("remote ")).split()
                lines.append(f"remote {remote[1]} {remote[2]} {s.proto.lower()}")
    lines.append("server-poll-timeout 10")
    return "\n".join(lines) + "\n", group


def latest_release(path=None):
    """(tag, size of FreeVPN.apk in bytes) for the latest release, (tag, None) if it
    has no FreeVPN.apk, or None if GitHub can't be asked."""
    try:
        if path:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        else:
            headers = {"Accept": "application/vnd.github+json", "User-Agent": "FreeVPN-site"}
            if os.environ.get("GITHUB_TOKEN"):
                headers["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
            with urllib.request.urlopen(urllib.request.Request(LATEST_API, headers=headers), timeout=20) as r:
                data = json.load(r)
        apk = next((a for a in data.get("assets", []) if a.get("name") == "FreeVPN.apk"), None)
        return str(data.get("tag_name", "")), (int(apk["size"]) if apk else None)
    except Exception as ex:
        print(f"Couldn't ask GitHub for the latest release ({ex}); the page won't show the version.")
        return None


def qr_svg(url):
    """The QR code as inline SVG (black on white, which every camera reads)."""
    try:
        import segno
    except ImportError:
        print("The segno package isn't installed, so the page has no QR code.")
        return ""
    return segno.make(url, error="m").svg_inline(scale=1, border=2, dark="#000", light="#fff",
                                                 omitsize=True)


def make(out_dir, servers, updated, release=None):
    shutil.rmtree(out_dir, ignore_errors=True)
    os.makedirs(os.path.join(out_dir, "ovpn"))
    shutil.copytree(os.path.join(HERE, "img"), os.path.join(out_dir, "img"))
    servers = servers[:MAX_SERVERS]
    best_text, best_group = best_profile(servers)
    with open(os.path.join(out_dir, "ovpn", "FreeVPN-Best.ovpn"), "w", encoding="utf-8") as f:
        f.write(best_text)

    rows, used = [], set()
    for s in servers:
        name = f"{slug(s.country)}-{slug(s.host)}"
        while name in used:
            name += "-2"
        used.add(name)
        with open(os.path.join(out_dir, "ovpn", name + ".ovpn"), "w", encoding="utf-8") as f:
            f.write(s.config)
        ping = f"{s.ping} ms" if s.ping is not None else "—"
        rows.append(
            f'<li data-country="{e(s.country)}"><a href="ovpn/{name}.ovpn" download>'
            f'<span class="where"><b>{e(s.country)}</b><small>{e(s.host)} · {e(s.proto)}</small></span>'
            f'<span class="nums"><b>{e(app.fmt_speed(s.speed_bps))}</b><small>{e(ping)} · {s.sessions} users</small></span>'
            f'<span class="get" aria-hidden="true">↓</span></a></li>')
    countries = sorted({s.country for s in servers}, key=str.lower)
    best_where = ", ".join(sorted({s.country for s in best_group}))

    # The Android button: the APK of the latest release. A release without one
    # (the signing key wasn't set up) gets the releases page instead.
    apk_url, apk_note = APK_URL, "Free · no account · updates itself"
    if release:
        tag, size = release
        if size:
            apk_note = f"Version {e(tag.lstrip('v'))} · {round(size / 1e6)} MB · free, no account"
        else:
            apk_url = RELEASES_URL
    qr = qr_svg(SITE_URL + "#android")
    qr_block = (f'<div class="qr"><div class="code">{qr}</div><p><b>On a computer?</b> Point your '
                f"phone's camera at this code to open this page on your phone.</p></div>") if qr else ""

    common = dict(style=STYLE, icon=ICON_SVG, favicon=FAVICON, updated=e(updated), count=len(servers),
                  repo=REPO, site=SITE_URL, connect=OPENVPN_CONNECT_URL)
    pages = {
        "index.html": DOWNLOAD_PAGE.format(
            **common, apk=apk_url, apk_note=apk_note, qr=qr_block, exe=EXE_URL,
            openvpn=OPENVPN_WINDOWS_URL, best=len(best_group), best_where=e(best_where),
            steps=STEPS, script=DOWNLOAD_SCRIPT),
        "servers.html": SERVERS_PAGE.format(
            **common, rows="\n".join(rows), best=len(best_group), best_where=e(best_where),
            options="".join(f"<option>{e(c)}</option>" for c in countries), script=SERVERS_SCRIPT),
    }
    for name, text in pages.items():
        with open(os.path.join(out_dir, name), "w", encoding="utf-8") as f:
            f.write(text)
    return len(servers)


# The app's icon: the power symbol on blue (as in android/overlay ... freevpn_icon_foreground.xml).
ICON_SVG = ('<svg class="icon" viewBox="0 0 108 108" aria-hidden="true"><rect width="108" height="108" '
            'rx="26" fill="#2463EB"/><path d="M41.27,41.27 A18,18 0 1,0 66.73,41.27 M54,32 L54,51" '
            'fill="none" stroke="#fff" stroke-width="6" stroke-linecap="round"/></svg>')
FAVICON = ("data:image/svg+xml," + ICON_SVG.replace('class="icon" ', 'xmlns="http://www.w3.org/2000/svg" ')
           .replace('aria-hidden="true"', "").replace("#", "%23").replace('"', "'"))

STYLE = """
:root {
  --bg: #eef1f6; --card: #ffffff; --text: #17202c; --muted: #5c6878; --line: #dfe4ec;
  --accent: #2463eb; --on-accent: #ffffff; --soft: #e8f0fe; --soft-text: #173a78;
  --frame: #2a313c; --screen: #ffffff; --screen-text: #1f2329; --screen-muted: #c9ced6;
  --dialog: #f3f1f8; --dim: rgba(20, 24, 32, 0.38); --tap: #f59e0b;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0e1217; --card: #171c24; --text: #e8ecf2; --muted: #93a0b1; --line: #2b3441;
    --accent: #5b95f8; --on-accent: #0b1220; --soft: #172741; --soft-text: #b8cdf5;
    --frame: #3a4352; --screen: #1d2027; --screen-text: #e6e8ec; --screen-muted: #3c424d;
    --dialog: #2a2d35; --dim: rgba(0, 0, 0, 0.5);
  }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--text);
  font: 16px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
main { max-width: 860px; margin: 0 auto; padding: 20px 16px 40px; }
header { display: flex; align-items: center; gap: 14px; margin: 6px 0 4px; }
header .icon { width: 52px; height: 52px; flex: none; }
h1 { font-size: 28px; margin: 0; line-height: 1.15; }
h2 { font-size: 21px; margin: 0 0 6px; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
h3 { font-size: 17px; margin: 22px 0 2px; }
p { margin: 6px 0; }
.muted, small { color: var(--muted); }
.small { font-size: 14px; }
.card { background: var(--card); border: 1px solid var(--line); border-radius: 18px; padding: 18px; margin: 14px 0; }
.soft { background: var(--soft); color: var(--soft-text); border-color: transparent; }
a { color: var(--accent); }
ol { margin: 8px 0 0; padding-left: 22px; }
ol li + li { margin-top: 6px; }
.button { display: block; text-align: center; background: var(--accent); color: var(--on-accent);
  text-decoration: none; font-weight: 700; font-size: 17px; border-radius: 14px; padding: 15px; margin: 14px 0 6px; }
.button:focus-visible { outline: 3px solid var(--tap); outline-offset: 2px; }
.badge { display: none; font-size: 12px; font-weight: 700; letter-spacing: .02em; color: var(--soft-text);
  background: var(--soft); border-radius: 999px; padding: 2px 9px; }
.yours .badge { display: inline-block; }
.yours { border-color: var(--accent); box-shadow: 0 0 0 1px var(--accent); }
.hero { display: flex; gap: 18px; align-items: center; }
.hero-text { flex: 1 1 auto; min-width: 0; }
.shot { flex: none; width: 150px; }
.shot img { display: block; width: 100%; height: auto; border-radius: 16px; border: 5px solid var(--frame); }
@media (max-width: 420px) { .shot { width: 112px; } .hero { gap: 12px; } }
.qr { display: flex; gap: 16px; align-items: center; margin-top: 16px; padding: 14px; border-radius: 14px;
  background: var(--soft); color: var(--soft-text); }
.qr .code { flex: none; width: 128px; background: #fff; border-radius: 10px; padding: 6px; line-height: 0; }
.qr svg { width: 100%; height: auto; display: block; }
@media (hover: none) and (pointer: coarse) { .qr { display: none; } }
.on-phone .qr { display: none; }
ol.steps { list-style: none; padding: 0; margin: 12px 0 0; display: grid; gap: 16px 12px;
  grid-template-columns: repeat(auto-fill, minmax(140px, 1fr)); }
ol.steps li { margin: 0; font-size: 14px; }
ol.steps .t { display: block; font-size: 15px; margin-bottom: 2px; }
/* The drawn phone screens of the install steps. */
.mock { position: relative; width: 100%; max-width: 168px; aspect-ratio: 9 / 15; margin: 0 auto 10px;
  border: 5px solid var(--frame); border-radius: 20px; background: var(--screen); color: var(--screen-text);
  overflow: hidden; font-size: 10px; line-height: 1.3; }
.mock .bar { height: 14px; background: var(--screen-muted); opacity: .55; }
.mock .lines { padding: 10px; }
.mock .lines i { display: block; height: 7px; border-radius: 4px; background: var(--screen-muted); margin: 0 0 7px; }
.mock .lines i:nth-child(2n) { width: 70%; }
.mock.dim::after { content: ""; position: absolute; inset: 0; background: var(--dim); }
.mock .dialog { position: absolute; left: 8px; right: 8px; top: 30%; z-index: 1; background: var(--dialog);
  border-radius: 12px; padding: 10px; box-shadow: 0 6px 20px rgba(0, 0, 0, .25); }
.mock .dialog b { display: block; font-size: 11px; margin-bottom: 3px; }
.mock .btns { display: flex; justify-content: flex-end; gap: 4px; margin-top: 8px; font-weight: 700; color: var(--accent); }
.mock .btns span { padding: 3px 4px; border-radius: 6px; }
.mock .tap { box-shadow: 0 0 0 2px var(--tap); position: relative; }
.mock .tap::after { content: ""; position: absolute; right: -6px; bottom: -6px; width: 12px; height: 12px;
  border-radius: 50%; background: var(--tap); opacity: .85; animation: tap 1.6s ease-in-out infinite; }
@keyframes tap { 0%, 100% { transform: scale(.7); } 50% { transform: scale(1.15); } }
@media (prefers-reduced-motion: reduce) { .mock .tap::after { animation: none; } }
.mock .snack { position: absolute; left: 6px; right: 6px; bottom: 12px; background: #2d3138; color: #f1f3f6;
  border-radius: 10px; padding: 8px; display: flex; align-items: center; gap: 6px; }
.mock .snack span:first-child { flex: 1; min-width: 0; }
.mock .snack .tap { flex: none; color: #9cc0ff; font-weight: 700; padding: 2px 5px; border-radius: 6px; }
.mock .title { font-size: 15px; font-weight: 600; padding: 12px 10px 8px; }
.mock .row { display: flex; align-items: center; gap: 8px; padding: 8px 10px; }
.mock .dot { width: 18px; height: 18px; border-radius: 50%; background: #4285f4; flex: none; }
.mock .switch { margin-left: auto; width: 26px; height: 15px; border-radius: 999px; background: var(--accent); position: relative; flex: none; }
.mock .switch::before { content: ""; position: absolute; right: 2px; top: 2px; width: 11px; height: 11px; border-radius: 50%; background: #fff; }
.mock .appicon { width: 30px; height: 30px; margin: 2px auto 6px; display: block; }
.mock .center { text-align: center; }
select { width: 100%; font: inherit; padding: 10px 12px; border-radius: 10px; border: 1px solid var(--line);
  background: var(--card); color: var(--text); margin: 4px 0 8px; }
ul.servers { list-style: none; margin: 0; padding: 0; }
ul.servers li { margin: 0; border-top: 1px solid var(--line); }
ul.servers li:first-child { border-top: 0; }
ul.servers a { display: flex; align-items: center; gap: 12px; padding: 12px 2px; color: inherit; text-decoration: none; }
.where { flex: 1; min-width: 0; }
.where, .nums { display: flex; flex-direction: column; }
.where small { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.nums { text-align: right; }
.get { font-size: 20px; color: var(--accent); width: 24px; text-align: center; }
.back { display: inline-block; margin-bottom: 8px; text-decoration: none; font-weight: 600; }
footer { margin-top: 18px; }
"""

ICON_SMALL = ICON_SVG.replace('class="icon"', 'class="appicon"')
STEPS = f"""
    <li><div class="mock dim" aria-hidden="true"><div class="bar"></div><div class="lines"><i></i><i></i><i></i><i></i><i></i></div>
        <div class="dialog"><b>File might be harmful</b>Do you want to download FreeVPN.apk anyway?
        <div class="btns"><span>Cancel</span><span class="tap">Download anyway</span></div></div></div>
      <b class="t">1. Download</b>Tap <b>Download for Android</b>. Your browser warns about every app from
      outside the Play Store: tap <b>Download anyway</b>.</li>
    <li><div class="mock" aria-hidden="true"><div class="bar"></div><div class="lines"><i></i><i></i><i></i><i></i><i></i><i></i><i></i></div>
        <div class="snack"><span>FreeVPN.apk downloaded</span><span class="tap">Open</span></div></div>
      <b class="t">2. Open it</b>Tap <b>Open</b> when it's done. (Or find <b>FreeVPN.apk</b> in the
      <i>Files</i> app, in <i>Downloads</i>.)</li>
    <li><div class="mock" aria-hidden="true"><div class="bar"></div><div class="title">Install unknown apps</div>
        <div class="row"><span class="dot"></span>Chrome</div>
        <div class="row tap">Allow from this source<span class="switch"></span></div></div>
      <b class="t">3. Allow it, once</b>Android asks first: tap <b>Settings</b>, switch on
      <b>Allow from this source</b>, then go back.</li>
    <li><div class="mock dim" aria-hidden="true"><div class="bar"></div><div class="lines"><i></i><i></i><i></i></div>
        <div class="dialog center">{ICON_SMALL}<b>Free VPN</b>Do you want to install this app?
        <div class="btns"><span>Cancel</span><span class="tap">Install</span></div></div></div>
      <b class="t">4. Install</b>Tap <b>Install</b>. If Google Play Protect asks, let it scan the app;
      if it warns, tap <b>More details</b>, then <b>Install anyway</b>.</li>
    <li><div class="mock dim" aria-hidden="true"><div class="bar"></div><div class="lines"><i></i><i></i><i></i></div>
        <div class="dialog"><b>Connection request</b>Free VPN wants to set up a VPN connection…
        <div class="btns"><span>Cancel</span><span class="tap">OK</span></div></div></div>
      <b class="t">5. Connect</b>Open Free VPN and tap the round button. The first time, Android asks to
      allow a VPN: tap <b>OK</b>.</li>"""

DOWNLOAD_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>Free VPN</title>
<meta name="description" content="Free VPN for Android, iPhone and Windows: free public servers, everything or Discord only. No account, no sign-up, no payment.">
<meta property="og:title" content="Free VPN">
<meta property="og:description" content="Free VPN for Android, iPhone and Windows. Everything or Discord only. No account, no payment.">
<meta property="og:image" content="{site}img/app-light.png">
<meta property="og:url" content="{site}">
<link rel="icon" href="{favicon}">
<style>{style}</style>
</head>
<body>
<main>
  <header>{icon}<div><h1>Free VPN</h1>
    <div class="muted">Free public servers, for everything or just Discord. No account, no sign-up, no payment.</div></div></header>

  <div id="platforms">
  <section class="card" id="android">
    <div class="hero">
      <div class="hero-text">
        <h2>Android <span class="badge">This phone</span></h2>
        <p>One tap to connect, <b>Everything</b> or <b>Discord only</b> (games keep your normal
          connection), and it updates itself.</p>
        <a class="button" href="{apk}">Download for Android</a>
        <div class="muted small">{apk_note}</div>
      </div>
      <picture class="shot">
        <source srcset="img/app-dark.png" media="(prefers-color-scheme: dark)">
        <img src="img/app-light.png" width="360" height="673" alt="Free VPN on Android, connected to a server in Japan">
      </picture>
    </div>
    {qr}
    <h3>Installing it the first time</h3>
    <p class="muted small">Apps from outside the Play Store need a yes from you, once. It takes a minute:</p>
    <ol class="steps">{steps}
    </ol>
    <p class="muted small">After that, Free VPN keeps itself up to date: when there's a new version, tap <b>Update now</b>.</p>
  </section>

  <section class="card" id="iphone">
    <h2>iPhone <span class="badge">This phone</span></h2>
    <p>Apple only lets paid developers publish VPN apps, so on iPhone Free VPN uses the free,
      official OpenVPN Connect app with our list of servers.</p>
    <ol>
      <li>Install <a href="{connect}">OpenVPN Connect</a> (free, from the App Store).</li>
      <li>Tap <b>Best servers</b> below and allow the download.</li>
      <li>Tap the download (or open it from the Files app, in Downloads), choose
        <b>Share → OpenVPN</b>, then <b>Add</b> and <b>Connect</b>.</li>
    </ol>
    <a class="button" href="ovpn/FreeVPN-Best.ovpn" download>Best servers (automatic)</a>
    <p class="muted small">One profile with the {best} best servers ({best_where}): if one doesn't
      answer, OpenVPN Connect tries the next. Servers come and go, so download it again every few
      days, or <a href="servers.html">pick a server yourself</a> ({count} servers, refreshed every hour).
      On iPhone everything goes through the VPN: Discord only needs Android or Windows.</p>
  </section>

  <section class="card" id="windows">
    <h2>Windows <span class="badge">This computer</span></h2>
    <p>The same app for your PC: Everything or Discord only, an icon next to the clock, and it can
      start with Windows.</p>
    <a class="button" href="{exe}">Download for Windows</a>
    <p class="muted small">Install <a href="{openvpn}">OpenVPN</a> (free) first. If Windows says it
      protected your PC, click <b>More info</b>, then <b>Run anyway</b>. Setup and tips are in
      <a href="https://github.com/{repo}/blob/main/README.txt">README.txt</a>.</p>
  </section>
  </div>

  <footer class="muted small">
    <p>Servers come from <a href="https://www.vpngate.net/en/">VPN Gate</a>, a free research project at
      the University of Tsukuba; volunteers run them and keep connection logs for at least 2 weeks.
      Good for unblocking sites and hiding your IP; don't rely on it for anything sensitive.</p>
    <p>Free VPN is open source: <a href="https://github.com/{repo}">github.com/{repo}</a>.
      The Android app is built on OpenVPN for Android (GPLv2). Updated {updated}.</p>
  </footer>
</main>
<script>{script}</script>
</body>
</html>
"""

# Put the card for the visitor's own device first, and mark it.
DOWNLOAD_SCRIPT = """
(function () {
  var ua = navigator.userAgent, id = null;
  if (/Android/i.test(ua)) id = "android";
  else if (/iPhone|iPad|iPod/i.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1)) id = "iphone";
  else if (/Windows/i.test(ua)) id = "windows";
  var card = id && document.getElementById(id);
  if (!card) return;
  card.classList.add("yours");
  if (id !== "windows") document.body.classList.add("on-phone");   // no QR code to scan on the phone itself
  card.parentNode.insertBefore(card, card.parentNode.firstElementChild);
})();
"""

SERVERS_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>Free VPN servers</title>
<link rel="icon" href="{favicon}">
<style>{style}</style>
</head>
<body>
<main>
  <a class="back" href="./">← Free VPN</a>
  <h1>Free VPN servers</h1>
  <div class="muted">{count} free servers · updated {updated} · refreshed every hour</div>

  <section class="card">
    <p>For <a href="{connect}">OpenVPN Connect</a> on iPhone: tap a server and allow the download,
      then open it, choose <b>Share → OpenVPN</b>, then <b>Add</b> and <b>Connect</b>.</p>
    <a class="button" href="ovpn/FreeVPN-Best.ovpn" download>Best servers (automatic)</a>
    <p class="muted small">One profile with the {best} best servers ({best_where}): if one doesn't
      answer, OpenVPN Connect tries the next.</p>
  </section>

  <section class="card">
    <h2>Pick a server</h2>
    <select id="country" aria-label="Country"><option value="">All countries</option>{options}</select>
    <ul class="servers" id="servers">
{rows}
    </ul>
  </section>

  <footer class="muted small">
    <p>Servers come from <a href="https://www.vpngate.net/en/">VPN Gate</a>, a free research project at
      the University of Tsukuba; volunteers run them and keep connection logs for at least 2 weeks.
      Every profile here has been through Free VPN's safety filter, which keeps only connection
      settings. Source: <a href="https://github.com/{repo}">github.com/{repo}</a></p>
  </footer>
</main>
<script>{script}</script>
</body>
</html>
"""

SERVERS_SCRIPT = """
document.getElementById("country").addEventListener("change", function () {
  var want = this.value;
  document.querySelectorAll("#servers li").forEach(function (li) {
    li.hidden = want !== "" && li.getAttribute("data-country") !== want;
  });
});
"""


def main():
    args = sys.argv[1:]
    if not args or args[0].startswith("--"):
        sys.exit(__doc__)
    out_dir = args[0]
    if "--servers-file" in args:
        with open(args[args.index("--servers-file") + 1], encoding="utf-8") as f:
            text = f.read()
    else:
        text = app.http_get(app.SERVER_LIST_URL).decode("utf-8", "replace")
    release_file = args[args.index("--release-file") + 1] if "--release-file" in args else None
    servers = app.parse_server_list(text)
    if len(servers) < BEST_COUNT:
        sys.exit(f"Only {len(servers)} usable servers; not publishing.")
    count = make(out_dir, servers, time.strftime("%d %b %Y %H:%M UTC", time.gmtime()),
                 latest_release(release_file))
    print(f"Wrote the download page and {count} servers to {out_dir}")


if __name__ == "__main__":
    main()
