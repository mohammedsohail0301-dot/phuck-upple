package com.macbridge.companion

import android.Manifest
import android.animation.ObjectAnimator
import android.animation.PropertyValuesHolder
import android.content.BroadcastReceiver
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.ServiceConnection
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.Parcelable
import android.os.PowerManager
import android.provider.OpenableColumns
import android.provider.Settings
import android.service.notification.NotificationListenerService
import android.view.LayoutInflater
import android.view.View
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.appcompat.widget.SwitchCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.Executors

class MainActivity : AppCompatActivity() {

    private var bridgeService: BridgeService? = null
    private var bound = false
    private val uploadExecutor = Executors.newSingleThreadExecutor()

    private lateinit var pillState: View
    private lateinit var dotHeader: View
    private lateinit var tvStatus: TextView

    private lateinit var viewScreen1: View
    private lateinit var viewDashboard: View
    private lateinit var viewHandshake: View
    private lateinit var viewPinGate: View
    private lateinit var tvPinCountdown: TextView
    private lateinit var tvPinPeerPrompt: TextView
    private lateinit var etPinInput: EditText
    private lateinit var tvPinError: TextView
    private lateinit var btnVerifyPin: Button
    private lateinit var handshakeRing: View
    private lateinit var tvHandshakeTitle: TextView
    private lateinit var tvHandshakeSub: TextView

    private lateinit var bannerUsbFallback: TextView
    private lateinit var btnModeUsb: TextView
    private lateinit var btnModeWifi: TextView

    private lateinit var panelUsb: View
    private lateinit var dotUsb: View
    private lateinit var tvUsbTitle: TextView
    private lateinit var tvUsbSub: TextView
    private lateinit var btnConnectUsb: Button

    private lateinit var panelWireless: View
    private lateinit var tvPeerListTitle: TextView
    private lateinit var llScanningEmpty: View
    private lateinit var tvScanningEmpty: TextView
    private lateinit var dotScanning: View
    private lateinit var llPeerList: LinearLayout
    private lateinit var cardScreen1Readiness: View
    private lateinit var tvReadinessTitle: TextView
    private lateinit var tvReadinessBody: TextView
    private lateinit var btnReadinessAction: Button
    private lateinit var cardUnlockDevOptions: View
    private lateinit var cardWirelessAdbGuide: View

    private lateinit var dotConnLive: View
    private lateinit var tvActiveEndpoint: TextView
    private lateinit var tvActiveModeBadge: TextView
    private lateinit var tvActiveSub: TextView
    private lateinit var tvSessionTimer: TextView
    private lateinit var switchNotifSync: SwitchCompat
    private lateinit var switchCallsSync: SwitchCompat
    private lateinit var tvInfoModel: TextView
    private lateinit var tvInfoAndroid: TextView
    private lateinit var tvInfoEndpoint: TextView
    private lateinit var tvInfoVersion: TextView
    private lateinit var tvNotifPill: TextView
    private lateinit var tvCallsPill: TextView
    private lateinit var tvContactsPill: TextView
    private lateinit var tvBatteryPill: TextView
    private lateinit var tvLiveStatusPopup: TextView
    private var lastLiveStatusSeqShown: Long = 0L
    private var lastLiveStatusKind: String = "info"
    private val hideStatusRunnable = Runnable {
        tvLiveStatusPopup.animate()
            .alpha(0f)
            .setDuration(200L)
            .withEndAction { tvLiveStatusPopup.visibility = View.GONE }
            .start()
    }

    private val pinCountdownRunnable = object : Runnable {
        override fun run() {
            val svc = bridgeService
            if (svc != null && svc.pinChallengeActive) {
                val secs = ((svc.pinExpiresAtMs - System.currentTimeMillis()) / 1000L).coerceAtLeast(0L)
                tvPinCountdown.text = "${secs}s"
                if (secs <= 0L) {
                    svc.cancelPinChallenge()
                    renderState()
                    return
                }
                timerHandler.postDelayed(this, 500L)
            }
        }
    }

    private val timerHandler = Handler(Looper.getMainLooper())
    private val sessionTimerRunnable = object : Runnable {
        override fun run() {
            val svc = bridgeService
            if (svc != null && svc.machineState == BridgeService.STATE_DASHBOARD && svc.sessionStartedAtMs > 0L) {
                val elapsedSec = ((System.currentTimeMillis() - svc.sessionStartedAtMs) / 1000L).coerceAtLeast(0L)
                val mins = elapsedSec / 60L
                val secs = elapsedSec % 60L
                tvSessionTimer.text = String.format("%02d:%02d", mins, secs)
                timerHandler.postDelayed(this, 1000L)
            }
        }
    }

    private val callPermissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        updatePermissionPills()
        Toast.makeText(
            this,
            if (granted) "Call State Access active" else "Call Access denied — enable Phone permission in App Settings anytime",
            Toast.LENGTH_SHORT
        ).show()
    }

    private val contactsPermissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        updatePermissionPills()
        Toast.makeText(
            this,
            if (granted) "Contact Caller ID active" else "Contact Caller ID skipped — numbers will still show",
            Toast.LENGTH_SHORT
        ).show()
    }

    private val notificationPermissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        if (!granted) {
            Toast.makeText(
                this,
                "Notifications hidden — enable in App Info so service status stays visible",
                Toast.LENGTH_SHORT
            ).show()
        }
    }

    private val pickFilesLauncher = registerForActivityResult(
        ActivityResultContracts.OpenMultipleDocuments()
    ) { uris ->
        if (!uris.isNullOrEmpty()) {
            uploadUrisToMac(uris)
        }
    }

    private var pulseAnimator: ObjectAnimator? = null
    private var scanAnimator: ObjectAnimator? = null
    private var waitingForDevOptionsReturn = false
    private var pendingPeerAfterAdb: DiscoveredPeer? = null
    private var chargeOnlyDialog: AlertDialog? = null
    private var chargeOnlyDismissedForAttach = false
    private var isActivityResumed = false

    private val serviceConnection = object : ServiceConnection {
        override fun onServiceConnected(name: ComponentName?, service: IBinder?) {
            val binder = service as BridgeService.LocalBinder
            bridgeService = binder.getService()
            bound = true
            bridgeService?.setAppOnScreen1(isActivityResumed)
            renderState()
            renderPeers()
        }

        override fun onServiceDisconnected(name: ComponentName?) {
            bound = false
            bridgeService = null
        }
    }

    private val stateReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            when (intent?.action) {
                BridgeService.ACTION_STATE_CHANGED -> renderState()
                BridgeService.ACTION_PEERS_UPDATED -> renderPeers()
            }
        }
    }

    private fun dp(value: Int): Int =
        (value * resources.displayMetrics.density).toInt()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        WindowCompat.setDecorFitsSystemWindows(window, false)
        setContentView(R.layout.activity_main)

        val rootContainer = findViewById<View>(R.id.rootContainer)
        val headerBar = findViewById<View>(R.id.headerBar)
        val dashboardFooter = findViewById<View>(R.id.dashboardFooter)
        val screen1Scroll = findViewById<View>(R.id.viewScreen1)

        ViewCompat.setOnApplyWindowInsetsListener(rootContainer) { _, insets ->
            val bars = insets.getInsets(
                WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout()
            )
            headerBar.setPadding(
                headerBar.paddingLeft,
                bars.top + dp(12),
                headerBar.paddingRight,
                headerBar.paddingBottom
            )
            dashboardFooter.setPadding(
                dashboardFooter.paddingLeft,
                dashboardFooter.paddingTop,
                dashboardFooter.paddingRight,
                bars.bottom + dp(16)
            )
            screen1Scroll.setPadding(
                screen1Scroll.paddingLeft,
                screen1Scroll.paddingTop,
                screen1Scroll.paddingRight,
                bars.bottom + dp(16)
            )
            insets
        }
        ViewCompat.requestApplyInsets(rootContainer)

        pillState = findViewById(R.id.pillState)
        dotHeader = findViewById(R.id.dotHeader)
        tvStatus = findViewById(R.id.tvStatus)

        viewScreen1 = findViewById(R.id.viewScreen1)
        viewDashboard = findViewById(R.id.viewDashboard)
        viewHandshake = findViewById(R.id.viewHandshake)
        viewPinGate = findViewById(R.id.viewPinGate)
        tvPinCountdown = findViewById(R.id.tvPinCountdown)
        tvPinPeerPrompt = findViewById(R.id.tvPinPeerPrompt)
        etPinInput = findViewById(R.id.etPinInput)
        tvPinError = findViewById(R.id.tvPinError)
        btnVerifyPin = findViewById(R.id.btnVerifyPin)

        btnVerifyPin.setOnClickListener {
            val pin = etPinInput.text?.toString().orEmpty()
            btnVerifyPin.isEnabled = false
            bridgeService?.submitPinVerification(pin) { ok, msg ->
                btnVerifyPin.isEnabled = true
                if (ok) {
                    etPinInput.setText("")
                    tvPinError.visibility = View.GONE
                } else {
                    tvPinError.text = msg
                    tvPinError.visibility = View.VISIBLE
                }
            }
        }

        findViewById<Button>(R.id.btnCancelPin).setOnClickListener {
            etPinInput.setText("")
            tvPinError.visibility = View.GONE
            bridgeService?.cancelPinChallenge()
            renderState()
        }
        handshakeRing = findViewById(R.id.handshakeRing)
        tvHandshakeTitle = findViewById(R.id.tvHandshakeTitle)
        tvHandshakeSub = findViewById(R.id.tvHandshakeSub)

        bannerUsbFallback = findViewById(R.id.bannerUsbFallback)
        btnModeUsb = findViewById(R.id.btnModeUsb)
        btnModeWifi = findViewById(R.id.btnModeWifi)

        panelUsb = findViewById(R.id.panelUsb)
        dotUsb = findViewById(R.id.dotUsb)
        tvUsbTitle = findViewById(R.id.tvUsbTitle)
        tvUsbSub = findViewById(R.id.tvUsbSub)
        btnConnectUsb = findViewById(R.id.btnConnectUsb)

        panelWireless = findViewById(R.id.panelWireless)
        tvPeerListTitle = findViewById(R.id.tvPeerListTitle)
        llScanningEmpty = findViewById(R.id.llScanningEmpty)
        tvScanningEmpty = findViewById(R.id.tvScanningEmpty)
        dotScanning = findViewById(R.id.dotScanning)
        llPeerList = findViewById(R.id.llPeerList)
        cardScreen1Readiness = findViewById(R.id.cardScreen1Readiness)
        tvReadinessTitle = findViewById(R.id.tvReadinessTitle)
        tvReadinessBody = findViewById(R.id.tvReadinessBody)
        btnReadinessAction = findViewById(R.id.btnReadinessAction)
        cardUnlockDevOptions = findViewById(R.id.cardUnlockDevOptions)
        cardUnlockDevOptions = findViewById(R.id.cardUnlockDevOptions)
        cardWirelessAdbGuide = findViewById(R.id.cardWirelessAdbGuide)

        dotConnLive = findViewById(R.id.dotConnLive)
        tvActiveEndpoint = findViewById(R.id.tvActiveEndpoint)
        tvActiveModeBadge = findViewById(R.id.tvActiveModeBadge)
        tvActiveSub = findViewById(R.id.tvActiveSub)
        tvSessionTimer = findViewById(R.id.tvSessionTimer)
        switchNotifSync = findViewById(R.id.switchNotifSync)
        switchCallsSync = findViewById(R.id.switchCallsSync)
        tvInfoModel = findViewById(R.id.tvInfoModel)
        tvInfoAndroid = findViewById(R.id.tvInfoAndroid)
        tvInfoEndpoint = findViewById(R.id.tvInfoEndpoint)
        tvInfoVersion = findViewById(R.id.tvInfoVersion)
        tvNotifPill = findViewById(R.id.tvNotifPill)
        tvCallsPill = findViewById(R.id.tvCallsPill)
        tvContactsPill = findViewById(R.id.tvContactsPill)
        tvBatteryPill = findViewById(R.id.tvBatteryPill)
        tvLiveStatusPopup = findViewById(R.id.tvLiveStatusPopup)
        tvLiveStatusPopup.setOnClickListener {
            if (lastLiveStatusKind == "error") {
                tvLiveStatusPopup.visibility = View.GONE
                val svc = bridgeService ?: return@setOnClickListener
                if (svc.selectedMode == "usb") {
                    svc.runUsbPreflight(userInitiated = true)
                } else {
                    renderPeers()
                    showLivePopup("Searching for Mac on ${svc.selectedMode.uppercase()}...", "info")
                }
            } else {
                timerHandler.removeCallbacks(hideStatusRunnable)
                tvLiveStatusPopup.visibility = View.GONE
            }
        }

        val prefStore = SessionStore(this)
        switchNotifSync.isChecked = prefStore.isNotificationsSyncEnabled()
        switchCallsSync.isChecked = prefStore.isCallsSyncEnabled()
        switchNotifSync.setOnCheckedChangeListener { _, checked ->
            (bridgeService?.sessionStore ?: SessionStore(this)).setNotificationsSyncEnabled(checked)
        }
        switchCallsSync.setOnCheckedChangeListener { _, checked ->
            (bridgeService?.sessionStore ?: SessionStore(this)).setCallsSyncEnabled(checked)
        }

        tvInfoModel.text = Build.MODEL
        tvInfoAndroid.text = "Android ${Build.VERSION.RELEASE}"
        tvInfoVersion.text = try {
            @Suppress("DEPRECATION")
            packageManager.getPackageInfo(packageName, 0).versionName ?: "1.0.0"
        } catch (_: Exception) {
            "1.0.0"
        }

        findViewById<View>(R.id.tileOpenMirror).setOnClickListener {
            val svc = bridgeService
            if (svc == null) {
                Toast.makeText(this, "Bridge service starting…", Toast.LENGTH_SHORT).show()
                return@setOnClickListener
            }
            svc.requestOpenMirror { _, msg ->
                Toast.makeText(this, msg, Toast.LENGTH_SHORT).show()
            }
        }

        findViewById<View>(R.id.tileSendFile).setOnClickListener {
            pickFilesLauncher.launch(arrayOf("*/*"))
        }

        btnModeUsb.setOnClickListener { bridgeService?.setMode("usb") }
        btnModeWifi.setOnClickListener { bridgeService?.setMode("wifi") }

        findViewById<View>(R.id.btnRecheckUsb).setOnClickListener {
            bridgeService?.runUsbPreflight(userInitiated = true)
        }

        btnConnectUsb.setOnClickListener {
            btnConnectUsb.isEnabled = false
            bridgeService?.initiateUsbHandshake { err ->
                btnConnectUsb.isEnabled = true
                Toast.makeText(this, err, Toast.LENGTH_SHORT).show()
            }
        }

        findViewById<View>(R.id.btnRefreshPeers).setOnClickListener {
            renderPeers()
        }

        btnReadinessAction.setOnClickListener {
            if (!isDeveloperOptionsEnabledNow()) {
                openAboutPhoneSettings()
            } else {
                try {
                    startActivity(Intent(Settings.ACTION_APPLICATION_DEVELOPMENT_SETTINGS))
                } catch (_: Exception) {
                    startActivity(Intent(Settings.ACTION_SETTINGS))
                }
            }
        }

        findViewById<Button>(R.id.btnOpenAboutPhone).setOnClickListener {
            openAboutPhoneSettings()
        }

        findViewById<Button>(R.id.btnOpenDevOptions).setOnClickListener {
            waitingForDevOptionsReturn = true
            openDeveloperOptions()
        }

        findViewById<View>(R.id.btnPermNotif).setOnClickListener {
            startActivity(Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS))
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N) {
                NotificationListenerService.requestRebind(
                    ComponentName(this, MacBridgeNotificationListener::class.java)
                )
            }
        }

        findViewById<View>(R.id.btnPermCalls).setOnClickListener {
            val granted = ContextCompat.checkSelfPermission(
                this,
                Manifest.permission.READ_PHONE_STATE
            ) == PackageManager.PERMISSION_GRANTED
            if (granted) {
                Toast.makeText(this, "Call State Access is active", Toast.LENGTH_SHORT).show()
            } else {
                callPermissionLauncher.launch(Manifest.permission.READ_PHONE_STATE)
            }
        }

        findViewById<View>(R.id.btnPermContacts).setOnClickListener {
            val granted = ContextCompat.checkSelfPermission(
                this,
                Manifest.permission.READ_CONTACTS
            ) == PackageManager.PERMISSION_GRANTED
            if (granted) {
                Toast.makeText(this, "Contact Caller ID is active", Toast.LENGTH_SHORT).show()
            } else {
                contactsPermissionLauncher.launch(Manifest.permission.READ_CONTACTS)
            }
        }

        findViewById<View>(R.id.btnPermBattery).setOnClickListener {
            try {
                startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
            } catch (_: Exception) {
                startActivity(
                    Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS).apply {
                        data = Uri.fromParts("package", packageName, null)
                    }
                )
            }
        }

        findViewById<View>(R.id.btnOpenAppInfo).setOnClickListener {
            startActivity(
                Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS).apply {
                    data = Uri.fromParts("package", packageName, null)
                }
            )
        }

        findViewById<Button>(R.id.btnDisconnect).setOnClickListener {
            bridgeService?.terminateSession(notifyPeer = true)
        }

        startAnimations()

        val svcIntent = Intent(this, BridgeService::class.java)
        ContextCompat.startForegroundService(this, svcIntent)
        bindService(svcIntent, serviceConnection, Context.BIND_AUTO_CREATE)

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) {
            notificationPermissionLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
        }

        handleShareIntent(intent)
    }

    override fun onStart() {
        super.onStart()
        val filter = IntentFilter().apply {
            addAction(BridgeService.ACTION_STATE_CHANGED)
            addAction(BridgeService.ACTION_PEERS_UPDATED)
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            registerReceiver(stateReceiver, filter, RECEIVER_NOT_EXPORTED)
        } else {
            @Suppress("UnspecifiedRegisterReceiverFlag")
            registerReceiver(stateReceiver, filter)
        }
    }

    override fun onStop() {
        super.onStop()
        try {
            unregisterReceiver(stateReceiver)
        } catch (_: Exception) {
        }
    }

    override fun onPause() {
        isActivityResumed = false
        bridgeService?.setAppOnScreen1(false)
        super.onPause()
    }

    override fun onResume() {
        super.onResume()
        isActivityResumed = true
        updatePermissionPills()
        updateScreen1ReadinessCard()
        val svc = bridgeService ?: return
        svc.setAppOnScreen1(true)
        if (waitingForDevOptionsReturn) {
            waitingForDevOptionsReturn = false
            val peer = pendingPeerAfterAdb
            if (peer != null && svc.isWirelessAdbEnabled()) {
                pendingPeerAfterAdb = null
                cardWirelessAdbGuide.visibility = View.GONE
                svc.initiateHandshakeWithPeer(peer) { err ->
                    Toast.makeText(this, err, Toast.LENGTH_SHORT).show()
                }
            }
        }
        renderState()
        renderPeers()
    }

    override fun onDestroy() {
        isActivityResumed = false
        bridgeService?.setAppOnScreen1(false)
        chargeOnlyDialog?.dismiss()
        chargeOnlyDialog = null
        timerHandler.removeCallbacks(sessionTimerRunnable)
        timerHandler.removeCallbacks(pinCountdownRunnable)
        timerHandler.removeCallbacks(hideStatusRunnable)
        pulseAnimator?.cancel()
        scanAnimator?.cancel()
        if (bound) {
            unbindService(serviceConnection)
            bound = false
        }
        super.onDestroy()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        if (intent.getBooleanExtra("adb_connected", false)) {
            bridgeService?.clearAdbGuideRequested()
            renderState()
        }
        handleShareIntent(intent)
    }

    private fun startAnimations() {
        pulseAnimator = ObjectAnimator.ofPropertyValuesHolder(
            handshakeRing,
            PropertyValuesHolder.ofFloat(View.SCALE_X, 1f, 1.08f, 1f),
            PropertyValuesHolder.ofFloat(View.SCALE_Y, 1f, 1.08f, 1f),
            PropertyValuesHolder.ofFloat(View.ALPHA, 1f, 0.72f, 1f)
        ).apply {
            duration = 1200L
            repeatCount = ObjectAnimator.INFINITE
            start()
        }

        scanAnimator = ObjectAnimator.ofFloat(dotScanning, View.ALPHA, 1f, 0.25f, 1f).apply {
            duration = 1100L
            repeatCount = ObjectAnimator.INFINITE
            start()
        }

        ObjectAnimator.ofFloat(dotConnLive, View.ALPHA, 1f, 0.35f, 1f).apply {
            duration = 1300L
            repeatCount = ObjectAnimator.INFINITE
            start()
        }
    }

    private fun showLivePopup(message: String, kind: String) {
        if (message.isBlank()) return
        lastLiveStatusKind = kind
        tvLiveStatusPopup.text = message
        val colorRes = when (kind) {
            "ok" -> R.color.accent_green
            "warn" -> R.color.warn_amber
            "error" -> R.color.danger_red
            else -> R.color.text_primary
        }
        tvLiveStatusPopup.setTextColor(ContextCompat.getColor(this, colorRes))
        tvLiveStatusPopup.visibility = View.VISIBLE
        tvLiveStatusPopup.animate().alpha(1f).setDuration(180L).start()
        timerHandler.removeCallbacks(hideStatusRunnable)
        timerHandler.postDelayed(hideStatusRunnable, if (kind == "error") 5000L else 3200L)
    }

    private fun renderState() {
        val svc = bridgeService ?: return
        val state = svc.machineState
        val mode = svc.selectedMode

        if (svc.liveStatusSeq > lastLiveStatusSeqShown) {
            lastLiveStatusSeqShown = svc.liveStatusSeq
            showLivePopup(svc.liveStatusText, svc.liveStatusKind)
        }

        tvStatus.text = state
        val isGreen = state == BridgeService.STATE_DASHBOARD ||
            state == BridgeService.STATE_CONNECTION_CONFIRMED ||
            state == BridgeService.STATE_HANDSHAKING
        pillState.setBackgroundResource(if (isGreen) R.drawable.bg_pill_active else R.drawable.bg_pill_muted)
        dotHeader.setBackgroundResource(if (isGreen) R.drawable.bg_dot_green else R.drawable.bg_dot_muted)
        tvStatus.setTextColor(
            ContextCompat.getColor(this, if (isGreen) R.color.accent_green else R.color.text_muted)
        )

        // Handshake overlay
        if (state == BridgeService.STATE_CONNECTION_CONFIRMED || state == BridgeService.STATE_HANDSHAKING) {
            viewHandshake.visibility = View.VISIBLE
            tvHandshakeTitle.text = "Connection Made — Shaking Hands…"
            tvHandshakeSub.text = if (state == BridgeService.STATE_CONNECTION_CONFIRMED) {
                "Verified ${svc.activePeerName.ifBlank { "Mac" }}"
            } else {
                "Exchanging local session token over link"
            }
        } else {
            viewHandshake.visibility = View.GONE
        }

        // Mandatory 6-Digit PIN Gate overlay (Screen 1 Wi-Fi security wall)
        val showPin = svc.pinChallengeActive &&
            state !in setOf(BridgeService.STATE_CONNECTION_CONFIRMED, BridgeService.STATE_HANDSHAKING, BridgeService.STATE_DASHBOARD)
        if (showPin) {
            viewPinGate.visibility = View.VISIBLE
            tvPinPeerPrompt.text = "Enter the 6-digit PIN shown on ${svc.pinPeerName.ifBlank { "your Mac" }} to unlock this session."
            if (svc.pinError.isNotBlank()) {
                tvPinError.text = svc.pinError
                tvPinError.visibility = View.VISIBLE
            } else {
                tvPinError.visibility = View.GONE
            }
            timerHandler.removeCallbacks(pinCountdownRunnable)
            timerHandler.post(pinCountdownRunnable)
        } else {
            timerHandler.removeCallbacks(pinCountdownRunnable)
            viewPinGate.visibility = View.GONE
        }

        if (state == BridgeService.STATE_DASHBOARD) {
            viewScreen1.visibility = View.GONE
            viewDashboard.visibility = View.VISIBLE
            tvActiveEndpoint.text = "Connected to ${svc.activePeerName.ifBlank { "Mac" }}"
            tvActiveModeBadge.text = mode.uppercase()
            tvActiveSub.text = "Synced · Low latency"
            tvInfoEndpoint.text = if (mode == "usb") {
                "USB Tunnel (8767 → 8765)"
            } else {
                "${svc.activePeerIp}:${svc.sessionStore.getPort()}"
            }
            switchNotifSync.isChecked = svc.sessionStore.isNotificationsSyncEnabled()
            switchCallsSync.isChecked = svc.sessionStore.isCallsSyncEnabled()

            // Guided Wireless Debugging & Pair banner EXCLUSIVELY on Screen 2 (Dashboard)
            val devOptsOn = svc.isDeveloperOptionsEnabled()
            val wirelessAdbOn = svc.isWirelessAdbEnabled()
            val needDashAdbGuide = mode != "usb" && (!wirelessAdbOn || svc.adbGuideRequested)
            if (needDashAdbGuide && !devOptsOn) {
                cardUnlockDevOptions.visibility = View.VISIBLE
                cardWirelessAdbGuide.visibility = View.GONE
            } else if (needDashAdbGuide) {
                cardUnlockDevOptions.visibility = View.GONE
                cardWirelessAdbGuide.visibility = View.VISIBLE
            } else {
                cardUnlockDevOptions.visibility = View.GONE
                cardWirelessAdbGuide.visibility = View.GONE
            }

            timerHandler.removeCallbacks(sessionTimerRunnable)
            timerHandler.post(sessionTimerRunnable)
            updatePermissionPills()
            return
        }

        timerHandler.removeCallbacks(sessionTimerRunnable)
        cardUnlockDevOptions.visibility = View.GONE
        cardWirelessAdbGuide.visibility = View.GONE
        viewDashboard.visibility = View.GONE
        viewScreen1.visibility = View.VISIBLE
        updateScreen1ReadinessCard()

        // Mode tabs
        listOf(
            btnModeUsb to "usb",
            btnModeWifi to "wifi"
        ).forEach { (tab, key) ->
            val active = key == mode
            tab.setBackgroundResource(if (active) R.drawable.bg_pill_active else 0)
            tab.setTextColor(
                ContextCompat.getColor(this, if (active) R.color.accent_green else R.color.text_muted)
            )
        }

        if (svc.usbFallbackNotice.isNotBlank()) {
            bannerUsbFallback.text = svc.usbFallbackNotice
            bannerUsbFallback.visibility = View.VISIBLE
        } else {
            bannerUsbFallback.visibility = View.GONE
        }

        if (mode == "usb") {
            panelUsb.visibility = View.VISIBLE
            panelWireless.visibility = View.GONE
            dotUsb.setBackgroundResource(if (svc.usbMacReachable) R.drawable.bg_dot_green else R.drawable.bg_dot_muted)
            if (!svc.physicalUsbAttached) {
                chargeOnlyDismissedForAttach = false
                chargeOnlyDialog?.dismiss()
                chargeOnlyDialog = null
            } else if (svc.usbChargeOnlyDetected && !chargeOnlyDismissedForAttach && chargeOnlyDialog == null) {
                showChargeOnlyDialog(svc)
            }
            when {
                svc.usbChecking -> {
                    tvUsbTitle.text = "Checking USB link…"
                    tvUsbSub.text = "Waiting for MacBook USB tunnel (:8767 → :8765)"
                }
                svc.usbMacReachable -> {
                    tvUsbTitle.text = svc.usbMacName
                    tvUsbSub.text = "Mutually visible — tap Connect via USB"
                }
                svc.physicalUsbAttached -> {
                    tvUsbTitle.text = "USB cable detected"
                    tvUsbSub.text = svc.usbWaitMessage.ifBlank {
                        "Waiting for LinkBridge on Mac (check USB debugging)"
                    }
                }
                else -> {
                    tvUsbTitle.text = "No USB Mac detected"
                    tvUsbSub.text = "Plug into Mac with USB debugging or switch to Wi-Fi"
                }
            }
            btnConnectUsb.isEnabled = svc.usbMacReachable
            btnConnectUsb.alpha = if (svc.usbMacReachable) 1f else 0.45f
        } else {
            panelUsb.visibility = View.GONE
            panelWireless.visibility = View.VISIBLE
            tvPeerListTitle.text = "DEVICES ON SAME WI-FI"
            tvScanningEmpty.text = "Searching for devices on the same Wi-Fi that have the LinkBridge app..."
        }
    }

    private fun renderPeers() {
        val svc = bridgeService ?: return
        val list = svc.getDiscoveredPeers()
        llPeerList.removeAllViews()

        if (list.isEmpty()) {
            llScanningEmpty.visibility = View.VISIBLE
            return
        }

        llScanningEmpty.visibility = View.GONE
        val inflater = LayoutInflater.from(this)
        for (peer in list) {
            val card = inflater.inflate(R.layout.item_peer_card, llPeerList, false)
            card.findViewById<TextView>(R.id.tvPeerName).text = peer.deviceName
            card.findViewById<TextView>(R.id.tvPeerSub).text = "${peer.ip} • Tap to connect"
            card.findViewById<TextView>(R.id.tvPeerBadge).text = peer.mode.uppercase()
            card.setOnClickListener {
                svc.requestPinPairingWithPeer(peer) { err ->
                    Toast.makeText(this, err, Toast.LENGTH_SHORT).show()
                }
            }
            llPeerList.addView(card)
        }
    }

    private fun showChargeOnlyDialog(svc: BridgeService) {
        val dlg = AlertDialog.Builder(this)
            .setTitle("USB Connection Needed")
            .setMessage("It is on Charge Only — your phone is not connected to your MacBook yet. Toggle this switch on to connect.")
            .setPositiveButton("USB Debugging") { _, _ ->
                chargeOnlyDismissedForAttach = true
                chargeOnlyDialog = null
                openDeveloperOptions()
            }
            .setNeutralButton("USB Preferences") { _, _ ->
                chargeOnlyDismissedForAttach = true
                chargeOnlyDialog = null
                openUsbPreferences()
            }
            .setNegativeButton("Dismiss") { _, _ ->
                chargeOnlyDismissedForAttach = true
                chargeOnlyDialog = null
            }
            .setOnDismissListener { chargeOnlyDialog = null }
            .create()
        chargeOnlyDialog = dlg
        dlg.show()
    }

    private fun openUsbPreferences() {
        val candidates = listOf(
            Intent("android.settings.USB_DETAILS"),
            Intent(Settings.ACTION_WIRELESS_SETTINGS),
            Intent(Settings.ACTION_SETTINGS)
        )
        for (candidate in candidates) {
            try {
                startActivity(candidate)
                return
            } catch (_: Exception) {
            }
        }
    }

    private fun openAboutPhoneSettings() {
        try {
            startActivity(Intent(Settings.ACTION_DEVICE_INFO_SETTINGS))
        } catch (_: Exception) {
            startActivity(Intent(Settings.ACTION_SETTINGS))
        }
    }

    private fun isDeveloperOptionsEnabledNow(): Boolean {
        return bridgeService?.isDeveloperOptionsEnabled() ?: try {
            Settings.Global.getInt(contentResolver, Settings.Global.DEVELOPMENT_SETTINGS_ENABLED, 0) == 1
        } catch (_: Exception) {
            false
        }
    }

    private fun isWirelessDebuggingEnabledNow(): Boolean {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.R) return false
        return bridgeService?.isWirelessAdbEnabled() ?: try {
            Settings.Global.getInt(contentResolver, "adb_wifi_enabled", 0) == 1
        } catch (_: Exception) {
            false
        }
    }

    private fun updateScreen1ReadinessCard() {
        val devOn = isDeveloperOptionsEnabledNow()
        val wifiDebugOn = isWirelessDebuggingEnabledNow()
        if (!devOn) {
            cardScreen1Readiness.setBackgroundResource(R.drawable.bg_guide_card)
            tvReadinessTitle.text = "Step 1 of 2 · Setup Needed"
            tvReadinessTitle.setTextColor(ContextCompat.getColor(this, R.color.warn_amber))
            tvReadinessBody.text = "Turn on Developer options — tap Build number 7 times in About device/tablet."
            btnReadinessAction.text = "Open About Device/Tablet"
            btnReadinessAction.visibility = View.VISIBLE
        } else if (!wifiDebugOn) {
            cardScreen1Readiness.setBackgroundResource(R.drawable.bg_guide_card)
            tvReadinessTitle.text = "Step 2 of 2 · Setup Needed"
            tvReadinessTitle.setTextColor(ContextCompat.getColor(this, R.color.warn_amber))
            tvReadinessBody.text = "Turn on Wireless debugging inside Developer options."
            btnReadinessAction.text = "Open Developer Options"
            btnReadinessAction.visibility = View.VISIBLE
        } else {
            cardScreen1Readiness.setBackgroundResource(R.drawable.bg_pill_active)
            tvReadinessTitle.text = "✓ Ready to connect!"
            tvReadinessTitle.setTextColor(ContextCompat.getColor(this, R.color.accent_green))
            tvReadinessBody.text = "Developer options and Wireless debugging are enabled. Select your Mac above to pair."
            btnReadinessAction.visibility = View.GONE
        }
    }

    private fun openDeveloperOptions() {
        val devEnabled = bridgeService?.isDeveloperOptionsEnabled() ?: try {
            Settings.Global.getInt(
                contentResolver,
                Settings.Global.DEVELOPMENT_SETTINGS_ENABLED,
                0
            ) == 1
        } catch (_: Exception) {
            false
        }
        if (!devEnabled) {
            cardUnlockDevOptions.visibility = View.VISIBLE
            cardWirelessAdbGuide.visibility = View.GONE
            openAboutPhoneSettings()
            return
        }
        // Jump directly to Wireless Debugging settings on Android 11+ OEMs,
        // falling back cleanly to Developer Options if a vendor ROM blocks the direct intent.
        val candidates = listOf(
            Intent("android.settings.WIFI_DEBUGGING_SETTINGS"),
            Intent(Intent.ACTION_MAIN).apply {
                setClassName("com.android.settings", "com.android.settings.SubSettings")
                putExtra(":settings:show_fragment", "com.android.settings.development.WirelessDebuggingFragment")
            },
            Intent(Settings.ACTION_APPLICATION_DEVELOPMENT_SETTINGS).apply {
                putExtra(":settings:fragment_args_key", "toggle_adb_wireless")
            },
            Intent(Settings.ACTION_APPLICATION_DEVELOPMENT_SETTINGS),
            Intent(Settings.ACTION_SETTINGS)
        )
        for (candidate in candidates) {
            try {
                startActivity(candidate)
                return
            } catch (_: Exception) {
            }
        }
    }

    private fun applyHealthPill(pill: TextView, active: Boolean) {
        pill.text = if (active) "Active" else "Enable"
        pill.setBackgroundResource(if (active) R.drawable.bg_pill_active else R.drawable.bg_pill_muted)
        pill.setTextColor(
            ContextCompat.getColor(this, if (active) R.color.accent_green else R.color.warn_amber)
        )
    }

    private fun updatePermissionPills() {
        val notifOk = NotificationManagerCompat.getEnabledListenerPackages(this).contains(packageName)
        applyHealthPill(tvNotifPill, notifOk)

        val callsOk = ContextCompat.checkSelfPermission(
            this,
            Manifest.permission.READ_PHONE_STATE
        ) == PackageManager.PERMISSION_GRANTED
        applyHealthPill(tvCallsPill, callsOk)

        val contactsOk = ContextCompat.checkSelfPermission(
            this,
            Manifest.permission.READ_CONTACTS
        ) == PackageManager.PERMISSION_GRANTED
        applyHealthPill(tvContactsPill, contactsOk)

        val pm = getSystemService(Context.POWER_SERVICE) as? PowerManager
        val batteryOk = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M && pm != null) {
            pm.isIgnoringBatteryOptimizations(packageName)
        } else {
            true
        }
        applyHealthPill(tvBatteryPill, batteryOk)
    }

    private fun handleShareIntent(shareIntent: Intent?) {
        val action = shareIntent?.action ?: return
        val uris = mutableListOf<Uri>()
        if (action == Intent.ACTION_SEND) {
            @Suppress("DEPRECATION")
            (shareIntent.getParcelableExtra<Parcelable>(Intent.EXTRA_STREAM) as? Uri)?.let { uris.add(it) }
        } else if (action == Intent.ACTION_SEND_MULTIPLE) {
            @Suppress("DEPRECATION")
            shareIntent.getParcelableArrayListExtra<Parcelable>(Intent.EXTRA_STREAM)?.forEach {
                if (it is Uri) uris.add(it)
            }
        }
        if (uris.isNotEmpty()) {
            uploadUrisToMac(uris)
        }
    }

    private fun uploadUrisToMac(uris: List<Uri>) {
        val svc = bridgeService
        val store = svc?.sessionStore ?: SessionStore(this)
        val ip = store.getHostIp()
        val port = store.getPort()
        val sid = store.getSessionId()
        val tok = store.getLeaseToken()
        val selfDeviceId = store.getOrCreateDeviceId()
        if (ip.isBlank() || tok.isBlank()) {
            Toast.makeText(this, "Connect to Mac before sharing files", Toast.LENGTH_SHORT).show()
            return
        }

        uploadExecutor.execute {
            var uploaded = 0
            for (uri in uris) {
                try {
                    val name = queryFileName(uri)
                    val bytes = contentResolver.openInputStream(uri)?.use { it.readBytes() } ?: continue
                    val conn = (URL("http://$ip:$port/api/upload").openConnection() as HttpURLConnection).apply {
                        requestMethod = "POST"
                        connectTimeout = 5000
                        readTimeout = 15000
                        doOutput = true
                        setRequestProperty("Content-Type", "application/octet-stream")
                        setRequestProperty("X-Filename", name)
                        setRequestProperty("X-LinkBridge-Token", tok)
                        setRequestProperty("X-LinkBridge-Device-Id", selfDeviceId)
                        if (sid.isNotBlank()) {
                            setRequestProperty("X-Session-Id", sid)
                        }
                    }
                    conn.outputStream.use { it.write(bytes) }
                    if (conn.responseCode == 200) uploaded++
                    conn.disconnect()
                } catch (_: Exception) {
                }
            }
            runOnUiThread {
                Toast.makeText(
                    this,
                    if (uploaded > 0) "Sent to Mac Downloads" else "Upload failed",
                    Toast.LENGTH_SHORT
                ).show()
            }
        }
    }

    private fun queryFileName(uri: Uri): String {
        contentResolver.query(uri, null, null, null, null)?.use { c ->
            val idx = c.getColumnIndex(OpenableColumns.DISPLAY_NAME)
            if (idx >= 0 && c.moveToFirst()) return c.getString(idx)
        }
        return uri.lastPathSegment ?: "shared_file.bin"
    }
}
