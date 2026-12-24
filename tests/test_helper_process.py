"""Exercise local helper transports with an isolated executable search path."""
import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from bat_agent_connector import _bounded, checkpoints, managed_setup
from bat_agent_connector.artifact_host import ArtifactHost
from bat_agent_connector.deploy_status import LIMIT, DeployStatus
from bat_agent_connector.operations import AmbiguousOutcome, OperationError
from bat_agent_connector.project_skills import SkillHost
from bat_agent_connector.task_bat import BatTaskAdapter
from bat_agent_connector.task_verifier import ObservedVerifier, VerificationProcessStuck, VerificationSettings
from bat_agent_connector.usage_adapters import UsageInvalid
from bat_agent_connector.usage_host import REPLY_BYTES, UsageHost

pytestmark = pytest.mark.skipif(os.name != "posix", reason="executable script on PATH")
SITES = ("usage", "artifact", "capture", "deploy", "skills", "git", "locked", "task", "probe")
ALIASES = {"fixture": "fixture-alias"}


@pytest.fixture
def ssh(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))

    def write(body):
        script = tmp_path / "ssh"
        script.write_text(f"#!{sys.executable} -S\nimport os, sys, time\n{body}\n")
        script.chmod(0o700)

    return write


async def invoke(site, timeout=10):
    if site == "usage":
        source = SimpleNamespace(host="fixture", path="fixture", adapter="codex", session_id="fixture")
        return await UsageHost(ALIASES, timeout).read(source, {}, {})
    if site == "artifact":
        return await ArtifactHost(ALIASES, timeout).call("fixture", {"mode": "probe"})
    if site == "capture":
        return await ArtifactHost(ALIASES, timeout).capture("fixture", {"mode": "capture", "max_file_bytes": 4})
    if site == "deploy":
        binding = dict(alias="fixture-alias", deploy_dirs=[], unit_patterns=[])
        return await DeployStatus({}, timeout).read(binding)
    if site == "skills":
        return await SkillHost(ALIASES).scan("fixture", "project")
    if site == "git":
        return await checkpoints._run(("ssh",), timeout)
    if site == "locked":
        return await checkpoints._run_locked(("ssh",), lambda: asyncio.sleep(0), timeout)
    if site == "probe":
        return await managed_setup._probe_ssh("fixture-alias")
    verifier = ObservedVerifier(VerificationSettings(ssh_hosts=ALIASES))
    if site == "metadata":
        return await verifier._run("fixture", ".", ("git", "status"), timeout)
    if site == "terminate":
        return await verifier._kill_tree(None, "fixture-alias", "a" * 32)
    assert site == "task"
    return await BatTaskAdapter(None, verifier)._ssh_script({"host": "fixture"}, "git status")


@pytest.mark.parametrize("site", (*SITES, "metadata", "terminate"))
@pytest.mark.parametrize("code", [1, 255])
async def test_exit(ssh, site, code):
    ssh(f"print('failed', file=sys.stderr); sys.exit({code})")
    if site == "deploy":
        assert await invoke(site) == {"error": "host_unreachable"}
        return
    if site == "metadata":
        assert await invoke(site) == (code, "")
        return
    error, message = {
        "usage": (UsageInvalid, "host_unreachable"),
        "artifact": (AmbiguousOutcome, "artifact SSH helper reply was lost"),
        "capture": (AmbiguousOutcome, "capture source read did not complete"),
        "skills": (ValueError, "skill_inventory_unavailable"),
        "git": (AmbiguousOutcome, "ssh connection failed$") if code == 255 else (checkpoints.GitCommandFailed, "failed"),
        "locked": (AmbiguousOutcome, "ssh connection failed during locked check") if code == 255 else (checkpoints.GitCommandFailed, "failed"),
        "task": (ValueError, "failed"),
        "probe": (OperationError, "SSH_NOT_VERIFIED"),
        "terminate": (VerificationProcessStuck, "not confirmed gone"),
    }[site]
    with pytest.raises(error, match=message):
        await invoke(site)


@pytest.mark.parametrize("site", (*SITES, "metadata", "terminate"))
async def test_missing_executable(ssh, site):
    if site == "deploy":
        assert await invoke(site) == {"error": "host_unreachable"}
    else:
        error = UsageInvalid if site == "usage" else FileNotFoundError
        with pytest.raises(error, match="host_unreachable" if site == "usage" else "ssh"):
            await invoke(site)


@pytest.mark.parametrize("site", (*SITES, "metadata", "terminate"))
async def test_non_json(ssh, site):
    ssh("print('text')")
    if site in ("git", "locked", "task"):
        assert await invoke(site) == "text"
    elif site == "probe":
        assert await invoke(site) is None
    elif site == "metadata":
        assert await invoke(site) == (0, "text")
    elif site == "deploy":
        assert await invoke(site) == {"error": "invalid_reply"}
    else:
        error, message = {
            "usage": (UsageInvalid, "invalid_reply"),
            "artifact": (AmbiguousOutcome, "unknown .*JSONDecodeError"),
            "capture": (AmbiguousOutcome, "capture source read did not complete"),
            "skills": (json.JSONDecodeError, "Expecting value"),
            "terminate": (VerificationProcessStuck, "not confirmed gone"),
        }[site]
        with pytest.raises(error, match=message):
            await invoke(site)


@pytest.mark.parametrize("site", [s for s in SITES if s != "task"] + ["metadata"])
async def test_deadline(ssh, site):
    ssh("time.sleep(45)")
    if site == "deploy":
        assert await invoke(site, .25) == {"error": "host_unreachable"}
        return
    error, message = {
        "usage": (UsageInvalid, "host_unreachable"),
        "artifact": (AmbiguousOutcome, "unknown .*TimeoutError"),
        "capture": (AmbiguousOutcome, "capture source read did not complete"),
        "git": (AmbiguousOutcome, "^git script timed out"),
        "locked": (AmbiguousOutcome, "locked git script timed out"),
    }.get(site, (asyncio.TimeoutError, None))
    with pytest.raises(error, match=message):
        await invoke(site, .25)


@pytest.mark.parametrize("site,size", [
    ("usage", REPLY_BYTES), ("artifact", 8192), ("capture", 8192), ("deploy", LIMIT),
    ("skills", 262144), ("git", 1048576), ("locked", 1048576), ("metadata", 4096), ("terminate", 4096),
])
@pytest.mark.parametrize("stream", ["stdout", "stderr"])
async def test_overflow(ssh, site, size, stream):
    if stream == "stderr" and site in ("usage", "skills", "metadata", "terminate"):
        reply = {"usage": '{"version":1,"error":"unsafe_file"}', "terminate": "gone"}.get(site, "{}")
        ssh(f"sys.stderr.write('x'*200000); print({reply!r})")
        if site == "usage":
            with pytest.raises(UsageInvalid, match="unsafe_file"):
                await invoke(site)
        else:
            assert await invoke(site) == {"metadata": (0, "{}"), "skills": {}, "terminate": None}[site]
        return
    if stream == "stderr" and site == "deploy":
        size = 8192
    prefix = "print('refused', flush=True); " if site == "locked" else ""
    if site == "capture":
        ssh(f"sys.{stream}.write(' '*{size + 1}); print('{{}}')")
    elif site == "usage":
        ssh(f"sys.stdout.write(' '*{size + 1})" + """; print('{"version":1,"error":"unsafe_file"}')""")
    else:
        ssh(prefix + f"sys.{stream}.write('x'*{size + 1})")
    if site == "deploy":
        assert await invoke(site) == {"error": "invalid_reply"}
        return
    error, message = {
        "usage": (UsageInvalid, "invalid_reply"),
        "artifact": (AmbiguousOutcome, "artifact helper response exceeded its limit"),
        "capture": (AmbiguousOutcome, "capture source read did not complete"),
        "skills": (ValueError, "skill_inventory_unavailable"),
        "git": (AmbiguousOutcome, "^git script output exceeds capture limit"),
        "locked": (AmbiguousOutcome, "locked git script output exceeds capture limit"),
        "metadata": (ValueError, "capture limit"),
        "terminate": (VerificationProcessStuck, "not confirmed gone"),
    }[site]
    with pytest.raises(error, match=message):
        await invoke(site)


async def test_capture_framing(ssh):
    ssh(r"sys.stdout.buffer.write(b'{}\n\x00\nxy')")
    assert await invoke("capture") == ({}, b"\0\nxy")
    ssh(r"sys.stdout.buffer.write(b'{}\n12345')")
    with pytest.raises(AmbiguousOutcome, match="capture source read did not complete"):
        await invoke("capture")


async def test_locked_exchange(ssh):
    ssh("""print('{"locked": true}', flush=True)
assert sys.stdin.read() == '{"proceed": true}\\n'
print('result')""")
    assert await invoke("locked") == "result"


async def test_upload_early_reply(ssh):
    ssh("""assert sys.stdin.buffer.readline() == b'{}\\n'
print('{}')""")
    assert await ArtifactHost(ALIASES).call("fixture", {}, b"x" * 2000000) == {}


# A relay outlives every wait below by far, so only our cleanup can end it in time.
RELAY_HOLD_S = 120


@pytest.fixture
async def relay(ssh, tmp_path):
    if sys.platform != "linux":
        pytest.skip("Linux subreaper required to collect the orphan")
    import ctypes

    prctl = ctypes.CDLL(None).prctl
    previous = ctypes.c_int()
    assert prctl(37, ctypes.byref(previous), 0, 0, 0) == 0
    assert prctl(36, 1, 0, 0, 0) == 0
    pid_file = tmp_path / "relay.pid"

    def start(*, detached=False, exit_parent=False):
        ssh(f"""
if os.fork() == 0:
    if {detached}:
        os.setsid()
    with open({str(pid_file)!r}, "w") as f:
        f.write(str(os.getpid()))
    time.sleep({RELAY_HOLD_S})
elif not {exit_parent}:
    time.sleep({RELAY_HOLD_S})
""")
        return pid_file

    try:
        yield start
    finally:
        try:
            if pid_file.exists():
                pid = int(pid_file.read_text())
                if os.waitpid(pid, os.WNOHANG) == (0, 0):
                    os.kill(pid, 9)
                    await assert_stopped(pid_file)
        except ChildProcessError:
            pass  # already collected
        finally:
            assert prctl(36, previous.value, 0, 0, 0) == 0


async def assert_stopped(pid_file):
    pid = int(pid_file.read_text())
    loop = asyncio.get_running_loop()
    until = loop.time() + 30
    while loop.time() < until:
        if os.waitpid(pid, os.WNOHANG)[0] == pid:
            return
        await asyncio.sleep(.01)
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        state = "unknown"
    pytest.fail(f"relay {pid} still running after 30 s (process state {state})")


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
async def test_exchange_limit(ssh, stream):
    ssh(f"sys.{stream}.write('x' * 33)")
    with pytest.raises(ValueError, match="capture limit"):
        await _bounded.exchange(("ssh",), timeout_s=5, stdout_limit=32, stderr_limit=32)


async def test_exchange_full_duplex(ssh):
    ssh("""sys.stdout.buffer.write(b'o'*500000)
sys.stderr.buffer.write(b'e'*500000)
assert sys.stdin.buffer.read() == b'i'*500000
sys.exit(3)""")
    result = await _bounded.exchange(("ssh",), timeout_s=10, request=b"i"*500000,
                                     stdout_limit=500000, stderr_limit=8, discard_stderr_excess=True)
    assert result == (3, b"o"*500000, b"e"*8)


async def test_exchange_reply_before_request_read(ssh):
    ssh("print('refused', flush=True); sys.exit(4)")
    result = await _bounded.exchange(("ssh",), timeout_s=10, request=b"r" * (2 * 1024 * 1024))
    assert result == (4, b"refused\n", b"")


async def test_exchange_spawn_error(ssh):
    with pytest.raises(FileNotFoundError):
        await _bounded.exchange(("ssh",), timeout_s=5)


async def test_exchange_cancellation(relay):
    pid_file = relay()
    task = asyncio.create_task(_bounded.exchange(("ssh",), timeout_s=10))
    try:
        for _ in range(300):
            if pid_file.exists() and pid_file.stat().st_size:
                break
            await asyncio.sleep(.01)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
    await assert_stopped(pid_file)


@pytest.mark.parametrize("exit_parent", [False, True])
async def test_exchange_deadline_stops_group(relay, exit_parent):
    pid_file = relay(exit_parent=exit_parent)
    with pytest.raises(asyncio.TimeoutError):
        await _bounded.exchange(("ssh",), timeout_s=.5)
    await assert_stopped(pid_file)


async def test_exchange_surviving_pipe_holder(relay):
    pid_file = relay(detached=True)  # the detached holder keeps the pipes open; cleanup must not wait for it
    before = asyncio.all_tasks()
    handles = len(os.listdir("/proc/self/fd"))
    loop = asyncio.get_running_loop()
    start = loop.time()
    with pytest.raises(asyncio.TimeoutError):
        await _bounded.exchange(("ssh",), timeout_s=.5)
    elapsed = loop.time() - start
    assert .5 <= elapsed < RELAY_HOLD_S / 2, f"the exchange ended after {elapsed:.1f} s"
    assert os.waitpid(int(pid_file.read_text()), os.WNOHANG) == (0, 0)
    assert not asyncio.all_tasks() - before
    # The holder keeps its ends of the pipes open; this process must not keep its own.
    until = loop.time() + 30
    while len(os.listdir("/proc/self/fd")) > handles:
        if loop.time() >= until:
            pytest.fail(f"{len(os.listdir('/proc/self/fd'))} handles still open after 30 s, {handles} before")
        await asyncio.sleep(.01)


@pytest.mark.parametrize("taken", [True, False])
async def test_collected_helper_group_number(monkeypatch, taken):
    signals = []

    def getpgid(pid):
        if taken:
            return pid
        raise ProcessLookupError(pid)

    monkeypatch.setattr(_bounded.os, "getpgid", getpgid)
    monkeypatch.setattr(_bounded.os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    async with _bounded.process_scope((sys.executable, "-c", "pass")) as proc:
        await proc.wait()
    assert signals == ([] if taken else [(proc.pid, _bounded.signal.SIGKILL)])


@pytest.mark.parametrize("site", [*SITES, "metadata", "terminate"])
async def test_helper_stops_relay(relay, site, monkeypatch):
    pid_file = relay(exit_parent=site == "task")
    monkeypatch.setattr(checkpoints, "GIT_TIMEOUT_S", .5)
    task = asyncio.create_task(invoke(site, .5))
    try:
        if site in ("skills", "probe", "terminate"):
            for _ in range(300):
                if pid_file.exists() and pid_file.stat().st_size:
                    break
                await asyncio.sleep(.01)
            task.cancel()
        done, _ = await asyncio.wait([task], timeout=5)
        assert done, "waiting for inherited pipes exceeded the cleanup grace"
        if site in ("skills", "probe", "terminate"):
            assert task.cancelled()
        elif site == "deploy":
            assert task.result() == {"error": "host_unreachable"}
        else:
            error = {"usage": UsageInvalid, "task": ValueError, "metadata": asyncio.TimeoutError}
            assert isinstance(task.exception(), error.get(site, AmbiguousOutcome))
        await assert_stopped(pid_file)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.wait([task], timeout=2)


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
async def test_task_output_limit(ssh, stream):
    ssh(f"sys.{stream}.write('x'*1048577)")
    with pytest.raises(ValueError, match="capture limit"):
        await invoke("task")
