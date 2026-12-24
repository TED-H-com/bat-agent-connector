"""Track only confirmed changes from Git and artifact receipts."""

import json

import pytest

from bat_agent_connector import controller_authority, native_carrier, pm_worktree, repository_sync, task_bat
from bat_agent_connector.operations import ActionDef, AmbiguousOutcome, OperationError
from bat_agent_connector.safety import result_audit_sink
from tests import test_artifacts as uploads
from tests.operation_helpers import settle_operations
from tests.test_operation_effects import SYNTHETIC, step_effects, synthetic_service

daemon, human = uploads.daemon, uploads.human


@pytest.mark.parametrize("effect", ["git:worktree-add", "git:update-ref"])
async def test_task_git_receipts(tmp_path, fleet_factory, monkeypatch, effect):
    adapter = task_bat.BatTaskAdapter(fleet_factory())
    task = {"host": "h1", "task_id": "a" * 32,
            "base_branch": "main", "external_branch": "batc/task-aaaaaaaaaaaa",
            "external_worktree_path": "/srv/repo/.bat-worktrees/batc-task-aaaaaaaaaaaa"}

    async def folder(task):
        return "/srv/repo"

    async def identity(task, path):
        return {"candidate_commit": "b" * 40, "clean": case != "missing"}

    async def ssh(task, script):
        if case == "refused":
            raise ValueError("refused")
        if "update-ref" in script:
            if case == "missing":
                return "unknown"
            return "b" * 40 + ("\nalready_removed" if case == "existing" else "\nremoved")
        return ""

    monkeypatch.setattr(adapter, "_workspace_folder", folder)
    monkeypatch.setattr(adapter, "_ssh_script", ssh)
    monkeypatch.setattr(adapter.verifier, "identity", identity)

    async def run(ctx):
        return await ctx.step("git", lambda: method(task))

    journal, ops = synthetic_service(tmp_path / "task.db", run)
    task["controller_authority"] = controller_authority.binding(journal.db, SYNTHETIC)
    method = adapter._ensure_external_worktree if effect == "git:worktree-add" else adapter.cleanup_external_worktree
    try:
        for case in ("refused", "missing", "existing", "success"):
            if case == "existing" and effect == "git:worktree-add":
                continue  # The exit status does not distinguish reuse.
            op, _ = ops.create(SYNTHETIC, action="fixture", idempotency_key=effect + case)
            await settle_operations(ops)
            oid = op["operation_id"]
            assert ops.get(oid)["status"] == ("failed" if case in ("refused", "missing") else "succeeded"), ops.get(oid)["status_reason"]
            assert step_effects(ops, oid) == {"git": [effect] if case == "success" else None}
    finally:
        journal.close()


@pytest.mark.parametrize("caller", ["published", "pm", "native"])
@pytest.mark.parametrize("phase,effect", [("fetch", "git:update-ref"), ("prepare", "git:worktree-add")])
async def test_published_git_receipts(daemon, monkeypatch, caller, phase, effect):
    plan = {"config": {"managed_root": "managed", "remote_url": "remote", "sync": {"fetch_timeout_s": 10}},
            "host": "h1", "target": {"host": "h1"}, "clone_path": "clone", "source_sha": "b" * 40,
            "worktree_path": "tree", "branch": "branch"}
    receipt = {"clone_path": "clone", **({"source_sha": plan["source_sha"], "pinned": True} if phase == "fetch"
               else {"worktree_path": "tree", "branch": "branch", "head": plan["source_sha"]})}

    async def reply(*args, **kwargs):
        return json.dumps(answer)

    async def check(*args):
        pass

    async def run(ctx):
        if caller == "published":
            return await ctx.step("git", lambda: repository_sync.host_call(ctx, plan, phase))
        if caller == "pm":
            return await ctx.step("git", lambda: pm_worktree._host_call(ctx, plan, phase, check=check))
        return await ctx.step("git", lambda: native_carrier._call(ctx, plan, phase, check))

    monkeypatch.setattr(daemon.ops.context["git_runner"], "run", reply)
    monkeypatch.setattr(pm_worktree, "_guard", check)
    daemon.ops.register(ActionDef("fixture", "manage", "test", run))
    for answer, expected in (({"error": "REPOSITORY_PIN_MISMATCH"}, None),
                             ({"error": "REPOSITORY_HOST_UNCERTAIN"}, None),
                             ({"result": {**receipt, "clone_path": "other"}}, None),
                             ({"result": receipt}, [effect])):
        op = await uploads.action(daemon, "fixture", {"host": "h1"})
        if expected:
            assert op["status"] == "succeeded", op["status_reason"]
        assert step_effects(daemon.ops, op["operation_id"]) == {"git": expected}, op


async def test_artifact_publication_receipts(daemon, monkeypatch):
    store = daemon.artifact_store
    real = store.publish

    def publish(row):
        if case == "refused":
            raise OperationError("ARTIFACT_CONTENT_UNAVAILABLE", "refused")
        if case == "missing":
            raise AmbiguousOutcome("unknown")
        if case == "existing":
            with result_audit_sink(None):  # simulate a manifest written before this attempt
                real(row)
        return real(row)

    monkeypatch.setattr(store, "publish", publish)
    for case in ("refused", "missing", "existing", "success"):
        op = await uploads.reserve(daemon, key=case)
        oid = op["operation_id"]
        await store.receive(uploads.PERSON, oid, uploads.reader(b"immutable input"), 15)
        await settle_operations(daemon.ops)
        assert step_effects(daemon.ops, oid)["upload.publish"] == (["artifact:publish"] if case == "success" else None)


@pytest.mark.parametrize("checkpoint", [True, False])
async def test_checkpoint_and_transfer_receipts(daemon, monkeypatch, checkpoint):
    ref = await uploads.upload(daemon)
    cp = await uploads.make_checkpoint(daemon)
    runner = daemon.ops.context["git_runner"]
    original = runner.run
    host = uploads.LocalArtifactHost()
    daemon.ops.context["artifact_host"] = host
    call = host.call

    async def prepare(host, script, **kwargs):
        if "worktree add" in script:
            if case == "refused":
                return "error GIT_FAILED"
            if case == "missing":
                return "unknown"
        return await original(host, script, **kwargs)

    async def transfer(host, request, content=b""):
        if request["mode"] == "receive":
            if case == "blocked":
                return {"ok": False, "code": "ARTIFACT_STORE_FULL"}
            if case == "lost":
                return {"uncertain": True}
            if case == "existing":
                await call(host, request, content)
            if case == "mismatch":
                return {**await call(host, request, content), "digest": "wrong"}
        return await call(host, request, content)

    monkeypatch.setattr(runner, "run", prepare)
    monkeypatch.setattr(host, "call", transfer)
    cases = ("refused", "missing", "success") if checkpoint else ("blocked", "lost", "mismatch", "existing", "success")
    for case in cases:
        op = await uploads.continuation(daemon, cp, [ref], key=case)
        effects = step_effects(daemon.ops, op["operation_id"])
        if case in ("refused", "missing"):
            assert effects["worktree.prepare"] is None
            continue
        if checkpoint:
            assert effects["worktree.prepare"] == ["git:worktree-add"]
            continue
        assert [v for k, v in effects.items() if ".transfer." in k] == [
            ["artifact:transfer"] if case == "success" else None]
