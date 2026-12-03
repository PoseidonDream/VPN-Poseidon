/*
 * Free VPN for Android. Part of https://github.com/PoseidonDream/VPN-Poseidon
 * Built on "OpenVPN for Android" (GPLv2, see android/README.md).
 */
package de.blinkt.openvpn.freevpn

import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.ServiceConnection
import android.os.IBinder
import de.blinkt.openvpn.LaunchVPN
import de.blinkt.openvpn.VpnProfile
import de.blinkt.openvpn.core.ConfigParser
import de.blinkt.openvpn.core.IOpenVPNServiceInternal
import de.blinkt.openvpn.core.OpenVPNService
import de.blinkt.openvpn.core.Preferences
import de.blinkt.openvpn.core.ProfileManager
import java.io.StringReader

/** Settings that belong to Free VPN (not to the OpenVPN engine). */
class FreeVpnSettings(context: Context) {
    private val prefs = context.applicationContext.getSharedPreferences("freevpn", Context.MODE_PRIVATE)

    var discordOnly: Boolean
        get() = prefs.getBoolean("discord_only", false)
        set(v) = prefs.edit().putBoolean("discord_only", v).apply()
    var country: String
        get() = prefs.getString("country", "") ?: ""
        set(v) = prefs.edit().putString("country", v).apply()
    var startWithPhone: Boolean
        get() = prefs.getBoolean("start_with_phone", false)
        set(v) = prefs.edit().putBoolean("start_with_phone", v).apply()
    var autoConnect: Boolean
        get() = prefs.getBoolean("auto_connect", false)
        set(v) = prefs.edit().putBoolean("auto_connect", v).apply()
    var checkUpdates: Boolean
        get() = prefs.getBoolean("check_updates", true)
        set(v) = prefs.edit().putBoolean("check_updates", v).apply()

    /** Servers that worked, most recent first ("host|ip"). */
    var goodServers: List<String>
        get() = (prefs.getString("good_servers", "") ?: "").split("\n").filter { it.isNotEmpty() }
        set(v) = prefs.edit().putString("good_servers", v.take(FreeVpn.GOOD_SERVERS_KEPT).joinToString("\n")).apply()

    fun remember(server: VpnGateServer) {
        goodServers = listOf(server.key) + goodServers.filter { it != server.key }
    }
}

object FreeVpn {
    const val PROFILE_NAME = "Free VPN"
    const val DISCORD_PACKAGE = "com.discord"
    const val SERVERS_PER_PROFILE = 5     // the engine tries these in order if one fails
    const val GOOD_SERVERS_KEPT = 5
    private const val CONNECT_TIMEOUT_SECONDS = 10

    /** Servers that worked come first (most recent first), then VPN Gate's own ranking. */
    fun bestFirst(servers: List<VpnGateServer>, good: List<String>): List<VpnGateServer> {
        val rank = good.withIndex().associate { it.value to it.index }
        return servers.sortedWith(compareBy<VpnGateServer>({ rank[it.key] ?: rank.size }, { -it.score }))
    }

    /** Everything in a config except where it connects to. */
    private fun common(config: String): String =
        config.lines().filter { !it.startsWith("remote ") && !it.startsWith("proto ") && it.isNotBlank() }
            .joinToString("\n")

    /**
     * One OpenVPN config for several servers: the first server's settings and
     * certificates, with one "remote" line per server. The engine tries them in
     * order, and moves on by itself when one stops working. Only servers with
     * exactly the same settings and certificates can share a profile.
     */
    fun buildConfig(pool: List<VpnGateServer>): String {
        require(pool.isNotEmpty())
        val base = common(pool[0].config)
        val servers = pool.filter { common(it.config) == base }.take(SERVERS_PER_PROFILE)
        val lines = ArrayList<String>()
        for (line in base.lines()) {
            lines.add(line)
            if (line.startsWith("dev ")) {
                for (s in servers) lines.add("remote ${s.remoteHost} ${s.port} ${s.proto.lowercase()}")
            }
        }
        if (lines.none { it.startsWith("remote ") }) {
            for (s in servers) lines.add(0, "remote ${s.remoteHost} ${s.port} ${s.proto.lowercase()}")
        }
        lines.add("connect-timeout $CONNECT_TIMEOUT_SECONDS")
        return lines.joinToString("\n") + "\n"
    }

    /** Turn the config into an engine profile, with Free VPN's choices applied. */
    fun buildProfile(config: String, discordOnly: Boolean): VpnProfile {
        val parser = ConfigParser()
        parser.parseConfig(StringReader(config))
        val profile = parser.convertProfile()
        profile.mName = PROFILE_NAME
        // Look up names through the tunnel, so the network can't see or block them.
        profile.mOverrideDNS = true
        profile.mDNS1 = "1.1.1.1"
        profile.mDNS2 = "8.8.8.8"
        if (discordOnly) {
            // Android sends only these apps through the VPN; everything else
            // (games included) keeps the normal connection.
            profile.mAllowedAppsVpn = hashSetOf(DISCORD_PACKAGE)
            profile.mAllowedAppsVpnAreDisallowed = false
        } else {
            profile.mAllowedAppsVpn = HashSet()
            profile.mAllowedAppsVpnAreDisallowed = true
        }
        return profile
    }

    /** Save the profile (replacing the previous Free VPN one) and set up start-with-phone. */
    fun install(context: Context, profile: VpnProfile, startWithPhone: Boolean) {
        val manager = ProfileManager.getInstance(context)
        for (old in manager.profiles.toList()) {
            if (old.mName == PROFILE_NAME && old.uuidString != profile.uuidString) {
                manager.removeProfile(context, old)
            }
        }
        manager.addProfile(profile)
        ProfileManager.saveProfile(context, profile)
        manager.saveProfileList(context)
        applyStartWithPhone(context, startWithPhone, profile.uuidString)
    }

    /** The engine starts the "always on" profile when the phone starts (and after an update). */
    fun applyStartWithPhone(context: Context, enabled: Boolean, uuid: String? = currentProfile(context)?.uuidString) {
        val prefs = Preferences.getDefaultSharedPreferences(context)
        val edit = prefs.edit().putBoolean("restartvpnonboot", enabled && uuid != null)
        if (uuid != null) edit.putString("alwaysOnVpn", uuid)
        edit.apply()
    }

    fun currentProfile(context: Context): VpnProfile? =
        ProfileManager.getInstance(context).profiles.firstOrNull { it.mName == PROFILE_NAME }

    /** Start the VPN. Android asks once for permission to set up a VPN. */
    fun start(context: Context, profile: VpnProfile) {
        val intent = Intent(context, LaunchVPN::class.java)
        intent.action = Intent.ACTION_MAIN
        intent.putExtra(LaunchVPN.EXTRA_KEY, profile.uuidString)
        intent.putExtra(LaunchVPN.EXTRA_HIDELOG, true)
        intent.putExtra(OpenVPNService.EXTRA_START_REASON, "Free VPN")
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        context.startActivity(intent)
    }

    /** Stop the VPN (the engine runs in its own process; ask it through its service). */
    fun stop(context: Context, done: (() -> Unit)? = null) {
        val app = context.applicationContext
        ProfileManager.setConnectedVpnProfileDisconnected(app)
        val connection = object : ServiceConnection {
            override fun onServiceConnected(name: ComponentName?, service: IBinder?) {
                try {
                    IOpenVPNServiceInternal.Stub.asInterface(service)?.stopVPN(false)
                } catch (e: Exception) {
                    // The VPN is already gone.
                }
                try { app.unbindService(this) } catch (e: Exception) {}
                done?.invoke()
            }
            override fun onServiceDisconnected(name: ComponentName?) {}
        }
        val intent = Intent(app, OpenVPNService::class.java)
        intent.action = OpenVPNService.START_SERVICE
        if (!app.bindService(intent, connection, Context.BIND_AUTO_CREATE)) done?.invoke()
    }
}
