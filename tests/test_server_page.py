"""The download site (phone/make_server_page.py), made from the saved server list.
Usage: python3 -I tests/test_server_page.py <work folder>
Needs the segno package (the QR code)."""
import html, json, os, re, shutil, subprocess, sys
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, os.pardir)
WORK = sys.argv[1]
results = []
def check(name, cond, extra=""):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + name, extra, flush=True)

shutil.rmtree(WORK, ignore_errors=True); os.makedirs(WORK)
os.environ["HOME"] = os.environ["APPDATA"] = os.path.join(WORK, "home"); os.makedirs(os.environ["HOME"])
# A server whose name tries to inject HTML, to check the page escapes it.
csv_text = open(os.path.join(HERE, "fixtures", "servers.csv"), encoding="utf-8", newline="").read()
rows = csv_text.replace("\r\n", "\n").split("\n")
first = rows[2].split(",")
first[0] = '<img src=x onerror=alert(1)>'
rows[2] = ",".join(first)
fixture = os.path.join(WORK, "servers.csv")
open(fixture, "w", encoding="utf-8").write("\n".join(rows))

def make_site(name, release):
    """Make the site; release is GitHub's answer about the latest release (None: GitHub can't be asked)."""
    site = os.path.join(WORK, name)
    args = [sys.executable, "-I", os.path.join(ROOT, "phone", "make_server_page.py"), site, "--servers-file", fixture]
    release_file = os.path.join(WORK, name + "-release.json")
    if release is not None:
        json.dump(release, open(release_file, "w", encoding="utf-8"))
    args += ["--release-file", release_file]   # a missing file is like GitHub not answering
    run = subprocess.run(args, capture_output=True, text=True)
    check(f"site made ({name})", run.returncode == 0, (run.stdout + run.stderr)[-300:])
    return site, open(os.path.join(site, "index.html"), encoding="utf-8").read()

apk = "https://github.com/PoseidonDream/VPN-Poseidon/releases/latest/download/FreeVPN.apk"
site, page = make_site("site", {"tag_name": "v1.5", "assets": [
    {"name": "FreeVPN.exe", "size": 11000000}, {"name": "FreeVPN.apk", "size": 24400000}]})

# The download page.
check("Android: the button downloads the latest FreeVPN.apk", f'class="button" href="{apk}"' in page)
check("Android: version and size from the latest release", "Version 1.5 · 24 MB" in page)
check("Android: the 5 install steps, each with its picture",
      page.count('<div class="mock') == 5 and all(f'<b class="t">{n}. ' in page for n in range(1, 6)))
check("Android: the app's screenshots (light and dark) are on the site",
      all(f'img/{n}' in page and os.path.getsize(os.path.join(site, "img", n)) > 10000
          for n in ("app-light.png", "app-dark.png")))
qr = re.search(r'<div class="code">(<svg.*?</svg>)</div>', page, re.S)
import segno
want = segno.make("https://poseidondream.github.io/VPN-Poseidon/#android", error="m")
check("Android: a QR code for computers, which opens this page at the Android part",
      qr is not None and qr.group(1) == want.svg_inline(scale=1, border=2, dark="#000", light="#fff", omitsize=True))
check("iPhone: steps, App Store link and the Best servers profile",
      "apps.apple.com/app/openvpn-connect" in page and 'href="ovpn/FreeVPN-Best.ovpn"' in page
      and 'href="servers.html"' in page)
check("Windows: download link and the OpenVPN it needs",
      "releases/latest/download/FreeVPN.exe" in page and "openvpn.net/community-downloads" in page)
check("the visitor's own device comes first (script)", 'classList.add("yours")' in page)

# The server list.
servers = open(os.path.join(site, "servers.html"), encoding="utf-8").read()
links = re.findall(r'href="(ovpn/[^"]+)"', servers)
check("every server has a download, and every download exists",
      len(links) == 46 and all(os.path.exists(os.path.join(site, l)) for l in links), str(len(links)))
check("names are escaped (no HTML injection)",
      "<img src=x" not in servers and html.escape("<img src=x onerror=alert(1)>") in servers)
check("file names are safe", all(re.fullmatch(r"ovpn/[A-Za-z0-9-]+\.ovpn", l) for l in links))
best = open(os.path.join(site, "ovpn", "FreeVPN-Best.ovpn"), encoding="utf-8").read()
remotes = [l for l in best.splitlines() if l.startswith("remote ")]
check("Best servers: 5 servers, each with its protocol, and a 10 s move-on", len(remotes) == 5
      and all(re.fullmatch(r"remote [0-9.]+ \d+ (tcp|udp)", r) for r in remotes) and "server-poll-timeout 10" in best)
forbidden = ("script-security", "up ", "down ", "plugin", "management", "log ", "route-up", "<connection>")
ok = True
for name in os.listdir(os.path.join(site, "ovpn")):
    text = open(os.path.join(site, "ovpn", name), encoding="utf-8").read()
    ok &= all(f not in text for f in forbidden) and "<ca>" in text and "<cert>" in text and "<key>" in text
    ok &= text.count("<ca>") == 1
check("every profile is filtered and complete (certificates once)", ok)

# When the latest release has no FreeVPN.apk, or GitHub doesn't answer.
_, page = make_site("no-apk", {"tag_name": "v1.6", "assets": [{"name": "FreeVPN.exe", "size": 1}]})
check("no FreeVPN.apk in the latest release: the button opens the releases page",
      'class="button" href="https://github.com/PoseidonDream/VPN-Poseidon/releases/latest"' in page
      and "Version 1.6" not in page)
_, page = make_site("offline", None)
check("GitHub doesn't answer: the button still downloads the app, without a version",
      f'class="button" href="{apk}"' in page and "Version " not in page)
print("\n%d/%d passed" % (sum(results), len(results))); sys.exit(0 if all(results) else 1)
