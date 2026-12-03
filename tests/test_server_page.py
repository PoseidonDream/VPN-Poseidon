"""The phone server page (phone/make_server_page.py), made from the saved list.
Usage: python3 -I tests/test_server_page.py <work folder>"""
import html, os, re, shutil, subprocess, sys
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
site = os.path.join(WORK, "site")
run = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "phone", "make_server_page.py"), site,
                      "--servers-file", fixture], capture_output=True, text=True)
check("page made", run.returncode == 0, (run.stdout + run.stderr)[-300:])
page = open(os.path.join(site, "index.html"), encoding="utf-8").read()
links = re.findall(r'href="(ovpn/[^"]+)"', page)
check("every server has a download, and every download exists",
      len(links) == 46 and all(os.path.exists(os.path.join(site, l)) for l in links), str(len(links)))
check("names are escaped (no HTML injection)", "<img src=x" not in page and html.escape("<img src=x onerror=alert(1)>") in page)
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
check("iPhone steps, App Store link and Android app link are there",
      "apps.apple.com/app/openvpn-connect" in page and "releases/latest/download/FreeVPN.apk" in page)
print("\n%d/%d passed" % (sum(results), len(results))); sys.exit(0 if all(results) else 1)
