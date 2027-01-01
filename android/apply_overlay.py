"""Turn a checkout of "OpenVPN for Android" (the VPN engine) into Free VPN.

Usage: python3 android/apply_overlay.py <engine folder> <overlay folder> <file with APP_VERSION>

It copies Free VPN's own code and resources (android/overlay) into the engine,
and makes a few small, checked edits:
  * the app's ID, name, icon and version (the version comes from
    android/VERSION);
  * Free VPN's screen becomes the one the launcher opens (the engine's own
    screens stay available as "Advanced");
  * permission to hand an update to Android's installer, and the file sharing
    that needs;
  * the engine's service tells Free VPN's Keeper when a run starts, ends or is
    stopped, so that the next server can follow (see Keeper.kt);
  * the build's parts come from Google's copy of Maven Central first (Maven Central itself often
    answers GitHub's machines "too many requests");
  * a second kind of build, for Google Play: gradlew -PfreevpnPlay ... (see
    android/play/README.md).
Every edit is checked; if the engine changed so an edit no longer fits, this
stops with an error instead of building something half-changed.
"""
import os
import re
import shutil
import sys

APP_ID = "io.github.poseidondream.freevpn"
MAVEN_COPY = "https://maven-central.storage-download.googleapis.com/maven2"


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
        fail("APP_VERSION not found")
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
        # The build for Google Play.
        (r"^(\s*)defaultConfig \{\n", lambda m: m.group() + m[1] + '''\
    buildConfigField("boolean", "FREEVPN_PLAY", project.hasProperty("freevpnPlay").toString())
''', 1),
        (r'^(\s*)getByName\("release"\) \{\}\n', lambda m: f'''\
{m[1]}getByName("release") {{
{m[1]}    if (project.hasProperty("freevpnPlay")) manifest.srcFile("src/freevpnPlay/AndroidManifest.xml")
{m[1]}}}
''', 1),
        # (Robolectric, for the tests, downloads its Android by itself.)
        (r"\Z", f'''
tasks.withType<Test>().configureEach {{
    systemProperty("robolectric.dependency.repo.url", "{MAVEN_COPY}")
}}
''', 1),
    ])
    edit(os.path.join(engine, "settings.gradle.kts"), [
        (r"^(\s*)mavenCentral\(\)\n", rf'\1maven(url = "{MAVEN_COPY}")\n\g<0>', 2),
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
    keeper = "de.blinkt.openvpn.freevpn.Keeper"
    service = os.path.join(engine, "main", "src", "main", "java", "de", "blinkt", "openvpn", "core",
                           "OpenVPNService.java")
    edit(service, [
        # The service starts and ends.
        (r"^(\s*)mCommandHandler = new Handler\(mCommandHandlerThread\.getLooper\(\)\);\n",
         rf"\g<0>\1{keeper}.attach(this);\n", 1),
        (r"^(\s*)mCommandHandlerThread\.quit\(\);\n", rf"\1{keeper}.detach(this);\n\g<0>", 1),
        # A run starts. (After Disconnect, a next server that was already on its way doesn't.)
        (r"^    private void startOpenVPN\(Intent intent, int startId\) \{\n", lambda m: m.group() + f"""\
        if ({keeper}.overtaken(intent)) {{
            freeVpnEnded("NOPROCESS");
            return;
        }}
""", 1),
        (r"^(\s*)mProfile = vp;\n", rf"\g<0>\1{keeper}.started(vp);\n", 1),
        # The old run is history from here on, also if its process takes long to end.
        (r"^(\s*)// An old running VPN should now be exited\n",
         r"\g<0>\1synchronized (mProcessLock) {\n\1    mProcessThread = null;\n\1}\n", 1),
        # A run ends.
        (r"^    public void openvpnStopped\(\) \{\n", lambda m: m.group() + f"""\
        if (!mStarting) {{
            synchronized (mProcessLock) {{
                // A run that another one has already replaced: nothing here is about it any more.
                if (mProcessThread != Thread.currentThread())
                    return;
            }}
            if ({keeper}.movesOn()) {{
                // The next server follows, in this same service.
                synchronized (mProcessLock) {{
                    mProcessThread = null;
                }}
                VpnStatus.removeByteCountListener(this);
                unregisterDeviceStateReceiver(mDeviceStateReceiver);
                mDeviceStateReceiver = null;
                return;
            }}
        }}
""", 1),
        (r"^    // Similar to revoke but do not try to stop process\n", lambda m: f"""\
    /** Free VPN: it's over (state: how it's announced), and nothing follows by itself. */
    public void freeVpnEnded(String state) {{
        final OpenVPNManagement management = mManagement;
        if (management != null)
            mCommandHandler.post(() -> management.stopVPN(false));
        VpnStatus.updateStateString(state, "", R.string.state_noprocess, ConnectionStatus.LEVEL_NOTCONNECTED);
        endVpnService();
    }}

""" + m.group(), 1),
        # Someone stops it: here, or Android does (another VPN app, or the permission taken back).
        (r"^    public boolean stopVPN\(boolean replaceConnection\) throws RemoteException \{\n(?=        if \(getManagement)",
         lambda m: m.group() + f"""\
        if (!replaceConnection && {keeper}.stop()) {{
            freeVpnEnded("NOPROCESS");       // it was between two servers
            return true;
        }}
""", 1),
        (r"^(\s*)VpnStatus\.logError\(R\.string\.permission_revoked\);\n", rf"\g<0>\1{keeper}.stop();\n", 1),
        # Between two servers, the notification goes on saying what happens.
        (r"if \(mProcessThread == null && !mNotificationAlwaysVisible\)",
         f"if (mProcessThread == null && !mNotificationAlwaysVisible && !{keeper}.isBetween())", 1),
    ])
    print(f"Free VPN {version_name} (code {version_code}, id {APP_ID}) applied to {engine}")


if __name__ == "__main__":
    main()
