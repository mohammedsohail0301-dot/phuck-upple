"""
Centralized configuration, binary resolution, and ADB device/gesture helpers
for mac-bridge (LinkBridge).
"""

import ipaddress
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import threading
import time

TARGET_SERIAL: str = os.environ.get("LINKBRIDGE_DEVICE_SERIAL", "").strip()
BRIDGE_PORT: int = int(os.environ.get("LINKBRIDGE_PORT", "8765"))
COMPANION_FORWARD_PORT: int = int(os.environ.get("LINKBRIDGE_COMPANION_FORWARD_PORT", "8766"))
USB_REVERSE_PORT: int = int(os.environ.get("LINKBRIDGE_USB_REVERSE_PORT", "8767"))
DISCOVERY_UDP_PORT: int = int(os.environ.get("LINKBRIDGE_DISCOVERY_PORT", "45678"))
DEFAULT_DOWNLOADS_DIR: Path = Path(
    os.environ.get("LINKBRIDGE_DOWNLOADS_DIR", str(Path.home() / "Downloads"))
).expanduser()
SCREEN_DEFAULT_WIDTH: int = 1080
SCREEN_DEFAULT_HEIGHT: int = 2408


def get_app_base_dir() -> Path:
    """Resolve app base directory safely for both `.venv` dev and frozen `.app` runs."""
    if getattr(sys, "frozen", False):
        exe_resources = Path(sys.executable).resolve().parent.parent / "Resources"
        if exe_resources.is_dir():
            return exe_resources
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass).resolve()
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def get_resources_dir() -> Path:
    """Resolve `Resources/` containing bundled `adb`, `scrcpy`, `scrcpy-server`, and `lib/`."""
    if getattr(sys, "frozen", False):
        exe_resources = Path(sys.executable).resolve().parent.parent / "Resources"
        if (exe_resources / "adb").exists() or (exe_resources / "scrcpy").exists():
            return exe_resources
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            cand = Path(meipass).resolve() / "Resources"
            if cand.is_dir():
                return cand
        return exe_resources
    return Path(__file__).resolve().parent / "Resources"


_BASE_DIR = get_app_base_dir()
_RESOURCES_DIR = get_resources_dir()
_SCREEN_SIZE_CACHE: dict[str, tuple[int, int]] = {}
_SHELL_PROC: subprocess.Popen | None = None
_SHELL_SERIAL: str | None = None
_SHELL_LOCK = threading.Lock()


def _close_persistent_shell() -> None:
    global _SHELL_PROC, _SHELL_SERIAL
    with _SHELL_LOCK:
        proc = _SHELL_PROC
        _SHELL_PROC = None
        _SHELL_SERIAL = None
    if proc is not None and proc.poll() is None:
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        proc.terminate()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            proc.kill()


def _write_persistent_shell(serial: str, cmd_line: str) -> dict | None:
    """Write a command to a persistent `adb -s <serial> shell` stdin pipe."""
    global _SHELL_PROC, _SHELL_SERIAL
    adb_bin = find_binary("adb")
    if not adb_bin:
        return None
    for _ in range(2):
        with _SHELL_LOCK:
            if (
                _SHELL_PROC is None
                or _SHELL_PROC.poll() is not None
                or _SHELL_SERIAL != serial
            ):
                if _SHELL_PROC is not None and _SHELL_PROC.poll() is None:
                    _SHELL_PROC.terminate()
                try:
                    _SHELL_PROC = subprocess.Popen(
                        [adb_bin, "-s", serial, "shell"],
                        shell=False,
                        env=get_adb_env(),
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        text=True,
                        bufsize=1,
                    )
                    _SHELL_SERIAL = serial
                except OSError:
                    _SHELL_PROC = None
                    _SHELL_SERIAL = None
                    return None
            proc = _SHELL_PROC
            if proc is not None and proc.stdin is not None:
                try:
                    proc.stdin.write(f"{cmd_line}\n")
                    proc.stdin.flush()
                    return {"ok": True, "error": None}
                except (BrokenPipeError, OSError):
                    _SHELL_PROC = None
                    _SHELL_SERIAL = None
                    continue
    return None


def get_device_screen_size(serial: str) -> tuple[int, int]:
    """Query `adb -s <serial> shell wm size` and cache per serial."""
    if serial in _SCREEN_SIZE_CACHE:
        return _SCREEN_SIZE_CACHE[serial]
    code, out, _ = _run_adb(["-s", serial, "shell", "wm", "size"], timeout=4.0)
    if code == 0:
        m = re.search(r"Physical size:\s*(\d+)x(\d+)", out)
        if m:
            size = (int(m.group(1)), int(m.group(2)))
            _SCREEN_SIZE_CACHE[serial] = size
            return size
    return (SCREEN_DEFAULT_WIDTH, SCREEN_DEFAULT_HEIGHT)


def find_binary(name: str) -> str | None:
    """Search bundled Resources/, PATH, Homebrew, and Android SDK platform-tools."""
    bundled = _RESOURCES_DIR / name
    if bundled.exists() and os.access(bundled, os.X_OK):
        return str(bundled)

    found = shutil.which(name)
    if found:
        return found

    candidates = [
        Path("/opt/homebrew/bin") / name,
        Path("/usr/local/bin") / name,
        Path.home() / "Library" / "Android" / "sdk" / "platform-tools" / name,
    ]
    for path in candidates:
        if path.exists() and os.access(path, os.X_OK):
            return str(path)
    return None


def get_adb_env() -> dict:
    """Return os.environ.copy() with Homebrew and Android platform-tools prepended to PATH."""
    env = os.environ.copy()
    extra_paths = [
        str(_RESOURCES_DIR),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        str(Path.home() / "Library" / "Android" / "sdk" / "platform-tools"),
    ]
    current_path = env.get("PATH", "")
    env["PATH"] = os.pathsep.join(extra_paths + ([current_path] if current_path else []))
    # Disable background Wi-Fi mDNS auto-connect on every ADB/scrcpy subprocess (do NOT set ADB_MDNS_OPENSCREEN=0).
    env.pop("ADB_MDNS_OPENSCREEN", None)
    env.update(_mdns_adb_env())

    adb_bin = find_binary("adb")
    if adb_bin:
        env["ADB"] = adb_bin
    scrcpy_server = _RESOURCES_DIR / "scrcpy-server"
    if scrcpy_server.exists():
        env["SCRCPY_SERVER_PATH"] = str(scrcpy_server)
    return env


def verify_binaries() -> dict:
    """Verify availability of adb and scrcpy."""
    adb_bin = find_binary("adb")
    scrcpy_bin = find_binary("scrcpy")
    missing = []
    if not adb_bin:
        missing.append("adb")
    if not scrcpy_bin:
        missing.append("scrcpy")
    return {
        "adb": adb_bin,
        "scrcpy": scrcpy_bin,
        "ok": len(missing) == 0,
        "missing": missing,
    }


def _run_adb(args: list[str], timeout: float = 5.0, env_extra: dict | None = None) -> tuple[int, str, str]:
    adb_bin = find_binary("adb")
    if not adb_bin:
        return -1, "", "ADB binary not found"
    env = get_adb_env()
    if env_extra:
        env.update(env_extra)
    try:
        proc = subprocess.run(
            [adb_bin, *args],
            shell=False,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except subprocess.TimeoutExpired:
        return -1, "", f"adb {' '.join(args)} timed out"
    except OSError as exc:
        return -1, "", str(exc)


def list_connected_adb_devices() -> list[dict]:
    """Return all ADB devices reported by `adb devices`."""
    code, out, _ = _run_adb(["devices"], timeout=5.0)
    if code != 0:
        return []
    devices: list[dict] = []
    for line in out.splitlines()[1:]:
        parts = line.strip().split()
        if len(parts) >= 2:
            serial, state = parts[0], parts[1]
            devices.append(
                {
                    "serial": serial,
                    "state": state,
                    "transport": "wifi" if ":" in serial else "usb",
                }
            )
    return devices


def detect_usb_device(serial: str = "") -> dict:
    """Detect a single authorized USB device, failing safely on multiple devices."""
    adb_bin = find_binary("adb")
    if not adb_bin:
        return {"connected": False, "serial": None, "error": "ADB binary not found — install Android platform-tools."}

    target = (serial or TARGET_SERIAL).strip()
    devices = list_connected_adb_devices()
    usb_devices = [d for d in devices if d["transport"] == "usb"]

    if target:
        for d in usb_devices:
            if d["serial"] == target:
                if d["state"] == "device":
                    return {"connected": True, "serial": target, "error": None}
                if d["state"] == "unauthorized":
                    return {"connected": False, "serial": None, "error": "USB debugging unauthorized — tap Allow on your phone."}
                return {"connected": False, "serial": None, "error": f"Device {target} is {d['state']} — reconnect USB cable."}
        return {"connected": False, "serial": None, "error": "No USB device connected"}

    authorized = [d for d in usb_devices if d["state"] == "device"]
    if len(authorized) == 1:
        return {"connected": True, "serial": authorized[0]["serial"], "error": None}
    if len(authorized) > 1:
        return {
            "connected": False,
            "serial": None,
            "devices": authorized,
            "error": "Multiple USB devices connected — unplug extra phones or set LINKBRIDGE_DEVICE_SERIAL.",
        }

    if any(d["state"] == "unauthorized" for d in usb_devices):
        return {"connected": False, "serial": None, "error": "USB debugging unauthorized — tap Allow on your phone."}

    return {"connected": False, "serial": None, "error": "No USB device connected"}


def get_network_diagnostics(mode: str = "wifi") -> dict:
    """Detect active LAN IP/subnet, VPN tunnels, and multi-interface routing risks."""
    ip = get_local_ipv4(mode)
    subnet = ""
    if ip and ip != "127.0.0.1" and len(ip.split(".")) == 4:
        subnet = ".".join(ip.split(".")[:3]) + ".0/24"

    lan_ifaces: list[dict] = []
    vpn_ifaces: list[str] = []
    try:
        proc = subprocess.run(
            ["ifconfig"],
            shell=False,
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        if proc.returncode == 0:
            current_iface = ""
            for line in proc.stdout.splitlines():
                if line and not line[0].isspace():
                    current_iface = line.split(":", 1)[0].strip()
                elif "inet " in line and current_iface:
                    m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", line)
                    if not m:
                        continue
                    addr = m.group(1)
                    if addr.startswith("127."):
                        continue
                    if re.match(r"^(utun|tun|tap|ppp|ipsec)", current_iface):
                        vpn_ifaces.append(f"{current_iface} ({addr})")
                    else:
                        lan_ifaces.append({"name": current_iface, "ip": addr})
    except (subprocess.TimeoutExpired, OSError):
        pass

    warnings: list[str] = []
    if ip == "127.0.0.1":
        warnings.append(f"No LAN IPv4 detected — Wi-Fi pairing on port {BRIDGE_PORT} will be unreachable.")
    if vpn_ifaces:
        warnings.append(f"VPN interface active ({vpn_ifaces[0]}) — it may block port {BRIDGE_PORT} or ADB TCP/IP 5555.")
    if len(lan_ifaces) > 1:
        names = ", ".join(i["name"] for i in lan_ifaces)
        warnings.append(f"Multiple active network interfaces ({names}) — verify Mac and phone share one subnet.")

    return {
        "ip": ip,
        "subnet": subnet,
        "interfaces": lan_ifaces,
        "vpn_detected": bool(vpn_ifaces),
        "vpn_interfaces": vpn_ifaces,
        "multi_interface": len(lan_ifaces) > 1,
        "warnings": warnings,
    }


def run_preflight_checks(mode: str = "wifi", target_serial: str = "") -> dict:
    """Run first-time setup and multi-device pre-flight diagnostics."""
    bins = verify_binaries()
    net = get_network_diagnostics(mode)
    devices = list_connected_adb_devices()
    ready = [d for d in devices if d["state"] == "device"]
    errors: list[str] = []
    warnings: list[str] = list(net["warnings"])

    if not bins["ok"]:
        errors.append(f"Missing required tools ({', '.join(bins['missing'])}) — check Resources/ or Homebrew.")
    if any(d["state"] == "unauthorized" for d in devices):
        errors.append("Unauthorized ADB device detected — unlock your phone and tap Allow USB debugging.")

    multiple = len(ready) > 1 and not (target_serial or TARGET_SERIAL).strip()
    if multiple:
        errors.append("Multiple ADB devices connected — unplug extra devices or set LINKBRIDGE_DEVICE_SERIAL.")

    return {
        "ok": len(errors) == 0,
        "binaries": bins,
        "network": net,
        "devices": devices,
        "multiple_devices": multiple,
        "warnings": warnings,
        "errors": errors,
    }


def _usb_rule_exists(serial: str, kind: str, from_port: int, to_port: int) -> bool:
    """Check `adb -s <serial> reverse|forward --list` for an existing matching rule."""
    code, out, _ = _run_adb(["-s", serial, kind, "--list"], timeout=3.0)
    if code != 0 or not out:
        return False
    expected_from = f"tcp:{int(from_port)}"
    expected_to = f"tcp:{int(to_port)}"
    for line in out.splitlines():
        parts = line.strip().split()
        if len(parts) >= 3 and parts[1] == expected_from and parts[2] == expected_to:
            return True
    return False


def setup_usb_reverse(
    serial: str,
    remote_port: int = USB_REVERSE_PORT,
    local_port: int = BRIDGE_PORT,
) -> dict:
    """
    Reverse-forward phone tcp:<remote_port> (default 8767) -> Mac tcp:<local_port> (8765).
    Uses a dedicated port so Android's PairingServer on :8765 never collides.
    Idempotent: returns ok=True if the exact rule already exists.
    """
    if _usb_rule_exists(serial, "reverse", remote_port, local_port):
        return {
            "ok": True,
            "already_active": True,
            "remote_port": int(remote_port),
            "local_port": int(local_port),
        }

    code, out, err = _run_adb(
        ["-s", serial, "reverse", f"tcp:{int(remote_port)}", f"tcp:{int(local_port)}"],
        timeout=5.0,
    )
    if code != 0:
        msg = err or out or "adb reverse failed"
        lower = msg.lower()
        in_use = "address already in use" in lower or "cannot bind" in lower
        return {
            "ok": False,
            "already_in_use": in_use,
            "remote_port": int(remote_port),
            "local_port": int(local_port),
            "error": msg,
        }
    return {"ok": True, "already_active": False, "remote_port": int(remote_port), "local_port": int(local_port)}


def setup_usb_forward(
    serial: str,
    remote_port: int = BRIDGE_PORT,
    local_port: int = COMPANION_FORWARD_PORT,
) -> dict:
    """Forward Mac tcp:<local_port> (8766) -> phone tcp:<remote_port> (8765). Idempotent."""
    if _usb_rule_exists(serial, "forward", local_port, remote_port):
        return {
            "ok": True,
            "already_active": True,
            "local_port": int(local_port),
            "remote_port": int(remote_port),
        }

    code, out, err = _run_adb(
        ["-s", serial, "forward", f"tcp:{int(local_port)}", f"tcp:{int(remote_port)}"],
        timeout=5.0,
    )
    if code != 0:
        msg = err or out or "adb forward failed"
        lower = msg.lower()
        in_use = "address already in use" in lower or "cannot bind" in lower
        return {
            "ok": False,
            "already_in_use": in_use,
            "local_port": int(local_port),
            "remote_port": int(remote_port),
            "error": msg,
        }
    return {"ok": True, "already_active": False, "local_port": int(local_port), "remote_port": int(remote_port)}


def get_device_model(serial: str) -> str:
    """Fetch human-readable model name from Android device over ADB."""
    for prop in ("ro.product.marketname", "ro.product.model"):
        code, out, _ = _run_adb(["-s", serial, "shell", "getprop", prop], timeout=3.0)
        if code == 0 and out.strip():
            return out.strip()
    return "Android Phone"


_WIRELESS_ADB_GATE = None
_MANUAL_PAIRING_GATE = None


def set_wireless_adb_gate(gate_fn) -> None:
    """Register a central predicate controlling whether wireless ADB subprocesses may run."""
    global _WIRELESS_ADB_GATE
    _WIRELESS_ADB_GATE = gate_fn


def set_manual_pairing_gate(gate_fn) -> None:
    """Register a strict predicate requiring manual QR or 6-digit pairing before any `adb connect`."""
    global _MANUAL_PAIRING_GATE
    _MANUAL_PAIRING_GATE = gate_fn


def _wireless_adb_allowed() -> bool:
    if _WIRELESS_ADB_GATE is None:
        return True
    try:
        return bool(_WIRELESS_ADB_GATE())
    except Exception:
        return False


def is_manual_pairing_completed() -> bool:
    if _MANUAL_PAIRING_GATE is None:
        return False
    try:
        return bool(_MANUAL_PAIRING_GATE())
    except Exception:
        return False


def _mdns_adb_env() -> dict[str, str]:
    """
    Shared ADB environment override: disable unsolicited Wi-Fi auto-connects
    (ADB_MDNS_AUTO_CONNECT=0) while leaving ADB_MDNS_OPENSCREEN unset so ADB uses
    its default OpenScreen backend cleanly on macOS.
    """
    return {"ADB_MDNS_AUTO_CONNECT": "0"}


def warmup_adb_mdns_server(restart: bool = False) -> dict:
    """
    Start (or cleanly restart) the ADB daemon with macOS Bonjour mDNS enabled.
    Call ONLY after passing the Screen 1 6-digit PIN wall in Wi-Fi mode.
    """
    if not _wireless_adb_allowed():
        return {"ok": False, "blocked": True, "error": "Wireless ADB blocked on Screen 1."}
    env_extra = _mdns_adb_env()
    if restart:
        _run_adb(["kill-server"], timeout=4.0, env_extra=env_extra)
        time.sleep(0.25)
    code, out, err = _run_adb(["start-server"], timeout=6.0, env_extra=env_extra)
    return {"ok": code == 0, "out": out, "error": err if code != 0 else None}


def kill_adb_server() -> dict:
    """Stop the ADB server cleanly so it cannot auto-reconnect wirelessly in the background."""
    code, out, err = _run_adb(["kill-server"], timeout=4.0, env_extra=_mdns_adb_env())
    return {"ok": code == 0, "out": out, "error": err if code != 0 else None}


def _run_streaming_lines(
    cmd: list[str],
    timeout: float,
    stop_on=None,
    cancel_event: threading.Event | None = None,
    match_grace: float = 0.0,
) -> list[str]:
    """Run a short-lived CLI (like macOS dns-sd) and collect flushed stdout lines."""
    lines: list[str] = []
    if cancel_event is not None and cancel_event.is_set():
        return lines
    stop_event = threading.Event()
    matched_at: list[float] = []
    try:
        proc = subprocess.Popen(
            cmd,
            shell=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
    except OSError:
        return lines

    def _reader() -> None:
        if not proc.stdout:
            return
        try:
            for raw in proc.stdout:
                if cancel_event is not None and cancel_event.is_set():
                    stop_event.set()
                    break
                line = raw.strip()
                if line:
                    lines.append(line)
                    if stop_on is not None and stop_on(line):
                        if match_grace > 0.0:
                            if not matched_at:
                                matched_at.append(time.monotonic())
                        else:
                            stop_event.set()
                            break
        except Exception:
            pass

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    deadline = time.monotonic() + max(0.2, timeout)
    while not stop_event.is_set():
        if cancel_event is not None and cancel_event.is_set():
            break
        now = time.monotonic()
        effective_deadline = (
            min(deadline, matched_at[0] + match_grace) if matched_at else deadline
        )
        remaining = effective_deadline - now
        if remaining <= 0:
            break
        stop_event.wait(timeout=min(0.03, remaining))
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=0.35)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                pass
    t.join(timeout=0.15)
    return lines


def _resolve_mdns_ipv4(
    host: str,
    dns_sd_bin: str,
    timeout: float = 0.45,
    cancel_event: threading.Event | None = None,
) -> str:
    if cancel_event is not None and cancel_event.is_set():
        return ""
    clean_host = (host or "").strip().rstrip(".")
    if not clean_host:
        return ""
    if re.match(r"^\d+\.\d+\.\d+\.\d+$", clean_host):
        return clean_host
    # Prefer bounded `dns-sd -G v4` before `socket.getaddrinfo` so `.local.` lookups never stall.
    if dns_sd_bin and not (cancel_event is not None and cancel_event.is_set()):
        g_lines = _run_streaming_lines(
            [dns_sd_bin, "-G", "v4", f"{clean_host}."],
            timeout=timeout,
            stop_on=lambda ln: bool(re.search(r"\bAdd\b.*\b(\d+\.\d+\.\d+\.\d+)\b", ln)),
            cancel_event=cancel_event,
        )
        for ln in g_lines:
            if " Add " not in f" {ln} ":
                continue
            m = re.search(r"\b(\d+\.\d+\.\d+\.\d+)\b", ln)
            if m and not m.group(1).startswith("127."):
                return m.group(1)
    if cancel_event is not None and cancel_event.is_set():
        return ""
    resolved: list[str] = []

    def _gai() -> None:
        try:
            infos = socket.getaddrinfo(f"{clean_host}.", None, socket.AF_INET, socket.SOCK_STREAM)
            for info in infos:
                ip = str(info[4][0])
                if re.match(r"^\d+\.\d+\.\d+\.\d+$", ip) and not ip.startswith("127."):
                    resolved.append(ip)
                    break
        except OSError:
            pass

    t = threading.Thread(target=_gai, daemon=True)
    t.start()
    t.join(timeout=0.35)
    return resolved[0] if resolved else ""


def _dns_sd_browse_targets(
    service_type: str,
    timeout: float = 0.9,
    cancel_event: threading.Event | None = None,
    prefer_service_name: str = "",
) -> list[dict]:
    """
    Browse macOS Bonjour directly via `/usr/bin/dns-sd` (zero extra deps) to catch
    `_adb-tls-pairing._tcp` / `_adb-tls-connect._tcp` immediately even when
    `adb mdns services` lags on macOS.
    """
    if cancel_event is not None and cancel_event.is_set():
        return []
    dns_sd_bin = shutil.which("dns-sd") or ("/usr/bin/dns-sd" if Path("/usr/bin/dns-sd").exists() else "")
    if not dns_sd_bin:
        return []

    svc = service_type.strip().rstrip(".")
    browse_timeout = max(0.35, min(1.0, timeout * 0.65))
    exact_hit = threading.Event()

    def _browse_stop(ln: str) -> bool:
        if " Add " not in f" {ln} ":
            return False
        if prefer_service_name and prefer_service_name in ln:
            exact_hit.set()
            return True
        return True

    b_lines = _run_streaming_lines(
        [dns_sd_bin, "-B", svc, "local."],
        timeout=browse_timeout,
        stop_on=_browse_stop,
        cancel_event=cancel_event,
        match_grace=0.15 if prefer_service_name else 0.12,
    )
    if exact_hit.is_set():
        pass
    instances: list[str] = []
    seen_inst: set[str] = set()
    for ln in b_lines:
        cols = re.split(r"\s+", ln, maxsplit=6)
        if len(cols) < 7 or cols[1] != "Add":
            continue
        inst = cols[6].strip()
        if inst and inst not in seen_inst:
            seen_inst.add(inst)
            if prefer_service_name and prefer_service_name in inst:
                instances.insert(0, inst)
            else:
                instances.append(inst)

    results: list[dict] = []
    seen_ep: set[str] = set()
    for inst in instances[:4]:
        if cancel_event is not None and cancel_event.is_set():
            break
        l_lines = _run_streaming_lines(
            [dns_sd_bin, "-L", inst, svc, "local."],
            timeout=max(0.3, min(0.55, timeout * 0.5)),
            stop_on=lambda ln: "can be reached at" in ln,
            cancel_event=cancel_event,
        )
        host = ""
        port = ""
        for ln in l_lines:
            m = re.search(r"can be reached at\s+([^\s:]+):(\d+)", ln)
            if m:
                host, port = m.group(1), m.group(2)
                break
        if not host or not port:
            continue
        ip = _resolve_mdns_ipv4(host, dns_sd_bin, timeout=0.45, cancel_event=cancel_event)
        if not ip:
            continue
        ep = f"{ip}:{port}"
        if ep in seen_ep:
            continue
        seen_ep.add(ep)
        results.append(
            {
                "service_name": inst,
                "service_type": svc,
                "ip": ip,
                "port": port,
                "endpoint": ep,
            }
        )
        if prefer_service_name and prefer_service_name in inst:
            break
    return results


def discover_mdns_wireless_adb(
    peer_ip: str = "",
    timeout: float = 2.0,
    include_bonjour: bool = True,
    cancel_event: threading.Event | None = None,
    strict_peer_ip: bool = False,
    service_types: tuple[str, ...] | None = None,
    prefer_service_name: str = "",
    use_adb_fallback: bool = True,
) -> dict:
    """
    Read-only discovery of Android Wireless Debugging mDNS services.
    Prefers native macOS `/usr/bin/dns-sd` first and returns immediately on match
    so polling never blocks behind `adb start-server` / `adb mdns services`.
    Falls back to `adb mdns services` (with ADB_MDNS_AUTO_CONNECT=0,
    ADB_MDNS_OPENSCREEN unset) only if Bonjour returns no matching target.
    """
    if not _wireless_adb_allowed():
        return {
            "ok": False,
            "blocked": True,
            "connect_targets": [],
            "pairing_targets": [],
            "suggested_ip": peer_ip or "",
            "suggested_connect_port": "",
            "suggested_pair_port": "",
            "error": "Wireless ADB blocked on Screen 1.",
        }
    if cancel_event is not None and cancel_event.is_set():
        return {
            "ok": False,
            "connect_targets": [],
            "pairing_targets": [],
            "suggested_ip": peer_ip or "",
            "suggested_connect_port": "",
            "suggested_pair_port": "",
            "error": "cancelled",
        }

    want_services = service_types or ("_adb-tls-pairing._tcp", "_adb-tls-connect._tcp")
    want_pair = any("_adb-tls-pairing._tcp" in s for s in want_services)
    want_conn = any("_adb-tls-connect._tcp" in s for s in want_services)

    def _pick(items: list[dict]) -> dict | None:
        if prefer_service_name:
            for it in items:
                if prefer_service_name in str(it.get("service_name", "")):
                    return it
        if peer_ip:
            for it in items:
                if it["ip"] == peer_ip:
                    return it
            if strict_peer_ip:
                return None
        return items[0] if items else None

    connect_targets: list[dict] = []
    pairing_targets: list[dict] = []
    bonjour_pair: list[dict] = []
    bonjour_conn: list[dict] = []
    bonjour_threads: list[threading.Thread] = []

    if include_bonjour:
        b_timeout = max(0.5, min(1.0, timeout))
        if want_pair:
            def _b_pair() -> None:
                bonjour_pair.extend(
                    _dns_sd_browse_targets(
                        "_adb-tls-pairing._tcp",
                        timeout=b_timeout,
                        cancel_event=cancel_event,
                        prefer_service_name=prefer_service_name,
                    )
                )

            t1 = threading.Thread(target=_b_pair, daemon=True)
            t1.start()
            bonjour_threads.append(t1)
        if want_conn:
            def _b_conn() -> None:
                bonjour_conn.extend(
                    _dns_sd_browse_targets(
                        "_adb-tls-connect._tcp",
                        timeout=b_timeout,
                        cancel_event=cancel_event,
                    )
                )

            t2 = threading.Thread(target=_b_conn, daemon=True)
            t2.start()
            bonjour_threads.append(t2)

        for t in bonjour_threads:
            t.join(timeout=max(0.5, min(1.2, timeout + 0.25)))

        if cancel_event is not None and cancel_event.is_set():
            return {
                "ok": False,
                "connect_targets": [],
                "pairing_targets": [],
                "suggested_ip": peer_ip or "",
                "suggested_connect_port": "",
                "suggested_pair_port": "",
                "error": "cancelled",
            }

        pairing_targets.extend(bonjour_pair)
        connect_targets.extend(bonjour_conn)
        c_pick = _pick(connect_targets) if want_conn else None
        p_pick = _pick(pairing_targets) if want_pair else None
        # Fast path: Bonjour matched — skip `adb start-server` / `adb mdns services` completely!
        if (want_pair and p_pick) or (want_conn and c_pick):
            suggested_ip = (
                (c_pick["ip"] if c_pick else "")
                or (p_pick["ip"] if p_pick else "")
                or (peer_ip or "")
            )
            return {
                "ok": True,
                "connect_targets": connect_targets,
                "pairing_targets": pairing_targets,
                "suggested_ip": suggested_ip,
                "suggested_connect_port": c_pick["port"] if c_pick else "",
                "suggested_pair_port": p_pick["port"] if p_pick else "",
                "error": None,
            }

    code = 0
    out = ""
    err = ""
    if use_adb_fallback and not (cancel_event is not None and cancel_event.is_set()):
        env_extra = _mdns_adb_env()
        adb_timeout = max(0.6, min(1.5, timeout))
        code, out, err = _run_adb(["mdns", "services"], timeout=adb_timeout, env_extra=env_extra)
        if code != 0 and any(
            tok in f"{out} {err}".lower()
            for tok in ("daemon not running", "cannot connect to daemon")
        ):
            _run_adb(["start-server"], timeout=min(2.5, max(1.0, adb_timeout)), env_extra=env_extra)
            code, out, err = _run_adb(["mdns", "services"], timeout=adb_timeout, env_extra=env_extra)

    adb_conn: list[dict] = []
    adb_pair: list[dict] = []
    if code == 0 and out:
        for line in out.splitlines():
            raw = line.strip()
            if not raw or raw.lower().startswith("list of discovered"):
                continue
            parts = re.split(r"\s+", raw)
            if len(parts) < 3:
                continue
            service_name, service_type, endpoint = parts[0], parts[1], parts[2]
            m = re.match(r"^(\d+\.\d+\.\d+\.\d+):(\d+)$", endpoint)
            if not m:
                continue
            ip, port = m.group(1), m.group(2)
            entry = {
                "service_name": service_name,
                "service_type": service_type,
                "ip": ip,
                "port": port,
                "endpoint": endpoint,
            }
            if want_conn and "_adb-tls-connect._tcp" in service_type:
                adb_conn.append(entry)
            elif want_pair and "_adb-tls-pairing._tcp" in service_type:
                adb_pair.append(entry)

    def _merge(dst: list[dict], extra: list[dict]) -> None:
        by_ep = {item["endpoint"]: item for item in dst}
        for item in extra:
            ep = item["endpoint"]
            if ep not in by_ep:
                dst.append(item)
                by_ep[ep] = item
            elif "LinkBridge-" in str(item.get("service_name", "")) and "LinkBridge-" not in str(
                by_ep[ep].get("service_name", "")
            ):
                by_ep[ep]["service_name"] = item["service_name"]

    _merge(pairing_targets, adb_pair)
    _merge(connect_targets, adb_conn)

    if code != 0 and not connect_targets and not pairing_targets:
        return {
            "ok": False,
            "connect_targets": [],
            "pairing_targets": [],
            "suggested_ip": peer_ip or "",
            "suggested_connect_port": "",
            "suggested_pair_port": "",
            "error": err or out or "mDNS discovery unavailable on this machine",
        }

    c_pick = _pick(connect_targets) if want_conn else None
    p_pick = _pick(pairing_targets) if want_pair else None
    suggested_ip = (
        (c_pick["ip"] if c_pick else "")
        or (p_pick["ip"] if p_pick else "")
        or (peer_ip or "")
    )
    return {
        "ok": True,
        "connect_targets": connect_targets,
        "pairing_targets": pairing_targets,
        "suggested_ip": suggested_ip,
        "suggested_connect_port": c_pick["port"] if c_pick else "",
        "suggested_pair_port": p_pick["port"] if p_pick else "",
        "error": None,
    }


def pair_wireless_adb(
    ip: str,
    pair_port: int | str,
    code: str,
    is_qr_password: bool = False,
) -> dict:
    """Pair with Android Wireless Debugging using IP, pairing port, and 6-digit code or QR password."""
    if not _wireless_adb_allowed():
        return {"ok": False, "blocked": True, "error": "Wireless ADB blocked on Screen 1."}
    clean_ip = (ip or "").strip()
    port_str = str(pair_port or "").strip()

    if not re.match(r"^\d+\.\d+\.\d+\.\d+$", clean_ip):
        return {"ok": False, "error": "Enter a valid phone IP address."}
    if not port_str.isdigit() or not (1 <= int(port_str) <= 65535):
        return {"ok": False, "error": "Enter a valid Pairing Port (1–65535)."}

    if is_qr_password:
        clean_code = str(code or "").strip("\r\n")
        if not (1 <= len(clean_code) <= 64) or re.search(r"[\s;]", clean_code):
            return {"ok": False, "error": "Invalid QR pairing password."}
    else:
        clean_code = re.sub(r"[\s-]+", "", str(code or ""))
        if not re.match(r"^\d{6}$", clean_code):
            return {"ok": False, "error": "Enter the 6-digit pairing code shown on your phone."}

    target = f"{clean_ip}:{int(port_str)}"
    adb_env = _mdns_adb_env()

    # Ensure ADB daemon is running before `adb pair` (since terminate_session runs `adb kill-server`).
    s_rc, s_out, s_err = _run_adb(["start-server"], timeout=6.0, env_extra=adb_env)
    s_combined = f"{s_out} {s_err}".lower()
    if s_rc != 0 or "daemon started" in s_combined or "starting now" in s_combined:
        time.sleep(0.5)

    rc, out, err = _run_adb(["pair", target, clean_code], timeout=12.0, env_extra=adb_env)
    mode_tag = "QR" if is_qr_password else "PIN"
    print(f"[ADB-PAIR:{mode_tag}] target={target} rc={rc} out={out!r} err={err!r}")
    combined = f"{out} {err}".strip()
    lower = combined.lower()

    # Retry once with full `adb kill-server` -> `adb start-server` recovery if protocol fault hits.
    if rc != 0 and ("protocol fault" in lower or "cannot connect to daemon" in lower):
        print(f"[ADB-PAIR:{mode_tag}] protocol fault detected — running kill-server && start-server recovery before retry")
        _run_adb(["kill-server"], timeout=4.0, env_extra=adb_env)
        time.sleep(0.3)
        _run_adb(["start-server"], timeout=6.0, env_extra=adb_env)
        time.sleep(0.5)
        rc, out, err = _run_adb(["pair", target, clean_code], timeout=12.0, env_extra=adb_env)
        print(f"[ADB-PAIR:{mode_tag}] retry target={target} rc={rc} out={out!r} err={err!r}")
        combined = f"{out} {err}".strip()
        lower = combined.lower()

    if rc == 0 and "successfully paired" in lower:
        return {"ok": True, "target": target, "message": out or f"Paired with {target}"}
    if "wrong" in lower or "failed" in lower or rc != 0:
        return {
            "ok": False,
            "target": target,
            "error": err or out or f"Could not pair with {target}. Check the pairing port and {'QR code' if is_qr_password else '6-digit code'}.",
        }
    return {"ok": True, "target": target, "message": combined or f"Paired with {target}"}


def connect_wireless_adb(ip: str, debug_port: int | str) -> dict:
    """Connect ADB TCP/IP to `<ip>:<debug_port>` and verify it appears as `device`."""
    if not _wireless_adb_allowed():
        return {"ok": False, "blocked": True, "error": "Wireless ADB blocked on Screen 1."}
    if not is_manual_pairing_completed():
        return {
            "ok": False,
            "blocked": True,
            "error": "Manual QR scan or 6-digit pairing code must succeed in this session before adb connect.",
        }
    clean_ip = (ip or "").strip()
    port_str = str(debug_port or "").strip()
    if not re.match(r"^\d+\.\d+\.\d+\.\d+$", clean_ip):
        return {"ok": False, "error": "Enter a valid phone IP address."}
    if not port_str.isdigit() or not (1 <= int(port_str) <= 65535):
        return {"ok": False, "error": "Enter a valid Wireless Debugging connect port (1–65535)."}

    target = f"{clean_ip}:{int(port_str)}"
    rc, out, err = _run_adb(["connect", target], timeout=8.0, env_extra=_mdns_adb_env())
    combined = f"{out} {err}".lower()
    if rc != 0 or "unable to connect" in combined or "cannot connect" in combined or "failed" in combined:
        refused = "connection refused" in combined or "refused" in combined
        return {
            "ok": False,
            "connection_refused": refused,
            "error": err or out or f"Could not connect ADB to {target}.",
        }

    for d in list_connected_adb_devices():
        if d["serial"] == target and d["state"] == "device":
            return {"ok": True, "serial": target, "message": f"Connected ADB to {target}"}

    return {"ok": False, "connection_refused": False, "error": f"{target} did not become ready. Verify Wireless Debugging is ON."}


def disconnect_wireless_adb(serial: str) -> dict:
    """Disconnect a TCP/IP wireless ADB endpoint (safe no-op for USB serials)."""
    target = (serial or "").strip()
    if not target or ":" not in target:
        return {"ok": True}
    rc, out, err = _run_adb(["disconnect", target], timeout=4.0, env_extra=_mdns_adb_env())
    return {"ok": rc == 0, "error": (err or out) if rc != 0 else None}


def check_wifi_adb_ready(peer_ip: str = "", allow_mdns_probe: bool = True) -> dict:
    """
    Check whether Android Wireless Debugging is paired/connected over ADB TCP/IP.
    Never modifies ADB state; read-only check.
    When `allow_mdns_probe=False`, performs only the fast `adb devices` check so
    UI/QR polling threads never stall on nested mDNS or port-5555 probes.
    """
    if not _wireless_adb_allowed():
        return {
            "ready": False,
            "paired": False,
            "serial": None,
            "port_5555_open": False,
            "blocked": True,
            "hint": "Pair Wireless ADB to mirror over Wi-Fi.",
        }
    devices = list_connected_adb_devices()
    ready_wifi = [d for d in devices if d["state"] == "device" and d["transport"] == "wifi"]

    matched_serial = None
    if peer_ip:
        for d in ready_wifi:
            if d["serial"].startswith(f"{peer_ip}:"):
                matched_serial = d["serial"]
                break
    elif len(ready_wifi) == 1:
        matched_serial = ready_wifi[0]["serial"]

    if matched_serial:
        return {
            "ready": True,
            "paired": True,
            "serial": matched_serial,
            "port_5555_open": matched_serial.endswith(":5555"),
            "hint": "",
        }

    if not allow_mdns_probe:
        return {
            "ready": False,
            "paired": False,
            "serial": None,
            "port_5555_open": False,
            "hint": "Pair Wireless ADB to mirror over Wi-Fi.",
        }

    # Check Bonjour/mDNS strictly for `_adb-tls-connect._tcp` with tight timeout.
    mdns = discover_mdns_wireless_adb(
        peer_ip,
        timeout=1.2,
        include_bonjour=True,
        service_types=("_adb-tls-connect._tcp",),
        strict_peer_ip=bool(peer_ip),
    )
    mdns_connect_found = bool(
        peer_ip and any(t["ip"] == peer_ip for t in mdns.get("connect_targets", []))
    ) or (not peer_ip and bool(mdns.get("connect_targets")))

    port_5555_open = False
    if peer_ip and peer_ip != "127.0.0.1":
        try:
            with socket.create_connection((peer_ip, 5555), timeout=0.4):
                port_5555_open = True
        except OSError:
            port_5555_open = False

    if port_5555_open or mdns_connect_found:
        return {
            "ready": False,
            "paired": True,
            "serial": None,
            "port_5555_open": port_5555_open,
            "hint": "Wireless Debugging detected — pair or connect Wireless ADB to mirror over Wi-Fi.",
        }

    return {
        "ready": False,
        "paired": False,
        "serial": None,
        "port_5555_open": False,
        "hint": "Pair Wireless ADB to mirror over Wi-Fi.",
    }


def get_broadcast_addresses() -> list[str]:
    """Return local subnet directed broadcast addresses plus 255.255.255.255."""
    addrs: list[str] = []
    try:
        proc = subprocess.run(
            ["ifconfig"],
            shell=False,
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        if proc.returncode == 0:
            current_iface = ""
            for line in proc.stdout.splitlines():
                if line and not line[0].isspace():
                    current_iface = line.split(":", 1)[0].strip()
                elif "broadcast " in line and current_iface:
                    if re.match(r"^(lo|utun|tun|tap|ppp|ipsec)", current_iface):
                        continue
                    m = re.search(r"broadcast\s+(\d+\.\d+\.\d+\.\d+)", line)
                    if m:
                        b = m.group(1)
                        if b not in addrs:
                            addrs.append(b)
    except (subprocess.TimeoutExpired, OSError):
        pass

    if "255.255.255.255" not in addrs:
        addrs.append("255.255.255.255")
    return addrs


def _get_default_route_interface() -> str:
    """Return the active macOS default-route interface name (e.g. 'en0'), or ''."""
    try:
        proc = subprocess.run(
            ["route", "-n", "get", "default"],
            shell=False,
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        if proc.returncode == 0:
            m = re.search(r"^\s*interface:\s*(\S+)", proc.stdout, re.MULTILINE)
            if m:
                return m.group(1).strip()
    except (subprocess.TimeoutExpired, OSError):
        pass
    return ""


def get_local_ipv4(mode: str = "wifi") -> str:
    """
    Dynamically detect the active local RFC-1918 IPv4 address from live OS
    interfaces with zero hardcoded IP prefixes or external target addresses.
    """
    ifaces: list[tuple[str, str]] = []
    try:
        proc = subprocess.run(
            ["ifconfig"],
            shell=False,
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        if proc.returncode == 0:
            current_iface = ""
            for line in proc.stdout.splitlines():
                if line and not line[0].isspace():
                    current_iface = line.split(":", 1)[0].strip()
                elif "inet " in line and current_iface:
                    if re.match(r"^(lo|utun|tun|tap|ppp|ipsec)", current_iface):
                        continue
                    m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", line)
                    if not m:
                        continue
                    ip = m.group(1)
                    try:
                        addr = ipaddress.ip_address(ip)
                    except ValueError:
                        continue
                    if addr.is_private and not addr.is_loopback and not addr.is_link_local:
                        ifaces.append((current_iface, ip))
    except (subprocess.TimeoutExpired, OSError):
        pass

    default_iface = _get_default_route_interface()
    if default_iface:
        for iface, ip in ifaces:
            if iface == default_iface:
                return ip

    if ifaces:
        return ifaces[0][1]

    try:
        ip = socket.gethostbyname(socket.gethostname())
        addr = ipaddress.ip_address(ip)
        if addr.is_private and not addr.is_loopback and not addr.is_link_local:
            return ip
    except OSError:
        pass

    return "127.0.0.1"


def get_device_screen_state(serial: str) -> dict:
    """Query dumpsys power and dumpsys window policy to determine awake/locked state."""
    p_code, p_out, _ = _run_adb(["-s", serial, "shell", "dumpsys", "power"], timeout=4.0)
    w_code, w_out, _ = _run_adb(["-s", serial, "shell", "dumpsys", "window", "policy"], timeout=4.0)

    awake = True
    if p_code == 0:
        if "mWakefulness=Asleep" in p_out or "mWakefulness=Dozing" in p_out:
            awake = False

    locked = False
    if w_code == 0:
        if (
            "mDreamingLockscreen=true" in w_out
            or "isKeyguardLocked=true" in w_out
            or "mShowingLockscreen=true" in w_out
            or "showing=true" in w_out
        ):
            locked = True

    reason = (
        "Lockscreen hides scrcpy frames until unlocked on your Android phone."
        if locked
        else ""
    )
    return {"awake": awake, "locked": locked, "reason": reason}


def wake_device_screen(serial: str) -> dict:
    code, _, err = _run_adb(["-s", serial, "shell", "input", "keyevent", "224"], timeout=4.0)
    return {"ok": code == 0, "error": err if code != 0 else None}


def sleep_device_screen(serial: str) -> dict:
    code, _, err = _run_adb(["-s", serial, "shell", "input", "keyevent", "223"], timeout=4.0)
    return {"ok": code == 0, "error": err if code != 0 else None}


def send_back(serial: str) -> dict:
    code, _, err = _run_adb(["-s", serial, "shell", "input", "keyevent", "4"], timeout=4.0)
    return {"ok": code == 0, "error": err if code != 0 else None}


def send_home(serial: str) -> dict:
    code, _, err = _run_adb(["-s", serial, "shell", "input", "keyevent", "3"], timeout=4.0)
    return {"ok": code == 0, "error": err if code != 0 else None}


def send_recents(serial: str) -> dict:
    code, _, err = _run_adb(["-s", serial, "shell", "input", "keyevent", "187"], timeout=4.0)
    return {"ok": code == 0, "error": err if code != 0 else None}


def expand_notifications(serial: str) -> dict:
    code, _, err = _run_adb(
        ["-s", serial, "shell", "cmd", "statusbar", "expand-notifications"], timeout=4.0
    )
    return {"ok": code == 0, "error": err if code != 0 else None}


def end_call(serial: str) -> dict:
    """Safe ADB fallback to decline/end a ringing call (`KEYCODE_ENDCALL = 6`)."""
    if not serial:
        return {"ok": False, "error": "No device serial"}
    code, _, err = _run_adb(["-s", serial, "shell", "input", "keyevent", "6"], timeout=3.0)
    return {"ok": code == 0, "error": err if code != 0 else None}


def bring_companion_to_foreground(serial: str) -> dict:
    """
    Bring com.macbridge.companion back to the foreground dashboard in a
    brand-agnostic way across Android 11+ OEMs.
    """
    if not serial:
        return {"ok": False, "error": "No device serial"}
    code, out, err = _run_adb(
        [
            "-s",
            serial,
            "shell",
            "am",
            "start",
            "-W",
            "-a",
            "android.intent.action.MAIN",
            "-c",
            "android.intent.category.LAUNCHER",
            "-n",
            "com.macbridge.companion/.MainActivity",
            "--activity-reorder-to-front",
            "--ez",
            "adb_connected",
            "true",
        ],
        timeout=6.0,
    )
    return {"ok": code == 0, "error": (err or out) if code != 0 else None}


def tap_at(serial: str, x: int, y: int) -> dict:
    cx = max(0, min(SCREEN_DEFAULT_WIDTH, int(x)))
    cy = max(0, min(SCREEN_DEFAULT_HEIGHT, int(y)))
    code, _, err = _run_adb(
        ["-s", serial, "shell", "input", "tap", str(cx), str(cy)], timeout=4.0
    )
    return {"ok": code == 0, "x": cx, "y": cy, "error": err if code != 0 else None}


def run_shell_line(serial: str, cmd_line: str) -> dict:
    """Execute a shell command line via the persistent ADB shell pipe (with fallback)."""
    res = _write_persistent_shell(serial, cmd_line)
    if res is not None:
        return res
    code, _, err = _run_adb(["-s", serial, "shell", *cmd_line.split()], timeout=4.0)
    return {"ok": code == 0, "error": err if code != 0 else None}


def swipe_gesture(
    serial: str, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 130
) -> dict:
    cmd_line = f"input swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {int(duration_ms)}"
    res = _write_persistent_shell(serial, cmd_line)
    if res is not None:
        return res
    code, _, err = _run_adb(
        [
            "-s",
            serial,
            "shell",
            "input",
            "swipe",
            str(int(x1)),
            str(int(y1)),
            str(int(x2)),
            str(int(y2)),
            str(int(duration_ms)),
        ],
        timeout=4.0,
    )
    return {"ok": code == 0, "error": err if code != 0 else None}


def two_finger_horizontal_swipe_to_tap(
    serial: str,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    screen_width: int = SCREEN_DEFAULT_WIDTH,
    screen_height: int = SCREEN_DEFAULT_HEIGHT,
) -> dict:
    """Convert a horizontal 2-finger swipe into a single midpoint tap."""
    if abs(x2 - x1) > abs(y2 - y1) and abs(x2 - x1) >= 40:
        tap_x = max(0, min(screen_width, (x1 + x2) // 2))
        tap_y = max(0, min(screen_height, (y1 + y2) // 2))
        res = tap_at(serial, tap_x, tap_y)
        return {"ok": res["ok"], "mapped": True, "x": tap_x, "y": tap_y}
    return {"ok": False, "mapped": False}


def disconnect_all_wireless_adb() -> None:
    """Disconnect every wireless TCP/IP ADB target using ADB_MDNS_AUTO_CONNECT=0."""
    try:
        for dev in list_connected_adb_devices():
            dev_serial = str(dev.get("serial") or "")
            if dev.get("transport") == "wifi" or ":" in dev_serial:
                disconnect_wireless_adb(dev_serial)
        _run_adb(["disconnect"], timeout=4.0, env_extra=_mdns_adb_env())
    except Exception:
        pass


def disconnect_and_cleanup(
    serial: str | None = None,
    port: int = BRIDGE_PORT,
    kill_server: bool = False,
) -> None:
    """
    Zero-trace teardown: close persistent shell, disconnect every wireless ADB
    target (with ADB_MDNS_AUTO_CONNECT=0), clear cached display sizes, remove
    reverse/forward port mappings, and optionally run `adb kill-server`.
    """
    _close_persistent_shell()
    _SCREEN_SIZE_CACHE.clear()
    if kill_server:
        _run_adb(["disconnect"], timeout=4.0, env_extra=_mdns_adb_env())
        kill_adb_server()
        return
    disconnect_all_wireless_adb()
    try:
        is_usb = bool(serial) and ":" not in str(serial)
        target = ["-s", serial] if is_usb else []
        if is_usb or not serial:
            _run_adb([*target, "reverse", "--remove", f"tcp:{USB_REVERSE_PORT}"], timeout=3.0)
            _run_adb([*target, "reverse", "--remove", f"tcp:{port}"], timeout=3.0)
            _run_adb([*target, "forward", "--remove", f"tcp:{COMPANION_FORWARD_PORT}"], timeout=3.0)
            _run_adb([*target, "forward", "--remove", f"tcp:{port}"], timeout=3.0)
    except Exception:
        pass
