/*
 * Free VPN for Android. Part of https://github.com/PoseidonDream/VPN-Poseidon
 */
package de.blinkt.openvpn.freevpn

import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import java.io.IOException
import java.net.HttpURLConnection
import java.net.InetSocketAddress
import java.net.Socket
import java.net.URL
import java.util.concurrent.Callable
import java.util.concurrent.FutureTask
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference

/**
 * The two ways out of this phone while the VPN is on: through the VPN, or directly over the
 * phone's own Wi-Fi or mobile data. Android lets a VPN app choose for each connection.
 */
object Net {
    private const val CONNECT_TIMEOUT_MS = 5000
    /** A check that takes longer than this counts as no answer (looking up the name included). */
    private const val CHECK_TIMEOUT_MS = 8000L
    private const val DISCORD_HOST = "discord.com"
    /** Something harmless Discord answers without an account. */
    private const val DISCORD_CHECK_URL = "https://$DISCORD_HOST/api/v10/gateway"
    private val INTERNET_CHECKS = listOf("1.1.1.1", "8.8.8.8")

    private fun manager(context: Context) =
        context.getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager

    private fun NetworkCapabilities?.isVpn() = this?.hasTransport(NetworkCapabilities.TRANSPORT_VPN) == true

    /** The VPN, if it's on and Free VPN itself may use it. */
    fun vpn(context: Context): Network? {
        val cm = manager(context)
        @Suppress("DEPRECATION")     // (its replacement only tells about networks as they change)
        return cm.allNetworks.firstOrNull { cm.getNetworkCapabilities(it).isVpn() && canUse(it) }
    }

    /** The phone's own connection, for when Free VPN's own traffic goes through the VPN; null if
     *  it doesn't (it's direct anyway), or if there's no other connection. */
    fun direct(context: Context): Network? {
        val cm = manager(context)
        if (!cm.getNetworkCapabilities(cm.activeNetwork).isVpn()) return null
        fun score(caps: NetworkCapabilities) =
            (if (caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED)) 2 else 0) +
                (if (caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_METERED)) 1 else 0)
        @Suppress("DEPRECATION")
        return cm.allNetworks.mapNotNull { n -> cm.getNetworkCapabilities(n)?.let { n to it } }
            .filter { (n, caps) ->
                !caps.isVpn() && caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET) && canUse(n)
            }
            .maxByOrNull { (_, caps) -> score(caps) }?.first
    }

    /** How Free VPN's own downloads go: directly for "Discord only", like everything else but
     *  Discord; the normal way (null) for "Everything", so through the VPN when it's on. */
    fun forDownloads(context: Context): Network? =
        if (FreeVpnSettings(context).discordOnly) direct(context) else null

    private fun canUse(network: Network): Boolean = try {
        Socket().use { network.bindSocket(it) }
        true
    } catch (e: IOException) {
        false
    }

    /** Can anything on the internet be reached over [network] (null: the normal way)? Blocks. */
    fun reachesInternet(network: Network?): Boolean = within {
        INTERNET_CHECKS.any { address ->
            try {
                Socket().use { socket ->
                    network?.bindSocket(socket)
                    socket.connect(InetSocketAddress(address, 443), CONNECT_TIMEOUT_MS / 2)
                }
                true
            } catch (e: IOException) {
                false
            }
        }
    }

    /** Does Discord itself answer over [network]? Null if so, otherwise what went wrong (for the
     *  log). Being able to connect isn't enough: some networks let you connect and then block or
     *  replace the answer. Blocks. */
    fun askDiscord(network: Network): String? {
        val problem = AtomicReference("its address couldn't be looked up")
        val answers = within {
            network.getAllByName(DISCORD_HOST)      // (the connection finds it in Android's cache)
            problem.set("it was looked up, but nothing came back")
            val conn = network.openConnection(URL(DISCORD_CHECK_URL)) as HttpURLConnection
            try {
                conn.connectTimeout = CONNECT_TIMEOUT_MS
                conn.readTimeout = CONNECT_TIMEOUT_MS
                conn.useCaches = false
                conn.setRequestProperty("User-Agent", VpnGate.USER_AGENT)
                conn.setRequestProperty("Connection", "close")     // a new connection for every check
                val status = conn.responseCode
                problem.set("the answer was $status ${conn.contentType}")
                isDiscord(status, conn.contentType)
            } finally {
                conn.disconnect()
            }
        }
        return if (answers) null else problem.get()
    }

    /** Is this answer from Discord? Same rules as the Windows app (FreeVPN.pyw, discord_answers). */
    internal fun isDiscord(status: Int, contentType: String?): Boolean = when {
        status >= 500 -> true        // Discord has a problem itself: another server won't help
        status == 429 -> false       // Discord blocks this server
        else -> contentType?.trim()?.startsWith("application/json", ignoreCase = true) == true   // not a block page
    }

    /** Run [look], but don't wait longer than CHECK_TIMEOUT_MS for it (false then, or if it fails). */
    private fun within(look: () -> Boolean): Boolean {
        val task = FutureTask(Callable { look() })
        Thread(task, "FreeVPN-check").apply { isDaemon = true }.start()
        return try {
            task.get(CHECK_TIMEOUT_MS, TimeUnit.MILLISECONDS)
        } catch (e: Exception) {
            false
        }
    }
}
