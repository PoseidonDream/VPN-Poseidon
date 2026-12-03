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

shot() { adb exec-out screencap -p > "$OUT/$1.png"; }
log_has() { adb logcat -d -s FreeVPN:* AndroidRuntime:E 2>/dev/null | grep -q "$1"; }
wait_for() {  # wait_for <seconds> <text in the log>
  for _ in $(seq 1 "$1"); do log_has "$2" && return 0; sleep 1; done; return 1
}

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
  echo "NOTE: didn't connect within 150 s (volunteer servers may be down or block this network)"
  shot 3-not-connected
fi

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
