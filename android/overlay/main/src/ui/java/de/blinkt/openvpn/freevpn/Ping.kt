/*
 * Free VPN for Android. Part of https://github.com/PoseidonDream/VPN-Poseidon
 * Built on "OpenVPN for Android" (GPLv2, see android/README.md).
 */
package de.blinkt.openvpn.freevpn

import android.net.Network
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetSocketAddress
import java.net.Socket
import java.security.SecureRandom
import java.util.concurrent.Callable
import java.util.concurrent.Executors

/**
 * How far each server is from this phone. VPN Gate's own "Ping" column isn't measured from
 * here (most servers show just a few ms, even those on the other side of the world). So we
 * measure it ourselves: the time for one round trip from the phone to the server's VPN port.
 * Same as the Windows app (FreeVPN.pyw, measure_ping).
 */
object Ping {
    /** A server slower than this counts as not answering. */
    const val TIMEOUT_MS = 1500
    private const val THREADS = 64
    /** P_CONTROL_HARD_RESET_CLIENT_V2: how every OpenVPN connection starts; the server answers it. */
    private const val OPENVPN_HELLO = 7 shl 3
    private val random = SecureRandom()

    /** Milliseconds for one round trip to [server], or null if it doesn't answer. Blocks.
     *  TCP: opening a connection. UDP: OpenVPN's first packet, which the server answers.
     *  Over [network], or the normal way if that's null. */
    fun measure(server: VpnGateServer, timeoutMs: Int = TIMEOUT_MS, network: Network? = null): Int? = try {
        val address = InetSocketAddress(server.remoteHost, server.port)
        when (server.proto) {
            "TCP" -> Socket().use { socket ->
                network?.bindSocket(socket)
                val start = System.nanoTime()
                socket.connect(address, timeoutMs)
                msSince(start)
            }
            "UDP" -> DatagramSocket().use { socket ->
                network?.bindSocket(socket)
                socket.soTimeout = timeoutMs
                socket.connect(address)
                // + a random session id, no acknowledgements, packet number 0
                val hello = ByteArray(14).also { random.nextBytes(it) }
                hello[0] = OPENVPN_HELLO.toByte()
                hello.fill(0, 9, 14)
                val start = System.nanoTime()
                socket.send(DatagramPacket(hello, hello.size))
                socket.receive(DatagramPacket(ByteArray(2048), 2048))
                msSince(start)
            }
            else -> null
        }
    } catch (e: Exception) {
        null
    }

    /** Ping all [servers] at once (takes up to [TIMEOUT_MS]): their keys and milliseconds.
     *  Those that didn't answer are left out. Call off the main thread. */
    fun measureAll(servers: List<VpnGateServer>, network: Network? = null): Map<String, Int> {
        if (servers.isEmpty()) return emptyMap()
        val pool = Executors.newFixedThreadPool(minOf(THREADS, servers.size))
        try {
            val pending = servers.map { s -> s.key to pool.submit(Callable { measure(s, network = network) }) }
            return pending.mapNotNull { (key, ms) -> ms.get()?.let { key to it } }.toMap()
        } finally {
            pool.shutdown()
        }
    }

    private fun msSince(start: Long): Int = maxOf(1, ((System.nanoTime() - start + 500_000) / 1_000_000).toInt())
}
