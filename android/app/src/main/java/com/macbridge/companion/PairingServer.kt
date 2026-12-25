package com.macbridge.companion

import android.os.Build
import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.io.OutputStreamWriter
import java.net.ServerSocket
import java.net.Socket
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean

class PairingServer(
    private val port: Int = 8765,
    private val deviceIdProvider: () -> String,
    private val stateProvider: () -> String,
    private val appOnScreen1Provider: () -> Boolean,
    private val onHandshakeInitiate: (JSONObject, String) -> JSONObject,
    private val onPinChallenge: (JSONObject, String) -> JSONObject,
    private val onHandshakeConfirm: (JSONObject, Map<String, String>, String) -> JSONObject,
    private val onHeartbeat: (JSONObject, Map<String, String>, String) -> JSONObject,
    private val onTerminate: (JSONObject, Map<String, String>, String) -> JSONObject,
    private val onCallAction: (JSONObject, Map<String, String>, String) -> JSONObject,
    private val onAdbGuide: (JSONObject, Map<String, String>, String) -> JSONObject
) {
    private val executor = Executors.newCachedThreadPool()
    private val running = AtomicBoolean(false)
    private var serverSocket: ServerSocket? = null

    fun start() {
        if (running.get()) return
        try {
            val socket = ServerSocket(port)
            socket.reuseAddress = true
            serverSocket = socket
            running.set(true)
            executor.execute {
                while (running.get()) {
                    try {
                        val client = socket.accept()
                        executor.execute { handleClient(client) }
                    } catch (_: Exception) {
                        if (!running.get()) break
                    }
                }
            }
        } catch (_: Exception) {
        }
    }

    fun stop() {
        running.set(false)
        try {
            serverSocket?.close()
        } catch (_: Exception) {
        }
        serverSocket = null
    }

    private fun handleClient(client: Socket) {
        client.use { sock ->
            sock.soTimeout = 3500
            val reader = BufferedReader(InputStreamReader(sock.getInputStream()))
            val writer = OutputStreamWriter(sock.getOutputStream())

            val requestLine = reader.readLine() ?: return
            val parts = requestLine.split(" ")
            if (parts.size < 2) return
            val method = parts[0]
            val path = parts[1]

            var contentLength = 0
            val headers = mutableMapOf<String, String>()
            while (true) {
                val line = reader.readLine() ?: break
                if (line.isEmpty()) break
                val colon = line.indexOf(':')
                if (colon > 0) {
                    val key = line.substring(0, colon).trim().lowercase()
                    val value = line.substring(colon + 1).trim()
                    headers[key] = value
                    if (key == "content-length") {
                        contentLength = value.toIntOrNull() ?: 0
                    }
                }
            }

            val bodyStr = if (contentLength > 0) {
                val buf = CharArray(contentLength)
                var read = 0
                while (read < contentLength) {
                    val n = reader.read(buf, read, contentLength - read)
                    if (n <= 0) break
                    read += n
                }
                String(buf, 0, read)
            } else {
                "{}"
            }

            val jsonBody = try {
                JSONObject(bodyStr.ifBlank { "{}" })
            } catch (_: Exception) {
                JSONObject()
            }

            val rawIp = (sock.inetAddress?.hostAddress ?: "").removePrefix("::ffff:")
            val remoteIp = if (rawIp == "::1" || rawIp == "0:0:0:0:0:0:0:1") "127.0.0.1" else rawIp
            val remoteAddr = sock.inetAddress
            val isLocalLan = remoteAddr != null && (
                remoteAddr.isLoopbackAddress ||
                    remoteAddr.isSiteLocalAddress ||
                    remoteAddr.isLinkLocalAddress
                )
            val (statusCode, statusText, response) = if (!isLocalLan) {
                Triple(403, "Forbidden", JSONObject().put("ok", false).put("error", "Forbidden: local network only"))
            } else when {
                method == "GET" && path == "/health" -> Triple(
                    200,
                    "OK",
                    JSONObject()
                        .put("ok", true)
                        .put("service", "mac-bridge-companion")
                        .put("role", "android")
                        .put("device_name", Build.MODEL)
                        .put("device_id", deviceIdProvider())
                        .put("port", port)
                        .put("state", stateProvider())
                        .put("app_on_screen1", appOnScreen1Provider())
                )

                method == "POST" && path == "/handshake/pin/challenge" -> {
                    val resp = onPinChallenge(jsonBody, remoteIp)
                    val ok = resp.optBoolean("ok", false)
                    Triple(if (ok) 200 else 401, if (ok) "OK" else "Unauthorized", resp)
                }

                method == "POST" && path == "/handshake/initiate" -> {
                    val resp = onHandshakeInitiate(jsonBody, remoteIp)
                    val ok = resp.optBoolean("ok", false)
                    Triple(if (ok) 200 else 401, if (ok) "OK" else "Unauthorized", resp)
                }

                method == "POST" && path == "/handshake/confirm" -> {
                    val resp = onHandshakeConfirm(jsonBody, headers, remoteIp)
                    val ok = resp.optBoolean("ok", false)
                    Triple(if (ok) 200 else 401, if (ok) "OK" else "Unauthorized", resp)
                }

                method == "POST" && path == "/api/session/heartbeat" -> {
                    val resp = onHeartbeat(jsonBody, headers, remoteIp)
                    val ok = resp.optBoolean("ok", false)
                    Triple(if (ok) 200 else 401, if (ok) "OK" else "Unauthorized", resp)
                }

                method == "POST" && (path == "/session/terminate" || path == "/api/session/end" || path == "/disconnect") -> {
                    val resp = onTerminate(jsonBody, headers, remoteIp)
                    val ok = resp.optBoolean("ok", false)
                    Triple(if (ok) 200 else 401, if (ok) "OK" else "Unauthorized", resp)
                }

                method == "POST" && path == "/call/action" -> {
                    val resp = onCallAction(jsonBody, headers, remoteIp)
                    val ok = resp.optBoolean("ok", false)
                    Triple(if (ok) 200 else 401, if (ok) "OK" else "Unauthorized", resp)
                }

                method == "POST" && path == "/adb/guide" -> {
                    val resp = onAdbGuide(jsonBody, headers, remoteIp)
                    val ok = resp.optBoolean("ok", false)
                    Triple(if (ok) 200 else 401, if (ok) "OK" else "Unauthorized", resp)
                }

                else -> Triple(401, "Unauthorized", JSONObject().put("ok", false).put("error", "Unauthorized"))
            }

            val payloadBytes = response.toString().toByteArray(Charsets.UTF_8)
            writer.write("HTTP/1.1 $statusCode $statusText\r\n")
            writer.write("Content-Type: application/json\r\n")
            writer.write("Content-Length: ${payloadBytes.size}\r\n")
            writer.write("Connection: close\r\n\r\n")
            writer.write(String(payloadBytes, Charsets.UTF_8))
            writer.flush()
        }
    }
}
