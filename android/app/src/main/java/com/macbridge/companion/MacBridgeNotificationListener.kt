package com.macbridge.companion

import android.app.Notification
import android.service.notification.NotificationListenerService
import android.service.notification.StatusBarNotification
import org.json.JSONObject
import java.util.UUID

class MacBridgeNotificationListener : NotificationListenerService() {
    override fun onNotificationPosted(sbn: StatusBarNotification?) {
        sbn ?: return
        val store = SessionStore(applicationContext)
        if (!store.isPaired() || !store.isNotificationsSyncEnabled()) return

        val notification = sbn.notification ?: return
        if (sbn.packageName == packageName ||
            sbn.isOngoing ||
            (notification.flags and Notification.FLAG_GROUP_SUMMARY) != 0
        ) return

        val extras = notification.extras ?: return
        val title = extras.getCharSequence(Notification.EXTRA_TITLE)?.toString()?.trim().orEmpty()
        val rawBody = extras.getCharSequence(Notification.EXTRA_BIG_TEXT)?.toString()?.trim()
            ?.takeIf { it.isNotEmpty() }
            ?: extras.getCharSequence(Notification.EXTRA_TEXT)?.toString()?.trim()
                ?.takeIf { it.isNotEmpty() }
            ?: extras.getCharSequence(Notification.EXTRA_SUB_TEXT)?.toString()?.trim().orEmpty()
        val body = if (rawBody.length > MAX_BODY_LEN) {
            rawBody.take(MAX_BODY_LEN - 1).trimEnd() + "…"
        } else {
            rawBody
        }

        // Drop silent/empty notifications instead of sending generic filler
        if (title.isBlank() && body.isBlank()) return

        val appName = try {
            val info = packageManager.getApplicationInfo(sbn.packageName, 0)
            packageManager.getApplicationLabel(info)?.toString()?.trim().orEmpty()
        } catch (_: Exception) {
            ""
        }.ifBlank { sbn.packageName.substringAfterLast('.') }

        val payload = JSONObject()
            .put("id", UUID.randomUUID().toString())
            .put("type", "notification")
            .put("event_type", "notification")
            .put("app_name", appName)
            .put("source", appName)
            .put("package", sbn.packageName)
            .put("package_name", sbn.packageName)
            .put("title", title)
            .put("body", body)
            .put("timestamp", sbn.postTime)

        BridgeService.postEventToMac(this, payload)
    }

    companion object {
        private const val MAX_BODY_LEN = 180
    }
}
