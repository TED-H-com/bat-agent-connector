"""Local transport readiness, frozen intent and exact legacy SSH identity."""
from __future__ import annotations

import asyncio
import copy
import json
import sys
import threading
from types import SimpleNamespace

import pytest

from bat_agent_connector import api_auth, checkpoints, host_git, local_git
from bat_agent_connector import worktree_merge_operations as merge
from bat_agent_connector.config import parse_config
from bat_agent_connector.operations import ActionDef, AmbiguousOutcome, NeedsAttention, OperationService
from bat_agent_connector.task_journal import Journal

BASE = {"url": "wss://127.0.0.1:9876/", "fingerprint": "aa" * 32, "token_ref": "env:FIXTURE_TOKEN"}
GOLDEN = "0e3cc495ea380b792522b4be1296e22c8a6effe5fb8df967d9e2e96f10bec574"


def config(mode="ssh"):
    return parse_config({"hosts": {"fixture": {**BASE, "git": mode}}})


def test_binding_ddl_is_idempotent_without_a_data_step(tmp_path):
    journal = Journal(tmp_path / "bindings.sqlite3")
    try:
        version = journal.db.execute("PRAGMA user_version").fetchone()[0]
        host_git.install(journal)
        snapshot = list(journal.db.iterdump())
        host_git.install(journal)
        assert list(journal.db.iterdump()) == snapshot
        assert journal.db.execute("PRAGMA user_version").fetchone()[0] == version
    finally:
        journal.close()


def ready(monkeypatch, missing=()):
    """A finished readiness probe, without starting one."""
    monkeypatch.setitem(local_git._CACHE, (sys.platform, local_git.PATH), list(missing))


@pytest.mark.parametrize("mode,alias,expected", [("ssh", "fixture-bat", True), ("ssh", "", False),
                                                ("local", "fixture-bat", "linux"), ("local", "", "linux")])
def test_logical_host_dispatch(monkeypatch, mode, alias, expected):
    ready(monkeypatch)
    runner = host_git.HostGitRunner(config(mode), {"fixture": alias, "unknown": "fixture-other"})
    # Git on this computer runs only on Linux; an alias never makes a local host available elsewhere.
    assert runner.available("fixture") is (sys.platform == expected if expected == "linux" else expected)
    assert not runner.available("unknown")
    assert not runner.available("127.0.0.1")
    assert runner.aliases == {"fixture": alias, "unknown": "fixture-other"}


@pytest.mark.parametrize("platform,reason,details", [
    ("darwin", "local_git_not_enabled", {}), ("win32", "local_git_platform_unsupported", {}),
    ("linux", "local_git_tools_missing", {"missing_helpers": ["flock", "git>=2.32"]})])
async def test_local_refuses_before_any_process_and_never_uses_alias(monkeypatch, platform, reason, details):
    monkeypatch.setattr(host_git.sys, "platform", platform)
    if platform == "linux":
        ready(monkeypatch, ["flock", "git>=2.32"])
    calls = []
    async def spawn(*args, **kwargs):
        calls.append(args)
        raise AssertionError("local dispatch must not spawn")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    runner = host_git.HostGitRunner(config("local"), {"fixture": "fixture-bat"})
    assert runner.status("fixture") == {"available": False, "reason": reason, "details": details}
    for _ in range(3):
        assert not runner.available("fixture")
        with pytest.raises(host_git.GitRunnerUnavailable) as error:
            await runner.run("fixture", "must never execute", 25)
        assert error.value.code == "GIT_RUNNER_UNAVAILABLE"
        assert error.value.reason == reason and error.value.details == details
    assert calls == []


async def test_ssh_delegates_script_deadline_and_exception_unchanged(monkeypatch):
    calls = []
    async def run(argv, timeout_s):
        calls.append((argv, timeout_s))
        if len(calls) == 2:
            raise AmbiguousOutcome("fixture lost reply")
        return "exact structured bytes"
    monkeypatch.setattr(checkpoints, "_run", run)
    runner = host_git.HostGitRunner(config(), {"fixture": "fixture-bat"})
    assert await runner.run("fixture", "printf 'fixture'", 25) == "exact structured bytes"
    with pytest.raises(AmbiguousOutcome):
        await runner.run("fixture", "printf 'fixture'", 60)
    assert calls == [(("ssh", "-o", "BatchMode=yes", "fixture-bat", "sh -lc 'printf '\"'\"'fixture'\"'\"''"), 25),
                     (("ssh", "-o", "BatchMode=yes", "fixture-bat", "sh -lc 'printf '\"'\"'fixture'\"'\"''"), 60)]


async def test_unknown_host_refuses_before_process(monkeypatch):
    async def spawn(*args, **kwargs):
        raise AssertionError("unknown host must not spawn")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    runner = host_git.HostGitRunner(config(), {"unknown": "fixture-other"})
    with pytest.raises(host_git.GitRunnerUnavailable) as error:
        await runner.run("unknown", "unused")
    assert error.value.reason == "host_unknown"


def counted_probe(monkeypatch, result=()):
    calls = []
    async def probe():
        calls.append(threading.get_ident())
        return list(result)
    monkeypatch.setattr(local_git, "probe", probe)
    return calls


def test_readiness_computed_once_off_event_loop(monkeypatch):
    monkeypatch.setattr(host_git.sys, "platform", "linux")
    calls = counted_probe(monkeypatch)
    runner = host_git.HostGitRunner(config("local"), {})
    again = host_git.HostGitRunner(config("local"), {})
    for _ in range(10):
        assert runner.available("fixture") and again.available("fixture")
        assert runner.status("fixture") == {"available": True, "reason": None, "details": {}}
    assert len(calls) == 1 and calls[0] != threading.get_ident()


@pytest.mark.parametrize("platform,mode,probe", [("linux", "ssh", True), ("linux", "local", False),
                                                 ("darwin", "local", True), ("win32", "local", True)])
def test_no_readiness_probe_without_a_linux_local_host(monkeypatch, platform, mode, probe):
    monkeypatch.setattr(host_git.sys, "platform", platform)
    calls = counted_probe(monkeypatch)
    runner = host_git.HostGitRunner(config(mode), {"fixture": "fixture-bat"}, probe=probe)
    runner.status("fixture")
    runner.available("fixture")
    assert calls == []
    if platform == "linux" and mode == "local":  # an admission-only runner never fills a cold cache
        assert runner.status("fixture")["details"] == {"missing_helpers": ["probe"]}


def test_unfinished_probe_marks_every_local_host(monkeypatch):
    monkeypatch.setattr(host_git.sys, "platform", "linux")
    counted_probe(monkeypatch, ["probe"])
    runner = host_git.HostGitRunner(parse_config({"hosts": {
        "one": {**BASE, "git": "local"}, "two": {**BASE, "git": "local"}, "three": {**BASE, "git": "ssh"}}}),
        {"three": "fixture-bat"})
    for host in ("one", "two"):
        assert runner.status(host) == {"available": False, "reason": "local_git_tools_missing",
                                       "details": {"missing_helpers": ["probe"]}}
    assert runner.available("three")


async def test_prepared_readiness_runs_in_a_thread_and_refresh_probes_again(monkeypatch):
    monkeypatch.setattr(host_git.sys, "platform", "linux")
    calls = counted_probe(monkeypatch, ["python3>=3.10"])
    await host_git.prepare_readiness(config("ssh"))
    assert calls == []
    await host_git.prepare_readiness(config("local"))
    await host_git.prepare_readiness(config("local"))
    runner = host_git.HostGitRunner(config("local"), {})
    assert len(calls) == 1 and calls[0] != threading.get_ident()
    assert runner.status("fixture")["details"] == {"missing_helpers": ["python3>=3.10"]}
    counted = counted_probe(monkeypatch)
    await host_git.prepare_readiness(config("local"), refresh=True)
    assert len(counted) == 1 and runner.available("fixture")  # status reads the refreshed result


def test_golden_legacy_reader_binding():
    # Computed before edits from origin/main dd7b62aa's actual _reader_binding
    # and _digest functions with SshGitRunner({'fixture': 'fixture-bat'}).
    old = checkpoints.SshGitRunner({"fixture": "fixture-bat"})
    new = host_git.HostGitRunner(config(), {"fixture": "fixture-bat"})
    for runner in (old, new):
        assert merge._reader_binding(SimpleNamespace(context={"git_runner": runner}), "fixture") == GOLDEN


def test_execution_metadata_is_separate_from_the_complete_task_incarnation():
    from bat_agent_connector.orchestration_operations import task_binding

    location = host_git.HostGitRunner(config(), {"fixture": "fixture-bat"}).execution_binding("fixture")
    task = {"task_id": "fixture-task", "control_version": 7, "host": "fixture", "session_id": "fixture-session",
            "role": "lead", "future_task_field": "must-remain-bound"}
    metadata = {"git_execution": {"fixture": location}, "controller_authority": {"actor": "fixture-operator"},
                "session_controller": {"controller_incarnation": "fixture-incarnation"}}
    assert task_binding({**task, **metadata}) == task
    assert task_binding(metadata) is None


def test_local_reader_binds_installation_server_transport_and_host():
    first = host_git.HostGitRunner(config("local"), {"fixture": "unused"}, installation_id="fixture-install", server_id="fixture-server")
    second = host_git.HostGitRunner(config("local"), {}, installation_id="other-install", server_id="fixture-server")
    third = host_git.HostGitRunner(config("local"), {}, installation_id="fixture-install", server_id="other-server")
    assert len({first.reader_binding("fixture"), second.reader_binding("fixture"), third.reader_binding("fixture"), GOLDEN}) == 4
    assert first.execution_binding("fixture")["host_identity"] == {"name": "fixture", "endpoint_digest": host_git._digest(BASE["url"]),
        "fingerprint": BASE["fingerprint"].upper(), "profile_id": "default"}
    assert first.reader_binding("fixture") == host_git.HostGitRunner(config("local"), {"fixture": "another-unused"},
        installation_id="fixture-install", server_id="fixture-server").reader_binding("fixture")


@pytest.mark.parametrize("mode", ["ssh", "local"])
async def test_account_check_only_uses_explicit_trusted_auditor(monkeypatch, mode):
    cfg = config(mode)
    cfg.host("fixture").confinement = {"check_ssh_alias": "fixture-auditor"}
    calls = []
    async def run(argv, timeout_s):
        calls.append((argv, timeout_s))
        return '{"status":"unknown"}'
    monkeypatch.setattr(checkpoints, "_run", run)
    runner = host_git.HostGitRunner(cfg, {"fixture": "fixture-bat"})
    assert await runner.run_account_check("fixture", "fixed-audit", 12, ssh_alias="fixture-auditor") == '{"status":"unknown"}'
    for alias in ("", "fixture-bat", "another-auditor"):
        with pytest.raises(host_git.GitRunnerUnavailable):
            await runner.run_account_check("fixture", "fixed-audit", ssh_alias=alias)
    absent = host_git.HostGitRunner(config(mode), {"fixture": "fixture-bat"})
    with pytest.raises(host_git.GitRunnerUnavailable):
        await absent.run_account_check("fixture", "fixed-audit", ssh_alias="fixture-bat")
    assert calls == [(("ssh", "-o", "BatchMode=yes", "fixture-auditor", "fixed-audit"), 12)]


def test_standalone_mutation_of_bound_config_fails_closed():
    cfg = config()
    runner = host_git.HostGitRunner(cfg, {"fixture": "fixture-bat"})
    cfg.host("fixture").git = "local"
    assert not runner.available("fixture")
    assert runner.status("fixture")["reason"] == "git_execution_location_changed"
    assert runner.execution_binding("fixture")["transport"] == "ssh"


async def test_locked_gate_rechecks_config_after_await(monkeypatch):
    cfg = config()
    runner = host_git.HostGitRunner(cfg, {"fixture": "fixture-bat"})
    async def check():
        cfg.host("fixture").git = "local"
    async def run(argv, timeout_s):
        await checkpoints._LOCKED_CHECK.get()()
        raise AssertionError("proceed must be denied")
    monkeypatch.setattr(checkpoints, "_run", run)
    token = checkpoints._LOCKED_CHECK.set(check)
    try:
        with pytest.raises(NeedsAttention) as error:
            await runner.run("fixture", "fixed-locked-script", 25)
        assert error.value.code == "GIT_EXECUTION_LOCATION_CHANGED"
    finally:
        checkpoints._LOCKED_CHECK.reset(token)


@pytest.mark.parametrize("field", ["installation_id", "server_id"])
async def test_locked_gate_rechecks_current_identity_after_await(monkeypatch, field):
    identity = {"installation_id": "fixture-install", "server_id": "fixture-server"}
    runner = host_git.HostGitRunner(config(), {"fixture": "fixture-bat"}, **identity,
                                   current_identity=lambda: dict(identity))
    original = runner.execution_binding("fixture")
    async def check():
        identity[field] = "different-identity"
    async def run(argv, timeout_s):
        await checkpoints._LOCKED_CHECK.get()()
        raise AssertionError("proceed must be denied after identity changes")
    monkeypatch.setattr(checkpoints, "_run", run)
    token = checkpoints._LOCKED_CHECK.set(check)
    try:
        with pytest.raises(NeedsAttention) as error:
            await runner.run("fixture", "fixed-locked-script", 25)
        assert error.value.code == "GIT_EXECUTION_LOCATION_CHANGED"
        assert runner.execution_binding("fixture") == original
        assert not runner.available("fixture")
    finally:
        checkpoints._LOCKED_CHECK.reset(token)


@pytest.mark.parametrize("change", ["installation_id", "server_id", "server_withdrawn"])
async def test_daemon_runner_rechecks_central_identity_without_reactivation(tmp_path, monkeypatch, change):
    from bat_agent_connector.task_daemon import TaskDaemon

    daemon = TaskDaemon(config(), tmp_path / "tasks.sqlite3")
    runner = daemon.ops.context["git_runner"]
    async def spawn(*args, **kwargs):
        raise AssertionError("identity drift must refuse before a subprocess")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    try:
        if change == "installation_id":
            daemon.managed_installation = {"installation_id": "different-installation"}
        else:
            with daemon.journal.tx():
                if change == "server_id":
                    daemon.journal.db.execute("UPDATE api_sync_metadata SET server_id='different-server'")
                else:
                    daemon.journal.db.execute("DELETE FROM api_sync_metadata")
        with pytest.raises(NeedsAttention) as error:
            await runner.run("fixture", "fixed-script")
        assert error.value.code == "GIT_EXECUTION_LOCATION_CHANGED"
        assert runner.status("fixture")["reason"] == "git_execution_location_changed"
        assert not runner.available("fixture")
    finally:
        await daemon.ops.drain()
        await daemon.fleet.close()
        await daemon.inventory.close()
        daemon.journal.close()


@pytest.fixture
async def operations(tmp_path):
    journal = Journal(tmp_path / "journal" / "operations.sqlite3")
    ops = OperationService(journal)
    ops.context["git_runner"] = host_git.HostGitRunner(config(), {"fixture": "fixture-bat"}, server_id="fixture-server")
    yield ops
    await ops.drain()
    journal.close()


def create(ops, fn):
    ops.register(ActionDef("fixture.git", "manage", "Fixture Git effect", fn))
    return ops.create(api_auth.Principal("fixture-operator", frozenset({"manage"})), action="fixture.git",
                      target={"host": "fixture"}, idempotency_key="original-key")[0]


async def test_new_admission_and_step_bind_location_and_replay_completed_receipt(operations, monkeypatch):
    ops = operations
    calls = []
    async def run(argv, timeout_s):
        calls.append(argv)
        return "fixed-evidence"
    monkeypatch.setattr(checkpoints, "_run", run)
    async def handler(ctx):
        async def effect():
            return {"evidence": await ops.context["git_runner"].run("fixture", "fixed-script")}
        return await ctx.step("git-effect", effect, request={"fixture_request": "preserve-exact"})
    op = create(ops, handler)
    location = op["external_refs"]["admission_binding"]["git_execution"]["fixture"]
    assert location["transport"] == "ssh" and location["server_id"] == "fixture-server"
    await ops._execute(op["operation_id"])
    step = ops.db.execute("SELECT request FROM operation_steps WHERE operation_id=?", (op["operation_id"],)).fetchone()
    assert json.loads(step["request"]) == {"fixture_request": "preserve-exact"}
    saved = ops.db.execute("SELECT binding FROM git_execution_steps WHERE operation_id=? AND name='git-effect'",
                           (op["operation_id"],)).fetchone()
    assert json.loads(saved[0])["fixture"] == location
    assert ops._row(op["operation_id"])["external_refs"] == op["external_refs"]
    assert len(calls) == 1
    # A persisted completed step remains readable without invoking a new runner.
    from bat_agent_connector.operations import OpContext
    ops.context["git_runner"] = host_git.HostGitRunner(config("local"), {})
    with host_git.execution(ops, op["operation_id"]):
        assert await handler(OpContext(ops, ops._row(op["operation_id"]))) == {"evidence": "fixed-evidence"}
    assert len(calls) == 1


@pytest.mark.parametrize("change", ["step_disagrees", "admission_lost"])
async def test_step_location_fences_new_effects_while_completed_receipts_remain_readable(operations, change):
    from bat_agent_connector.operations import OpContext

    ops = operations
    calls = []
    async def handler(ctx):
        async def effect():
            calls.append("effect")
            return {"fixed": "receipt"}
        return await ctx.step("git-effect", effect)
    op = create(ops, handler)
    await ops._execute(op["operation_id"])
    refs = copy.deepcopy(ops._row(op["operation_id"])["external_refs"])
    with ops.journal.tx():
        if change == "admission_lost":
            del refs["admission_binding"]["git_execution"]
            ops.context["git_runner"] = host_git.HostGitRunner(config("local"), {})
        else:
            saved = ops.db.execute("SELECT binding FROM git_execution_steps WHERE operation_id=?",
                                   (op["operation_id"],)).fetchone()
            locations = json.loads(saved[0])
            locations["fixture"]["transport"] = "local"
            ops.db.execute("UPDATE git_execution_steps SET binding=? WHERE operation_id=?",
                           (json.dumps(locations), op["operation_id"]))
        ops.db.execute("UPDATE operations SET external_refs=? WHERE operation_id=?", (json.dumps(refs), op["operation_id"]))
    with host_git.execution(ops, op["operation_id"]):
        assert await handler(OpContext(ops, ops._row(op["operation_id"]))) == {"fixed": "receipt"}
        with pytest.raises(NeedsAttention) as error:
            host_git.require_execution("fixture")
        assert error.value.code == "GIT_EXECUTION_LOCATION_CHANGED"
    assert calls == ["effect"]


@pytest.mark.parametrize("legacy", [False, True])
async def test_unresolved_ssh_never_redirects_to_local_after_reload(operations, monkeypatch, legacy):
    ops = operations
    calls = []
    async def run(argv, timeout_s):
        calls.append(argv)
        raise AmbiguousOutcome("fixture lost reply")
    monkeypatch.setattr(checkpoints, "_run", run)
    async def handler(ctx):
        async def effect():
            return {"evidence": await ops.context["git_runner"].run("fixture", "fixed-script")}
        async def reconcile(request):
            return {"evidence": await ops.context["git_runner"].run("fixture", "fixed-readback")}
        return await ctx.step("git-effect", effect, reconcile=reconcile)
    op = create(ops, handler)
    await ops._execute(op["operation_id"])
    assert ops.get(op["operation_id"])["status"] == "uncertain"
    assert len(calls) == 1 and calls[0][3] == "fixture-bat"
    if legacy:
        refs = copy.deepcopy(ops._row(op["operation_id"])["external_refs"])
        del refs["admission_binding"]["git_execution"]
        with ops.journal.tx():
            ops.db.execute("UPDATE operations SET external_refs=? WHERE operation_id=?", (json.dumps(refs), op["operation_id"]))
            ops.db.execute("DELETE FROM git_execution_steps WHERE operation_id=?", (op["operation_id"],))
    ops.context["git_runner"] = host_git.HostGitRunner(config("local"), {"fixture": "fixture-bat"})
    await ops._execute(op["operation_id"])
    result = ops.get(op["operation_id"])
    assert result["status"] == "needs_attention" and result["error_code"] == "GIT_EXECUTION_LOCATION_CHANGED"
    assert len(calls) == 1
    assert result["idempotency_key"] == "original-key"


def test_reserved_missing_helpers_projection_has_exact_names():
    error = host_git.GitRunnerUnavailable("local_git_tools_missing", missing_helpers=("git", "flock", "python3"))
    assert error.code == "GIT_RUNNER_UNAVAILABLE" and error.reason in host_git.LOCAL_GIT_REASONS
    assert error.details == {"missing_helpers": ["git", "flock", "python3"]}


@pytest.mark.parametrize("change", ["alias", "url", "fingerprint", "profile_id", "managed_roots", "installation_id", "server_id"])
async def test_configuration_digest_and_identity_drift_block_original_intent(operations, change):
    ops = operations
    async def unused(ctx):
        raise AssertionError("only admission is used")
    op = create(ops, unused)
    cfg, aliases = config(), {"fixture": "fixture-bat"}
    identities = {"server_id": "fixture-server"}
    if change == "alias":
        aliases["fixture"] = "different-alias"
    elif change in {"installation_id", "server_id"}:
        identities[change] = "different-identity"
    else:
        setattr(cfg.host("fixture"), change, {"url": "wss://fixture.example.invalid:9876/", "fingerprint": "bb" * 32,
            "profile_id": "other-profile", "managed_roots": ("/srv/other",)}[change])
    ops.context["git_runner"] = host_git.HostGitRunner(cfg, aliases, **identities)
    with host_git.execution(ops, op["operation_id"]):
        with pytest.raises(NeedsAttention) as error:
            host_git.require_execution("fixture")
    assert error.value.code == "GIT_EXECUTION_LOCATION_CHANGED"


async def test_ssh_missing_alias_retains_original_runner_error_before_process(monkeypatch):
    async def spawn(*args, **kwargs):
        raise AssertionError("missing alias must not spawn")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    runner = host_git.HostGitRunner(config(), {})
    assert runner.status("fixture") == {"available": False, "reason": "ssh_alias_missing", "details": {}}
    with pytest.raises(checkpoints.GitCommandFailed) as error:
        await runner.run("fixture", "fixed-script", 25)
    assert error.value.code == "GIT_FAILED"
    assert error.value.message == "no SSH alias is configured for host fixture"


def test_execution_binding_does_not_copy_secret_bearing_standalone_url():
    cfg = config()
    cfg.host("fixture").url = "wss://fixture-user:fixture-password@fixture.example.invalid:9876/?token=fixture-private"
    runner = host_git.HostGitRunner(cfg, {"fixture": "fixture-bat"})
    binding = runner.execution_binding("fixture")
    serialized = json.dumps(binding)
    for secret in ("fixture-password", "fixture-private", "?token=", "fixture-user"):
        assert secret not in serialized
    cfg.host("fixture").url = "wss://fixture.example.invalid:9876/"
    assert not runner.available("fixture")  # exact endpoint remains frozen


@pytest.mark.parametrize("legacy", [False, True])
async def test_unresolved_location_drift_precedes_domain_availability_refusal(operations, monkeypatch, legacy):
    from bat_agent_connector.operations import OperationError

    ops = operations
    calls = []
    async def run(argv, timeout_s):
        calls.append(argv)
        raise AmbiguousOutcome("fixture lost effect receipt")
    monkeypatch.setattr(checkpoints, "_run", run)
    async def handler(ctx):
        runner = ops.context["git_runner"]
        # Existing consumers can reject readiness before reaching runner.run.
        if not runner.available("fixture"):
            raise OperationError("GIT_RUNNER_UNAVAILABLE", "fixture domain refusal", 409)
        async def effect():
            return {"evidence": await runner.run("fixture", "fixed-script")}
        return await ctx.step("git-effect", effect)
    op = create(ops, handler)
    await ops._execute(op["operation_id"])
    assert ops.get(op["operation_id"])["status"] == "uncertain"
    if legacy:
        refs = copy.deepcopy(ops._row(op["operation_id"])["external_refs"])
        del refs["admission_binding"]["git_execution"]
        with ops.journal.tx():
            ops.db.execute("UPDATE operations SET external_refs=? WHERE operation_id=?", (json.dumps(refs), op["operation_id"]))
            ops.db.execute("DELETE FROM git_execution_steps WHERE operation_id=?", (op["operation_id"],))
    ops.context["git_runner"] = host_git.HostGitRunner(config("local"), {"fixture": "fixture-bat"})
    await ops._execute(op["operation_id"])
    result = ops.get(op["operation_id"])
    assert result["status"] == "needs_attention" and result["error_code"] == "GIT_EXECUTION_LOCATION_CHANGED"
    assert result["steps"][0]["status"] == "uncertain"
    assert result["idempotency_key"] == "original-key" and len(calls) == 1


async def test_legacy_ssh_recovery_ignores_unrelated_local_declaration(operations, monkeypatch):
    ops = operations
    calls = []
    async def run(argv, timeout_s):
        calls.append(argv)
        if len(calls) == 1:
            raise AmbiguousOutcome("fixture lost reply")
        return "fixed-receipt"
    monkeypatch.setattr(checkpoints, "_run", run)
    async def handler(ctx):
        async def effect():
            return {"evidence": await ops.context["git_runner"].run("fixture", "fixed-effect")}
        async def reconcile(request):
            return {"evidence": await ops.context["git_runner"].run("fixture", "fixed-readback")}
        return await ctx.step("git-effect", effect, reconcile=reconcile)
    op = create(ops, handler)
    await ops._execute(op["operation_id"])
    refs = copy.deepcopy(ops._row(op["operation_id"])["external_refs"])
    del refs["admission_binding"]["git_execution"]
    with ops.journal.tx():
        ops.db.execute("UPDATE operations SET external_refs=? WHERE operation_id=?", (json.dumps(refs), op["operation_id"]))
        ops.db.execute("DELETE FROM git_execution_steps WHERE operation_id=?", (op["operation_id"],))
    cfg = config()
    from dataclasses import replace
    cfg.hosts["unrelated"] = replace(cfg.host("fixture"), name="unrelated", git="local")
    ops.context["git_runner"] = host_git.HostGitRunner(cfg, {"fixture": "fixture-bat", "unrelated": "unused"})
    await ops._execute(op["operation_id"])
    result = ops.get(op["operation_id"])
    assert result["status"] == "succeeded" and result["result"] == {"evidence": "fixed-receipt"}
    assert len(calls) == 2 and all(argv[3] == "fixture-bat" for argv in calls)
    assert "fixed-effect" in calls[0][-1] and "fixed-readback" in calls[1][-1]
    assert result["idempotency_key"] == "original-key"


def test_every_registered_daemon_action_is_explicitly_classified(tmp_path, monkeypatch):
    from bat_agent_connector import dashboard_sync, managed_setup, platform_files
    from bat_agent_connector.task_daemon import TaskDaemon

    root = tmp_path / "managed"
    platform_files.ensure_private_directory(root / "config")
    monkeypatch.setenv("BATC_CONFIG_DIR", str(root / "config"))
    monkeypatch.setenv("BATC_STATE_DIR", str(root / "state"))
    path = root / "config" / "hosts.toml"
    source = {"client": {"label": "Fixture"}, "hosts": {}, "safety": {"write_min_interval_s": 0}}
    platform_files.atomic_write(path, managed_setup._encode(source))
    daemon = TaskDaemon(parse_config(source, path), root / "state" / "tasks.sqlite3")
    try:
        principal = api_auth.Principal("desktop-fixture", frozenset(api_auth.SCOPES))
        daemon.managed_installation = {"data_dir": root, "actor": principal.actor,
                                       **dashboard_sync.identity(daemon.journal, principal)}
        managed_setup.install(daemon)
        assert host_git.SETUP_ACTIONS.isdisjoint(host_git.HOST_EFFECT_ACTIONS)
        assert host_git.SETUP_ACTIONS.isdisjoint(host_git.JOURNAL_ONLY_ACTIONS)
        assert host_git.HOST_EFFECT_ACTIONS.isdisjoint(host_git.JOURNAL_ONLY_ACTIONS)
        classified = host_git.SETUP_ACTIONS | host_git.HOST_EFFECT_ACTIONS | host_git.JOURNAL_ONLY_ACTIONS
        from bat_agent_connector import pm_roadmap_report_materialization
        assert pm_roadmap_report_materialization.ACTION in daemon.ops.actions
        registered = set(daemon.ops.actions)
        assert registered == classified, {
            "unclassified": sorted(registered - classified),
            "unknown_classified": sorted(classified - registered),
        }
        for name in registered:
            assert host_git.action_class(name) in {"setup", "host_effect", "journal_only"}
        with pytest.raises(ValueError, match="unclassified action"):
            host_git.action_class("fixture.unclassified")
    finally:
        daemon.journal.close()


@pytest.mark.parametrize("legacy", [False, True])
async def test_journal_only_action_omits_git_execution_and_never_blocks_on_local_host(operations, monkeypatch, legacy):
    ops = operations
    monkeypatch.setattr(host_git, "JOURNAL_ONLY_ACTIONS", host_git.JOURNAL_ONLY_ACTIONS | {"fixture.journal"})
    ops.register(ActionDef("fixture.journal", "manage", "Fixture journal-only effect",
                           lambda ctx: asyncio.sleep(0, result=ctx.effect("journal-effect", lambda: {"saved": True}))))
    op, _ = ops.create(api_auth.Principal("fixture-operator", frozenset({"manage"})), action="fixture.journal",
                       target={"host": "fixture"}, idempotency_key="journal-key")
    assert "git_execution" not in (op["external_refs"].get("admission_binding") or {})
    if legacy:
        with ops.journal.tx():
            ops.db.execute("UPDATE operations SET external_refs=NULL WHERE operation_id=?", (op["operation_id"],))
    ops.context["git_runner"] = host_git.HostGitRunner(config("local"), {"fixture": "fixture-bat"})
    await ops._execute(op["operation_id"])
    result = ops.get(op["operation_id"])
    assert result["status"] == "succeeded" and result["result"] == {"saved": True}


async def test_misclassified_journal_only_action_still_refuses_local_host_on_run(operations, monkeypatch):
    ops = operations
    monkeypatch.setattr(host_git, "JOURNAL_ONLY_ACTIONS", host_git.JOURNAL_ONLY_ACTIONS | {"fixture.git"})
    ready(monkeypatch)  # refused although Git on this computer could run
    calls = []
    async def spawn(*args, **kwargs):
        calls.append(args)
        raise AssertionError("misclassified local host must not spawn")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    ops.context["git_runner"] = host_git.HostGitRunner(config("local"), {"fixture": "fixture-bat"}, server_id="fixture-server")
    async def handler(ctx):
        async def effect():
            return {"evidence": await ops.context["git_runner"].run("fixture", "fixed-script")}
        return await ctx.step("git-effect", effect)
    op = create(ops, handler)
    assert "git_execution" not in (op["external_refs"].get("admission_binding") or {})
    await ops._execute(op["operation_id"])
    result = ops.get(op["operation_id"])
    assert result["status"] == "needs_attention" and result["error_code"] == "GIT_EXECUTION_LOCATION_CHANGED"
    assert "SSH location" in result["status_reason"]
    assert calls == []


@pytest.mark.parametrize("mode", ["ssh", "local"])
async def test_pm_execution_runtime_observe_admission_matches_verify_on_ssh_and_local_host(operations, mode):
    from dataclasses import replace

    ops = operations
    cfg = config(mode)
    other_mode = "local" if mode == "ssh" else "ssh"
    cfg.hosts["unrelated"] = replace(cfg.host("fixture"), name="unrelated", git=other_mode)
    runner = host_git.HostGitRunner(cfg, {"fixture": "fixture-bat", "unrelated": "unrelated-bat"}, server_id="fixture-server")
    ops.context["git_runner"] = runner
    principal = api_auth.Principal("fixture-operator", frozenset({"observe", "operate", "start"}))
    ops.register(ActionDef("repository.continue", "start", "Fixture execution child",
                           lambda ctx: asyncio.sleep(0, result={"host": "fixture"}),
                           target_keys=("repository", "host", "workspace_id")))
    ops.register(ActionDef("pm.execution.verify", "operate", "Fixture execution verifier",
                           lambda ctx: asyncio.sleep(0, result=ctx.effect("verify-receipt", lambda: {"ok": True})),
                           admit=lambda _ops, _p, _t, _params, _pre: {
                               "pm_execution_verification": {"configured": {"host": "fixture"}}},
                           target_keys=("workspace_id", "execution_operation_id")))
    ops.register(ActionDef("pm.execution.runtime.observe", "observe", "Fixture execution runtime observer",
                           lambda ctx: asyncio.sleep(0, result=ctx.effect("runtime-receipt", lambda: {"ok": True})),
                           admit=lambda _ops, _p, target, _params, _pre: {
                               "pm_execution_runtime": {"execution_operation_id": target["execution_operation_id"]}},
                           target_keys=("workspace_id", "execution_operation_id")))
    child, _ = ops.create(principal, action="repository.continue",
                          target={"repository": "org/repo", "host": "fixture", "workspace_id": "ws-1"},
                          idempotency_key=f"child-{mode}")
    target = {"workspace_id": "ws-1", "execution_operation_id": child["operation_id"]}
    verify_op, _ = ops.create(principal, action="pm.execution.verify", target=target, idempotency_key=f"verify-{mode}")
    runtime_op, _ = ops.create(principal, action="pm.execution.runtime.observe", target=target, idempotency_key=f"runtime-{mode}")
    assert host_git.action_class("pm.execution.runtime.observe") == host_git.action_class("pm.execution.verify") == "host_effect"
    expected = {"fixture": runner.execution_binding("fixture")}
    assert expected["fixture"]["transport"] == mode
    assert runtime_op["external_refs"]["admission_binding"]["git_execution"] == expected
    assert verify_op["external_refs"]["admission_binding"]["git_execution"] == expected
    flipped = config(other_mode)
    flipped.hosts["unrelated"] = replace(flipped.host("fixture"), name="unrelated", git=mode)
    ops.context["git_runner"] = host_git.HostGitRunner(flipped, {"fixture": "fixture-bat", "unrelated": "unrelated-bat"},
                                                       server_id="fixture-server")
    await ops._execute(verify_op["operation_id"])
    await ops._execute(runtime_op["operation_id"])
    assert ops.get(verify_op["operation_id"])["status"] == ops.get(runtime_op["operation_id"])["status"] == "needs_attention"
    assert ops.get(verify_op["operation_id"])["error_code"] == ops.get(runtime_op["operation_id"])["error_code"] == "GIT_EXECUTION_LOCATION_CHANGED"


@pytest.mark.parametrize("mode", ["ssh", "local"])
async def test_pm_session_quiescence_observe_admission_matches_comparable_action_on_ssh_and_local_host(operations, mode):
    from dataclasses import replace

    ops = operations
    with ops.journal.tx():
        ops.db.execute("INSERT INTO work_item_links(link_id,work_item_id,kind,ref,linked_by,linked_at,link_operation) "
                       "VALUES(1,'wi_1','session','fixture/s1','fixture-operator',1,'op_link')")
    cfg = config(mode)
    other_mode = "local" if mode == "ssh" else "ssh"
    cfg.hosts["unrelated"] = replace(cfg.host("fixture"), name="unrelated", git=other_mode)
    runner = host_git.HostGitRunner(cfg, {"fixture": "fixture-bat", "unrelated": "unrelated-bat"}, server_id="fixture-server")
    ops.context["git_runner"] = runner
    principal = api_auth.Principal("fixture-operator", frozenset({"observe", "operate"}))
    ops.register(ActionDef("pm.execution.verify", "operate", "Fixture comparable host effect",
                           lambda ctx: asyncio.sleep(0, result=ctx.effect("verify-receipt", lambda: {"ok": True})),
                           admit=lambda _ops, _p, _t, _params, _pre: {
                               "pm_execution_verification": {"configured": {"host": "fixture"}}},
                           target_keys=("workspace_id", "execution_operation_id")))
    ops.register(ActionDef("pm.session.quiescence.observe", "observe", "Fixture session quiescence observer",
                           lambda ctx: asyncio.sleep(0, result=ctx.effect("quiescence-receipt", lambda: {"ok": True})),
                           target_keys=("workspace_id", "work_item_id")))
    comparable_op, _ = ops.create(principal, action="pm.execution.verify",
                                  target={"workspace_id": "ws-1", "execution_operation_id": "op_child"},
                                  idempotency_key=f"comparable-{mode}")
    quiescence_op, _ = ops.create(principal, action="pm.session.quiescence.observe",
                                  target={"workspace_id": "ws-1", "work_item_id": "wi_1"},
                                  params={"link_id": 1}, idempotency_key=f"quiescence-{mode}")
    assert host_git.action_class("pm.session.quiescence.observe") == host_git.action_class("pm.execution.verify") == "host_effect"
    expected = {"fixture": runner.execution_binding("fixture")}
    assert expected["fixture"]["transport"] == mode
    assert quiescence_op["external_refs"]["admission_binding"]["git_execution"] == expected
    assert comparable_op["external_refs"]["admission_binding"]["git_execution"] == expected
    flipped = config(other_mode)
    flipped.hosts["unrelated"] = replace(flipped.host("fixture"), name="unrelated", git=mode)
    ops.context["git_runner"] = host_git.HostGitRunner(flipped, {"fixture": "fixture-bat", "unrelated": "unrelated-bat"},
                                                       server_id="fixture-server")
    await ops._execute(comparable_op["operation_id"])
    await ops._execute(quiescence_op["operation_id"])
    assert ops.get(comparable_op["operation_id"])["status"] == ops.get(quiescence_op["operation_id"])["status"] == "needs_attention"
    assert ops.get(comparable_op["operation_id"])["error_code"] == ops.get(quiescence_op["operation_id"])["error_code"] == "GIT_EXECUTION_LOCATION_CHANGED"


# Execution bindings as frozen before local bindings named their runner (same arguments as the tests below).
IDENTITY = {"endpoint_digest": "1b0c0989b711a097ed5d93b1eba8c85b446851998bc8c4ac6b23a8cb783727d9",
            "fingerprint": "A" * 64, "name": "fixture", "profile_id": "default"}
FROZEN = {
    "ssh": {"config_digest": "180a0b8f063b987de22f50174e89f3f6cbf4a12ffb2d81aea7e20bd63d1f95b8",
            "host_identity": IDENTITY, "installation_id": "fixture-installation", "server_id": "fixture-server",
            "transport": "ssh"},
    "local": {"config_digest": "5fc36f541802cd853e81c91ca80a250daf9871343d1b4ad612bed306180e62ea",
              "host_identity": IDENTITY, "installation_id": "fixture-installation", "server_id": "fixture-server",
              "transport": "local"},
}


def frozen_runner(mode):
    return host_git.HostGitRunner(config(mode), {"fixture": "fixture-bat"}, installation_id="fixture-installation",
                                  server_id="fixture-server")


def test_ssh_execution_binding_bytes_are_unchanged():
    binding = frozen_runner("ssh").execution_binding("fixture")
    assert json.dumps(binding, sort_keys=True) == json.dumps(FROZEN["ssh"], sort_keys=True)


def test_local_execution_binding_names_its_runner():
    binding = frozen_runner("local").execution_binding("fixture")
    assert binding["runner"] == host_git.LOCAL_RUNNER == "posix-1"
    relevant = {"transport": "local", "host_identity": IDENTITY, "alias": None, "managed_roots": [],
                "runner": "posix-1"}
    assert binding["config_digest"] == host_git._digest(relevant) != FROZEN["local"]["config_digest"]


@pytest.mark.parametrize("mode", ["ssh", "local"])
async def test_binding_frozen_before_local_runner_marker(operations, monkeypatch, mode):
    """A local binding admitted before local execution existed never executes; an SSH one still does."""
    ops = operations
    calls = []
    async def run(argv, timeout_s):
        calls.append(argv)
        return "fixed-evidence"
    monkeypatch.setattr(checkpoints, "_run", run)
    runner = frozen_runner(mode)
    ops.context["git_runner"] = runner
    async def handler(ctx):
        async def effect():
            return {"evidence": await ops.context["git_runner"].run("fixture", "fixed-script")}
        return await ctx.step("git-effect", effect)
    op = create(ops, handler)
    refs = op["external_refs"]
    refs["admission_binding"]["git_execution"] = {"fixture": FROZEN[mode]}
    with ops.journal.tx():
        ops.db.execute("UPDATE operations SET external_refs=? WHERE operation_id=?",
                       (json.dumps(refs), op["operation_id"]))
    with host_git.execution(ops, op["operation_id"]):
        if mode == "local":
            with pytest.raises(NeedsAttention) as refused:
                host_git.require_execution("fixture")
            assert refused.value.code == "GIT_EXECUTION_LOCATION_CHANGED"
        else:
            host_git.require_execution("fixture")
    await ops._execute(op["operation_id"])
    result = ops.get(op["operation_id"])
    if mode == "local":
        assert result["status"] == "needs_attention" and result["error_code"] == "GIT_EXECUTION_LOCATION_CHANGED"
        assert calls == []
    else:
        assert result["status"] == "succeeded" and len(calls) == 1


@pytest.mark.parametrize("legacy", [False, True])
async def test_work_package_creation_binds_its_host_reads(operations, legacy):
    """Creating a work package reads the specification sources on the host, so admission freezes the location."""
    ops = operations
    runner = frozen_runner("local")
    ops.context["git_runner"] = runner
    allowed = []
    async def handler(ctx):
        async def read():
            host_git.require_execution("fixture")
            allowed.append("fixture")
            return {"read": True}
        return await ctx.step("pm.package.sources", read)
    ops.register(ActionDef("pm.work_package.create", "manage", "Fixture work package", handler))
    op, _ = ops.create(api_auth.Principal("fixture-operator", frozenset({"manage"})), action="pm.work_package.create",
                       target={"host": "fixture"}, idempotency_key=f"package-{legacy}")
    admitted = (op["external_refs"].get("admission_binding") or {}).get("git_execution")
    if legacy:  # admitted by an earlier release without a binding: the SSH-only rule still applies
        with ops.journal.tx():
            ops.db.execute("UPDATE operations SET external_refs=NULL WHERE operation_id=?", (op["operation_id"],))
    await ops._execute(op["operation_id"])
    result = ops.get(op["operation_id"])
    if legacy:
        assert result["status"] == "needs_attention" and result["error_code"] == "GIT_EXECUTION_LOCATION_CHANGED"
        assert "SSH location" in result["status_reason"] and allowed == []
    else:
        assert (result["status"], result["error_code"], allowed) == ("succeeded", None, ["fixture"]), result["status_reason"]
    assert admitted == {"fixture": runner.execution_binding("fixture")}
    assert host_git.action_class("pm.work_package.create") == "host_effect"
