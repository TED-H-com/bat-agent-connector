"""Git consumers on real temporary repositories, with the host's Git on this computer.

Each consumer's own real-repository tests run again here through the daemon's production runner for a host set to
``git = "local"`` (see ``tests/local_git_here.py``): checkpoint source reads and preparation, cleanup, published
repository continuation, PM worktrees, OpenSpec and dependency reads, work package creation, delivery and
pull-request publication. The tests after them add what only Git on this computer has: the account's own
configuration naming programs, a missing helper, a failure after a partial write, a timeout, a refusal before
proceeding, and the consumers that stay SSH-only. Temporary repositories, mock BAT and a fake GitHub only.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from bat_agent_connector import (
    _bounded,
    checkpoints,
    cleanup,
    host_git,
    local_git,
    native_carrier,
    pm_ahp_work_start,
)
from bat_agent_connector.operations import NeedsAttention, OperationError
from tests import (
    local_git_here,
    test_checkpoints,
    test_cleanup,
    test_pm_delivery_lineage,
    test_pm_dependencies,
    test_pm_spec_sources,
    test_pm_work_packages,
    test_pm_worktree,
    test_pr_publication,
    test_repository_sync,
)
from tests.local_git_here import linux_only
from tests.test_checkpoints import OPERATOR, git, make_checkpoint, run, snapshot
from tests.test_checkpoints import daemon as checkpoint_daemon
from tests.test_checkpoints import human as checkpoint_human
from tests.test_cleanup import CLEANER, apply, setup_work
from tests.test_cleanup import known_live_terminals as cleanup_terminals
from tests.test_pm_delivery_lineage import delivery_ready as delivery_ready_fixture
from tests.test_pm_package_handoff import fixed as fixed_fixture
from tests.test_pm_work_packages import ready as ready_fixture
from tests.test_pm_worktree import pm as pm_fixture
from tests.test_pr_publication import pub as pub_fixture
from tests.test_repository_sync import STARTER, envelope, preview, start
from tests.test_repository_sync import world as repository_world

pytestmark = linux_only
here = local_git_here.here  # autouse: every daemon in this module runs Git on this computer

daemon, human, known_live_terminals = checkpoint_daemon, checkpoint_human, cleanup_terminals
world, pm, ready, fixed, delivery_ready, pub = (repository_world, pm_fixture, ready_fixture, fixed_fixture,
                                                delivery_ready_fixture, pub_fixture)

# ------------------------------------------------------------------ checkpoint source read and preparation
test_checkpoint_lost_start_reply = test_checkpoints.test_a_lost_start_reply_is_read_back_not_started_again
test_checkpoint_managed_session_clone = test_checkpoints.test_a_managed_session_continues_in_its_own_clone
test_checkpoint_worktree_untouched = test_checkpoints.test_bat_worktree_actions_never_touch_a_worktree_the_connector_made
test_checkpoint_source_read = test_checkpoints.test_checkpoint_reads_a_person_session_and_writes_nothing
test_checkpoint_missing_commit = test_checkpoints.test_checkpoint_refuses_a_commit_the_source_does_not_have
test_checkpoint_foreign_folder = test_checkpoints.test_continue_never_adopts_a_folder_it_did_not_create
test_checkpoint_clone_origin = test_checkpoints.test_the_clone_never_keeps_a_local_or_credentialed_origin

# ------------------------------------------------------------------ cleanup: locked exchange
test_cleanup_live_cwd_under_lock = test_cleanup.test_e01_live_cwd_is_rechecked_under_host_flock_before_stop_and_removal
test_cleanup_preview_is_pure = test_cleanup.test_e01_preview_is_pure_and_signed_plan_cannot_be_changed
test_cleanup_refusal_ends_helper = test_cleanup.test_e01_refused_locked_check_closes_host_input_without_waiting_for_deadline
test_cleanup_tree_apply = test_cleanup.test_e01_tree_preview_apply_matches_and_read_only_resources_survive

# ------------------------------------------------------------------ published repository continuation
test_repository_cleanup_owned_carrier = test_repository_sync.test_actual_reviewed_cleanup_removes_only_owned_carrier
test_repository_start_and_replay = test_repository_sync.test_exact_published_start_and_replay_preserves_manual
test_repository_existing_clone = test_repository_sync.test_existing_clone_cannot_redirect_writes
test_repository_lost_git_reply = test_repository_sync.test_lost_git_reply_reads_positive_receipt_after_ref_moves

# ------------------------------------------------------------------ PM worktrees
test_pm_worktree_final_guard = test_pm_worktree.test_final_snapshot_guard_rejects_changes_before_file_effect
test_pm_worktree_human_untouched = test_pm_worktree.test_fixed_pm_carrier_and_draft_leave_human_source_untouched
test_pm_worktree_lost_reply = test_pm_worktree.test_lost_reply_reads_original_receipt_without_resending
test_pm_worktree_reuse = test_pm_worktree.test_next_run_reuses_original_worktree_when_published_head_moves
test_pm_worktree_preexisting_clone = test_pm_worktree.test_preexisting_clone_is_not_adopted

# ------------------------------------------------------------------ OpenSpec sources and work packages
test_spec_sources_fixed_content = test_pm_spec_sources.test_dirty_human_and_pm_worktree_bytes_never_replace_fixed_git_content
test_spec_sources_exact = test_pm_spec_sources.test_reads_exact_git_sources_with_stable_identity_without_cli_or_writes
test_spec_sources_revocation = test_pm_spec_sources.test_revocation_during_async_read_discards_document_bytes
test_work_package = test_pm_work_packages.test_fixed_sources_requirements_and_verification_preserve_human_work_and_never_dispatch

# ------------------------------------------------------------------ dependency inventory
test_dependencies_final_frame = test_pm_dependencies.test_final_frame_changes_refuse_capture_without_receipt
test_dependencies_capture = test_pm_dependencies.test_realistic_capture_resolutions_classification_hints_and_read_only_carrier
test_dependencies_replay = test_pm_dependencies.test_replay_uses_original_revision_and_key_without_rereading_git

# ------------------------------------------------------------------ delivery and pull-request publication
test_delivery_preview_apply = test_pm_delivery_lineage.test_fixed_package_preview_apply_and_existing_reads_keep_original_source
test_publication_foreign_branch = test_pr_publication.test_foreign_branch_race_cannot_fast_forward_or_create_pr
test_publication_lost_push_reply = test_pr_publication.test_lost_push_reply_uses_original_host_receipt_without_second_push
test_publication_receipt = test_pr_publication.test_original_creation_receipt_binds_exact_owned_result_and_replays
test_publication_readback = test_pr_publication.test_push_settled_by_its_read_back_records_reconciled


# ------------------------------------------------------------------ what only Git on this computer has
def hostile(directory: Path, marker: Path, name: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    program = directory / name
    program.write_text(f'#!/bin/sh\necho "{name} $*" >> "{marker}"\n' + ("exec cat\n" if name == "smudge" else ""))
    program.chmod(0o755)
    return program


def hostile_account(monkeypatch, tmp_path, marker):
    """The host account's Git configuration names programs Git would run while reading or checking out.

    Only Git on this computer sees it (through HOME); the test's own Git and mock BAT keep this test's empty
    configuration, so a marker can only come from the Connector's scripts.
    """
    hooks = hostile(tmp_path / "hooks", marker, "post-checkout").parent
    template = hostile(tmp_path / "template" / "hooks", marker, "post-checkout").parent.parent
    home = tmp_path / "account"
    (home / ".config").mkdir(parents=True)
    (home / ".gitconfig").write_text(
        f"[core]\n\thooksPath = {hooks}\n\tfsmonitor = {hostile(tmp_path / 'monitor', marker, 'query')}\n"
        f"[init]\n\ttemplateDir = {template}\n"
        f"[filter \"probe\"]\n\tsmudge = {hostile(tmp_path / 'filter', marker, 'smudge')}\n\tclean = cat\n")
    current = local_git.environment
    monkeypatch.setattr(local_git, "environment", lambda source=None: {
        **current(source), "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config")})


async def test_checkpoint_create_and_continue_run_no_configured_program(daemon, human, tmp_path, here, monkeypatch):
    marker = tmp_path / "ran"
    hostile_account(monkeypatch, tmp_path, marker)
    before = snapshot(human)
    cp = await make_checkpoint(daemon)
    op = await run(daemon, "checkpoint.continue", {"checkpoint_id": cp["checkpoint_id"]}, {"instructions": "go"})
    assert op["status"] == "succeeded", (op["error_code"], op["status_reason"])
    assert git(op["result"]["worktree_path"], "rev-parse", "HEAD") == cp["commit_sha"]
    assert not marker.exists(), marker.read_text()
    assert snapshot(human) == before and here


async def test_checkpoint_filter_commit_is_refused(daemon, human):
    (human / ".gitattributes").write_text("*.txt filter=probe\n")
    git(human, "add", ".gitattributes")
    git(human, "-c", "user.name=dev", "-c", "user.email=dev@example.invalid", "commit", "-q", "-m", "attributes")
    cp = await make_checkpoint(daemon)
    op = await run(daemon, "checkpoint.continue", {"checkpoint_id": cp["checkpoint_id"]}, {"instructions": "go"})
    assert op["status"] == "failed" and op["error_code"] == "CHECKPOINT_FILTER_UNSUPPORTED", op


def missing(monkeypatch, *names):
    monkeypatch.setitem(local_git._CACHE, (sys.platform, local_git.PATH), list(names))


async def test_checkpoint_missing_helper_refuses_before_any_process(daemon, here, monkeypatch):
    cp = await make_checkpoint(daemon)
    count = len(here)
    missing(monkeypatch, "flock")
    with pytest.raises(OperationError) as refused:
        daemon.ops.create(OPERATOR, action="checkpoint.continue", target={"checkpoint_id": cp["checkpoint_id"]},
                          params={"instructions": "go"}, idempotency_key="missing-flock")
    assert refused.value.code == "GIT_RUNNER_UNAVAILABLE"
    assert refused.value.message == "Host h1 runs Git on this computer, which is missing: flock"
    assert len(here) == count


async def test_repository_continue_missing_helper_refuses_before_any_process(world, here, monkeypatch):
    pv = await preview(world)
    count = len(here)
    missing(monkeypatch, "python3>=3.10")
    with pytest.raises(OperationError) as refused:
        world["d"].ops.create(STARTER, **envelope(pv, "missing-python"))
    assert refused.value.code == "REPOSITORY_HOST_UNAVAILABLE"  # each consumer keeps its own code
    assert refused.value.message == "Host h1 runs Git on this computer, which is missing: python3>=3.10"
    assert len(here) == count


def shim_git(monkeypatch, tmp_path, failing):
    """The fixed search path with a Git that fails one subcommand; the script's earlier writes stay."""
    tools = tmp_path / "tools"
    tools.mkdir()
    for tool in local_git.TOOLS:
        (tools / tool).symlink_to(shutil.which(tool, path=local_git.PATH))
    (tools / "git").unlink()
    (tools / "git").write_text(f'#!/bin/sh\ncase " $* " in *" {failing} "*) echo "fixture failure in {failing}" >&2; '
                               f'exit 1;; esac\nexec {shutil.which("git", path=local_git.PATH)} "$@"\n')
    (tools / "git").chmod(0o755)
    production = local_git.PATH
    monkeypatch.setattr(local_git, "PATH", str(tools))
    local_git._CACHE[(sys.platform, str(tools))] = []
    return lambda: monkeypatch.setattr(local_git, "PATH", production)


async def test_checkpoint_failure_after_the_clone_keeps_it_for_the_next_attempt(daemon, tmp_path, monkeypatch):
    cp = await make_checkpoint(daemon)
    restore = shim_git(monkeypatch, tmp_path, "worktree")
    first = await run(daemon, "checkpoint.continue", {"checkpoint_id": cp["checkpoint_id"]}, {"instructions": "go"},
                      key="first")
    assert first["status"] == "failed" and "fixture failure in worktree" in first["status_reason"], first
    clones = [path for path in (tmp_path / "managed").iterdir() if path.is_dir()]
    assert len(clones) == 1 and git(clones[0], "config", "--get", "batc.managed-clone")
    assert not list(clones[0].glob(".bat-worktrees/*"))
    restore()
    second = await run(daemon, "checkpoint.continue", {"checkpoint_id": cp["checkpoint_id"]}, {"instructions": "go"},
                       key="second")
    assert second["status"] == "succeeded", (second["error_code"], second["status_reason"])
    assert [path for path in (tmp_path / "managed").iterdir() if path.is_dir()] == clones
    assert git(second["result"]["worktree_path"], "rev-parse", "HEAD") == cp["commit_sha"]


async def test_repository_failure_after_the_fetch_keeps_the_carrier_for_review(world, tmp_path, monkeypatch):
    pv = await preview(world)
    restore = shim_git(monkeypatch, tmp_path, "worktree")
    first = await start(world, pv, key="first")
    assert (first["status"], first["error_code"]) == ("needs_attention", "REPOSITORY_GIT_FAILED"), first
    assert [(x["name"], x["status"]) for x in first["steps"]] == [
        ("source.resolve", "succeeded"), ("repository.fetch", "succeeded"), ("worktree.prepare", "uncertain")]
    [carrier] = [path for path in world["managed"].iterdir() if path.is_dir()]
    kept = git(carrier, "for-each-ref"), git(carrier, "worktree", "list", "--porcelain")
    restore()
    second = await start(world, pv, key="second")  # a new operation prepares its own carrier
    assert second["status"] == "succeeded", (second["error_code"], second["status_reason"], second["steps"])
    assert git(second["result"]["worktree_path"], "rev-parse", "HEAD") == world["sha"]
    assert not Path(second["result"]["worktree_path"]).is_relative_to(carrier)
    assert (git(carrier, "for-each-ref"), git(carrier, "worktree", "list", "--porcelain")) == kept


def tree(path: Path) -> dict:
    return {str(p.relative_to(path)): (p.is_symlink(), p.is_file() and p.read_bytes()) for p in sorted(path.rglob("*"))}


async def test_cleanup_refused_before_proceed_changes_nothing(daemon, mock, monkeypatch):
    cp, op = await setup_work(daemon, mock)
    doc = await cleanup.preview(daemon.ops, CLEANER, {"kind": "checkpoint", "checkpoint_id": cp["checkpoint_id"]})
    assert doc["ready"], doc
    clone = Path(op["external_refs"]["clone_path"])

    def state():
        return tree(clone), git(clone, "for-each-ref"), git(clone, "worktree", "list", "--porcelain")

    before = state()
    refused = []
    original = cleanup._host_call

    async def refusing(ops, host, req, timeout=cleanup.READ_DEADLINE_S, *, locked_check=None, locked_action=None):
        if locked_check is None:
            return await original(ops, host, req, timeout)

        async def refuse():  # the host holds its lock and waits; the Connector refuses to proceed
            refused.append(req["phase"])
            raise OperationError("OBSERVATION_UNAVAILABLE", "live read failed", 409)

        return await original(ops, host, req, timeout, locked_check=refuse, locked_action=locked_action)

    monkeypatch.setattr(cleanup, "_host_call", refusing)
    done = await apply(daemon, doc)
    assert done["status"] != "succeeded" and refused, done
    assert state() == before


async def gone(group):
    """Barrier: the group's other members were killed with it; init reaps them after the leader."""
    while True:
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            return
        await asyncio.sleep(0.01)


async def test_cleanup_timeout_while_holding_the_lock_ends_the_helper(daemon, monkeypatch):
    root = daemon.ops.context["fleet"].config.host("h1").managed_roots[0]
    leased = Path(root) / "leased"
    leased.mkdir(parents=True)
    groups = []
    original = _bounded.process_scope

    @contextlib.asynccontextmanager
    async def scope(*args, **kwargs):
        async with original(*args, **kwargs) as proc:
            groups.append(proc.pid)
            yield proc

    monkeypatch.setattr(checkpoints, "process_scope", scope)

    async def never():  # the Connector's check never answers, so the helper waits for permission until the deadline
        await asyncio.Event().wait()

    with pytest.raises((checkpoints.AmbiguousOutcome, OperationError)):
        await cleanup._host_call(daemon.ops, "h1", {"phase": "lock.session", "repository": str(leased),
                                                    "roots": [root]}, timeout=1, locked_check=never)
    assert groups
    for group in groups:
        await asyncio.wait_for(gone(group), 10)
    assert leased.is_dir()


async def test_ssh_only_consumers_refuse_a_ready_local_host(daemon, here):
    runner = daemon.ops.context["git_runner"]
    assert runner.available("h1") and runner.execution_binding("h1")["transport"] == "local"
    count = len(here)
    assert pm_ahp_work_start.readiness(daemon.ops, {"binding": {"host": "h1"}}) == {
        "available": False, "reason": "GIT_RUNNER_UNAVAILABLE"}

    async def check():
        raise AssertionError("refused before the check")

    with pytest.raises(NeedsAttention) as refused:
        await native_carrier._call(SimpleNamespace(service=daemon.ops), {"host": "h1"}, "read.carrier", check)
    assert refused.value.code == "GIT_RUNNER_UNAVAILABLE"
    assert not daemon.ops.context["artifact_host"].available("h1")
    with pytest.raises(host_git.GitRunnerUnavailable, match="account_check_channel_untrusted"):
        await runner.run_account_check("h1", "true", ssh_alias="h1")
    assert len(here) == count
