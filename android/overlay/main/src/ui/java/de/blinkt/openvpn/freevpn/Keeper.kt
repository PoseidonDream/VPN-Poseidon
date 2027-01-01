/*
 * Free VPN for Android. Part of https://github.com/PoseidonDream/VPN-Poseidon
 * Built on "OpenVPN for Android" (GPLv2, see android/README.md).
 */
package de.blinkt.openvpn.freevpn

import android.content.Context
import android.content.Intent
import android.os.Handler
import android.os.HandlerThread
import android.os.SystemClock
import android.util.Log
import de.blinkt.openvpn.R
import de.blinkt.openvpn.VpnProfile
import de.blinkt.openvpn.core.ConnectionStatus
import de.blinkt.openvpn.core.LogItem
import de.blinkt.openvpn.core.OpenVPNService
import de.blinkt.openvpn.core.Preferences
import de.blinkt.openvpn.core.VpnStatus

/** The checks of one connection: does this server still pass things on? */
class Health {
    private val checks = ArrayDeque<Boolean>()

    /** Has there been an answer through this connection yet? */
    var answered = false
        private set

    /** Add a check. True if it's time for another server. (Same rules as the Windows app.) */
    fun add(ok: Boolean): Boolean {
        checks.addLast(ok)
        while (checks.size > 10) checks.removeFirst()
        if (ok) {
            answered = true
            return false
        }
        val enough = if (answered) FAILED_IN_A_ROW else FAILED_FROM_THE_START
        return checks.size >= enough && checks.takeLast(enough).none { it } ||
            checks.count { !it } >= FAILED_OF_TEN
    }

    companion object {
        /** A server that hasn't passed anything on yet most likely never will. */
        const val FAILED_FROM_THE_START = 2
        const val FAILED_IN_A_ROW = 3
        const val FAILED_OF_TEN = 4
    }
}

/**
 * Keeps the VPN working, with the screen open or closed. It lives in the engine's process
 * (":openvpn") and moves on to the next server when
 *   * a server refuses, or the engine's run ends without anyone asking for that;
 *   * the VPN is up, but Discord (for "Everything": the internet) doesn't answer through it any
 *     more. Volunteers' servers do that: 2 of 5 in a test of the Windows app;
 *   * none of the servers the engine knows answers.
 * The engine itself reconnects when a server's answers stop (OpenVPN's "ping").
 *
 * android/apply_overlay.py adds the calls to it to the engine's OpenVPNService.
 */
object Keeper : VpnStatus.StateListener, VpnStatus.LogListener {
    /** The states it adds to the engine's: on to the next server (the message says why), and
     *  no server left that works. */
    const val NEXT = "FREEVPN_NEXT"
    const val GAVE_UP = "FREEVPN_GAVE_UP"
    /** Give up after this many servers in a row, if someone is waiting for the first connection.
     *  (On a bad evening, half of VPN Gate's servers refuse or don't pass anything on.) */
    private const val MAX_FAILURES = 15
    /** If nobody is waiting, slow down after this many. */
    private const val PAUSE_AFTER = 5
    private const val REASON = "Free VPN: next server"

    private const val FIRST_CHECK_MS = 3_000L
    private const val CHECK_EVERY_MS = 30_000L
    /** ...and after one that failed. */
    private const val CHECK_AGAIN_MS = 5_000L
    /** ...if there hasn't been an answer yet. */
    private const val CHECK_SOON_MS = 1_000L
    /** The engine tries its 5 servers for 10 seconds each. */
    private const val NO_ANSWER_MS = 75_000L
    /** A connection that lasted this long was a good one. */
    private const val LASTED_MS = 10 * 60_000L
    /** Someone who tapped Connect this recently is probably still looking. */
    private const val WATCHING_MS = 5 * 60_000L
    /** Don't use a server that failed again for this long... */
    private const val FAILED_FOR_MS = 15 * 60_000L
    /** Get a new list from VPN Gate this often while connected, so there's a fresh one when a
     *  server stops... */
    private const val NEW_LIST_EVERY_MS = 2 * 3600_000L
    /** ...and first of all when ours is older than this. */
    private const val LIST_KEPT_MS = 12 * 3600_000L

    private val thread by lazy { HandlerThread("FreeVPN-keeper").apply { start() } }
    private val handler by lazy { Handler(thread.looper) }

    // These are used from several threads: only inside synchronized(this).
    private var service: OpenVPNService? = null
    /** Is this run one of Free VPN's (not one from the engine's own screens)? */
    private var ours = false
    /** Someone asked for the VPN to stop. */
    private var stopping = false
    /** Between two servers: the last run has ended, and the next one hasn't started. */
    private var between = false
    /** Counts runs and connections: work that was started for an earlier one is ignored. */
    private var turn = 0

    // These only on [handler]'s thread.
    private var health = Health()
    private var connected = false
    private var connectedAt = 0L
    /** Waiting for a first answer (see [watchForAnswer]). */
    private var watching = false
    /** Servers in a row that didn't work. */
    private var failures = 0
    /** The Connect (Plan.askedAt) this run is for, and the last one that led to a connection
     *  that works. */
    private var startedFor = 0L
    private var workedFor = 0L
    /** The last check that was written to the log (null: none yet). */
    private var lastSaid: Boolean? = null
    /** Servers that failed, and when (SystemClock.elapsedRealtime()). */
    private val failed = HashMap<String, Long>()

    /** The addresses of the servers in the engine's profile, in its order. */
    @Volatile private var addresses: List<String> = emptyList()
    /** The one the engine is talking to (from its log). */
    @Volatile private var remoteIp: String? = null
    @Volatile private var refused = false

    // ---- called by the engine's service ----------------------------------------------------

    @JvmStatic
    fun attach(service: OpenVPNService) {
        synchronized(this) { this.service = service }
        VpnStatus.addStateListener(this)
        VpnStatus.addLogListener(this)
    }

    @JvmStatic
    fun detach(service: OpenVPNService) {
        synchronized(this) {
            if (this.service !== service) return
            this.service = null
            between = false
            turn++
        }
        VpnStatus.removeStateListener(this)
        VpnStatus.removeLogListener(this)
        handler.removeCallbacksAndMessages(null)
    }

    /** Is this the start of a next server that Disconnect has overtaken? */
    @JvmStatic
    fun overtaken(intent: Intent?): Boolean = synchronized(this) {
        stopping && intent?.getStringExtra(OpenVPNService.EXTRA_START_REASON) == REASON
    }

    /** The engine starts a run with [profile]. */
    @JvmStatic
    fun started(profile: VpnProfile) {
        synchronized(this) {
            ours = profile.mTemporaryProfile && profile.mName == FreeVpn.PROFILE_NAME
            stopping = false
            between = false
            turn++
        }
        addresses = profile.mConnections.map { it.mServerName }
        remoteIp = null
        refused = false
        handler.post {
            notConnected()
            val asked = plan()?.askedAt ?: 0L
            if (asked != startedFor) failures = 0       // Connect was tapped again
            startedFor = asked
            watchForAnswer()
        }
    }

    /** The engine's run has ended. True if nobody asked for that: the next server follows, and
     *  the service has to stay until then. */
    @JvmStatic
    fun movesOn(): Boolean {
        val now = synchronized(this) {
            val context = service ?: return false
            if (stopping || !ours || Plan.load(context) == null) return false
            between = true
            ++turn
        }
        handler.post { if (isTurn(now)) onEnded() }
        return true
    }

    /** Between two servers: the notification stays, too. */
    @JvmStatic
    fun isBetween(): Boolean = synchronized(this) { between }

    /** Someone asked for the VPN to stop. True if it's between two servers: then there's no run
     *  to stop. */
    @JvmStatic
    fun stop(): Boolean = synchronized(this) {
        stopping = true
        turn++
        between.also { between = false }
    }

    // ---- what the engine reports --------------------------------------------------------------

    override fun updateState(state: String?, logmessage: String?, localizedResId: Int,
                             level: ConnectionStatus?, intent: Intent?) {
        if (state == NEXT || state == GAVE_UP) return      // our own
        if (state == "EXITING" && (logmessage ?: "").startsWith("auth-failure")) refused = true
        if (level == ConnectionStatus.LEVEL_CONNECTED)
            FreeVpn.addressesIn(logmessage ?: "").firstOrNull { it in addresses }?.let { remoteIp = it }
        val now = synchronized(this) { if (ours && !stopping && !between) turn else return }
        handler.post { if (isTurn(now)) onLevel(level) }
    }

    override fun setConnectedVPN(uuid: String?) {}

    override fun newLog(item: LogItem?) {
        val context = synchronized(this) { service } ?: return
        FreeVpn.serverAddressIn(item?.getString(context) ?: return)?.let { remoteIp = it }
    }

    private fun isTurn(number: Int) = synchronized(this) { number == turn && service != null }

    private fun onLevel(level: ConnectionStatus?) {
        when (level) {
            ConnectionStatus.LEVEL_CONNECTED -> if (!connected) {
                stopWatching()
                connected = true
                connectedAt = SystemClock.elapsedRealtime()
                health = Health()
                lastSaid = null
                log("Connected through ${remoteIp ?: "?"}")
                handler.postDelayed(check, FIRST_CHECK_MS)
            }
            ConnectionStatus.LEVEL_START, ConnectionStatus.LEVEL_CONNECTING_NO_SERVER_REPLY_YET,
            ConnectionStatus.LEVEL_CONNECTING_SERVER_REPLIED -> if (connected || !watching) {
                notConnected()
                watchForAnswer()
            }
            null, ConnectionStatus.UNKNOWN_LEVEL -> {}
            // Waiting for the phone's own internet or for the person, or stopped: nothing to do.
            else -> {
                notConnected()
                stopWatching()
            }
        }
    }

    private fun notConnected() {
        // It worked for a good while: what comes next isn't one more failure in a row.
        if (connected && SystemClock.elapsedRealtime() - connectedAt > LASTED_MS) failures = 0
        connected = false
    }

    /** If the engine isn't connected by then, none of its servers answers. */
    private fun watchForAnswer() {
        stopWatching()
        watching = true
        handler.postDelayed(noAnswer, NO_ANSWER_MS)
    }

    private fun stopWatching() {
        watching = false
        handler.removeCallbacks(noAnswer)
        handler.removeCallbacks(check)
    }

    private val noAnswer = Runnable {
        watching = false
        if (!connected && synchronized(this) { ours && !stopping && !between })
            moveOn("No answer from these servers.", addresses)
    }

    // ---- does it still work? -------------------------------------------------------------------

    private val check = Runnable {
        val now = synchronized(this) { turn }
        val context = synchronized(this) { service } ?: return@Runnable
        val since = connectedAt
        inBackground {
            val (ok, problem) = look(context)
            handler.post { if (isTurn(now) && connected && connectedAt == since) onChecked(ok, problem) }
        }
    }

    /** Does Discord (or for Everything: the internet) answer through the VPN? Null if that can't
     *  be told, for example because the phone itself has no internet right now. And what went
     *  wrong, for the log. */
    private fun look(context: Context): Pair<Boolean?, String?> {
        val vpn = Net.vpn(context) ?: return null to null
        val problem = if (Plan.load(context)?.discordOnly == true) Net.askDiscord(vpn)
            else if (Net.reachesInternet(vpn)) null else "no connection"
        if (problem == null) return true to null
        return (if (Net.reachesInternet(Net.direct(context))) false else null) to problem
    }

    private fun onChecked(ok: Boolean?, problem: String?) {
        val what = if (plan()?.discordOnly == true) "Discord" else "The internet"
        if (ok != null && (ok != lastSaid || !ok)) {
            log(if (ok) "Check: $what answers" else "Check: $what didn't answer through the VPN ($problem)")
            lastSaid = ok
        }
        if (ok == true) {
            failures = 0
            workedFor = plan()?.askedAt ?: 1L
            renewList()
        }
        val change = ok != null && health.add(ok)
        // If the last servers were no better, it may not be the server. Then stay longer.
        if (change && SystemClock.elapsedRealtime() - connectedAt >= pauseMs(failures, someoneWaits(plan()))) {
            moveOn("$what stopped answering through this server.", listOfNotNull(remoteIp))
        } else {
            handler.postDelayed(check, when {
                ok == true -> CHECK_EVERY_MS
                health.answered -> CHECK_AGAIN_MS
                else -> CHECK_SOON_MS
            })
        }
    }

    // ---- the next server -----------------------------------------------------------------------

    private fun plan(): Plan? = synchronized(this) { service }?.let { Plan.load(it) }

    /** Has someone just tapped Connect, and hasn't had a connection that works since? */
    private fun someoneWaits(plan: Plan?) = plan != null && workedFor != plan.askedAt &&
        System.currentTimeMillis() - plan.askedAt in 0..WATCHING_MS

    /** The engine's run ended by itself. */
    private fun onEnded() {
        notConnected()
        stopWatching()
        val at = addresses.indexOf(remoteIp)
        // The ones before it didn't answer: the engine only goes down its list then.
        moveOn(if (refused) "The server refused the connection." else "The connection ended.",
            addresses.take(at + 1).ifEmpty { addresses.take(1) })
    }

    /** On to the next server, because the ones at the addresses [bad] don't work. */
    private fun moveOn(why: String, bad: List<String>) {
        stopWatching()
        val context = synchronized(this) { service } ?: return
        val plan = Plan.load(context) ?: return
        failures++
        val waited = someoneWaits(plan)
        log("$why ($failures in a row)")
        if (waited && !connected && failures >= MAX_FAILURES) {
            log("Giving up: no server works")
            failures = 0
            stop()
            context.freeVpnEnded(GAVE_UP)
            return
        }
        val now = synchronized(this) { turn }
        val pause = if (connected) 0 else maxOf(pauseMs(failures, waited), if (bad.isEmpty()) CHECK_EVERY_MS else 0)
        if (!connected) announce(why)
        handler.postDelayed({
            inBackground {
                val next = try { nextServers(context, plan, bad) } catch (e: Exception) {
                    Log.w(FreeVpnActivity.TAG, "No next server", e)
                    null
                }
                handler.post {
                    if (!isTurn(now)) return@post
                    if (!next.isNullOrEmpty()) {
                        if (connected) announce(why)
                        start(context, plan, next)
                        return@post
                    }
                    synchronized(failed) { failed.clear() }      // then those again
                    if (connected) {
                        health = Health()
                        handler.postDelayed(check, CHECK_EVERY_MS)
                    } else moveOn("No server to try.", emptyList())
                }
            }
        }, pause)
    }

    private fun announce(why: String) = VpnStatus.updateStateString(NEXT, "$why Trying the next one…",
        R.string.freevpn_state_next, ConnectionStatus.LEVEL_CONNECTING_NO_SERVER_REPLY_YET)

    /** How long to wait after so many servers in a row that didn't work: not at all at first, or
     *  while someone is waiting for it, then longer and longer, up to 5 minutes. */
    internal fun pauseMs(failures: Int, someoneWaits: Boolean): Long =
        if (someoneWaits || failures < PAUSE_AFTER) 0
        else minOf(300_000L, 30_000L shl minOf(failures - PAUSE_AFTER, 4))

    /** The servers to try now, best first. Gets a new list first when there's nothing left on
     *  ours, or it's old. Blocks. */
    private fun nextServers(context: Context, plan: Plan, bad: List<String>): List<VpnGateServer> {
        val now = SystemClock.elapsedRealtime()
        val known = VpnGate.cached(context)
        synchronized(failed) {
            for (s in known) if (bad.any { s.hasAddress(it) }) failed[s.key] = now
            failed.values.removeAll { now - it > FAILED_FOR_MS }
        }
        val age = System.currentTimeMillis() - plan.madeAt
        val byKey = known.associateBy { it.key }
        val planned = plan.servers.mapNotNull { byKey[it] }.filter { !isBad(it) }
        return if (planned.isNotEmpty() && age in 0..LIST_KEPT_MS) planned else newList(context, plan)
    }

    /** Download the server list and make a new plan from it. Blocks. */
    private fun newList(context: Context, plan: Plan): List<VpnGateServer> {
        val direct = Net.direct(context)
        val (all, fresh) = VpnGate.load(context, direct)
        val list = FreeVpn.usable(all, plan.discordOnly)
        val pings = Ping.measureAll(list, direct)
        val good = FreeVpnSettings(context).goodServers
        val order = FreeVpn.choose(list, plan.country, good, pings) { !isBad(it) }
        log("New server list: ${order.size} servers")
        plan.copy(madeAt = if (fresh) System.currentTimeMillis() else plan.madeAt,
            servers = order.map { it.key }).save(context)
        return order
    }

    /** While all is well: is it time for a new list? (Then the next server is a click away when
     *  this one stops.) */
    private fun renewList() {
        val context = synchronized(this) { service } ?: return
        val plan = Plan.load(context) ?: return
        val now = SystemClock.elapsedRealtime()
        if (System.currentTimeMillis() - plan.madeAt in 0..NEW_LIST_EVERY_MS || now < renewAt) return
        renewAt = now + LASTED_MS          // (if it doesn't work now)
        inBackground {
            try { newList(context, plan) } catch (e: Exception) { Log.w(FreeVpnActivity.TAG, "No new list", e) }
        }
    }
    private var renewAt = 0L

    private fun isBad(server: VpnGateServer) = synchronized(failed) { server.key in failed }

    private fun start(context: OpenVPNService, plan: Plan, servers: List<VpnGateServer>) {
        val profile = FreeVpn.buildProfile(FreeVpn.buildConfig(servers), plan.discordOnly)
        val withPhone = Preferences.getDefaultSharedPreferences(context).getBoolean("restartvpnonboot", false)
        FreeVpn.install(context, profile, withPhone)
        log("Trying the next server: ${servers[0].host} (${servers[0].country})")
        synchronized(this) {
            // The service is running (that's why movesOn() keeps it), so it may start this
            // even while the screen is closed.
            if (!stopping) context.startService(profile.getStartServiceIntent(context, REASON, true))
        }
    }

    private fun inBackground(work: () -> Unit) {
        Thread(work, "FreeVPN-keeper-work").apply { isDaemon = true }.start()
    }

    /** To Android's log, and to the one on the app's Log screen. */
    private fun log(text: String) {
        Log.i(FreeVpnActivity.TAG, text)
        VpnStatus.logInfo("Free VPN: $text")
    }
}
