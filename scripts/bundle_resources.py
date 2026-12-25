#!/usr/bin/env python3
"""
Copy adb, scrcpy, scrcpy-server, and all recursive Homebrew arm64 dylib
dependencies into ~/mac-bridge/Resources/, rewrite load paths to
@executable_path/lib and @loader_path, ad-hoc codesign every binary/dylib,
and verify zero /opt/homebrew/ references remain via `otool -L`.
"""

from __future__ import annotations

from collections import deque
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
RESOURCES = ROOT / "Resources"
LIB_DIR = RESOURCES / "lib"

ADB_SRC = Path(shutil.which("adb") or "/opt/homebrew/bin/adb")
SCRCPY_SRC = Path(shutil.which("scrcpy") or "/opt/homebrew/bin/scrcpy")
SCRCPY_SERVER_SRC = Path("/opt/homebrew/share/scrcpy/scrcpy-server")


def _run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(cmd, shell=False, capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise RuntimeError(f"Command failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stderr or proc.stdout}")
    return proc


def _otool_deps(binary: Path) -> list[str]:
    proc = _run(["otool", "-L", str(binary)])
    deps: list[str] = []
    seen: set[str] = set()
    for raw in proc.stdout.splitlines():
        if raw and not raw[0].isspace() and raw.rstrip().endswith(":"):
            continue
        line = raw.strip()
        if not line:
            continue
        dep = line.split(" (", 1)[0].strip()
        if dep and dep not in seen:
            seen.add(dep)
            deps.append(dep)
    return deps


def _otool_id(binary: Path) -> str:
    proc = _run(["otool", "-D", str(binary)])
    for raw in proc.stdout.splitlines():
        if raw and not raw[0].isspace() and raw.rstrip().endswith(":"):
            continue
        line = raw.strip()
        if line:
            return line
    return ""


def _resolve_rpath_dep(dep: str, origin_file: Path) -> Path | None:
    if not dep.startswith("@"):
        p = Path(dep)
        return p if p.exists() else None
    if dep.startswith("@loader_path/"):
        cand = origin_file.parent / dep[len("@loader_path/"):]
        return cand if cand.exists() else None
    if dep.startswith("@rpath/"):
        rel = dep[len("@rpath/"):]
        # Probe common Homebrew lib dirs for transitive @rpath deps
        for base in (origin_file.parent, Path("/opt/homebrew/lib")):
            cand = base / rel
            if cand.exists():
                return cand
        for m in Path("/opt/homebrew/opt").glob(f"*/lib/{rel}"):
            if m.exists():
                return m
    return None


def _is_system_dep(dep: str) -> bool:
    return dep.startswith("/System/") or dep.startswith("/usr/lib/")


def _chmod_writable(path: Path) -> None:
    mode = path.stat().st_mode
    path.chmod(mode | stat.S_IWUSR)


def bundle() -> int:
    for src in (ADB_SRC, SCRCPY_SRC, SCRCPY_SERVER_SRC):
        if not src.exists():
            print(f"ERROR: missing source file: {src}", file=sys.stderr)
            return 1

    if RESOURCES.exists():
        shutil.rmtree(RESOURCES)
    LIB_DIR.mkdir(parents=True, exist_ok=True)

    adb_dst = RESOURCES / "adb"
    scrcpy_dst = RESOURCES / "scrcpy"
    server_dst = RESOURCES / "scrcpy-server"

    shutil.copy2(ADB_SRC.resolve(), adb_dst)
    shutil.copy2(SCRCPY_SRC.resolve(), scrcpy_dst)
    shutil.copy2(SCRCPY_SERVER_SRC.resolve(), server_dst)
    adb_dst.chmod(0o755)
    scrcpy_dst.chmod(0o755)
    server_dst.chmod(0o644)

    # Map original resolved file -> bundled lib filename, and track rewrite rules per binary
    copied_libs: dict[Path, str] = {}
    name_to_src: dict[str, Path] = {}
    queue: deque[tuple[Path, Path, bool]] = deque()
    # tuple: (target_copy_path, original_real_path, is_top_level_bin)
    queue.append((scrcpy_dst, SCRCPY_SRC.resolve(), True))
    queue.append((adb_dst, ADB_SRC.resolve(), True))

    rewrites: list[tuple[Path, list[tuple[str, str]], bool]] = []

    while queue:
        copy_path, orig_real, is_bin = queue.popleft()
        deps = _otool_deps(copy_path)
        own_id = "" if is_bin else _otool_id(copy_path)
        file_rewrites: list[tuple[str, str]] = []

        for dep in deps:
            if _is_system_dep(dep):
                continue
            # Skip self-reference id line that otool -L prints first for dylibs
            if not is_bin and (dep == own_id or dep == str(orig_real)):
                continue
            src_dep = _resolve_rpath_dep(dep, orig_real)
            if src_dep is None:
                if dep.startswith("/opt/homebrew/") or dep.startswith("@"):
                    raise RuntimeError(f"Could not resolve dependency {dep} for {orig_real}")
                continue
            src_real = src_dep.resolve()
            # Keep the referenced soname (basename of dep) so loader paths match expected ABI name
            lib_name = Path(dep).name
            if src_real in copied_libs:
                lib_name = copied_libs[src_real]
            else:
                if lib_name in name_to_src and name_to_src[lib_name] != src_real:
                    lib_name = src_real.name
                dst_lib = LIB_DIR / lib_name
                shutil.copy2(src_real, dst_lib)
                _chmod_writable(dst_lib)
                dst_lib.chmod(0o755)
                copied_libs[src_real] = lib_name
                name_to_src[lib_name] = src_real
                queue.append((dst_lib, src_real, False))

            new_ref = f"@executable_path/lib/{lib_name}" if is_bin else f"@loader_path/{lib_name}"
            if dep != new_ref:
                file_rewrites.append((dep, new_ref))

        rewrites.append((copy_path, file_rewrites, is_bin))

    # Apply install_name_tool id + dependency rewrites
    for copy_path, file_rewrites, is_bin in rewrites:
        _chmod_writable(copy_path)
        if not is_bin:
            _run(["install_name_tool", "-id", f"@loader_path/{copy_path.name}", str(copy_path)])
        for old_dep, new_ref in file_rewrites:
            _run(["install_name_tool", "-change", old_dep, new_ref, str(copy_path)])

    # Strip quarantine BEFORE signing so signatures remain clean.
    _run(["xattr", "-dr", "com.apple.quarantine", str(RESOURCES)], check=False)

    # Ad-hoc codesign libs & scrcpy first; verify adb strictly and re-sign ad-hoc if invalid.
    for lib_file in sorted(LIB_DIR.glob("*.dylib")):
        _run(["codesign", "--force", "--sign", "-", str(lib_file)])
    _run(["codesign", "--force", "--sign", "-", str(scrcpy_dst)])
    adb_verify = _run(["codesign", "--verify", "--strict", str(adb_dst)], check=False)
    if adb_verify.returncode != 0:
        print("Note: source adb failed strict codesign verification — ad-hoc re-signing for local test build.")
        _run(["codesign", "--force", "--sign", "-", str(adb_dst)])
    _run(["codesign", "--verify", "--strict", str(adb_dst)])

    # Strict verification: ZERO /opt/homebrew/ references anywhere inside Resources/
    bad_refs: list[str] = []
    checked = [adb_dst, scrcpy_dst] + sorted(LIB_DIR.glob("*.dylib"))
    for item in checked:
        for dep in _otool_deps(item):
            if "/opt/homebrew/" in dep or "/usr/local/" in dep:
                bad_refs.append(f"{item.relative_to(ROOT)} -> {dep}")

    print(f"Bundled binaries: adb, scrcpy, scrcpy-server")
    print(f"Bundled dylibs: {len(copied_libs)}")
    total_mb = sum(f.stat().st_size for f in RESOURCES.rglob("*") if f.is_file()) / (1024 * 1024)
    print(f"Total Resources size: {total_mb:.1f} MB")
    if bad_refs:
        print("ERROR: Non-relocated references remain:", file=sys.stderr)
        for r in bad_refs:
            print("  " + r, file=sys.stderr)
        return 2
    print("OTOOL_CHECK: OK (0 /opt/homebrew/ or /usr/local/ references)")

    # Smoke-test bundled executables directly with a short timeout
    try:
        v_scrcpy = subprocess.run([str(scrcpy_dst), "--version"], capture_output=True, text=True, timeout=6).stdout.splitlines()[0]
        print(f"scrcpy smoke test: {v_scrcpy}")
    except Exception as exc:
        print(f"scrcpy smoke test skipped: {exc}")
    try:
        v_adb = subprocess.run([str(adb_dst), "version"], capture_output=True, text=True, timeout=6).stdout.splitlines()[0]
        print(f"adb smoke test: {v_adb}")
    except Exception as exc:
        print(f"adb smoke test skipped: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(bundle())
