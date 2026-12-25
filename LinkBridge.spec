# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller spec for LinkBridge.app (Apple Silicon arm64, onedir bundle).
Run via: python3 scripts/build_macos_app.py
Drop custom icon at packaging/LinkBridge.icns to brand automatically.
"""

from pathlib import Path
import plistlib
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).resolve()
INFO_PLIST_PATH = ROOT / "packaging" / "Info.plist"
ICON_PATH = ROOT / "packaging" / "LinkBridge.icns"

with INFO_PLIST_PATH.open("rb") as fh:
    info_plist = plistlib.load(fh)
if not ICON_PATH.exists():
    info_plist.pop("CFBundleIconFile", None)

# NOTE: `Resources/` (adb, scrcpy, scrcpy-server, lib/*.dylib) is copied directly into
# `Contents/Resources/` by scripts/build_macos_app.py so PyInstaller never alters
# relocated Mach-O install_names or ad-hoc codesign signatures.
# On macOS, PyInstaller's built-in hook-webview.py skips JS runtime files (`is_win` only),
# so collect `webview/js/` explicitly (avoids bundling Windows DLLs / Android JARs).
datas = [
    (str(ROOT / "ui"), "ui"),
] + collect_data_files("webview", subdir="js")

_EXCLUDED_WV_PLATFORMS = (
    ".android",
    ".winforms",
    ".gtk",
    ".qt",
    ".mshtml",
    ".edgechromium",
    ".cef",
)
_webview_submodules = collect_submodules(
    "webview",
    filter=lambda name: not any(part in name for part in _EXCLUDED_WV_PLATFORMS),
)

hiddenimports = sorted(set([
    "config",
    "backend",
    "backend.bridge_services",
    "backend.scrcpy_manager",
    "backend.trackpad_interceptor",
    "webview",
    "webview.platforms.cocoa",
    "UniformTypeIdentifiers",
    "objc",
    "Cocoa",
    "AppKit",
    "Foundation",
    "WebKit",
    "Quartz",
    "CoreFoundation",
    "ApplicationServices",
    "PyObjCTools",
    "PyObjCTools.AppHelper",
    "UserNotifications",
    "qrcode",
    "qrcode.image.pil",
    "PIL",
    "PIL.Image",
    "PIL.PngImagePlugin",
] + _webview_submodules))

a = Analysis(
    [str(ROOT / "main.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "unittest", "test"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="LinkBridge",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    target_arch="arm64",
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="LinkBridge",
)

app = BUNDLE(
    coll,
    name="LinkBridge.app",
    icon=str(ICON_PATH) if ICON_PATH.exists() else None,
    bundle_identifier="com.macbridge.linkbridge",
    info_plist=info_plist,
)
