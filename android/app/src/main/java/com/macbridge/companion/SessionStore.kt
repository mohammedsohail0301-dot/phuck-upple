package com.macbridge.companion

import android.content.Context
import java.util.UUID

/**
 * Ephemeral zero-trace session store:
 * - ALL session data (token, sessionId, hostIp, port, mode, peerName, peerDeviceId,
 *   and deviceId) lives strictly in RAM and vanishes immediately on disconnect,
 *   USB unplug, or app close.
 * - SharedPreferences stores ONLY non-session user notification/call toggle preferences.
 */
class SessionStore(context: Context) {
    private val prefs = context.getSharedPreferences("linkbridge_prefs", Context.MODE_PRIVATE)

    init {
        // Scrub any legacy session keys left over from earlier builds so disk holds zero session traces
        scrubLegacySessionKeys()
    }

    private fun scrubLegacySessionKeys() {
        if (prefs.contains(KEY_HOST_IP) ||
            prefs.contains(KEY_SESSION_ID) ||
            prefs.contains(KEY_LEASE_TOKEN) ||
            prefs.contains(KEY_PEER_NAME) ||
            prefs.contains(KEY_PEER_DEVICE_ID) ||
            prefs.contains(KEY_PAIRED) ||
            prefs.contains(KEY_DEVICE_ID)
        ) {
            prefs.edit()
                .remove(KEY_DEVICE_ID)
                .remove(KEY_HOST_IP)
                .remove(KEY_PORT)
                .remove(KEY_MODE)
                .remove(KEY_PAIRED)
                .remove(KEY_SESSION_ID)
                .remove(KEY_LEASE_TOKEN)
                .remove(KEY_PEER_NAME)
                .remove(KEY_PEER_DEVICE_ID)
                .apply()
        }
    }

    fun getOrCreateDeviceId(): String {
        val existing = memDeviceId
        if (existing.isNotBlank()) return existing
        val created = UUID.randomUUID().toString().replace("-", "").take(12)
        memDeviceId = created
        return created
    }

    fun saveSession(
        hostIp: String,
        port: Int,
        mode: String,
        paired: Boolean,
        sessionId: String,
        leaseToken: String,
        peerName: String,
        peerDeviceId: String = ""
    ) {
        memHostIp = hostIp
        memPort = port
        memMode = mode
        memPaired = paired
        memSessionId = sessionId
        memLeaseToken = leaseToken
        memPeerName = peerName
        memPeerDeviceId = peerDeviceId
    }

    fun getHostIp(): String = memHostIp
    fun getPort(): Int = memPort
    fun getMode(): String = memMode
    fun getPeerName(): String = memPeerName
    fun getPeerDeviceId(): String = memPeerDeviceId
    fun isPaired(): Boolean = memPaired && memSessionId.isNotBlank() && memLeaseToken.isNotBlank()
    fun getSessionId(): String = memSessionId
    fun getLeaseToken(): String = memLeaseToken

    fun isNotificationsSyncEnabled(): Boolean = prefs.getBoolean(KEY_NOTIF_SYNC, true)
    fun setNotificationsSyncEnabled(enabled: Boolean) {
        prefs.edit().putBoolean(KEY_NOTIF_SYNC, enabled).apply()
    }

    fun isCallsSyncEnabled(): Boolean = prefs.getBoolean(KEY_CALLS_SYNC, true)
    fun setCallsSyncEnabled(enabled: Boolean) {
        prefs.edit().putBoolean(KEY_CALLS_SYNC, enabled).apply()
    }

    fun clearSession() {
        memPaired = false
        memHostIp = ""
        memPort = 8765
        memMode = "usb"
        memSessionId = ""
        memLeaseToken = ""
        memPeerName = ""
        memPeerDeviceId = ""
        scrubLegacySessionKeys()
    }

    companion object {
        @Volatile private var memDeviceId: String = ""
        @Volatile private var memHostIp: String = ""
        @Volatile private var memPort: Int = 8765
        @Volatile private var memMode: String = "usb"
        @Volatile private var memPaired: Boolean = false
        @Volatile private var memSessionId: String = ""
        @Volatile private var memLeaseToken: String = ""
        @Volatile private var memPeerName: String = ""
        @Volatile private var memPeerDeviceId: String = ""

        private const val KEY_DEVICE_ID = "device_id"
        private const val KEY_HOST_IP = "host_ip"
        private const val KEY_PORT = "port"
        private const val KEY_MODE = "mode"
        private const val KEY_PAIRED = "paired"
        private const val KEY_SESSION_ID = "session_id"
        private const val KEY_LEASE_TOKEN = "lease_token"
        private const val KEY_PEER_NAME = "peer_name"
        private const val KEY_PEER_DEVICE_ID = "peer_device_id"
        private const val KEY_NOTIF_SYNC = "notifications_sync_enabled"
        private const val KEY_CALLS_SYNC = "calls_sync_enabled"
    }
}
