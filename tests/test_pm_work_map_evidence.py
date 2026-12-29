"""Read-only evidence regression coverage using existing end-to-end journal fixtures."""
import json
import time

import pytest

from bat_agent_connector import pm_work_map_evidence as evidence
from bat_agent_connector.api_auth import Principal
from bat_agent_connector.operations import OperationError
from tests import pm_joined_lifecycle_helpers as story
from tests.test_checkpoints import MANUAL, OPERATOR, human, make_checkpoint  # noqa: F401
from tests.test_checkpoints import daemon as checkpoint_service  # noqa: F401
from tests.test_pm_joined_lifecycle import bat_world, daemon, joined, world  # noqa: F401
from tests.test_pm_work_attempt_result import (  # noqa: F401
    STARTER_OWNER,
    _seed_worktree_commits,
    _set_turn_messages,
    _start_managed_attempt,
    pm,
    ready,
    start_ready,
)


async def test_fixed_original_managed_turn_replay_no_session_leak(joined, mock):  # noqa: F811
    w = await story.develop_original_requirements(joined, mock)
    await story.finish_original_readers(w)
    ops = w["d"].ops
    mock.invokes.clear()
    before = ops.db.total_changes
    for item in w["implementations"]:
        result = evidence.collect(ops, story.OWNER, **item["target"])
        assert evidence.collect(ops, story.OWNER, **item["target"]) == result
        managed, = [s for s in result["sessions"] if s.get("ownership") == "managed"]
        assert managed["confidence"] == "confirmed" and managed["reason"] == "delivered_candidate"
        assert managed["kind"] == "coding" and managed["agent"] == "codex"
        assert managed["commits"] and managed["commit_at"][managed["commits"][0]] == managed["checked_at"]
        assert managed["turn_count"] is None and managed["model_id"] is None
        assert managed["repository_id"] and managed["provider_origin"]
        assert "prompt" not in json.dumps(result)
        assert "worktree_path" not in json.dumps(result)
        assert not result["partial"]
        with pytest.raises(OperationError):
            evidence.collect(ops, Principal("reader-no-membership", frozenset({"observe"})), **item["target"])
    assert ops.db.total_changes == before and mock.invokes == []
    story.assert_manual_preserved(w, mock)


@pytest.mark.parametrize("kind", ["research", "coding"])
async def test_external_classification_requires_frozen_identity_and_preserves_manual_checkout(joined, mock, kind):  # noqa: F811
    w = await story.engineering(joined, "member.login")
    ops, target = w["d"].ops, w["target"]
    work = {"work_item_id": target["work_item_id"]}
    manual = {"kind": "session", "ref": "h1/" + MANUAL}
    before = evidence.collect(ops, story.OWNER, **target)
    assert before["sessions"][0]["kind"] == "unknown"
    await story.execute(w, "work_item.link", work, {**manual, "remove": True})
    link = await story.execute(w, "work_item.link", work,
                               {**manual, "session_kind": kind, "started_at": time.time() - 60})
    row, = evidence.collect(ops, story.OWNER, **target)["sessions"]
    assert row["kind"] == kind and row["id"] == link["result"]["session_identity"]
    assert row["confidence"] == "unknown" and not row["commits"] and row["ownership"] == "manual"
    assert row["agent"] != "unknown" and MANUAL not in json.dumps(row)
    ops.db.execute("""UPDATE sessions_observed SET body=json_set(body,'$.sdk_session_id','replacement')
        WHERE host='h1' AND session_id=?""", (MANUAL,))
    rotated = evidence.collect(ops, story.OWNER, **target)
    assert rotated["sessions"][0]["id"] == row["id"]
    assert rotated["sessions"][0]["reason"] == "session_changed"
    assert not rotated["native"]["available"]
    await story.execute(w, "work_item.link", work, {**manual, "remove": True})
    assert not evidence.collect(ops, story.OWNER, **target)["sessions"]
    story.assert_manual_preserved(w, mock)


async def test_observed_head_is_only_a_hint_and_model_selection_is_not_actual_use(start_ready, mock):  # noqa: F811
    w = start_ready
    att = await _start_managed_attempt(w, mock)
    _seed_worktree_commits(mock, att["worktree_path"], att["base_sha"])
    _set_turn_messages(mock, att["session_id"], att["turn_marker"], streaming=False, include_echo=True)
    await w["d"].inventory._refresh_scheduled("h1")
    ops = w["d"].ops
    mock.invokes.clear()
    before = ops.db.total_changes
    result = evidence.collect(ops, STARTER_OWNER, att["workspace_id"], att["work_item_id"])
    assert ops.db.total_changes == before and not mock.invokes
    session, = result["sessions"]
    assert session["confidence"] == "inferred" and session["reason"] == "turn_end_head_only"
    assert session["observed_head"] and not session["commits"]
    assert session["model_id"] is None and session["turn_count"] is None
    assert att["worktree_path"] not in json.dumps(result)


async def test_checkpoint_requires_original_host_to_support_managed_continuation(checkpoint_service):  # noqa: F811
    d = checkpoint_service
    cp = await make_checkpoint(d)

    def preview():
        out = evidence.empty()
        evidence._checkpoint(d.ops, OPERATOR, {"ref": cp["checkpoint_id"]}, out)
        return out["checkpoint"]

    before = d.ops.db.total_changes
    assert preview()["available"]
    host = d.fleet.config.host("h1")
    host.orchestrate = False
    assert not preview()["available"]
    host.orchestrate, host.writes = True, False
    assert not preview()["available"]
    host.writes, host.managed_roots = True, []
    assert not preview()["available"]
    assert d.ops.db.total_changes == before
