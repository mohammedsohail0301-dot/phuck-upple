"""
Scrcpy lifecycle and app-launching manager for mac-bridge (LinkBridge).
"""

import subprocess
import threading
import time

from config import (
    TARGET_SERIAL,
    detect_usb_device,
    find_binary,
    get_adb_env,
    is_manual_pairing_completed,
)


def is_wifi_serial(serial: str) -> bool:
    """Return True when the ADB serial targets a TCP/IP endpoint."""
    return bool(serial) and ":" in serial


class ScrcpyManager:
    """Manages a single scrcpy mirroring subprocess with safe audio & video flags."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._audio_proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._last_args: list[str] = []
        self._manual_stop = False
        self._last_exit_code: int | None = None
        self._last_exit_error: str = ""

    def build_command(
        self,
        serial: str,
        media_output: str = "phone",
        active_call: bool = False,
        smooth_media: bool = True,
        audio_codec: str = "opus",
        turn_screen_off: bool = False,
    ) -> list[str]:
        scrcpy_bin = find_binary("scrcpy") or "scrcpy"
        args = [
            scrcpy_bin,
            "-s",
            serial,
            "--window-title=LinkBridge Mirror",
            "--stay-awake",
            "--no-audio",
        ]
        if turn_screen_off:
            args.append("--turn-screen-off")
        if is_wifi_serial(serial):
            # Latency-safe defaults for Wi-Fi TCP/IP mirroring
            args.extend(
                [
                    "--video-codec=h264",
                    "--max-size=1024",
                    "--video-bit-rate=4M",
                    "--max-fps=30",
                    "--video-buffer=24",
                ]
            )
        elif smooth_media:
            args.extend(["--video-codec=h264", "--max-size=1280", "--video-buffer=16"])
        return args

    def connect_wifi_tcpip(
        self,
        phone_ip: str,
        usb_serial: str | None = None,
        port: int = 5555,
    ) -> dict:
        """Switch ADB to TCP/IP (port 5555) and connect to the paired phone IP."""
        ip = (phone_ip or "").strip()
        if ":" in ip:
            ip, _, port_str = ip.partition(":")
            if port_str.isdigit():
                port = int(port_str)
        if not ip or ip == "127.0.0.1":
            return {"ok": False, "error": "No valid Wi-Fi phone IP available"}

        adb_bin = find_binary("adb")
        if not adb_bin:
            return {"ok": False, "error": "ADB binary not found"}

        if not is_manual_pairing_completed():
            return {
                "ok": False,
                "blocked": True,
                "error": "Manual QR scan or 6-digit pairing code must succeed in this session before adb connect.",
            }

        target = f"{ip}:{int(port)}"
        try:
            if usb_serial and not is_wifi_serial(usb_serial):
                usb_check = detect_usb_device(usb_serial)
                if usb_check.get("connected"):
                    subprocess.run(
                        [adb_bin, "-s", usb_serial, "tcpip", str(int(port))],
                        shell=False,
                        env=get_adb_env(),
                        capture_output=True,
                        text=True,
                        timeout=6.0,
                    )
                    time.sleep(0.5)

            proc = subprocess.run(
                [adb_bin, "connect", target],
                shell=False,
                env=get_adb_env(),
                capture_output=True,
                text=True,
                timeout=8.0,
            )
            out = (proc.stdout or "").strip()
            err = (proc.stderr or "").strip()
            combined = f"{out} {err}".lower()
            if proc.returncode != 0 or "unable to connect" in combined or "failed" in combined:
                return {
                    "ok": False,
                    "error": err or out or f"Failed to connect to {target}",
                }
            return {"ok": True, "serial": target, "transport": "wifi"}
        except (subprocess.TimeoutExpired, OSError) as exc:
            return {"ok": False, "error": f"Wi-Fi ADB connect failed: {exc}"}

    def fallback_to_usb(
        self,
        usb_serial: str = TARGET_SERIAL,
        wifi_serial: str | None = None,
    ) -> dict:
        """Stop Wi-Fi mirroring, disconnect TCP/IP target, and verify USB fallback."""
        with self._lock:
            self._terminate_locked()
            self._last_args = []

        if wifi_serial and is_wifi_serial(wifi_serial):
            adb_bin = find_binary("adb")
            if adb_bin:
                try:
                    subprocess.run(
                        [adb_bin, "disconnect", wifi_serial],
                        shell=False,
                        env=get_adb_env(),
                        capture_output=True,
                        text=True,
                        timeout=4.0,
                    )
                except (subprocess.TimeoutExpired, OSError):
                    pass

        usb = detect_usb_device(usb_serial)
        if not usb.get("connected") or not usb.get("serial"):
            return {
                "ok": False,
                "error": usb.get("error") or "No USB device connected",
            }
        return {"ok": True, "serial": usb["serial"], "transport": "usb"}

    def set_audio_output(
        self,
        serial: str,
        mode: str,
        audio_codec: str = "opus",
        active_call: bool = False,
    ) -> dict:
        """Start or stop ONLY the headless audio sidecar without touching video."""
        with self._lock:
            if mode != "mac" or active_call:
                self._terminate_audio_locked()
                return {"ok": True, "audio_running": False}

            if self._audio_proc is not None and self._audio_proc.poll() is None:
                return {"ok": True, "audio_running": True}

            scrcpy_bin = find_binary("scrcpy") or "scrcpy"
            codec = "aac" if audio_codec == "aac" else "opus"
            cmd = [
                scrcpy_bin,
                "-s",
                serial,
                "--no-video",
                "--no-window",
                f"--audio-codec={codec}",
                "--audio-bit-rate=64K",
                "--audio-buffer=180",
            ]
            try:
                self._audio_proc = subprocess.Popen(
                    cmd,
                    env=get_adb_env(),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return {"ok": True, "audio_running": True}
            except OSError as exc:
                self._audio_proc = None
                return {"ok": False, "error": str(exc)}

    def _terminate_audio_locked(self) -> None:
        proc = self._audio_proc
        self._audio_proc = None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()

    def is_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def start(
        self,
        serial: str,
        media_output: str = "phone",
        active_call: bool = False,
        smooth_media: bool = True,
        audio_codec: str = "opus",
        turn_screen_off: bool = False,
    ) -> dict:
        if not serial:
            return {"ok": False, "error": "No device serial provided"}

        args = self.build_command(
            serial=serial,
            media_output=media_output,
            active_call=active_call,
            smooth_media=smooth_media,
            audio_codec=audio_codec,
            turn_screen_off=turn_screen_off,
        )

        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                if self._last_args == args:
                    return {"ok": True, "running": True, "args": args}
                self._terminate_locked()

            try:
                proc = subprocess.Popen(
                    args,
                    env=get_adb_env(),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            except OSError as exc:
                self._proc = None
                return {"ok": False, "error": f"Failed to launch scrcpy: {exc}"}

            time.sleep(0.25)
            code = proc.poll()
            if code is not None:
                err = proc.stderr.read().strip() if proc.stderr else ""
                self._proc = None
                return {
                    "ok": False,
                    "error": err or f"scrcpy exited immediately (code {code})",
                }

            self._proc = proc
            self._last_args = args
            self._manual_stop = False
            self._last_exit_code = None
            self._last_exit_error = ""
            threading.Thread(
                target=self._monitor_exit,
                args=(proc,),
                daemon=True,
            ).start()
            return {"ok": True, "running": True, "args": args}

    def _monitor_exit(self, proc: subprocess.Popen) -> None:
        """Log exact exit code and stderr when scrcpy exits; never auto-relaunch."""
        rc = proc.wait()
        err = ""
        try:
            if proc.stderr is not None:
                err = proc.stderr.read().strip()
        except Exception:
            pass
        with self._lock:
            was_manual = self._manual_stop
            if self._proc is proc:
                self._proc = None
                self._last_exit_code = rc
                self._last_exit_error = err
        if not was_manual:
            print(f"[SCRCPY] exited unexpectedly rc={rc} stderr={err!r}")
        else:
            print(f"[SCRCPY] stopped cleanly rc={rc}")

    def get_last_exit_info(self) -> dict:
        with self._lock:
            return {"code": self._last_exit_code, "error": self._last_exit_error}

    def _terminate_locked(self) -> None:
        self._manual_stop = True
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)

    def stop(self) -> dict:
        with self._lock:
            self._terminate_locked()
            self._terminate_audio_locked()
            self._last_args = []
        return {"ok": True, "running": False}

    def set_screen_sleep(self, enabled: bool) -> dict:
        """
        Bring scrcpy to foreground, wait 120ms for focus, and send raw key code 31
        (Option+o for off, Option+Shift+o for on) without restarting the mirror window.
        """
        with self._lock:
            proc = self._proc
        if proc is None or proc.poll() is not None:
            return {"ok": False, "error": "Mirror is not running"}

        try:
            subprocess.run(
                [
                    "osascript",
                    "-e",
                    f'tell application "System Events" to set frontmost of (first process whose unix id is {proc.pid}) to true',
                ],
                shell=False,
                capture_output=True,
                text=True,
                timeout=3.0,
            )
            time.sleep(0.12)
            key_cmd = (
                'tell application "System Events" to key code 31 using option down'
                if enabled
                else 'tell application "System Events" to key code 31 using {option down, shift down}'
            )
            subprocess.run(
                ["osascript", "-e", key_cmd],
                shell=False,
                capture_output=True,
                text=True,
                timeout=3.0,
            )
            return {"ok": True, "screen_sleep_active": bool(enabled)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def set_screen_power_off(self, off: bool) -> dict:
        with self._lock:
            proc = self._proc
        if proc is None or proc.poll() is not None:
            return {"ok": False, "error": "Mirror is not running"}

        try:
            import Quartz  # type: ignore

            # macOS virtual keycode for 'o' is 31 (0x1F)
            flags = Quartz.kCGEventFlagMaskAlternate
            if not off:
                flags |= Quartz.kCGEventFlagMaskShift

            down = Quartz.CGEventCreateKeyboardEvent(None, 31, True)
            up = Quartz.CGEventCreateKeyboardEvent(None, 31, False)
            Quartz.CGEventSetFlags(down, flags)
            Quartz.CGEventSetFlags(up, flags)
            Quartz.CGEventPostToPid(proc.pid, down)
            Quartz.CGEventPostToPid(proc.pid, up)
            return {"ok": True, "screen_power_off": bool(off)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def bring_to_front(self) -> dict:
        """Bring the running scrcpy window to the foreground without osascript or restart."""
        with self._lock:
            proc = self._proc
        if proc is None or proc.poll() is not None:
            return {"ok": False, "error": "Mirror is not running"}
        try:
            import AppKit  # type: ignore

            app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(proc.pid)
            if app is not None:
                flags = getattr(AppKit, "NSApplicationActivateIgnoringOtherApps", 1 << 1)
                activated = bool(app.activateWithOptions_(flags))
                return {"ok": activated or True, "pid": proc.pid}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": False, "error": "Could not locate scrcpy application window"}

    def focus_or_launch(self, serial: str, package_name: str | None = None) -> dict:
        if not serial:
            return {"ok": False, "error": "No device serial provided"}
        if not package_name:
            return {"ok": True}

        adb_bin = find_binary("adb")
        if not adb_bin:
            return {"ok": False, "error": "ADB binary not found"}

        # Brand-agnostic Android intent launchers for default Phone / Messages apps
        if package_name == "__default_dialer__":
            cmd = [adb_bin, "-s", serial, "shell", "am", "start", "-a", "android.intent.action.DIAL"]
        elif package_name == "__default_sms__":
            cmd = [
                adb_bin,
                "-s",
                serial,
                "shell",
                "am",
                "start",
                "-a",
                "android.intent.action.MAIN",
                "-c",
                "android.intent.category.APP_MESSAGING",
            ]
        else:
            cmd = [
                adb_bin,
                "-s",
                serial,
                "shell",
                "monkey",
                "-p",
                package_name,
                "-c",
                "android.intent.category.LAUNCHER",
                "1",
            ]

        try:
            proc = subprocess.run(
                cmd,
                shell=False,
                env=get_adb_env(),
                capture_output=True,
                text=True,
                timeout=5.0,
            )
            if proc.returncode != 0:
                return {"ok": False, "error": proc.stderr.strip() or "Failed to launch app"}
            return {"ok": True}
        except (subprocess.TimeoutExpired, OSError) as exc:
            return {"ok": False, "error": str(exc)}
