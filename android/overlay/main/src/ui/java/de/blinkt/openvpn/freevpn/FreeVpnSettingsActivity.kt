/*
 * Free VPN for Android. Part of https://github.com/PoseidonDream/VPN-Poseidon
 */
package de.blinkt.openvpn.freevpn

import android.app.Activity
import android.content.ActivityNotFoundException
import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.view.View
import android.widget.Button
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import com.google.android.material.appbar.MaterialToolbar
import com.google.android.material.materialswitch.MaterialSwitch
import de.blinkt.openvpn.BuildConfig
import de.blinkt.openvpn.R
import java.util.concurrent.Executors

private const val PRIVACY_URL = "https://poseidondream.github.io/VPN-Poseidon/privacy.html"

/** Opens the privacy policy in the browser. */
internal fun openPrivacyPolicy(activity: Activity) {
    try {
        activity.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(PRIVACY_URL)))
    } catch (e: ActivityNotFoundException) {      // no browser
        Toast.makeText(activity, PRIVACY_URL, Toast.LENGTH_LONG).show()
    }
}

class FreeVpnSettingsActivity : AppCompatActivity() {

    private val worker = Executors.newSingleThreadExecutor()
    private val main = Handler(Looper.getMainLooper())

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.freevpn_activity_settings)
        val settings = FreeVpnSettings(this)

        val toolbar = findViewById<MaterialToolbar>(R.id.freevpn_settings_toolbar)
        toolbar.setNavigationIcon(androidx.appcompat.R.drawable.abc_ic_ab_back_material)
        toolbar.setNavigationOnClickListener { finish() }

        val start = findViewById<MaterialSwitch>(R.id.freevpn_set_start)
        start.isChecked = settings.startWithPhone
        start.setOnCheckedChangeListener { _, on ->
            settings.startWithPhone = on
            FreeVpn.applyStartWithPhone(this, on)
        }
        val auto = findViewById<MaterialSwitch>(R.id.freevpn_set_auto)
        auto.isChecked = settings.autoConnect
        auto.setOnCheckedChangeListener { _, on -> settings.autoConnect = on }
        val updates = findViewById<MaterialSwitch>(R.id.freevpn_set_updates)
        updates.isChecked = settings.checkUpdates
        updates.setOnCheckedChangeListener { _, on -> settings.checkUpdates = on }

        val version = findViewById<TextView>(R.id.freevpn_set_version)
        version.text = "You have version ${Updater.currentVersion(this).substringBefore("-")}."
        if (BuildConfig.FREEVPN_PLAY) {       // Google Play updates it
            for (id in listOf(R.id.freevpn_set_updates, R.id.freevpn_set_updates_text, R.id.freevpn_set_check))
                findViewById<View>(id).visibility = View.GONE
        }
        findViewById<Button>(R.id.freevpn_set_check).setOnClickListener { button ->
            button.isEnabled = false
            val app = applicationContext
            worker.execute {
                val found = try { Result.success(Updater.check(app)) } catch (e: Exception) { Result.failure(e) }
                main.post {
                    if (isDestroyed) return@post
                    button.isEnabled = true
                    found.getOrNull()?.let { UpdateCheck.found = it }   // the main screen offers it
                    val text = found.fold(
                        { u -> if (u == null) "You have the newest version." else "Version ${u.version} is available: go back to update." },
                        { "Couldn't reach GitHub. Try again later." })
                    Toast.makeText(this, text, Toast.LENGTH_LONG).show()
                }
            }
        }
        findViewById<Button>(R.id.freevpn_set_android_vpn).setOnClickListener {
            startActivity(Intent(Settings.ACTION_VPN_SETTINGS))
        }
        findViewById<Button>(R.id.freevpn_set_privacy).setOnClickListener { openPrivacyPolicy(this) }
    }

    override fun onDestroy() {
        worker.shutdownNow()
        super.onDestroy()
    }
}
