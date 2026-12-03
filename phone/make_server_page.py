"""Make the Free VPN server page for phones (published on GitHub Pages).

Usage: python3 phone/make_server_page.py <output folder> [--servers-file servers.csv]

It downloads VPN Gate's free server list (or reads a saved copy), runs every
server through the same safety filter as the Windows app (FreeVPN.pyw), and
writes:
  index.html                  a page made for phones
  ovpn/FreeVPN-Best.ovpn      one profile with the 5 best servers; OpenVPN
                              Connect moves to the next one if one fails
  ovpn/<Country>-<server>.ovpn one profile per server
On iPhone these open in the free "OpenVPN Connect" app.
"""
import html
import importlib.machinery
import os
import re
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, os.pardir, "FreeVPN.pyw")
REPO = "PoseidonDream/VPN-Poseidon"
APK_URL = f"https://github.com/{REPO}/releases/latest/download/FreeVPN.apk"
OPENVPN_CONNECT_URL = "https://apps.apple.com/app/openvpn-connect/id590379981"
BEST_COUNT = 5
MAX_SERVERS = 120

app = importlib.machinery.SourceFileLoader("freevpn", APP).load_module()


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


def make(out_dir, servers, updated):
    shutil.rmtree(out_dir, ignore_errors=True)
    os.makedirs(os.path.join(out_dir, "ovpn"))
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
        e = html.escape
        ping = f"{s.ping} ms" if s.ping is not None else "—"
        rows.append(
            f'<li data-country="{e(s.country)}"><a href="ovpn/{name}.ovpn" download>'
            f'<span class="where"><b>{e(s.country)}</b><small>{e(s.host)} · {e(s.proto)}</small></span>'
            f'<span class="nums"><b>{e(app.fmt_speed(s.speed_bps))}</b><small>{e(ping)} · {s.sessions} users</small></span>'
            f'<span class="get" aria-hidden="true">↓</span></a></li>')
    countries = sorted({s.country for s in servers}, key=str.lower)
    options = "".join(f'<option>{html.escape(c)}</option>' for c in countries)
    best_where = ", ".join(sorted({s.country for s in best_group}))
    page = PAGE.format(updated=html.escape(updated), count=len(servers), options=options,
                       rows="\n".join(rows), best=len(best_group), best_where=html.escape(best_where),
                       apk=APK_URL, connect=OPENVPN_CONNECT_URL, repo=REPO)
    with open(os.path.join(out_dir, "index.html"), "w", encoding="utf-8") as f:
        f.write(page)
    return len(servers)


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>Free VPN servers</title>
<style>
:root {{
  --bg: #eef1f6; --card: #ffffff; --text: #17202c; --muted: #5c6878; --line: #dfe4ec;
  --accent: #2463eb; --on-accent: #ffffff; --soft: #e8f0fe; --soft-text: #173a78;
}}
@media (prefers-color-scheme: dark) {{
  :root {{
    --bg: #0e1217; --card: #171c24; --text: #e8ecf2; --muted: #93a0b1; --line: #2b3441;
    --accent: #5b95f8; --on-accent: #0b1220; --soft: #172741; --soft-text: #b8cdf5;
  }}
}}
* {{ box-sizing: border-box; }}
body {{ margin: 0; background: var(--bg); color: var(--text);
  font: 16px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }}
main {{ max-width: 640px; margin: 0 auto; padding: 20px 16px 40px; }}
h1 {{ font-size: 26px; margin: 4px 0 2px; }}
h2 {{ font-size: 18px; margin: 0 0 8px; }}
.muted, small {{ color: var(--muted); }}
.card {{ background: var(--card); border: 1px solid var(--line); border-radius: 16px; padding: 16px; margin: 14px 0; }}
.soft {{ background: var(--soft); color: var(--soft-text); border-color: transparent; }}
a {{ color: var(--accent); }}
.soft a {{ color: inherit; font-weight: 600; }}
ol {{ margin: 0; padding-left: 22px; }}
li + li {{ margin-top: 6px; }}
.button {{ display: block; text-align: center; background: var(--accent); color: var(--on-accent);
  text-decoration: none; font-weight: 700; border-radius: 12px; padding: 14px; margin-top: 12px; }}
select {{ width: 100%; font: inherit; padding: 10px 12px; border-radius: 10px; border: 1px solid var(--line);
  background: var(--card); color: var(--text); margin: 4px 0 8px; }}
ul.servers {{ list-style: none; margin: 0; padding: 0; }}
ul.servers li {{ margin: 0; border-top: 1px solid var(--line); }}
ul.servers li:first-child {{ border-top: 0; }}
ul.servers a {{ display: flex; align-items: center; gap: 12px; padding: 12px 2px; color: inherit; text-decoration: none; }}
.where {{ flex: 1; min-width: 0; }}
.where, .nums {{ display: flex; flex-direction: column; }}
.where small {{ overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
.nums {{ text-align: right; }}
.get {{ font-size: 20px; color: var(--accent); width: 24px; text-align: center; }}
</style>
</head>
<body>
<main>
  <h1>Free VPN servers</h1>
  <div class="muted">{count} free servers · updated {updated} · refreshed every hour</div>

  <section class="card">
    <h2>iPhone</h2>
    <ol>
      <li>Install <a href="{connect}">OpenVPN Connect</a> (free, from the App Store).</li>
      <li>Tap <b>Best servers</b> below and allow the download.</li>
      <li>Tap the download (or open it from the Files app, in Downloads), choose
        <b>Share → OpenVPN</b>, then <b>Add</b> and <b>Connect</b>.</li>
    </ol>
    <a class="button" href="ovpn/FreeVPN-Best.ovpn" download>Best servers (automatic)</a>
    <p class="muted"><small>One profile with the {best} best servers ({best_where}): if one
      doesn't answer, OpenVPN Connect tries the next. Volunteer servers come and go, so download
      it again every few days. On iPhone everything goes through the VPN: Discord-only needs the
      Android or Windows app.</small></p>
  </section>

  <section class="card soft">
    On Android? Get the <a href="{apk}">Free VPN app</a>: Quick Connect, Discord only,
    and it updates itself. On Windows, see <a href="https://github.com/{repo}#readme">Free VPN for Windows</a>.
  </section>

  <section class="card">
    <h2>Or pick a server</h2>
    <select id="country" aria-label="Country"><option value="">All countries</option>{options}</select>
    <ul class="servers" id="servers">
{rows}
    </ul>
  </section>

  <p class="muted"><small>Servers come from <a href="https://www.vpngate.net/en/">VPN Gate</a>, a free
    research project at the University of Tsukuba; volunteers run them and keep connection logs
    for at least 2 weeks. Good for unblocking sites and hiding your IP; don't rely on it for
    anything sensitive. Every profile here has been through Free VPN's safety filter, which keeps
    only connection settings. Source: <a href="https://github.com/{repo}">github.com/{repo}</a></small></p>
</main>
<script>
document.getElementById("country").addEventListener("change", function () {{
  var want = this.value;
  document.querySelectorAll("#servers li").forEach(function (li) {{
    li.hidden = want !== "" && li.getAttribute("data-country") !== want;
  }});
}});
</script>
</body>
</html>
"""


def main():
    args = sys.argv[1:]
    if not args:
        sys.exit(__doc__)
    out_dir = args[0]
    if "--servers-file" in args:
        with open(args[args.index("--servers-file") + 1], encoding="utf-8") as f:
            text = f.read()
    else:
        text = app.http_get(app.SERVER_LIST_URL).decode("utf-8", "replace")
    servers = app.parse_server_list(text)
    if len(servers) < BEST_COUNT:
        sys.exit(f"Only {len(servers)} usable servers; not publishing.")
    count = make(out_dir, servers, time.strftime("%d %b %Y %H:%M UTC", time.gmtime()))
    print(f"Wrote {count} servers to {out_dir}")


if __name__ == "__main__":
    main()
