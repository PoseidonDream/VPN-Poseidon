"""Updates: asking GitHub, downloading and checking the new version, the helper
that swaps it in, and the window's part. A local web server plays GitHub.
Usage: test_update.py <work folder> <FreeVPN.pyw>   (needs Tk and a display)"""
import base64, gc, http.server, importlib.machinery, json, os, re, shutil, socketserver, sys, tempfile, threading, time
S, APP = sys.argv[1], os.path.abspath(sys.argv[2])
HERE = os.path.dirname(os.path.abspath(__file__))
home = os.path.join(S, "home-update"); shutil.rmtree(home, ignore_errors=True); os.makedirs(home)
os.environ["HOME"] = os.environ["APPDATA"] = home
mod = importlib.machinery.SourceFileLoader("freevpn", APP).load_module()
shutil.copy(os.path.join(HERE, "fixtures", "servers.csv"), os.path.join(mod.data_dir(), "servers.csv"))
mod.SERVER_LIST_URL = mod.IP_CHECK_URL = "http://127.0.0.1:9/"
results = []
def check(name, cond, extra=""):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + name, extra, flush=True)

# ---- versions ----
check("newer versions are recognised", all(mod.is_newer(a, b) for a, b in [("1.5", "1.4"), ("1.10", "1.9"), ("v2", "1.9.9"), ("1.4.1", "1.4")]))
check("same or older versions are not", not any(mod.is_newer(a, b) for a, b in [("1.4", "1.4"), ("1.3", "1.4"), ("v1.4.0", "1.4"), ("garbage", "1.4"), ("", "1.4")]))

# ---- a fake GitHub ----
source = open(APP, encoding="utf-8").read()
NEW = re.sub(r'^APP_VERSION = "[^"]+"', 'APP_VERSION = "9.9"', source, count=1, flags=re.M).encode("utf-8")
files = {"/download/v9.9/FreeVPN.pyw": NEW, "/download/v9.9/FreeVPN.exe": b"MZ" + b"\0" * (2 * 1024 * 1024)}
release = {}
class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        if self.path == "/latest":
            body = json.dumps(release).encode()
        elif self.path in files:
            body = files[self.path]
        else:
            self.send_response(404); self.end_headers(); return
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler); server.daemon_threads = True
threading.Thread(target=server.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{server.server_address[1]}"
mod.UPDATE_API = base + "/latest"; mod.UPDATE_DOWNLOAD_PREFIX = base + "/download/"
def make_release(tag="v9.9", name="FreeVPN.pyw", url=None, size=None, **extra):
    release.clear()
    release.update({"tag_name": tag, "html_url": base + "/page", "draft": False, "prerelease": False, "assets": [
        {"name": name, "browser_download_url": url or f"{base}/download/v9.9/{name}", "size": len(files[f"/download/v9.9/{name}"]) if size is None else size}]}, **extra)

make_release()
u = mod.check_for_update()
check("a newer release is found, with its download", u and u["version"] == "9.9" and u["url"].endswith("/FreeVPN.pyw") and u["size"] == len(NEW), str(u))
make_release(tag="v" + mod.APP_VERSION); check("the same version: nothing to do", mod.check_for_update() is None)
make_release(prerelease=True); check("test releases are ignored", mod.check_for_update() is None)
make_release(draft=True); check("unfinished releases are ignored", mod.check_for_update() is None)
make_release(name="FreeVPN.exe"); check("no file for this kind of copy: nothing to do", mod.check_for_update() is None)
make_release(url="https://evil.example/FreeVPN.pyw"); check("downloads from anywhere else are refused", mod.check_for_update() is None)

folder = tempfile.mkdtemp(dir=S)
make_release(); u = mod.check_for_update()
path = mod.download_update(u, folder)
check("download: saved as FreeVPN.pyw.new and identical", path == os.path.join(folder, "FreeVPN.pyw.new") and open(path, "rb").read() == NEW)
def refused(update, label):
    try: mod.download_update(update, folder); ok = False
    except Exception as exc: ok = True; label += f" ({exc})"
    check("download refused: " + label, ok)
refused(dict(u, size=len(NEW) + 5), "incomplete")
files["/download/v9.9/broken.pyw"] = NEW[:len(NEW) // 2]
refused(dict(u, url=base + "/download/v9.9/broken.pyw", size=0), "damaged file")
refused(dict(u, version="9.8"), "different version inside")
mod.update_file_name = lambda: "FreeVPN.exe"
p = mod.download_update({"version": "9.9", "url": base + "/download/v9.9/FreeVPN.exe", "size": 0}, folder)
check("download (.exe copy): a Windows program is accepted", p.endswith("FreeVPN.exe.new"))
files["/download/v9.9/fake.exe"] = b"<html>not a program</html>" * 50000
refused({"version": "9.9", "url": base + "/download/v9.9/fake.exe", "size": 0}, "not a Windows program")
mod.update_file_name = lambda: "FreeVPN.pyw"

# ---- the helper ----
def ps_strings(script):
    out, i, code = [], 0, ""
    while i < len(script):
        if script[i] == "'":
            out.append(("code", code)); code = ""; j = i + 1; val = ""
            while True:
                if script[j] == "'":
                    if script[j + 1:j + 2] == "'": val += "'"; j += 2; continue
                    break
                val += script[j]; j += 1
            out.append(("str", val)); i = j + 1
        else: code += script[i]; i += 1
    out.append(("code", code)); return out
new_f, target, prog, args, fold = r"C:\Users\Ana O'Neil\Free VPN\FreeVPN.pyw.new", r"C:\Users\Ana O'Neil\Free VPN\FreeVPN.pyw", r"C:\Py\pythonw.exe", '"C:\\Users\\Ana O\'Neil\\Free VPN\\FreeVPN.pyw" --updated --resume', r"C:\Users\Ana O'Neil\Free VPN"
cmd = mod.update_helper_command(new_f, target, prog, args, fold, 4321)
script = base64.b64decode(cmd[-1]).decode("utf-16-le"); parts = ps_strings(script)
codes = "".join(t for k, t in parts if k == "code"); strings = [t for k, t in parts if k == "str"]
check("helper: hidden PowerShell with an encoded script", cmd[-2] == "-EncodedCommand" and "-NoProfile" in cmd)
check("helper: waits for this app to close first", "Wait-Process -Id 4321 -Timeout 90" in codes)
check("helper: moves the new file over the old one (retrying), then starts it",
      "Move-Item -LiteralPath  -Destination  -Force" in codes and "Start-Process -FilePath  -ArgumentList  -WorkingDirectory " in codes
      and strings[1:6] == [new_f, target, prog, args, fold] and codes.index("Move-Item") < codes.index("Start-Process"), str(strings))
check("helper: braces balanced", codes.count("{") == codes.count("}"))

# ---- the window ----
import tkinter as tk
make_release()
mod.UPDATE_FIRST_CHECK_MS = 300
mod.UPDATE_COUNTDOWN = 3
fake_target = os.path.join(folder, "FreeVPN.pyw"); shutil.copy(APP, fake_target)
mod.this_program_file = lambda: fake_target
helpers = []; mod.start_update_helper = helpers.append
os.environ.setdefault("FREEVPN_OPENVPN", os.path.join(HERE, "fake_openvpn.py"))
os.environ["FAKE_STATE_DIR"] = os.path.join(S, "state-update"); shutil.rmtree(os.environ["FAKE_STATE_DIR"], ignore_errors=True); os.environ["FAKE_MODE"] = "ok"
mod.TRAY_SUPPORTED = False
def pump(sec, until=None):
    end = time.time() + sec
    while time.time() < end:
        root.update(); time.sleep(0.02)
        if until and until(): return True
    return bool(until and until())
def set_tried(version):
    s = mod.load_settings(); s["update_tried"] = version; mod.save_settings(s)
root = app = None
def new_app():
    """A new window. What's left of the last one is tidied up here, first: when Python
    does that in a background thread instead, each of its pictures holds that thread
    up for a second (it waits for Tk), and loading the server list can take 20+ s."""
    global root, app
    root = app = None
    gc.collect()
    root = tk.Tk(); app = mod.App(root)
new_app()
destroyed = []; root.destroy = lambda: destroyed.append(1)
check("window: a new version it finds by itself counts down to installing",
      pump(10, lambda: app.update_banner.winfo_ismapped()) and re.fullmatch(r"Free VPN 9\.9 installs in [1-3] seconds?", app.update_title.get())
      and app.countdown_job is not None and app.update_later_btn.cget("text") == "Not now", app.update_title.get())
app.update_later_btn.invoke(); pump(4)
check("window: Not now stops the countdown: nothing installed", not app.update_banner.winfo_ismapped() and app.countdown_job is None and not helpers and not destroyed)
app.show_tab("settings"); app.check_update(manual=True)
check("window: Settings > Check now offers it, without a countdown", pump(10, lambda: "9.9 is available" in app.update_status.get())
      and app.update_title.get() == "Free VPN 9.9 is available" and app.countdown_job is None, app.update_status.get())
app.show_tab("servers")
app.update_later_btn.invoke(); pump(0.3)
check("window: Not now hides it", not app.update_banner.winfo_ismapped())
app.check_update(manual=True); pump(10, lambda: app.update_banner.winfo_ismapped())
pump(5, lambda: app.servers)
app.quick_connect(); check("window: connected before updating", pump(20, lambda: app.state == "connected"))
app.update_now_btn.invoke()
check("window: Update now downloads, starts the helper and closes", pump(20, lambda: destroyed) and len(helpers) == 1)
check("window: the new version sits next to the old one", open(fake_target + ".new", "rb").read() == NEW)
script = base64.b64decode(helpers[0][-1]).decode("utf-16-le"); strings = [t for k, t in ps_strings(script) if k == "str"]
check("window: the helper restarts it with --updated --resume (it was connected)", strings[1] == fake_target + ".new" and strings[2] == fake_target and strings[4] == mod.subprocess.list2cmdline([fake_target, "--updated", "--resume"]), str(strings[1:6]))
check("window: disconnected cleanly before closing", app.conn is None and app._closing)
check("window: it remembers which version it installed", mod.load_settings()["update_tried"] == "9.9")
tk.Tk.destroy(root)

# a version that already failed to install is offered, not installed again by
# itself; a damaged download is reported, nothing is installed
helpers.clear(); files["/download/v9.9/FreeVPN.pyw"] = NEW[:1000]
new_app()
shown = pump(10, lambda: app.update_banner.winfo_ismapped()); pump(1.5)
check("window: a version that didn't install last time is only offered (no countdown)",
      shown and app.update_title.get() == "Free VPN 9.9 is available" and app.countdown_job is None and not helpers, app.update_title.get())
app.update_now_btn.invoke()
check("window: a bad download is reported, nothing installed", pump(10, lambda: "couldn't be downloaded" in app.update_title.get()) and not helpers and str(app.update_now_btn.state()) in ("()", "('active',)", "('focus',)") or "disabled" not in app.update_now_btn.state(), app.update_title.get())
root.destroy(); files["/download/v9.9/FreeVPN.pyw"] = NEW

# installing by itself, with no click
set_tried(""); helpers.clear(); os.remove(fake_target + ".new")
new_app()
destroyed = []; root.destroy = lambda: destroyed.append(1)
check("window: after the countdown it installs by itself", pump(25, lambda: destroyed) and len(helpers) == 1
      and open(fake_target + ".new", "rb").read() == NEW and mod.load_settings()["update_tried"] == "9.9", app.update_title.get())
script = base64.b64decode(helpers[0][-1]).decode("utf-16-le"); strings = [t for k, t in ps_strings(script) if k == "str"]
check("window: ...and opens again with --updated (not connected: no --resume)", strings[4] == mod.subprocess.list2cmdline([fake_target, "--updated"]), strings[4])
tk.Tk.destroy(root)

# switching "Update automatically" off during the countdown stops it
set_tried(""); helpers.clear()
new_app()
destroyed = []; root.destroy = lambda: destroyed.append(1)
pump(10, lambda: app.countdown_job is not None)
app.check_updates_var.set(False); app._save_options(); pump(4)
check("window: switching Update automatically off stops the countdown, the update is just offered",
      not helpers and not destroyed and app.countdown_job is None and app.update_title.get() == "Free VPN 9.9 is available", app.update_title.get())
app.check_updates_var.set(True); app._save_options(); tk.Tk.destroy(root)

# the restarted copy: the new file couldn't be put in place
# (the first check comes later here, so that the message is still there to look at)
set_tried("9.9"); sys.argv[1:] = [mod.UPDATED_ARG]
first_check, mod.UPDATE_FIRST_CHECK_MS = mod.UPDATE_FIRST_CHECK_MS, 3000
new_app(); pump(0.3); mod.UPDATE_FIRST_CHECK_MS = first_check
check("restarted copy, still the old version: says the update couldn't be installed", app.update_title.get() == "Free VPN 9.9 couldn't be installed"
      and mod.APP_VERSION in app.update_text.get(), app.update_title.get())
check("restarted copy, still the old version: then offers it (no countdown)", pump(10, lambda: app.update_title.get() == "Free VPN 9.9 is available")
      and app.countdown_job is None and not helpers, app.update_title.get())
root.destroy()

# the restarted copy, updated (GitHub's latest is now the version it has)
make_release(tag="v" + mod.APP_VERSION); set_tried(mod.APP_VERSION)
sys.argv[1:] = [mod.UPDATED_ARG, mod.RESUME_ARG]
new_app(); pump(0.3)
check("restarted copy: says it was updated (banner with What's new / OK)", app.update_banner.winfo_ismapped() and app.update_title.get() == f"Free VPN was updated to version {mod.APP_VERSION}" and not app.update_now_btn.winfo_ismapped() and app.update_later_btn.cget("text") == "OK", app.update_title.get())
check("restarted copy: reconnects straight away, with the saved list", pump(20, lambda: app.state == "connected") and app._list_retries == 0,
      app.status_var.get() + " | log: " + app.log_text.get("1.0", "end").strip()[-600:])
check("restarted copy: the banner stays while it reconnects", app.update_banner.winfo_ismapped())
app.update_later_btn.invoke(); pump(0.2); check("restarted copy: OK closes it", not app.update_banner.winfo_ismapped())
app.disconnect(); pump(10, lambda: app.state == "idle"); root.destroy()

# hidden next to the clock: it updates there, and comes back there
class FakeTray:
    def __init__(self, *a): self.notes = []
    def start(self, files): return True
    def update(self, kind, tip): pass
    def notify(self, title, text, warning=False): self.notes.append(title)
    def stop(self): pass
mod.TRAY_SUPPORTED, mod.TrayIcon = True, FakeTray
make_release(); set_tried(""); helpers.clear(); sys.argv[1:] = []
new_app(); root.withdraw()
destroyed = []; root.destroy = lambda: destroyed.append(1)
check("in the tray: a pop-up says it's updating", pump(10, lambda: app.countdown_job is not None) and "Free VPN is updating" in app.tray.notes, str(app.tray.notes))
done = pump(25, lambda: destroyed) and len(helpers) == 1
strings = [t for k, t in ps_strings(base64.b64decode(helpers[0][-1]).decode("utf-16-le")) if k == "str"] if done else ["?"] * 6
check("in the tray: it installs by itself and opens again there (--in-tray)", done and strings[4] == mod.subprocess.list2cmdline([fake_target, "--updated", "--in-tray"]), strings[4])
tk.Tk.destroy(root)
make_release(tag="v" + mod.APP_VERSION); set_tried(mod.APP_VERSION); sys.argv[1:] = [mod.UPDATED_ARG, mod.TRAY_ARG]
new_app(); pump(0.5)
check("in the tray, opened again: stays there, and a pop-up says it was updated", root.state() == "withdrawn" and "Free VPN was updated" in app.tray.notes, f"{root.state()} {app.tray.notes}")
root.destroy()
server.shutdown()
print("\n%d/%d passed" % (sum(results), len(results))); sys.exit(0 if all(results) else 1)
