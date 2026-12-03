"""Turn a checkout of "OpenVPN for Android" (the VPN engine) into Free VPN.

Usage: python3 android/apply_overlay.py <engine folder> <overlay folder> <FreeVPN.pyw>

It copies Free VPN's own code and resources (android/overlay) into the engine,
and makes a few small, checked edits:
  * the app's ID, name, icon and version (the version comes from FreeVPN.pyw,
    so the Windows and Android apps always share one version number);
  * Free VPN's screen becomes the one the launcher opens (the engine's own
    screens stay available as "Advanced");
  * permission to hand an update to Android's installer, and the file sharing
    that needs.
Every edit is checked; if the engine changed so an edit no longer fits, this
stops with an error instead of building something half-changed.
"""
import os
import re
import shutil
import sys

APP_ID = "io.github.poseidondream.freevpn"


def fail(message):
    sys.exit(f"apply_overlay: {message}")


def edit(path, changes):
    with open(path, encoding="utf-8") as f:
        text = f.read()
    for pattern, replacement, expected in changes:
        text, n = re.subn(pattern, replacement, text, flags=re.M)
        if n != expected:
            fail(f"{os.path.basename(path)}: expected {expected} match(es) of {pattern!r}, found {n}")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def version_of(app_file):
    with open(app_file, encoding="utf-8") as f:
        found = re.search(r'^APP_VERSION = "(\d+)\.(\d+)(?:\.(\d+))?"', f.read(), re.M)
    if not found:
        fail("APP_VERSION not found in FreeVPN.pyw")
    major, minor, patch = (int(x or 0) for x in found.groups())
    name = f"{major}.{minor}" + (f".{patch}" if found.group(3) else "")
    return name, major * 10000 + minor * 100 + patch


def main():
    engine, overlay, app_file = sys.argv[1:4]
    version_name, version_code = version_of(app_file)

    shutil.copytree(overlay, engine, dirs_exist_ok=True)

    edit(os.path.join(engine, "main", "build.gradle.kts"), [
        (r"^(\s*)minSdk = (\d+)", rf'\1applicationId = "{APP_ID}"\n\1minSdk = \2', 1),
        (r"^(\s*)versionCode = \d+", rf"\1versionCode = {version_code}", 1),
        (r'^(\s*)versionName = "[^"]*"', rf'\1versionName = "{version_name}"', 1),
        (r'^(\s*)versionNameSuffix = "-o2"\n', "", 1),
    ])

    manifest = os.path.join(engine, "main", "src", "ui", "AndroidManifest.xml")
    ours = """
        <!-- Free VPN -->
        <activity
            android:name="de.blinkt.openvpn.freevpn.FreeVpnActivity"
            android:exported="true"
            android:label="@string/freevpn_app_name"
            android:launchMode="singleTask"
            android:theme="@style/Theme.FreeVpn">
            <intent-filter>
                <action android:name="android.intent.action.MAIN" />
                <category android:name="android.intent.category.LAUNCHER" />
            </intent-filter>
        </activity>
        <activity
            android:name="de.blinkt.openvpn.freevpn.FreeVpnSettingsActivity"
            android:exported="false"
            android:label="@string/freevpn_settings"
            android:theme="@style/Theme.FreeVpn" />
        <provider
            android:name="androidx.core.content.FileProvider"
            android:authorities="${applicationId}.freevpn.updates"
            android:exported="false"
            android:grantUriPermissions="true">
            <meta-data
                android:name="android.support.FILE_PROVIDER_PATHS"
                android:resource="@xml/freevpn_update_paths" />
        </provider>
    </application>"""
    edit(manifest, [
        # The engine's main screen stays, but no longer has a launcher icon.
        (r'^\s*<category android:name="android\.intent\.category\.LAUNCHER" />\n', "", 1),
        (r'^\s*<category android:name="android\.intent\.category\.LEANBACK_LAUNCHER" />\n', "", 1),
        (r'<application android:banner="@mipmap/banner_tv">',
         '<application android:banner="@mipmap/banner_tv"\n'
         '        android:label="@string/freevpn_app_name"\n'
         '        android:icon="@mipmap/freevpn_launcher"\n'
         '        android:roundIcon="@mipmap/freevpn_launcher"\n'
         '        tools:replace="android:label,android:icon,android:roundIcon">', 1),
        (r"^\s*</application>", lambda _: ours, 1),      # (a function: ours is inserted as is)
        (r"^(\s*)<application ",
         r'\1<uses-permission android:name="android.permission.REQUEST_INSTALL_PACKAGES" />\n\1<application ', 1),
    ])
    print(f"Free VPN {version_name} (code {version_code}, id {APP_ID}) applied to {engine}")


if __name__ == "__main__":
    main()
