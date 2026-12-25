package com.macbridge.companion

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.Manifest
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.hardware.usb.UsbManager
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.net.wifi.WifiManager
import android.os.Binder
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.provider.Settings
import android.telecom.TelecomManager
import android.util.Base64
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import org.json.JSONObject
import java.io.OutputStreamWriter
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.HttpURLConnection
import java.net.Inet4Address
import java.net.InetAddress
import java.net.NetworkInterface
import java.net.URL
import java.security.MessageDigest
import java.security.SecureRandom
import java.util.UUID
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

data class DiscoveredPeer(
    val deviceId: String,
    val deviceName: String,
    val ip: String,
    val port: Int,
    val mode: String,
    val lastSeenMs: Long
)

class BridgeService : Service() {
    inner class LocalBinder : Binder() {
        fun getService(): BridgeService = this@BridgeService
    }

    private val binder = LocalBinder()
    lateinit var sessionStore: SessionStore
        private set

    private val mainHandler = Handler(Looper.getMainLooper())
    private val ioExecutor = Executors.newCachedThreadPool()
    private var scheduler: ScheduledExecutorService? = null

    private val peers = ConcurrentHashMap<String, DiscoveredPeer>()
    private val running = AtomicBoolean(false)

    @Volatile
    var machineState: String = STATE_DISCOVERING
        private set

    @Volatile
    var selectedMode: String = "usb"
        private set

    @Volatile
    var usbMacReachable: Boolean = false
        private set

    @Volatile
    var usbChecking: Boolean = false
        private set

    @Volatile
    var physicalUsbAttached: Boolean = false
        private set

    @Volatile
    var usbWaitMessage: String = ""
        private set

    @Volatile
    var appOnScreen1: Boolean = false
        private set

    @Volatile
    private var nsdPresenceRegistered: Boolean = false

    @Volatile
    private var lastPingReplyMs: Long = 0L

    @Volatile
    var usbChargeOnlyDetected: Boolean = false
        private set

    @Volatile
    var usbDebuggingEnabled: Boolean = false
        private set

    fun setAppOnScreen1(visible: Boolean) {
        val prev = appOnScreen1
        appOnScreen1 = visible
        if (visible) {
            if (!prev && machineState in setOf(STATE_DISCOVERING, STATE_USB_CHECK, STATE_MODE_SELECT)) {
                registerNsdPresence()
                ioExecutor.execute { sendUdpBeacon() }
            } else if (!nsdPresenceRegistered && machineState in setOf(STATE_DISCOVERING, STATE_USB_CHECK, STATE_MODE_SELECT)) {
                registerNsdPresence()
            }
        } else {
            unregisterNsdPresence()
            if (prev) {
                ioExecutor.execute { sendUdpGoodbyeBeacon() }
            }
        }
    }

    fun isUsbDebuggingEnabled(): Boolean {
        return try {
            Settings.Global.getInt(contentResolver, Settings.Global.ADB_ENABLED, 0) == 1
        } catch (_: Exception) {
            false
        }
    }

    private fun updateUsbDataMode(intent: Intent? = null) {
        val usbIntent = intent ?: try {
            registerReceiver(null, IntentFilter(ACTION_USB_STATE))
        } catch (_: Exception) {
            null
        }
        val connected = usbIntent?.getBooleanExtra("connected", false) == true ||
            usbIntent?.getBooleanExtra("configured", false) == true
        val hasData = usbIntent?.getBooleanExtra("mtp", false) == true ||
            usbIntent?.getBooleanExtra("ptp", false) == true ||
            usbIntent?.getBooleanExtra("adb", false) == true ||
            usbIntent?.getBooleanExtra("rndis", false) == true
        val adbOn = isUsbDebuggingEnabled()
        physicalUsbAttached = connected
        usbDebuggingEnabled = adbOn
        usbChargeOnlyDetected = connected && (!hasData || !adbOn)
    }

    @Volatile
    var liveStatusText: String = "Searching for device..."
        private set

    @Volatile
    var liveStatusKind: String = "info"
        private set

    @Volatile
    var liveStatusSeq: Long = 1L
        private set

    private fun setLiveStatus(message: String, kind: String = "info") {
        if (liveStatusText != message || liveStatusKind != kind) {
            liveStatusText = message
            liveStatusKind = kind
            liveStatusSeq += 1L
        }
        notifyStateChanged()
    }

    @Volatile
    private var usbModeUserLocked: Boolean = false

    private val usbPreflightRunning = AtomicBoolean(false)

    @Volatile
    var usbMacName: String = "Mac"
        private set

    @Volatile
    var usbFallbackNotice: String = ""
        private set

    @Volatile
    var activePeerName: String = ""
        private set

    @Volatile
    var activePeerIp: String = ""
        private set

    @Volatile
    var activePeerDeviceId: String = ""
        private set

    @Volatile
    var activeSessionId: String = ""
        private set

    @Volatile
    var sessionStartedAtMs: Long = 0L
        private set

    @Volatile
    var activeToken: String = ""
        private set

    // RAM-only pending 6-digit PIN challenge (never written to disk)
    @Volatile var pinChallengeActive: Boolean = false
        private set
    @Volatile var pinChallengeId: String = ""
        private set
    @Volatile var pinPeerName: String = ""
        private set
    @Volatile var pinMacIp: String = ""
        private set
    @Volatile var pinMacPort: Int = BRIDGE_PORT
        private set
    @Volatile var pinMode: String = "wifi"
        private set
    @Volatile var pinExpiresAtMs: Long = 0L
        private set
    @Volatile var pinError: String = ""
        private set
    @Volatile var adbGuideRequested: Boolean = false
        private set

    @Volatile
    private var lastHeartbeatMs: Long = 0L

    @Volatile
    private var consecutiveHeartbeatMisses: Int = 0

    private val secureRandom = SecureRandom()
    private val usbStateReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            if (intent?.action == ACTION_USB_STATE) {
                updateUsbDataMode(intent)
                val connected = physicalUsbAttached
                if (!connected && selectedMode == "usb" && machineState in setOf(
                        STATE_CONNECTION_CONFIRMED,
                        STATE_HANDSHAKING,
                        STATE_DASHBOARD
                    )
                ) {
                    terminateSession(notifyPeer = false)
                    setLiveStatus("USB cable unplugged — session wiped", "warn")
                    return
                }
                if (connected && machineState == STATE_MODE_SELECT && selectedMode == "usb" && !usbMacReachable) {
                    probeUsbQuietly()
                }
                notifyStateChanged()
            }
        }
    }

    private var udpListenSocket: DatagramSocket? = null
    private var multicastLock: WifiManager.MulticastLock? = null
    private var nsdManager: NsdManager? = null
    private var nsdRegListener: NsdManager.RegistrationListener? = null
    private var nsdDiscListener: NsdManager.DiscoveryListener? = null

    private lateinit var pairingServer: PairingServer

    override fun onCreate() {
        super.onCreate()
        sessionStore = SessionStore(this)
        // Strict no-auto-skip rule: fresh service start always begins cleanly on Screen 1
        sessionStore.clearSession()

        createNotificationChannel()
        val notification = NotificationCompat.Builder(this, CHANNEL_ID)
            .setContentTitle("LinkBridge")
            .setContentText("Local continuity service ready")
            .setSmallIcon(android.R.drawable.stat_sys_data_bluetooth)
            .setOngoing(true)
            .build()
        startForeground(NOTIF_ID, notification)

        pairingServer = PairingServer(
            port = BRIDGE_PORT,
            deviceIdProvider = { sessionStore.getOrCreateDeviceId() },
            stateProvider = { machineState },
            appOnScreen1Provider = {
                appOnScreen1 && machineState in setOf(STATE_DISCOVERING, STATE_USB_CHECK, STATE_MODE_SELECT)
            },
            onHandshakeInitiate = { body, remoteIp -> handleIncomingHandshakeInit(body, remoteIp) },
            onPinChallenge = { body, remoteIp -> handleIncomingPinChallenge(body, remoteIp) },
            onHandshakeConfirm = { body, headers, remoteIp -> handleIncomingHandshakeConfirm(body, headers, remoteIp) },
            onHeartbeat = { body, headers, remoteIp -> handleIncomingHeartbeat(body, headers, remoteIp) },
            onTerminate = { body, headers, remoteIp -> handleIncomingTerminate(body, headers, remoteIp) },
            onCallAction = { body, headers, remoteIp -> handleIncomingCallAction(body, headers, remoteIp) },
            onAdbGuide = { body, headers, remoteIp -> handleIncomingAdbGuide(body, headers, remoteIp) }
        )
        pairingServer.start()

        try {
            val usbFilter = IntentFilter(ACTION_USB_STATE)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                registerReceiver(usbStateReceiver, usbFilter, RECEIVER_EXPORTED)
            } else {
                @Suppress("UnspecifiedRegisterReceiverFlag")
                registerReceiver(usbStateReceiver, usbFilter)
            }
        } catch (_: Exception) {
        }
        updateUsbDataMode(null)

        running.set(true)
        acquireMulticastLock()
        startUdpListener()
        startNsd()
        startScheduler()
        runUsbPreflight(userInitiated = false)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int = START_STICKY

    override fun onBind(intent: Intent?): IBinder = binder

    override fun onTaskRemoved(rootIntent: Intent?) {
        setAppOnScreen1(false)
        terminateSession(notifyPeer = true)
        super.onTaskRemoved(rootIntent)
    }

    override fun onDestroy() {
        setAppOnScreen1(false)
        running.set(false)
        scheduler?.shutdownNow()
        if (activeSessionId.isNotBlank() || pinChallengeActive) {
            terminateSession(notifyPeer = true)
        } else {
            clearPinChallenge()
            peers.clear()
            sessionStore.clearSession()
        }
        try {
            unregisterReceiver(usbStateReceiver)
        } catch (_: Exception) {
        }
        try {
            udpListenSocket?.close()
        } catch (_: Exception) {
        }
        stopNsd()
        releaseMulticastLock()
        pairingServer.stop()
        super.onDestroy()
    }

    fun getDiscoveredPeers(): List<DiscoveredPeer> {
        val now = System.currentTimeMillis()
        val iter = peers.entries.iterator()
        while (iter.hasNext()) {
            if (now - iter.next().value.lastSeenMs > PEER_STALE_MS) {
                iter.remove()
            }
        }
        return peers.values.toList()
    }

    private fun generateSessionToken(): String {
        val bytes = ByteArray(32)
        secureRandom.nextBytes(bytes)
        return Base64.encodeToString(bytes, Base64.URL_SAFE or Base64.NO_WRAP or Base64.NO_PADDING)
    }

    private fun normalizeIp(ip: String): String {
        val clean = ip.trim().removePrefix("::ffff:")
        return if (clean == "::1" || clean == "0:0:0:0:0:0:0:1") "127.0.0.1" else clean
    }

    private fun constantTimeEquals(a: String, b: String): Boolean {
        if (a.isEmpty() || b.isEmpty()) return false
        return MessageDigest.isEqual(a.toByteArray(Charsets.UTF_8), b.toByteArray(Charsets.UTF_8))
    }

    private fun authorizeRequest(
        headers: Map<String, String>,
        remoteIp: String,
        allowPreDashboard: Boolean = false
    ): Pair<Boolean, String> {
        val reqToken = headers["x-linkbridge-token"]?.trim().orEmpty()
        val reqDeviceId = headers["x-linkbridge-device-id"]?.trim().orEmpty()
        if (reqToken.isBlank() || reqDeviceId.isBlank()) {
            return false to "Missing session credentials"
        }
        val expectedSid = activeSessionId
        val expectedTok = activeToken
        val expectedDev = activePeerDeviceId
        val expectedIp = normalizeIp(activePeerIp)
        if (expectedSid.isBlank() || expectedTok.isBlank() || expectedDev.isBlank()) {
            return false to "No active locked session"
        }
        if (!allowPreDashboard && machineState != STATE_DASHBOARD) {
            return false to "Session handshake not complete"
        }
        val ok = constantTimeEquals(reqToken, expectedTok) &&
            constantTimeEquals(reqDeviceId, expectedDev) &&
            normalizeIp(remoteIp) == expectedIp
        return if (ok) true to "" else false to "Forbidden: request does not match active locked session"
    }

    fun isPhysicalUsbAttached(): Boolean {
        return try {
            val sticky = registerReceiver(null, IntentFilter(ACTION_USB_STATE))
            val connected = sticky?.getBooleanExtra("connected", false) == true ||
                sticky?.getBooleanExtra("configured", false) == true
            if (connected) return true
            val mgr = getSystemService(Context.USB_SERVICE) as? UsbManager
            mgr?.accessoryList?.isNotEmpty() == true
        } catch (_: Exception) {
            false
        }
    }

    fun isDeveloperOptionsEnabled(): Boolean {
        return try {
            Settings.Global.getInt(
                contentResolver,
                Settings.Global.DEVELOPMENT_SETTINGS_ENABLED,
                0
            ) == 1
        } catch (_: Exception) {
            false
        }
    }

    fun setMode(mode: String) {
        if (machineState == STATE_DASHBOARD) return
        if (mode == "usb") {
            usbModeUserLocked = true
            selectedMode = "usb"
            usbFallbackNotice = ""
            usbWaitMessage = ""
            machineState = STATE_MODE_SELECT
            setLiveStatus("Searching for device over USB...", "info")
            runUsbPreflight(userInitiated = true)
            return
        }
        usbModeUserLocked = false
        usbWaitMessage = ""
        selectedMode = "wifi"
        usbFallbackNotice = ""
        machineState = STATE_MODE_SELECT
        setLiveStatus("Searching for Mac on Wi-Fi...", "info")
    }

    private fun probeUsbQuietly() {
        if (!usbPreflightRunning.compareAndSet(false, true)) return
        ioExecutor.execute {
            try {
                val (ok, resp) = httpJson("http://127.0.0.1:$USB_REVERSE_PORT/health", "GET", null, 1000)
                if (ok && resp.optBoolean("ok", false) && resp.optString("role") == "mac") {
                    usbMacReachable = true
                    usbMacName = resp.optString("device_name", "Mac").ifBlank { "Mac" }
                    usbWaitMessage = ""
                    usbFallbackNotice = ""
                    setLiveStatus("USB ready — tap Connect via USB", "ok")
                }
            } finally {
                usbPreflightRunning.set(false)
            }
        }
    }

    fun runUsbPreflight(userInitiated: Boolean = false) {
        if (machineState == STATE_CONNECTION_CONFIRMED ||
            machineState == STATE_HANDSHAKING ||
            machineState == STATE_DASHBOARD
        ) return

        if (userInitiated) {
            usbModeUserLocked = true
            selectedMode = "usb"
            usbFallbackNotice = ""
            usbWaitMessage = ""
        }
        if (!usbPreflightRunning.compareAndSet(false, true)) return

        usbChecking = true
        machineState = STATE_USB_CHECK
        setLiveStatus("Checking USB connection...", "info")

        ioExecutor.execute {
            try {
                updateUsbDataMode(null)
                var reached = false
                var reachedName = "Mac"
                val delays = longArrayOf(0L, 500L, 800L, 1200L)
                for (delayMs in delays) {
                    if (delayMs > 0L) {
                        try {
                            Thread.sleep(delayMs)
                        } catch (_: InterruptedException) {
                            break
                        }
                    }
                    if (!running.get() || (!userInitiated && selectedMode != "usb" && machineState != STATE_USB_CHECK)) {
                        break
                    }
                    val (ok, resp) = httpJson("http://127.0.0.1:$USB_REVERSE_PORT/health", "GET", null, 1200)
                    if (ok && resp.optBoolean("ok", false) && resp.optString("role") == "mac") {
                        reached = true
                        reachedName = resp.optString("device_name", "Mac").ifBlank { "Mac" }
                        break
                    }
                }

                // Re-check physical USB state after retry window
                physicalUsbAttached = isPhysicalUsbAttached()
                if (reached) {
                    usbMacReachable = true
                    usbMacName = reachedName
                    selectedMode = "usb"
                    usbFallbackNotice = ""
                    usbWaitMessage = ""
                    liveStatusText = "USB ready — tap Connect via USB"
                    liveStatusKind = "ok"
                    liveStatusSeq += 1L
                } else {
                    usbMacReachable = false
                    if (physicalUsbAttached) {
                        // Cable is physically attached — do NOT snap back to Wi-Fi
                        selectedMode = "usb"
                        usbFallbackNotice = ""
                        usbWaitMessage = "USB cable connected — waiting for Allow USB debugging / Mac app."
                        liveStatusText = "Waiting for Allow USB debugging..."
                        liveStatusKind = "warn"
                        liveStatusSeq += 1L
                    } else if (!usbModeUserLocked || userInitiated) {
                        // Confirmed retry returned zero USB devices
                        usbModeUserLocked = false
                        usbWaitMessage = ""
                        selectedMode = "wifi"
                        usbFallbackNotice = "No USB device connected — moving to Wi-Fi"
                        liveStatusText = "No USB device — moving to Wi-Fi"
                        liveStatusKind = "info"
                        liveStatusSeq += 1L
                    }
                }
                machineState = STATE_MODE_SELECT
            } finally {
                usbChecking = false
                usbPreflightRunning.set(false)
                notifyStateChanged()
            }
        }
    }

    fun isWirelessAdbEnabled(): Boolean {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.R) return false
        return try {
            Settings.Global.getInt(contentResolver, "adb_wifi_enabled", 0) == 1
        } catch (_: Exception) {
            false
        }
    }

    fun getReadinessFlags(): JSONObject {
        val devOpts = isDeveloperOptionsEnabled()
        val usbDebug = isUsbDebuggingEnabled()
        val wifiDebug = isWirelessAdbEnabled()
        val ready = devOpts && wifiDebug
        return JSONObject()
            .put("dev_options", devOpts)
            .put("usb_debug", usbDebug)
            .put("wifi_debug", wifiDebug)
            .put("ready", ready)
    }

    fun initiateUsbHandshake(onError: (String) -> Unit) {
        if (!usbMacReachable) {
            onError("Mac not reachable over USB yet.")
            return
        }
        initiateHandshake("127.0.0.1", USB_REVERSE_PORT, usbMacName, "usb", onError)
    }

    fun initiateHandshakeWithPeer(peer: DiscoveredPeer, onError: (String) -> Unit) {
        // Strict Wi-Fi Security Wall: never bypass 6-digit PIN gate on Wi-Fi
        requestPinPairingWithPeer(peer, onError)
    }

    fun requestPinPairingWithPeer(peer: DiscoveredPeer, onError: (String) -> Unit) {
        val activeMode = selectedMode.takeIf { it != "usb" } ?: "wifi"
        setLiveStatus("Requesting 6-digit PIN from ${peer.deviceName}...", "info")
        ioExecutor.execute {
            val body = JSONObject()
                .put("peer_name", Build.MODEL)
                .put("peer_device_id", sessionStore.getOrCreateDeviceId())
                .put("peer_port", BRIDGE_PORT)
                .put("mode", activeMode)
            val (ok, resp) = httpJson(
                "http://${peer.ip}:${peer.port}/handshake/pin/request",
                "POST",
                body,
                3000
            )
            if (!ok || !resp.optBoolean("ok", false)) {
                val err = resp.optString("error", "Connection failed — tap to retry")
                setLiveStatus("Connection failed — tap to retry", "error")
                mainHandler.post { onError(err) }
                return@execute
            }
            val cid = resp.optString("challenge_id", "")
            val expiresIn = resp.optInt("expires_in", 60).coerceIn(10, 120)
            pinChallengeActive = true
            pinChallengeId = cid
            pinPeerName = resp.optString("device_name", peer.deviceName).ifBlank { peer.deviceName }
            pinMacIp = normalizeIp(peer.ip)
            pinMacPort = peer.port
            pinMode = activeMode
            pinExpiresAtMs = System.currentTimeMillis() + (expiresIn * 1000L)
            pinError = ""
            setLiveStatus("Enter the 6-digit PIN shown on $pinPeerName", "info")
        }
    }

    private fun handleIncomingPinChallenge(body: JSONObject, remoteIp: String): JSONObject {
        if (activeSessionId.isNotBlank() ||
            machineState !in setOf(STATE_DISCOVERING, STATE_USB_CHECK, STATE_MODE_SELECT)
        ) {
            return JSONObject().put("ok", false).put("error", "Unauthorized: session already locked")
        }
        val cid = body.optString("challenge_id", "").trim()
        val mode = body.optString("mode", "wifi")
        if (cid.isBlank() || mode == "usb") {
            return JSONObject().put("ok", false).put("error", "Invalid PIN challenge")
        }
        val expiresIn = body.optInt("expires_in", 60).coerceIn(10, 120)
        pinChallengeActive = true
        pinChallengeId = cid
        pinPeerName = body.optString("peer_name", "Mac").ifBlank { "Mac" }
        pinMacIp = normalizeIp(remoteIp)
        pinMacPort = body.optInt("peer_port", BRIDGE_PORT)
        pinMode = mode
        pinExpiresAtMs = System.currentTimeMillis() + (expiresIn * 1000L)
        pinError = ""
        setLiveStatus("Enter the 6-digit PIN shown on $pinPeerName", "info")
        return JSONObject().put("ok", true)
    }

    fun clearPinChallenge() {
        pinChallengeActive = false
        pinChallengeId = ""
        pinPeerName = ""
        pinMacIp = ""
        pinMacPort = BRIDGE_PORT
        pinMode = "wifi"
        pinExpiresAtMs = 0L
        pinError = ""
    }

    fun cancelPinChallenge() {
        clearPinChallenge()
        setLiveStatus("PIN verification cancelled", "info")
    }

    fun submitPinVerification(rawPin: String, onResult: (Boolean, String) -> Unit) {
        val pin = rawPin.filter { it.isDigit() }
        if (!pinChallengeActive || pinChallengeId.isBlank()) {
            mainHandler.post { onResult(false, "PIN challenge expired — select Mac again.") }
            return
        }
        if (System.currentTimeMillis() > pinExpiresAtMs) {
            clearPinChallenge()
            notifyStateChanged()
            mainHandler.post { onResult(false, "PIN expired — select Mac again.") }
            return
        }
        if (pin.length != 6) {
            pinError = "Enter all 6 digits."
            notifyStateChanged()
            mainHandler.post { onResult(false, "Enter all 6 digits.") }
            return
        }

        val cid = pinChallengeId
        val ip = pinMacIp
        val port = pinMacPort
        val mode = pinMode
        val fallbackName = pinPeerName

        ioExecutor.execute {
            val body = JSONObject()
                .put("challenge_id", cid)
                .put("pin", pin)
                .put("peer_device_id", sessionStore.getOrCreateDeviceId())
                .put("peer_name", Build.MODEL)
            val (ok, resp) = httpJson("http://$ip:$port/handshake/pin/verify", "POST", body, 3500)
            if (!ok || !resp.optBoolean("ok", false)) {
                val err = resp.optString("error", "Incorrect PIN — try again")
                pinError = err
                if (err.contains("expired", true) || err.contains("reset", true)) {
                    clearPinChallenge()
                }
                setLiveStatus(err, "error")
                mainHandler.post { onResult(false, err) }
                return@execute
            }

            val sid = resp.optString("session_id", "")
            val tok = resp.optString("token", "")
            val resolvedName = resp.optString("device_name", fallbackName).ifBlank { fallbackName }
            val peerDeviceId = resp.optString("device_id", "").ifBlank { ip }
            clearPinChallenge()
            enterConfirmedAndHandshake(
                sid = sid,
                tok = tok,
                mode = mode,
                peerIp = ip,
                peerPort = port,
                peerName = resolvedName,
                peerDeviceId = peerDeviceId,
                confirmUrl = "http://$ip:$port/handshake/confirm"
            )
            mainHandler.post { onResult(true, "Verified!") }
        }
    }

    fun clearAdbGuideRequested() {
        adbGuideRequested = false
        notifyStateChanged()
    }

    private fun handleIncomingAdbGuide(
        body: JSONObject,
        headers: Map<String, String>,
        remoteIp: String
    ): JSONObject {
        val (authOk, authErr) = authorizeRequest(headers, remoteIp)
        if (!authOk) {
            return JSONObject().put("ok", false).put("error", authErr)
        }
        adbGuideRequested = true
        setLiveStatus("Open Wireless debugging → Pair device with QR code / pairing code", "warn")
        return JSONObject().put("ok", true)
    }

    private fun initiateHandshake(
        targetIp: String,
        targetPort: Int,
        peerName: String,
        mode: String,
        onError: (String) -> Unit
    ) {
        machineState = STATE_CONNECTING
        val modeLabel = if (mode == "usb") "USB" else "Wi-Fi"
        setLiveStatus("Connecting over $modeLabel...", "info")

        ioExecutor.execute {
            val sid = UUID.randomUUID().toString()
            val tok = generateSessionToken()
            val localIp = if (mode == "usb") "127.0.0.1" else getLocalIpv4()
            val body = JSONObject()
                .put("session_id", sid)
                .put("token", tok)
                .put("peer_name", Build.MODEL)
                .put("peer_device_id", sessionStore.getOrCreateDeviceId())
                .put("peer_ip", localIp)
                .put("peer_port", BRIDGE_PORT)
                .put("mode", mode)

            val (ok, resp) = httpJson("http://$targetIp:$targetPort/handshake/initiate", "POST", body, 3000)
            if (!ok || !resp.optBoolean("ok", false)) {
                machineState = STATE_MODE_SELECT
                setLiveStatus("Connection failed — tap to retry", "error")
                mainHandler.post { onError(resp.optString("error", "Connection failed — tap to retry")) }
                return@execute
            }

            val resolvedName = resp.optString("device_name", peerName).ifBlank { peerName }
            val peerDeviceId = resp.optString("device_id", "").ifBlank { targetIp }
            enterConfirmedAndHandshake(
                sid = sid,
                tok = tok,
                mode = mode,
                peerIp = targetIp,
                peerPort = targetPort,
                peerName = resolvedName,
                peerDeviceId = peerDeviceId,
                confirmUrl = "http://$targetIp:$targetPort/handshake/confirm"
            )
        }
    }

    private fun handleIncomingHandshakeInit(body: JSONObject, remoteIp: String): JSONObject {
        if (activeSessionId.isNotBlank() ||
            machineState !in setOf(STATE_DISCOVERING, STATE_USB_CHECK, STATE_MODE_SELECT)
        ) {
            return JSONObject()
                .put("ok", false)
                .put("http_status", 403)
                .put("error", "Forbidden: device is already locked in an active session")
        }

        val peerDeviceId = body.optString("peer_device_id", "").trim()
        if (peerDeviceId.isBlank()) {
            return JSONObject()
                .put("ok", false)
                .put("http_status", 403)
                .put("error", "Missing peer_device_id")
        }

        val sid = body.optString("session_id", UUID.randomUUID().toString())
        val rawTok = body.optString("token", "").trim()
        val tok = if (rawTok.length >= 16) rawTok else generateSessionToken()
        val mode = body.optString("mode", "wifi")
        val normRemoteIp = normalizeIp(remoteIp)
        // Strict Wi-Fi Security Wall: direct /handshake/initiate is ONLY permitted over USB loopback!
        if (mode != "usb" || normRemoteIp != "127.0.0.1") {
            return JSONObject()
                .put("ok", false)
                .put("error", "Unauthorized: Wi-Fi pairing requires 6-digit PIN verification")
        }
        val peerName = body.optString("peer_name", "Mac").ifBlank { "Mac" }
        val peerPort = USB_REVERSE_PORT
        val peerIp = "127.0.0.1"

        enterConfirmedAndHandshake(
            sid = sid,
            tok = tok,
            mode = mode,
            peerIp = peerIp,
            peerPort = peerPort,
            peerName = peerName,
            peerDeviceId = peerDeviceId,
            confirmUrl = null
        )

        return JSONObject()
            .put("ok", true)
            .put("session_id", sid)
            .put("token", tok)
            .put("device_name", Build.MODEL)
            .put("device_id", sessionStore.getOrCreateDeviceId())
            .put("state", STATE_CONNECTION_CONFIRMED)
    }

    private fun handleIncomingHandshakeConfirm(
        body: JSONObject,
        headers: Map<String, String>,
        remoteIp: String
    ): JSONObject {
        val (authOk, authErr) = authorizeRequest(headers, remoteIp, allowPreDashboard = true)
        if (!authOk) {
            return JSONObject().put("ok", false).put("error", authErr)
        }
        val sid = body.optString("session_id", "")
        val tok = body.optString("token", "")
        return if (sid.isNotBlank() && sid == activeSessionId && constantTimeEquals(tok, activeToken)) {
            lastHeartbeatMs = System.currentTimeMillis()
            consecutiveHeartbeatMisses = 0
            JSONObject().put("ok", true).put("state", STATE_DASHBOARD)
        } else {
            JSONObject().put("ok", false).put("error", "Handshake mismatch")
        }
    }

    private fun enterConfirmedAndHandshake(
        sid: String,
        tok: String,
        mode: String,
        peerIp: String,
        peerPort: Int,
        peerName: String,
        peerDeviceId: String,
        confirmUrl: String?
    ) {
        val normIp = normalizeIp(peerIp)
        activeSessionId = sid
        activeToken = tok
        activePeerIp = normIp
        activePeerName = peerName
        activePeerDeviceId = peerDeviceId
        selectedMode = mode
        lastHeartbeatMs = System.currentTimeMillis()
        consecutiveHeartbeatMisses = 0
        machineState = STATE_CONNECTION_CONFIRMED
        setLiveStatus("Connection made — verifying link...", "info")

        mainHandler.postDelayed({
            if (activeSessionId != sid || machineState == STATE_TERMINATING) return@postDelayed
            machineState = STATE_HANDSHAKING
            notifyStateChanged()

            ioExecutor.execute {
                if (confirmUrl != null) {
                    val (ok, resp) = httpJson(
                        confirmUrl,
                        "POST",
                        JSONObject().put("session_id", sid).put("token", tok),
                        2500,
                        mapOf(
                            "X-LinkBridge-Token" to tok,
                            "X-LinkBridge-Device-Id" to sessionStore.getOrCreateDeviceId()
                        )
                    )
                    if (!ok || !resp.optBoolean("ok", false)) {
                        setLiveStatus("Connection failed — tap to retry", "error")
                        terminateSession(notifyPeer = false)
                        return@execute
                    }
                }

                mainHandler.postDelayed({
                    if (activeSessionId != sid || machineState == STATE_TERMINATING) return@postDelayed
                    lastHeartbeatMs = System.currentTimeMillis()
                    sessionStartedAtMs = System.currentTimeMillis()
                    consecutiveHeartbeatMisses = 0
                    sessionStore.saveSession(normIp, peerPort, mode, true, sid, tok, peerName, peerDeviceId)
                    machineState = STATE_DASHBOARD
                    setLiveStatus("Connected!", "ok")
                }, 650L)
            }
        }, 650L)
    }

    private fun handleIncomingHeartbeat(
        body: JSONObject,
        headers: Map<String, String>,
        remoteIp: String
    ): JSONObject {
        val (authOk, authErr) = authorizeRequest(headers, remoteIp)
        if (!authOk) {
            return JSONObject().put("ok", false).put("error", authErr)
        }
        val sid = body.optString("session_id", "")
        return if (activeSessionId.isNotBlank() && sid == activeSessionId) {
            lastHeartbeatMs = System.currentTimeMillis()
            consecutiveHeartbeatMisses = 0
            JSONObject().put("ok", true)
        } else {
            JSONObject().put("ok", false).put("error", "Stale session_id")
        }
    }

    private fun handleIncomingCallAction(
        body: JSONObject,
        headers: Map<String, String>,
        remoteIp: String
    ): JSONObject {
        val (authOk, authErr) = authorizeRequest(headers, remoteIp)
        if (!authOk) {
            return JSONObject().put("ok", false).put("error", authErr)
        }
        val sid = body.optString("session_id", "")
        if (sid.isNotBlank() && activeSessionId.isNotBlank() && sid != activeSessionId) {
            return JSONObject().put("ok", false).put("error", "Stale session_id")
        }

        return when (body.optString("action", "").lowercase()) {
            "decline" -> {
                var ended = false
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P &&
                    ContextCompat.checkSelfPermission(this, Manifest.permission.ANSWER_PHONE_CALLS)
                    == PackageManager.PERMISSION_GRANTED
                ) {
                    try {
                        val tm = getSystemService(Context.TELECOM_SERVICE) as? TelecomManager
                        @Suppress("DEPRECATION")
                        ended = tm?.endCall() == true
                    } catch (_: SecurityException) {
                        ended = false
                    } catch (_: Exception) {
                        ended = false
                    }
                }
                if (ended) {
                    JSONObject()
                        .put("ok", true)
                        .put("handled", true)
                        .put("method", "telecom_endcall")
                        .put("message", "Call declined")
                } else {
                    JSONObject()
                        .put("ok", true)
                        .put("handled", false)
                        .put("fallback", "adb_endcall")
                        .put("message", "Remote hang-up restricted — attempting ADB fallback")
                }
            }

            "accept" -> {
                // Surface the companion UI best-effort while Mac raises scrcpy immediately
                try {
                    val bringFront = Intent(this, MainActivity::class.java).apply {
                        addFlags(
                            Intent.FLAG_ACTIVITY_NEW_TASK or
                                Intent.FLAG_ACTIVITY_SINGLE_TOP or
                                Intent.FLAG_ACTIVITY_REORDER_TO_FRONT
                        )
                    }
                    startActivity(bringFront)
                } catch (_: Exception) {
                }
                JSONObject()
                    .put("ok", true)
                    .put("handled", true)
                    .put("message", "Call accepted — opening mirror on Mac")
            }

            else -> JSONObject().put("ok", false).put("error", "Invalid call action")
        }
    }

    private fun handleIncomingTerminate(
        body: JSONObject,
        headers: Map<String, String>,
        remoteIp: String
    ): JSONObject {
        val (authOk, authErr) = authorizeRequest(headers, remoteIp, allowPreDashboard = true)
        if (!authOk) {
            return JSONObject().put("ok", false).put("error", authErr)
        }
        val sid = body.optString("session_id", "")
        if (sid.isNotBlank() && activeSessionId.isNotBlank() && sid != activeSessionId) {
            return JSONObject().put("ok", false).put("error", "Stale session_id")
        }
        terminateSession(notifyPeer = false)
        return JSONObject().put("ok", true)
    }

    fun terminateSession(notifyPeer: Boolean) {
        val sid = activeSessionId
        val tok = activeToken
        val ip = activePeerIp
        val port = sessionStore.getPort()
        val selfDeviceId = sessionStore.getOrCreateDeviceId()

        machineState = STATE_TERMINATING
        activeSessionId = ""
        sessionStartedAtMs = 0L
        activeToken = ""
        activePeerIp = ""
        activePeerName = ""
        activePeerDeviceId = ""
        usbModeUserLocked = false
        usbWaitMessage = ""
        usbFallbackNotice = ""
        adbGuideRequested = false
        clearPinChallenge()
        peers.clear()
        consecutiveHeartbeatMisses = 0
        lastHeartbeatMs = 0L
        sessionStore.clearSession()
        notifyStateChanged()

        if (notifyPeer && ip.isNotBlank()) {
            ioExecutor.execute {
                httpJson(
                    "http://$ip:$port/session/terminate",
                    "POST",
                    JSONObject().put("session_id", sid).put("token", tok),
                    1500,
                    mapOf(
                        "X-LinkBridge-Token" to tok,
                        "X-LinkBridge-Device-Id" to selfDeviceId
                    )
                )
            }
        }

        mainHandler.post {
            machineState = STATE_DISCOVERING
            setLiveStatus("Disconnected — searching for device...", "info")
        }
    }

    fun requestOpenMirror(onResult: (Boolean, String) -> Unit) {
        val ip = activePeerIp
        val tok = activeToken
        val port = sessionStore.getPort()
        if (machineState != STATE_DASHBOARD || ip.isBlank() || tok.isBlank()) {
            mainHandler.post { onResult(false, "Connect to Mac first") }
            return
        }
        val selfDeviceId = sessionStore.getOrCreateDeviceId()
        ioExecutor.execute {
            val (ok, resp) = httpJson(
                "http://$ip:$port/mirror/open",
                "POST",
                JSONObject().put("session_id", activeSessionId),
                3500,
                mapOf(
                    "X-LinkBridge-Token" to tok,
                    "X-LinkBridge-Device-Id" to selfDeviceId
                )
            )
            val msg = if (ok) {
                "Mirror opened on Mac"
            } else {
                resp.optString("error", "Mirror unavailable on Mac")
            }
            mainHandler.post { onResult(ok, msg) }
        }
    }

    private fun startScheduler() {
        scheduler = Executors.newSingleThreadScheduledExecutor().apply {
            scheduleAtFixedRate({
                if (!running.get()) return@scheduleAtFixedRate
                when (machineState) {
                    STATE_DASHBOARD -> sendHeartbeatTick()
                    STATE_DISCOVERING, STATE_USB_CHECK, STATE_MODE_SELECT -> {
                        if (appOnScreen1) {
                            sendUdpBeacon()
                        }
                        if (machineState == STATE_MODE_SELECT && selectedMode == "usb" && !usbMacReachable) {
                            probeUsbQuietly()
                        }
                    }
                }
                pruneAndBroadcastPeers()
            }, 0, 2, TimeUnit.SECONDS)
        }
    }

    private fun sendHeartbeatTick() {
        val sid = activeSessionId
        val tok = activeToken
        val ip = activePeerIp
        val port = sessionStore.getPort()
        if (sid.isBlank() || ip.isBlank() || tok.isBlank()) return

        val (ok, _) = httpJson(
            "http://$ip:$port/api/session/heartbeat",
            "POST",
            JSONObject().put("session_id", sid).put("token", tok),
            2000,
            mapOf(
                "X-LinkBridge-Token" to tok,
                "X-LinkBridge-Device-Id" to sessionStore.getOrCreateDeviceId()
            )
        )
        if (ok) {
            lastHeartbeatMs = System.currentTimeMillis()
            consecutiveHeartbeatMisses = 0
        } else {
            consecutiveHeartbeatMisses++
            if (consecutiveHeartbeatMisses >= 3 || (System.currentTimeMillis() - lastHeartbeatMs) > HEARTBEAT_TIMEOUT_MS) {
                terminateSession(notifyPeer = false)
            }
        }
    }

    private fun sendUdpBeacon() {
        if (!appOnScreen1) return
        val localIp = getLocalIpv4()
        if (localIp.isBlank() || localIp == "127.0.0.1") return

        val readiness = getReadinessFlags()
        val beacon = JSONObject()
            .put("proto", "linkbridge-v1")
            .put("role", "android")
            .put("app_foreground", true)
            .put("bye", false)
            .put("device_name", Build.MODEL)
            .put("device_id", sessionStore.getOrCreateDeviceId())
            .put("ip", localIp)
            .put("port", BRIDGE_PORT)
            .put("mode", "wifi")
            .put("wireless_adb_enabled", readiness.optBoolean("wifi_debug", false))
            .put("dev_options", readiness.optBoolean("dev_options", false))
            .put("wifi_debug", readiness.optBoolean("wifi_debug", false))
            .put("usb_debug", readiness.optBoolean("usb_debug", false))
            .put("ready", readiness.optBoolean("ready", false))
            .toString()
            .toByteArray(Charsets.UTF_8)

        val targets = getBroadcastAddresses()
        try {
            DatagramSocket().use { sock ->
                sock.broadcast = true
                for (t in targets) {
                    try {
                        val addr = InetAddress.getByName(t)
                        sock.send(DatagramPacket(beacon, beacon.size, addr, DISCOVERY_UDP_PORT))
                    } catch (_: Exception) {
                    }
                }
            }
        } catch (_: Exception) {
        }
    }

    private fun sendUdpGoodbyeBeacon() {
        val localIp = getLocalIpv4()
        val goodbye = JSONObject()
            .put("proto", "linkbridge-v1")
            .put("role", "android")
            .put("app_foreground", false)
            .put("bye", true)
            .put("device_id", sessionStore.getOrCreateDeviceId())
            .put("ip", localIp)
            .toString()
            .toByteArray(Charsets.UTF_8)

        val targets = getBroadcastAddresses()
        try {
            DatagramSocket().use { sock ->
                sock.broadcast = true
                for (t in targets) {
                    try {
                        val addr = InetAddress.getByName(t)
                        sock.send(DatagramPacket(goodbye, goodbye.size, addr, DISCOVERY_UDP_PORT))
                    } catch (_: Exception) {
                    }
                }
            }
        } catch (_: Exception) {
        }
    }

    private fun startUdpListener() {
        ioExecutor.execute {
            try {
                val sock = DatagramSocket(null).apply {
                    reuseAddress = true
                    bind(java.net.InetSocketAddress(DISCOVERY_UDP_PORT))
                }
                udpListenSocket = sock
                val buf = ByteArray(4096)
                while (running.get()) {
                    try {
                        val pkt = DatagramPacket(buf, buf.size)
                        sock.receive(pkt)
                        val str = String(pkt.data, 0, pkt.length, Charsets.UTF_8)
                        val msg = JSONObject(str)
                        if (msg.optString("proto") != "linkbridge-v1") continue
                        if (msg.optString("role") != "mac") continue
                        val did = msg.optString("device_id", "")
                        if (did.isBlank() || did == sessionStore.getOrCreateDeviceId()) continue
                        val peerIp = msg.optString("ip", pkt.address?.hostAddress ?: "")
                        if (peerIp.isBlank()) continue
                        peers[did] = DiscoveredPeer(
                            deviceId = did,
                            deviceName = msg.optString("device_name", "Mac"),
                            ip = peerIp,
                            port = msg.optInt("port", BRIDGE_PORT),
                            mode = msg.optString("mode", "wifi"),
                            lastSeenMs = System.currentTimeMillis()
                        )
                        notifyPeersChanged()
                        // Respond immediately to explicit Mac Refresh pings ONLY while app is foregrounded.
                        if (appOnScreen1 && msg.optBoolean("ping", false)) {
                            val now = System.currentTimeMillis()
                            if (now - lastPingReplyMs > 400L) {
                                lastPingReplyMs = now
                                sendUdpBeacon()
                            }
                        }
                    } catch (_: Exception) {
                        if (!running.get()) break
                    }
                }
            } catch (_: Exception) {
            }
        }
    }

    private fun pruneAndBroadcastPeers() {
        val before = peers.size
        val list = getDiscoveredPeers()
        if (list.size != before) {
            notifyPeersChanged()
        }
    }

    private fun registerNsdPresence() {
        if (nsdPresenceRegistered || !appOnScreen1) return
        try {
            val mgr = nsdManager ?: (getSystemService(Context.NSD_SERVICE) as? NsdManager)?.also {
                nsdManager = it
            } ?: return
            val info = NsdServiceInfo().apply {
                serviceName = "LinkBridge-${Build.MODEL.replace(" ", "-")}"
                serviceType = "_linkbridge._tcp."
                port = BRIDGE_PORT
            }
            val listener = object : NsdManager.RegistrationListener {
                override fun onServiceRegistered(serviceInfo: NsdServiceInfo) {}
                override fun onRegistrationFailed(serviceInfo: NsdServiceInfo, errorCode: Int) {
                    nsdPresenceRegistered = false
                }
                override fun onServiceUnregistered(serviceInfo: NsdServiceInfo) {
                    nsdPresenceRegistered = false
                }
                override fun onUnregistrationFailed(serviceInfo: NsdServiceInfo, errorCode: Int) {}
            }
            nsdRegListener = listener
            nsdPresenceRegistered = true
            mgr.registerService(info, NsdManager.PROTOCOL_DNS_SD, listener)
        } catch (_: Exception) {
            nsdPresenceRegistered = false
        }
    }

    private fun unregisterNsdPresence() {
        val mgr = nsdManager ?: return
        val listener = nsdRegListener ?: return
        nsdRegListener = null
        nsdPresenceRegistered = false
        try {
            mgr.unregisterService(listener)
        } catch (_: Exception) {
        }
    }

    private fun startNsd() {
        try {
            val mgr = getSystemService(Context.NSD_SERVICE) as? NsdManager ?: return
            nsdManager = mgr
            // Only advertise `_linkbridge._tcp.` while MainActivity is actively in the foreground.
            if (appOnScreen1) {
                registerNsdPresence()
            }

            nsdDiscListener = object : NsdManager.DiscoveryListener {
                override fun onDiscoveryStarted(regType: String) {}
                override fun onServiceFound(service: NsdServiceInfo) {
                    if (service.serviceType.contains("_linkbridge._tcp")) {
                        try {
                            mgr.resolveService(service, object : NsdManager.ResolveListener {
                                override fun onResolveFailed(si: NsdServiceInfo, errorCode: Int) {}
                                override fun onServiceResolved(si: NsdServiceInfo) {
                                    val host = si.host?.hostAddress ?: return
                                    if (host == getLocalIpv4()) return
                                    val did = "nsd-$host"
                                    peers[did] = DiscoveredPeer(
                                        deviceId = did,
                                        deviceName = si.serviceName.replace("LinkBridge-", ""),
                                        ip = host,
                                        port = if (si.port > 0) si.port else BRIDGE_PORT,
                                        mode = "wifi",
                                        lastSeenMs = System.currentTimeMillis()
                                    )
                                    notifyPeersChanged()
                                }
                            })
                        } catch (_: Exception) {
                        }
                    }
                }
                override fun onServiceLost(service: NsdServiceInfo) {}
                override fun onDiscoveryStopped(serviceType: String) {}
                override fun onStartDiscoveryFailed(serviceType: String, errorCode: Int) {}
                override fun onStopDiscoveryFailed(serviceType: String, errorCode: Int) {}
            }
            mgr.discoverServices("_linkbridge._tcp.", NsdManager.PROTOCOL_DNS_SD, nsdDiscListener)
        } catch (_: Exception) {
        }
    }

    private fun stopNsd() {
        unregisterNsdPresence()
        val mgr = nsdManager ?: return
        try {
            nsdDiscListener?.let { mgr.stopServiceDiscovery(it) }
        } catch (_: Exception) {
        }
    }

    private fun acquireMulticastLock() {
        try {
            val wm = applicationContext.getSystemService(Context.WIFI_SERVICE) as? WifiManager ?: return
            multicastLock = wm.createMulticastLock("linkbridge_mdns").apply {
                setReferenceCounted(true)
                acquire()
            }
        } catch (_: Exception) {
        }
    }

    private fun releaseMulticastLock() {
        try {
            if (multicastLock?.isHeld == true) multicastLock?.release()
        } catch (_: Exception) {
        }
    }

    private fun getLocalIpv4(): String {
        try {
            val ifaces = NetworkInterface.getNetworkInterfaces() ?: return "127.0.0.1"
            val candidates = mutableListOf<String>()
            while (ifaces.hasMoreElements()) {
                val ni = ifaces.nextElement()
                if (!ni.isUp || ni.isLoopback) continue
                val addrs = ni.inetAddresses
                while (addrs.hasMoreElements()) {
                    val addr = addrs.nextElement()
                    if (addr is Inet4Address && !addr.isLoopbackAddress) {
                        val ip = addr.hostAddress ?: continue
                        if (!ip.startsWith("169.254.")) candidates.add(ip)
                    }
                }
            }
            return candidates.firstOrNull() ?: "127.0.0.1"
        } catch (_: Exception) {
            return "127.0.0.1"
        }
    }

    private fun getBroadcastAddresses(): List<String> {
        val out = mutableSetOf("255.255.255.255")
        try {
            val ifaces = NetworkInterface.getNetworkInterfaces() ?: return out.toList()
            while (ifaces.hasMoreElements()) {
                val ni = ifaces.nextElement()
                if (!ni.isUp || ni.isLoopback) continue
                for (ia in ni.interfaceAddresses) {
                    val b = ia.broadcast?.hostAddress
                    if (!b.isNullOrBlank()) out.add(b)
                }
            }
        } catch (_: Exception) {
        }
        return out.toList()
    }

    private fun httpJson(
        url: String,
        method: String,
        payload: JSONObject?,
        timeoutMs: Int,
        extraHeaders: Map<String, String> = emptyMap()
    ): Pair<Boolean, JSONObject> {
        return try {
            val conn = (URL(url).openConnection() as HttpURLConnection).apply {
                requestMethod = method
                connectTimeout = timeoutMs
                readTimeout = timeoutMs
                for ((k, v) in extraHeaders) {
                    setRequestProperty(k, v)
                }
                if (payload != null) {
                    doOutput = true
                    setRequestProperty("Content-Type", "application/json")
                }
            }
            if (payload != null) {
                OutputStreamWriter(conn.outputStream).use { it.write(payload.toString()) }
            }
            val code = conn.responseCode
            val stream = if (code in 200..299) conn.inputStream else conn.errorStream
            val body = stream?.bufferedReader()?.readText() ?: "{}"
            conn.disconnect()
            (code in 200..299) to JSONObject(body.ifBlank { "{}" })
        } catch (exc: Exception) {
            false to JSONObject().put("ok", false).put("error", exc.message ?: "Network error")
        }
    }

    private fun notifyStateChanged() {
        sendBroadcast(Intent(ACTION_STATE_CHANGED).setPackage(packageName))
    }

    private fun notifyPeersChanged() {
        sendBroadcast(Intent(ACTION_PEERS_UPDATED).setPackage(packageName))
    }

    private fun createNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val channel = NotificationChannel(
                CHANNEL_ID,
                "LinkBridge Service",
                NotificationManager.IMPORTANCE_LOW
            )
            getSystemService(NotificationManager::class.java).createNotificationChannel(channel)
        }
    }

    companion object {
        const val ACTION_STATE_CHANGED = "com.macbridge.companion.STATE_CHANGED"
        const val ACTION_PEERS_UPDATED = "com.macbridge.companion.PEERS_UPDATED"
        private const val ACTION_USB_STATE = "android.hardware.usb.action.USB_STATE"

        const val STATE_DISCOVERING = "DISCOVERING"
        const val STATE_USB_CHECK = "USB_CHECK"
        const val STATE_MODE_SELECT = "MODE_SELECT"
        const val STATE_CONNECTING = "CONNECTING"
        const val STATE_CONNECTION_CONFIRMED = "CONNECTION_CONFIRMED"
        const val STATE_HANDSHAKING = "HANDSHAKING"
        const val STATE_DASHBOARD = "DASHBOARD"
        const val STATE_TERMINATING = "TERMINATING"

        private const val BRIDGE_PORT = 8765
        private const val USB_REVERSE_PORT = 8767
        private const val DISCOVERY_UDP_PORT = 45678
        private const val PEER_STALE_MS = 7000L
        private const val HEARTBEAT_TIMEOUT_MS = 7000L

        private const val CHANNEL_ID = "linkbridge_service"
        private const val NOTIF_ID = 1001
        private val executor = Executors.newSingleThreadExecutor()

        fun postEventToMac(context: Context, payload: JSONObject) {
            executor.execute {
                try {
                    val store = SessionStore(context.applicationContext)
                    if (!store.isPaired()) return@execute
                    val url = URL("http://${store.getHostIp()}:${store.getPort()}/event")
                    val conn = (url.openConnection() as HttpURLConnection).apply {
                        requestMethod = "POST"
                        connectTimeout = 2500
                        readTimeout = 2500
                        doOutput = true
                        setRequestProperty("Content-Type", "application/json")
                        setRequestProperty("X-LinkBridge-Token", store.getLeaseToken())
                        setRequestProperty("X-LinkBridge-Device-Id", store.getOrCreateDeviceId())
                    }
                    OutputStreamWriter(conn.outputStream).use { it.write(payload.toString()) }
                    conn.responseCode
                    conn.disconnect()
                } catch (_: Exception) {
                }
            }
        }
    }
}
