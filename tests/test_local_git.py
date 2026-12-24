"""Git on this computer: the fixed shell, environment, deadlines, outcomes and the readiness probe."""
from __future__ import annotations

import asyncio
import contextlib
import math
import os
import shutil
import sys

import pytest

from bat_agent_connector import _bounded, checkpoints, host_git, local_git
from bat_agent_connector import redact as redaction
from bat_agent_connector.config import parse_config
from bat_agent_connector.operations import AmbiguousOutcome

# Git on this computer runs only on Linux; elsewhere these tests are skipped (the Python suite's CI runs on Linux).
linux = pytest.mark.skipif(sys.platform != "linux", reason="Git on this computer runs only on Linux")
BASE = {"url": "wss://127.0.0.1:9876/", "fingerprint": "aa" * 32, "token_ref": "env:FIXTURE_TOKEN"}


def runner(missing=()):
    local_git._CACHE[(sys.platform, local_git.PATH)] = list(missing)
    return host_git.HostGitRunner(parse_config({"hosts": {"fixture": {**BASE, "git": "local"}}}), {})


def no_spawn(monkeypatch):
    @contextlib.asynccontextmanager
    async def scope(*args, **kwargs):
        raise AssertionError("nothing may start")
        yield
    monkeypatch.setattr(_bounded, "process_scope", scope)
    monkeypatch.setattr(local_git, "process_scope", scope)


def recorded_groups(monkeypatch):
    groups = []
    original = _bounded.process_scope
    @contextlib.asynccontextmanager
    async def scope(*args, **kwargs):
        async with original(*args, **kwargs) as proc:
            groups.append(proc.pid)
            yield proc
    monkeypatch.setattr(_bounded, "process_scope", scope)
    monkeypatch.setattr(checkpoints, "process_scope", scope)
    return groups


def gone(group):
    with pytest.raises(ProcessLookupError):
        os.killpg(group, 0)
    return True


@linux
async def test_environment_is_a_fixed_allowlist(local_git_isolation, monkeypatch, tmp_path):
    monkeypatch.setattr(local_git, "environment", local_git_isolation)  # production, with this test's HOME
    kept = {"HOME": str(tmp_path), "USER": "fixture-user", "LOGNAME": "fixture-user", "SSH_AUTH_SOCK": "/x/agent",
            "XDG_RUNTIME_DIR": "/x/run", "XDG_CONFIG_HOME": str(tmp_path / ".config"), "TMPDIR": str(tmp_path),
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/x/bus", "https_proxy": "http://proxy.invalid:3128",
            "NO_PROXY": "localhost"}
    dropped = {"GIT_DIR": "/x/repo/.git", "GIT_CONFIG_PARAMETERS": "'core.hookspath'='/x'", "PYTHONPATH": "/x",
               "PYTHONSTARTUP": "/x/start.py", "BASH_ENV": "/x/env", "ENV": "/x/env", "LD_PRELOAD": "",
               "LD_LIBRARY_PATH": "/x", "CDPATH": "/x", "GIT_ASKPASS": "/x/ask", "SSH_ASKPASS": "/x/ask",
               "DISPLAY": ":9", "LC_CTYPE": "C.UTF-8", "BATC_TEST_TOKEN": "fixture"}
    for name, value in {**kept, **dropped}.items():
        monkeypatch.setenv(name, value)
    out = await runner().run("fixture", "env")
    child = dict(line.split("=", 1) for line in out.splitlines())
    shell = {"PWD", "OLDPWD", "SHLVL", "_"}  # set by the shell itself
    assert {name: child[name] for name in kept} == kept
    assert {name: child.get(name) for name in ("PATH", "LC_ALL", "LANG", "PYTHONNOUSERSITE", "GIT_TERMINAL_PROMPT")} == {
        "PATH": "/usr/local/bin:/usr/bin:/bin", "LC_ALL": "C", "LANG": "C", "PYTHONNOUSERSITE": "1",
        "GIT_TERMINAL_PROMPT": "0"}
    assert not set(child) & set(dropped)
    assert set(child) - shell <= set(local_git.PASSED) | {"PATH", *local_git.FIXED}


@linux
async def test_script_is_the_shell_argument_and_starts_at_the_root():
    out = await runner().run("fixture", "# fixture-readback-marker\necho \"$0\"; pwd; ps -o args= -p $$")
    shell, cwd, args = out.split("\n", 2)
    assert (shell, cwd) == ("/bin/sh", "/")
    assert args.startswith("/bin/sh -c ") and "fixture-readback-marker" in args


@pytest.mark.parametrize("deadline", [0, -1, math.nan, math.inf, -math.inf, True, "5"])
async def test_invalid_deadline_is_refused_before_anything_starts(monkeypatch, deadline):
    no_spawn(monkeypatch)
    with pytest.raises(ValueError, match="positive finite deadline"):
        await local_git.LocalGitRunner().run("echo never", deadline)


async def test_missing_deadline_uses_the_git_default(monkeypatch):
    calls = []
    async def run(argv, timeout_s, **kwargs):
        calls.append((argv, timeout_s, kwargs["cwd"], kwargs["stdin"]))
        return "done"
    monkeypatch.setattr(checkpoints, "_run", run)
    assert await local_git.LocalGitRunner().run("echo done") == "done"
    assert calls == [(("/bin/sh", "-c", "echo done"), checkpoints.GIT_TIMEOUT_S, "/", _bounded.DEVNULL)]


@linux
async def test_missing_shell_is_a_missing_helper(monkeypatch, tmp_path):
    monkeypatch.setattr(local_git, "SHELL", str(tmp_path / "no-shell"))
    with pytest.raises(host_git.GitRunnerUnavailable) as error:
        await runner().run("fixture", "echo never")
    assert error.value.reason == "local_git_tools_missing" and error.value.details == {"missing_helpers": ["sh"]}
    assert await local_git.probe() == ["sh"]


@linux
async def test_script_over_the_argument_limit_fails_before_launch():
    with pytest.raises(checkpoints.GitCommandFailed, match="argument limit"):
        await runner().run("fixture", "#" + "x" * 140_000)


@linux
async def test_output_over_the_capture_limit_is_ambiguous():
    with pytest.raises(AmbiguousOutcome, match="capture limit"):
        await runner().run("fixture", "head -c 1100000 /dev/zero")


@linux
async def test_nonzero_exit_is_definitive_and_redacted(monkeypatch):
    monkeypatch.setattr(redaction, "_secrets", {"fixture-secret-value"})
    with pytest.raises(checkpoints.GitCommandFailed) as error:  # 255 is an ordinary failure on this computer
        await runner().run("fixture", "echo 'refused fixture-secret-value' >&2; exit 255")
    assert str(error.value) == "refused <redacted>"


@linux
async def test_timeout_kills_the_process_group(monkeypatch):
    groups = recorded_groups(monkeypatch)
    with pytest.raises(AmbiguousOutcome, match="timed out"):
        await runner().run("fixture", "exec sleep 600", 1)
    assert len(groups) == 1 and gone(groups[0])


@linux
async def test_cancellation_kills_the_process_group(monkeypatch, tmp_path):
    groups = recorded_groups(monkeypatch)
    fifo = tmp_path / "started"
    os.mkfifo(fifo)
    fd = os.open(fifo, os.O_RDWR)  # never blocks, and the script can open the other end at any time
    try:
        task = asyncio.create_task(runner().run("fixture", f"echo $$ > '{fifo}'; exec sleep 600"))
        reader = asyncio.ensure_future(asyncio.to_thread(os.read, fd, 64))
        await asyncio.wait({task, reader}, return_when=asyncio.FIRST_COMPLETED)
        if not reader.done():  # the script ended before it started: release the reader, then say why
            os.write(fd, b"\n")
            await reader
            task.result()
            pytest.fail("the script ended before it started")
        started = reader.result()
    finally:
        os.close(fd)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The shell may run before the context manager has yielded the process.
    assert groups in ([], [int(started)])
    assert gone(int(started))


@linux
async def test_cancel_while_attaching_pipes_reaps_the_group(monkeypatch):
    launched = asyncio.get_running_loop().create_future()
    release = asyncio.Event()
    spawn = _bounded.hidden_process.create_subprocess_exec

    async def delayed(*args, **kwargs):
        proc = await spawn(*args, **kwargs)
        launched.set_result(proc.pid)
        await release.wait()
        return proc

    monkeypatch.setattr(_bounded.hidden_process, "create_subprocess_exec", delayed)
    task = asyncio.create_task(runner().run("fixture", "exec sleep 600"))
    group = await asyncio.wait_for(launched, 10)
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert gone(group)


@linux
@pytest.mark.parametrize("allowed", [True, False])
async def test_locked_exchange_checks_between_lock_and_proceed(monkeypatch, tmp_path, allowed):
    groups = recorded_groups(monkeypatch)
    marker = tmp_path / "proceeded"
    checks = []
    async def check():
        checks.append(marker.exists())
        if not allowed:
            raise RuntimeError("consumer changed")
    script = f"""printf '{{"locked": true}}\\n'; read reply; echo "$reply" > '{marker}'; echo done"""
    token = checkpoints._LOCKED_CHECK.set(check)
    try:
        if allowed:
            assert await runner().run("fixture", script) == "done"
            assert marker.read_text() == '{"proceed": true}\n'
        else:
            with pytest.raises(RuntimeError, match="consumer changed"):
                await runner().run("fixture", script)
            assert not marker.exists()
    finally:
        checkpoints._LOCKED_CHECK.reset(token)
    assert checks == [False] and gone(groups[0])


@linux
async def test_ready_host_runs_git_here():
    assert (await runner().run("fixture", "git --version")).startswith("git version ")


# ------------------------------------------------------------------ readiness probe
@linux
def test_probe_finds_every_helper_on_this_computer():
    assert local_git.readiness(refresh=True) == []
    assert local_git.cached() == []


def tools_without(tmp_path, name, shims=()):
    tools = tmp_path / "tools"
    tools.mkdir()
    for tool in local_git.TOOLS:
        if tool != name:
            (tools / tool).symlink_to(shutil.which(tool, path=local_git.PATH))
    for tool, text in shims:
        (tools / tool).unlink(missing_ok=True)
        (tools / tool).write_text("#!/bin/sh\n" + text)
        (tools / tool).chmod(0o755)
    return str(tools)


@linux
@pytest.mark.parametrize("name,missing", [("flock", ["flock"]), ("ps", ["ps"]), ("awk", ["awk"]),
                                          ("python3", ["python3>=3.10"]), ("git", ["git>=2.32"])])
async def test_probe_names_the_missing_helper_and_nothing_runs(monkeypatch, tmp_path, name, missing):
    monkeypatch.setattr(local_git, "PATH", tools_without(tmp_path, name))
    config = parse_config({"hosts": {"fixture": {**BASE, "git": "local"}}})
    await host_git.prepare_readiness(config, refresh=True)
    composite = host_git.HostGitRunner(config, {})
    assert composite.status("fixture") == {"available": False, "reason": "local_git_tools_missing",
                                           "details": {"missing_helpers": missing}}
    no_spawn(monkeypatch)
    with pytest.raises(host_git.GitRunnerUnavailable) as error:
        await composite.run("fixture", "echo never")
    assert error.value.details == {"missing_helpers": missing}


@linux
def test_probe_names_versions_below_the_floor(monkeypatch, tmp_path):
    shims = [("git", 'echo "git version 2.31.9"\n'), ("python3", "echo 3.9\n")]
    monkeypatch.setattr(local_git, "PATH", tools_without(tmp_path, None, shims))
    assert local_git.readiness(refresh=True) == ["git>=2.32", "python3>=3.10"]


@linux
@pytest.mark.parametrize("script", ["exec sleep 600", "head -c 70000 /dev/zero; echo; echo end", "echo missing"])
def test_unfinished_or_unreadable_probe_names_the_probe(monkeypatch, script):
    monkeypatch.setattr(local_git, "PROBE", script)
    monkeypatch.setattr(local_git, "PROBE_TIMEOUT_S", 0.5)
    assert local_git.readiness(refresh=True) == ["probe"]


def test_probe_output_is_parsed_exactly():
    assert local_git.parse("git git version 2.32.0\npython3 3.10\nreadback\nend") == []
    assert local_git.parse("git git version 2.53.0.vfs.1\npython3 3.14\nreadback\nend") == []
    assert local_git.parse("missing flock\nmissing git\npython3 3.12\nreadback\nend") == ["flock", "git>=2.32"]
    assert local_git.parse("git git version 2.40.1\npython3 3.12\nend") == ["ps"]
    assert local_git.parse("git git version 2.40.1\npython3 3.12\nreadback") == ["probe"]
    assert local_git.parse("") == ["probe"]
