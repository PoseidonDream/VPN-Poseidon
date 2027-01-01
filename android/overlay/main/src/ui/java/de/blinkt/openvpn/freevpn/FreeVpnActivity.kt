/*
 * Free VPN for Android. Part of https://github.com/PoseidonDream/VPN-Poseidon
 * Built on "OpenVPN for Android" (GPLv2, see android/README.md).
 */
package de.blinkt.openvpn.freevpn

import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.Configuration
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.Log
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.Button
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.recyclerview.widget.LinearLayoutManager
import androidx.recyclerview.widget.RecyclerView
import com.google.android.material.appbar.MaterialToolbar
import com.google.android.material.button.MaterialButtonToggleGroup
import com.google.android.material.card.MaterialCardView
import com.google.android.material.textfield.MaterialAutoCompleteTextView
import de.blinkt.openvpn.BuildConfig
import de.blinkt.openvpn.R
import de.blinkt.openvpn.activities.LogWindow
import de.blinkt.openvpn.activities.MainActivity
import de.blinkt.openvpn.core.ConnectionStatus
import de.blinkt.openvpn.core.VpnStatus
import java.io.File
import java.util.concurrent.Executors

/**
 * The connection the person asked for. It's kept outside the screen so it carries on when
 * Android rebuilds the screen (turning the phone, dark mode) in the middle of connecting.
 */
internal object Attempt {
    /** Servers to try, best first; the first one is the one being tried. */
    var pool: List<VpnGateServer> = emptyList()
    /** True from Connect until it stops: then [Keeper] moves on when a server doesn't work. */
    var wanted = false
    /** The screen says why it stopped: the engine's own "stopped" messages are old news. */
    var explained = false
    /** The address the engine is talking to (from its log). */
    @Volatile var remoteIp: String? = null

    /** The server the engine is trying right now (it moves down the list when one doesn't answer). */
    val current: VpnGateServer?
        get() = remoteIp?.let { ip -> (pool + ServerList.servers).firstOrNull { it.hasAddress(ip) } }
            ?: pool.firstOrNull()
}

/** The server list, kept while the app runs, so a rebuilt screen doesn't download it again. */
internal object ServerList {
    const val KEEP_MS = 15 * 60 * 1000L
    var servers: List<VpnGateServer> = emptyList()
    var fresh = false
    var loadedAt = 0L    // SystemClock.elapsedRealtime()
    /** The ping from this phone to each server that answered, by key (see [Ping]). */
    var pings: Map<String, Int> = emptyMap()

    val recent: Boolean
        get() = servers.isNotEmpty() && SystemClock.elapsedRealtime() - loadedAt < KEEP_MS

    /** [pings] is null when they couldn't be measured: the ones measured before are kept. */
    fun store(list: List<VpnGateServer>, fresh: Boolean, pings: Map<String, Int>?) {
        servers = list
        this.fresh = fresh
        if (pings != null) this.pings = pings
        loadedAt = SystemClock.elapsedRealtime()
    }
}

/** Look for an update once while the app runs (not every time the screen is rebuilt: GitHub
 *  allows 60 looks an hour per address), and remember what was found until it's installed or
 *  put off ("Later"). The Settings screen's "Check now" fills it in too. */
internal object UpdateCheck {
    var done = false
    var found: Update? = null
}

class FreeVpnActivity : AppCompatActivity(), VpnStatus.StateListener {

    companion object {
        const val TAG = "FreeVPN"
        const val ENGINE_TAG = "FreeVPN-engine"
        /** Test hook: connect to the best server as soon as the list is in. */
        const val EXTRA_CONNECT_NOW = "freevpn.connect_now"
        private const val STATE_AUTO_CONNECT = "freevpn.auto_connect_pending"
        private val STOPPED = setOf(ConnectionStatus.LEVEL_NOTCONNECTED, ConnectionStatus.LEVEL_AUTH_FAILED)
        /** How long [Keeper] may take to say that the next server follows (see showStopped). */
        private const val STOPPED_AFTER_MS = 1500L
        /** How long the engine may stay "starting" (see startWatchdog). */
        private const val START_TIMEOUT_MS = 30_000L
    }

    private lateinit var settings: FreeVpnSettings
    private val main = Handler(Looper.getMainLooper())
    private val worker = Executors.newSingleThreadExecutor()

    private var servers: List<VpnGateServer> = emptyList()
    private var shown: List<VpnGateServer> = emptyList()   // the list on screen, best first
    private var countryLabels: Map<String, String> = emptyMap()
    private var level: ConnectionStatus = ConnectionStatus.LEVEL_NOTCONNECTED
    private var currentServer: VpnGateServer? = null
    private var connectedSince = 0L
    private var autoConnectPending = false
    private var loading = false
    private var listFresh = false
    private var downloadedApk: File? = null
    /** The servers that worked (★), read once per redraw of the list, not once per row. */
    private var goodKeys: Set<String> = emptySet()

    private lateinit var power: PowerButtonView
    private lateinit var status: TextView
    private lateinit var detail: TextView
    private lateinit var action: Button
    private lateinit var info: TextView
    private lateinit var listNote: TextView
    private lateinit var modeGroup: MaterialButtonToggleGroup
    private lateinit var location: MaterialAutoCompleteTextView
    private lateinit var updateCard: MaterialCardView
    private lateinit var updateTitle: TextView
    private lateinit var updateText: TextView
    private lateinit var updateNow: Button
    private val adapter = ServerAdapter()

    /** The engine writes its log to Android's log only in debug builds; while
     *  this screen is open, copy it there too (helps when something goes wrong). */
    private val engineLog = VpnStatus.LogListener { item ->
        val line = item.getString(applicationContext)
        Log.i(ENGINE_TAG, line)
        FreeVpn.serverAddressIn(line)?.let { Attempt.remoteIp = it }   // which server it's on
    }

    /** True while the engine tells a new listener its current state (not news). */
    @Volatile private var replaying = false

    /** Once the engine has the profile, it moves on from "starting" within a few seconds (to
     *  "connecting to a server"). If it's still "starting" after this long, it never got going. */
    private val startWatchdog = Runnable {
        if (level == ConnectionStatus.LEVEL_START) {
            Log.w(TAG, "The VPN engine didn't start")
            showFailure("Couldn't start the VPN", "Tap Quick Connect to try again.")
        }
    }

    /** The engine stopped by itself. When a server refuses, [Keeper] says a moment later that the
     *  next one follows; it's only over if it doesn't. */
    private val showStopped = Runnable {
        Attempt.wanted = false
        showState(ConnectionStatus.LEVEL_NOTCONNECTED, "")
    }

    private val tick = object : Runnable {
        override fun run() {
            showInfo()
            main.postDelayed(this, 1000)
        }
    }

    // ---- setting up -----------------------------------------------------------

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.freevpn_activity_main)
        settings = FreeVpnSettings(this)

        val toolbar = findViewById<MaterialToolbar>(R.id.freevpn_toolbar)
        toolbar.inflateMenu(R.menu.freevpn_main)
        toolbar.setOnMenuItemClickListener { item ->
            when (item.itemId) {
                R.id.freevpn_menu_refresh -> loadServers()
                R.id.freevpn_menu_settings -> startActivity(Intent(this, FreeVpnSettingsActivity::class.java))
                R.id.freevpn_menu_log -> startActivity(Intent(this, LogWindow::class.java))
                R.id.freevpn_menu_advanced -> startActivity(Intent(this, MainActivity::class.java))
            }
            true
        }

        power = findViewById(R.id.freevpn_power)
        status = findViewById(R.id.freevpn_status)
        detail = findViewById(R.id.freevpn_detail)
        action = findViewById(R.id.freevpn_action)
        info = findViewById(R.id.freevpn_info)
        listNote = findViewById(R.id.freevpn_list_note)
        modeGroup = findViewById(R.id.freevpn_mode)
        location = findViewById(R.id.freevpn_location)
        updateCard = findViewById(R.id.freevpn_update_card)
        updateTitle = findViewById(R.id.freevpn_update_title)
        updateText = findViewById(R.id.freevpn_update_text)
        updateNow = findViewById(R.id.freevpn_update_now)

        val night = (resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK) ==
            Configuration.UI_MODE_NIGHT_YES
        power.palette = if (night) PowerButtonView.Palette.dark() else PowerButtonView.Palette.light()
        power.setOnClickListener { primaryAction() }
        action.setOnClickListener { primaryAction() }

        modeGroup.check(if (settings.discordOnly) R.id.freevpn_mode_discord else R.id.freevpn_mode_all)
        modeGroup.addOnButtonCheckedListener { _, id, checked ->
            if (checked) setMode(id == R.id.freevpn_mode_discord)
        }
        location.setOnItemClickListener { _, _, position, _ ->
            val label = location.adapter.getItem(position) as String
            settings.country = countryLabels[label] ?: ""
            showServers()
        }

        val list = findViewById<RecyclerView>(R.id.freevpn_servers)
        list.layoutManager = LinearLayoutManager(this)
        list.adapter = adapter

        updateNow.setOnClickListener { installUpdate() }
        findViewById<Button>(R.id.freevpn_update_later).setOnClickListener {
            updateCard.visibility = View.GONE
            UpdateCheck.found = null      // until Free VPN is opened again
        }

        // Connect by itself once per launch, and never on top of a running VPN.
        // If Android rebuilds the screen (rotation, dark mode) before that has
        // happened, the new screen carries on with it; after, it doesn't repeat it.
        autoConnectPending = if (savedInstanceState == null)
            settings.autoConnect || intent.getBooleanExtra(EXTRA_CONNECT_NOW, false)
        else savedInstanceState.getBoolean(STATE_AUTO_CONNECT, false)
        Log.i(TAG, "Screen created (fresh=${savedInstanceState == null}, autoConnect=$autoConnectPending)")
        VpnStatus.addLogListener(engineLog)
        showState(ConnectionStatus.LEVEL_NOTCONNECTED, "")
        replaying = true
        VpnStatus.addStateListener(this)     // also tells us the current state right away
        replaying = false
        if (ServerList.recent) applyServers(ServerList.servers, ServerList.fresh) else loadServers()
        if (!BuildConfig.FREEVPN_PLAY && settings.checkUpdates && !UpdateCheck.done) checkUpdate()
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        outState.putBoolean(STATE_AUTO_CONNECT, autoConnectPending)
    }

    override fun onResume() {
        super.onResume()
        main.post(tick)
        // Found now, or with "Check now" in Settings.
        UpdateCheck.found?.let { if (updateCard.visibility != View.VISIBLE) showUpdate(it) }
        val apk = downloadedApk
        if (apk != null && Updater.canInstall(this)) {   // came back from "allow installing"
            downloadedApk = null
            Updater.install(this, apk)
        }
    }

    override fun onPause() {
        main.removeCallbacks(tick)
        super.onPause()
    }

    override fun onDestroy() {
        main.removeCallbacks(startWatchdog)
        main.removeCallbacks(showStopped)
        VpnStatus.removeStateListener(this)
        VpnStatus.removeLogListener(engineLog)
        worker.shutdownNow()
        super.onDestroy()
    }

    // ---- the server list --------------------------------------------------------

    private fun applyServers(list: List<VpnGateServer>, fresh: Boolean) {
        servers = list
        listFresh = fresh
        fillCountries()
        showServers()
        if (!isActive()) showState(level, "")     // "Loading…" -> "Pick a location…"
        if (autoConnectPending && !isActive() && !VpnStatus.isVPNActive()) {
            autoConnectPending = false
            quickConnect()
        }
    }

    /** Run [work] off the main thread, then [done] on it with the result. [done] runs even if
     *  the screen was rebuilt meanwhile (to keep what was fetched): check [isDestroyed] before
     *  touching the screen. */
    private fun <T> inBackground(work: () -> T, done: (Result<T>) -> Unit) {
        worker.execute {
            val result = try { Result.success(work()) } catch (e: Exception) { Result.failure(e) }
            main.post { done(result) }
        }
    }

    private fun loadServers() {
        if (loading) return
        loading = true
        listNote.text = "Loading…"
        val app = applicationContext
        val active = isActive() || VpnStatus.isVPNActive()
        inBackground({
            val (list, fresh) = VpnGate.load(app, Net.forDownloads(app))
            // While the VPN is on, the pings must not go through it. If there's no other way,
            // keep the ones measured before.
            val direct = Net.direct(app)
            Triple(list, fresh, if (direct != null || !active) Ping.measureAll(list, direct) else null)
        }) { result ->
            loading = false
            result.onSuccess { (list, fresh, pings) ->
                ServerList.store(list, fresh, pings)       // a rebuilt screen uses it too
                Log.i(TAG, "Server list loaded: ${list.size} servers (fresh=$fresh), " +
                    if (pings == null) "pings kept" else "${pings.size} answered the ping")
            }
            if (isDestroyed) return@inBackground
            result.onSuccess { (list, fresh, _) -> applyServers(list, fresh) }
            result.onFailure { e ->
                listNote.text = "No server list"
                Log.w(TAG, "Server list failed: $e")
                if (servers.isEmpty()) {
                    detail.text = "Couldn't load the server list. Check your internet, then tap ⋮ > Refresh."
                }
            }
        }
    }

    private fun fillCountries() {
        val any = getString(R.string.freevpn_any_country)
        val labels = linkedMapOf(any to "")
        for ((country, n) in usable().groupingBy { it.country }.eachCount().entries.sortedBy { it.key.lowercase() }) {
            labels["$country ($n)"] = country
        }
        countryLabels = labels
        location.setSimpleItems(labels.keys.toTypedArray())
        val wanted = labels.entries.firstOrNull { it.value == settings.country }?.key
        // Not on the list any more: forget it. (Only hidden for Discord only: keep it for Everything.)
        if (wanted == null && servers.none { it.country == settings.country }) settings.country = ""
        location.setText(wanted ?: any, false)
        val hidden = servers.size - usable().size
        listNote.text = when {
            !listFresh -> "Saved list · couldn't refresh"
            hidden > 0 -> "${servers.size - hidden} servers · $hidden hidden (Discord blocked)"
            else -> "${servers.size} servers"
        }
    }

    /** The servers the chosen mode can use (see [FreeVpn.usable]). */
    private fun usable() = FreeVpn.usable(servers, settings.discordOnly)

    /** The ones in the chosen country, or all if none is chosen (or it's hidden in this mode). */
    private fun filtered(): List<VpnGateServer> {
        val all = usable()
        return all.filter { it.country == settings.country }.ifEmpty { all }
    }

    private fun showServers() {
        shown = bestFirst(filtered())
        redrawList()
    }

    private fun bestFirst(list: List<VpnGateServer>) =
        FreeVpn.bestFirst(list, settings.goodServers, ServerList.pings)

    private fun redrawList() {
        goodKeys = settings.goodServers.toSet()
        adapter.notifyDataSetChanged()
    }

    // ---- connecting ---------------------------------------------------------------

    private fun isActive(): Boolean = level != ConnectionStatus.LEVEL_NOTCONNECTED &&
        level != ConnectionStatus.LEVEL_AUTH_FAILED && level != ConnectionStatus.UNKNOWN_LEVEL

    private fun primaryAction() {
        if (isActive()) disconnect() else quickConnect()
    }

    private fun quickConnect() {
        val pool = bestFirst(filtered())
        if (pool.isEmpty()) {
            Toast.makeText(this, "No servers yet. Tap ⋮ > Refresh.", Toast.LENGTH_LONG).show()
            return
        }
        connect(pool)
    }

    private fun connectTo(server: VpnGateServer) {
        connect(listOf(server) + bestFirst(filtered()).filter { it != server })
    }

    private fun connect(candidates: List<VpnGateServer>) {
        val pool = FreeVpn.usable(candidates, settings.discordOnly)
        autoConnectPending = false
        if (settings.discordOnly && discordMissing()) return
        if (BuildConfig.FREEVPN_PLAY && !settings.agreed) {
            askFirst { connect(candidates) }
            return
        }
        if (pool.isEmpty()) {
            if (isActive()) disconnect()
            showFailure("No server for Discord", "Discord is blocked in the countries of all the servers on the list. Tap ⋮ > Refresh.")
            return
        }
        try {
            val now = System.currentTimeMillis()
            val listMadeAt = now - (SystemClock.elapsedRealtime() - ServerList.loadedAt)
            Plan(settings.discordOnly, settings.country, now, listMadeAt, pool.map { it.key }).save(this)
            val profile = FreeVpn.buildProfile(FreeVpn.buildConfig(pool), settings.discordOnly)
            FreeVpn.install(this, profile, settings.startWithPhone)
            Attempt.pool = pool
            Attempt.wanted = true
            Attempt.explained = false
            Attempt.remoteIp = null
            main.removeCallbacks(showStopped)
            Log.i(TAG, "Connecting to ${pool[0].host} (${pool[0].country}), discordOnly=${settings.discordOnly}")
            FreeVpn.start(this, profile)
            showState(ConnectionStatus.LEVEL_START, "")
            restartWatchdog()
        } catch (e: Exception) {
            Log.e(TAG, "Couldn't start", e)
            status.text = "Couldn't connect"
            detail.text = e.message ?: e.toString()
        }
    }

    /** Google Play's rule for VPN apps: before the first connection, say where the traffic goes
     *  and what's recorded there, and connect only after a clear yes. */
    private fun askFirst(agreed: () -> Unit) {
        AlertDialog.Builder(this)
            .setTitle(R.string.freevpn_first_title)
            .setMessage(R.string.freevpn_first_text)
            .setPositiveButton(R.string.freevpn_agree) { _, _ ->
                settings.agreed = true
                agreed()
            }
            .setNegativeButton(R.string.freevpn_not_now, null)
            .setNeutralButton(R.string.freevpn_privacy) { _, _ -> openPrivacyPolicy(this) }
            .show()
    }

    private fun disconnect() {
        Attempt.wanted = false
        status.text = "Disconnecting…"
        FreeVpn.stop(this) {
            // Nothing was running (say, between two servers): no "stopped" message will come.
            main.post { if (!isDestroyed && !VpnStatus.isVPNActive()) showState(ConnectionStatus.LEVEL_NOTCONNECTED, "") }
        }
    }

    private fun restartWatchdog() {
        main.removeCallbacks(startWatchdog)
        main.postDelayed(startWatchdog, START_TIMEOUT_MS)
    }

    /** True (after explaining) if Discord isn't on this phone. */
    private fun discordMissing(): Boolean {
        try {
            packageManager.getPackageInfo(FreeVpn.DISCORD_PACKAGE, 0)
            return false
        } catch (e: PackageManager.NameNotFoundException) {}
        AlertDialog.Builder(this)
            .setTitle("Discord isn't installed")
            .setMessage("“Discord only” sends just the Discord app through the VPN, but it isn't on this phone. Install Discord, or use “Everything”.")
            .setPositiveButton(android.R.string.ok, null)
            .show()
        return true
    }

    private fun setMode(discordOnly: Boolean) {
        if (discordOnly == settings.discordOnly) return
        if (discordOnly && discordMissing()) {
            modeGroup.check(R.id.freevpn_mode_all)     // stay on Everything; nothing changes
            return
        }
        settings.discordOnly = discordOnly
        if (servers.isNotEmpty()) {
            fillCountries()
            showServers()
        }
        val server = currentServer ?: Attempt.current
        if (isActive() && server != null) {
            // Reconnect to the same server, the new way (or to the next best one, if Discord is
            // blocked there: connect() leaves it out).
            connectTo(server)
        } else {
            showState(level, "")
        }
    }

    // ---- status from the VPN engine ---------------------------------------------

    override fun updateState(state: String?, logmessage: String?, localizedResId: Int,
                             level: ConnectionStatus?, intent: Intent?) {
        val replay = replaying
        main.post {
            if (isDestroyed) return@post
            val newLevel = level ?: ConnectionStatus.UNKNOWN_LEVEL
            val message = logmessage ?: ""
            main.removeCallbacks(showStopped)
            if (!replay && state == "EXITING" && message.startsWith("auth-failure"))
                Attempt.current?.let { settings.forget(it) }         // it refused
            when {
                state == Keeper.NEXT -> {
                    Attempt.explained = false
                    showState(newLevel, "")
                    detail.text = message
                }
                state == Keeper.GAVE_UP -> {
                    Attempt.wanted = false
                    Attempt.explained = true
                    showFailure("Couldn't connect", "The servers refused the connection or didn't answer. Try another country, or try again later.")
                }
                newLevel in STOPPED && Attempt.explained -> {}
                newLevel in STOPPED && Attempt.wanted && !replay -> main.postDelayed(showStopped, STOPPED_AFTER_MS)
                else -> {
                    Attempt.explained = false
                    showState(newLevel, message)
                }
            }
        }
    }

    override fun setConnectedVPN(uuid: String?) {}

    /** Which of our servers is the engine connected to? Its message names the server's address. */
    private fun serverIn(message: String): VpnGateServer? {
        val addresses = FreeVpn.addressesIn(message)
        val server = servers.firstOrNull { s -> addresses.any { s.hasAddress(it) } }
        if (server != null || addresses.isEmpty()) return server ?: currentServer ?: Attempt.current
        // Not on the list here: [Keeper] has got a newer one in the meantime. Read it, once.
        if (message != lookedUp) {
            lookedUp = message
            val app = applicationContext
            inBackground({ VpnGate.cached(app) }) { result ->
                val list = result.getOrNull().orEmpty()
                if (list.isEmpty()) return@inBackground
                ServerList.store(list, true, null)
                if (isDestroyed) return@inBackground
                applyServers(list, true)
                if (level == ConnectionStatus.LEVEL_CONNECTED) {
                    currentServer = null
                    showState(level, message)
                }
            }
        }
        return null
    }
    private var lookedUp = ""

    /** Not connected, with an explanation instead of the usual "Not connected". */
    private fun showFailure(title: String, text: String) {
        showState(ConnectionStatus.LEVEL_NOTCONNECTED, "")
        power.kind = PowerButtonView.Kind.ERROR
        status.text = title
        detail.text = text
    }

    private fun showState(newLevel: ConnectionStatus, message: String) {
        val wasConnected = level == ConnectionStatus.LEVEL_CONNECTED
        // Time only the stretch spent "starting" (not, say, Android's "allow VPN" question).
        if (newLevel != ConnectionStatus.LEVEL_START) main.removeCallbacks(startWatchdog)
        else if (level != ConnectionStatus.LEVEL_START) restartWatchdog()
        level = newLevel
        when (newLevel) {
            ConnectionStatus.LEVEL_CONNECTED -> {
                val server = serverIn(message)
                if (!wasConnected) connectedSince = SystemClock.elapsedRealtime()
                Attempt.wanted = true      // (also if it was started without this screen)
                currentServer = server
                if (server != null && !wasConnected) {
                    settings.remember(server)
                    showServers()
                    Log.i(TAG, "Connected to ${server.host} (${server.country})")
                }
                val where = server?.country ?: "the VPN"
                power.kind = PowerButtonView.Kind.ON
                status.text = "Connected"
                detail.text = if (settings.discordOnly)
                    "Only Discord goes through $where. Everything else uses your normal connection."
                else "Your internet goes through $where."
                action.text = getString(R.string.freevpn_disconnect)
            }
            ConnectionStatus.LEVEL_START, ConnectionStatus.LEVEL_CONNECTING_NO_SERVER_REPLY_YET,
            ConnectionStatus.LEVEL_CONNECTING_SERVER_REPLIED, ConnectionStatus.LEVEL_WAITING_FOR_USER_INPUT -> {
                power.kind = PowerButtonView.Kind.BUSY
                status.text = if (wasConnected) "Reconnecting…" else "Connecting…"
                detail.text = Attempt.current?.let { "${it.country} · ${it.host}" } ?: ""
                action.text = getString(R.string.freevpn_cancel)
            }
            ConnectionStatus.LEVEL_NONETWORK -> {
                power.kind = PowerButtonView.Kind.BUSY
                status.text = "Waiting for internet"
                detail.text = "Free VPN reconnects as soon as your phone is online."
                action.text = getString(R.string.freevpn_cancel)
            }
            ConnectionStatus.LEVEL_VPNPAUSED -> {
                power.kind = PowerButtonView.Kind.IDLE
                status.text = "Paused"
                detail.text = "The VPN is paused (for example while the screen is off)."
                action.text = getString(R.string.freevpn_disconnect)
            }
            ConnectionStatus.LEVEL_AUTH_FAILED -> {
                power.kind = PowerButtonView.Kind.ERROR
                status.text = "Couldn't connect"
                detail.text = "The server refused the connection. Try another server or country."
                action.text = getString(R.string.freevpn_quick_connect)
            }
            else -> {
                power.kind = PowerButtonView.Kind.IDLE
                status.text = "Not connected"
                detail.text = if (servers.isEmpty()) "Loading the list of free servers…"
                else "Pick a location and tap the button to connect."
                action.text = getString(R.string.freevpn_quick_connect)
                currentServer = null
                connectedSince = 0L
            }
        }
        redrawList()
        showInfo()
    }

    private fun showInfo() {
        val server = currentServer
        if (level != ConnectionStatus.LEVEL_CONNECTED || server == null) {
            info.text = if (settings.discordOnly) "Mode: Discord only" else "Mode: everything through the VPN"
            return
        }
        val seconds = (SystemClock.elapsedRealtime() - connectedSince) / 1000
        val clock = if (seconds >= 3600) String.format("%d:%02d:%02d", seconds / 3600, seconds / 60 % 60, seconds % 60)
        else String.format("%02d:%02d", seconds / 60, seconds % 60)
        info.text = "${server.host} · ${server.proto} · connected for $clock"
    }

    // ---- updates ------------------------------------------------------------------

    private fun showUpdate(found: Update) {
        updateTitle.text = "Free VPN ${found.version} is available"
        updateText.text = "Tap “Update now”, then confirm. Free VPN reconnects by itself if “Start with the phone” is on."
        updateNow.isEnabled = true
        updateCard.visibility = View.VISIBLE
    }

    private fun checkUpdate() {
        val app = applicationContext
        UpdateCheck.done = true
        inBackground({ Updater.check(app) }) { result ->
            result.onFailure { e ->
                Log.w(TAG, "Update check: $e")
                UpdateCheck.done = false     // try again next time the screen opens
            }
            val found = result.getOrNull() ?: return@inBackground
            UpdateCheck.found = found
            if (!isDestroyed) showUpdate(found)
        }
    }

    private fun installUpdate() {
        val found = UpdateCheck.found ?: return
        updateNow.isEnabled = false
        updateTitle.text = "Downloading Free VPN ${found.version}…"
        val app = applicationContext
        inBackground({ Updater.download(app, found) }) { result ->
            if (isDestroyed) return@inBackground
            result.onSuccess { apk ->
                updateTitle.text = "Free VPN ${found.version} is ready to install"
                if (Updater.canInstall(this)) {
                    Updater.install(this, apk)
                } else {
                    downloadedApk = apk
                    AlertDialog.Builder(this)
                        .setTitle("Allow Free VPN to install its update")
                        .setMessage("Android asks once: on the next screen, switch on “Allow from this source”, then come back.")
                        .setPositiveButton("Continue") { _, _ -> Updater.askPermission(this) }
                        .setNegativeButton(android.R.string.cancel, null)
                        .show()
                }
                updateNow.isEnabled = true
            }
            result.onFailure { e ->
                updateTitle.text = "The update couldn't be downloaded"
                updateText.text = "${e.message}. Try again later."
                updateNow.isEnabled = true
            }
        }
    }

    // ---- the list on screen ---------------------------------------------------------

    private inner class ServerAdapter : RecyclerView.Adapter<ServerAdapter.Row>() {
        inner class Row(view: View) : RecyclerView.ViewHolder(view) {
            val country: TextView = view.findViewById(R.id.freevpn_row_country)
            val host: TextView = view.findViewById(R.id.freevpn_row_host)
            val speed: TextView = view.findViewById(R.id.freevpn_row_speed)
            val ping: TextView = view.findViewById(R.id.freevpn_row_ping)
        }

        override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): Row =
            Row(LayoutInflater.from(parent.context).inflate(R.layout.freevpn_item_server, parent, false))

        override fun getItemCount(): Int = shown.size

        override fun onBindViewHolder(row: Row, position: Int) {
            val s = shown[position]
            val good = s.key in goodKeys
            val connected = level == ConnectionStatus.LEVEL_CONNECTED && currentServer?.key == s.key
            row.country.text = if (connected) "${s.country} · connected" else s.country
            row.host.text = (if (good) "★ " else "") + "${s.host} · ${s.proto}"
            row.speed.text = formatSpeed(s.speedBps)
            row.ping.text = (ServerList.pings[s.key]?.let { "$it ms · " } ?: "") + "${s.sessions} users"
            row.itemView.setOnClickListener { connectTo(s) }
        }
    }

    private fun formatSpeed(bps: Long): String {
        val mbps = bps / 1_000_000.0
        return if (mbps >= 10) String.format("%.0f Mbps", mbps) else String.format("%.1f Mbps", mbps)
    }
}
