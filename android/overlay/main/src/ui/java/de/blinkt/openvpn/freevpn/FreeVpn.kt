/*
 * Free VPN for Android. Part of https://github.com/PoseidonDream/VPN-Poseidon
 * Built on "OpenVPN for Android" (GPLv2, see android/README.md).
 */
package de.blinkt.openvpn.freevpn

import android.app.ActivityManager
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.ServiceConnection
import android.os.IBinder
import android.os.Process
import android.util.Log
import de.blinkt.openvpn.BuildConfig
import de.blinkt.openvpn.LaunchVPN
import de.blinkt.openvpn.R
import de.blinkt.openvpn.VpnProfile
import de.blinkt.openvpn.core.ConfigParser
import de.blinkt.openvpn.core.ConnectionStatus
import de.blinkt.openvpn.core.IOpenVPNServiceInternal
import de.blinkt.openvpn.core.OpenVPNService
import de.blinkt.openvpn.core.Preferences
import de.blinkt.openvpn.core.ProfileManager
import de.blinkt.openvpn.core.VpnStatus
import de.blinkt.openvpn.core.keepVPNAlive
import java.io.StringReader
import kotlin.properties.ReadWriteProperty
import kotlin.reflect.KProperty

/** Settings that belong to Free VPN (not to the OpenVPN engine). */
class FreeVpnSettings(context: Context) {
    private val prefs = context.applicationContext.getSharedPreferences("freevpn", Context.MODE_PRIVATE)

    /** An on/off setting, saved under [key]. */
    private fun flag(key: String, default: Boolean) = object : ReadWriteProperty<Any?, Boolean> {
        override fun getValue(thisRef: Any?, property: KProperty<*>) = prefs.getBoolean(key, default)
        override fun setValue(thisRef: Any?, property: KProperty<*>, value: Boolean) {
            prefs.edit().putBoolean(key, value).apply()
        }
    }

    var discordOnly by flag("discord_only", false)
    var startWithPhone by flag("start_with_phone", false)
    var autoConnect by flag("auto_connect", false)
    var checkUpdates by flag("check_updates", true)
    /** Agreed to what the first connection says about the servers (Google Play's version). */
    var agreed by flag("agreed", false)
    var country: String
        get() = prefs.getString("country", "") ?: ""
        set(v) = prefs.edit().putString("country", v).apply()

    /** Servers that worked, most recent first ("host|ip"). */
    var goodServers: List<String>
        get() = (prefs.getString("good_servers", "") ?: "").split("\n").filter { it.isNotEmpty() }
        set(v) = prefs.edit().putString("good_servers", v.take(FreeVpn.GOOD_SERVERS_KEPT).joinToString("\n")).apply()

    fun remember(server: VpnGateServer) {
        goodServers = listOf(server.key) + goodServers.filter { it != server.key }
    }

    fun forget(server: VpnGateServer) {
        if (server.key in goodServers) goodServers = goodServers.filter { it != server.key }
    }
}

object FreeVpn {
    const val PROFILE_NAME = "Free VPN"
    const val DISCORD_PACKAGE = "com.discord"
    const val SERVERS_PER_PROFILE = 5     // the engine tries these in order if one fails
    const val GOOD_SERVERS_KEPT = 5
    /** A server that worked before counts as this much closer (see [bestFirst]). */
    const val GOOD_SERVER_BONUS_MS = 30
    /** ...and VPN Gate's own servers as this much, because they stay up ([VpnGateServer.isSteady]). */
    const val STEADY_BONUS_MS = 60
    private const val CONNECT_TIMEOUT_SECONDS = 10

    /**
     * Countries that block Discord, or its voice calls: a server there can't open it either, so
     * "Discord only" leaves them out ([usable]). Same list as the Windows app (FreeVPN.pyw, which
     * says why each one is on it).
     */
    val DISCORD_BLOCKED = setOf("AE", "CN", "IR", "JO", "KH", "KP", "OM", "RU", "TR")

    /** The servers a mode can use: for Discord only, not those in a country that blocks Discord. */
    fun usable(servers: List<VpnGateServer>, discordOnly: Boolean): List<VpnGateServer> =
        if (discordOnly) servers.filter { it.countryCode !in DISCORD_BLOCKED } else servers

    /**
     * The closest servers first, by the ping from this phone ([pings], from [Ping.measureAll];
     * one that worked before counts as [GOOD_SERVER_BONUS_MS] closer, and VPN Gate's own as
     * [STEADY_BONUS_MS]). Then those that didn't answer: the ones that worked first (most recent first), then VPN Gate's own ranking.
     * Same as the Windows app.
     */
    fun bestFirst(servers: List<VpnGateServer>, good: List<String>, pings: Map<String, Int> = emptyMap()): List<VpnGateServer> {
        val rank = good.withIndex().associate { it.value to it.index }
        fun order(s: VpnGateServer): Int {
            val ms = pings[s.key] ?: return 1_000_000 + (rank[s.key] ?: rank.size)
            return ms - (if (s.key in rank) GOOD_SERVER_BONUS_MS else 0) - (if (s.isSteady) STEADY_BONUS_MS else 0)
        }
        return servers.sortedWith(compareBy<VpnGateServer>({ order(it) }, { -it.score }))
    }

    /** The servers to try, best first: those in the chosen [country] ("": any), then the others. */
    fun choose(servers: List<VpnGateServer>, country: String, good: List<String>, pings: Map<String, Int>,
               allowed: (VpnGateServer) -> Boolean = { true }): List<VpnGateServer> {
        val (there, elsewhere) = servers.filter(allowed).partition { country.isEmpty() || it.country == country }
        return bestFirst(there, good, pings) + bestFirst(elsewhere, good, pings)
    }

    /** "Attempting to establish TCP connection with [AF_INET]1.2.3.4:443", "UDPv4 link remote: [AF_INET]…" */
    private val REMOTE = Regex("(?:connection with|link remote:) \\[AF_INET6?\\]([0-9a-fA-F.:]+?)(?::\\d+)?$")
    private val IPV4 = Regex("\\b\\d{1,3}(?:\\.\\d{1,3}){3}\\b")

    /** The address of the server the engine is talking to, if this line of its log says so. */
    fun serverAddressIn(line: String): String? =
        if ("AF_INET" in line) REMOTE.find(line)?.let { it.groupValues[1] } else null

    /** The addresses in one of the engine's status messages. */
    fun addressesIn(message: String): List<String> = IPV4.findAll(message).map { it.value }.toList()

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
        val remotes = pool.asSequence().filter { common(it.config) == base }.take(SERVERS_PER_PROFILE)
            .map { "remote ${it.remoteHost} ${it.port} ${it.proto.lowercase()}" }.toList()
        val lines = ArrayList<String>()
        for (line in base.lines()) {
            lines.add(line)
            if (line.startsWith("dev ")) lines.addAll(remotes)
        }
        if (lines.none { it.startsWith("remote ") }) lines.addAll(0, remotes)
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
            // Android sends only these apps through the VPN; everything else (games included)
            // keeps the normal connection. Free VPN itself has to be one of them, to check that
            // Discord still answers (see Keeper); its own downloads go directly (see Net).
            profile.mAllowedAppsVpn = hashSetOf(DISCORD_PACKAGE, BuildConfig.APPLICATION_ID)
            profile.mAllowedAppsVpnAreDisallowed = false
        } else {
            profile.mAllowedAppsVpn = HashSet()
            profile.mAllowedAppsVpnAreDisallowed = true
        }
        return profile
    }

    /**
     * Save the profile and set up start-with-phone.
     *
     * It's saved as the engine's "temporary profile", the way the engine's own API for other
     * apps does it: the engine's process (":openvpn") reads that one straight from its file every
     * time it looks, while a normal profile must first show up in a list shared between the two
     * processes through Android settings, which sometimes never arrives (the engine then gives up
     * after 10 s with "Fetched VPN profile ((null))"). The boot and restart lookups find the
     * temporary profile by its id too.
     */
    fun install(context: Context, profile: VpnProfile, startWithPhone: Boolean) {
        ProfileManager.setTemporaryProfile(context, profile)
        applyStartWithPhone(context, startWithPhone, profile.uuidString)
    }

    /** The engine starts the "always on" profile when the phone starts (and after an update). */
    fun applyStartWithPhone(context: Context, enabled: Boolean, uuid: String? = currentProfileId(context)) {
        val prefs = Preferences.getDefaultSharedPreferences(context)
        val edit = prefs.edit().putBoolean("restartvpnonboot", enabled && uuid != null)
        if (uuid != null) edit.putString("alwaysOnVpn", uuid)
        // Written now, not later: the engine's process reads these at phone start.
        edit.commit()
    }

    /** The id of the last profile Free VPN made (install() always records it). */
    fun currentProfileId(context: Context): String? =
        Preferences.getDefaultSharedPreferences(context).getString("alwaysOnVpn", null)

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
    fun stop(context: Context, done: () -> Unit) {
        val app = context.applicationContext
        ProfileManager.setConnectedVpnProfileDisconnected(app)
        // With "Start with the phone" on, the engine keeps a job that restarts the VPN if it
        // finds it stopped. Disconnect means stay off (the job is set again at the next connect).
        keepVPNAlive.unscheduleKeepVPNAliveJobService(app)
        val connection = object : ServiceConnection {
            override fun onServiceConnected(name: ComponentName?, service: IBinder?) {
                val stopped = try {
                    IOpenVPNServiceInternal.Stub.asInterface(service)?.stopVPN(false) ?: false
                } catch (e: Exception) {
                    false    // the VPN is already gone
                }
                if (!stopped && VpnStatus.isVPNActive()) forceStop(app)
                try { app.unbindService(this) } catch (e: Exception) {}
                done()
            }
            override fun onServiceDisconnected(name: ComponentName?) {}
        }
        val intent = Intent(app, OpenVPNService::class.java)
        intent.action = OpenVPNService.START_SERVICE
        if (!app.bindService(intent, connection, Context.BIND_AUTO_CREATE)) done()
    }

    /**
     * The VPN is on, but the engine's service has nothing it can stop: it lost track of the
     * connection (it can when a run ends by itself just as a new one starts). Stop the engine's
     * process; Android then closes the VPN. The engine's status link restarts by itself.
     */
    private fun forceStop(app: Context) {
        Log.w("FreeVPN", "The VPN engine lost track of the connection; stopping its process")
        val am = app.getSystemService(Context.ACTIVITY_SERVICE) as ActivityManager
        for (p in am.runningAppProcesses.orEmpty()) {
            if (p.processName == app.packageName + ":openvpn") Process.killProcess(p.pid)
        }
        VpnStatus.updateStateString("NOPROCESS", "", R.string.state_noprocess,
            ConnectionStatus.LEVEL_NOTCONNECTED, null)
    }
}
