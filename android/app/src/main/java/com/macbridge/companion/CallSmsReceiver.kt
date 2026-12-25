package com.macbridge.companion

import android.Manifest
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.provider.ContactsContract
import android.provider.Telephony
import android.telecom.TelecomManager
import android.telephony.SubscriptionManager
import android.telephony.TelephonyManager
import androidx.core.content.ContextCompat
import org.json.JSONObject
import java.util.UUID

class CallSmsReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        val store = SessionStore(context.applicationContext)
        if (!store.isPaired()) return
        val action = intent?.action ?: return
        val subId = intent.getIntExtra("subscription", SubscriptionManager.INVALID_SUBSCRIPTION_ID)
        val (simLabel, carrierName) = resolveSim(context, subId)

        when (action) {
            TelephonyManager.ACTION_PHONE_STATE_CHANGED -> {
                if (!store.isCallsSyncEnabled()) return
                if (ContextCompat.checkSelfPermission(context, Manifest.permission.READ_PHONE_STATE)
                    != PackageManager.PERMISSION_GRANTED
                ) return

                val stateStr = intent.getStringExtra(TelephonyManager.EXTRA_STATE) ?: return
                @Suppress("DEPRECATION")
                val incomingNumber = intent.getStringExtra(TelephonyManager.EXTRA_INCOMING_NUMBER)
                    ?.trim()
                    .orEmpty()

                val normalizedState = when (stateStr) {
                    TelephonyManager.EXTRA_STATE_RINGING -> "ringing"
                    TelephonyManager.EXTRA_STATE_OFFHOOK -> "offhook"
                    TelephonyManager.EXTRA_STATE_IDLE -> "idle"
                    else -> return
                }

                val callerName = if (normalizedState == "ringing") {
                    resolveCallerName(context, incomingNumber)
                        ?: incomingNumber.ifBlank { "Unknown Caller" }
                } else {
                    ""
                }

                val dialerPkg = resolveDefaultDialerPackage(context)
                val payload = JSONObject()
                    .put("id", UUID.randomUUID().toString())
                    .put("type", "call")
                    .put("event_type", "call")
                    .put("state", normalizedState)
                    .put("caller_name", callerName)
                    .put("caller_number", incomingNumber)
                    .put("app_name", "Incoming Call")
                    .put("source", "Incoming Call")
                    .put("sim", simLabel)
                    .put("carrier", carrierName)
                    .put("title", callerName)
                    .put("body", incomingNumber)
                    .put("package", dialerPkg)
                    .put("package_name", dialerPkg)
                    .put("timestamp", System.currentTimeMillis())
                BridgeService.postEventToMac(context, payload)
            }

            Telephony.Sms.Intents.SMS_RECEIVED_ACTION -> {
                if (!store.isNotificationsSyncEnabled()) return
                val messages = Telephony.Sms.Intents.getMessagesFromIntent(intent)
                if (messages.isNullOrEmpty()) return
                val sender = messages[0].displayOriginatingAddress?.trim().orEmpty()
                val body = messages.joinToString("") { it.displayMessageBody.orEmpty() }.trim()
                if (sender.isBlank() && body.isBlank()) return
                val smsPkg = resolveDefaultSmsPackage(context)
                val appName = resolveAppLabel(context, smsPkg, "Messages")

                val payload = JSONObject()
                    .put("id", UUID.randomUUID().toString())
                    .put("type", "sms")
                    .put("event_type", "sms")
                    .put("app_name", appName)
                    .put("source", appName)
                    .put("sim", simLabel)
                    .put("carrier", carrierName)
                    .put("title", sender.ifBlank { appName })
                    .put("body", body.take(180))
                    .put("package", smsPkg)
                    .put("package_name", smsPkg)
                    .put("timestamp", System.currentTimeMillis())
                BridgeService.postEventToMac(context, payload)
            }
        }
    }

    private fun resolveDefaultDialerPackage(context: Context): String {
        try {
            val tm = context.getSystemService(Context.TELECOM_SERVICE) as? TelecomManager
            val pkg = tm?.defaultDialerPackage
            if (!pkg.isNullOrBlank()) return pkg
        } catch (_: Exception) {
        }
        return try {
            val ri = context.packageManager.resolveActivity(Intent(Intent.ACTION_DIAL), 0)
            ri?.activityInfo?.packageName?.takeIf { it.isNotBlank() } ?: "__default_dialer__"
        } catch (_: Exception) {
            "__default_dialer__"
        }
    }

    private fun resolveDefaultSmsPackage(context: Context): String {
        return try {
            Telephony.Sms.getDefaultSmsPackage(context)?.takeIf { it.isNotBlank() } ?: "__default_sms__"
        } catch (_: Exception) {
            "__default_sms__"
        }
    }

    private fun resolveAppLabel(context: Context, pkg: String, fallback: String): String {
        if (pkg.startsWith("__")) return fallback
        return try {
            val ai = context.packageManager.getApplicationInfo(pkg, 0)
            context.packageManager.getApplicationLabel(ai)?.toString()?.trim()?.takeIf { it.isNotEmpty() } ?: fallback
        } catch (_: Exception) {
            fallback
        }
    }

    private fun resolveCallerName(context: Context, number: String): String? {
        if (number.isBlank()) return null
        if (ContextCompat.checkSelfPermission(context, Manifest.permission.READ_CONTACTS)
            != PackageManager.PERMISSION_GRANTED
        ) return null
        return try {
            val uri = Uri.withAppendedPath(
                ContactsContract.PhoneLookup.CONTENT_FILTER_URI,
                Uri.encode(number)
            )
            context.contentResolver.query(
                uri,
                arrayOf(ContactsContract.PhoneLookup.DISPLAY_NAME),
                null,
                null,
                null
            )?.use { cursor ->
                if (cursor.moveToFirst()) {
                    cursor.getString(0)?.trim()?.takeIf { it.isNotEmpty() }
                } else {
                    null
                }
            }
        } catch (_: SecurityException) {
            null
        } catch (_: Exception) {
            null
        }
    }

    private fun resolveSim(context: Context, subId: Int): Pair<String, String> {
        return try {
            val sm = context.getSystemService(Context.TELEPHONY_SUBSCRIPTION_SERVICE) as SubscriptionManager
            @Suppress("DEPRECATION")
            val info = if (subId != SubscriptionManager.INVALID_SUBSCRIPTION_ID) {
                sm.getActiveSubscriptionInfo(subId)
            } else {
                null
            }
            val carrier = info?.carrierName?.toString()?.trim().orEmpty()
            val label = carrier.ifBlank { "unknown" }
            label to carrier
        } catch (_: SecurityException) {
            "unknown" to ""
        }
    }
}
