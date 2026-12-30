"""Exercise Work Map against original controlled publication and merge receipts."""
import pytest

from bat_agent_connector import delivery, pm_work_map_evidence, pr_delivery
from bat_agent_connector.operations import OperationError
from tests.test_pm_delivery_lineage import (  # noqa: F401
    DELIVERER,
    apply,
    delivery_ready,
    fixed,
    pm,
    preview,
    ready,
    revoke,
    settle,
    world,
)
from tests.test_pr_publication import create, envelope, pub  # noqa: F401


def read(w):
    return pm_work_map_evidence.collect(w["d"].ops, DELIVERER, **w["target"])


async def test_pr_publication_alone_never_supplies_an_agent_author(pub):  # noqa: F811
    w = pub
    done = await settle(w, create(w, envelope(w)))
    assert done["status"] == "succeeded", done
    prior = len(w["gh"].requests)
    facts = read(w)
    assert prior == len(w["gh"].requests)
    pr, = facts["deliveries"]
    assert pr["commits"] == [w["result_sha"]] and pr["state"] == "open"
    assert pr["repository_id"] == w["gh"].repository_id
    assert pr["source_ref"] == done["operation_id"]
    assert not any(row["commits"] for row in facts["sessions"])
    revoke(w)
    with pytest.raises(OperationError):
        read(w)


async def test_merge_uses_verified_scope_and_separate_deployment(delivery_ready):  # noqa: F811
    w = delivery_ready
    assert (await settle(w, apply(w, await preview(w))))["status"] == "succeeded"
    ops = w["d"].ops
    pv = (await delivery.pr_preview(ops, "o/r", 1))["merge_preview"]
    env = {**pr_delivery.merge_envelope(pv), "idempotency_key": "work-map-merge"}
    merged = await settle(w, ops.create(DELIVERER, **env)[0])
    assert merged["status"] == "succeeded", merged
    facts = read(w)
    pr, = facts["deliveries"]
    assert pr["state"] == "merged" and pr["verified"] is True
    assert set(pr["commits"]) == {c["sha"] for c in pv["commits"]}
    assert pr["merge_sha"] == merged["result"]["merged_sha"]
    assert pr["merge_sha"] not in pr["commits"]
    assert facts["deployment"] == "unknown"
    revoke(w)
    with pytest.raises(OperationError):
        read(w)


def test_fixed_candidate_needs_same_owned_correlated_first_turn_and_publication():
    sha, base = "1" * 40, "2" * 40
    child = {"operation_id": "op-1", "created_at": 100,
             "external_refs": {"repository_reservation": {"session_id": "s-1", "created_at": 101}},
             "result": {"session_id": "s-1", "message_id": "m-1", "source_sha": base}}
    publication = {"candidate_sha": sha, "base_sha": base, "created_at": 104, "candidate_tree": "3" * 40}
    doc = {"turn_done": True, "boundary": "turn_done", "turn_attribution": "correlated",
           "fixed_result_commit": {"source_kind": "turn_end_observation", "source_id": "r1", "commit_sha": sha}}
    saved = {"operation_id": "op-1", "source_generation": "epoch:101", "turn_marker": "m-1",
             "document": doc, "result_id": "r1", "observed_at": 103}
    assert pm_work_map_evidence._publication_matches(saved, publication, child)
    for invalid in ({"source_generation": "other:42"}, {"turn_marker": "m-2"}, {"observed_at": 105},
                    {"document": {**doc, "turn_done": False}}, {"document": {**doc, "turn_attribution": None}}):
        assert not pm_work_map_evidence._publication_matches({**saved, **invalid}, publication, child)
    assert not pm_work_map_evidence._publication_matches(saved, {**publication, "candidate_sha": base}, child)
