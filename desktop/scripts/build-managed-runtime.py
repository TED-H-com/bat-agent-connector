"""Build a platform-native, self-contained central runtime from the locked environment.

Run with uv run --locked --extra desktop-build. No Python download or environment
creation occurs on the user's computer. The gzip wrapper prevents outer macOS app
signing from changing the bytes whose SHA-256 is checked by the native launcher.
"""

from __future__ import annotations

import gzip
import hashlib
import importlib.metadata
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

from bat_agent_connector.build_identity import _commit

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / "desktop" / "managed-runtime"
BUILD = ROOT / "build" / "managed-runtime"


def _git(root, *args):
    git = shutil.which("git")
    if git is None:
        raise FileNotFoundError("Git unavailable")
    return subprocess.run(  # noqa: S603 -- fixed Git subcommands, no shell
        [git, "-C", str(root), *args], check=True, capture_output=True, text=True,
    ).stdout.strip()


def _build_commit(root):
    raw = os.environ.get("BATC_BUILD_COMMIT")
    override = _commit(raw) if raw else None
    if raw and override is None:
        raise ValueError("BATC_BUILD_COMMIT must be a full commit hash")
    root = Path(root).resolve()
    try:
        checkout = Path(_git(root, "rev-parse", "--show-toplevel")).resolve() == root
        if checkout:
            # A candidate SHA must never label modified or untracked inputs, including
            # when supplied explicitly by the packaging environment.
            # uv writes an empty .ok file at the root of its Git checkouts.
            # Accept only that untracked marker, never a staged or modified file.
            status = _git(root, "status", "--porcelain", "--untracked-files=normal")
            marker = root / ".ok"
            if status and not (status == "?? .ok" and not marker.is_symlink()
                               and marker.is_file() and marker.stat().st_size == 0):
                return None
            head = _commit(_git(root, "rev-parse", "HEAD"))
            return head if override is None or override == head else None
    except (OSError, subprocess.CalledProcessError):
        if (root / ".git").exists():
            return None  # A checkout whose cleanliness cannot be proved.
    return override


def write_payload(source, payload):
    with source.open("rb") as reader, payload.open("wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as writer:
            shutil.copyfileobj(reader, writer)


def write_manifest(output, source, payload, *, runtime_version, build_commit,
                   platform_name, architecture, executable):
    """The same manifest producer is usable without running PyInstaller."""
    if build_commit is not None and _commit(build_commit) is None:
        raise ValueError("BATC_BUILD_COMMIT must be a full commit hash")

    def digest(path):
        value = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                value.update(block)
        return value.hexdigest()

    document = {
        "protocol": 1, "runtime_version": runtime_version,
        "build_commit": build_commit, "platform": platform_name,
        "architecture": architecture, "executable": executable,
        "payload_sha256": digest(payload), "sha256": digest(source), "size": source.stat().st_size,
    }
    (output / "manifest.json").write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    return document


def pyinstaller_command(build_info, *, platform_name=None):
    """Keep windowed bootloaders exclusive to Windows."""
    platform_name = sys.platform if platform_name is None else platform_name
    command = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile",
        "--noupx", "--name", "batc-managed-runtime", "--distpath", str(BUILD / "dist"),
        "--workpath", str(BUILD / "work"), "--specpath", str(BUILD),
        "--paths", str(ROOT / "src"),
        "--collect-all", "bat_agent_connector",
        # Windows has no system IANA database; policy schedules use the same zones.
        "--collect-data", "tzdata",
        "--add-data", f"{build_info}:bat_agent_connector",
        # Host helpers are transmitted as source, not imported on the central host.
        "--add-data", f"{ROOT / 'src' / 'bat_agent_connector'}:bat_agent_connector",
        str(ROOT / "desktop" / "scripts" / "managed-runtime-entry.py"),
    ]
    if platform_name == "win32":
        command.insert(6, "--noconsole")
    return command


def pe_subsystem(path):
    """Read a validated PE32/PE32+ optional header's subsystem."""
    with Path(path).open("rb") as stream:
        def read_at(offset, size):
            stream.seek(offset)
            value = stream.read(size)
            if len(value) != size:
                raise ValueError("Invalid PE executable: truncated header")
            return value

        if read_at(0, 2) != b"MZ":
            raise ValueError("Invalid PE executable: missing MZ signature")
        offset = int.from_bytes(read_at(0x3C, 4), "little")
        if offset < 64 or read_at(offset, 4) != b"PE\0\0":
            raise ValueError("Invalid PE executable: missing PE signature")
        if int.from_bytes(read_at(offset + 20, 2), "little") < 70:
            raise ValueError("Invalid PE executable: optional header too short")
        if int.from_bytes(read_at(offset + 24, 2), "little") not in (0x10B, 0x20B):
            raise ValueError("Invalid PE executable: expected PE32 or PE32+ magic")
        return int.from_bytes(read_at(offset + 24 + 68, 2), "little")


def verify_windows_subsystem(path):
    subsystem = pe_subsystem(path)
    if subsystem != 2:
        raise ValueError(f"Managed runtime must use Windows GUI subsystem 2; found {subsystem}")


def main() -> None:
    if importlib.metadata.version("pyinstaller") != "6.22.3":
        raise SystemExit("Use the locked desktop-build extra (PyInstaller 6.22.3)")
    executable = "batc-managed-runtime" + (".exe" if sys.platform == "win32" else "")
    BUILD.mkdir(parents=True, exist_ok=True)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    try:
        commit = _build_commit(ROOT)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    build_info = BUILD / "build-info.json"
    build_info.write_text(json.dumps({"commit": commit}) + "\n", encoding="utf-8")
    subprocess.run(  # noqa: S603 - fixed locked build tool and repository-owned entry point
        pyinstaller_command(build_info),
        cwd=ROOT,
        check=True,
    )
    source = BUILD / "dist" / executable
    if sys.platform == "win32":
        verify_windows_subsystem(source)
    payload = OUTPUT / "runtime.gz"
    write_payload(source, payload)
    architecture = {"AMD64": "x86_64", "arm64": "aarch64"}.get(platform.machine(), platform.machine())
    document = write_manifest(OUTPUT, source, payload,
                              runtime_version=importlib.metadata.version("bat-agent-connector"),
                              build_commit=commit,
                              platform_name={"darwin": "macos", "win32": "windows"}.get(sys.platform, sys.platform),
                              architecture=architecture, executable=executable)
    print(f"Bundled central {document['runtime_version']} ({document['platform']}/{architecture})")


if __name__ == "__main__":
    main()
