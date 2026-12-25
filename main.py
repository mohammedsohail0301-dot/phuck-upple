"""
PyWebView desktop host and BridgeAPI for mac-bridge (LinkBridge).
"""

import atexit
import os
from pathlib import Path
import sys
import threading
import webview
from webview.dom import DOMEventHandler

from backend.bridge_services import (
    cancel_pin_pairing,
    cancel_wireless_adb_qr_pairing,
    check_wifi_adb_status,
    clear_events,
    connect_to_peer,
    connect_usb_direct,
    disconnect_session,
    discover_wireless_adb,
    enable_wifi_mirroring,
    fallback_mirror_to_usb,
    get_bridge_status,
    get_discovered_peers,
    get_events,
    get_preflight_checks,
    get_transfer_status,
    get_wireless_adb_qr_status,
    initiate_pin_pairing,
    list_phone_files,
    notify_android_adb_guide,
    open_event_in_mirror,
    open_macos_settings,
    open_mirror_from_notification,
    pair_and_connect_wireless_adb,
    perform_gesture,
    pull_file_to_mac,
    push_files_to_phone,
    recheck_accessibility,
    request_macos_notification_authorization,
    retry_wireless_adb_connect,
    run_usb_preflight,
    scan_network_companions,
    select_mode,
    set_media_output,
    set_preferences,
    set_screen_sleep,
    sleep_screen,
    start_event_server,
    start_wireless_adb_qr_pairing,
    stop_event_server,
    terminate_session,
    toggle_scrcpy,
    unpair_reset,
    verify_env,
    wake_screen,
)
from config import disconnect_and_cleanup


class BridgeAPI:
    """Exposed to window.pywebview.api.* in the frontend."""

    def get_status(self) -> dict:
        return get_bridge_status()

    def run_usb_preflight(self) -> dict:
        return run_usb_preflight()

    def get_discovered_peers(self) -> list[dict]:
        return get_discovered_peers()

    def select_mode(self, mode: str) -> dict:
        return select_mode(mode)

    def connect_usb_direct(self) -> dict:
        return connect_usb_direct()

    def connect_to_peer(self, device_id: str, mode: str | None = None) -> dict:
        return connect_to_peer(device_id, mode=mode)

    def initiate_pin_pairing(self, device_id: str, mode: str | None = None) -> dict:
        return initiate_pin_pairing(device_id, mode=mode)

    def cancel_pin_pairing(self) -> dict:
        return cancel_pin_pairing()

    def notify_android_adb_guide(self) -> dict:
        return notify_android_adb_guide()

    def check_wifi_adb_status(self, peer_ip: str = "") -> dict:
        return check_wifi_adb_status(peer_ip=peer_ip)

    def discover_wireless_adb(self, peer_ip: str = "") -> dict:
        return discover_wireless_adb(peer_ip=peer_ip)

    def pair_and_connect_wireless_adb(
        self, ip: str, pair_port: str, code: str, debug_port: str = ""
    ) -> dict:
        return pair_and_connect_wireless_adb(
            ip=ip, pair_port=pair_port, code=code, debug_port=debug_port
        )

    def start_wireless_adb_qr_pairing(self, peer_ip: str = "") -> dict:
        return start_wireless_adb_qr_pairing(peer_ip=peer_ip)

    def get_wireless_adb_qr_status(self) -> dict:
        return get_wireless_adb_qr_status()

    def cancel_wireless_adb_qr_pairing(self) -> dict:
        return cancel_wireless_adb_qr_pairing()

    def retry_wireless_adb_connect(self, peer_ip: str = "") -> dict:
        return retry_wireless_adb_connect(peer_ip=peer_ip)

    def scan_network_companions(self) -> list[dict]:
        return scan_network_companions()

    def get_events(self) -> list[dict]:
        return get_events()

    def clear_events(self) -> dict:
        return clear_events()

    def disconnect(self) -> dict:
        return terminate_session(notify_peer=True)

    def end_session(self) -> dict:
        return terminate_session(notify_peer=True)

    def unpair_reset(self) -> dict:
        return terminate_session(notify_peer=True)

    def toggle_scrcpy(self) -> dict:
        return toggle_scrcpy()

    def enable_wifi_mirroring(self, phone_ip: str | None = None, port: int = 5555) -> dict:
        return enable_wifi_mirroring(phone_ip=phone_ip, port=port)

    def fallback_mirror_to_usb(self) -> dict:
        return fallback_mirror_to_usb()

    def open_event_mirror(self, event_id: str) -> dict:
        return open_event_in_mirror(event_id)

    def open_mirror_from_notification(self, event_id: str | None = None) -> dict:
        return open_mirror_from_notification(event_id=event_id)

    def set_media_output(self, target: str) -> dict:
        return set_media_output(target)

    def set_preferences(self, prefs: dict) -> dict:
        return set_preferences(prefs)

    def set_screen_sleep(self, enabled: bool) -> dict:
        return set_screen_sleep(enabled)

    def sleep_screen(self) -> dict:
        return sleep_screen()

    def wake_screen(self) -> dict:
        return wake_screen()

    def gesture(self, action: str, payload: dict | None = None) -> dict:
        return perform_gesture(action, payload)

    def verify_env(self) -> dict:
        return verify_env()

    def get_preflight_checks(self, mode: str | None = None) -> dict:
        return get_preflight_checks(mode=mode)

    def open_macos_settings(self, pane: str) -> dict:
        return open_macos_settings(pane)

    def recheck_accessibility(self) -> dict:
        return recheck_accessibility()

    def push_files_to_phone(self, paths: list[str]) -> dict:
        return push_files_to_phone(paths)

    def get_transfer_status(self) -> dict:
        return get_transfer_status()

    def choose_and_push_files(self) -> dict:
        if not webview.windows:
            return {"ok": False, "error": "No active window"}
        result = webview.windows[0].create_file_dialog(
            webview.OPEN_DIALOG, allow_multiple=True
        )
        if not result:
            return {"ok": False, "cancelled": True}
        return push_files_to_phone(list(result))

    def list_phone_files(self, remote_dir: str = "/sdcard/Download/") -> dict:
        return list_phone_files(remote_dir)

    def pull_file_to_mac(self, remote_path: str) -> dict:
        return pull_file_to_mac(remote_path)


def _resolve_ui_index_path() -> Path:
    """Resolve ui/index.html safely for both `.venv` dev and frozen `.app` runs."""
    if getattr(sys, "frozen", False):
        exe_ui = Path(sys.executable).resolve().parent.parent / "Resources" / "ui" / "index.html"
        if exe_ui.exists():
            return exe_ui
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            cand = Path(meipass).resolve() / "ui" / "index.html"
            if cand.exists():
                return cand
    return Path(__file__).resolve().parent / "ui" / "index.html"


def main() -> int:
    start_event_server()
    ui_path = _resolve_ui_index_path().as_uri()
    api = BridgeAPI()

    window = webview.create_window(
        title="mac-bridge — LinkBridge",
        url=ui_path,
        js_api=api,
        width=1120,
        height=760,
        min_size=(940, 660),
        background_color="#0F1115",
    )

    def _on_loaded(*_args) -> None:
        def _on_dragover(_e) -> None:
            return None

        def _on_drop(e) -> None:
            try:
                files = (e or {}).get("dataTransfer", {}).get("files", [])
                valid_paths = []
                for f in files:
                    p = f.get("pywebviewFullPath") if isinstance(f, dict) else None
                    if p and os.path.isfile(p):
                        valid_paths.append(p)
                if valid_paths:
                    push_files_to_phone(valid_paths)
            finally:
                window.evaluate_js("window.hideDropOverlay && window.hideDropOverlay()")

        window.dom.document.events.dragover += DOMEventHandler(
            _on_dragover, prevent_default=True, stop_propagation=False
        )
        window.dom.document.events.drop += DOMEventHandler(
            _on_drop, prevent_default=True, stop_propagation=False
        )
        # Gracefully request macOS Notification Center authorization ONLY when frozen as LinkBridge.app.
        request_macos_notification_authorization()

    _shutdown_lock = threading.Lock()
    _shutdown_done = False

    def _shutdown_once(notify_peer: bool = True) -> None:
        nonlocal _shutdown_done
        with _shutdown_lock:
            if _shutdown_done:
                return
            _shutdown_done = True
        stop_event_server()
        # Runs bare `adb disconnect` with ADB_MDNS_AUTO_CONNECT=0 and `adb kill-server` if no USB session is active.
        terminate_session(notify_peer=notify_peer, app_exit=True)

    def _on_closed(*_args) -> None:
        _shutdown_once(notify_peer=True)

    atexit.register(lambda: _shutdown_once(notify_peer=False))
    window.events.loaded += _on_loaded
    window.events.closed += _on_closed
    webview.start()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
