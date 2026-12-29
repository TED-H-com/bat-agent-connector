"""Windows windowed packaging, hidden service launch and inherited JSON streams."""
import io
import json
import runpy
import struct
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bat_agent_connector import managed_runtime as runtime

ROOT = Path(__file__).resolve().parents[1]
builder = runpy.run_path(str(ROOT / "desktop/scripts/build-managed-runtime.py"))


@pytest.mark.parametrize("platform", ["win32", "linux", "darwin"])
def test_windowed_build_only_on_windows(platform):
    command = builder["pyinstaller_command"](Path("build-info.json"), platform_name=platform)
    assert ("--noconsole" in command) == (platform == "win32")
    assert "--onefile" in command


def pe_bytes(magic=0x20B, subsystem=2):
    data = bytearray(512)
    data[:2] = b"MZ"
    struct.pack_into("<I", data, 0x3C, 128)
    data[128:132] = b"PE\0\0"
    struct.pack_into("<H", data, 148, 240)
    struct.pack_into("<H", data, 152, magic)
    struct.pack_into("<H", data, 220, subsystem)
    return data


@pytest.mark.parametrize("magic", [0x10B, 0x20B])
@pytest.mark.parametrize("subsystem", [2, 3])
def test_pe_subsystem_and_gui_requirement(tmp_path, magic, subsystem):
    path = tmp_path / "runtime.exe"
    path.write_bytes(pe_bytes(magic, subsystem))
    assert builder["pe_subsystem"](path) == subsystem
    if subsystem == 2:
        builder["verify_windows_subsystem"](path)
    else:
        with pytest.raises(ValueError, match="GUI subsystem 2; found 3"):
            builder["verify_windows_subsystem"](path)


@pytest.mark.parametrize("offset,value", [(0, b"NO"), (128, b"NOPE"), (152, b"\0\0"),
                                         (148, b"\0\0"), (60, b"\xff" * 4)])
def test_invalid_pe_headers(tmp_path, offset, value):
    data = pe_bytes()
    data[offset:offset + len(value)] = value
    path = tmp_path / "invalid.exe"
    path.write_bytes(data)
    with pytest.raises(ValueError, match="Invalid PE"):
        builder["pe_subsystem"](path)


@pytest.mark.parametrize("length", [0, 63, 130, 153, 221])
def test_truncated_pe_headers(tmp_path, length):
    path = tmp_path / "truncated.exe"
    path.write_bytes(pe_bytes()[:length])
    with pytest.raises(ValueError, match="truncated header"):
        builder["pe_subsystem"](path)


def test_windows_service_flags_and_redirection(tmp_path, monkeypatch):
    # Replace only this module's os reference; pathlib must retain the real platform.
    monkeypatch.setattr(runtime, "os", SimpleNamespace(name="nt", environ={}, fdopen=runtime.os.fdopen,
                                                      O_WRONLY=1, O_CREAT=runtime.os.O_CREAT,
                                                      O_TRUNC=runtime.os.O_TRUNC))
    spawn = Mock()
    monkeypatch.setattr(runtime.detached_process, "spawn", spawn)
    runtime._spawn(tmp_path)
    options = spawn.call_args.kwargs
    flags = options["creationflags"]
    assert flags & 0x08000000
    assert flags & 0x00000200
    assert not flags & 0x00000008
    assert options["windows"] is True
    assert options["stdin"] == options["stdout"] == runtime.subprocess.DEVNULL
    assert options["stderr"].name is not None
    assert (tmp_path / "service.log").exists()


@pytest.mark.parametrize("missing", [("stdout",), ("stderr",), ("stdout", "stderr")])
@pytest.mark.parametrize("command", ["describe", "serve"])
def test_missing_streams_are_safe_and_existing_streams_preserved(monkeypatch, missing, command):
    streams = {name: io.StringIO() for name in ("stdout", "stderr")}
    for name, stream in streams.items():
        monkeypatch.setattr(sys, name, None if name in missing else stream)
    if command == "serve":
        def fail(_):
            raise ValueError("fixture")
        monkeypatch.setattr(runtime, "serve", fail)
    try:
        if command == "serve":
            with pytest.raises(SystemExit, match="1"):
                runtime.main(["serve", "--data-dir", "unused"])
        else:
            runtime.main(["describe"])
        for name in streams:
            if name not in missing:
                assert getattr(sys, name) is streams[name]
        output = "stderr" if command == "serve" else "stdout"
        if output not in missing:
            assert json.loads(streams[output].getvalue())["protocol"] == 1
    finally:
        for name in missing:
            getattr(sys, name).close()


def test_inherited_json_stream(monkeypatch):
    stdout, stderr = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    runtime.main(["describe"])
    assert json.loads(stdout.getvalue())["protocol"] == 1
    assert sys.stdout is stdout and sys.stderr is stderr
    assert stderr.getvalue() == ""


def test_frozen_entry_initializes_streams_before_freeze_support(monkeypatch):
    import multiprocessing

    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    events = []

    def freeze():
        assert sys.stdout is not None and sys.stderr is not None
        events.append("freeze")

    def main():
        events.append("main")

    monkeypatch.setattr(multiprocessing, "freeze_support", freeze)
    monkeypatch.setattr(runtime, "main", main)
    try:
        with pytest.raises(SystemExit):
            runpy.run_path(str(ROOT / "desktop/scripts/managed-runtime-entry.py"), run_name="__main__")
        assert events == ["freeze", "main"]
    finally:
        sys.stdout.close()
        sys.stderr.close()
