"""
Single source of truth for mac-bridge (LinkBridge) state, strict local state machine,
bidirectional LAN discovery (UDP beacon), HTTP server (0.0.0.0:8765), two-way token
handshake, event ingestion, file transfers, and scrcpy synchronization.
"""

import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import string
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.request import Request, urlopen
import uuid

from backend.scrcpy_manager import ScrcpyManager
from backend.trackpad_interceptor import TrackpadSwipeInterceptor
from config import (
    BRIDGE_PORT,
    COMPANION_FORWARD_PORT,
    DEFAULT_DOWNLOADS_DIR,
    DISCOVERY_UDP_PORT,
    TARGET_SERIAL,
    USB_REVERSE_PORT,
    _SCREEN_SIZE_CACHE,
    _close_persistent_shell,
    _mdns_adb_env,
    _run_adb,
    bring_companion_to_foreground,
    check_wifi_adb_ready,
    connect_wireless_adb,
    detect_usb_device,
    disconnect_and_cleanup,
    disconnect_wireless_adb,
    discover_mdns_wireless_adb,
    end_call,
    expand_notifications,
    get_broadcast_addresses,
    get_device_model,
    get_device_screen_size,
    get_device_screen_state,
    get_local_ipv4,
    list_connected_adb_devices,
    pair_wireless_adb,
    run_preflight_checks,
    run_shell_line,
    send_back,
    send_home,
    send_recents,
    set_manual_pairing_gate,
    set_wireless_adb_gate,
    setup_usb_forward,
    setup_usb_reverse,
    sleep_device_screen,
    swipe_gesture,
    tap_at,
    two_finger_horizontal_swipe_to_tap,
    verify_binaries,
    wake_device_screen,
    warmup_adb_mdns_server,
)

# Explicit state machine states
STATE_DISCOVERING = "DISCOVERING"
STATE_USB_CHECK = "USB_CHECK"
STATE_MODE_SELECT = "MODE_SELECT"
STATE_CONNECTING = "CONNECTING"
STATE_CONNECTION_CONFIRMED = "CONNECTION_CONFIRMED"
STATE_HANDSHAKING = "HANDSHAKING"
STATE_DASHBOARD = "DASHBOARD"
STATE_TERMINATING = "TERMINATING"

HEARTBEAT_TIMEOUT_SECONDS = 7.0
PEER_STALE_SECONDS = 4.5
HANDSHAKE_CONFIRM_DELAY_SECONDS = 1.3

_STATE_LOCK = threading.Lock()
_SESSION_LOCK = threading.Lock()
_PEERS_LOCK = threading.Lock()

_PREFS_PATH = Path.home() / ".config" / "linkbridge" / "prefs.json"
_PERSISTED_PREF_KEYS = (
    "notification_sync_enabled",
    "call_notifications_enabled",
    "mac_ring_chime_enabled",
    "media_output",
    "audio_codec",
    "smooth_media",
    "lite_hud",
)

_MAC_DEVICE_ID = uuid.uuid5(uuid.NAMESPACE_DNS, f"linkbridge-mac-{socket.gethostname()}").hex[:12]
_MAC_DEVICE_NAME = socket.gethostname().split(".")[0] or "Mac"

_SESSION_STATE: dict[str, Any] = {
    "session_active": False,
    "session_id": "",
    "lease_token": "",
    "last_heartbeat": 0.0,
    "peer_ip": "",
    "peer_port": BRIDGE_PORT,
    "peer_name": "",
    "peer_device_id": "",
}

_DISCOVERED_PEERS: dict[str, dict[str, Any]] = {}
_BACKGROUND_STARTED = False
_STOP_BG_EVENT = threading.Event()
_SCRCPY = ScrcpyManager()
_HTTP_SERVER: ThreadingHTTPServer | None = None
_HTTP_THREAD: threading.Thread | None = None
_LAST_SWIPE_TS = 0.0
_LAST_USB_TUNNEL_SERIAL = ""
_USB_TUNNEL_BACKOFF_UNTIL = 0.0


def _load_prefs() -> dict[str, Any]:
    try:
        if _PREFS_PATH.is_file():
            raw = json.loads(_PREFS_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {k: raw[k] for k in _PERSISTED_PREF_KEYS if k in raw}
    except Exception:
        pass
    return {}


def _save_prefs() -> None:
    try:
        with _STATE_LOCK:
            data = {k: _STATE[k] for k in _PERSISTED_PREF_KEYS if k in _STATE}
        _PREFS_PATH.parent.mkdir(parents=True, exist_ok=True)
        _PREFS_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception:
        pass


def _normalize_ip(ip: str) -> str:
    clean = (ip or "").strip()
    if clean.startswith("::ffff:"):
        clean = clean[7:]
    if clean == "::1":
        return "127.0.0.1"
    return clean


def _generate_session_token() -> str:
    return secrets.token_urlsafe(32)


def _ip_matches_peer(client_ip: str, peer_ip: str) -> bool:
    c = _normalize_ip(client_ip)
    p = _normalize_ip(peer_ip)
    if not c or not p:
        return False
    return c == p


def _authorize_request(headers: Any, client_ip: str, allow_pre_dashboard: bool = False) -> tuple[bool, str]:
    """
    Enforce strict two-device session isolation on HTTP :8765.
    Every protected request must present matching X-LinkBridge-Token,
    X-LinkBridge-Device-Id, and originate from the locked peer_ip.
    """
    req_token = (headers.get("X-LinkBridge-Token") or "").strip()
    req_device_id = (headers.get("X-LinkBridge-Device-Id") or "").strip()
    if not req_token or not req_device_id:
        return False, "Missing session credentials"

    with _SESSION_LOCK:
        active = bool(_SESSION_STATE["session_active"])
        expected_token = str(_SESSION_STATE["lease_token"])
        expected_device_id = str(_SESSION_STATE["peer_device_id"])
        expected_ip = str(_SESSION_STATE["peer_ip"])

    if not active or not expected_token or not expected_device_id:
        return False, "No active locked session"

    if not allow_pre_dashboard:
        with _STATE_LOCK:
            if _STATE["machine_state"] != STATE_DASHBOARD:
                return False, "Session handshake not complete"

    token_ok = secrets.compare_digest(req_token, expected_token)
    device_ok = secrets.compare_digest(req_device_id, expected_device_id)
    ip_ok = _ip_matches_peer(client_ip, expected_ip)
    if not (token_ok and device_ok and ip_ok):
        return False, "Forbidden: request does not match active locked session"
    return True, ""

_STATE: dict[str, Any] = {
    "machine_state": STATE_DISCOVERING,
    "mode": "wifi",
    "usb_polling_enabled": False,
    "paired": False,
    "connected": False,
    "serial": None,
    "ephemeral_wifi_adb_serial": "",
    "wifi_adb_paired_this_session": False,
    "device_model": "",
    "host_name": _MAC_DEVICE_NAME,
    "host_ip": get_local_ipv4("wifi"),
    "port": BRIDGE_PORT,
    "session_id": "",
    "peer_name": "",
    "peer_ip": "",
    "peer_device_id": "",
    "usb_detected": False,
    "usb_tunnel_active": False,
    "usb_companion_ready": False,
    "usb_fallback_notice": "",
    "external_adb_reattached": False,
    "mdns_discovery_state": "idle",
    "mdns_discovery_label": "",
    "wifi_adb_status": {"ready": False, "paired": False, "serial": None, "hint": ""},
    "live_status": "Searching for devices on Wi-Fi...",
    "live_status_kind": "info",
    "live_status_seq": 1,
    "last_error": None,
    "notification_sync_enabled": True,
    "call_notifications_enabled": True,
    "mac_ring_chime_enabled": True,
    "media_output": "mac",
    "audio_codec": "opus",
    "smooth_media": True,
    "lite_hud": False,
    "two_finger_swipe_to_tap": True,
    "active_call": False,
    "scrcpy_running": False,
    "scrcpy_last_exit": {"code": None, "error": ""},
    "screen_sleep_active": False,
    "trackpad_hook_active": False,
    "accessibility_needed": False,
    "transfer": {
        "transfer_active": False,
        "filename": "",
        "completed": 0,
        "total": 0,
        "last_error": "",
        "last_error_seq": 0,
        "last_success": "",
        "last_success_seq": 0,
    },
    "screen_state": {"awake": True, "locked": False, "reason": ""},
    "events": [],
}

_STATE.update(_load_prefs())


def _on_native_trackpad_swipe(start_nx: float, start_ny: float, direction: str) -> None:
    global _LAST_SWIPE_TS
    is_horiz = direction in ("left", "right")
    now = time.monotonic()
    if (now - _LAST_SWIPE_TS) < (0.11 if is_horiz else 0.16):
        return
    _LAST_SWIPE_TS = now

    with _STATE_LOCK:
        serial = _STATE["serial"] or TARGET_SERIAL
    if not serial:
        return
    w, h = get_device_screen_size(serial)
    x1 = int(start_nx * w)
    y1 = int(start_ny * h)
    ratio = 0.50 if is_horiz else 0.36
    dur_ms = 95 if is_horiz else 180

    if direction == "left":
        x2, y2 = max(20, x1 - int(w * ratio)), y1
    elif direction == "right":
        x2, y2 = min(w - 20, x1 + int(w * ratio)), y1
    elif direction == "up":
        x2, y2 = x1, max(20, y1 - int(h * ratio))
    else:
        x2, y2 = x1, min(h - 20, y1 + int(h * ratio))

    swipe_gesture(serial, x1, y1, x2, y2, duration_ms=dur_ms)


def _is_trackpad_swipe_enabled() -> bool:
    with _STATE_LOCK:
        return bool(_STATE["scrcpy_running"])


_TRACKPAD_INTERCEPTOR = TrackpadSwipeInterceptor(
    on_swipe_callback=_on_native_trackpad_swipe,
    is_enabled_callback=_is_trackpad_swipe_enabled,
)


def _play_mac_ring_chime() -> None:
    def _play() -> None:
        try:
            subprocess.run(
                ["afplay", "/System/Library/Sounds/Ping.aiff"],
                shell=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4.0,
            )
        except Exception:
            pass

    threading.Thread(target=_play, daemon=True).start()


def _http_json(
    url: str,
    method: str = "GET",
    payload: dict | None = None,
    timeout: float = 2.5,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    try:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if payload is not None else {}
        if extra_headers:
            headers.update(extra_headers)
        req = Request(url, data=data, headers=headers, method=method)
        with urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(body) if body else {}
    except Exception as exc:
        return 0, {"ok": False, "error": str(exc)}


def _list_discovered_peers() -> list[dict[str, Any]]:
    now = time.time()
    with _PEERS_LOCK:
        stale = [k for k, v in _DISCOVERED_PEERS.items() if now - v.get("last_seen", 0) > PEER_STALE_SECONDS]
        for k in stale:
            _DISCOVERED_PEERS.pop(k, None)
        return [dict(v) for v in _DISCOVERED_PEERS.values()]


def get_discovered_peers() -> list[dict[str, Any]]:
    return _list_discovered_peers()


def _clear_pin_challenge() -> None:
    with _PIN_LOCK:
        _PIN_STATE.update(
            {
                "active": False,
                "challenge_id": "",
                "pin": "",
                "expires_at": 0.0,
                "attempts": 0,
                "mode": "wifi",
                "peer_ip": "",
                "peer_port": BRIDGE_PORT,
                "peer_name": "",
                "peer_device_id": "",
                "error": "",
            }
        )


def _get_pin_public_state() -> dict[str, Any]:
    with _PIN_LOCK:
        active = bool(_PIN_STATE["active"])
        expires_at = float(_PIN_STATE["expires_at"] or 0.0)
        remaining = max(0, int(round(expires_at - time.time()))) if active else 0
        if active and remaining <= 0:
            _PIN_STATE["active"] = False
            _PIN_STATE["pin"] = ""
            _PIN_STATE["error"] = "PIN expired — select the device again."
            active = False
        return {
            "active": active,
            "challenge_id": _PIN_STATE["challenge_id"] if active else "",
            "pin": _PIN_STATE["pin"] if active else "",
            "expires_in": remaining,
            "mode": _PIN_STATE["mode"],
            "peer_name": _PIN_STATE["peer_name"],
            "error": _PIN_STATE["error"],
        }


def get_bridge_status() -> dict[str, Any]:
    with _STATE_LOCK:
        _STATE["scrcpy_running"] = _SCRCPY.is_running()
        _STATE["scrcpy_last_exit"] = _SCRCPY.get_last_exit_info()
        snap = dict(_STATE)
        snap["screen_state"] = dict(_STATE["screen_state"])
        snap["wifi_adb_status"] = dict(_STATE["wifi_adb_status"])
        snap["transfer"] = dict(_STATE["transfer"])
        snap["events"] = list(_STATE["events"])
    snap["peers"] = _list_discovered_peers()
    snap["pin_challenge"] = _get_pin_public_state()
    snap["usb_debugging_active"] = bool(snap["usb_detected"])
    return snap


def _probe_usb_companion_alive(timeout: float = 1.2) -> tuple[bool, dict]:
    """
    USB green flag requires BOTH:
    1) Companion HTTP /health responding with role == "android"
    2) Companion app actively open on Screen 1 (app_on_screen1 == True and Screen 1 state)
    Plugging in a USB cable alone never unlocks Connect.
    """
    status, data = _http_json(f"http://127.0.0.1:{COMPANION_FORWARD_PORT}/health", method="GET", timeout=timeout)
    if status != 200 or not data.get("ok") or data.get("role") != "android":
        return False, data
    on_screen1 = bool(data.get("app_on_screen1", True))
    st = str(data.get("state") or "")
    screen1_state = st in (STATE_DISCOVERING, STATE_USB_CHECK, STATE_MODE_SELECT, "")
    return (on_screen1 and screen1_state), data


_PIN_LOCK = threading.Lock()
_PIN_STATE: dict[str, Any] = {
    "active": False,
    "challenge_id": "",
    "pin": "",
    "expires_at": 0.0,
    "attempts": 0,
    "max_attempts": 5,
    "mode": "wifi",
    "peer_ip": "",
    "peer_port": BRIDGE_PORT,
    "peer_name": "",
    "peer_device_id": "",
    "error": "",
}

_GEN_LOCK = threading.Lock()
_SESSION_GENERATION = 0
_USB_POLL_EVENT = threading.Event()
manual_pairing_completed_this_session: bool = False
_QR_PAIR_LOCK = threading.Lock()
_QR_PAIR_STOP = threading.Event()
_QR_THREAD: threading.Thread | None = None
_MDNS_WARMUP_LOCK = threading.Lock()
_MDNS_WARMUP_STOP = threading.Event()
_MDNS_WARMUP_THREAD: threading.Thread | None = None
_MDNS_CACHE: dict[str, Any] = {"ts": 0.0, "peer_ip": "", "result": None}
_QR_PAIR_STATE: dict[str, Any] = {
    "active": False,
    "state": "idle",
    "message": "",
    "service_name": "",
    "serial": "",
    "error": "",
}


def _bump_session_generation() -> int:
    global _SESSION_GENERATION
    with _GEN_LOCK:
        _SESSION_GENERATION += 1
        return _SESSION_GENERATION


def _is_generation_stale(gen: int, cancel_event: threading.Event | None = None) -> bool:
    if _STOP_BG_EVENT.is_set():
        return True
    if cancel_event is not None and cancel_event.is_set():
        return True
    with _GEN_LOCK:
        return gen != _SESSION_GENERATION


def _is_wireless_adb_allowed() -> bool:
    """
    Central state gate for ALL wireless ADB subprocesses.
    Returns False on Screen 1 (before the 6-digit PIN wall is passed),
    in USB mode, or while terminating/idle.
    """
    if _STOP_BG_EVENT.is_set():
        return False
    with _STATE_LOCK:
        return (
            _STATE["machine_state"] == STATE_DASHBOARD
            and _STATE["mode"] == "wifi"
        )


def _is_usb_adb_polling_allowed() -> bool:
    """USB ADB polling runs ONLY after the user explicitly selects USB mode."""
    if _STOP_BG_EVENT.is_set() or not _USB_POLL_EVENT.is_set():
        return False
    with _STATE_LOCK:
        return (
            bool(_STATE.get("usb_polling_enabled"))
            and _STATE["mode"] == "usb"
            and _STATE["machine_state"] in (STATE_DISCOVERING, STATE_USB_CHECK, STATE_MODE_SELECT)
        )


def _set_manual_pairing_completed(completed: bool) -> None:
    """Update the strict in-session manual pairing proof flag (synced under _STATE_LOCK)."""
    global manual_pairing_completed_this_session
    with _STATE_LOCK:
        manual_pairing_completed_this_session = bool(completed)
        _STATE["wifi_adb_paired_this_session"] = bool(completed)


def _is_manual_pairing_completed() -> bool:
    with _STATE_LOCK:
        return bool(manual_pairing_completed_this_session and _STATE.get("wifi_adb_paired_this_session"))


set_wireless_adb_gate(_is_wireless_adb_allowed)
set_manual_pairing_gate(_is_manual_pairing_completed)


def _set_live_status(message: str, kind: str = "info") -> None:
    """Record a step-by-step live connectivity message surfaced via toast/status UI."""
    with _STATE_LOCK:
        if _STATE.get("live_status") != message or _STATE.get("live_status_kind") != kind:
            _STATE["live_status"] = message
            _STATE["live_status_kind"] = kind
            _STATE["live_status_seq"] = int(_STATE.get("live_status_seq") or 0) + 1


def _render_qr_data_url(payload: str) -> str:
    """Generate a crisp offline PNG QR code data URL using qrcode + pillow."""
    import qrcode  # type: ignore

    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=2,
    )
    qr.add_data(payload)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#0F1115", back_color="#FFFFFF")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{b64}"


def run_usb_preflight() -> dict[str, Any]:
    """
    USB-first pre-flight check run on startup and manual USB tab check.
    Retries briefly to avoid false fallback during ADB enumeration / adb reverse setup.
    Never auto-enters DASHBOARD.
    """
    global _LAST_USB_TUNNEL_SERIAL, _USB_TUNNEL_BACKOFF_UNTIL
    with _STATE_LOCK:
        if _STATE["machine_state"] in (STATE_CONNECTION_CONFIRMED, STATE_HANDSHAKING, STATE_DASHBOARD):
            return {"ok": True, "status": get_bridge_status()}
        _STATE["mode"] = "usb"
        _STATE["usb_polling_enabled"] = True
        _STATE["machine_state"] = STATE_USB_CHECK
        _STATE["last_error"] = None
    _USB_POLL_EVENT.set()
    _set_live_status("Searching for device...", "info")

    usb = {"connected": False, "serial": None, "error": None}
    for attempt in range(2):
        usb = detect_usb_device(TARGET_SERIAL)
        if usb.get("connected") and usb.get("serial"):
            break
        err_lower = str(usb.get("error") or "").lower()
        if "unauthorized" in err_lower:
            _set_live_status("Waiting for Allow USB debugging on your phone...", "warn")
            break
        if attempt == 0:
            time.sleep(0.35)

    if not usb.get("connected") or not usb.get("serial"):
        _LAST_USB_TUNNEL_SERIAL = ""
        _USB_TUNNEL_BACKOFF_UNTIL = 0.0
        err_text = str(usb.get("error") or "")
        is_unauth = "unauthorized" in err_text.lower()
        with _STATE_LOCK:
            _STATE["usb_detected"] = False
            _STATE["usb_tunnel_active"] = False
            _STATE["usb_companion_ready"] = False
            _STATE["device_model"] = ""
            if is_unauth:
                _STATE["mode"] = "usb"
                _STATE["host_ip"] = "127.0.0.1"
                _STATE["usb_fallback_notice"] = ""
                _STATE["last_error"] = err_text
            else:
                _STATE["mode"] = "wifi"
                _STATE["usb_polling_enabled"] = False
                _reset_target_state_locked()
                _STATE["host_ip"] = get_local_ipv4("wifi")
                _STATE["usb_fallback_notice"] = "No USB device connected — moving to Wi-Fi"
                _STATE["last_error"] = None
            _STATE["machine_state"] = STATE_MODE_SELECT
        if not is_unauth:
            _USB_POLL_EVENT.clear()
        if is_unauth:
            _set_live_status("Waiting for Allow USB debugging on your phone...", "warn")
        else:
            _set_live_status("No USB device — searching on Wi-Fi...", "info")
        return {
            "ok": False,
            "fallback": None if is_unauth else "wifi",
            "message": err_text if is_unauth else "No USB device connected — moving to Wi-Fi",
            "status": get_bridge_status(),
        }

    serial = usb["serial"]
    rev = setup_usb_reverse(serial, remote_port=USB_REVERSE_PORT, local_port=BRIDGE_PORT)
    fwd = setup_usb_forward(serial, remote_port=BRIDGE_PORT, local_port=COMPANION_FORWARD_PORT)
    fwd_usable = bool(fwd.get("ok") or fwd.get("already_in_use"))
    rev_usable = bool(rev.get("ok") or rev.get("already_in_use"))
    if rev_usable and fwd_usable:
        _LAST_USB_TUNNEL_SERIAL = serial
        _USB_TUNNEL_BACKOFF_UNTIL = 0.0
    model = get_device_model(serial)
    alive, health = _probe_usb_companion_alive(timeout=1.2) if fwd_usable else (False, {})
    tunnel_active = bool(alive or (rev_usable and fwd_usable))

    with _STATE_LOCK:
        _STATE["usb_detected"] = True
        _STATE["usb_tunnel_active"] = tunnel_active
        _STATE["usb_companion_ready"] = alive
        _STATE["serial"] = serial
        _STATE["device_model"] = health.get("device_name") or model
        _STATE["mode"] = "usb"
        _STATE["host_ip"] = "127.0.0.1"
        _STATE["usb_fallback_notice"] = ""
        _STATE["machine_state"] = STATE_MODE_SELECT
        if not rev.get("ok") and not rev.get("already_in_use"):
            _STATE["last_error"] = rev.get("error") or "adb reverse failed"
        elif not fwd.get("ok") and not fwd.get("already_in_use"):
            _STATE["last_error"] = fwd.get("error") or "adb forward failed"
        elif not alive:
            _STATE["last_error"] = "Open LinkBridge on your phone to enable USB handshake."
        else:
            _STATE["last_error"] = None

    if alive:
        _set_live_status("USB device ready — click Connect via USB", "ok")
    else:
        _set_live_status("USB connected — open LinkBridge on your phone", "warn")

    return {"ok": True, "usb_companion_ready": alive, "usb_tunnel_active": tunnel_active, "status": get_bridge_status()}


def _reset_target_state_locked() -> None:
    """Clear all USB/Wi-Fi target identity and pairing flags (must hold _STATE_LOCK)."""
    global manual_pairing_completed_this_session
    manual_pairing_completed_this_session = False
    _STATE["serial"] = None
    _STATE["ephemeral_wifi_adb_serial"] = ""
    _STATE["wifi_adb_paired_this_session"] = False
    _STATE["wifi_adb_status"] = {"ready": False, "paired": False, "serial": None, "hint": ""}
    _STATE["peer_ip"] = ""
    _STATE["peer_name"] = ""
    _STATE["peer_device_id"] = ""
    _STATE["device_model"] = ""
    _STATE["usb_detected"] = False
    _STATE["usb_tunnel_active"] = False
    _STATE["usb_companion_ready"] = False
    _STATE["usb_fallback_notice"] = ""
    _STATE["external_adb_reattached"] = False
    _STATE["mdns_discovery_state"] = "idle"
    _STATE["mdns_discovery_label"] = ""


def select_mode(mode: str) -> dict[str, Any]:
    if mode not in ("usb", "wifi"):
        return {"ok": False, "error": f"Invalid mode: {mode}"}

    with _STATE_LOCK:
        if _STATE["machine_state"] == STATE_DASHBOARD:
            return {"ok": False, "error": "Disconnect active session before switching mode."}
        _STATE["mode"] = mode
        _STATE["last_error"] = None
        _STATE["machine_state"] = STATE_MODE_SELECT
        if mode == "usb":
            _STATE["usb_fallback_notice"] = ""
            _STATE["host_ip"] = "127.0.0.1"
            _STATE["usb_polling_enabled"] = True
            _STATE["wifi_adb_paired_this_session"] = False
            _STATE["ephemeral_wifi_adb_serial"] = ""
            _STATE["wifi_adb_status"] = {"ready": False, "paired": False, "serial": None, "hint": ""}
        else:
            # Strict USB vs. Wi-Fi domain isolation: initialize completely blank Wi-Fi state & pause USB polling.
            _STATE["usb_polling_enabled"] = False
            _reset_target_state_locked()
            _STATE["host_ip"] = get_local_ipv4(mode)

    if mode == "usb":
        _set_manual_pairing_completed(False)
        _USB_POLL_EVENT.set()
        return run_usb_preflight()

    _USB_POLL_EVENT.clear()
    with _PEERS_LOCK:
        _DISCOVERED_PEERS.clear()
    cancel_wireless_adb_qr_pairing()
    _stop_adb_mdns_warmup()
    _clear_pin_challenge()
    if mode == "wifi":
        # Zero-trace rule: do NOT warm up ADB/mDNS before the 6-digit PIN wall is passed.
        _set_live_status("Searching for devices on Wi-Fi...", "info")

    return {"ok": True, "status": get_bridge_status()}


def _stop_adb_mdns_warmup(clear_cache: bool = True) -> None:
    global _MDNS_WARMUP_STOP, _MDNS_WARMUP_THREAD
    _MDNS_WARMUP_STOP.set()
    _bump_session_generation()
    with _MDNS_WARMUP_LOCK:
        if clear_cache:
            _MDNS_CACHE["ts"] = 0.0
            _MDNS_CACHE["peer_ip"] = ""
            _MDNS_CACHE["result"] = None
        _MDNS_WARMUP_THREAD = None
    if clear_cache:
        with _STATE_LOCK:
            _STATE["mdns_discovery_state"] = "idle"
            _STATE["mdns_discovery_label"] = ""


def _resolve_known_peer_ip(explicit_ip: str = "") -> str:
    """
    Reuse the Android device's IP already learned from the Screen 1 app-beacon
    so Wi-Fi pairing never waits on mDNS just to discover the IP.
    """
    cand = _normalize_ip(explicit_ip)
    if cand and cand != "127.0.0.1":
        return cand
    with _STATE_LOCK:
        st_ip = _normalize_ip(str(_STATE.get("peer_ip") or ""))
        st_dev = str(_STATE.get("peer_device_id") or "").strip()
    if st_ip and st_ip != "127.0.0.1":
        return st_ip
    with _SESSION_LOCK:
        sess_ip = _normalize_ip(str(_SESSION_STATE.get("peer_ip") or ""))
        sess_dev = str(_SESSION_STATE.get("peer_device_id") or "").strip()
    if sess_ip and sess_ip != "127.0.0.1":
        return sess_ip
    target_dev = st_dev or sess_dev
    if target_dev:
        with _PEERS_LOCK:
            peer = _DISCOVERED_PEERS.get(target_dev)
        if peer:
            b_ip = _normalize_ip(str(peer.get("ip") or ""))
            if b_ip and b_ip != "127.0.0.1":
                with _STATE_LOCK:
                    if not _STATE.get("peer_ip"):
                        _STATE["peer_ip"] = b_ip
                return b_ip
    return ""


def _start_post_pin_adb_mdns_warmup(peer_ip: str) -> None:
    """
    Start a tight, low-latency, read-only mDNS discovery loop (~250ms interval,
    native dns-sd first) the MOMENT the user passes the session pairing key
    (second wall). Uses ADB_MDNS_AUTO_CONNECT=0 (ADB_MDNS_OPENSCREEN unset).
    NEVER runs on Screen 1 and NEVER calls `adb pair` or `adb connect`.
    """
    global _MDNS_WARMUP_STOP, _MDNS_WARMUP_THREAD
    resolved_ip = _resolve_known_peer_ip(peer_ip)
    _QR_PAIR_STOP.set()
    _stop_adb_mdns_warmup(clear_cache=True)
    cancel_ev = threading.Event()
    _MDNS_WARMUP_STOP = cancel_ev
    gen = _bump_session_generation()
    with _STATE_LOCK:
        _STATE["mdns_discovery_state"] = "discovering"
        _STATE["mdns_discovery_label"] = (
            f"IP cached ({resolved_ip}) — waiting for Wireless Debugging port..."
            if resolved_ip
            else "Discovering IP & port..."
        )

    def _worker() -> None:
        if _is_generation_stale(gen, cancel_ev) or not _is_wireless_adb_allowed():
            return
        # Fast non-destructive start-server (no wasted kill+sleep) using ADB_MDNS_AUTO_CONNECT=0.
        warmup_adb_mdns_server(restart=False)
        while not _is_generation_stale(gen, cancel_ev) and _is_wireless_adb_allowed():
            with _STATE_LOCK:
                already_ready = bool(_STATE.get("wifi_adb_status", {}).get("ready"))
            if already_ready or _is_generation_stale(gen, cancel_ev):
                break
            res = discover_mdns_wireless_adb(
                resolved_ip,
                timeout=1.0,
                include_bonjour=True,
                cancel_event=cancel_ev,
                strict_peer_ip=bool(resolved_ip),
                service_types=("_adb-tls-pairing._tcp", "_adb-tls-connect._tcp"),
            )
            if _is_generation_stale(gen, cancel_ev):
                break
            with _MDNS_WARMUP_LOCK:
                _MDNS_CACHE["ts"] = time.monotonic()
                _MDNS_CACHE["peer_ip"] = resolved_ip
                _MDNS_CACHE["result"] = res
            disc_ip = str(res.get("suggested_ip") or resolved_ip or "").strip()
            disc_port = str(res.get("suggested_pair_port") or res.get("suggested_connect_port") or "").strip()
            if res.get("ok") and disc_ip and disc_port:
                with _STATE_LOCK:
                    if not _is_generation_stale(gen, cancel_ev):
                        _STATE["mdns_discovery_state"] = "discovered"
                        _STATE["mdns_discovery_label"] = f"IP discovered ({disc_ip}:{disc_port})"
                # IP + port locked in — stop polling immediately so cache is reused cleanly.
                break
            else:
                with _STATE_LOCK:
                    if not _is_generation_stale(gen, cancel_ev) and _STATE.get("mdns_discovery_state") != "discovered":
                        _STATE["mdns_discovery_state"] = "discovering"
                        _STATE["mdns_discovery_label"] = (
                            f"IP cached ({resolved_ip}) — waiting for Wireless Debugging port..."
                            if resolved_ip
                            else "Discovering IP & port..."
                        )
            cancel_ev.wait(0.25)

    t = threading.Thread(target=_worker, name="lb-mdns-warmup", daemon=True)
    with _MDNS_WARMUP_LOCK:
        _MDNS_WARMUP_THREAD = t
    t.start()


def _enter_confirmed_and_handshake(
    session_id: str,
    token: str,
    mode: str,
    peer_ip: str,
    peer_port: int,
    peer_name: str,
    peer_device_id: str,
    serial: str | None,
    confirm_url: str | None = None,
) -> None:
    """Transition through CONNECTION_CONFIRMED -> HANDSHAKING -> DASHBOARD (~1.3s)."""
    norm_ip = _normalize_ip(peer_ip)
    with _SESSION_LOCK:
        _SESSION_STATE["session_active"] = True
        _SESSION_STATE["session_id"] = session_id
        _SESSION_STATE["lease_token"] = token
        _SESSION_STATE["last_heartbeat"] = time.time()
        _SESSION_STATE["peer_ip"] = norm_ip
        _SESSION_STATE["peer_port"] = peer_port
        _SESSION_STATE["peer_name"] = peer_name
        _SESSION_STATE["peer_device_id"] = peer_device_id

    with _STATE_LOCK:
        _STATE["machine_state"] = STATE_CONNECTION_CONFIRMED
        _STATE["mode"] = mode
        _STATE["serial"] = serial
        _STATE["session_id"] = session_id
        _STATE["peer_name"] = peer_name
        _STATE["peer_ip"] = norm_ip
        _STATE["peer_device_id"] = peer_device_id
        _STATE["last_error"] = None
        _STATE["usb_fallback_notice"] = ""
    _set_live_status("Connection made — verifying secure link...", "info")

    def _finish() -> None:
        time.sleep(HANDSHAKE_CONFIRM_DELAY_SECONDS * 0.5)
        with _SESSION_LOCK:
            if not _SESSION_STATE["session_active"] or _SESSION_STATE["session_id"] != session_id:
                return
        with _STATE_LOCK:
            _STATE["machine_state"] = STATE_HANDSHAKING

        if confirm_url:
            code, resp = _http_json(
                confirm_url,
                method="POST",
                payload={"session_id": session_id, "token": token},
                timeout=3.0,
                extra_headers={
                    "X-LinkBridge-Token": token,
                    "X-LinkBridge-Device-Id": _MAC_DEVICE_ID,
                },
            )
            if code != 200 or not resp.get("ok"):
                _set_live_status("Connection failed — click to retry", "error")
                terminate_session(notify_peer=False)
                return

        time.sleep(HANDSHAKE_CONFIRM_DELAY_SECONDS * 0.5)
        with _SESSION_LOCK:
            if not _SESSION_STATE["session_active"] or _SESSION_STATE["session_id"] != session_id:
                return
            _SESSION_STATE["last_heartbeat"] = time.time()

        screen_state = {"awake": True, "locked": False, "reason": ""}
        if serial:
            screen_state = get_device_screen_state(serial)

        with _STATE_LOCK:
            _STATE["paired"] = True
            _STATE["connected"] = True
            _STATE["screen_state"] = screen_state
            _STATE["machine_state"] = STATE_DASHBOARD
        _set_live_status("Connected!", "ok")
        if mode == "wifi" and norm_ip and norm_ip != "127.0.0.1":
            # Immediately begin tight read-only IP & port discovery right after session pairing key succeeds.
            _start_post_pin_adb_mdns_warmup(norm_ip)

    threading.Thread(target=_finish, daemon=True).start()


def connect_usb_direct() -> dict[str, Any]:
    """
    Manual user-triggered USB handshake (only after USB_CHECK detected the phone).
    Enters CONNECTION_CONFIRMED -> HANDSHAKING -> DASHBOARD on both sides.
    """
    usb = detect_usb_device(TARGET_SERIAL)
    if not usb.get("connected") or not usb.get("serial"):
        err = usb.get("error") or "No USB device connected"
        with _STATE_LOCK:
            _STATE["usb_detected"] = False
            _STATE["usb_companion_ready"] = False
            _STATE["last_error"] = err
        return {"ok": False, "error": err}

    serial = usb["serial"]
    rev = setup_usb_reverse(serial, remote_port=USB_REVERSE_PORT, local_port=BRIDGE_PORT)
    fwd = setup_usb_forward(serial, remote_port=BRIDGE_PORT, local_port=COMPANION_FORWARD_PORT)
    fwd_usable = bool(fwd.get("ok") or fwd.get("already_in_use"))
    rev_usable = bool(rev.get("ok") or rev.get("already_in_use"))
    if not rev_usable:
        err = rev.get("error") or "adb reverse failed"
        with _STATE_LOCK:
            _STATE["last_error"] = err
        return {"ok": False, "error": err}

    if not fwd_usable:
        err = fwd.get("error") or "adb forward failed"
        with _STATE_LOCK:
            _STATE["last_error"] = err
        return {"ok": False, "error": err}

    with _STATE_LOCK:
        _STATE["machine_state"] = STATE_CONNECTING
        _STATE["last_error"] = None
    _set_live_status("Connecting over USB...", "info")

    session_id = str(uuid.uuid4())
    token = _generate_session_token()
    init_url = f"http://127.0.0.1:{COMPANION_FORWARD_PORT}/handshake/initiate"
    confirm_url = f"http://127.0.0.1:{COMPANION_FORWARD_PORT}/handshake/confirm"

    code, resp = _http_json(
        init_url,
        method="POST",
        payload={
            "session_id": session_id,
            "token": token,
            "peer_name": _MAC_DEVICE_NAME,
            "peer_device_id": _MAC_DEVICE_ID,
            "peer_ip": "127.0.0.1",
            "peer_port": USB_REVERSE_PORT,
            "mode": "usb",
        },
        timeout=3.5,
    )
    if code != 200 or not resp.get("ok"):
        err = "LinkBridge companion app is not open on your phone. Open it and tap Connect via USB."
        with _STATE_LOCK:
            _STATE["machine_state"] = STATE_MODE_SELECT
            _STATE["usb_companion_ready"] = False
            _STATE["last_error"] = err
        _set_live_status("Connection failed — click to retry", "error")
        return {"ok": False, "error": err}

    peer_name = str(resp.get("device_name") or get_device_model(serial))
    peer_device_id = str(resp.get("device_id") or "")
    _enter_confirmed_and_handshake(
        session_id=session_id,
        token=token,
        mode="usb",
        peer_ip="127.0.0.1",
        peer_port=COMPANION_FORWARD_PORT,
        peer_name=peer_name,
        peer_device_id=peer_device_id,
        serial=serial,
        confirm_url=confirm_url,
    )
    return {"ok": True, "status": get_bridge_status()}


def initiate_pin_pairing(device_id: str, mode: str | None = None) -> dict[str, Any]:
    """
    Start a strict 60-second 6-digit PIN gate for Wi-Fi pairing.
    NEVER issues a session token or enters Screen 2 until Android verifies this PIN.
    """
    with _PEERS_LOCK:
        peer = _DISCOVERED_PEERS.get(device_id)
        if not peer:
            peer = next((p for p in _DISCOVERED_PEERS.values() if p.get("ip") == device_id), None)

    if not peer:
        return {"ok": False, "error": "Selected device is no longer reachable on this network."}
    if peer.get("ready") is False:
        return {
            "ok": False,
            "setup_needed": True,
            "error": "Setup needed on phone/tablet — follow the guide in the app.",
        }

    peer_ip = _normalize_ip(str(peer.get("ip", "")))
    peer_port = int(peer.get("port", BRIDGE_PORT))
    peer_name = str(peer.get("device_name") or "Android Phone")
    peer_device_id = str(peer.get("device_id") or device_id)
    active_mode = mode or str(peer.get("mode") or _STATE["mode"] or "wifi")
    if active_mode == "usb":
        active_mode = "wifi"

    challenge_id = str(uuid.uuid4())
    pin = f"{secrets.randbelow(1_000_000):06d}"
    expires_at = time.time() + 60.0
    local_ip = get_local_ipv4(active_mode)

    with _PIN_LOCK:
        _PIN_STATE.update(
            {
                "active": True,
                "challenge_id": challenge_id,
                "pin": pin,
                "expires_at": expires_at,
                "attempts": 0,
                "max_attempts": 5,
                "mode": active_mode,
                "peer_ip": peer_ip,
                "peer_port": peer_port,
                "peer_name": peer_name,
                "peer_device_id": peer_device_id,
                "error": "",
            }
        )

    _set_live_status(f"Verify 6-digit PIN on {peer_name}...", "info")

    # PIN itself is intentionally NOT sent over the network — human reads & enters it on phone.
    code, resp = _http_json(
        f"http://{peer_ip}:{peer_port}/handshake/pin/challenge",
        method="POST",
        payload={
            "challenge_id": challenge_id,
            "peer_name": _MAC_DEVICE_NAME,
            "peer_device_id": _MAC_DEVICE_ID,
            "peer_ip": local_ip,
            "peer_port": BRIDGE_PORT,
            "mode": active_mode,
            "expires_in": 60,
        },
        timeout=3.5,
    )
    if code != 200 or not resp.get("ok"):
        _clear_pin_challenge()
        err = resp.get("error") or f"Could not reach {peer_name} to start PIN verification."
        _set_live_status("Connection failed — click to retry", "error")
        return {"ok": False, "error": err, "status": get_bridge_status()}

    return {
        "ok": True,
        "challenge_id": challenge_id,
        "pin": pin,
        "expires_in": 60,
        "peer_name": peer_name,
        "status": get_bridge_status(),
    }


def cancel_pin_pairing() -> dict[str, Any]:
    _clear_pin_challenge()
    with _STATE_LOCK:
        if _STATE["machine_state"] != STATE_DASHBOARD:
            _STATE["machine_state"] = STATE_MODE_SELECT
    _set_live_status("PIN verification cancelled", "info")
    return {"ok": True, "status": get_bridge_status()}


def _handle_incoming_pin_request(payload: dict[str, Any], client_ip: str) -> tuple[int, dict[str, Any]]:
    with _SESSION_LOCK:
        if _SESSION_STATE["session_active"]:
            return 401, {"ok": False, "error": "Unauthorized: session already locked to another device"}
    with _STATE_LOCK:
        if _STATE["machine_state"] not in (STATE_DISCOVERING, STATE_USB_CHECK, STATE_MODE_SELECT):
            return 401, {"ok": False, "error": "Unauthorized: pairing unavailable"}

    peer_device_id = str(payload.get("peer_device_id") or "").strip()
    if not peer_device_id:
        return 401, {"ok": False, "error": "Missing peer_device_id"}

    mode = str(payload.get("mode") or "wifi")
    if mode == "usb":
        return 401, {"ok": False, "error": "Use USB direct tunnel for USB mode"}

    challenge_id = str(uuid.uuid4())
    pin = f"{secrets.randbelow(1_000_000):06d}"
    peer_port = int(payload.get("peer_port") or BRIDGE_PORT)
    peer_name = str(payload.get("peer_name") or "Android Phone")

    with _PIN_LOCK:
        _PIN_STATE.update(
            {
                "active": True,
                "challenge_id": challenge_id,
                "pin": pin,
                "expires_at": time.time() + 60.0,
                "attempts": 0,
                "max_attempts": 5,
                "mode": mode,
                "peer_ip": client_ip,
                "peer_port": peer_port,
                "peer_name": peer_name,
                "peer_device_id": peer_device_id,
                "error": "",
            }
        )
    _set_live_status(f"Enter 6-digit PIN on {peer_name} to connect", "info")
    return 200, {
        "ok": True,
        "challenge_id": challenge_id,
        "expires_in": 60,
        "device_name": _MAC_DEVICE_NAME,
        "device_id": _MAC_DEVICE_ID,
    }


def _handle_incoming_pin_verify(payload: dict[str, Any], client_ip: str) -> tuple[int, dict[str, Any]]:
    challenge_id = str(payload.get("challenge_id") or "").strip()
    submitted_pin = re.sub(r"\D+", "", str(payload.get("pin") or ""))
    peer_device_id = str(payload.get("peer_device_id") or "").strip()

    with _PIN_LOCK:
        if not _PIN_STATE["active"]:
            return 401, {"ok": False, "error": "No active PIN challenge — start pairing again."}
        if time.time() > float(_PIN_STATE["expires_at"]):
            _PIN_STATE["active"] = False
            _PIN_STATE["pin"] = ""
            _PIN_STATE["error"] = "PIN expired — select the device again."
            return 401, {"ok": False, "error": "PIN expired — select the device again."}
        if challenge_id != _PIN_STATE["challenge_id"]:
            return 401, {"ok": False, "error": "Invalid pairing challenge."}
        if peer_device_id != _PIN_STATE["peer_device_id"] or not _ip_matches_peer(client_ip, _PIN_STATE["peer_ip"]):
            return 401, {"ok": False, "error": "Unauthorized device for this PIN challenge."}

        if len(submitted_pin) != 6 or not secrets.compare_digest(submitted_pin, str(_PIN_STATE["pin"])):
            _PIN_STATE["attempts"] = int(_PIN_STATE["attempts"]) + 1
            if _PIN_STATE["attempts"] >= int(_PIN_STATE["max_attempts"]):
                _PIN_STATE["active"] = False
                _PIN_STATE["pin"] = ""
                _PIN_STATE["error"] = "Too many wrong attempts — pairing reset."
                return 401, {"ok": False, "error": "Too many wrong PIN attempts — pairing reset."}
            left = int(_PIN_STATE["max_attempts"]) - int(_PIN_STATE["attempts"])
            _PIN_STATE["error"] = f"Incorrect PIN ({left} tries left)"
            return 401, {"ok": False, "error": f"Incorrect PIN — {left} attempts left."}

        mode = str(_PIN_STATE["mode"])
        peer_ip = str(_PIN_STATE["peer_ip"])
        peer_port = int(_PIN_STATE["peer_port"])
        peer_name = str(payload.get("peer_name") or _PIN_STATE["peer_name"] or "Android Phone")
        _PIN_STATE.update({"active": False, "pin": "", "challenge_id": "", "error": ""})

    session_id = str(uuid.uuid4())
    token = _generate_session_token()
    # Never inherit a pre-existing USB-authorized ADB key or wireless `_adb-tls-connect._tcp`
    # endpoint into a fresh Wi-Fi session. Require explicit in-session QR or 6-digit pairing.
    _set_manual_pairing_completed(False)
    with _STATE_LOCK:
        _STATE["ephemeral_wifi_adb_serial"] = ""
        _STATE["wifi_adb_status"] = {
            "ready": False,
            "paired": False,
            "serial": None,
            "hint": "Pair Wireless ADB with QR code or 6-digit code to mirror over Wi-Fi.",
        }

    _enter_confirmed_and_handshake(
        session_id=session_id,
        token=token,
        mode=mode,
        peer_ip=peer_ip,
        peer_port=peer_port,
        peer_name=peer_name,
        peer_device_id=peer_device_id,
        serial=None,
        confirm_url=None,
    )
    return 200, {
        "ok": True,
        "session_id": session_id,
        "token": token,
        "device_name": _MAC_DEVICE_NAME,
        "device_id": _MAC_DEVICE_ID,
        "state": STATE_CONNECTION_CONFIRMED,
    }


def notify_android_adb_guide() -> dict[str, Any]:
    """Tell the paired Android app (Screen 2) to highlight the Wireless Debugging guide."""
    with _SESSION_LOCK:
        active = bool(_SESSION_STATE["session_active"])
        sid = str(_SESSION_STATE["session_id"])
        tok = str(_SESSION_STATE["lease_token"])
        peer_ip = str(_SESSION_STATE["peer_ip"])
        peer_port = int(_SESSION_STATE["peer_port"] or BRIDGE_PORT)
    if not active or not peer_ip or not tok:
        return {"ok": False, "error": "No active session"}
    code, resp = _http_json(
        f"http://{peer_ip}:{peer_port}/adb/guide",
        method="POST",
        payload={"session_id": sid},
        timeout=2.0,
        extra_headers={
            "X-LinkBridge-Token": tok,
            "X-LinkBridge-Device-Id": _MAC_DEVICE_ID,
        },
    )
    return {"ok": code == 200 and bool(resp.get("ok"))}


def connect_to_peer(device_id: str, mode: str | None = None) -> dict[str, Any]:
    """Strict security wall: Wi-Fi peer clicks ALWAYS enter the 6-digit PIN gate."""
    return initiate_pin_pairing(device_id=device_id, mode=mode)


def check_wifi_adb_status(peer_ip: str = "") -> dict[str, Any]:
    if not _is_wireless_adb_allowed():
        return {
            "ready": False,
            "paired": False,
            "serial": None,
            "blocked": True,
            "hint": "Pair Wireless ADB with QR code or 6-digit code after connecting.",
        }
    with _STATE_LOCK:
        mode = _STATE["mode"]
        paired_this_session = bool(_STATE.get("wifi_adb_paired_this_session"))
        target_ip = (peer_ip or _STATE["peer_ip"] or "").strip()

    if mode == "wifi" and not paired_this_session:
        status = {
            "ready": False,
            "paired": False,
            "serial": None,
            "hint": "Pair Wireless ADB with QR code or 6-digit code to mirror over Wi-Fi.",
        }
        with _STATE_LOCK:
            _STATE["wifi_adb_status"] = status
        return status

    status = check_wifi_adb_ready(target_ip)
    with _STATE_LOCK:
        _STATE["wifi_adb_status"] = status
        if status.get("ready") and status.get("serial"):
            _STATE["serial"] = status["serial"]
    return status


def discover_wireless_adb(peer_ip: str = "") -> dict[str, Any]:
    """
    Strictly read-only wireless ADB mDNS discovery for the 6-Digit Code tab.
    NEVER calls `adb connect` on a pre-existing `_adb-tls-connect._tcp` endpoint.
    Only reports `already_connected` if explicit pairing already succeeded in the
    current Wi-Fi session.
    """
    if not _is_wireless_adb_allowed():
        return {
            "ok": False,
            "blocked": True,
            "already_connected": False,
            "suggested_ip": "",
            "suggested_connect_port": "",
            "suggested_pair_port": "",
            "connect_targets": [],
            "pairing_targets": [],
            "error": "Wireless ADB discovery is blocked on Screen 1.",
            "status": get_bridge_status(),
        }
    target_ip = _resolve_known_peer_ip(peer_ip)
    with _STATE_LOCK:
        paired_this_session = bool(_STATE.get("wifi_adb_paired_this_session"))

    if paired_this_session:
        ready = check_wifi_adb_ready(target_ip, allow_mdns_probe=False)
        if ready.get("ready") and ready.get("serial"):
            with _STATE_LOCK:
                _STATE["serial"] = ready["serial"]
                _STATE["wifi_adb_status"] = ready
            return {
                "ok": True,
                "already_connected": True,
                "serial": ready["serial"],
                "suggested_ip": target_ip or ready["serial"].split(":", 1)[0],
                "suggested_connect_port": ready["serial"].split(":", 1)[1] if ":" in ready["serial"] else "",
                "suggested_pair_port": "",
                "status": get_bridge_status(),
            }

    with _MDNS_WARMUP_LOCK:
        cached_res = _MDNS_CACHE.get("result")
        cached_age = time.monotonic() - float(_MDNS_CACHE.get("ts") or 0.0)
        cached_ip = str(_MDNS_CACHE.get("peer_ip") or "")

    if (
        cached_res is not None
        and cached_age < 60.0
        and (not target_ip or cached_ip == target_ip)
        and (cached_res.get("pairing_targets") or cached_res.get("connect_targets"))
    ):
        mdns = cached_res
    else:
        want_svcs = (
            ("_adb-tls-pairing._tcp", "_adb-tls-connect._tcp")
            if paired_this_session
            else ("_adb-tls-pairing._tcp",)
        )
        mdns = discover_mdns_wireless_adb(
            target_ip,
            timeout=1.0,
            include_bonjour=True,
            strict_peer_ip=bool(target_ip),
            service_types=want_svcs,
        )
        with _MDNS_WARMUP_LOCK:
            _MDNS_CACHE["ts"] = time.monotonic()
            _MDNS_CACHE["peer_ip"] = target_ip
            _MDNS_CACHE["result"] = mdns
        disc_ip = str(mdns.get("suggested_ip") or "").strip()
        disc_port = str(mdns.get("suggested_pair_port") or mdns.get("suggested_connect_port") or "").strip()
        if mdns.get("ok") and disc_ip and disc_port:
            with _STATE_LOCK:
                _STATE["mdns_discovery_state"] = "discovered"
                _STATE["mdns_discovery_label"] = f"IP discovered ({disc_ip}:{disc_port})"

    return {
        "ok": bool(mdns.get("ok")),
        "already_connected": False,
        "suggested_ip": mdns.get("suggested_ip") or target_ip,
        "suggested_connect_port": mdns.get("suggested_connect_port", "") if paired_this_session else "",
        "suggested_pair_port": mdns.get("suggested_pair_port", ""),
        "connect_targets": mdns.get("connect_targets", []) if paired_this_session else [],
        "pairing_targets": mdns.get("pairing_targets", []),
        "error": mdns.get("error"),
        "status": get_bridge_status(),
    }


def _clear_mdns_cache() -> None:
    with _MDNS_WARMUP_LOCK:
        _MDNS_CACHE["ts"] = 0.0
        _MDNS_CACHE["peer_ip"] = ""
        _MDNS_CACHE["result"] = None


def _pick_fresh_connect_port(
    mdns: dict[str, Any],
    paired_ip: str,
    refused_endpoints: set[str],
) -> str:
    """Select a live `_adb-tls-connect._tcp` port strictly for `paired_ip`, skipping refused endpoints."""
    if not mdns.get("ok"):
        return ""
    for ct in mdns.get("connect_targets", []):
        if ct.get("ip") != paired_ip:
            continue
        port = str(ct.get("port") or "").strip()
        if port and f"{paired_ip}:{port}" not in refused_endpoints:
            return port
    suggested_ip = str(mdns.get("suggested_ip") or "").strip()
    suggested_port = str(mdns.get("suggested_connect_port") or "").strip()
    if suggested_ip == paired_ip and suggested_port and f"{paired_ip}:{suggested_port}" not in refused_endpoints:
        return suggested_port
    return ""


def _resolve_and_connect_paired_ip(
    target_ip: str,
    start_gen: int,
    explicit_port: str = "",
) -> dict[str, Any]:
    """
    Resolve live `_adb-tls-connect._tcp` for `target_ip` with short backoff and
    bounded retries. Never hammers a stale/refused port and checks cancellation/
    generation before every mDNS lookup, before every `adb connect`, and right
    after every wait.
    """
    cancel_ev = _QR_PAIR_STOP
    if _is_generation_stale(start_gen, cancel_ev):
        return {"ok": False, "error": "Session ended — pairing cancelled."}
    if not _is_manual_pairing_completed():
        return {
            "ok": False,
            "blocked": True,
            "error": "Manual QR scan or 6-digit pairing code must succeed in this session before adb connect.",
        }

    refused_endpoints: set[str] = set()
    backoffs = (0.8, 1.4, 2.0)
    last_refused_port = ""
    last_error = ""
    attempts = 0
    max_attempts = 4

    candidate_port = str(explicit_port or "").strip()
    if not candidate_port:
        # Brief settle pause after `adb pair` so Android finishes rotating off any old connect port.
        cancel_ev.wait(0.8)
        if _is_generation_stale(start_gen, cancel_ev):
            return {"ok": False, "error": "Session ended — pairing cancelled."}

    while attempts < max_attempts and not _is_generation_stale(start_gen, cancel_ev):
        if not candidate_port:
            if _is_generation_stale(start_gen, cancel_ev):
                return {"ok": False, "error": "Session ended — pairing cancelled."}
            _clear_mdns_cache()
            mdns = discover_mdns_wireless_adb(
                target_ip,
                timeout=1.0,
                include_bonjour=True,
                cancel_event=cancel_ev,
                strict_peer_ip=True,
                service_types=("_adb-tls-connect._tcp",),
            )
            if _is_generation_stale(start_gen, cancel_ev):
                return {"ok": False, "error": "Session ended — pairing cancelled."}
            candidate_port = _pick_fresh_connect_port(mdns, target_ip, refused_endpoints)
            if not candidate_port:
                if attempts < len(backoffs):
                    cancel_ev.wait(backoffs[attempts])
                    if _is_generation_stale(start_gen, cancel_ev):
                        return {"ok": False, "error": "Session ended — pairing cancelled."}
                attempts += 1
                continue

        if _is_generation_stale(start_gen, cancel_ev):
            return {"ok": False, "error": "Session ended — connection cancelled."}
        if not _is_manual_pairing_completed():
            return {
                "ok": False,
                "blocked": True,
                "error": "Manual QR scan or 6-digit pairing code must succeed in this session before adb connect.",
            }

        ep = f"{target_ip}:{candidate_port}"
        attempts += 1
        conn = connect_wireless_adb(target_ip, candidate_port)
        if _is_generation_stale(start_gen, cancel_ev):
            disconnect_wireless_adb(ep)
            return {"ok": False, "error": "Session ended — connection cancelled."}
        if conn.get("ok") and conn.get("serial"):
            return {"ok": True, "serial": str(conn["serial"]), "phase": "connected"}

        last_error = str(conn.get("error") or f"Could not connect ADB to {ep}.")
        if conn.get("connection_refused"):
            refused_endpoints.add(ep)
            last_refused_port = candidate_port
            _clear_mdns_cache()
            # Port likely rotated — wait briefly and re-query live mDNS instead of hammering it.
            candidate_port = ""
            if attempts < len(backoffs):
                cancel_ev.wait(backoffs[attempts])
                if _is_generation_stale(start_gen, cancel_ev):
                    return {"ok": False, "error": "Session ended — connection cancelled."}
            continue

        # Non-refused failure: clear candidate and allow bounded retry on live mDNS.
        refused_endpoints.add(ep)
        candidate_port = ""
        if attempts < len(backoffs):
            cancel_ev.wait(backoffs[attempts])
            if _is_generation_stale(start_gen, cancel_ev):
                return {"ok": False, "error": "Session ended — connection cancelled."}

    if _is_generation_stale(start_gen, cancel_ev):
        return {"ok": False, "error": "Session ended — connection cancelled."}
    if last_refused_port:
        msg = f"Connection refused on port {last_refused_port} — verify Wireless debugging is ON, then tap Retry Connect."
        return {"ok": False, "paired_only": True, "phase": "connect_refused", "error": msg, "message": msg}
    msg = "Paired — waiting for connect port..."
    return {"ok": False, "paired_only": True, "phase": "waiting_connect_port", "error": last_error or msg, "message": msg}


def pair_and_connect_wireless_adb(
    ip: str,
    pair_port: str,
    code: str,
    debug_port: str = "",
) -> dict[str, Any]:
    """
    Execute `adb pair <ip>:<pair_port> <code>` followed by bounded live mDNS
    resolution and `adb connect <ip>:<debug_port>`, never retrying a refused stale port.
    """
    if not _is_wireless_adb_allowed():
        return {"ok": False, "blocked": True, "error": "Wireless ADB pairing is blocked on Screen 1."}
    with _STATE_LOCK:
        target_ip = (ip or _STATE["peer_ip"] or "").strip()
        paired_this_session = bool(_STATE.get("wifi_adb_paired_this_session"))
    with _GEN_LOCK:
        start_gen = _SESSION_GENERATION

    if not target_ip:
        return {"ok": False, "error": "Enter your phone's Wi-Fi IP address."}

    clean_pair_port = str(pair_port or "").strip()
    clean_code = str(code or "").strip()
    if not paired_this_session:
        if not clean_pair_port:
            return {"ok": False, "error": "Wait for the Pairing Port (or enter it under Advanced) before connecting."}
        if not clean_code:
            return {"ok": False, "error": "Enter the 6-digit pairing code shown on your phone."}
        if _is_generation_stale(start_gen):
            return {"ok": False, "error": "Session ended — pairing cancelled."}
        paired = pair_wireless_adb(target_ip, clean_pair_port, clean_code)
        if _is_generation_stale(start_gen):
            return {"ok": False, "error": "Session ended — pairing cancelled."}
        if not paired.get("ok"):
            return {"ok": False, "error": paired.get("error") or "Wireless ADB pairing failed."}
        _set_manual_pairing_completed(True)
        _clear_mdns_cache()
    elif clean_pair_port and clean_code:
        if _is_generation_stale(start_gen):
            return {"ok": False, "error": "Session ended — pairing cancelled."}
        paired = pair_wireless_adb(target_ip, clean_pair_port, clean_code)
        if _is_generation_stale(start_gen):
            return {"ok": False, "error": "Session ended — pairing cancelled."}
        if not paired.get("ok"):
            return {"ok": False, "error": paired.get("error") or "Wireless ADB pairing failed."}
        _clear_mdns_cache()

    with _QR_PAIR_LOCK:
        _QR_PAIR_STATE["paired_ip"] = target_ip

    conn_res = _resolve_and_connect_paired_ip(target_ip, start_gen, explicit_port=str(debug_port or "").strip())
    if not conn_res.get("ok") or not conn_res.get("serial"):
        phase = str(conn_res.get("phase") or "")
        if phase:
            with _QR_PAIR_LOCK:
                _QR_PAIR_STATE.update(
                    {
                        "active": False,
                        "state": phase,
                        "paired_ip": target_ip,
                        "message": str(conn_res.get("message") or conn_res.get("error") or ""),
                        "error": str(conn_res.get("error") or ""),
                    }
                )
        return conn_res

    serial = str(conn_res["serial"])
    _MDNS_WARMUP_STOP.set()
    with _STATE_LOCK:
        _STATE["serial"] = serial
        _STATE["ephemeral_wifi_adb_serial"] = serial
        _STATE["wifi_adb_paired_this_session"] = True
        _STATE["mdns_discovery_state"] = "idle"
        _STATE["mdns_discovery_label"] = ""
        _STATE["wifi_adb_status"] = {
            "ready": True,
            "paired": True,
            "serial": serial,
            "port_5555_open": serial.endswith(":5555"),
            "hint": "",
        }
        _STATE["last_error"] = None
    _set_live_status("Wireless ADB connected!", "ok")
    threading.Thread(target=bring_companion_to_foreground, args=(serial,), daemon=True).start()
    return {"ok": True, "serial": serial, "phase": "connected", "status": get_bridge_status()}


def retry_wireless_adb_connect(peer_ip: str = "") -> dict[str, Any]:
    """
    One-click post-pairing Retry Connect: clears `_MDNS_CACHE`, re-queries live
    `_adb-tls-connect._tcp` strictly for the paired IP, and connects once gates pass.
    Never bypasses `manual_pairing_completed_this_session`.
    """
    if not _is_wireless_adb_allowed():
        return {"ok": False, "blocked": True, "error": "Wireless ADB blocked on Screen 1."}
    if not _is_manual_pairing_completed():
        return {
            "ok": False,
            "blocked": True,
            "error": "Manual QR scan or 6-digit pairing code must succeed in this session before adb connect.",
        }
    with _QR_PAIR_LOCK:
        remembered_paired_ip = str(_QR_PAIR_STATE.get("paired_ip") or "").strip()
    target_ip = _resolve_known_peer_ip(peer_ip or remembered_paired_ip)
    if not target_ip or target_ip == "127.0.0.1":
        return {"ok": False, "phase": "waiting_connect_port", "error": "Paired — waiting for connect port", "message": "Paired — waiting for connect port"}

    with _GEN_LOCK:
        start_gen = _SESSION_GENERATION
    cancel_ev = _QR_PAIR_STOP
    if _is_generation_stale(start_gen, cancel_ev):
        return {"ok": False, "error": "Session ended — connection cancelled."}

    _clear_mdns_cache()
    if _is_generation_stale(start_gen, cancel_ev):
        return {"ok": False, "error": "Session ended — connection cancelled."}
    mdns = discover_mdns_wireless_adb(
        target_ip,
        timeout=1.0,
        include_bonjour=True,
        cancel_event=cancel_ev,
        strict_peer_ip=True,
        service_types=("_adb-tls-connect._tcp",),
    )
    if _is_generation_stale(start_gen, cancel_ev):
        return {"ok": False, "error": "Session ended — connection cancelled."}

    fresh_port = _pick_fresh_connect_port(mdns, target_ip, set())
    if not fresh_port:
        msg = "Paired — waiting for connect port..."
        with _QR_PAIR_LOCK:
            _QR_PAIR_STATE.update({"active": False, "state": "waiting_connect_port", "paired_ip": target_ip, "message": msg, "error": ""})
        _set_live_status(msg, "warn")
        return {"ok": False, "paired_only": True, "phase": "waiting_connect_port", "message": msg, "error": msg, "status": get_bridge_status()}

    if _is_generation_stale(start_gen, cancel_ev):
        return {"ok": False, "error": "Session ended — connection cancelled."}
    if not _is_manual_pairing_completed():
        return {"ok": False, "blocked": True, "error": "Manual pairing required before adb connect."}

    conn = connect_wireless_adb(target_ip, fresh_port)
    if _is_generation_stale(start_gen, cancel_ev):
        disconnect_wireless_adb(f"{target_ip}:{fresh_port}")
        return {"ok": False, "error": "Session ended — connection cancelled."}

    if conn.get("ok") and conn.get("serial"):
        serial = str(conn["serial"])
        _mark_qr_connected(serial, expected_gen=start_gen)
        return {"ok": True, "phase": "connected", "serial": serial, "status": get_bridge_status()}

    if conn.get("connection_refused"):
        msg = f"Connection refused on port {fresh_port} — verify Wireless debugging is ON, then tap Retry Connect."
        phase = "connect_refused"
    else:
        msg = str(conn.get("error") or f"Could not connect ADB to {target_ip}:{fresh_port}.")
        phase = "waiting_connect_port"
    with _QR_PAIR_LOCK:
        _QR_PAIR_STATE.update({"active": False, "state": phase, "paired_ip": target_ip, "message": msg, "error": msg})
    _set_live_status(msg, "warn")
    return {"ok": False, "paired_only": True, "phase": phase, "message": msg, "error": msg, "status": get_bridge_status()}


def _mark_qr_connected(
    serial: str,
    expected_gen: int | None = None,
    cancel_event: threading.Event | None = None,
) -> bool:
    """Clear any pending error/timeout state and mark Wireless ADB QR pairing connected."""
    if expected_gen is not None and _is_generation_stale(expected_gen, cancel_event):
        print(f"[QR] ignored stale connect callback serial={serial}")
        return False
    if cancel_event is not None and cancel_event.is_set():
        return False
    _MDNS_WARMUP_STOP.set()
    with _STATE_LOCK:
        if _STATE["machine_state"] in (STATE_TERMINATING, STATE_DISCOVERING) or _STATE["mode"] == "usb":
            return False
        _STATE["serial"] = serial
        _STATE["ephemeral_wifi_adb_serial"] = serial
        _STATE["wifi_adb_paired_this_session"] = True
        _STATE["mdns_discovery_state"] = "idle"
        _STATE["mdns_discovery_label"] = ""
        _STATE["wifi_adb_status"] = {
            "ready": True,
            "paired": True,
            "serial": serial,
            "port_5555_open": serial.endswith(":5555"),
            "hint": "",
        }
        _STATE["last_error"] = None
    with _QR_PAIR_LOCK:
        _QR_PAIR_STATE.update(
            {
                "active": False,
                "state": "connected",
                "serial": serial,
                "message": "Connected!",
                "error": "",
            }
        )
    _set_live_status("Connected!", "ok")
    threading.Thread(target=bring_companion_to_foreground, args=(serial,), daemon=True).start()
    return True


def cancel_wireless_adb_qr_pairing(clear_cache: bool = True) -> dict[str, Any]:
    """Stop any active Wireless ADB QR/mDNS watcher thread cleanly and invalidate its generation."""
    global _QR_THREAD
    _QR_PAIR_STOP.set()
    _MDNS_WARMUP_STOP.set()
    _bump_session_generation()
    if clear_cache:
        with _MDNS_WARMUP_LOCK:
            _MDNS_CACHE["ts"] = 0.0
            _MDNS_CACHE["peer_ip"] = ""
            _MDNS_CACHE["result"] = None
        with _STATE_LOCK:
            _STATE["mdns_discovery_state"] = "idle"
            _STATE["mdns_discovery_label"] = ""
    with _QR_PAIR_LOCK:
        _QR_PAIR_STATE.update(
            {
                "active": False,
                "state": "idle",
                "message": "",
                "service_name": "",
                "paired_ip": "",
                "serial": "",
                "error": "",
            }
        )
        _QR_THREAD = None
    return {"ok": True}


def get_wireless_adb_qr_status() -> dict[str, Any]:
    """
    Return current Wireless ADB QR pairing status.
    Only reconciles `adb devices` after explicit `adb pair` succeeded in the
    current Wi-Fi session so a pre-existing USB-authorized ADB key never skips
    the QR scan.
    """
    with _QR_PAIR_LOCK:
        cur_state = str(_QR_PAIR_STATE.get("state") or "idle")
    with _STATE_LOCK:
        paired_this_session = bool(_STATE.get("wifi_adb_paired_this_session"))
    target_ip = _resolve_known_peer_ip()
    with _GEN_LOCK:
        cur_gen = _SESSION_GENERATION
    if (
        paired_this_session
        and not _QR_PAIR_STOP.is_set()
        and cur_state in ("connecting", "waiting_connect_port", "connect_refused", "paired_only", "timeout")
    ):
        if target_ip and target_ip != "127.0.0.1":
            ready = check_wifi_adb_ready(target_ip, allow_mdns_probe=False)
            if ready.get("ready") and ready.get("serial") and not _is_generation_stale(cur_gen, _QR_PAIR_STOP):
                _mark_qr_connected(str(ready["serial"]), expected_gen=cur_gen, cancel_event=_QR_PAIR_STOP)
    with _QR_PAIR_LOCK:
        snap = dict(_QR_PAIR_STATE)
    snap["status"] = get_bridge_status()
    return snap


def start_wireless_adb_qr_pairing(peer_ip: str = "") -> dict[str, Any]:
    """
    Start Android standard Wireless Debugging QR pairing using:
      WIFI:T:ADB;S:<service_name>;P:<password>;;
    Keeps listening and retrying transient errors for the FULL 30-second window
    (plus any in-flight pair/connect call) while enforcing a per-run cancel event
    and generation counter before every ADB pair/connect callback.
    """
    global _QR_PAIR_STOP, _QR_THREAD
    if not _is_wireless_adb_allowed():
        return {"ok": False, "blocked": True, "error": "Wireless ADB QR pairing is blocked on Screen 1."}
    target_ip = _resolve_known_peer_ip(peer_ip)

    # Preserve pre-discovered post-PIN mDNS entry so QR pairing snaps in with zero startup wait.
    with _MDNS_WARMUP_LOCK:
        cached_res = _MDNS_CACHE.get("result")
        cached_age = time.monotonic() - float(_MDNS_CACHE.get("ts") or 0.0)
        cached_ip = str(_MDNS_CACHE.get("peer_ip") or "")
    initial_cached_mdns = (
        cached_res
        if (
            cached_res is not None
            and cached_age < 60.0
            and (not target_ip or cached_ip == target_ip)
            and cached_res.get("pairing_targets")
        )
        else None
    )

    cancel_wireless_adb_qr_pairing(clear_cache=False)
    cancel_ev = threading.Event()
    _QR_PAIR_STOP = cancel_ev
    gen = _bump_session_generation()

    alphabet = string.ascii_letters + string.digits
    service_name = "LinkBridge-" + "".join(secrets.choice(alphabet) for _ in range(8))
    password = "".join(secrets.choice(alphabet) for _ in range(12))
    qr_payload = f"WIFI:T:ADB;S:{service_name};P:{password};;"

    try:
        qr_data_url = _render_qr_data_url(qr_payload)
    except Exception as exc:
        err = f"QR generator unavailable ({exc}) — use 6-Digit Code tab."
        with _QR_PAIR_LOCK:
            _QR_PAIR_STATE.update(
                {"active": False, "state": "error", "message": err, "error": err}
            )
        return {"ok": False, "error": err}

    msg = "Listening for phone..."
    with _QR_PAIR_LOCK:
        _QR_PAIR_STATE.update(
            {
                "active": True,
                "state": "waiting",
                "message": msg,
                "service_name": service_name,
                "serial": "",
                "error": "",
            }
        )
    _set_live_status(msg, "info")

    def _watch() -> None:
        paired_ip = ""
        in_flight = False
        in_flight_pair_ep = ""
        pair_ep_lock = threading.Lock()
        last_pair_error = ""
        deadline = time.monotonic() + 60.0
        attempted_pair_endpoints: set[str] = set()
        refused_connect_endpoints: set[str] = set()
        seen_pair_logs: set[str] = set()
        saw_pairing_event = False
        connect_attempts = 0
        connect_deadline = 0.0
        max_connect_attempts = 6
        last_refused_port = ""
        pending_cached_mdns = initial_cached_mdns

        def _qr_log(text: str) -> None:
            ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
            print(f"[QR {ts}] {text}")

        _qr_log(
            f"started listener gen={gen} service_name={service_name} "
            f"target_ip={target_ip or 'any'} cached={bool(pending_cached_mdns)} window=60s"
        )

        def _reconcile_connected(ip_hint: str) -> bool:
            if _is_generation_stale(gen, cancel_ev):
                return False
            check_ip = ip_hint or target_ip
            if not check_ip or check_ip == "127.0.0.1":
                return False
            ready = check_wifi_adb_ready(check_ip, allow_mdns_probe=False)
            if _is_generation_stale(gen, cancel_ev):
                return False
            if ready.get("ready") and ready.get("serial"):
                _qr_log(f"reconciled ready wireless ADB gen={gen} serial={ready['serial']}")
                return _mark_qr_connected(str(ready["serial"]), expected_gen=gen, cancel_event=cancel_ev)
            return False

        # Single 60s listener per QR modal session; never rotates `service_name`/`password`.
        # STRICT GATE: Never touch `_adb-tls-connect._tcp`, `check_wifi_adb_ready`, or `adb connect`
        # until `adb pair <ip>:<pairing_port> <password>` succeeds inside THIS watcher session.
        while not _is_generation_stale(gen, cancel_ev) and (time.monotonic() < deadline or in_flight):
            if paired_ip and _reconcile_connected(paired_ip):
                return

            if _is_generation_stale(gen, cancel_ev):
                return
            used_cache = False
            if pending_cached_mdns is not None and not paired_ip:
                mdns = pending_cached_mdns
                pending_cached_mdns = None
                used_cache = True
            else:
                # Native dns-sd first, strictly scoped to the single active phase service.
                mdns = discover_mdns_wireless_adb(
                    paired_ip or target_ip,
                    timeout=0.9 if paired_ip else 1.0,
                    include_bonjour=True,
                    cancel_event=cancel_ev,
                    strict_peer_ip=bool(paired_ip),
                    service_types=(("_adb-tls-connect._tcp",) if paired_ip else ("_adb-tls-pairing._tcp",)),
                    prefer_service_name=("" if paired_ip else service_name),
                )
            if _is_generation_stale(gen, cancel_ev):
                return
            with _MDNS_WARMUP_LOCK:
                _MDNS_CACHE["ts"] = time.monotonic()
                _MDNS_CACHE["peer_ip"] = paired_ip or target_ip
                _MDNS_CACHE["result"] = mdns
            disc_ip = str(mdns.get("suggested_ip") or "").strip()
            disc_port = str(mdns.get("suggested_pair_port") or mdns.get("suggested_connect_port") or "").strip()
            if mdns.get("ok") and disc_ip and disc_port:
                with _STATE_LOCK:
                    if not _is_generation_stale(gen, cancel_ev):
                        _STATE["mdns_discovery_state"] = "discovered"
                        _STATE["mdns_discovery_label"] = f"IP discovered ({disc_ip}:{disc_port})"

            if not paired_ip:
                pair_targets = mdns.get("pairing_targets", []) if mdns.get("ok") else []
                for pt in pair_targets:
                    log_key = f"{pt.get('service_name')}|{pt.get('ip')}|{pt.get('port')}"
                    if log_key not in seen_pair_logs:
                        seen_pair_logs.add(log_key)
                        _qr_log(
                            f"discovered _adb-tls-pairing._tcp name={pt.get('service_name')} "
                            f"ip={pt.get('ip')} port={pt.get('port')} cached={used_cache}"
                        )
                    if not saw_pairing_event:
                        saw_pairing_event = True
                        # Freeze/extend window once any pairing broadcast appears so QR never expires mid-scan.
                        deadline = max(deadline, time.monotonic() + 60.0)

                # Always prefer an exact QR `service_name` match first; never waste an attempt on a
                # stale pre-QR cached entry whose service_name doesn't belong to this QR code.
                match = None
                for pt in pair_targets:
                    if service_name in str(pt.get("service_name", "")):
                        match = pt
                        break
                if match is None and not used_cache and target_ip:
                    for pt in pair_targets:
                        if pt.get("ip") == target_ip and "LinkBridge-" in str(pt.get("service_name", "")):
                            match = pt
                            break
                if match is None and not used_cache and target_ip:
                    for pt in pair_targets:
                        if pt.get("ip") == target_ip:
                            match = pt
                            break
                if match is None and not used_cache and len(pair_targets) == 1:
                    match = pair_targets[0]

                if match is not None:
                    p_ip = str(match["ip"])
                    p_port = str(match["port"])
                    ep = f"{p_ip}:{p_port}"
                    should_attempt = False
                    with pair_ep_lock:
                        if in_flight_pair_ep != ep and ep not in attempted_pair_endpoints:
                            in_flight_pair_ep = ep
                            attempted_pair_endpoints.add(ep)
                            should_attempt = True
                    if should_attempt:
                        if _is_generation_stale(gen, cancel_ev):
                            with pair_ep_lock:
                                in_flight_pair_ep = ""
                            return
                        in_flight = True
                        with _QR_PAIR_LOCK:
                            _QR_PAIR_STATE.update(
                                {
                                    "state": "pairing",
                                    "message": "Found phone, pairing...",
                                    "error": "",
                                }
                            )
                        _set_live_status("Found phone, pairing...", "info")
                        try:
                            if _is_generation_stale(gen, cancel_ev):
                                return
                            _qr_log(f"adb pair start gen={gen} ep={ep} name={match.get('service_name')}")
                            pair_res = pair_wireless_adb(
                                p_ip,
                                p_port,
                                password,
                                is_qr_password=True,
                            )
                            if _is_generation_stale(gen, cancel_ev):
                                return
                            if pair_res.get("ok"):
                                paired_ip = p_ip
                                last_pair_error = ""
                                connect_deadline = time.monotonic() + 18.0
                                deadline = max(deadline, connect_deadline)
                                _set_manual_pairing_completed(True)
                                _clear_mdns_cache()
                                _qr_log(f"adb pair ok gen={gen} paired_ip={paired_ip} — polling fresh _adb-tls-connect._tcp every 200ms")
                                with _QR_PAIR_LOCK:
                                    _QR_PAIR_STATE.update(
                                        {
                                            "state": "waiting_connect_port",
                                            "paired_ip": paired_ip,
                                            "message": "Paired — waiting for connect port...",
                                            "error": "",
                                        }
                                    )
                                _set_live_status("Paired — waiting for connect port...", "info")
                            else:
                                last_pair_error = str(pair_res.get("error") or "Pairing handshake rejected")
                                _qr_log(f"pair failure ep={ep} err={last_pair_error}")
                                # `pair_wireless_adb()` already performs the single kill-server && start-server
                                # recovery + retry on protocol fault; do not trigger a duplicate recovery loop here.
                        finally:
                            in_flight = False
                            with pair_ep_lock:
                                if in_flight_pair_ep == ep:
                                    in_flight_pair_ep = ""
                        if paired_ip:
                            cancel_ev.wait(0.2)
                            if _is_generation_stale(gen, cancel_ev):
                                return
                            continue
                cancel_ev.wait(0.25 if not used_cache else 0.05)
                continue

            # Only after explicit `adb pair` succeeded in THIS session: poll fresh `_adb-tls-connect._tcp`
            # every 200ms strictly for `paired_ip`, never retrying a refused/stale port.
            c_port = _pick_fresh_connect_port(mdns, paired_ip, refused_connect_endpoints)
            if not c_port:
                if time.monotonic() >= connect_deadline or connect_attempts >= max_connect_attempts:
                    break
                _clear_mdns_cache()
                if not last_refused_port:
                    with _QR_PAIR_LOCK:
                        _QR_PAIR_STATE.update(
                            {
                                "state": "waiting_connect_port",
                                "paired_ip": paired_ip,
                                "message": "Paired — waiting for connect port...",
                                "error": "",
                            }
                        )
                cancel_ev.wait(0.2)
                continue

            if _is_generation_stale(gen, cancel_ev):
                return
            in_flight = True
            ep = f"{paired_ip}:{c_port}"
            connect_attempts += 1
            try:
                if not _is_manual_pairing_completed():
                    return
                with _QR_PAIR_LOCK:
                    _QR_PAIR_STATE.update(
                        {
                            "state": "connecting",
                            "paired_ip": paired_ip,
                            "message": f"Connecting to port {c_port}...",
                            "error": "",
                        }
                    )
                _qr_log(f"adb connect start gen={gen} {ep} (attempt {connect_attempts}/{max_connect_attempts})")
                conn = connect_wireless_adb(paired_ip, c_port)
                if _is_generation_stale(gen, cancel_ev):
                    # Stale thread completed connect during teardown: immediately drop it.
                    disconnect_wireless_adb(ep)
                    return
                if conn.get("ok") and conn.get("serial"):
                    _qr_log(f"adb connect ok gen={gen} serial={conn['serial']}")
                    if _mark_qr_connected(str(conn["serial"]), expected_gen=gen, cancel_event=cancel_ev):
                        return
                    disconnect_wireless_adb(str(conn["serial"]))
                    return
                last_pair_error = str(conn.get("error") or "")
                refused_connect_endpoints.add(ep)
                _clear_mdns_cache()
                if conn.get("connection_refused"):
                    last_refused_port = c_port
                    # Calm status while retries remain; red error is only surfaced after all bounded retries fail.
                    msg = "Paired — waiting for connect port..."
                    _qr_log(f"connection refused ep={ep} — refreshing live mDNS every 200ms")
                    with _QR_PAIR_LOCK:
                        _QR_PAIR_STATE.update(
                            {
                                "state": "waiting_connect_port",
                                "paired_ip": paired_ip,
                                "message": msg,
                                "error": "",
                            }
                        )
                    _set_live_status(msg, "info")
            finally:
                in_flight = False

            if connect_attempts >= max_connect_attempts or time.monotonic() >= connect_deadline:
                break
            cancel_ev.wait(0.2)
            if _is_generation_stale(gen, cancel_ev):
                return

        if _is_generation_stale(gen, cancel_ev):
            return

        # Final reconciliation check ONLY if explicit pairing succeeded in this session
        if paired_ip and _reconcile_connected(paired_ip):
            return

        if _is_generation_stale(gen, cancel_ev):
            return

        if paired_ip:
            if last_refused_port:
                phase = "connect_refused"
                err = f"Connection refused on port {last_refused_port} — tap Retry Connect"
            else:
                phase = "waiting_connect_port"
                err = "Paired — waiting for connect port"
            with _QR_PAIR_LOCK:
                _QR_PAIR_STATE.update(
                    {
                        "active": False,
                        "state": phase,
                        "paired_ip": paired_ip,
                        "message": err,
                        "error": last_pair_error if phase == "connect_refused" else "",
                    }
                )
            _set_live_status(err, "warn")
            return

        err = (
            f"QR pairing failed: {last_pair_error}"
            if last_pair_error
            else "Failed, try again — tap Retry QR or use 6-Digit Code."
        )
        _qr_log(f"ended without connection: {err}")
        _MDNS_WARMUP_STOP.set()
        with _QR_PAIR_LOCK:
            _QR_PAIR_STATE.update(
                {"active": False, "state": "timeout", "message": err, "error": err}
            )
        _set_live_status(err, "warn")

    t = threading.Thread(target=_watch, name=f"lb-qr-watch-{gen}", daemon=True)
    with _QR_PAIR_LOCK:
        _QR_THREAD = t
    t.start()
    return {
        "ok": True,
        "qr_data_url": qr_data_url,
        "service_name": service_name,
        "message": msg,
        "status": get_bridge_status(),
    }


def _send_udp_discovery_ping(mode: str = "wifi") -> None:
    """Broadcast a one-shot LinkBridge UDP ping so foreground Android apps respond immediately."""
    active_mode = "wifi"
    ip = get_local_ipv4(active_mode)
    if not ip or ip == "127.0.0.1":
        return
    ping = json.dumps(
        {
            "proto": "linkbridge-v1",
            "role": "mac",
            "ping": True,
            "device_name": _MAC_DEVICE_NAME,
            "device_id": _MAC_DEVICE_ID,
            "ip": ip,
            "port": BRIDGE_PORT,
            "mode": active_mode,
        }
    ).encode("utf-8")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for baddr in get_broadcast_addresses():
            try:
                sock.sendto(ping, (baddr, DISCOVERY_UDP_PORT))
            except OSError:
                pass
    except OSError:
        pass
    finally:
        sock.close()


def scan_network_companions(port: int = BRIDGE_PORT, timeout: float = 0.6) -> list[dict]:
    """
    Refresh Screen 1 Wi-Fi devices strictly from live custom LinkBridge
    app-presence beacons (NEVER from `adb mdns services` or background `/health` probes).
    Clears cached peers on every Refresh so stale/closed apps never linger.
    """
    with _STATE_LOCK:
        mode = _STATE["mode"]
    with _PEERS_LOCK:
        _DISCOVERED_PEERS.clear()
    _send_udp_discovery_ping(mode)
    time.sleep(max(0.25, min(1.0, float(timeout))))
    return _list_discovered_peers()


def get_events() -> list[dict[str, Any]]:
    with _STATE_LOCK:
        return list(_STATE["events"])


def clear_events() -> dict[str, Any]:
    with _STATE_LOCK:
        _STATE["events"] = []
    return {"ok": True}


def ingest_event(payload: dict[str, Any]) -> dict[str, Any]:
    event_type = str(payload.get("type") or payload.get("event_type") or "notification").strip().lower()
    with _STATE_LOCK:
        if not _STATE["connected"] or _STATE["machine_state"] != STATE_DASHBOARD:
            return {"ok": False, "error": "No active session"}
        if event_type in ("notification", "sms") and not _STATE["notification_sync_enabled"]:
            return {"ok": True, "ignored": True}
        if event_type == "call" and not _STATE["call_notifications_enabled"]:
            return {"ok": True, "ignored": True}

        raw_ts = payload.get("timestamp")
        if isinstance(raw_ts, (int, float)) and raw_ts > 0:
            ts_ms = int(raw_ts if raw_ts > 1e12 else raw_ts * 1000)
            ts_iso = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).isoformat()
        else:
            ts_iso = str(raw_ts or datetime.now(timezone.utc).isoformat())
            ts_ms = int(time.time() * 1000)

        app_name = str(payload.get("app_name") or payload.get("source") or "").strip()
        package_name = str(payload.get("package") or payload.get("package_name") or "").strip()

        if event_type == "call":
            call_state = str(payload.get("state") or "ringing").strip().lower()
            if call_state in ("offhook", "idle", "ended"):
                _STATE["active_call"] = False
                should_dismiss_call = True
                should_log = False
            else:
                should_dismiss_call = False
                should_log = True
        else:
            call_state = ""
            should_dismiss_call = False
            should_log = True

    if should_dismiss_call:
        _dismiss_floating_banner(only_kind="call")
        return {"ok": True, "call_state": call_state}

    if event_type == "call":
        caller_number = str(payload.get("caller_number") or "").strip()
        caller_name = str(payload.get("caller_name") or payload.get("title") or "").strip()
        if not caller_name:
            caller_name = caller_number or "Unknown Caller"
        subtitle = (
            caller_number
            if (caller_number and caller_number != caller_name)
            else "Tap to open phone screen"
        )
        display_app = "Incoming Call"
        title = caller_name
        body = subtitle
        if not package_name:
            package_name = "__default_dialer__"
    else:
        title = str(payload.get("title") or "").strip()
        body = str(payload.get("body") or "").strip()
        if not title and not body:
            # Drop empty/silent system notifications instead of synthesizing generic text
            return {"ok": True, "ignored": True}
        display_app = app_name or ("Messages" if event_type == "sms" else "Android")

    event = {
        "id": str(payload.get("id") or uuid.uuid4()),
        "timestamp": ts_iso,
        "timestamp_ms": ts_ms,
        "event_type": event_type,
        "app_name": display_app,
        "source": display_app,
        "sim": str(payload.get("sim", "unknown")),
        "carrier": str(payload.get("carrier", "")),
        "title": title,
        "body": body,
        "package_name": package_name,
        "call_state": call_state,
    }

    with _STATE_LOCK:
        _STATE["events"].insert(0, event)
        if len(_STATE["events"]) > 200:
            _STATE["events"] = _STATE["events"][:200]

        should_chime = False
        should_banner = False
        mute_audio_sidecar = False
        serial = _STATE["serial"] or TARGET_SERIAL
        audio_codec = _STATE["audio_codec"]

        if event_type in ("notification", "sms"):
            should_banner = bool(_STATE["notification_sync_enabled"])
        elif event_type == "call" and call_state == "ringing":
            _STATE["active_call"] = True
            should_banner = bool(_STATE["call_notifications_enabled"])
            should_chime = bool(_STATE["mac_ring_chime_enabled"])
            if _SCRCPY.is_running() and _STATE["media_output"] == "mac":
                mute_audio_sidecar = True

    if should_banner:
        if event_type == "call":
            _notify_macos(
                app_header="Incoming Call",
                title=title,
                body=body,
                event_id=event["id"],
                kind="call",
                duration_s=25.0,
            )
        else:
            _notify_macos(
                app_header=f"{display_app} \u00b7 now",
                title=title or display_app,
                body=body,
                event_id=event["id"],
                kind="notification",
                duration_s=5.0,
            )
    if should_chime:
        _play_mac_ring_chime()
    if mute_audio_sidecar and serial:
        # Stop ONLY the headless audio sidecar; NEVER restart scrcpy video!
        _SCRCPY.set_audio_output(
            serial=serial, mode="phone", audio_codec=audio_codec, active_call=True
        )

    return {"ok": True, "event": event}


def _detect_external_adb_wireless_reattach() -> bool:
    """
    Strictly read-only check via ADB smartsocket TCP 127.0.0.1:5037.
    NEVER invokes the `adb` binary, so it cannot start/restart the daemon.
    Returns True only if an external tool restarted ADB and attached a wireless target.
    """
    try:
        with socket.create_connection(("127.0.0.1", 5037), timeout=0.35) as sock:
            sock.settimeout(0.35)
            sock.sendall(b"000chost:devices")
            status = sock.recv(4)
            if status != b"OKAY":
                return False
            len_hex = b""
            while len(len_hex) < 4:
                chunk = sock.recv(4 - len(len_hex))
                if not chunk:
                    return False
                len_hex += chunk
            payload_len = int(len_hex.decode("ascii"), 16)
            data = b""
            while len(data) < payload_len:
                chunk = sock.recv(min(4096, payload_len - len(data)))
                if not chunk:
                    break
                data += chunk
            for line in data.decode("utf-8", errors="replace").splitlines():
                parts = line.strip().split()
                if len(parts) < 2:
                    continue
                s = parts[0]
                if ":" in s or "_adb-tls-connect._tcp" in s or s.startswith("adb-"):
                    return True
    except (OSError, ValueError):
        return False
    return False


def terminate_session(
    session_id: str = "",
    notify_peer: bool = True,
    app_exit: bool = False,
) -> dict[str, Any]:
    """
    Atomic clean wipe on termination:
    - Validates session_id if supplied.
    - Immediately cancels all QR/mDNS watcher threads and bumps session_generation.
    - Notifies peer via POST /session/terminate if initiated locally.
    - Kills scrcpy and trackpad interceptor cleanly.
    - Runs `adb disconnect` (no arguments) under ADB_MDNS_AUTO_CONNECT=0.
    - Kills the ADB server on Wi-Fi-only teardown / app exit so it cannot auto-reattach.
    - Wipes all tokens, IPs, peer device IDs, events, and pairing state.
    - Resets machine_state back to DISCOVERING.
    """
    global _LAST_USB_TUNNEL_SERIAL, _USB_TUNNEL_BACKOFF_UNTIL
    with _SESSION_LOCK:
        active_sid = _SESSION_STATE["session_id"]
        if session_id and active_sid and session_id != active_sid:
            return {"ok": False, "error": "Stale session_id"}
        peer_ip = _SESSION_STATE["peer_ip"]
        peer_port = int(_SESSION_STATE["peer_port"] or BRIDGE_PORT)
        token = _SESSION_STATE["lease_token"]
        _SESSION_STATE["session_active"] = False
        _SESSION_STATE["session_id"] = ""
        _SESSION_STATE["lease_token"] = ""
        _SESSION_STATE["last_heartbeat"] = 0.0
        _SESSION_STATE["peer_ip"] = ""
        _SESSION_STATE["peer_port"] = BRIDGE_PORT
        _SESSION_STATE["peer_name"] = ""
        _SESSION_STATE["peer_device_id"] = ""

    with _STATE_LOCK:
        _STATE["machine_state"] = STATE_TERMINATING
        orig_mode = str(_STATE.get("mode") or "")
        serial = _STATE["serial"]
        ephemeral_wifi = str(_STATE.get("ephemeral_wifi_adb_serial") or "")
        was_asleep = bool(_STATE["screen_sleep_active"])
        usb_active = bool(
            orig_mode == "usb"
            and (bool(active_sid) or (serial and ":" not in str(serial)))
        )

    _TRACKPAD_INTERCEPTOR.stop()
    _dismiss_floating_banner()

    # Step 1 — Cancel pending pairing/connect workers and bump generation FIRST.
    _USB_POLL_EVENT.clear()
    _set_manual_pairing_completed(False)
    with _STATE_LOCK:
        _STATE["usb_polling_enabled"] = False
    cancel_wireless_adb_qr_pairing()
    _stop_adb_mdns_warmup()
    _clear_pin_challenge()
    with _GEN_LOCK:
        cancelled_gen = _SESSION_GENERATION
    print(f"[TEARDOWN] cancelled pending connect gen={cancelled_gen}")

    if notify_peer and peer_ip:
        def _notify() -> None:
            _http_json(
                f"http://{peer_ip}:{peer_port}/session/terminate",
                method="POST",
                payload={"session_id": active_sid, "token": token},
                timeout=1.5,
                extra_headers={
                    "X-LinkBridge-Token": token,
                    "X-LinkBridge-Device-Id": _MAC_DEVICE_ID,
                },
            )
        threading.Thread(target=_notify, daemon=True).start()

    if was_asleep and serial and ":" not in str(serial):
        wake_device_screen(serial)

    _SCRCPY.stop()
    print("[TEARDOWN] scrcpy stopped")

    _close_persistent_shell()
    _SCREEN_SIZE_CACHE.clear()

    # Step 2 — Force-drop every wireless ADB transport (explicit + blanket) with auto-connect disabled.
    adb_env = _mdns_adb_env()
    wireless_targets: list[str] = []
    seen_targets: set[str] = set()

    def _add_wireless(cand: str) -> None:
        s = (cand or "").strip()
        if not s or s in seen_targets:
            return
        if ":" in s or "_adb-tls-connect._tcp" in s or s.startswith("adb-"):
            seen_targets.add(s)
            wireless_targets.append(s)

    rc_dev, out_dev, _ = _run_adb(["devices"], timeout=5.0, env_extra=adb_env)
    if rc_dev == 0 and out_dev:
        for line in out_dev.splitlines()[1:]:
            parts = line.strip().split()
            if len(parts) >= 2:
                _add_wireless(parts[0])
    _add_wireless(ephemeral_wifi)
    if serial:
        _add_wireless(str(serial))

    if wireless_targets:
        for w_serial in wireless_targets:
            _run_adb(["disconnect", w_serial], timeout=4.0, env_extra=adb_env)
            print(f"[TEARDOWN] disconnected {w_serial}")
    else:
        print("[TEARDOWN] disconnected none")

    # Blanket disconnect (no arguments) after explicit disconnects.
    _run_adb(["disconnect"], timeout=4.0, env_extra=adb_env)

    # Step 3 — Hard-stop the Mac ADB server if no USB session is active.
    external_adb_reattached = False
    if usb_active:
        disconnect_and_cleanup(serial, BRIDGE_PORT, kill_server=False)
    else:
        rc_kill, _, _ = _run_adb(["kill-server"], timeout=4.0, env_extra=adb_env)
        print(f"[TEARDOWN] adb kill-server rc={rc_kill}")
        if not app_exit and not _STOP_BG_EVENT.is_set():
            # Read-only smartsocket check after brief delay (never spawns `adb`, never loops kill-server).
            _STOP_BG_EVENT.wait(1.5)
            if not _STOP_BG_EVENT.is_set():
                external_adb_reattached = _detect_external_adb_wireless_reattach()
                if external_adb_reattached:
                    print("[TEARDOWN] external ADB daemon re-attached wireless target")

    # Step 4 — Wipe all session flags & RAM state cleanly.
    _LAST_USB_TUNNEL_SERIAL = ""
    _USB_TUNNEL_BACKOFF_UNTIL = 0.0
    with _PEERS_LOCK:
        _DISCOVERED_PEERS.clear()
    with _MDNS_WARMUP_LOCK:
        _MDNS_CACHE["ts"] = 0.0
        _MDNS_CACHE["peer_ip"] = ""
        _MDNS_CACHE["result"] = None

    with _STATE_LOCK:
        _STATE["paired"] = False
        _STATE["connected"] = False
        _reset_target_state_locked()
        _STATE["external_adb_reattached"] = external_adb_reattached
        _STATE["session_id"] = ""
        _STATE["active_call"] = False
        _STATE["scrcpy_running"] = False
        _STATE["screen_sleep_active"] = False
        _STATE["trackpad_hook_active"] = False
        _STATE["last_error"] = None
        _STATE["events"] = []
        _STATE["screen_state"] = {"awake": True, "locked": False, "reason": ""}
        _STATE["transfer"] = {
            "transfer_active": False,
            "filename": "",
            "completed": 0,
            "total": 0,
            "last_error": "",
            "last_error_seq": 0,
            "last_success": "",
            "last_success_seq": 0,
        }
        _STATE["machine_state"] = STATE_DISCOVERING
    _set_live_status("Disconnected — searching for device...", "info")

    return {
        "ok": True,
        "external_adb_reattached": external_adb_reattached,
        "status": get_bridge_status(),
    }


def disconnect_session() -> dict[str, Any]:
    return terminate_session(notify_peer=True)


def unpair_reset() -> dict[str, Any]:
    return terminate_session(notify_peer=True)


def enable_wifi_mirroring(phone_ip: str | None = None, port: int = 5555) -> dict[str, Any]:
    """Connect ADB over TCP/IP (port 5555) and start latency-safe Wi-Fi mirroring."""
    if not _is_manual_pairing_completed():
        return {
            "ok": False,
            "blocked": True,
            "error": "Manual QR scan or 6-digit pairing code must succeed in this session before adb connect.",
        }
    with _STATE_LOCK:
        current_serial = _STATE["serial"] or TARGET_SERIAL
        media_output = _STATE["media_output"]
        active_call = _STATE["active_call"]
        smooth_media = _STATE["smooth_media"]
        audio_codec = _STATE["audio_codec"]
        fallback_ip = _STATE["peer_ip"] or (current_serial if (current_serial and ":" in current_serial) else "")

    target_ip = (phone_ip or "").strip() or fallback_ip
    usb_serial = current_serial if (current_serial and ":" not in current_serial) else TARGET_SERIAL

    conn = _SCRCPY.connect_wifi_tcpip(target_ip, usb_serial=usb_serial, port=port)
    if not conn.get("ok"):
        err = conn.get("error") or "Wi-Fi mirroring connection failed"
        with _STATE_LOCK:
            _STATE["last_error"] = err
        return {"ok": False, "error": err, "fallback_available": detect_usb_device(TARGET_SERIAL).get("connected", False)}

    wifi_serial = conn["serial"]
    res = _SCRCPY.start(
        serial=wifi_serial,
        media_output=media_output,
        active_call=active_call,
        smooth_media=smooth_media,
        audio_codec=audio_codec,
    )
    if not res.get("ok"):
        err = res.get("error") or "Failed to launch Wi-Fi scrcpy mirror"
        with _STATE_LOCK:
            _STATE["last_error"] = err
            _STATE["scrcpy_running"] = False
        return {"ok": False, "error": err, "fallback_available": detect_usb_device(TARGET_SERIAL).get("connected", False)}

    hook_res = _TRACKPAD_INTERCEPTOR.start()
    with _STATE_LOCK:
        _STATE["mode"] = "wifi"
        _STATE["serial"] = wifi_serial
        _STATE["scrcpy_running"] = True
        _STATE["trackpad_hook_active"] = bool(hook_res.get("ok"))
        _STATE["accessibility_needed"] = bool(hook_res.get("permission_needed", False))
        _STATE["last_error"] = None
    return {"ok": True, "serial": wifi_serial, "transport": "wifi", "status": get_bridge_status()}


def fallback_mirror_to_usb() -> dict[str, Any]:
    """One-click fallback from Wi-Fi TCP/IP mirroring back to USB."""
    with _STATE_LOCK:
        current_serial = _STATE["serial"]
        media_output = _STATE["media_output"]
        active_call = _STATE["active_call"]
        smooth_media = _STATE["smooth_media"]
        audio_codec = _STATE["audio_codec"]

    fb = _SCRCPY.fallback_to_usb(usb_serial=TARGET_SERIAL, wifi_serial=current_serial)
    if not fb.get("ok"):
        err = fb.get("error") or "No USB device connected"
        with _STATE_LOCK:
            _STATE["last_error"] = err
            _STATE["scrcpy_running"] = False
        return {"ok": False, "error": err}

    usb_serial = fb["serial"]
    res = _SCRCPY.start(
        serial=usb_serial,
        media_output=media_output,
        active_call=active_call,
        smooth_media=smooth_media,
        audio_codec=audio_codec,
    )
    hook_res = _TRACKPAD_INTERCEPTOR.start() if res.get("ok") else {"ok": False}
    with _STATE_LOCK:
        _STATE["mode"] = "usb"
        _STATE["serial"] = usb_serial
        _STATE["scrcpy_running"] = bool(res.get("ok"))
        _STATE["trackpad_hook_active"] = bool(hook_res.get("ok"))
        _STATE["accessibility_needed"] = bool(hook_res.get("permission_needed", False))
        _STATE["last_error"] = None if res.get("ok") else res.get("error")
    return {
        "ok": bool(res.get("ok")),
        "serial": usb_serial,
        "transport": "usb",
        "error": res.get("error"),
        "status": get_bridge_status(),
    }


def toggle_scrcpy() -> dict[str, Any]:
    """Explicit user action only — starts or stops scrcpy mirror."""
    if _SCRCPY.is_running():
        _TRACKPAD_INTERCEPTOR.stop()
        with _STATE_LOCK:
            was_asleep = bool(_STATE["screen_sleep_active"])
            serial = _STATE["serial"] or TARGET_SERIAL
        if was_asleep and serial:
            wake_device_screen(serial)
        res = _SCRCPY.stop()
        with _STATE_LOCK:
            _STATE["scrcpy_running"] = False
            _STATE["screen_sleep_active"] = False
            _STATE["trackpad_hook_active"] = False
        return res

    with _STATE_LOCK:
        mode = _STATE["mode"]
        serial = _STATE["serial"] if mode == "wifi" else (_STATE["serial"] or TARGET_SERIAL)
        peer_ip = _STATE["peer_ip"]
        paired_this_session = bool(_STATE.get("wifi_adb_paired_this_session"))
        media_output = _STATE["media_output"]
        active_call = _STATE["active_call"]
        smooth_media = _STATE["smooth_media"]
        audio_codec = _STATE["audio_codec"]

    if mode == "wifi":
        if not paired_this_session:
            _set_live_status("Open Wireless debugging → Pair device with QR code / pairing code", "warn")
            return {
                "ok": False,
                "wifi_adb_needed": True,
                "error": "Pair Wireless ADB with QR code or 6-digit code inside this session first.",
            }
        # Always verify adb devices has a live TCP/IP entry matching peer_ip
        adb_status = check_wifi_adb_ready(peer_ip)
        with _STATE_LOCK:
            _STATE["wifi_adb_status"] = adb_status
        if adb_status.get("ready") and adb_status.get("serial"):
            serial = adb_status["serial"]
            with _STATE_LOCK:
                _STATE["serial"] = serial
        elif serial and ":" in serial:
            # Stale wireless serial not in `adb devices`
            with _STATE_LOCK:
                _STATE["serial"] = None
            _set_live_status("Open Wireless debugging → Pair device with QR code / pairing code", "warn")
            return {
                "ok": False,
                "wifi_adb_needed": True,
                "error": adb_status.get("hint")
                or "Open Wireless debugging → Pair device with QR code / pairing code.",
            }
        elif not serial:
            _set_live_status("Open Wireless debugging → Pair device with QR code / pairing code", "warn")
            return {
                "ok": False,
                "wifi_adb_needed": True,
                "error": adb_status.get("hint")
                or "Open Wireless debugging → Pair device with QR code / pairing code.",
            }

    if not serial:
        return {"ok": False, "error": "No ADB device available for mirroring."}

    res = _SCRCPY.start(
        serial=serial,
        media_output=media_output,
        active_call=active_call,
        smooth_media=smooth_media,
        audio_codec=audio_codec,
    )
    if res.get("ok"):
        _SCRCPY.set_audio_output(
            serial=serial,
            mode=media_output,
            audio_codec=audio_codec,
            active_call=active_call,
        )
        if ":" in str(serial):
            threading.Thread(target=bring_companion_to_foreground, args=(serial,), daemon=True).start()
    hook_res = _TRACKPAD_INTERCEPTOR.start() if res.get("ok") else {"ok": False}
    with _STATE_LOCK:
        _STATE["scrcpy_running"] = bool(res.get("ok"))
        _STATE["trackpad_hook_active"] = bool(hook_res.get("ok"))
        _STATE["accessibility_needed"] = bool(hook_res.get("permission_needed", False))
        if not res.get("ok"):
            _STATE["last_error"] = res.get("error")
    return res


def open_mirror_from_notification(event_id: str | None = None) -> dict[str, Any]:
    """
    Shared click-to-mirror handler invoked by:
    - The floating macOS NSPanel notification banner
    - Bundled UNUserNotificationCenter delegate callbacks
    - Clicking any notification row in the in-app Live Event Feed
    Launches scrcpy if stopped, or brings the existing mirror window to front if running.
    """
    with _STATE_LOCK:
        mode = _STATE["mode"]
        serial = _STATE["serial"] if mode == "wifi" else (_STATE["serial"] or TARGET_SERIAL)
        peer_ip = _STATE["peer_ip"]
        paired_this_session = bool(_STATE.get("wifi_adb_paired_this_session"))
        media_output = _STATE["media_output"]
        active_call = _STATE["active_call"]
        smooth_media = _STATE["smooth_media"]
        audio_codec = _STATE["audio_codec"]
        target_event = (
            next((e for e in _STATE["events"] if e["id"] == event_id), None)
            if event_id
            else None
        )

    if mode == "wifi":
        if not paired_this_session:
            _set_live_status("Open Wireless debugging → Pair device with QR code / pairing code", "warn")
            return {
                "ok": False,
                "wifi_adb_needed": True,
                "error": "Pair Wireless ADB with QR code or 6-digit code inside this session first.",
            }
        adb_status = check_wifi_adb_ready(peer_ip)
        with _STATE_LOCK:
            _STATE["wifi_adb_status"] = adb_status
        if adb_status.get("ready") and adb_status.get("serial"):
            serial = adb_status["serial"]
            with _STATE_LOCK:
                _STATE["serial"] = serial
        elif not serial or ":" in str(serial):
            _set_live_status("Open Wireless debugging → Pair device with QR code / pairing code", "warn")
            return {
                "ok": False,
                "wifi_adb_needed": True,
                "error": adb_status.get("hint") or "Open Wireless debugging → Pair device with QR code / pairing code.",
            }

    if not serial:
        return {"ok": False, "error": "No ADB device connected for mirroring."}

    screen_state = get_device_screen_state(serial)
    with _STATE_LOCK:
        _STATE["screen_state"] = screen_state

    if _SCRCPY.is_running():
        _SCRCPY.bring_to_front()
    else:
        res = _SCRCPY.start(
            serial=serial,
            media_output=media_output,
            active_call=active_call,
            smooth_media=smooth_media,
            audio_codec=audio_codec,
        )
        if not res.get("ok"):
            with _STATE_LOCK:
                _STATE["scrcpy_running"] = False
                _STATE["last_error"] = res.get("error")
            return {"ok": False, "error": res.get("error") or "Mirror could not start"}

        _SCRCPY.set_audio_output(
            serial=serial,
            mode=media_output,
            audio_codec=audio_codec,
            active_call=active_call,
        )
        if ":" in str(serial):
            threading.Thread(target=bring_companion_to_foreground, args=(serial,), daemon=True).start()
        hook_res = _TRACKPAD_INTERCEPTOR.start()
        with _STATE_LOCK:
            _STATE["scrcpy_running"] = True
            _STATE["trackpad_hook_active"] = bool(hook_res.get("ok"))
            _STATE["accessibility_needed"] = bool(hook_res.get("permission_needed", False))
            _STATE["last_error"] = None

    if target_event and target_event.get("package_name"):
        _SCRCPY.focus_or_launch(serial, target_event["package_name"])

    return {
        "ok": True,
        "locked": screen_state["locked"],
        "lock_warning": screen_state["reason"] if screen_state["locked"] else None,
    }


def open_event_in_mirror(event_id: str) -> dict[str, Any]:
    return open_mirror_from_notification(event_id=event_id)


def set_media_output(target: str) -> dict[str, Any]:
    if target not in ("phone", "mac"):
        return {"ok": False, "error": f"Invalid media output: {target}"}
    with _STATE_LOCK:
        _STATE["media_output"] = target
        serial = _STATE["serial"] or TARGET_SERIAL
        active_call = _STATE["active_call"]
        audio_codec = _STATE["audio_codec"]
    _save_prefs()

    return _SCRCPY.set_audio_output(
        serial=serial, mode=target, audio_codec=audio_codec, active_call=active_call
    )


def set_screen_sleep(enabled: bool) -> dict[str, Any]:
    """Route Screen Sleep directly to scrcpy's native Option+o / Option+Shift+o."""
    res = _SCRCPY.set_screen_sleep(bool(enabled))
    with _STATE_LOCK:
        _STATE["screen_sleep_active"] = bool(enabled) if res.get("ok") else _STATE["screen_sleep_active"]
    return res


def set_preferences(prefs: dict[str, Any]) -> dict[str, Any]:
    allowed = {
        "notification_sync_enabled",
        "call_notifications_enabled",
        "mac_ring_chime_enabled",
        "audio_codec",
        "smooth_media",
        "lite_hud",
        "two_finger_swipe_to_tap",
        "active_call",
    }
    changed = False
    with _STATE_LOCK:
        for k, v in prefs.items():
            if k in allowed:
                _STATE[k] = v
                if k in _PERSISTED_PREF_KEYS:
                    changed = True
    if changed:
        _save_prefs()
    return {"ok": True, "status": get_bridge_status()}


def sleep_screen() -> dict[str, Any]:
    with _STATE_LOCK:
        serial = _STATE["serial"] or TARGET_SERIAL
    res = sleep_device_screen(serial)
    with _STATE_LOCK:
        _STATE["screen_state"] = get_device_screen_state(serial)
    return res


def wake_screen() -> dict[str, Any]:
    with _STATE_LOCK:
        serial = _STATE["serial"] or TARGET_SERIAL
    res = wake_device_screen(serial)
    with _STATE_LOCK:
        _STATE["screen_state"] = get_device_screen_state(serial)
    return res


def perform_gesture(action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    with _STATE_LOCK:
        serial = _STATE["serial"] or TARGET_SERIAL
    if not serial:
        return {"ok": False, "error": "No ADB device connected."}
    payload = payload or {}

    if action == "back":
        return send_back(serial)
    if action == "home":
        return send_home(serial)
    if action == "recents":
        return send_recents(serial)
    if action == "notifications":
        return expand_notifications(serial)
    if action == "tap":
        return tap_at(serial, int(payload.get("x", 540)), int(payload.get("y", 1204)))
    if action == "trackpad_swipe":
        w, h = get_device_screen_size(serial)
        start_nx = max(0.08, min(0.92, float(payload.get("start_nx", 0.5))))
        start_ny = max(0.08, min(0.92, float(payload.get("start_ny", 0.5))))
        x1 = int(start_nx * w)
        y1 = int(start_ny * h)
        direction = str(payload.get("direction", "up"))
        ratio = float(payload.get("distance_ratio", 0.30))
        dur = int(payload.get("duration_ms", 180))

        if direction == "left":
            x2, y2 = max(20, x1 - int(w * ratio)), y1
        elif direction == "right":
            x2, y2 = min(w - 20, x1 + int(w * ratio)), y1
        elif direction == "up":
            x2, y2 = x1, max(20, y1 - int(h * ratio))
        else:
            x2, y2 = x1, min(h - 20, y1 + int(h * ratio))

        return swipe_gesture(serial, x1, y1, x2, y2, dur)

    if action == "swipe":
        return swipe_gesture(
            serial,
            int(payload.get("x1", 540)),
            int(payload.get("y1", 1500)),
            int(payload.get("x2", 540)),
            int(payload.get("y2", 900)),
            int(payload.get("duration_ms", 180)),
        )
    if action == "two_finger_h_tap":
        return two_finger_horizontal_swipe_to_tap(
            serial,
            int(payload.get("x1", 300)),
            int(payload.get("y1", 1204)),
            int(payload.get("x2", 780)),
            int(payload.get("y2", 1204)),
        )
    return {"ok": False, "error": f"Unknown gesture: {action}"}


def _sanitize_filename(filename: str) -> str:
    raw_name = Path(filename.replace("\\", "/")).name
    cleaned = re.sub(r"[^A-Za-z0-9._ -]", "_", raw_name).strip(" .")
    return cleaned[:180] or "upload.bin"


def _unique_local_path(local_dir: Path, filename: str) -> Path:
    local_dir.mkdir(parents=True, exist_ok=True)
    safe_name = _sanitize_filename(filename)
    candidate = local_dir / safe_name
    if not candidate.exists():
        return candidate
    stem, suffix = candidate.stem, candidate.suffix
    idx = 1
    while True:
        alt = local_dir / f"{stem}_{idx}{suffix}"
        if not alt.exists():
            return alt
        idx += 1


_BANNER_LOCK = threading.Lock()
_BANNER_STATE: dict[str, Any] = {
    "panel": None,
    "click_view": None,
    "action_views": [],
    "timer": None,
    "seq": 0,
    "kind": "",
    "un_delegate": None,
    "un_authorized": False,
    "un_auth_checked": False,
}
_BANNER_CLASSES: dict[str, Any] = {}


def _send_call_action(action: str) -> dict[str, Any]:
    """
    Send authenticated POST /call/action ("accept" or "decline") to the paired
    Android companion. If Android restricts remote hang-up on decline, fall back
    safely to ADB KEYCODE_ENDCALL on the active USB/Wi-Fi serial.
    """
    if action not in ("accept", "decline"):
        return {"ok": False, "error": f"Invalid call action: {action}"}

    with _SESSION_LOCK:
        active = bool(_SESSION_STATE["session_active"])
        sid = str(_SESSION_STATE["session_id"])
        tok = str(_SESSION_STATE["lease_token"])
        peer_ip = str(_SESSION_STATE["peer_ip"])
        peer_port = int(_SESSION_STATE["peer_port"] or BRIDGE_PORT)
    with _STATE_LOCK:
        serial = _STATE["serial"] or TARGET_SERIAL
        if action == "decline":
            _STATE["active_call"] = False

    handled = False
    android_resp: dict[str, Any] = {}
    if active and peer_ip and tok:
        code, resp = _http_json(
            f"http://{peer_ip}:{peer_port}/call/action",
            method="POST",
            payload={"action": action, "session_id": sid},
            timeout=2.5,
            extra_headers={
                "X-LinkBridge-Token": tok,
                "X-LinkBridge-Device-Id": _MAC_DEVICE_ID,
            },
        )
        android_resp = resp if isinstance(resp, dict) else {}
        handled = code == 200 and bool(android_resp.get("handled", False))

    fallback_used = False
    if action == "decline" and not handled and serial:
        fb = end_call(serial)
        fallback_used = bool(fb.get("ok"))
        handled = handled or fallback_used

    return {
        "ok": True,
        "action": action,
        "handled": handled,
        "fallback_used": fallback_used,
        "detail": android_resp.get("message") or ("Declined via ADB fallback" if fallback_used else ""),
    }


def _get_banner_classes() -> tuple[Any, Any]:
    """Lazily define Objective-C NSPanel & click-view subclasses once."""
    if "panel" in _BANNER_CLASSES:
        return _BANNER_CLASSES["panel"], _BANNER_CLASSES["view"]

    import AppKit  # type: ignore

    class _LinkBridgeBannerPanel(AppKit.NSPanel):
        def canBecomeKeyWindow(self) -> bool:
            return False

        def canBecomeMainWindow(self) -> bool:
            return False

    class _LinkBridgeBannerClickView(AppKit.NSView):
        def initWithFrame_onClick_(self, frame: Any, callback: Any) -> Any:
            self = AppKit.NSView.initWithFrame_(self, frame)
            if self is not None:
                self._lb_on_click = callback
            return self

        def acceptsFirstMouse_(self, _event: Any) -> bool:
            return True

        def mouseDown_(self, _event: Any) -> None:
            cb = getattr(self, "_lb_on_click", None)
            if callable(cb):
                cb()

    _BANNER_CLASSES["panel"] = _LinkBridgeBannerPanel
    _BANNER_CLASSES["view"] = _LinkBridgeBannerClickView
    return _LinkBridgeBannerPanel, _LinkBridgeBannerClickView


def _dismiss_floating_banner(seq: int | None = None, only_kind: str | None = None) -> None:
    """Close the active floating banner safely on the AppKit main thread."""
    def _close() -> None:
        with _BANNER_LOCK:
            if seq is not None and _BANNER_STATE["seq"] != seq:
                return
            if only_kind is not None and _BANNER_STATE["kind"] != only_kind:
                return
            timer = _BANNER_STATE["timer"]
            _BANNER_STATE["timer"] = None
            panel = _BANNER_STATE["panel"]
            _BANNER_STATE["panel"] = None
            _BANNER_STATE["click_view"] = None
            _BANNER_STATE["action_views"] = []
            _BANNER_STATE["kind"] = ""
        if timer is not None:
            timer.cancel()
        if panel is not None:
            try:
                panel.orderOut_(None)
                panel.close()
            except Exception:
                pass

    try:
        from PyObjCTools import AppHelper  # type: ignore

        AppHelper.callAfter(_close)
    except Exception:
        pass


def _show_floating_banner(
    app_header: str,
    title: str,
    body: str,
    event_id: str | None = None,
    kind: str = "notification",
    duration_s: float = 5.0,
) -> None:
    """
    Apple Continuity-style non-stealing, always-on-top floating macOS NSPanel:
    340px wide, corner radius 14px, #16191F @ 94%, 1px #2A2F3A border, 3px left
    #76B900 accent bar (pulsing amber/green for ringing calls), smooth 0.18s
    fade/slide-in, auto-dismiss after 5s (25s or offhook/idle for calls).
    """
    try:
        from PyObjCTools import AppHelper  # type: ignore
    except Exception:
        return

    with _BANNER_LOCK:
        _BANNER_STATE["seq"] += 1
        my_seq = _BANNER_STATE["seq"]
        old_timer = _BANNER_STATE["timer"]
        _BANNER_STATE["timer"] = None
    if old_timer is not None:
        old_timer.cancel()

    def _present() -> None:
        try:
            import AppKit  # type: ignore
            import Foundation  # type: ignore
            import Quartz  # type: ignore

            with _BANNER_LOCK:
                if _BANNER_STATE["seq"] != my_seq:
                    return
                old_panel = _BANNER_STATE["panel"]
                _BANNER_STATE["panel"] = None
                _BANNER_STATE["click_view"] = None
                _BANNER_STATE["action_views"] = []
                _BANNER_STATE["kind"] = ""
            if old_panel is not None:
                try:
                    old_panel.orderOut_(None)
                    old_panel.close()
                except Exception:
                    pass

            BannerPanel, BannerClickView = _get_banner_classes()

            screen = AppKit.NSScreen.mainScreen()
            if screen is None:
                return
            vf = screen.visibleFrame()
            is_call = kind == "call"
            width = 340.0
            height = 126.0 if is_call else 88.0
            right_margin, top_margin = 16.0, 40.0
            target_x = vf.origin.x + vf.size.width - width - right_margin
            y = vf.origin.y + vf.size.height - height - top_margin
            start_frame = Foundation.NSMakeRect(target_x + 24.0, y, width, height)
            final_frame = Foundation.NSMakeRect(target_x, y, width, height)

            style = (
                AppKit.NSWindowStyleMaskBorderless
                | getattr(AppKit, "NSWindowStyleMaskNonactivatingPanel", 1 << 7)
            )
            panel = BannerPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                start_frame, style, AppKit.NSBackingStoreBuffered, False
            )
            panel.setLevel_(AppKit.NSFloatingWindowLevel)
            panel.setOpaque_(False)
            panel.setBackgroundColor_(AppKit.NSColor.clearColor())
            panel.setHasShadow_(True)
            panel.setHidesOnDeactivate_(False)
            panel.setIgnoresMouseEvents_(False)
            panel.setReleasedWhenClosed_(False)
            panel.setAlphaValue_(0.0)

            behavior = (
                getattr(AppKit, "NSWindowCollectionBehaviorCanJoinAllSpaces", 1 << 0)
                | getattr(AppKit, "NSWindowCollectionBehaviorFullScreenAuxiliary", 1 << 8)
                | getattr(AppKit, "NSWindowCollectionBehaviorTransient", 1 << 3)
            )
            panel.setCollectionBehavior_(behavior)

            def _handle_click() -> None:
                _dismiss_floating_banner(my_seq)
                threading.Thread(
                    target=open_mirror_from_notification,
                    args=(event_id,),
                    daemon=True,
                ).start()

            root = BannerClickView.alloc().initWithFrame_onClick_(
                Foundation.NSMakeRect(0.0, 0.0, width, height), _handle_click
            )
            root.setWantsLayer_(True)
            root_layer = root.layer()
            root_layer.setCornerRadius_(14.0)
            root_layer.setMasksToBounds_(True)
            root_layer.setBackgroundColor_(
                AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(
                    22.0 / 255.0, 25.0 / 255.0, 31.0 / 255.0, 0.94
                ).CGColor()
            )
            root_layer.setBorderWidth_(1.0)
            root_layer.setBorderColor_(
                AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(
                    42.0 / 255.0, 47.0 / 255.0, 58.0 / 255.0, 1.0
                ).CGColor()
            )

            green_cg = AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(
                118.0 / 255.0, 185.0 / 255.0, 0.0, 1.0
            ).CGColor()
            amber_cg = AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(
                245.0 / 255.0, 166.0 / 255.0, 35.0 / 255.0, 1.0
            ).CGColor()

            # 3px left accent bar (#76B900; amber/green pulse for incoming calls)
            accent = AppKit.NSView.alloc().initWithFrame_(
                Foundation.NSMakeRect(0.0, 0.0, 3.0, height)
            )
            accent.setWantsLayer_(True)
            accent_layer = accent.layer()
            accent_layer.setBackgroundColor_(green_cg)
            if kind == "call":
                try:
                    pulse = Quartz.CABasicAnimation.animationWithKeyPath_("backgroundColor")
                    pulse.setFromValue_(green_cg)
                    pulse.setToValue_(amber_cg)
                    pulse.setDuration_(0.65)
                    pulse.setAutoreverses_(True)
                    pulse.setRepeatCount_(float("inf"))
                    accent_layer.addAnimation_forKey_(pulse, "callPulse")
                except Exception:
                    pass
            root.addSubview_(accent)

            def _make_label(text: str, rect: Any, font: Any, color: Any, max_lines: int = 1) -> Any:
                lbl = AppKit.NSTextField.labelWithString_(text)
                lbl.setFrame_(rect)
                lbl.setFont_(font)
                lbl.setTextColor_(color)
                lbl.setBackgroundColor_(AppKit.NSColor.clearColor())
                lbl.setDrawsBackground_(False)
                lbl.setBezeled_(False)
                lbl.setEditable_(False)
                lbl.setSelectable_(False)
                lbl.cell().setLineBreakMode_(AppKit.NSLineBreakByTruncatingTail)
                lbl.setMaximumNumberOfLines_(max_lines)
                return lbl

            header_color = AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(
                154.0 / 255.0, 163.0 / 255.0, 178.0 / 255.0, 1.0
            )
            title_color = AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(
                245.0 / 255.0, 247.0 / 255.0, 250.0 / 255.0, 1.0
            )
            body_color = AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(
                199.0 / 255.0, 206.0 / 255.0, 219.0 / 255.0, 1.0
            )

            # 11px muted #9AA3B2 header
            root.addSubview_(
                _make_label(
                    app_header,
                    Foundation.NSMakeRect(14.0, height - 22.0, width - 26.0, 14.0),
                    AppKit.NSFont.systemFontOfSize_weight_(11.0, AppKit.NSFontWeightMedium),
                    header_color,
                    max_lines=1,
                )
            )
            # 13px semibold #F5F7FA title
            root.addSubview_(
                _make_label(
                    title,
                    Foundation.NSMakeRect(14.0, height - 42.0, width - 26.0, 18.0),
                    AppKit.NSFont.systemFontOfSize_weight_(13.0, AppKit.NSFontWeightSemibold),
                    title_color,
                    max_lines=1,
                )
            )
            # 12px regular #C7CEDB body (max 2 lines)
            if body:
                body_y = 48.0 if is_call else 8.0
                root.addSubview_(
                    _make_label(
                        body,
                        Foundation.NSMakeRect(14.0, body_y, width - 26.0, 34.0),
                        AppKit.NSFont.systemFontOfSize_(12.0),
                        body_color,
                        max_lines=2,
                    )
                )

            action_views: list[Any] = []
            if is_call:
                def _make_pill_button(
                    x_pos: float,
                    btn_w: float,
                    label_text: str,
                    fill_rgba: tuple[float, float, float, float],
                    border_rgba: tuple[float, float, float, float],
                    text_rgba: tuple[float, float, float, float],
                    on_click: Any,
                ) -> Any:
                    btn_h = 28.0
                    btn = BannerClickView.alloc().initWithFrame_onClick_(
                        Foundation.NSMakeRect(x_pos, 12.0, btn_w, btn_h), on_click
                    )
                    btn.setWantsLayer_(True)
                    bl = btn.layer()
                    bl.setCornerRadius_(14.0)
                    bl.setMasksToBounds_(True)
                    bl.setBackgroundColor_(
                        AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(*fill_rgba).CGColor()
                    )
                    bl.setBorderWidth_(1.0)
                    bl.setBorderColor_(
                        AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(*border_rgba).CGColor()
                    )
                    lbl = AppKit.NSTextField.labelWithString_(label_text)
                    lbl.setFrame_(Foundation.NSMakeRect(0.0, 5.0, btn_w, 17.0))
                    lbl.setAlignment_(AppKit.NSTextAlignmentCenter)
                    lbl.setFont_(AppKit.NSFont.systemFontOfSize_weight_(12.0, AppKit.NSFontWeightBold))
                    lbl.setTextColor_(AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(*text_rgba))
                    lbl.setBackgroundColor_(AppKit.NSColor.clearColor())
                    lbl.setDrawsBackground_(False)
                    lbl.setBezeled_(False)
                    lbl.setEditable_(False)
                    lbl.setSelectable_(False)
                    btn.addSubview_(lbl)
                    root.addSubview_(btn)
                    return btn

                def _on_decline() -> None:
                    _dismiss_floating_banner(my_seq)
                    threading.Thread(target=_send_call_action, args=("decline",), daemon=True).start()

                def _on_accept() -> None:
                    _dismiss_floating_banner(my_seq)
                    threading.Thread(
                        target=open_mirror_from_notification,
                        args=(event_id,),
                        daemon=True,
                    ).start()
                    threading.Thread(target=_send_call_action, args=("accept",), daemon=True).start()

                btn_w = (width - 14.0 - 12.0 - 10.0) / 2.0
                decline_btn = _make_pill_button(
                    14.0,
                    btn_w,
                    "Decline",
                    (239.0 / 255.0, 68.0 / 255.0, 68.0 / 255.0, 0.22),
                    (239.0 / 255.0, 68.0 / 255.0, 68.0 / 255.0, 0.85),
                    (252.0 / 255.0, 165.0 / 255.0, 165.0 / 255.0, 1.0),
                    _on_decline,
                )
                accept_btn = _make_pill_button(
                    14.0 + btn_w + 10.0,
                    btn_w,
                    "Accept",
                    (118.0 / 255.0, 185.0 / 255.0, 0.0, 1.0),
                    (118.0 / 255.0, 185.0 / 255.0, 0.0, 1.0),
                    (15.0 / 255.0, 17.0 / 255.0, 21.0 / 255.0, 1.0),
                    _on_accept,
                )
                action_views.extend([decline_btn, accept_btn])

            panel.setContentView_(root)
            panel.orderFrontRegardless()

            # Smooth 0.18s fade + slide-in
            try:
                AppKit.NSAnimationContext.runAnimationGroup_completionHandler_(
                    lambda ctx: (
                        ctx.setDuration_(0.18),
                        panel.animator().setAlphaValue_(1.0),
                        panel.animator().setFrame_display_(final_frame, True),
                    ),
                    None,
                )
            except Exception:
                panel.setAlphaValue_(1.0)
                panel.setFrame_display_(final_frame, True)

            timer = threading.Timer(duration_s, _dismiss_floating_banner, args=(my_seq,))
            timer.daemon = True
            with _BANNER_LOCK:
                if _BANNER_STATE["seq"] != my_seq:
                    panel.orderOut_(None)
                    panel.close()
                    return
                _BANNER_STATE["panel"] = panel
                _BANNER_STATE["click_view"] = root
                _BANNER_STATE["action_views"] = action_views
                _BANNER_STATE["kind"] = kind
                _BANNER_STATE["timer"] = timer
            timer.start()
        except Exception as exc:
            print(f"[BANNER] floating notification error: {exc}")

    AppHelper.callAfter(_present)


def _is_bundled_macos_app() -> bool:
    """True only when running inside a frozen macOS .app bundle (never in .venv dev mode)."""
    if not getattr(sys, "frozen", False):
        return False
    try:
        from Foundation import NSBundle  # type: ignore

        bundle_id = str(NSBundle.mainBundle().bundleIdentifier() or "").strip()
        return bool(bundle_id) and bundle_id.lower() != "org.python.python"
    except Exception:
        return False


def _ensure_un_delegate(center: Any) -> None:
    from Foundation import NSObject  # type: ignore

    with _BANNER_LOCK:
        if _BANNER_STATE["un_delegate"] is not None:
            return

        class _LBNotificationDelegate(NSObject):
            def userNotificationCenter_willPresentNotification_withCompletionHandler_(
                self, _center: Any, _notification: Any, completion_handler: Any
            ) -> None:
                # Present banner + sound + list even while LinkBridge.app is frontmost (macOS 11+ bitmask 0x16 = 2|4|16 -> Banner|Sound|List).
                if completion_handler is not None:
                    try:
                        import UserNotifications  # type: ignore

                        opts = (
                            getattr(UserNotifications, "UNNotificationPresentationOptionBanner", 1 << 4)
                            | getattr(UserNotifications, "UNNotificationPresentationOptionSound", 1 << 1)
                            | getattr(UserNotifications, "UNNotificationPresentationOptionList", 1 << 3)
                        )
                        completion_handler(opts)
                    except Exception:
                        completion_handler(0x02 | 0x04)

            def userNotificationCenter_didReceiveNotificationResponse_withCompletionHandler_(
                self, _center: Any, response: Any, completion_handler: Any
            ) -> None:
                try:
                    info = response.notification().request().content().userInfo()
                    eid = str(info.get("event_id", "")) if info else ""
                    threading.Thread(
                        target=open_mirror_from_notification,
                        args=(eid or None,),
                        daemon=True,
                    ).start()
                finally:
                    if completion_handler is not None:
                        completion_handler()

        delegate = _LBNotificationDelegate.alloc().init()
        _BANNER_STATE["un_delegate"] = delegate
        center.setDelegate_(delegate)


def request_macos_notification_authorization() -> dict[str, Any]:
    """
    Gracefully check/request macOS Notification Center permission when running
    inside the bundled LinkBridge.app. Safe no-op when launched from .venv.
    """
    if not _is_bundled_macos_app():
        return {"ok": True, "bundled": False, "authorized": False}
    try:
        import UserNotifications  # type: ignore

        center = UserNotifications.UNUserNotificationCenter.currentNotificationCenter()
        _ensure_un_delegate(center)

        def _on_auth(granted: bool, err: Any) -> None:
            with _BANNER_LOCK:
                _BANNER_STATE["un_authorized"] = bool(granted)
                _BANNER_STATE["un_auth_checked"] = True
            if err is not None:
                print(f"[UN] authorization error: {err}")

        def _on_settings(settings: Any) -> None:
            try:
                status = int(settings.authorizationStatus())
                # 0=NotDetermined, 1=Denied, 2=Authorized, 3=Provisional, 4=Ephemeral
                if status in (2, 3, 4):
                    with _BANNER_LOCK:
                        _BANNER_STATE["un_authorized"] = True
                        _BANNER_STATE["un_auth_checked"] = True
                elif status == 0:
                    opts = (
                        getattr(UserNotifications, "UNAuthorizationOptionBadge", 1 << 0)
                        | getattr(UserNotifications, "UNAuthorizationOptionSound", 1 << 1)
                        | getattr(UserNotifications, "UNAuthorizationOptionAlert", 1 << 2)
                    )
                    center.requestAuthorizationWithOptions_completionHandler_(opts, _on_auth)
                else:
                    with _BANNER_LOCK:
                        _BANNER_STATE["un_authorized"] = False
                        _BANNER_STATE["un_auth_checked"] = True
            except Exception as exc:
                print(f"[UN] settings check error: {exc}")

        center.getNotificationSettingsWithCompletionHandler_(_on_settings)
        return {"ok": True, "bundled": True, "requested": True}
    except Exception as exc:
        print(f"[UN] unavailable: {exc}")
        return {"ok": False, "bundled": True, "authorized": False, "error": str(exc)}


def _post_bundled_un_notification(
    app_header: str,
    title: str,
    body: str,
    event_id: str | None = None,
) -> bool:
    """
    Post via UNUserNotificationCenter ONLY when running inside a bundled .app
    with authorization granted. Returns False otherwise so the themed floating
    NSPanel banner still shows instead of failing silently.
    """
    if not _is_bundled_macos_app():
        return False
    try:
        import UserNotifications  # type: ignore

        with _BANNER_LOCK:
            authorized = bool(_BANNER_STATE.get("un_authorized"))
            checked = bool(_BANNER_STATE.get("un_auth_checked"))
        if not checked:
            request_macos_notification_authorization()
            return False
        if not authorized:
            return False

        center = UserNotifications.UNUserNotificationCenter.currentNotificationCenter()
        _ensure_un_delegate(center)

        content = UserNotifications.UNMutableNotificationContent.alloc().init()
        content.setTitle_(title)
        if app_header:
            content.setSubtitle_(app_header)
        content.setBody_(body)
        content.setUserInfo_({"event_id": event_id or ""})
        req = UserNotifications.UNNotificationRequest.requestWithIdentifier_content_trigger_(
            str(uuid.uuid4()), content, None
        )

        def _on_add(err: Any) -> None:
            if err is not None:
                print(f"[UN] post error: {err}")

        center.addNotificationRequest_withCompletionHandler_(req, _on_add)
        return True
    except Exception:
        return False


def _notify_macos(
    title: str,
    body: str = "",
    event_id: str | None = None,
    app_header: str = "LinkBridge",
    kind: str = "notification",
    duration_s: float = 5.0,
) -> None:
    """
    Display a themed click-to-mirror notification without ever launching Script Editor
    or invoking osascript. Uses UNUserNotificationCenter only inside a bundled .app;
    otherwise displays the non-stealing floating PyObjC NSPanel banner.
    """
    clean_header = re.sub(r"[\r\n]+", " ", str(app_header or "LinkBridge")).strip()[:80]
    clean_title = re.sub(r"[\r\n]+", " ", str(title or clean_header)).strip()[:120]
    clean_body = re.sub(r"[\r\n]+", " ", str(body or "")).strip()[:200]

    if _post_bundled_un_notification(clean_header, clean_title, clean_body, event_id=event_id):
        return
    _show_floating_banner(
        clean_header,
        clean_title,
        clean_body,
        event_id=event_id,
        kind=kind,
        duration_s=duration_s,
    )


def get_transfer_status() -> dict[str, Any]:
    with _STATE_LOCK:
        return dict(_STATE["transfer"])


def _resolve_connected_serial() -> str:
    with _STATE_LOCK:
        serial = _STATE["serial"]
        mstate = _STATE["machine_state"]
        mode = _STATE["mode"]
    if serial:
        if ":" in str(serial) and not _is_manual_pairing_completed():
            return ""
        return serial
    if TARGET_SERIAL:
        return TARGET_SERIAL
    # Never probe or trust stale wireless ADB devices before explicit pairing in this session.
    if mstate != STATE_DASHBOARD and mode != "usb":
        return ""
    allow_wifi = _is_manual_pairing_completed()
    ready = [
        d["serial"]
        for d in list_connected_adb_devices()
        if d["state"] == "device" and (allow_wifi or ":" not in str(d["serial"]))
    ]
    if len(ready) == 1:
        return ready[0]
    return ""


def push_files_to_phone(
    paths: list[str], remote_dir: str = "/sdcard/Download/"
) -> dict[str, Any]:
    valid_paths = [p for p in paths if p and os.path.isfile(p)]
    if not valid_paths:
        return {"ok": False, "error": "No valid local files to send"}

    serial = _resolve_connected_serial()
    if not serial:
        return {"ok": False, "error": "No ADB device available for file transfer."}

    with _STATE_LOCK:
        prev_success_seq = int(_STATE["transfer"].get("last_success_seq", 0))
        prev_error_seq = int(_STATE["transfer"].get("last_error_seq", 0))
        _STATE["transfer"] = {
            "transfer_active": True,
            "filename": os.path.basename(valid_paths[0]),
            "completed": 0,
            "total": len(valid_paths),
            "last_error": "",
            "last_error_seq": prev_error_seq,
            "last_success": "",
            "last_success_seq": prev_success_seq,
        }

    def _worker() -> None:
        last_sent = ""
        sent_count = 0
        try:
            _run_adb(["-s", serial, "shell", "mkdir", "-p", "/sdcard/Download"], timeout=4.0)
            for idx, local_path in enumerate(valid_paths, start=1):
                fname = os.path.basename(local_path)
                remote_path = f"/sdcard/Download/{fname}"
                with _STATE_LOCK:
                    _STATE["transfer"]["filename"] = fname
                    _STATE["transfer"]["completed"] = idx - 1

                cmd_args = ["-s", serial, "push", local_path, remote_path]
                code, out, err = _run_adb(cmd_args, timeout=120.0)
                print(f"[TRANSFER] cmd=adb {' '.join(cmd_args)} rc={code} out={out!r} err={err!r}")
                if code != 0:
                    detail = err or out or f"adb push exited with code {code}"
                    with _STATE_LOCK:
                        _STATE["transfer"]["last_error"] = detail
                        _STATE["transfer"]["last_error_seq"] = int(_STATE["transfer"].get("last_error_seq", 0)) + 1
                    return

                try:
                    _run_adb(
                        [
                            "-s",
                            serial,
                            "shell",
                            "am",
                            "broadcast",
                            "-a",
                            "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
                            "-d",
                            f"file://{remote_path}",
                        ],
                        timeout=3.0,
                    )
                except Exception:
                    pass

                last_sent = fname
                sent_count = idx
                with _STATE_LOCK:
                    _STATE["transfer"]["completed"] = idx
                    _STATE["transfer"]["last_success"] = fname
            if sent_count > 0:
                with _STATE_LOCK:
                    _STATE["transfer"]["last_success"] = last_sent
                    _STATE["transfer"]["last_success_seq"] = int(_STATE["transfer"].get("last_success_seq", 0)) + 1
        finally:
            with _STATE_LOCK:
                _STATE["transfer"]["transfer_active"] = False

    threading.Thread(target=_worker, daemon=True).start()
    return {"ok": True, "total": len(valid_paths)}


def list_phone_files(remote_dir: str = "/sdcard/Download/") -> dict[str, Any]:
    with _STATE_LOCK:
        serial = _STATE["serial"] or TARGET_SERIAL
    if not serial:
        return {"ok": False, "files": [], "error": "No ADB device connected"}
    code, out, err = _run_adb(["-s", serial, "shell", "ls", "-1p", remote_dir], timeout=5.0)
    if code != 0:
        return {"ok": False, "files": [], "error": err or "Could not list folder"}
    files = [
        {"name": line.strip(), "path": f"{remote_dir.rstrip('/')}/{line.strip()}"}
        for line in out.splitlines()
        if line.strip() and not line.strip().endswith("/")
    ]
    return {"ok": True, "files": files[:40]}


def pull_file_to_mac(
    remote_path: str, local_dir: str | None = None
) -> dict[str, Any]:
    with _STATE_LOCK:
        serial = _STATE["serial"] or TARGET_SERIAL
    if not serial:
        return {"ok": False, "error": "No ADB device connected"}
    dest_dir = Path(local_dir).expanduser() if local_dir else DEFAULT_DOWNLOADS_DIR / "LinkBridge"
    dest_path = _unique_local_path(dest_dir, Path(remote_path).name)
    code, _, err = _run_adb(["-s", serial, "pull", remote_path, str(dest_path)], timeout=60.0)
    if code != 0:
        return {"ok": False, "error": err or "Pull failed"}
    _notify_macos("LinkBridge", f"Saved {dest_path.name} to Downloads/LinkBridge")
    return {"ok": True, "saved_to": str(dest_path)}


def _usb_tunnel_watcher() -> None:
    """
    Detect authorized USB devices ONLY when the user explicitly selects USB mode.
    Remains completely paused on `_USB_POLL_EVENT` during idle Screen 1 and Wi-Fi
    sessions so zero `adb` subprocesses fire on Screen 1.
    """
    global _LAST_USB_TUNNEL_SERIAL, _USB_TUNNEL_BACKOFF_UNTIL
    cached_models: dict[str, str] = {}
    while not _STOP_BG_EVENT.is_set():
        # Block passively until user explicitly selects USB mode or clicks Re-check USB.
        if not _USB_POLL_EVENT.wait(timeout=1.5):
            continue
        if _STOP_BG_EVENT.is_set():
            break
        if _is_usb_adb_polling_allowed():
            usb = detect_usb_device(TARGET_SERIAL)
            if usb.get("connected") and usb.get("serial"):
                serial = str(usb["serial"])
                now = time.monotonic()
                tunnel_ok = serial == _LAST_USB_TUNNEL_SERIAL
                if not tunnel_ok and now >= _USB_TUNNEL_BACKOFF_UNTIL:
                    rev = setup_usb_reverse(serial, remote_port=USB_REVERSE_PORT, local_port=BRIDGE_PORT)
                    fwd = setup_usb_forward(serial, remote_port=BRIDGE_PORT, local_port=COMPANION_FORWARD_PORT)
                    rev_ok = bool(rev.get("ok") or rev.get("already_in_use"))
                    fwd_ok = bool(fwd.get("ok") or fwd.get("already_in_use"))
                    if rev_ok and fwd_ok:
                        _LAST_USB_TUNNEL_SERIAL = serial
                        _USB_TUNNEL_BACKOFF_UNTIL = 0.0
                        tunnel_ok = True
                    else:
                        # Avoid spamming adb reverse/forward every 1.5s on persistent error
                        _USB_TUNNEL_BACKOFF_UNTIL = now + 10.0

                if serial not in cached_models:
                    cached_models[serial] = get_device_model(serial)
                alive, health = _probe_usb_companion_alive(timeout=0.8)
                with _STATE_LOCK:
                    if (
                        bool(_STATE.get("usb_polling_enabled"))
                        and _STATE["mode"] == "usb"
                        and _STATE["machine_state"] in (STATE_DISCOVERING, STATE_USB_CHECK, STATE_MODE_SELECT)
                    ):
                        _STATE["usb_detected"] = True
                        _STATE["usb_tunnel_active"] = bool(tunnel_ok or alive)
                        _STATE["usb_companion_ready"] = alive
                        _STATE["serial"] = serial
                        _STATE["device_model"] = health.get("device_name") or cached_models[serial]
                        if _STATE["usb_fallback_notice"]:
                            _STATE["usb_fallback_notice"] = ""
                        if alive and _STATE["last_error"] and "reverse" in str(_STATE["last_error"]).lower():
                            _STATE["last_error"] = None
            else:
                if _LAST_USB_TUNNEL_SERIAL:
                    _LAST_USB_TUNNEL_SERIAL = ""
                _USB_TUNNEL_BACKOFF_UNTIL = 0.0
                if "unauthorized" in str(usb.get("error") or "").lower():
                    _set_live_status("Waiting for Allow USB debugging on your phone...", "warn")
                with _STATE_LOCK:
                    if (
                        bool(_STATE.get("usb_polling_enabled"))
                        and _STATE["mode"] == "usb"
                        and _STATE["machine_state"] in (STATE_DISCOVERING, STATE_USB_CHECK, STATE_MODE_SELECT)
                    ):
                        _STATE["usb_detected"] = False
                        _STATE["usb_tunnel_active"] = False
                        _STATE["usb_companion_ready"] = False
                        if _STATE["serial"] and ":" not in str(_STATE["serial"]):
                            _STATE["serial"] = None
        time.sleep(1.5)


def start_session() -> dict[str, Any]:
    with _SESSION_LOCK:
        _SESSION_STATE["session_active"] = True
        _SESSION_STATE["session_id"] = str(uuid.uuid4())
        _SESSION_STATE["lease_token"] = _generate_session_token()
        _SESSION_STATE["last_heartbeat"] = time.time()
        return dict(_SESSION_STATE)


def update_heartbeat(session_id: str) -> dict[str, Any]:
    with _SESSION_LOCK:
        if _SESSION_STATE["session_active"] and session_id and _SESSION_STATE["session_id"] == session_id:
            _SESSION_STATE["last_heartbeat"] = time.time()
            return {"ok": True}
        return {"ok": False}


def end_session(session_id: str = "") -> dict[str, Any]:
    return terminate_session(session_id=session_id, notify_peer=False)


def _udp_beacon_broadcaster() -> None:
    """Broadcast local LinkBridge Mac presence over UDP strictly on local subnet."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    except OSError:
        sock.close()
        return

    while not _STOP_BG_EVENT.is_set():
        with _STATE_LOCK:
            mstate = _STATE["machine_state"]
            mode = _STATE["mode"]
        if mstate in (STATE_DISCOVERING, STATE_USB_CHECK, STATE_MODE_SELECT):
            ip = get_local_ipv4("wifi")
            if ip and ip != "127.0.0.1":
                beacon = json.dumps(
                    {
                        "proto": "linkbridge-v1",
                        "role": "mac",
                        "device_name": _MAC_DEVICE_NAME,
                        "device_id": _MAC_DEVICE_ID,
                        "ip": ip,
                        "port": BRIDGE_PORT,
                        "mode": "wifi",
                    }
                ).encode("utf-8")
                for baddr in get_broadcast_addresses():
                    try:
                        sock.sendto(beacon, (baddr, DISCOVERY_UDP_PORT))
                    except OSError:
                        pass
        time.sleep(2.0)

    sock.close()


def _is_local_lan_ip(ip_str: str) -> bool:
    """Allow strictly loopback, RFC-1918 private LAN, and link-local addresses."""
    norm = _normalize_ip(ip_str)
    if not norm:
        return False
    try:
        addr = ipaddress.ip_address(norm)
        return bool(addr.is_loopback or addr.is_private or addr.is_link_local)
    except ValueError:
        return False


def _udp_beacon_listener() -> None:
    """Listen for Android companion UDP beacons on the local subnet."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        sock.bind(("0.0.0.0", DISCOVERY_UDP_PORT))
        sock.settimeout(1.0)
    except OSError:
        sock.close()
        return

    while not _STOP_BG_EVENT.is_set():
        try:
            data, addr = sock.recvfrom(4096)
        except socket.timeout:
            continue
        except OSError:
            break
        if not _is_local_lan_ip(addr[0] if addr else ""):
            continue
        try:
            msg = json.loads(data.decode("utf-8"))
        except Exception:
            continue
        if msg.get("proto") != "linkbridge-v1" or msg.get("role") != "android":
            continue
        did = str(msg.get("device_id") or "")
        if not did or did == _MAC_DEVICE_ID:
            continue
        # Remove immediately on explicit goodbye / background beacon; never list non-foreground apps.
        if msg.get("bye") is True or msg.get("app_foreground") is not True:
            with _PEERS_LOCK:
                _DISCOVERED_PEERS.pop(did, None)
            continue
        peer_ip = str(msg.get("ip") or addr[0])
        has_readiness_fields = any(k in msg for k in ("ready", "dev_options", "wifi_debug"))
        if "ready" in msg:
            ready_flag = bool(msg.get("ready"))
        elif has_readiness_fields:
            ready_flag = bool(msg.get("dev_options", False)) and bool(msg.get("wifi_debug", False))
        else:
            # Graceful fallback for older companion beacons without readiness fields.
            ready_flag = True
        with _PEERS_LOCK:
            _DISCOVERED_PEERS[did] = {
                "device_id": did,
                "device_name": str(msg.get("device_name") or "Android Phone"),
                "ip": peer_ip,
                "port": int(msg.get("port") or BRIDGE_PORT),
                "mode": str(msg.get("mode") or "wifi"),
                "wireless_adb_enabled": bool(msg.get("wireless_adb_enabled", False)),
                "dev_options": bool(msg.get("dev_options", ready_flag)),
                "wifi_debug": bool(msg.get("wifi_debug", msg.get("wireless_adb_enabled", ready_flag))),
                "usb_debug": bool(msg.get("usb_debug", False)),
                "ready": ready_flag,
                "last_seen": time.time(),
            }

    sock.close()


def _session_watchdog() -> None:
    """
    Check every 1s for:
    - Expired heartbeat leases
    - USB cable unplug during an active USB session (instant zero-trace wipe)
    - Expired pending 6-digit PIN challenges
    """
    while not _STOP_BG_EVENT.is_set():
        time.sleep(1.0)
        # Expire stale PIN challenges
        _get_pin_public_state()

        expired_id = None
        usb_unplugged_sid = None
        with _SESSION_LOCK:
            if _SESSION_STATE["session_active"]:
                if (time.time() - _SESSION_STATE["last_heartbeat"]) > HEARTBEAT_TIMEOUT_SECONDS:
                    expired_id = _SESSION_STATE["session_id"]
        if not expired_id:
            with _STATE_LOCK:
                is_usb_sess = _STATE["mode"] == "usb" and _STATE["machine_state"] in (
                    STATE_CONNECTION_CONFIRMED,
                    STATE_HANDSHAKING,
                    STATE_DASHBOARD,
                )
                usb_serial = str(_STATE["serial"] or "")
                active_sid = str(_STATE["session_id"] or "")
            if is_usb_sess and usb_serial and ":" not in usb_serial:
                usb_check = detect_usb_device(usb_serial)
                if not usb_check.get("connected"):
                    usb_unplugged_sid = active_sid

        if expired_id:
            terminate_session(session_id=expired_id, notify_peer=True)
        elif usb_unplugged_sid is not None:
            terminate_session(session_id=usb_unplugged_sid, notify_peer=False)
            _set_live_status("USB cable unplugged — session wiped", "warn")


_MACOS_SETTINGS_URLS: dict[str, str] = {
    "accessibility": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
    "local_network": "x-apple.systempreferences:com.apple.preference.security?Privacy_LocalNetwork",
    "firewall": "x-apple.systempreferences:com.apple.Firewall",
    "notifications": "x-apple.systempreferences:com.apple.preference.notifications",
}


def open_macos_settings(pane: str) -> dict[str, Any]:
    """Open a whitelisted macOS System Settings pane for guided permissions setup."""
    url = _MACOS_SETTINGS_URLS.get(str(pane or "").strip().lower())
    if not url:
        return {"ok": False, "error": "Unsupported settings pane."}
    try:
        subprocess.run(["open", url], shell=False, check=False, timeout=4.0)
        return {"ok": True, "pane": pane}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def recheck_accessibility() -> dict[str, Any]:
    """Live re-check for macOS Accessibility permission (required for CGEventTap swipes)."""
    trusted = True
    try:
        from ApplicationServices import AXIsProcessTrusted  # type: ignore
        trusted = bool(AXIsProcessTrusted())
    except Exception:
        trusted = False
    hook_ok = False
    with _STATE_LOCK:
        mirror_on = bool(_STATE.get("scrcpy_running"))
    if trusted and mirror_on:
        hook_res = _TRACKPAD_INTERCEPTOR.start()
        hook_ok = bool(hook_res.get("ok"))
    with _STATE_LOCK:
        _STATE["accessibility_needed"] = not trusted
        if trusted and hook_ok:
            _STATE["trackpad_hook_active"] = True
        elif not trusted:
            _STATE["trackpad_hook_active"] = False
    return {
        "ok": True,
        "trusted": trusted,
        "accessibility_needed": not trusted,
        "trackpad_hook_active": hook_ok,
        "status": get_bridge_status(),
    }


def get_preflight_checks(mode: str | None = None) -> dict[str, Any]:
    with _STATE_LOCK:
        active_mode = mode or _STATE["mode"]
        active_serial = _STATE["serial"] or TARGET_SERIAL
    return run_preflight_checks(mode=active_mode, target_serial=active_serial)


def verify_env() -> dict[str, Any]:
    return verify_binaries()


class _BridgeHTTPHandler(BaseHTTPRequestHandler):
    def _send_json(self, status: int, data: dict[str, Any]) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _client_ip(self) -> str:
        return _normalize_ip(self.client_address[0] if self.client_address else "")

    def do_GET(self) -> None:
        if not _is_local_lan_ip(self._client_ip()):
            self._send_json(403, {"ok": False, "error": "Forbidden: local network only"})
            return
        if self.path == "/health":
            with _STATE_LOCK:
                mstate = _STATE["machine_state"]
            self._send_json(
                200,
                {
                    "ok": True,
                    "service": "mac-bridge",
                    "role": "mac",
                    "device_name": _MAC_DEVICE_NAME,
                    "device_id": _MAC_DEVICE_ID,
                    "port": BRIDGE_PORT,
                    "state": mstate,
                },
            )
            return

        ok, err = _authorize_request(self.headers, self._client_ip())
        if not ok:
            self._send_json(401, {"ok": False, "error": f"Unauthorized: {err}"})
            return

        if self.path == "/status":
            self._send_json(200, get_bridge_status())
            return
        if self.path == "/api/session/status":
            with _SESSION_LOCK:
                sess = dict(_SESSION_STATE)
                sess.pop("lease_token", None)
            with _STATE_LOCK:
                sess["machine_state"] = _STATE["machine_state"]
                sess["mode"] = _STATE["mode"]
            self._send_json(200, sess)
            return
        if self.path == "/events":
            self._send_json(200, {"events": get_events()})
            return
        self._send_json(404, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:
        client_ip = self._client_ip()
        if not _is_local_lan_ip(client_ip):
            self._send_json(403, {"ok": False, "error": "Forbidden: local network only"})
            return
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b""

        if self.path == "/api/upload":
            ok, err = _authorize_request(self.headers, client_ip)
            if not ok:
                self._send_json(401, {"ok": False, "error": f"Unauthorized: {err}"})
                return
            req_sid = self.headers.get("X-Session-Id", "").strip()
            with _SESSION_LOCK:
                active_sid = str(_SESSION_STATE["session_id"])
            if req_sid and req_sid != active_sid:
                self._send_json(401, {"ok": False, "error": "Unauthorized: invalid or expired session_id"})
                return

            dest_dir = DEFAULT_DOWNLOADS_DIR
            ctype = self.headers.get("Content-Type", "")
            filename = self.headers.get("X-Filename", "shared_file.bin")
            data_bytes = raw

            if "multipart/form-data" in ctype and "boundary=" in ctype:
                boundary = ctype.split("boundary=")[-1].strip().strip('"').encode("utf-8")
                parts = raw.split(b"--" + boundary)
                for part in parts:
                    if b"\r\n\r\n" in part:
                        hdr, body = part.split(b"\r\n\r\n", 1)
                        m = re.search(rb'filename="([^"]+)"', hdr)
                        if m:
                            filename = m.group(1).decode("utf-8", errors="replace")
                            data_bytes = body.rstrip(b"\r\n")
                            break

            dest_path = _unique_local_path(dest_dir, filename)
            try:
                dest_path.write_bytes(data_bytes)
            except OSError as exc:
                self._send_json(500, {"ok": False, "error": f"Failed to save file: {exc}"})
                return
            _notify_macos("LinkBridge", f"Received file: {dest_path.name}")
            self._send_json(200, {"ok": True, "saved_to": str(dest_path)})
            return

        try:
            payload = json.loads((raw or b"{}").decode("utf-8"))
        except Exception:
            self._send_json(400, {"ok": False, "error": "Invalid JSON"})
            return

        if self.path == "/handshake/pin/request":
            status_code, resp = _handle_incoming_pin_request(payload, client_ip)
            self._send_json(status_code, resp)
            return

        if self.path == "/handshake/pin/verify":
            status_code, resp = _handle_incoming_pin_verify(payload, client_ip)
            self._send_json(status_code, resp)
            return

        if self.path == "/handshake/initiate":
            with _SESSION_LOCK:
                sess_active = bool(_SESSION_STATE["session_active"])
            with _STATE_LOCK:
                mstate = _STATE["machine_state"]
            if sess_active or mstate not in (STATE_DISCOVERING, STATE_USB_CHECK, STATE_MODE_SELECT):
                self._send_json(
                    401,
                    {"ok": False, "error": "Unauthorized: device is already locked in an active session"},
                )
                return

            peer_device_id = str(payload.get("peer_device_id") or "").strip()
            if not peer_device_id:
                self._send_json(401, {"ok": False, "error": "Unauthorized: missing peer_device_id"})
                return

            mode = str(payload.get("mode") or "wifi")
            # Strict Wi-Fi Security Wall: direct /handshake/initiate is ONLY allowed for USB loopback!
            if mode != "usb" or client_ip != "127.0.0.1":
                self._send_json(
                    401,
                    {"ok": False, "error": "Unauthorized: Wi-Fi pairing requires 6-digit PIN verification"},
                )
                return

            session_id = str(payload.get("session_id") or uuid.uuid4())
            token = str(payload.get("token") or "").strip()
            if len(token) < 16:
                token = _generate_session_token()
            peer_ip = "127.0.0.1"
            peer_port = COMPANION_FORWARD_PORT
            peer_name = str(payload.get("peer_name") or "Android Phone")

            usb = detect_usb_device(TARGET_SERIAL)
            serial = usb["serial"] if usb.get("connected") else None

            _enter_confirmed_and_handshake(
                session_id=session_id,
                token=token,
                mode="usb",
                peer_ip=peer_ip,
                peer_port=peer_port,
                peer_name=peer_name,
                peer_device_id=peer_device_id,
                serial=serial,
                confirm_url=None,
            )
            self._send_json(
                200,
                {
                    "ok": True,
                    "session_id": session_id,
                    "token": token,
                    "device_name": _MAC_DEVICE_NAME,
                    "device_id": _MAC_DEVICE_ID,
                    "state": STATE_CONNECTION_CONFIRMED,
                },
            )
            return

        if self.path == "/handshake/confirm":
            ok, err = _authorize_request(self.headers, client_ip, allow_pre_dashboard=True)
            if not ok:
                self._send_json(401, {"ok": False, "error": f"Unauthorized: {err}"})
                return
            sid = str(payload.get("session_id", ""))
            tok = str(payload.get("token", ""))
            with _SESSION_LOCK:
                valid = (
                    _SESSION_STATE["session_active"]
                    and _SESSION_STATE["session_id"] == sid
                    and secrets.compare_digest(str(_SESSION_STATE["lease_token"]), tok)
                )
                if valid:
                    _SESSION_STATE["last_heartbeat"] = time.time()
            if not valid:
                self._send_json(401, {"ok": False, "error": "Unauthorized: handshake mismatch"})
                return
            self._send_json(200, {"ok": True, "state": STATE_DASHBOARD})
            return

        # All remaining endpoints strictly require the active locked session token (HTTP 401 otherwise)
        ok, err = _authorize_request(
            self.headers,
            client_ip,
            allow_pre_dashboard=self.path in ("/session/terminate", "/api/session/end", "/disconnect"),
        )
        if not ok:
            self._send_json(401, {"ok": False, "error": f"Unauthorized: {err}"})
            return

        if self.path == "/api/session/start":
            self._send_json(401, {"ok": False, "error": "Unauthorized: use 6-digit PIN gate or USB tunnel"})
            return

        if self.path == "/api/session/heartbeat":
            res = update_heartbeat(str(payload.get("session_id", "")))
            self._send_json(200 if res.get("ok") else 401, res)
            return

        if self.path in ("/session/terminate", "/api/session/end", "/disconnect"):
            res = terminate_session(str(payload.get("session_id", "")), notify_peer=False)
            self._send_json(200 if res.get("ok") else 401, res)
            return

        if self.path == "/event":
            res = ingest_event(payload)
            self._send_json(200, res)
            return

        if self.path == "/mirror/open":
            res = open_mirror_from_notification(str(payload.get("event_id") or "") or None)
            self._send_json(200 if res.get("ok") else 409, res)
            return

        self._send_json(404, {"ok": False, "error": "Not found"})

    def log_message(self, format: str, *args: Any) -> None:
        return


def _check_stale_wireless_adb_on_startup() -> bool:
    """
    Zero-subprocess startup safeguard (uses read-only smartsocket TCP 127.0.0.1:5037).
    Ensures LinkBridge never wakes up or blindly trusts a stale wireless ADB transport
    left behind by another tool or previous session until the user manually pairs.
    """
    _set_manual_pairing_completed(False)
    stale = _detect_external_adb_wireless_reattach()
    with _STATE_LOCK:
        _STATE["wifi_adb_paired_this_session"] = False
        _STATE["ephemeral_wifi_adb_serial"] = ""
        if stale:
            _STATE["external_adb_reattached"] = True
    if stale:
        print(
            "[STARTUP] Stale wireless ADB session detected on 127.0.0.1:5037 — "
            "ignored until explicit pairing/connection on Screen 1."
        )
    return stale


def start_event_server() -> dict[str, Any]:
    global _HTTP_SERVER, _HTTP_THREAD, _BACKGROUND_STARTED
    _STOP_BG_EVENT.clear()
    _check_stale_wireless_adb_on_startup()
    if not _BACKGROUND_STARTED:
        _BACKGROUND_STARTED = True
        threading.Thread(target=_session_watchdog, daemon=True).start()
        threading.Thread(target=_usb_tunnel_watcher, daemon=True).start()
        threading.Thread(target=_udp_beacon_broadcaster, daemon=True).start()
        threading.Thread(target=_udp_beacon_listener, daemon=True).start()

    if _HTTP_SERVER is not None:
        return {"ok": True, "port": BRIDGE_PORT}
    try:
        _HTTP_SERVER = ThreadingHTTPServer(("0.0.0.0", BRIDGE_PORT), _BridgeHTTPHandler)
        _HTTP_THREAD = threading.Thread(target=_HTTP_SERVER.serve_forever, daemon=True)
        _HTTP_THREAD.start()
        return {"ok": True, "port": BRIDGE_PORT}
    except OSError as exc:
        _HTTP_SERVER = None
        return {"ok": False, "error": str(exc)}


def stop_event_server() -> None:
    global _HTTP_SERVER, _HTTP_THREAD, _BACKGROUND_STARTED
    _STOP_BG_EVENT.set()
    _USB_POLL_EVENT.set()  # Wake watcher so it immediately exits on _STOP_BG_EVENT
    cancel_wireless_adb_qr_pairing()
    _stop_adb_mdns_warmup()
    _BACKGROUND_STARTED = False
    if _HTTP_SERVER is not None:
        try:
            _HTTP_SERVER.shutdown()
            _HTTP_SERVER.server_close()
        except Exception:
            pass
    _HTTP_SERVER = None
    _HTTP_THREAD = None
