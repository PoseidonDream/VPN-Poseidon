#!/bin/bash
# Free VPN on an Android emulator (run by .github/workflows/build.yml).
# Uses the app the way a person would (tapping on screen) and checks:
#   * it starts without crashing and loads the server list;
#   * it connects to a real VPN Gate server and the VPN comes up (reported, not
#     failed, if volunteer servers are down: that's outside the app);
#   * rebuilding the screen (dark mode) doesn't start a second connection;
#   * "Discord only" without Discord explains instead of connecting;
#   * the Settings screen opens from the menu;
#   * Disconnect really stops the VPN.
# Screenshots (also printed into the job log) and the log go to ./emulator-out.
set -u
PKG=io.github.poseidondream.freevpn
ACT=de.blinkt.openvpn.freevpn.FreeVpnActivity
OUT=emulator-out
mkdir -p "$OUT"
failed=0
pass() { echo "PASS: $*"; }
fail() { echo "FAIL: $*"; failed=1; }
note() { echo "NOTE: $*"; }

shot() {
  adb exec-out screencap -p > "$OUT/$1.png"
  local im
  im=$(command -v magick || command -v convert)
  if [ -n "$im" ] && $im "$OUT/$1.png" -resize 360x "$OUT/$1-small.png" 2> /dev/null; then
    echo "::group::screenshot $1"; echo "SCREENSHOT-BEGIN $1"; base64 -w0 "$OUT/$1-small.png"; echo
    echo "SCREENSHOT-END $1"; echo "::endgroup::"
  fi
}
app_log() { adb logcat -d -s FreeVPN:* 2>/dev/null; }
wait_for_log() {  # wait_for_log <seconds> <text>
  for _ in $(seq 1 "$1"); do app_log | grep -q "$2" && return 0; sleep 1; done; return 1
}
read_ui() {
  adb shell uiautomator dump /sdcard/ui.xml > /dev/null 2>&1
  adb pull /sdcard/ui.xml "$OUT/ui.xml" > /dev/null 2>&1
}
find_text() {  # the middle ("x y") of the first thing in ui.xml whose text or description is exactly $1
  python3 - "$OUT/ui.xml" "$1" << 'EOF'
import re, sys, xml.etree.ElementTree as ET
for n in ET.parse(sys.argv[1]).iter("node"):
    if sys.argv[2] in (n.get("text"), n.get("content-desc")):
        x1, y1, x2, y2 = map(int, re.findall(r"\d+", n.get("bounds")))
        print((x1 + x2) // 2, (y1 + y2) // 2)
        break
EOF
}
frozen_app() {  # the title of Android's "... isn't responding" pop-up, if one is on screen
  python3 - "$OUT/ui.xml" << 'EOF'
import sys, xml.etree.ElementTree as ET
print(next((n.get("text") for n in ET.parse(sys.argv[1]).iter("node")
            if (n.get("text") or "").endswith("t responding")), ""))
EOF
}
dump_ui() {  # what's on screen now, as $OUT/ui.xml
  read_ui
  # On a slow test phone, the home screen or another app can freeze, and Android's pop-up about
  # it covers Free VPN. Close it, as a person would. (Free VPN's own is a failure, see the end.)
  local title xy
  for _ in 1 2 3; do
    title=$(frozen_app)
    case "$title" in ""|"Free VPN "*) return ;; esac
    xy=$(find_text "Close app")
    [ -n "$xy" ] || return
    note "closing a pop-up from the test phone: $title" >&2
    adb shell input tap $xy
    sleep 2
    read_ui
  done
}
screen() {  # the texts on screen right now, one per line
  dump_ui
  python3 - "$OUT/ui.xml" << 'EOF'
import sys, xml.etree.ElementTree as ET
for n in ET.parse(sys.argv[1]).iter("node"):
    for key in ("text", "content-desc"):
        if n.get(key): print(n.get(key))
EOF
}
wait_for_text() {  # wait_for_text <seconds> <text on screen>
  for _ in $(seq 1 "$1"); do screen | grep -qF "$2" && return 0; sleep 1; done; return 1
}
tap() {  # tap the first thing on screen whose text or description is exactly $1
  dump_ui
  local xy
  xy=$(find_text "$1")
  if [ -n "$xy" ]; then adb shell input tap $xy; sleep 2; return 0; fi
  note "couldn't find \"$1\" on screen"; return 1
}
tun_up() { adb shell ip addr show tun0 > /dev/null 2>&1; }

echo "== can this machine reach VPN Gate's best servers at all? (TCP from the host)"
python3 - << 'EOF' || true
import base64, re, socket, urllib.request
text = urllib.request.urlopen(urllib.request.Request("https://www.vpngate.net/api/iphone/",
                              headers={"User-Agent": "FreeVPN-test"}), timeout=30).read().decode("utf-8", "replace")
rows = [l.split(",") for l in text.splitlines()[2:] if l and not l.startswith("*")]
tried = 0
for row in rows:
    try:
        cfg = base64.b64decode(row[-1]).decode("utf-8", "replace")
    except Exception:
        continue
    remote = re.search(r"^remote (\S+) (\d+)", cfg, re.M)
    proto = re.search(r"^proto (\w+)", cfg, re.M)
    if not remote or not proto or not proto.group(1).startswith("tcp"):
        continue
    host, port = remote.group(1), int(remote.group(2))
    try:
        socket.create_connection((host, port), timeout=6).close(); result = "reachable"
    except OSError as e:
        result = f"NOT reachable ({e})"
    print(f"  {row[0]} {host}:{port} tcp ({row[5]}): {result}")
    tried += 1
    if tried == 5:
        break
EOF

adb install -r FreeVPN.apk || { echo "FAIL: install"; exit 1; }
# Answer Android's questions in advance, as a person would ("allow VPN", "allow notifications").
adb shell appops set "$PKG" ACTIVATE_VPN allow
adb shell pm grant "$PKG" android.permission.POST_NOTIFICATIONS 2> /dev/null || true
adb shell settings put global window_animation_scale 0 2> /dev/null || true
adb logcat -c

echo "== open the app, and ask it to connect as soon as the list is in"
adb shell am start -W -n "$PKG/$ACT" --ez freevpn.connect_now true
if wait_for_log 90 "Server list loaded"; then pass "the server list loaded"; else fail "the server list didn't load"; fi
answered=$(app_log | grep -oE "[0-9]+ answered the ping" | head -1)
if [ "${answered%% *}" -gt 0 ] 2> /dev/null; then pass "servers answered the ping from the phone ($answered)"
else fail "no server answered the ping from the phone"; fi
shot 1-opened

connected=0
if wait_for_log 150 "Connected to"; then
  sleep 3
  if tun_up; then pass "connected to a real VPN Gate server, and the VPN is up (tun0)"; connected=1
  else fail "the app says connected, but there's no VPN interface"; fi
elif app_log | grep -q "The VPN engine didn't start" ||
     adb logcat -d -s FreeVPN-engine:* 2>/dev/null | grep -qF "Fetched VPN profile ((null))"; then
  fail "the VPN engine never got the profile (a bug in the app, not the servers)"
elif app_log | grep -q "Connecting to"; then
  note "the app tried, but didn't connect within 150 s (see the log below: volunteer servers can be down)"
else
  fail "the app never started connecting"
fi
app_log | grep -E "refused the connection|Trying the next server|Giving up" | sed 's/^/  /'
shot 2-connected

echo "== dark mode (Android rebuilds the screen)"
adb shell "cmd uimode night yes" || true
sleep 5
shot 3-dark
starts=$(app_log | grep -c "Connecting to")
if [ "$starts" -eq 1 ]; then pass "no second connection when the screen was rebuilt"
else fail "the app connected again after the screen was rebuilt ($starts connections)"; fi
adb shell "cmd uimode night no" || true
sleep 4

echo "== Discord only, on a phone without Discord"
if [ $connected = 1 ]; then
  tap "Discord only"
  if wait_for_text 8 "Discord isn't installed"; then pass "Discord only explains that Discord isn't installed"
  else fail "no explanation when Discord isn't installed"; fi
  shot 4-discord-only
  tap "OK" || adb shell input keyevent 4
  starts=$(app_log | grep -c "Connecting to")
  if [ "$starts" -eq 1 ] && tun_up; then pass "without Discord, the VPN stays on as it was (no reconnect)"
  else fail "choosing Discord only without Discord changed the connection"; fi
fi

echo "== Settings, from the menu"
tap "More options" && tap "Settings"
if wait_for_text 8 "Start with the phone"; then pass "the Settings screen opens from the menu"
else fail "the Settings screen didn't open from the menu"; fi
shot 5-settings
adb shell input keyevent 4
sleep 2

echo "== Disconnect"
if [ $connected = 1 ]; then
  tap "Disconnect"
  for _ in $(seq 1 20); do tun_up || break; sleep 1; done
  if tun_up; then fail "the VPN is still up after Disconnect"
  else pass "Disconnect stops the VPN"; fi
  if wait_for_text 10 "Not connected"; then pass "the screen says Not connected"
  else fail "the screen doesn't say Not connected"; fi
  shot 6-disconnected
fi

adb logcat -d > "$OUT/logcat.txt"
echo "::group::Free VPN and VPN engine log (last 150 lines, without the engine's list of options)"
grep -E "FreeVPN|\(OpenVPN\)|AndroidRuntime" "$OUT/logcat.txt" | grep -vE "FreeVPN-engine:   " | tail -150
echo "::endgroup::"
# Only Free VPN's own processes (the test's screen reader, uiautomator, can crash by itself).
if grep -A 2 "FATAL EXCEPTION" "$OUT/logcat.txt" | grep -q "Process: $PKG"; then
  fail "the app crashed:"; grep -B 2 -A 25 "Process: $PKG" "$OUT/logcat.txt" | head -60
else
  pass "no crash"
fi
if grep -q "ANR in $PKG" "$OUT/logcat.txt"; then
  fail "the app froze:"; grep -A 12 "ANR in $PKG" "$OUT/logcat.txt" | head -30
fi
if app_log | grep -q "lost track of the connection"; then
  note "Disconnect had to stop the engine's process (its service lost track of the connection)"
fi
if adb shell pidof "$PKG" > /dev/null; then pass "still running"; else fail "not running"; fi
exit $failed
