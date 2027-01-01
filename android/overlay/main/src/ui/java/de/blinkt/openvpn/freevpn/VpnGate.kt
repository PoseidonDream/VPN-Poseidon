/*
 * Free VPN for Android. Part of https://github.com/PoseidonDream/VPN-Poseidon
 * Built on "OpenVPN for Android" (GPLv2, see android/README.md).
 */
package de.blinkt.openvpn.freevpn

import android.content.Context
import android.net.Network
import android.util.Base64
import java.io.File
import java.io.IOException
import java.io.InputStream
import java.net.HttpURLConnection
import java.net.URL

/** One VPN Gate server. [config] has already been through [VpnGate.sanitizeConfig]. */
data class VpnGateServer(
    val host: String,
    val ip: String,
    val score: Long,
    val speedBps: Long,
    val country: String,
    val countryCode: String, // "JP"
    val sessions: Int,
    val config: String,
    val proto: String,       // "TCP" or "UDP"
    val remoteHost: String,  // the address in the config's "remote" line
    val port: Int,
) {
    val key: String get() = "$host|$ip"

    /** Is [address] this server (its listed address, or the one in its config)? */
    fun hasAddress(address: String): Boolean = address == ip || address == remoteHost

    /** VPN Gate's own servers, at the University of Tsukuba in Japan. They stay up, while most of
     *  the others are volunteers' home PCs (see is_steady in FreeVPN.pyw). */
    val isSteady: Boolean get() = host.startsWith("public-vpn-")
}

/**
 * The free server list from VPN Gate (https://www.vpngate.net), an academic
 * project at the University of Tsukuba. Volunteers run the servers.
 * Same rules as the Windows app (FreeVPN.pyw).
 */
object VpnGate {
    const val SERVER_LIST_URL = "https://www.vpngate.net/api/iphone/"
    internal const val USER_AGENT = "FreeVPN-Android"
    private const val MAX_DOWNLOAD = 20 * 1024 * 1024
    private const val CACHE_FILE = "vpngate-servers.csv"

    private val FRIENDLY_COUNTRY_NAMES = mapOf(
        "Korea Republic of" to "South Korea",
        "Viet Nam" to "Vietnam",
        "Russian Federation" to "Russia",
        "Iran (Islamic Republic of)" to "Iran",
        "Taiwan Province of China" to "Taiwan",
        "United Kingdom of Great Britain and Northern Ireland" to "United Kingdom",
    )

    // The only OpenVPN settings a downloaded config may contain. Everything else
    // (scripts, plugins, files, management, ...) is thrown away.
    private val ALLOWED_OPTIONS = setOf(
        "client", "tls-client", "pull", "dev", "dev-type", "proto", "remote",
        "remote-random", "resolv-retry", "nobind", "float", "persist-key", "persist-tun",
        "cipher", "data-ciphers", "data-ciphers-fallback", "ncp-ciphers", "auth",
        "auth-nocache", "remote-cert-tls", "tls-version-min", "key-direction", "keepalive",
        "ping", "ping-restart", "reneg-sec", "tun-mtu", "mssfix", "fragment",
        "explicit-exit-notify", "connect-retry", "verb", "mute",
    )
    private val ALLOWED_BLOCKS = setOf("ca", "cert", "key", "extra-certs", "tls-auth", "tls-crypt")
    private val OPTION_VALUE = Regex("^[A-Za-z0-9._:\\- ]*$")
    private val BLOCK_LINE = Regex("^[A-Za-z0-9+/=\\- ]+$")
    private val DEVICE = Regex("^(tun|tap)\\d*$")
    private val SPACES = Regex("\\s+")

    class BadConfig(message: String) : Exception(message)

    /** A copy of a downloaded OpenVPN config with only harmless, connection-related settings. */
    fun sanitizeConfig(text: String): String {
        val out = ArrayList<String>()
        var block = ""
        var keepBlock = false
        val blockLines = ArrayList<String>()
        var hasRemote = false
        var hasCa = false
        for (raw in text.replace("\r", "").split("\n")) {
            val line = raw.trim()
            if (block.isNotEmpty()) {
                when {
                    line == "</$block>" -> {
                        if (keepBlock) {
                            out.add("<$block>"); out.addAll(blockLines); out.add("</$block>")
                            if (block == "ca") hasCa = true
                        }
                        block = ""
                    }
                    !keepBlock || line.isEmpty() || line.startsWith("#") -> {}
                    BLOCK_LINE.matches(line) -> blockLines.add(line)
                    else -> throw BadConfig("Unexpected text inside a certificate block.")
                }
                continue
            }
            if (line.isEmpty() || line[0] == '#' || line[0] == ';') continue
            if (line.startsWith("<")) {
                if (!line.endsWith(">") || line.startsWith("</")) throw BadConfig("Malformed block.")
                block = line.substring(1, line.length - 1).trim()
                keepBlock = block in ALLOWED_BLOCKS
                blockLines.clear()
                continue
            }
            val name = line.substringBefore(" ")
            val value = line.substringAfter(" ", "").split(SPACES).filter { it.isNotEmpty() }
                .joinToString(" ")
            if (name !in ALLOWED_OPTIONS || !OPTION_VALUE.matches(value)) continue
            if (name == "dev" && !DEVICE.matches(value)) continue
            if (name == "remote" && value.isNotEmpty()) hasRemote = true
            out.add("$name $value".trim())
        }
        if (block.isNotEmpty()) throw BadConfig("Unfinished block.")
        if (!hasRemote || !hasCa) throw BadConfig("Missing address or certificate.")
        return out.joinToString("\n") + "\n"
    }

    fun cleanCountry(name: String?): String {
        val base = (name ?: "").substringBefore(" (LOCAL Name").trim().ifEmpty { "Unknown" }
        return FRIENDLY_COUNTRY_NAMES[base] ?: base
    }

    /** Split one CSV line (VPN Gate's list has no quotes in practice, but allow them). */
    private fun csvFields(line: String): List<String> {
        val fields = ArrayList<String>()
        val current = StringBuilder()
        var quoted = false
        var i = 0
        while (i < line.length) {
            val c = line[i]
            if (quoted) {
                if (c == '"' && i + 1 < line.length && line[i + 1] == '"') { current.append('"'); i++ }
                else if (c == '"') quoted = false
                else current.append(c)
            } else when (c) {
                '"' -> quoted = true
                ',' -> { fields.add(current.toString()); current.setLength(0) }
                else -> current.append(c)
            }
            i++
        }
        fields.add(current.toString())
        return fields
    }

    /** Parse the CSV that https://www.vpngate.net/api/iphone/ returns. Best servers first. */
    fun parse(text: String): List<VpnGateServer> {
        val lines = text.replace("\r", "").split("\n").filter { it.isNotBlank() && !it.startsWith("*") }
        if (lines.isEmpty() || !lines[0].contains("OpenVPN_ConfigData_Base64"))
            throw BadConfig("VPN Gate sent a server list in an unexpected format.")
        val header = csvFields(lines[0].trimStart('#'))
        fun col(row: List<String>, name: String): String {
            val i = header.indexOf(name)
            return if (i >= 0 && i < row.size) row[i].trim() else ""
        }
        val servers = ArrayList<VpnGateServer>()
        for (line in lines.drop(1)) {
            val row = csvFields(line)
            val b64 = col(row, "OpenVPN_ConfigData_Base64")
            if (b64.isEmpty()) continue
            val config = try {
                sanitizeConfig(String(Base64.decode(b64, Base64.DEFAULT), Charsets.UTF_8))
            } catch (e: Exception) {
                continue
            }
            var proto = "?"
            var remoteHost = ""
            var port = 0
            for (cfgLine in config.lines()) {
                val parts = cfgLine.split(" ")
                if (parts.size >= 2 && parts[0] == "proto") proto = parts[1].substringBefore("-").uppercase()
                if (parts.size >= 3 && parts[0] == "remote" && remoteHost.isEmpty()) {
                    remoteHost = parts[1]; port = parts[2].toIntOrNull() ?: 0
                }
            }
            if (remoteHost.isEmpty() || port <= 0 || proto !in setOf("TCP", "UDP")) continue
            servers.add(VpnGateServer(
                host = col(row, "HostName").ifEmpty { "unknown" },
                ip = col(row, "IP"),
                score = col(row, "Score").toDoubleOrNull()?.toLong() ?: 0L,
                speedBps = col(row, "Speed").toDoubleOrNull()?.toLong() ?: 0L,
                country = cleanCountry(col(row, "CountryLong")),
                countryCode = col(row, "CountryShort").uppercase(),
                sessions = col(row, "NumVpnSessions").toDoubleOrNull()?.toInt() ?: 0,
                config = config, proto = proto, remoteHost = remoteHost, port = port,
            ))
        }
        return servers.sortedByDescending { it.score }
    }

    /** Download the list over [network] (null: the normal way), or use the last saved copy when
     *  offline: then the second value is false. Call off the main thread. */
    fun load(context: Context, network: Network? = null): Pair<List<VpnGateServer>, Boolean> {
        val cache = File(context.filesDir, CACHE_FILE)
        return try {
            val text = download(SERVER_LIST_URL, network)
            val servers = parse(text)
            if (servers.isEmpty()) throw BadConfig("VPN Gate returned an empty list.")
            replaceFile(cache, text)
            servers to true
        } catch (e: Exception) {
            if (!cache.exists()) throw e
            parse(cache.readText()) to false
        }
    }

    /** The last saved copy of the list (empty if there is none). Call off the main thread. */
    fun cached(context: Context): List<VpnGateServer> = try {
        parse(File(context.filesDir, CACHE_FILE).readText())
    } catch (e: Exception) {
        emptyList()
    }

    /** Write a file in one go: the app's other process may be reading it. */
    internal fun replaceFile(file: File, text: String) {
        val new = File.createTempFile(file.name, null, file.parentFile)
        new.writeText(text)
        if (!new.renameTo(file)) {
            new.delete()
            throw IOException("Couldn't save ${file.name}")
        }
    }

    /** Download a small text (the server list, GitHub's answer about releases). */
    fun download(url: String, network: Network? = null): String = get(url, 30000, network) { input ->
        val bytes = input.readBytes()
        if (bytes.size > MAX_DOWNLOAD) throw BadConfig("The download was unexpectedly large.")
        String(bytes, Charsets.UTF_8)
    }

    /** GET [url] over [network] (null: the normal way) and hand its body to [read]. Call off the
     *  main thread. */
    fun <T> get(url: String, readTimeoutMs: Int, network: Network? = null, read: (InputStream) -> T): T {
        val conn = (network?.openConnection(URL(url)) ?: URL(url).openConnection()) as HttpURLConnection
        conn.connectTimeout = 15000
        conn.readTimeout = readTimeoutMs
        conn.setRequestProperty("User-Agent", USER_AGENT)
        try {
            if (conn.responseCode != 200) throw BadConfig("HTTP ${conn.responseCode}")
            return conn.inputStream.use(read)
        } finally {
            conn.disconnect()
        }
    }
}
