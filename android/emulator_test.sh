#!/bin/bash
# Free VPN on an Android emulator (run by .github/workflows/build.yml).
# Installs FreeVPN.apk, opens it, and checks that it starts without crashing
# and loads the server list. Then it lets it connect to a real VPN Gate
# server; that part depends on volunteers' servers, so it's reported but
# doesn't fail the test. Screenshots and the log go to ./emulator-out.
set -u
PKG=io.github.poseidondream.freevpn
ACT=de.blinkt.openvpn.freevpn.FreeVpnActivity
OUT=emulator-out
mkdir -p "$OUT"
failed=0

shot() {
  adb exec-out screencap -p > "$OUT/$1.png"
  # A small copy, printed into the job log (artifacts aren't always easy to fetch).
  local im=""
  command -v magick > /dev/null && im="magick"
  [ -z "$im" ] && command -v convert > /dev/null && im="convert"
  if [ -n "$im" ]; then
    $im "$OUT/$1.png" -resize 360x "$OUT/$1-small.png" 2> /dev/null &&
      { echo "::group::screenshot $1"; echo "SCREENSHOT-BEGIN $1"; base64 -w0 "$OUT/$1-small.png"; echo; echo "SCREENSHOT-END $1"; echo "::endgroup::"; }
  fi
}
log_has() { adb logcat -d -s FreeVPN:* AndroidRuntime:E 2>/dev/null | grep -q "$1"; }
wait_for() {  # wait_for <seconds> <text in the log>
  for _ in $(seq 1 "$1"); do log_has "$2" && return 0; sleep 1; done; return 1
}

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
adb shell pm grant "$PKG" android.permission.POST_NOTIFICATIONS 2>/dev/null || true
adb logcat -c

echo "== start the app, and ask it to connect as soon as the list is in"
adb shell am start -W -n "$PKG/$ACT" --ez freevpn.connect_now true
sleep 8
shot 1-opened

if wait_for 90 "Server list loaded"; then
  echo "PASS: the server list loaded"
else
  echo "FAIL: the server list didn't load"; failed=1
fi
shot 2-list

if wait_for 150 "Connected to"; then
  echo "PASS: connected to a real VPN Gate server"
  sleep 3
  shot 3-connected
  adb shell ip addr show tun0 > "$OUT/tun0.txt" 2>&1 && echo "PASS: tun0 is up" || echo "NOTE: no tun0 shown"
else
  echo "NOTE: didn't connect within 150 s"
  shot 3-not-connected
fi
echo "::group::Free VPN and VPN engine log (last 120 lines)"
adb logcat -d 2>/dev/null | grep -E "FreeVPN|\(OpenVPN\)|LaunchVPN|VpnService|AndroidRuntime" | tail -120
echo "::endgroup::"

echo "== dark mode and the settings screen"
adb shell "cmd uimode night yes" || true
sleep 3
shot 4-dark
adb shell am start -n "$PKG/de.blinkt.openvpn.freevpn.FreeVpnSettingsActivity"
sleep 4
shot 5-settings
adb shell "cmd uimode night no" || true

adb logcat -d > "$OUT/logcat.txt"
if grep -q "FATAL EXCEPTION" "$OUT/logcat.txt"; then
  echo "FAIL: the app crashed:"; grep -A 25 "FATAL EXCEPTION" "$OUT/logcat.txt" | head -60; failed=1
else
  echo "PASS: no crash"
fi
if adb shell pidof "$PKG" > /dev/null; then echo "PASS: still running"; else echo "FAIL: not running"; failed=1; fi
exit $failed
