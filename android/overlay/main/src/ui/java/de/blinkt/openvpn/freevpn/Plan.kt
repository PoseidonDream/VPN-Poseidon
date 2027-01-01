/*
 * Free VPN for Android. Part of https://github.com/PoseidonDream/VPN-Poseidon
 */
package de.blinkt.openvpn.freevpn

import android.content.Context
import org.json.JSONArray
import org.json.JSONObject
import java.io.File

/**
 * What the person asked for with Connect. Kept in a file, because the screen and the VPN engine
 * run in two processes: the screen writes it, and [Keeper] (in the engine's process) reads it to
 * go on with the next server, also when the screen is closed or the phone has just started.
 */
data class Plan(
    val discordOnly: Boolean,
    /** The chosen country, or "" for any. */
    val country: String,
    /** When Connect was tapped, and when [servers] was made (System.currentTimeMillis()). */
    val askedAt: Long,
    val madeAt: Long,
    /** The servers to try ([VpnGateServer.key]), best first. */
    val servers: List<String>,
) {
    fun save(context: Context) {
        val json = JSONObject().put("discordOnly", discordOnly).put("country", country)
            .put("askedAt", askedAt).put("madeAt", madeAt).put("servers", JSONArray(servers))
        VpnGate.replaceFile(File(context.filesDir, FILE), json.toString())
    }

    companion object {
        private const val FILE = "freevpn-plan.json"

        fun load(context: Context): Plan? = try {
            val json = JSONObject(File(context.filesDir, FILE).readText())
            val keys = json.getJSONArray("servers")
            Plan(json.getBoolean("discordOnly"), json.getString("country"), json.getLong("askedAt"),
                json.getLong("madeAt"), List(keys.length()) { keys.getString(it) })
        } catch (e: Exception) {
            null
        }
    }
}
