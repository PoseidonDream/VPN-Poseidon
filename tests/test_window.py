"""The window: the map with its dots, the dock, the menu and the cards. Nothing connects.
Usage: test_window.py <work folder> <FreeVPN.pyw>   (needs Tk and a display)"""
import importlib.machinery, os, shutil, sys, time, traceback
S, APP = sys.argv[1], os.path.abspath(sys.argv[2])
HERE = os.path.dirname(os.path.abspath(__file__))
home = os.path.join(S, "home-window"); shutil.rmtree(home, ignore_errors=True); os.makedirs(home)
os.environ["HOME"] = os.environ["APPDATA"] = home
mod = importlib.machinery.SourceFileLoader("freevpn", APP).load_module()
shutil.copy(os.path.join(HERE, "fixtures", "servers.csv"), os.path.join(mod.data_dir(), "servers.csv"))
mod.SERVER_LIST_URL = mod.IP_CHECK_URL = mod.UPDATE_API = "http://127.0.0.1:9/"
mod.measure_ping = lambda server, timeout=0: 40 + sum(map(ord, server.country_code)) % 200
mod.home_country = lambda: "TR"
mod.find_openvpn = lambda custom="": sys.executable
results, errors = [], []
def check(name, cond, extra=""):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + name, extra, flush=True)

import tkinter as tk
root = tk.Tk(); app = mod.App(root); root.geometry("+0+0")
root.report_callback_exception = lambda *a: (errors.append(a[1]), traceback.print_exception(*a))
chart, px = app.chart, app.skin.px
def pump(seconds, until=None):
    end = time.time() + seconds
    while time.time() < end:
        root.update(); time.sleep(0.01)
        if until and until(): return True
    return until is None
check("the server list and the map show up", pump(30, lambda: app.servers and chart.pins))
pump(0.3)
started = []
app._start = lambda pool, automatic=False: started.append(pool[0].country)

def cards(*names):
    return [chart.cards[n][0] for n in names or chart.cards]
def apart(a, b):
    return a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1]
def dots_free():
    return [code for code, (x, y) in chart.pins.items()
            if not all(apart((x - 4, y - 4, x + 4, y + 4), card) for card in cards())]
clock = [1000]
def click(code, times=1):
    x, y = map(int, chart.pins[code])
    clock[0] += 5000                      # long after the last one: not a double click with that
    for i in range(times):
        chart.event_generate("<ButtonPress-1>", x=x, y=y, time=clock[0] + 50 * i)
        chart.event_generate("<ButtonRelease-1>", x=x, y=y, time=clock[0] + 20 + 50 * i)
    pump(0.3)

codes = {s.country_code for s in app.servers}
check("every country with servers has a dot", set(chart.pins) == codes & set(chart.spots), len(chart.pins))
check("no dot is under a card", not dots_free(), dots_free())
check("idle: the closest server is in the dock", app.place_var.get() == app.best.country
      and app.place_detail.get().startswith(mod.ANY_COUNTRY), app.place_detail.get())

other = next(c for c in chart.pins if c != app.best.country_code)
country = next(s.country for s in app.servers if s.country_code == other)
click(other)
check("a click on a dot chooses that country", app._selected_country() == app.place_var.get() == country
      and not started, (app.place_var.get(), started))
check("its label is not under a card", all(apart(chart._place_tag(chart.pins[other], "x" * 24), c) for c in cards()))
click(other, 2)
check("a double click connects to it", started == [country], started)

# the list of countries in the dock
labels = list(app.country_box.cget("values"))
check("the list has the closest server and every country", labels[0] == mod.ANY_COUNTRY
      and len(labels) == 1 + len({s.country for s in app.servers}), len(labels))
app._open_countries(); pump(0.4)
listbox = root.tk.call("ttk::combobox::PopdownWindow", app.country_box) + ".f.l"
row = root.tk.splitlist(root.tk.call(listbox, "curselection"))
check("the list opens above the dock, at the chosen country",
      root.tk.call("winfo", "ismapped", listbox) and labels[int(row[0])].startswith(country + "  (")
      and int(root.tk.call("winfo", "rooty", listbox)) < app.country_box.winfo_rooty(), row)
root.tk.call("ttk::combobox::Unpost", app.country_box); pump(0.2)
check("closing the list changes nothing", app.place_var.get() == app._selected_country() == country)
for event in ("<MouseWheel>",) if sys.platform == "win32" else ("<Button-4>", "<Button-5>"):
    app.country_box.event_generate(event, **({"delta": -120} if event == "<MouseWheel>" else {}))
pump(0.2)
check("the mouse wheel doesn't change the country", app._selected_country() == country)
def choose(i):
    app.country_box.current(i); app.country_box.event_generate("<<ComboboxSelected>>"); pump(0.3)
choose(len(labels) - 1)
check("choosing from the list", app._selected_country() == app.place_var.get()
      == app.country_labels[labels[-1]] == mod.load_settings()["country"], app.place_var.get())
choose(0)
check("back to the closest server", app._selected_country() == mod.ANY_COUNTRY and app.place_var.get() == app.best.country)

# the menu and the sheet, at the usual and the smallest size
def fits(when):
    all_cards = cards()
    inside = all(c[0] >= 0 and c[1] >= 0 and c[2] <= chart.winfo_width() and c[3] <= chart.winfo_height()
                 for c in all_cards)
    clear = all(apart(a, b) for i, a in enumerate(all_cards) for b in all_cards[:i])
    row = [app.place_flag, app.place_box, app.mode_buttons["all"], app.mode_buttons["discord"], app.action_btn]
    row = [(w.winfo_rootx(), w.winfo_rootx() + w.winfo_width()) for w in row]
    check(f"{when}: the cards don't overlap", inside and clear, all_cards)
    check(f"{when}: the parts of the dock don't overlap", all(a[1] <= b[0] for a, b in zip(row, row[1:])), row)
fits("map")
app.tab_buttons["servers"].invoke(); pump(0.4)
check("the server list opens over the map, without dots", app.sheet.winfo_ismapped() and not chart.pins
      and app.tree.winfo_ismapped() and app.sheet_title.cget("text") == "Server list")
fits("server list")
app._show_update("Free VPN 9.9 is available", "Text", busy=False); pump(0.4)
fits("server list and update")
root.geometry("980x570" if app.skin.scale == 1 else f"{px(980)}x{px(570)}"); pump(1.5)
app.openvpn = ""; app._arrange(); pump(0.3)
check("one banner at a time", app.update_banner.winfo_ismapped() and not app.banner.winfo_ismapped())
app._hide_update(); pump(0.3)
check("then the one about OpenVPN", app.banner.winfo_ismapped() and not app.update_banner.winfo_ismapped())
app._set_state("error", "Couldn't start OpenVPN", "The VPN network adapter is missing or in use by "
               "another VPN app. Close other VPN apps, or reinstall OpenVPN with the default options.")
pump(0.4)
fits("smallest window, OpenVPN missing, an error")
app.tab_buttons["servers"].invoke(); pump(0.4)
check("the same button closes it, and the dots are back", app.tab == "map" and not app.sheet.winfo_ismapped() and chart.pins)
app.openvpn = sys.executable; app._arrange(); pump(0.3)
check("no dot is under a card in a small window", not app.banner.winfo_ismapped() and not dots_free(), dots_free())
app.toggle_theme(); pump(0.8)
check("dark look: the cards change color", all(c[1] == mod.THEMES["dark"]["panel"] for c in chart.cards.values()))
app._set_state("connecting", "Connecting…", "x"); pump(0.3)
check("connecting: a dot moves along the line", chart.travel_job is not None and chart.path)
app._set_state("idle", "Not connected", ""); pump(0.2)
check("then it stops", chart.travel_job is None)

# "Discord only" leaves out the countries that block Discord (Russia and the UAE have servers here).
mod.SPLIT_SUPPORTED = True
def listed(): return set(app.country_labels.values()) - {mod.ANY_COUNTRY}
def rows(): return {app.tree.set(i, "country") for i in app.tree.get_children()}
blocked = {"Russia", "United Arab Emirates"}
app._pick_country("RU", False)
check("Everything: a server in Russia can be chosen", app._selected_country() == "Russia" and {"RU", "AE"} <= set(chart.pins)
      and blocked <= listed(), listed())
app.set_mode("discord"); pump(0.4)
check("Discord only: no dots, countries or servers where Discord is blocked", not {"RU", "AE"} & set(chart.pins)
      and "JP" in chart.pins and not blocked & (listed() | rows()) and "Japan" in listed() & rows(), (listed(), rows()))
check("it moves to the closest other server, and says why", app._selected_country() == mod.ANY_COUNTRY
      and app.best.country_code not in mod.DISCORD_BLOCKED and app.place_var.get() == app.best.country
      and "Discord is blocked in Russia" in app.detail_var.get(), app.detail_var.get())
fits("with that explanation")
app.show_tab("servers"); pump(0.3)
check("the server list says how many are hidden", "2 are hidden" in app.sheet_note.get(), app.sheet_note.get())
app.show_tab("map"); app._pick_country("RU", True)
check("a blocked country can't be picked", app._selected_country() == mod.ANY_COUNTRY)
app.set_mode("all"); pump(0.4)
check("Everything: they're back, and so is the country chosen before", {"RU", "AE"} <= set(chart.pins) and blocked <= listed()
      and app._selected_country() == "Russia" and app.sheet_note.get() == "or double-click a server"
      and app.detail_var.get() == mod.READY_TEXT, app.detail_var.get())
check("the list of blocked countries is the same in the Android app", set(open(os.path.join(
    HERE, "..", "android/overlay/main/src/ui/java/de/blinkt/openvpn/freevpn/FreeVpn.kt"), encoding="utf-8").read()
    .split("DISCORD_BLOCKED = setOf(")[1].split(")")[0].replace('"', "").split(", ")) == mod.DISCORD_BLOCKED)
check("no errors along the way", not errors, errors)
root.destroy()
print("\n%d/%d passed" % (sum(results), len(results))); sys.exit(0 if all(results) else 1)
