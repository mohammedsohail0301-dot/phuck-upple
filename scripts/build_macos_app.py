#!/usr/bin/env python3
"""
Build helper for LinkBridge.app (Apple Silicon arm64).
Does NOT create a .dmg — ready for local testing before final branding/DMG step.
"""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "LinkBridge.spec"
RESOURCES_SRC = ROOT / "Resources"
ENTITLEMENTS = ROOT / "packaging" / "entitlements.plist"
ICON_PATH = ROOT / "packaging" / "LinkBridge.icns"
APP_OUT = ROOT / "dist" / "LinkBridge.app"


def _run(cmd: list[str]) -> None:
    print(">", " ".join(cmd))
    subprocess.run(cmd, shell=False, check=True)


def main() -> int:
    if not (RESOURCES_SRC / "adb").exists() or not (RESOURCES_SRC / "scrcpy").exists():
        print("Resources/ missing — run scripts/bundle_resources.py first.")
        _run([sys.executable, str(ROOT / "scripts" / "bundle_resources.py")])

    if not ICON_PATH.exists():
        print("Note: packaging/LinkBridge.icns not present yet — building with placeholder default icon.")

    pyinstaller = shutil.which("pyinstaller") or str(Path(sys.executable).resolve().parent / "pyinstaller")
    _run([pyinstaller, "--noconfirm", "--clean", str(SPEC)])

    # Copy pre-relocated, ad-hoc signed Resources/ directly into Contents/Resources/
    dest_res = APP_OUT / "Contents" / "Resources"
    dest_res.mkdir(parents=True, exist_ok=True)
    for name in ("adb", "scrcpy", "scrcpy-server", "lib"):
        src = RESOURCES_SRC / name
        dst = dest_res / name
        if dst.exists():
            if dst.is_dir():
                shutil.rmtree(dst)
            else:
                dst.unlink()
        if src.is_dir():
            shutil.copytree(src, dst, symlinks=True)
        else:
            shutil.copy2(src, dst)

    # Strip quarantine BEFORE signing nested binaries/bundle.
    subprocess.run(["xattr", "-dr", "com.apple.quarantine", str(dest_res)], check=False)

    # Ad-hoc sign nested libs/scrcpy first; verify adb strictly and ad-hoc re-sign if invalid.
    for dylib in sorted((dest_res / "lib").glob("*.dylib")):
        _run(["codesign", "--force", "--sign", "-", str(dylib)])
    _run(["codesign", "--force", "--sign", "-", str(dest_res / "scrcpy")])
    adb_verify = subprocess.run(
        ["codesign", "--verify", "--strict", str(dest_res / "adb")],
        capture_output=True,
        text=True,
    )
    if adb_verify.returncode != 0:
        print("Note: adb failed strict codesign verification — ad-hoc re-signing for local test build.")
        _run(["codesign", "--force", "--sign", "-", str(dest_res / "adb")])
    _run(["codesign", "--verify", "--strict", str(dest_res / "adb")])

    _run([
        "codesign",
        "--force",
        "--sign",
        "-",
        "--entitlements",
        str(ENTITLEMENTS),
        str(APP_OUT),
    ])
    _run(["codesign", "--verify", "--strict", "--deep", str(APP_OUT)])
    print(f"Built {APP_OUT} cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
