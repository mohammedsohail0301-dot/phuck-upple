"""
Native macOS Quartz CGEventTap for intercepting two-finger trackpad swipes
exclusively over the "LinkBridge Mirror" scrcpy window.
"""

import threading
import time
from typing import Callable

try:
    import Quartz  # type: ignore
except ImportError:
    Quartz = None

try:
    from ApplicationServices import AXIsProcessTrusted  # type: ignore
except ImportError:
    AXIsProcessTrusted = None


def get_topmost_scrcpy_bounds_at(
    cx: float, cy: float, title_substring: str = "LinkBridge Mirror"
) -> dict | None:
    """
    Return scrcpy window bounds ONLY if it is the topmost normal window
    directly under (cx, cy). Prevents bleed-through when covered by other apps.
    """
    if Quartz is None:
        return None
    options = Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements
    windows = Quartz.CGWindowListCopyWindowInfo(options, Quartz.kCGNullWindowID)
    for win in windows:
        if win.get("kCGWindowLayer", 0) != 0:
            continue
        if float(win.get("kCGWindowAlpha", 1.0)) <= 0.01:
            continue
        b = win.get("kCGWindowBounds", {})
        wx = float(b.get("X", 0))
        wy = float(b.get("Y", 0))
        ww = float(b.get("Width", 0))
        wh = float(b.get("Height", 0))
        if ww < 50 or wh < 50:
            continue
        if wx <= cx <= wx + ww and wy <= cy <= wy + wh:
            name = str(win.get("kCGWindowName") or "")
            owner = str(win.get("kCGWindowOwnerName") or "")
            if title_substring in name or "scrcpy" in owner.lower():
                return {"x": wx, "y": wy, "w": ww, "h": wh}
            return None
    return None


class TrackpadSwipeInterceptor:
    """Intercepts two-finger trackpad scroll bursts over the scrcpy window."""

    def __init__(
        self,
        on_swipe_callback: Callable[[float, float, str], None],
        is_enabled_callback: Callable[[], bool],
    ) -> None:
        self._on_swipe = on_swipe_callback
        self._is_enabled = is_enabled_callback
        self._run_loop = None
        self._tap_port = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._acc_dx = 0.0
        self._acc_dy = 0.0
        self._cooldown_until = 0.0
        self._gesture_dispatched = False
        self._last_scroll_at = 0.0

    def start(self) -> dict:
        if Quartz is None:
            return {
                "ok": False,
                "permission_needed": True,
                "error": "pyobjc-framework-Quartz is not installed.",
            }

        if AXIsProcessTrusted is not None and not AXIsProcessTrusted():
            return {
                "ok": False,
                "permission_needed": True,
                "error": "Grant Accessibility permission in System Settings > Privacy & Security > Accessibility",
            }

        self.stop()
        ready_event = threading.Event()
        result: dict = {"ok": False, "permission_needed": True, "error": "Failed to start tap"}

        def _run() -> None:
            def _callback(_proxy, event_type, event, _refcon):
                if event_type == Quartz.kCGEventTapDisabledByTimeout and self._tap_port is not None:
                    Quartz.CGEventTapEnable(self._tap_port, True)
                    return event

                if not self._is_enabled():
                    return event

                loc = Quartz.CGEventGetLocation(event)
                cx, cy = float(loc.x), float(loc.y)
                bounds = get_topmost_scrcpy_bounds_at(cx, cy, "LinkBridge Mirror")
                if bounds is None:
                    return event

                bx, by, bw, bh = bounds["x"], bounds["y"], bounds["w"], bounds["h"]

                now = time.monotonic()
                phase = Quartz.CGEventGetIntegerValueField(
                    event, Quartz.kCGScrollWheelEventScrollPhase
                )
                momentum_phase = Quartz.CGEventGetIntegerValueField(
                    event, Quartz.kCGScrollWheelEventMomentumPhase
                )

                # Strict momentum block: swallow inertia completely
                if momentum_phase != 0:
                    return None

                if phase == 1 or (phase == 0 and (now - self._last_scroll_at) >= 0.65):
                    self._gesture_dispatched = False
                    self._acc_dx = 0.0
                    self._acc_dy = 0.0

                self._last_scroll_at = now

                if self._gesture_dispatched:
                    return None

                if phase == 0 and now < self._cooldown_until:
                    return None

                dx = Quartz.CGEventGetDoubleValueField(
                    event, Quartz.kCGScrollWheelEventPointDeltaAxis2
                )
                dy = Quartz.CGEventGetDoubleValueField(
                    event, Quartz.kCGScrollWheelEventPointDeltaAxis1
                )
                self._acc_dx += dx
                self._acc_dy += dy

                if abs(self._acc_dx) >= 8.0 or abs(self._acc_dy) >= 12.0:
                    if abs(self._acc_dx) >= abs(self._acc_dy):
                        direction = "left" if self._acc_dx < 0 else "right"
                    else:
                        direction = "up" if self._acc_dy < 0 else "down"

                    start_nx = max(0.08, min(0.92, (cx - bx) / bw))
                    start_ny = max(0.08, min(0.92, (cy - by) / bh))

                    self._gesture_dispatched = True
                    self._acc_dx = 0.0
                    self._acc_dy = 0.0
                    self._cooldown_until = now + 0.60

                    threading.Thread(
                        target=self._on_swipe,
                        args=(start_nx, start_ny, direction),
                        daemon=True,
                    ).start()

                return None

            tap = Quartz.CGEventTapCreate(
                Quartz.kCGSessionEventTap,
                Quartz.kCGHeadInsertEventTap,
                Quartz.kCGEventTapOptionDefault,
                Quartz.CGEventMaskBit(Quartz.kCGEventScrollWheel),
                _callback,
                None,
            )
            if tap is None:
                result["ok"] = False
                result["permission_needed"] = True
                result["error"] = (
                    "Grant Accessibility permission in System Settings > Privacy & Security > Accessibility"
                )
                ready_event.set()
                return

            self._tap_port = tap
            source = Quartz.CFMachPortCreateRunLoopSource(None, tap, 0)
            self._run_loop = Quartz.CFRunLoopGetCurrent()
            Quartz.CFRunLoopAddSource(self._run_loop, source, Quartz.kCFRunLoopCommonModes)
            Quartz.CGEventTapEnable(tap, True)
            result["ok"] = True
            result["active"] = True
            result["permission_needed"] = False
            result.pop("error", None)
            ready_event.set()
            Quartz.CFRunLoopRun()

        self._thread = threading.Thread(target=_run, daemon=True)
        self._thread.start()
        ready_event.wait(timeout=2.0)
        return result

    def stop(self) -> None:
        if Quartz is not None:
            try:
                if self._tap_port is not None:
                    Quartz.CGEventTapEnable(self._tap_port, False)
                if self._run_loop is not None:
                    Quartz.CFRunLoopStop(self._run_loop)
            except Exception:
                pass
        self._tap_port = None
        self._run_loop = None
        self._thread = None
        self._acc_dx = 0.0
        self._acc_dy = 0.0
