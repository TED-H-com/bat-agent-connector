"""Remote usage fixtures execute shipped code locally; never launch SSH or contact hosts."""
from __future__ import annotations

import json
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest

from bat_agent_connector.errors import ConfigError
from bat_agent_connector.usage_adapters import UsageInvalid
from bat_agent_connector.usage_config import UsageConfig, parse_usage
from bat_agent_connector.usage_host import UsageHost, helper_source
from bat_agent_connector.usage_host_helper import REPLY_BYTES, VERSION, execute
from tests.test_api_v1 import daemon  # noqa: F401
from tests.test_resource_usage import append, claude_usage, codex_usage, read, ready  # noqa: F401


class LocalHost(UsageHost):
    def __init__(self):
        super().__init__({"example-node": "fixture-alias"}, timeout_s=10)
        self.offline = False
        self.reply = None

    def argv(self, source):
        if self.offline:
            raise UsageInvalid("host_unreachable")
        if self.reply is not None:
            return sys.executable, "-I", "-S", "-B", "-c", self.reply
        return sys.executable, "-I", "-S", "-B", "-c", helper_source(source)


@pytest.fixture
async def remote(ready):  # noqa: F811
    d, wid, source = ready
    source = replace(source, host="example-node")
    d.usage_collector.config = UsageConfig(10, (source,))
    d.usage_collector.remote = LocalHost()
    return d, wid, source


@pytest.mark.parametrize("adapter", ["codex-rollout-v1", "claude-transcript-v1"])
async def test_remote_collect_attribution_privacy_and_replayed_page(remote, adapter):
    d, wid, source = remote
    source = replace(source, adapter=adapter, quota_pool=None)
    d.usage_collector.config = UsageConfig(10, (source,))
    if adapter.startswith("claude"):
        source.path.write_text("")
        append(source.path, claude_usage(), claude_usage())
    else:
        append(source.path, codex_usage(), codex_usage())
    host = d.usage_collector.remote
    page = await host.read(source, {}, {})
    serialized = json.dumps(page)
    for private in ("PRIVATE", "content", "prompt", "cwd", str(source.path), source.session_id):
        assert private not in serialized
    # Replay exactly the same successful response, including after cursor advancement.
    host.reply = "import sys;sys.stdin.buffer.read();sys.stdout.write(" + repr(serialized) + ")"
    await d.usage_collector.collect_once()
    await d.usage_collector.collect_once()
    result = read(d, wid, buckets="day")
    row = result["rows"][0]
    assert row["observations"] == 1
    assert row["host"] == row["host_id"] == "example-node" and row["host_kind"] == "fleet_host"
    assert result["buckets"]["series"][0]["host"] == "example-node"
    assert row["metrics"]["total"]["value"] == (65 if adapter.startswith("claude") else 120)
    assert result["capabilities"]["remote_collection"] is True


async def test_remote_unreachable_retains_cursor_null_then_catches_up(remote):
    d, wid, source = remote
    append(source.path, codex_usage())
    await d.usage_collector.collect_once()
    saved = d.journal.db.execute("SELECT cursor FROM resource_usage_sources").fetchone()[0]
    host = d.usage_collector.remote
    host.offline = True
    append(source.path, codex_usage(2))
    await d.usage_collector.collect_once()
    result = read(d, wid, buckets="day")
    assert result["rows"][0]["status"] == "host_unreachable"
    assert result["rows"][0]["metrics"] is None and result["rows"][0]["observations"] is None
    assert result["buckets"]["series"] == [] and result["quota_pools"][0]["snapshot"] is None
    assert d.journal.db.execute("SELECT cursor FROM resource_usage_sources").fetchone()[0] == saved
    host.offline = False
    await d.usage_collector.collect_once()
    assert read(d, wid)["rows"][0]["metrics"]["total"]["value"] == 240


async def test_remote_host_binding_change_and_inflight_revocation(remote):
    d, wid, source = remote
    append(source.path, codex_usage())
    original = d.usage_collector.remote.read

    async def revoked(*args):
        page = await original(*args)
        d.usage_collector.config = UsageConfig(10, (replace(source, host="example-other"),))
        return page

    d.usage_collector.remote.read = revoked
    await d.usage_collector.collect_once()
    assert d.journal.db.execute("SELECT count(*) FROM resource_usage_samples").fetchone()[0] == 0
    d.usage_collector.remote.read = original
    d.usage_collector.config = UsageConfig(10, (source,))
    await d.usage_collector.collect_once()
    for changed in (replace(source, host="example-other"), replace(source, host_identity="changed")):
        d.usage_collector.config = UsageConfig(10, (changed,))
        await d.usage_collector.collect_once()
        row = read(d, wid)["rows"][0]
        assert row["status"] == "binding_changed" and row["metrics"] is None


async def test_remote_lease_loss_and_transport_rebind_before_commit(remote, monkeypatch):
    d, wid, source = remote
    append(source.path, codex_usage())
    host = d.usage_collector.remote
    original = host.read

    async def lose(*args):
        page = await original(*args)
        monkeypatch.setattr(d.journal, "owner_valid", lambda: False)
        return page

    host.read = lose
    await d.usage_collector.collect_once()
    assert d.journal.db.execute("SELECT count(*) FROM resource_usage_samples").fetchone()[0] == 0
    monkeypatch.setattr(d.journal, "owner_valid", lambda: True)

    async def rebind(*args):
        page = await original(*args)
        host.aliases[source.host] = "fixture-other"
        return page

    host.read = rebind
    await d.usage_collector.collect_once()
    assert d.journal.db.execute("SELECT count(*) FROM resource_usage_samples").fetchone()[0] == 0


async def test_remote_helper_refuses_symlink_and_unconfigured_path(remote):
    d, _wid, source = remote
    moved = source.path.with_suffix(".old")
    source.path.rename(moved)
    source.path.symlink_to(moved)
    with pytest.raises(UsageInvalid, match="unsafe_file"):
        await d.usage_collector.remote.read(source, {}, {})
    binding = {"path": str(moved), "adapter": source.adapter, "session_id": source.session_id}
    with pytest.raises(UsageInvalid, match="invalid_reply"):
        execute(binding, {"version": VERSION, "cursor": {}, "parser": {}, "path": "/tmp/unconfigured.jsonl"})


@pytest.mark.parametrize("body", ["not-json", "[]", '{"version":99}', '{"version":1,"error":"PRIVATE"}',
    '{"version":1,"cursor":{},"parser":{"prompt":"PRIVATE"},"samples":[],"quota":null,"status":"current"}'])
async def test_remote_malformed_reply_keeps_cursor(remote, body):
    d, wid, source = remote
    append(source.path, codex_usage())
    await d.usage_collector.collect_once()
    saved = d.journal.db.execute("SELECT cursor FROM resource_usage_sources").fetchone()[0]
    d.usage_collector.remote.reply = "import sys;sys.stdin.buffer.read();sys.stdout.write(" + repr(body) + ")"
    await d.usage_collector.collect_once()
    assert read(d, wid)["rows"][0]["status"] == "invalid_reply"
    assert d.journal.db.execute("SELECT cursor FROM resource_usage_sources").fetchone()[0] == saved


async def test_remote_oversized_reply_and_timeout(remote):
    d, wid, _source = remote
    host = d.usage_collector.remote
    host.reply = f"import sys;sys.stdin.buffer.read();sys.stdout.buffer.write(b'x'*{REPLY_BYTES + 1})"
    await d.usage_collector.collect_once()
    assert read(d, wid)["rows"][0]["status"] == "invalid_reply"
    host.reply = "import time;time.sleep(5)"
    host.timeout_s = .05
    await d.usage_collector.collect_once()
    assert read(d, wid)["rows"][0]["status"] == "host_unreachable"


async def test_remote_bounded_pages_and_conservative_coverage(remote, monkeypatch):
    d, _wid, source = remote
    append(source.path, codex_usage())
    # The helper ships the reader source unchanged: >2000 lines requires a second cycle.
    append(source.path, *([{}] * 2000), codex_usage(2))
    monkeypatch.setattr("bat_agent_connector.usage_collector.now", lambda: "2026-10-01T00:00:00.000+00:00")
    await d.usage_collector.collect_once()
    row = d.journal.db.execute("SELECT * FROM resource_usage_sources").fetchone()
    assert row["status"] == "catching_up"
    assert json.loads(row["cursor"])["coverage_at"] == "2026-10-01T00:00:00.000+00:00"
    await d.usage_collector.collect_once()
    assert d.journal.db.execute("SELECT status FROM resource_usage_sources").fetchone()[0] == "current"
    assert d.journal.db.execute("SELECT count(*) FROM resource_usage_samples").fetchone()[0] == 2


def test_remote_config_validation_and_host_scoped_duplicates(tmp_path):
    entry = {"source_id": "coding", "workspace_id": "ws_" + "1" * 32, "adapter": "codex-rollout-v1",
             "path": str(tmp_path / "example.jsonl"), "session_id": "example-session", "host": "example-node"}
    hosts = {"example-node": SimpleNamespace(name="example-node", url="wss://example.invalid",
        fingerprint="a" * 64, profile_id="default")}
    for host in (None, [], "unknown"):
        with pytest.raises(ConfigError, match="configured fleet host"):
            parse_usage({"usage": {"sources": [{**entry, "host": host}]}}, hosts)
    first = parse_usage({"usage": {"sources": [entry]}}, hosts).sources[0]
    hosts["example-node"].fingerprint = "b" * 64
    second = parse_usage({"usage": {"sources": [entry]}}, hosts).sources[0]
    assert first.binding != second.binding
    local = {k: v for k, v in entry.items() if k != "host"}
    local["source_id"] = "central"
    assert len(parse_usage({"usage": {"sources": [entry, local]}}, hosts).sources) == 2
    with pytest.raises(ConfigError):
        parse_usage({"usage": {"sources": [{**entry, "path": "~/example.jsonl"}]}}, hosts)


def test_ssh_is_pinned_noninteractive_fixed_helper(remote):
    _d, _wid, source = remote
    argv = UsageHost({source.host: "fixture-alias"}).argv(source)
    assert argv[:-1] == ("ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                        "-o", "ConnectTimeout=10", "fixture-alias")
    assert argv[-1].startswith("python3 -I -S -B -c ")
    for alias in ("-option", "two words", ""):
        with pytest.raises(UsageInvalid, match="host_unreachable"):
            UsageHost({source.host: alias}).argv(source)


@pytest.mark.parametrize("target", ["sample", "parser", "quota", "cursor"])
async def test_remote_rejects_extra_private_fields_in_valid_reply(remote, target):
    d, wid, source = remote
    append(source.path, codex_usage())
    host = d.usage_collector.remote
    page = await host.read(source, {}, {})
    if target == "sample":
        page["samples"][0]["content"] = "PRIVATE"
    elif target == "quota":
        page["quota"] = {"observed_at": page["samples"][0]["at"], "limit_id": "codex", "windows": [], "account": "PRIVATE"}
    else:
        page[target]["prompt"] = "PRIVATE"
    host.reply = "import sys;sys.stdin.buffer.read();sys.stdout.write(" + repr(json.dumps(page)) + ")"
    await d.usage_collector.collect_once()
    assert read(d, wid)["rows"][0]["status"] == "invalid_reply"
    assert "PRIVATE" not in "\n".join(d.journal.db.iterdump())
    assert d.journal.db.execute("SELECT cursor FROM resource_usage_sources").fetchone()[0] == "{}"


async def test_remote_quota_snapshot_is_allowlisted(remote):
    from datetime import datetime, timezone

    d, wid, source = remote
    rate = {"limit_id": "codex", "primary": {"used_percent": 25, "window_minutes": 300,
        "resets_at": int(datetime.now(timezone.utc).timestamp()) + 1000}, "credits": {"account": "PRIVATE"}}
    append(source.path, codex_usage(rate_limits=rate))
    await d.usage_collector.collect_once()
    pools = read(d, wid)["quota_pools"]
    assert pools[0]["snapshot"]["windows"][0]["used_percent"] == 25
    assert "PRIVATE" not in json.dumps(pools)


async def test_remote_alias_change_cannot_transfer_history(remote):
    d, wid, source = remote
    append(source.path, codex_usage())
    await d.usage_collector.collect_once()
    d.usage_collector.remote.aliases[source.host] = "fixture-other"
    await d.usage_collector.collect_once()
    row = read(d, wid)["rows"][0]
    assert row["status"] == "binding_changed" and row["metrics"] is None


@pytest.mark.parametrize("fence", ["lease", "alias", "transport", "withdrawal"])
async def test_remote_commit_fence_preserves_next_source(remote, monkeypatch, fence):
    d, wid, first = remote
    second = replace(first, source_id="second", host=None, path=first.path.with_name("next.jsonl"),
                     session_id="next-session")
    append(first.path, codex_usage())
    append(second.path, {"type": "session_meta", "payload": {"id": second.session_id}}, codex_usage(2))
    collector = d.usage_collector
    revoked = replace(first, source_id="revoked", host="another-node")
    sources = (first, revoked, second) if fence == "withdrawal" else (first, second)
    collector.config = UsageConfig(10, sources)
    host = collector.remote
    original = host.read

    async def change_before_commit(*args):
        assert args[0] == first, "A revoked source must not be read"
        page = await original(*args)
        if fence == "lease":
            # Only the commit check fails. The next read must check ownership anew.
            checks = iter([False, True, True])
            monkeypatch.setattr(d.journal, "owner_valid", lambda: next(checks))
        elif fence == "alias":
            host.aliases[first.host] = "other-alias"
        elif fence == "transport":
            collector.remote = LocalHost()
        else:
            collector.config = UsageConfig(10, (second,))
        return page

    host.read = change_before_commit
    await collector.collect_once()
    rows = d.journal.db.execute("SELECT source_id FROM resource_usage_sources").fetchall()
    assert [row[0] for row in rows] == [second.source_id]
    row = next(row for row in read(d, wid)["rows"] if row["source_id"] == second.source_id)
    assert row["metrics"]["total"]["value"] == 240


def test_remote_grant_uses_posix_paths(monkeypatch):
    from pathlib import PurePosixPath, PureWindowsPath

    from bat_agent_connector import usage_config

    monkeypatch.setattr(usage_config, "Path", PureWindowsPath)
    path = r"/srv/usage/Team\..\session.jsonl"
    entry = {"source_id": "coding", "workspace_id": "ws_" + "1" * 32, "adapter": "codex-rollout-v1",
             "path": path, "session_id": "example-session", "host": "example-node"}
    hosts = {"example-node": SimpleNamespace(name="example-node", url="wss://example.invalid",
                                            fingerprint="a" * 64, profile_id="default")}
    source = parse_usage({"usage": {"sources": [entry]}}, hosts).sources[0]
    assert source.path == PurePosixPath(path)
    assert repr(path) in helper_source(source)
    with pytest.raises(ConfigError):
        parse_usage({"usage": {"sources": [{**entry, "path": "/srv/../session.jsonl"}]}}, hosts)


def test_local_binding_and_page_bytes_without_host(tmp_path, ready):  # noqa: F811
    from hashlib import sha256

    from bat_agent_connector.usage_collector import read_page

    path = tmp_path / "usage.jsonl"
    path.write_bytes(b'{"type":"assistant","timestamp":"2026-10-01T00:00:00Z","sessionId":"test",'
                     b'"message":{"id":"example","usage":{"input_tokens":10,"output_tokens":5}}}\n')
    entry = {"source_id": "local", "workspace_id": "ws_" + "1" * 32, "adapter": "claude-transcript-v1",
             "path": str(path), "session_id": "test"}
    source = parse_usage({"usage": {"sources": [entry]}}).sources[0]
    binding = ["local", entry["workspace_id"], "claude-transcript-v1", str(path), "test", "unassigned", None]
    assert ready[0].usage_collector.binding(source) == source.binding == sha256(json.dumps(binding).encode()).hexdigest()
    page = read_page(source, {}, {})
    info = path.stat()
    assert page["cursor"].pop("identity") == [info.st_dev, info.st_ino]
    # The serialized page is stable apart from the file identity.
    assert sha256(json.dumps(page).encode()).hexdigest() == (
        "03e18dd1d6410558075e8624fb1fd973cba9f3c24dfebe7cc2e46b6113c5fbff")


def test_remote_command_argument_budget(remote):
    _d, _wid, source = remote
    argv = UsageHost({source.host: "fixture-alias"}).argv(source)
    for index, arg in enumerate(argv):
        size = len(arg.encode("utf-8"))
        assert size <= 96 * 1024, f"SSH argument {index} is {size} bytes, exceeding the 96 KiB limit"


def test_remote_command_is_self_contained(remote):
    import shlex

    from bat_agent_connector import hidden_process
    from bat_agent_connector.usage_host_helper import validate

    _d, _wid, source = remote
    append(source.path, codex_usage())
    command = shlex.split(UsageHost({source.host: "fixture-alias"}).argv(source)[-1])
    assert command[:-1] == ["python3", "-I", "-S", "-B", "-c"]
    request = json.dumps({"version": VERSION, "cursor": {}, "parser": {}}).encode()
    result = hidden_process.run(command, input=request, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    page = validate(json.loads(result.stdout))
    assert page["samples"][0]["metrics"]["total"] == 120


async def test_remote_unsupported_python_is_unreachable(remote):
    d, wid, source = remote
    host = d.usage_collector.remote
    host.reply = "import sys; sys.version_info = (3, 9, 0)\n" + helper_source(source)
    await d.usage_collector.collect_once()
    row = read(d, wid)["rows"][0]
    assert row["status"] == "host_unreachable" and row["metrics"] is None


async def test_remote_banner_does_not_count_toward_reply(remote):
    d, _wid, source = remote
    append(source.path, codex_usage())
    host = d.usage_collector.remote
    host.reply = "import sys; sys.stderr.buffer.write(b'x' * 1048576)\n" + helper_source(source)
    page = await host.read(source, {}, {})
    assert page["samples"][0]["metrics"]["total"] == 120


async def test_remote_stdout_limit_includes_json_whitespace(remote):
    d, _wid, source = remote
    host = d.usage_collector.remote
    page = await host.read(source, {}, {})
    reply = json.dumps(page).encode()
    for length in (REPLY_BYTES, REPLY_BYTES + 1):
        host.reply = (f"import sys; sys.stdin.buffer.read(); sys.stdout.buffer.write({reply!r}.ljust({length}))")
        if length == REPLY_BYTES:
            assert await host.read(source, {}, {}) == page
        else:
            with pytest.raises(UsageInvalid, match="invalid_reply"):
                await host.read(source, {}, {})


async def test_remote_stderr_drain_obeys_deadline(remote, monkeypatch):
    import asyncio

    from bat_agent_connector import hidden_process

    spawn = hidden_process.create_subprocess_exec
    child = None

    async def capture(*args, **kwargs):
        nonlocal child
        child = await spawn(*args, **kwargs)
        return child

    monkeypatch.setattr(hidden_process, "create_subprocess_exec", capture)

    d, _wid, source = remote
    host = d.usage_collector.remote
    host.reply = "import sys\nwhile True: sys.stderr.buffer.write(b'x' * 65536)"
    host.timeout_s = 0.5
    with pytest.raises(UsageInvalid, match="host_unreachable"):
        await asyncio.wait_for(host.read(source, {}, {}), 5)
    assert child.returncode is not None
    assert child.stdout.at_eof() and child.stderr.at_eof()


@pytest.mark.skipif(sys.platform != "linux", reason="uses Linux child subreaping to wait for the orphan")
@pytest.mark.parametrize(("inherit_stdout", "oversized"), [(False, False), (True, False), (True, True)])
async def test_remote_inherited_pipes_cannot_hold_up_cleanup(remote, tmp_path, inherit_stdout, oversized):
    import asyncio
    import ctypes
    import os
    import signal

    d, _wid, source = remote
    host = d.usage_collector.remote
    host.timeout_s = 1
    pid_file = tmp_path / "relay.pid"
    host.reply = f"""
import subprocess, sys, time
from pathlib import Path
relay = subprocess.Popen([sys.executable, '-I', '-S', '-B', '-c', 'import time; time.sleep(60)'],
                         start_new_session=True, stdout=None if {inherit_stdout} else subprocess.DEVNULL)
Path({str(pid_file)!r}).write_text(str(relay.pid))
if {oversized}:
    sys.stdout.buffer.write(b'x' * {REPLY_BYTES + 1})
    sys.stdout.buffer.flush()
time.sleep(60)
"""
    # Adopt the relay when its parent is killed, even in containers without an init reaper.
    prctl = ctypes.CDLL(None).prctl
    set_subreaper, get_subreaper = 36, 37
    previous = ctypes.c_int()
    assert prctl(get_subreaper, ctypes.byref(previous), 0, 0, 0) == 0
    assert prctl(set_subreaper, 1, 0, 0, 0) == 0
    try:
        with pytest.raises(UsageInvalid, match="invalid_reply" if oversized else "host_unreachable"):
            await asyncio.wait_for(host.read(source, {}, {}), 10)
        pid = int(pid_file.read_text())
        assert os.waitpid(pid, os.WNOHANG) == (0, 0)
    finally:
        try:
            if pid_file.exists():
                pid = int(pid_file.read_text())
                os.kill(pid, signal.SIGKILL)
                while os.waitpid(pid, os.WNOHANG) == (0, 0):
                    await asyncio.sleep(0.01)
        finally:
            assert prctl(set_subreaper, previous.value, 0, 0, 0) == 0


async def test_missing_alias_collects_only_other_sources(remote):
    from unittest.mock import AsyncMock

    d, wid, source = remote
    collector = d.usage_collector
    local = replace(source, source_id="local", host=None)
    collector.config = UsageConfig(10, (source, local))
    collector.remote.aliases.clear()
    collector.remote.read = AsyncMock(side_effect=UsageInvalid("host_unreachable"))
    append(source.path, codex_usage())
    await collector.collect_once()
    stored = d.journal.db.execute("SELECT source_id FROM resource_usage_sources").fetchall()
    assert [row[0] for row in stored] == [local.source_id]
    collector.remote.read.assert_not_awaited()
    rows = {row["source_id"]: row for row in read(d, wid)["rows"]}
    assert rows[source.source_id]["status"] == "host_unreachable"
    assert rows[source.source_id]["checked_at"] is None
    assert rows[local.source_id]["status"] == "current"


async def test_adding_first_alias_starts_existing_source_id(remote):
    d, wid, source = remote
    collector = d.usage_collector
    alias = collector.remote.aliases.pop(source.host)
    append(source.path, codex_usage())
    collector.remote.offline = True
    await collector.collect_once()
    collector.remote.aliases[source.host] = alias
    collector.remote.offline = False
    await collector.collect_once()
    row = read(d, wid)["rows"][0]
    assert row["status"] == "current" and row["observations"] == 1
    stored = d.journal.db.execute("SELECT binding FROM resource_usage_sources").fetchone()
    assert stored["binding"] == collector.binding(source)


async def test_restoring_alias_resumes_withheld_history(remote):
    from unittest.mock import AsyncMock

    d, wid, source = remote
    collector = d.usage_collector
    append(source.path, codex_usage())
    await collector.collect_once()
    sql = "SELECT cursor, parser, checked_at FROM resource_usage_sources"
    saved = d.journal.db.execute(sql).fetchone()
    alias = collector.remote.aliases.pop(source.host)
    collector.remote.read = AsyncMock(wraps=collector.remote.read)
    append(source.path, codex_usage(2))
    await collector.collect_once()
    row = read(d, wid)["rows"][0]
    assert row["status"] == "binding_changed" and row["metrics"] is None
    assert row["observations"] is None and row["checked_at"] is None
    assert d.journal.db.execute(sql).fetchone() == saved
    collector.remote.read.assert_not_awaited()
    collector.remote.aliases[source.host] = alias
    await collector.collect_once()
    collector.remote.read.assert_awaited_once_with(source, json.loads(saved["cursor"]), json.loads(saved["parser"]))
    row = read(d, wid)["rows"][0]
    assert row["status"] == "current" and row["observations"] == 2
    assert row["metrics"]["total"]["value"] == 240


@pytest.mark.parametrize("failure", ["host_unreachable", "invalid_reply"])
async def test_remote_failure_scope_lasts_one_cycle(remote, failure):
    d, wid, first = remote
    collector = d.usage_collector
    host = collector.remote
    host.aliases["example-other"] = "other-alias"
    sources = [first]
    append(first.path, codex_usage())
    for name, location in (("second", first.host), ("third", first.host),
                           ("healthy", "example-other"), ("local", None)):
        source = replace(first, source_id=name, path=first.path.with_name(name + ".jsonl"),
                         session_id=name, host=location)
        append(source.path, {"type": "session_meta", "payload": {"id": name}}, codex_usage())
        sources.append(source)
    collector.config = UsageConfig(10, tuple(sources))
    await collector.collect_once()

    def stored():
        return {r["source_id"]: r for r in d.journal.db.execute("SELECT * FROM resource_usage_sources")}

    before = stored()
    for source in sources:
        append(source.path, codex_usage(2))
    attempts = []
    original = host.read

    async def fail_one(source, cursor, parser):
        attempts.append(source.source_id)
        if source.host == first.host and (failure == "host_unreachable" or source == first):
            raise UsageInvalid(failure)
        return await original(source, cursor, parser)

    host.read = fail_one
    await collector.collect_once()
    failed = sources[:3] if failure == "host_unreachable" else [first]
    assert attempts == ([first.source_id, "healthy"] if failure == "host_unreachable"
                        else [first.source_id, "second", "third", "healthy"])
    after = stored()
    rows = {row["source_id"]: row for row in read(d, wid)["rows"]}
    for source in sources:
        key = source.source_id
        if source in failed:
            assert after[key]["status"] == rows[key]["status"] == failure
            assert after[key]["checked_at"] > before[key]["checked_at"]
            assert after[key]["checked_at"] == after[first.source_id]["checked_at"]
            for field in ("cursor", "parser", "successful_at"):
                assert after[key][field] == before[key][field]
        else:
            assert rows[key]["status"] == "current" and rows[key]["observations"] == 2
    attempts.clear()
    await collector.collect_once()
    assert attempts.count(first.source_id) == 1
