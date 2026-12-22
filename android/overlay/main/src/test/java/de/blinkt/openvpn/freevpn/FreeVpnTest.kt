/*
 * Free VPN for Android: tests for the server list, the multi-server profile
 * and the updater. Run with: ./gradlew testUiOvpn2ReleaseUnitTest --tests 'de.blinkt.openvpn.freevpn.*'
 */
package de.blinkt.openvpn.freevpn

import android.content.Context
import android.os.Build
import androidx.test.core.app.ApplicationProvider
import de.blinkt.openvpn.R
import de.blinkt.openvpn.core.Preferences
import de.blinkt.openvpn.core.ProfileManager
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.O_MR1])
class FreeVpnTest {

    private val servers by lazy {
        VpnGate.parse(javaClass.getResourceAsStream("/freevpn/vpngate_sample.csv")!!.bufferedReader().readText())
    }

    private fun profileFor(discordOnly: Boolean) = FreeVpn.buildProfile(FreeVpn.buildConfig(servers), discordOnly)

    @Test
    fun parsesTheVpnGateList() {
        assertEquals(8, servers.size)
        assertEquals(servers.sortedByDescending { it.score }, servers)
        for (s in servers) {
            assertTrue(s.proto == "TCP" || s.proto == "UDP")
            assertTrue(s.port > 0 && s.remoteHost.isNotEmpty())
            assertTrue(s.config.contains("<ca>") && s.config.contains("<key>"))
            assertFalse(s.config.contains("#"))
        }
        assertTrue(servers.any { it.country == "South Korea" || it.country == "Japan" })
    }

    @Test
    fun sanitizerDropsDangerousSettings() {
        val evil = """
            client
            dev tun
            proto tcp
            remote 1.2.3.4 443
            script-security 2
            up "C:\\Windows\\System32\\cmd.exe /c calc"
            plugin evil.so
            log /sdcard/evil.log
            management 0.0.0.0 7505
            remote 5.6.7.8 443;up=x
            dev /etc/weird
            <connection>
            remote 9.9.9.9 1194
            </connection>
            <ca>
            -----BEGIN CERTIFICATE-----
            QUJDRA==
            -----END CERTIFICATE-----
            </ca>
        """.trimIndent()
        val clean = VpnGate.sanitizeConfig(evil)
        for (bad in listOf("script-security", "up ", "plugin", "log ", "management", "9.9.9.9", "5.6.7.8", "weird", "connection"))
            assertFalse("kept: $bad", clean.contains(bad))
        for (good in listOf("client", "dev tun", "proto tcp", "remote 1.2.3.4 443", "QUJDRA=="))
            assertTrue("lost: $good", clean.contains(good))
        for (broken in listOf("remote 1.2.3.4 443\n", "remote 1.2.3.4 443\n<ca>\n\$(evil)\n</ca>\n", "remote 1.2.3.4 443\n<ca>\nQUJD\n")) {
            try { VpnGate.sanitizeConfig(broken); fail("accepted: $broken") } catch (e: VpnGate.BadConfig) {}
        }
    }

    @Test
    fun oneProfileHoldsSeveralServers() {
        val config = FreeVpn.buildConfig(servers)
        val remotes = config.lines().filter { it.startsWith("remote ") }
        assertEquals(FreeVpn.SERVERS_PER_PROFILE, remotes.size)
        assertEquals("remote ${servers[0].remoteHost} ${servers[0].port} ${servers[0].proto.lowercase()}", remotes[0])
        assertEquals(1, config.split("<ca>").size - 1)
        assertTrue(config.contains("connect-timeout 10"))

        val profile = FreeVpn.buildProfile(config, discordOnly = false)
        assertEquals(FreeVpn.PROFILE_NAME, profile.mName)
        assertEquals(FreeVpn.SERVERS_PER_PROFILE, profile.mConnections.size)
        for ((i, c) in profile.mConnections.withIndex()) {
            assertEquals(servers[i].remoteHost, c.mServerName)
            assertEquals(servers[i].port.toString(), c.mServerPort)
            assertEquals(servers[i].proto == "UDP", c.mUseUdp)
            assertEquals(10, c.mConnectTimeout)
        }
        assertTrue(profile.mOverrideDNS)
        assertTrue(profile.mAllowedAppsVpnAreDisallowed)     // Everything: nothing left out
        assertTrue(profile.mAllowedAppsVpn.isEmpty())
        val context: Context = ApplicationProvider.getApplicationContext()
        assertEquals(R.string.no_error_found, profile.checkProfile(context, false))
    }

    @Test
    fun discordOnlySendsOnlyDiscordThroughTheVpn() {
        val profile = profileFor(discordOnly = true)
        assertFalse(profile.mAllowedAppsVpnAreDisallowed)
        assertEquals(setOf(FreeVpn.DISCORD_PACKAGE), profile.mAllowedAppsVpn.toSet())
    }

    @Test
    fun theEngineProcessFindsTheSavedProfile() {
        val context: Context = ApplicationProvider.getApplicationContext()
        val profile = profileFor(discordOnly = false)
        FreeVpn.install(context, profile, startWithPhone = true)
        assertEquals(profile.uuidString, FreeVpn.currentProfileId(context))
        assertTrue(Preferences.getDefaultSharedPreferences(context).getBoolean("restartvpnonboot", false))

        // The engine runs in another process, which starts with nothing in memory and reads
        // from disk only. Forget everything here, then look the profile up the way it does.
        forgetProfilesInMemory()
        val found = ProfileManager.get(context, profile.uuidString, profile.mVersion, 0)
        assertEquals(profile.uuidString, found?.uuidString)
        assertEquals(5, found?.mConnections?.size)
        // ... and at phone start ("Start with the phone").
        forgetProfilesInMemory()
        assertEquals(profile.uuidString, ProfileManager.getAlwaysOnVPN(context)?.uuidString)
    }

    private fun forgetProfilesInMemory() {
        for (name in listOf("instance", "tmpprofile")) {
            val field = ProfileManager::class.java.getDeclaredField(name)
            field.isAccessible = true
            field.set(null, null)
        }
    }

    @Test
    fun serversThatWorkedComeFirst() {
        val last = servers.last()
        val ordered = FreeVpn.bestFirst(servers, listOf(last.key))
        assertEquals(last, ordered[0])
        assertEquals(servers.filter { it != last }, ordered.drop(1))
    }

    @Test
    fun discordOnlyLeavesOutCountriesThatBlockDiscord() {
        assertEquals("JP", servers.first { it.country == "Japan" }.countryCode)
        val (japan, russia, turkey) = listOf("JP", "RU", "TR").mapIndexed { i, code -> servers[i].copy(countryCode = code) }
        val all = listOf(russia, japan, turkey)
        assertEquals(listOf(japan), FreeVpn.usable(all, discordOnly = true))
        assertEquals(all, FreeVpn.usable(all, discordOnly = false))
    }

    @Test
    fun closestServersComeFirst() {
        val (a, b, c, d) = servers.take(4)
        val pings = mapOf(a.key to 250, b.key to 60, c.key to 80)      // d didn't answer
        assertEquals(listOf(b, c, a, d), FreeVpn.bestFirst(listOf(a, b, c, d), emptyList(), pings))
        // One that worked before counts as 30 ms closer: c (80 - 30) beats b (60), a (250 - 30) doesn't.
        assertEquals(listOf(c, b, a, d), FreeVpn.bestFirst(listOf(a, b, c, d), listOf(c.key, a.key), pings))
        // Didn't answer: after all that did, even if it worked before.
        assertEquals(d, FreeVpn.bestFirst(listOf(a, b, c, d), listOf(d.key), pings).last())
    }

    @Test
    fun pingMeasuresTheRoundTripToTheVpnPort() {
        val tcp = java.net.ServerSocket(0, 50, java.net.InetAddress.getLoopbackAddress())
        val udp = java.net.DatagramSocket(0, java.net.InetAddress.getLoopbackAddress())
        val hello = ByteArray(64)
        val received = java.net.DatagramPacket(hello, hello.size)
        val server = Thread {
            udp.receive(received)       // answer like an OpenVPN server would
            udp.send(java.net.DatagramPacket(byteArrayOf((8 shl 3).toByte()), 1, received.socketAddress))
        }.apply { start() }
        fun at(proto: String, port: Int) = servers[0].copy(proto = proto, remoteHost = "127.0.0.1", port = port)
        try {
            assertTrue((Ping.measure(at("TCP", tcp.localPort)) ?: -1) in 1..Ping.TIMEOUT_MS)
            assertTrue((Ping.measure(at("UDP", udp.localPort)) ?: -1) in 1..Ping.TIMEOUT_MS)
            server.join(2000)
            assertEquals(14, received.length)                       // OpenVPN's first packet:
            assertEquals((7 shl 3).toByte(), hello[0])              // "hard reset", key 0,
            assertTrue(hello.copyOfRange(9, 14).all { it == 0.toByte() })   // no acks, packet 0
            val closed = tcp.localPort.also { tcp.close() }
            assertNull(Ping.measure(at("TCP", closed)))
            assertNull(Ping.measure(at("UDP", udp.localPort), timeoutMs = 300))   // no answer this time
            val pings = Ping.measureAll(listOf(at("UDP", udp.localPort)))
            assertTrue(pings.isEmpty())
        } finally {
            tcp.close(); udp.close()
        }
    }

    @Test
    fun updaterComparesVersionsAndTrustsOnlyThisProject() {
        assertTrue(Updater.isNewer("1.6", "1.5"))
        assertTrue(Updater.isNewer("1.10", "1.9"))
        assertTrue(Updater.isNewer("2", "1.9.9"))
        assertFalse(Updater.isNewer("1.5", "1.5-o2"))
        assertFalse(Updater.isNewer("1.4", "1.5"))
        assertFalse(Updater.isNewer("junk", "1.5"))
        fun release(tag: String, url: String) = """{"tag_name":"$tag","html_url":"https://github.com/x","draft":false,
            "prerelease":false,"assets":[{"name":"FreeVPN.apk","browser_download_url":"$url","size":1234}]}"""
        val good = Updater.DOWNLOAD_PREFIX + "v9.9/FreeVPN.apk"
        val update = Updater.parseRelease(release("v9.9", good), "1.5")
        assertEquals("9.9", update?.version)
        assertEquals(1234L, update?.size)
        assertNull(Updater.parseRelease(release("v1.5", good), "1.5"))
        assertNull(Updater.parseRelease(release("v9.9", "https://evil.example/FreeVPN.apk"), "1.5"))
    }
}
