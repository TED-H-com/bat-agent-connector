"""Goose ACP runs read large messages and leave no process behind."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shlex
import signal
import sys
import time
from pathlib import Path

import pytest

from bat_agent_connector import goose_acp
from bat_agent_connector.goose_acp import GooseACP, GooseConfig

posix_only = pytest.mark.skipif(os.name != "posix", reason="process groups and these fake scripts are POSIX-only")

# Speaks Goose's newline-delimited JSON-RPC. On session/new it starts a sleeping
# child, as Goose starts the task's scoped MCP server.
FAKE_GOOSE = r'''
import json, os, signal, subprocess, sys

mode, state, size = sys.argv[1], sys.argv[2], int(sys.argv[3])

def mark(name, text=""):
    path = os.path.join(state, name)
    with open(path + ".part", "w") as f:
        f.write(text)
    os.replace(path + ".part", path)

def write(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

if mode == "ignore-term":
    signal.signal(signal.SIGTERM, lambda *_: mark("terminated"))

for line in sys.stdin:
    req = json.loads(line)
    method = req.get("method")
    if method == "notifications/initialized":
        continue
    if method == "initialize":
        write({"jsonrpc": "2.0", "id": req["id"], "result": {"protocolVersion": 1}})
    elif method == "session/new":
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        mark("pids", f"{os.getpid()} {child.pid}")
        write({"jsonrpc": "2.0", "id": req["id"], "result": {"sessionId": "fake-session"}})
    elif method == "session/prompt":
        mark("prompt")
        if mode == "hang":
            continue
        if size:
            update = {"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
                "sessionUpdate": "tool_call_update", "content": {"type": "text", "text": ""}}}}
            update["params"]["update"]["content"]["text"] = "x" * (size - len(json.dumps(update)) - 1)
            write(update)
        write({"jsonrpc": "2.0", "id": req["id"], "result": {"stopReason": "end_turn"}})
'''

# Stands in for `goose --version`: starts a sleeping child, then either sleeps or
# prints a version line followed by far more output than a version needs.
FAKE_VERSION = r'''
import os, subprocess, sys, time

mode, state = sys.argv[1], sys.argv[2]
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
with open(os.path.join(state, "pids.part"), "w") as f:
    f.write(f"{os.getpid()} {child.pid}")
os.replace(os.path.join(state, "pids.part"), os.path.join(state, "pids"))
if mode == "flood":
    sys.stdout.write("goose 1.52.0\n" + "x" * (1024 * 1024))
    sys.stdout.flush()
time.sleep(300)
'''


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    if not Path("/proc").is_dir():
        return True
    try:
        # An exited process its parent has not collected yet is not running.
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
    except OSError:
        return False


async def _still_running(pids: list[int], limit_s: float = 30) -> list[int]:
    deadline = time.monotonic() + limit_s
    while (alive := [pid for pid in pids if _alive(pid)]) and time.monotonic() < deadline:
        await asyncio.sleep(0.1)
    for pid in alive:  # leave nothing behind when the processes were not stopped
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
    return alive


async def _appears(path: Path, task: asyncio.Task, limit_s: float = 30) -> None:
    deadline = time.monotonic() + limit_s
    while not path.exists():
        if task.done():
            task.result()
            pytest.fail(f"the run ended before {path.name} appeared")
        assert time.monotonic() < deadline, f"{path.name} did not appear"
        await asyncio.sleep(0.05)


def _pids(state: Path) -> list[int]:
    return [int(pid) for pid in (state / "pids").read_text().split()]


@pytest.fixture
def fake_goose(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    script = tmp_path / "fake_goose.py"
    script.write_text(FAKE_GOOSE)
    state = tmp_path / "state"
    state.mkdir()
    goose = GooseACP(GooseConfig(enabled=True, provider="codex", timeout_s=20))

    def run(mode: str, size: int = 0):
        return goose.run("synthetic", str(tmp_path), "hello", capability="synthetic",
                         command=(sys.executable, "-u", str(script), mode, str(state), str(size)))
    return run, state


@pytest.mark.parametrize("size", [200 * 1024, 2_000_000])
async def test_large_session_update_line_is_read(fake_goose, size):
    run, _state = fake_goose
    result = await run("answer", size)
    assert result == {"session_id": "fake-session", "stop_reason": "end_turn"}


@pytest.mark.parametrize("size", [2_000_001, 2_100_000])
async def test_line_over_the_message_cap_is_an_oversized_message(fake_goose, size):
    run, _state = fake_goose
    with pytest.raises(RuntimeError, match="stopped or sent an oversized message"):
        await run("answer", size)


@posix_only
async def test_goose_and_its_children_are_gone_after_a_normal_end(fake_goose):
    run, state = fake_goose
    assert (await run("answer"))["stop_reason"] == "end_turn"
    assert await _still_running(_pids(state)) == []


@posix_only
async def test_goose_and_its_children_are_gone_after_cancel_during_prompt(fake_goose):
    run, state = fake_goose
    task = asyncio.create_task(run("hang"))
    await _appears(state / "prompt", task)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await _still_running(_pids(state)) == []


@posix_only
async def test_cancel_during_the_shutdown_grace_still_kills_goose(fake_goose, monkeypatch):
    run, state = fake_goose
    # A grace far longer than any stall of this machine keeps the cancellation inside it.
    monkeypatch.setattr(goose_acp, "SHUTDOWN_GRACE_S", 120)
    task = asyncio.create_task(run("ignore-term"))
    # Goose ignores the terminate request, so the run waits out its grace.
    await _appears(state / "terminated", task)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await _still_running(_pids(state)) == []


def _version_binary(tmp_path: Path, mode: str) -> tuple[GooseACP, Path]:
    script = tmp_path / "fake_version.py"
    script.write_text(FAKE_VERSION)
    state = tmp_path / "state"
    state.mkdir()
    binary = tmp_path / "goose"
    binary.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} "
                      f"{mode} {shlex.quote(str(state))}\n")
    binary.chmod(0o700)
    return GooseACP(GooseConfig(command=(str(binary), "acp"))), state


@posix_only
async def test_version_check_process_is_killed_on_cancellation(tmp_path):
    goose, state = _version_binary(tmp_path, "sleep")
    task = asyncio.create_task(goose.check_pinned_version())
    await _appears(state / "pids", task)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await _still_running(_pids(state)) == []


@posix_only
async def test_version_check_reads_a_bounded_output(tmp_path):
    goose, state = _version_binary(tmp_path, "flood")
    with pytest.raises(RuntimeError, match="pinned ACP contract version"):
        await goose.check_pinned_version()
    assert await _still_running(_pids(state)) == []
