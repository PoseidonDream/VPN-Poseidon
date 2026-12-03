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
import android.widget.ArrayAdapter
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
    /** True from Connect until Disconnect. */
    var wanted = false
    /** How many servers refused in a row. */
    var refused = 0
    /** The last run's "stopped" messages are old news: we're moving on to the next server, or
     *  the screen already says why we stopped. Cleared when a new run reports in. */
    var retrying = false
    /** The servers to try once the engine's last run has fully ended (see startNext). */
    var next: List<VpnGateServer>? = null
    /** The address the engine is talking to (from its log). */
    @Volatile var remoteIp: String? = null

    val server: VpnGateServer? get() = pool.firstOrNull()

    /** The server the engine is trying right now (it moves down the list when one doesn't answer). */
    val current: VpnGateServer?
        get() = remoteIp?.let { ip -> pool.firstOrNull { it.ip == ip || it.remoteHost == ip } } ?: server
}

/** The server list, kept while the app runs, so a rebuilt screen doesn't download it again. */
internal object ServerList {
    const val KEEP_MS = 15 * 60 * 1000L
    var servers: List<VpnGateServer> = emptyList()
    var fresh = false
    var loadedAt = 0L    // SystemClock.elapsedRealtime()

    val recent: Boolean
        get() = servers.isNotEmpty() && SystemClock.elapsedRealtime() - loadedAt < KEEP_MS

    /** Look for an update once while the app runs (not every time the screen is rebuilt:
     *  GitHub allows 60 looks an hour per address), and remember what was found. */
    var updateChecked = false
    var update: Update? = null
}

class FreeVpnActivity : AppCompatActivity(), VpnStatus.StateListener {

    companion object {
        const val TAG = "FreeVPN"
        const val ENGINE_TAG = "FreeVPN-engine"
        /** Test hook: connect to the best server as soon as the list is in. */
        const val EXTRA_CONNECT_NOW = "freevpn.connect_now"
        private const val STATE_AUTO_CONNECT = "freevpn.auto_connect_pending"
        /** Like the PC app: give up after this many servers refuse in a row. */
        const val MAX_REFUSALS = 5
        /** "Attempting to establish TCP connection with [AF_INET]1.2.3.4:443", "UDPv4 link remote: [AF_INET]…" */
        private val REMOTE = Regex("(?:connection with|link remote:) \\[AF_INET6?\\]([0-9a-fA-F.:]+?)(?::\\d+)?$")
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
    private var update: Update? = null
    private var downloadedApk: File? = null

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
        REMOTE.find(line)?.let { Attempt.remoteIp = it.groupValues[1] }   // which server it's on
    }

    /** True while the engine tells a new listener its current state (not news). */
    @Volatile private var replaying = false

    /** Once the engine has the profile, it moves on from "starting" within a few seconds (to
     *  "connecting to a server"). If it's still "starting" after this long, it never got going. */
    private val startWatchdog = Runnable {
        if (level == ConnectionStatus.LEVEL_START) {
            Log.w(TAG, "The VPN engine didn't start")
            level = ConnectionStatus.LEVEL_NOTCONNECTED
            power.kind = PowerButtonView.Kind.ERROR
            status.text = "Couldn't start the VPN"
            detail.text = "Tap Quick Connect to try again."
            action.text = getString(R.string.freevpn_quick_connect)
            adapter.notifyDataSetChanged()
            showInfo()
        }
    }

    /**
     * Start the next server. Only once the refused run has fully ended: the engine tidies up
     * after a run that ended by itself a moment after saying so ("NOPROCESS"), and if a new
     * run has started in the meantime, that tidy-up loses track of it (Disconnect then can't
     * stop it).
     */
    private val startNext = Runnable {
        val next = Attempt.next ?: return@Runnable
        Attempt.next = null
        connect(next, retry = true)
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
            ServerList.update = null      // until Free VPN is opened again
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
        if (Attempt.next != null) main.postDelayed(startNext, 1000)   // rebuilt while moving on
        ServerList.update?.let { showUpdate(it) }
        if (settings.checkUpdates && !ServerList.updateChecked) checkUpdate(manual = false)
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        outState.putBoolean(STATE_AUTO_CONNECT, autoConnectPending)
    }

    override fun onResume() {
        super.onResume()
        main.post(tick)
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
        main.removeCallbacks(startNext)
        VpnStatus.removeStateListener(this)
        VpnStatus.removeLogListener(engineLog)
        worker.shutdownNow()
        super.onDestroy()
    }

    // ---- the server list --------------------------------------------------------

    private fun applyServers(list: List<VpnGateServer>, fresh: Boolean) {
        servers = list
        listNote.text = if (fresh) "${list.size} servers" else "Saved list · couldn't refresh"
        fillCountries()
        showServers()
        if (!isActive()) showState(level, "")     // "Loading…" -> "Pick a location…"
        if (autoConnectPending && !isActive() && !VpnStatus.isVPNActive()) {
            autoConnectPending = false
            quickConnect()
        }
    }

    private fun loadServers() {
        if (loading) return
        loading = true
        listNote.text = "Loading…"
        val app = applicationContext
        worker.execute {
            val result = try {
                Result.success(VpnGate.load(app))
            } catch (e: Exception) {
                Result.failure(e)
            }
            main.post {
                if (isDestroyed) return@post      // the screen was rebuilt meanwhile
                loading = false
                result.onSuccess { (list, fresh) ->
                    ServerList.servers = list
                    ServerList.fresh = fresh
                    ServerList.loadedAt = SystemClock.elapsedRealtime()
                    Log.i(TAG, "Server list loaded: ${list.size} servers (fresh=$fresh)")
                    applyServers(list, fresh)
                }
                result.onFailure { e ->
                    listNote.text = "No server list"
                    Log.w(TAG, "Server list failed: $e")
                    if (servers.isEmpty()) {
                        detail.text = "Couldn't load the server list. Check your internet, then tap ⋮ > Refresh."
                    }
                }
            }
        }
    }

    private fun fillCountries() {
        val counts = servers.groupingBy { it.country }.eachCount()
        val labels = LinkedHashMap<String, String>()
        labels[getString(R.string.freevpn_any_country)] = ""
        for (country in counts.keys.sortedBy { it.lowercase() }) {
            val n = counts[country] ?: 0
            labels["$country ($n)"] = country
        }
        countryLabels = labels
        location.setSimpleItems(labels.keys.toTypedArray())
        val wanted = labels.entries.firstOrNull { it.value == settings.country }?.key
            ?: getString(R.string.freevpn_any_country)
        if (labels.entries.none { it.value == settings.country }) settings.country = ""
        location.setText(wanted, false)
    }

    private fun filtered(): List<VpnGateServer> =
        servers.filter { settings.country.isEmpty() || it.country == settings.country }

    private fun showServers() {
        shown = FreeVpn.bestFirst(filtered(), settings.goodServers)
        adapter.notifyDataSetChanged()
    }

    // ---- connecting ---------------------------------------------------------------

    private fun isActive(): Boolean = level != ConnectionStatus.LEVEL_NOTCONNECTED &&
        level != ConnectionStatus.LEVEL_AUTH_FAILED && level != ConnectionStatus.UNKNOWN_LEVEL

    private fun primaryAction() {
        if (isActive()) disconnect() else quickConnect()
    }

    private fun quickConnect() {
        val pool = FreeVpn.bestFirst(filtered().ifEmpty { servers }, settings.goodServers)
        if (pool.isEmpty()) {
            Toast.makeText(this, "No servers yet. Tap ⋮ > Refresh.", Toast.LENGTH_LONG).show()
            return
        }
        connect(pool)
    }

    private fun connectTo(server: VpnGateServer) {
        connect(listOf(server) + FreeVpn.bestFirst(filtered(), settings.goodServers).filter { it != server })
    }

    private fun connect(pool: List<VpnGateServer>, retry: Boolean = false) {
        autoConnectPending = false
        if (!retry) {
            Attempt.refused = 0
            Attempt.retrying = false
            Attempt.next = null
            main.removeCallbacks(startNext)
        }
        if (settings.discordOnly && !isInstalled(FreeVpn.DISCORD_PACKAGE)) {
            showDiscordMissing()
            return
        }
        try {
            val profile = FreeVpn.buildProfile(FreeVpn.buildConfig(pool), settings.discordOnly)
            FreeVpn.install(this, profile, settings.startWithPhone)
            Attempt.pool = pool
            Attempt.wanted = true
            Attempt.remoteIp = null
            if (retry) Log.i(TAG, "Trying the next server: ${pool[0].host} (${pool[0].country})")
            else Log.i(TAG, "Connecting to ${pool[0].host} (${pool[0].country}), discordOnly=${settings.discordOnly}")
            FreeVpn.start(this, profile)
            showState(ConnectionStatus.LEVEL_START, "")
            main.removeCallbacks(startWatchdog)
            main.postDelayed(startWatchdog, 30_000)
        } catch (e: Exception) {
            Log.e(TAG, "Couldn't start", e)
            status.text = "Couldn't connect"
            detail.text = e.message ?: e.toString()
        }
    }

    private fun disconnect() {
        Attempt.wanted = false
        Attempt.retrying = false
        Attempt.next = null
        main.removeCallbacks(startNext)
        status.text = "Disconnecting…"
        FreeVpn.stop(this) {
            // Nothing was running (say, between two servers): no "stopped" message will come.
            main.post { if (!isDestroyed && !VpnStatus.isVPNActive()) showState(ConnectionStatus.LEVEL_NOTCONNECTED, "") }
        }
    }

    private fun showDiscordMissing() {
        AlertDialog.Builder(this)
            .setTitle("Discord isn't installed")
            .setMessage("“Discord only” sends just the Discord app through the VPN, but it isn't on this phone. Install Discord, or use “Everything”.")
            .setPositiveButton(android.R.string.ok, null)
            .show()
    }

    private fun setMode(discordOnly: Boolean) {
        if (discordOnly == settings.discordOnly) return
        if (discordOnly && !isInstalled(FreeVpn.DISCORD_PACKAGE)) {
            showDiscordMissing()
            modeGroup.check(R.id.freevpn_mode_all)     // stay on Everything; nothing changes
            return
        }
        settings.discordOnly = discordOnly
        val server = currentServer
        if (isActive() && server != null) {
            connectTo(server)          // reconnect to the same server, the new way
        } else {
            showState(level, "")
        }
    }

    private fun isInstalled(pkg: String): Boolean = try {
        packageManager.getPackageInfo(pkg, 0); true
    } catch (e: PackageManager.NameNotFoundException) {
        false
    }

    // ---- status from the VPN engine ---------------------------------------------

    override fun updateState(state: String?, logmessage: String?, localizedResId: Int,
                             level: ConnectionStatus?, intent: Intent?) {
        val replay = replaying
        main.post {
            if (isDestroyed) return@post
            val newLevel = level ?: ConnectionStatus.UNKNOWN_LEVEL
            // A server that refuses ends the engine's run ("auth-failure") instead of it moving
            // on to the next server, so move on here, like the PC app does.
            if (!replay && state == "EXITING" && (logmessage ?: "").startsWith("auth-failure") &&
                Attempt.wanted && tryNextServer()) return@post
            if (state == "NOPROCESS" && Attempt.next != null) {
                main.removeCallbacks(startNext)
                main.postDelayed(startNext, 500)      // the refused run has ended
                return@post
            }
            if (Attempt.retrying) {
                if (newLevel == ConnectionStatus.LEVEL_NOTCONNECTED) return@post
                if (newLevel != ConnectionStatus.UNKNOWN_LEVEL) Attempt.retrying = false
            }
            showState(newLevel, logmessage ?: "")
        }
    }

    /** The server the engine was on refused. Try the ones after it; false if there are none left. */
    private fun tryNextServer(): Boolean {
        val pool = Attempt.pool
        val refused = Attempt.current ?: return false
        val at = pool.indexOf(refused)
        settings.forget(refused)
        Attempt.refused += 1
        Log.i(TAG, "${refused.host} (${refused.country}) refused the connection (${Attempt.refused} in a row)")
        val next = pool.drop(at + 1)    // the ones before it didn't answer
        if (next.isEmpty() || Attempt.refused >= MAX_REFUSALS) {
            Attempt.wanted = false
            Attempt.retrying = true       // keep the explanation below on screen
            Log.i(TAG, "Giving up: the servers refused the connection")
            showState(ConnectionStatus.LEVEL_NOTCONNECTED, "")
            power.kind = PowerButtonView.Kind.ERROR
            status.text = "Couldn't connect"
            detail.text = "The servers refused the connection. Try another country, or try again later."
            return true
        }
        Attempt.retrying = true
        Attempt.next = next
        detail.text = "${refused.host} refused. Trying ${next[0].country} · ${next[0].host}…"
        main.removeCallbacks(startNext)
        main.postDelayed(startNext, 5000)    // in case the "run ended" message never comes
        return true
    }

    override fun setConnectedVPN(uuid: String?) {}

    /** Which of our servers is the engine connected to? Its message names the server's address. */
    private fun serverIn(message: String): VpnGateServer? {
        val addresses = Regex("\\b\\d{1,3}(?:\\.\\d{1,3}){3}\\b").findAll(message).map { it.value }.toSet()
        return servers.firstOrNull { it.remoteHost in addresses || it.ip in addresses }
    }

    private fun showState(newLevel: ConnectionStatus, message: String) {
        val wasConnected = level == ConnectionStatus.LEVEL_CONNECTED
        // Time only the stretch spent "starting" (not, say, Android's "allow VPN" question).
        if (newLevel != ConnectionStatus.LEVEL_START) {
            main.removeCallbacks(startWatchdog)
        } else if (level != ConnectionStatus.LEVEL_START) {
            main.removeCallbacks(startWatchdog)
            main.postDelayed(startWatchdog, 30_000)
        }
        level = newLevel
        val where = { s: VpnGateServer? -> s?.country ?: "the VPN" }
        when (newLevel) {
            ConnectionStatus.LEVEL_CONNECTED -> {
                val server = serverIn(message) ?: currentServer ?: Attempt.current
                if (!wasConnected) connectedSince = SystemClock.elapsedRealtime()
                currentServer = server
                if (server != null && !wasConnected) {
                    settings.remember(server)
                    showServers()
                    Log.i(TAG, "Connected to ${server.host} (${server.country})")
                }
                power.kind = PowerButtonView.Kind.ON
                status.text = "Connected"
                detail.text = if (settings.discordOnly)
                    "Only Discord goes through ${where(server)}. Everything else uses your normal connection."
                else "Your internet goes through ${where(server)}."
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
        adapter.notifyDataSetChanged()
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
        update = found
        updateTitle.text = "Free VPN ${found.version} is available"
        updateText.text = "Tap “Update now”, then confirm. Free VPN reconnects by itself if “Start with the phone” is on."
        updateNow.isEnabled = true
        updateCard.visibility = View.VISIBLE
    }

    fun checkUpdate(manual: Boolean) {
        val app = applicationContext
        ServerList.updateChecked = true
        worker.execute {
            val found = try { Updater.check(app) } catch (e: Exception) {
                Log.w(TAG, "Update check: $e")
                ServerList.updateChecked = false     // try again next time the screen opens
                null
            }
            main.post {
                if (found != null) ServerList.update = found
                if (isDestroyed) return@post
                if (found != null) {
                    showUpdate(found)
                } else if (manual) {
                    Toast.makeText(this, "You have the newest version.", Toast.LENGTH_SHORT).show()
                }
            }
        }
    }

    private fun installUpdate() {
        val found = update ?: return
        updateNow.isEnabled = false
        updateTitle.text = "Downloading Free VPN ${found.version}…"
        val app = applicationContext
        worker.execute {
            val result = try { Result.success(Updater.download(app, found)) } catch (e: Exception) { Result.failure(e) }
            main.post {
                if (isDestroyed) return@post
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
            val good = s.key in settings.goodServers
            val connected = level == ConnectionStatus.LEVEL_CONNECTED && currentServer?.key == s.key
            row.country.text = if (connected) "${s.country} · connected" else s.country
            row.host.text = (if (good) "★ " else "") + "${s.host} · ${s.proto}"
            row.speed.text = formatSpeed(s.speedBps)
            row.ping.text = (s.ping?.let { "$it ms · " } ?: "") + "${s.sessions} users"
            row.itemView.alpha = 1f
            row.itemView.setOnClickListener { connectTo(s) }
        }
    }

    private fun formatSpeed(bps: Long): String {
        val mbps = bps / 1_000_000.0
        return if (mbps >= 10) String.format("%.0f Mbps", mbps) else String.format("%.1f Mbps", mbps)
    }
}
