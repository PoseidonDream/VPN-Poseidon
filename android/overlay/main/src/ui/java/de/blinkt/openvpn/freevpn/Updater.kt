/*
 * Free VPN for Android. Part of https://github.com/PoseidonDream/VPN-Poseidon
 * Built on "OpenVPN for Android" (GPLv2, see android/README.md).
 */
package de.blinkt.openvpn.freevpn

import android.app.Activity
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.provider.Settings
import androidx.core.content.FileProvider
import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection
import java.net.URL

/** A newer version found on GitHub. */
data class Update(val version: String, val url: String, val size: Long, val page: String)

/**
 * Updates come from this project's GitHub releases (the same ones the Windows
 * app uses). Android itself only installs an update signed with the same key
 * as the installed app, and always asks before installing.
 */
object Updater {
    const val REPO = "PoseidonDream/VPN-Poseidon"
    const val API = "https://api.github.com/repos/$REPO/releases/latest"
    const val DOWNLOAD_PREFIX = "https://github.com/$REPO/releases/download/"
    const val RELEASES_PAGE = "https://github.com/$REPO/releases/latest"
    const val ASSET = "FreeVPN.apk"
    private const val MAX_SIZE = 150L * 1024 * 1024

    /** "v1.10.2" -> [1, 10, 2] (anything after a "-" is ignored, like "1.5-o2"). */
    fun parseVersion(text: String?): List<Int> =
        Regex("\\d+").findAll((text ?: "").substringBefore("-")).map { it.value.toInt() }.take(3).toList()

    fun isNewer(candidate: String?, current: String?): Boolean {
        val a = parseVersion(candidate)
        val b = parseVersion(current)
        if (a.isEmpty()) return false
        for (i in 0 until maxOf(a.size, b.size)) {
            val x = a.getOrElse(i) { 0 }
            val y = b.getOrElse(i) { 0 }
            if (x != y) return x > y
        }
        return false
    }

    fun currentVersion(context: Context): String =
        context.packageManager.getPackageInfo(context.packageName, 0).versionName ?: "0"

    /** Ask GitHub about the latest release; null if up to date. Call off the main thread. */
    fun check(context: Context): Update? = parseRelease(VpnGate.download(API), currentVersion(context))

    /** The release JSON -> an update for this app, if it's newer and comes from this project. */
    fun parseRelease(json: String, current: String): Update? {
        val release = JSONObject(json)
        if (release.optBoolean("draft") || release.optBoolean("prerelease")) return null
        val version = release.optString("tag_name").trimStart('v', 'V')
        if (!isNewer(version, current)) return null
        val assets = release.optJSONArray("assets") ?: return null
        for (i in 0 until assets.length()) {
            val asset = assets.getJSONObject(i)
            if (asset.optString("name") != ASSET) continue
            val url = asset.optString("browser_download_url")
            if (!url.startsWith(DOWNLOAD_PREFIX)) return null      // only this project's releases
            return Update(version, url, asset.optLong("size"), release.optString("html_url", RELEASES_PAGE))
        }
        return null
    }

    /** Download the new APK into the app's cache and check it's complete. */
    fun download(context: Context, update: Update): File {
        val folder = File(context.cacheDir, "updates").apply { mkdirs() }
        folder.listFiles()?.forEach { it.delete() }
        val file = File(folder, "FreeVPN-${update.version}.apk")
        val conn = URL(update.url).openConnection() as HttpURLConnection
        conn.connectTimeout = 15000
        conn.readTimeout = 60000
        conn.instanceFollowRedirects = true
        try {
            if (conn.responseCode != 200) throw IllegalStateException("HTTP ${conn.responseCode}")
            var total = 0L
            conn.inputStream.use { input ->
                file.outputStream().use { output ->
                    val buffer = ByteArray(64 * 1024)
                    while (true) {
                        val n = input.read(buffer)
                        if (n < 0) break
                        total += n
                        if (total > MAX_SIZE) throw IllegalStateException("The download was unexpectedly large.")
                        output.write(buffer, 0, n)
                    }
                }
            }
        } finally {
            conn.disconnect()
        }
        if (update.size > 0 && file.length() != update.size) throw IllegalStateException("The download was incomplete.")
        val magic = file.inputStream().use { val b = ByteArray(2); it.read(b); b }
        if (magic[0] != 'P'.code.toByte() || magic[1] != 'K'.code.toByte())
            throw IllegalStateException("The download isn't an Android app.")
        return file
    }

    /** Can Free VPN hand an APK to the installer, or must the user allow it first? */
    fun canInstall(context: Context): Boolean =
        Build.VERSION.SDK_INT < Build.VERSION_CODES.O || context.packageManager.canRequestPackageInstalls()

    /** Opens Android's "Install unknown apps" page for Free VPN. */
    fun askPermission(activity: Activity) {
        activity.startActivity(Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
            Uri.parse("package:${activity.packageName}")))
    }

    /** Hands the APK to Android's installer, which asks the user to confirm. */
    fun install(activity: Activity, apk: File) {
        val uri = FileProvider.getUriForFile(activity, "${activity.packageName}.freevpn.updates", apk)
        val intent = Intent(Intent.ACTION_VIEW)
            .setDataAndType(uri, "application/vnd.android.package-archive")
            .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
        activity.startActivity(intent)
    }
}
