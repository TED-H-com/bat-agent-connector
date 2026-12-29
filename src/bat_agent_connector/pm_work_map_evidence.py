"""Read only the caller's original Work journal evidence for one project binding.

These are historical observations. A saved PR receipt can prove which revision
was delivered. It does not establish who authored it. No Git/provider/agent
calls, writes, registry lookups, or transcript collections belong in this read.
"""
from __future__ import annotations

import re
import time

from . import (
    controller_authority,
    pm_attempt_result_reads,
    pm_attempt_results,
    pm_delivery_lineage,
    pm_evidence,
    pm_execution_runtime,
    pm_execution_verification,
    pm_external_history_links,
    pm_maintenance_repair_runtime,
    pm_source_lineage,
    pm_work_start,
    pm_workspace,
    pr_delivery,
    pr_publication,
    work_items,
)
from .agent_kinds import SESSION_KINDS
from .operations import OperationError
from .pm_release_baselines import _snapshot_read

_SHA = re.compile(r"[0-9a-f]{40}")
_REPO = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+")
_LIMIT = 64


def _observed(db, host, sid):
    row = db.execute("""SELECT body FROM sessions_observed WHERE host=? AND session_id=?
        AND gone_at IS NULL AND missing_count=0""", (host, sid)).fetchone()
    if not row:
        return {}
    data = pm_evidence._body(row[0])
    if (data.get("fields_stale") or data.get("specific_stale_reason")
            or data.get("loaded") is not True
            or (data.get("field_evidence") or {}).get("native_input") != "session_meta"):
        return {}
    return data


def session_identity(db, ref):
    """A manual terminal can be reused. Pin its observed SDK and native generation.

    The input ordinal can advance within a generation and is intentionally absent.
    """
    host, _, sid = ref.partition("/")
    data = _observed(db, host, sid)
    counter = pm_maintenance_repair_runtime.input_state({"inputState": data.get("native_input_state")})
    keys = ("profile_id", "workspace_id", "sdk_session_id")
    if (not counter or data.get("provenance") != "manual" or data.get("registry_origin")
            or data.get("agent_kind") not in SESSION_KINDS
            or not all(isinstance(data.get(key), str) and data[key] for key in keys)):
        return None
    return pr_delivery.digest({"host": host, "sid": sid, "epoch": counter["epoch"],
                               **{key: data[key] for key in (*keys, "agent_kind")}})


def _session(identity, agent, source, started_at, checked_at, kind, reason):
    return {"id": identity, "agent": agent if agent in SESSION_KINDS else "unknown",
            "source_ref": source, "started_at": started_at, "checked_at": checked_at, "kind": kind,
            "confidence": "unknown", "commits": [], "commit_at": {}, "reason": reason,
            "repository_id": None, "provider_origin": None,
            # A selected model or an agent-side numTurns counter cannot support a comparison.
            "model_id": None, "model_version": None, "client_version": None, "turn_count": None,
            "task_type": None, "ended_at": None, "human_takeover": None, "contributing_models": [], "diff_stats": None}


def _delivery(target, source, checked, commits, state):
    repo, rid = target.get("repository"), target.get("repository_id")
    number, provider = target.get("pull_number"), target.get("provider_origin")
    if (not isinstance(repo, str) or not _REPO.fullmatch(repo) or type(rid) is not int or rid <= 0
            or type(number) is not int or number <= 0 or not isinstance(provider, str) or not provider):
        return None
    return {"provider_origin": provider, "repository_id": rid, "repository": repo, "number": number,
            "url": f"https://github.com/{repo}/pull/{number}" if provider == "https://api.github.com" else None,
            "state": state, "stale": state == "open", "membership_confidence": "confirmed" if commits else "unknown",
            "verified": True, "checked_at": checked, "commits": sorted(set(commits)),
            # Historical receipts do not preserve the provider's event times.
            "opened_at": None, "merged_at": None, "source_ref": source}


def _publication(ops, principal, wid, child, session, original, out):
    if not pm_attempt_result_reads._has_table(ops.db, "pr_creation_receipts"):
        return
    page = pr_publication.list_creation_receipts(ops, principal, None, child["operation_id"], limit=50)
    out["partial"] |= page["next_after"] is not None
    for row in page["creation_receipts"]:
        rec = row["receipt"]
        if (not rec or rec["workspace_id"] != wid or rec["target_verified"] is not True
                or rec["child_operation_id"] != child["operation_id"]
                or rec["child_request_digest"] != pr_publication._child_digest(child)
                or rec["repository_id"] != session["repository_id"]
                or rec["provider_origin"] != session["provider_origin"]
                or rec["candidate_sha"] != rec["observed_head_sha"]
                or not _SHA.fullmatch(rec["candidate_sha"])):
            continue
        delivery = _delivery(rec, rec["publication_operation_id"], rec["created_at"],
                             [rec["candidate_sha"]], "open")
        if delivery:
            out["deliveries"].append(delivery)
            if original and _publication_matches(original, rec, child):
                sha = rec["candidate_sha"]
                session.update(confidence="confirmed", reason="delivered_candidate",
                               commits=[sha], commit_at={sha: original["observed_at"]},
                               source_ref=rec["publication_operation_id"], checked_at=rec["created_at"])


def _publication_matches(original, rec, child):
    # A completed, correlated first input, followed by a separately verified
    # publication for exactly that revision. This does not prove authorship.
    doc, result = original["document"], child["result"]
    fixed = doc.get("fixed_result_commit") or {}
    reservation = child["external_refs"].get("repository_reservation") or {}
    return bool(original["operation_id"] == child["operation_id"]
                and reservation.get("session_id") == result["session_id"]
                and reservation.get("created_at") is not None
                and original["source_generation"].endswith(":" + str(reservation["created_at"]))
                and original["turn_marker"] and original["turn_marker"] == result.get("message_id")
                and doc.get("turn_done") is True and doc.get("boundary") == "turn_done"
                and doc.get("turn_attribution") == "correlated"
                and fixed.get("source_kind") == "turn_end_observation"
                and fixed.get("source_id") == original["result_id"]
                and fixed.get("commit_sha") == rec["candidate_sha"] != result["source_sha"]
                and rec["base_sha"] == result["source_sha"]
                and _SHA.fullmatch(str(rec.get("candidate_tree")))
                and child["created_at"] <= original["observed_at"] <= rec["created_at"])


def _merge(ops, principal, row):
    """Use the admitted comparison for pre-squash membership, never the post-merge SHA."""
    merge = row.get("merge") or {}
    if merge.get("verified") is not True or merge.get("merged") is not True:
        return None
    op = ops.get(row["operation_id"], steps=False, principal=principal)
    expected = op["preconditions"]
    preview = pr_delivery.get_preview(ops.db, merge["preview_id"])
    target, selected = preview["target"], row["target"]
    scope = {k: v for k, v in preview.items() if k not in {"preview_id", "digest", "created_at", "expires_at"}}
    if (expected.get("preview_digest") != preview["digest"] or pr_delivery.digest(scope) != preview["digest"]
            or preview["provider"] != selected.get("provider_origin")
            or target.get("repository_id") != selected.get("repository_id")
            or target.get("number") != selected.get("pull_number")
            or target.get("head_sha") != merge["head_sha"] or target.get("base_sha") != merge["base_sha"]):
        return None
    commits = [c["sha"] for c in preview["commits"] if _SHA.fullmatch(c["sha"])]
    delivery = _delivery(selected, row["operation_id"], row["updated_at"], commits, "merged")
    if delivery:
        delivery.update(merge_sha=merge["merged_sha"])
    return delivery


def _result(ops, principal, wid, attempt_id, operation_id, session):
    recent = pm_attempt_results.receipts(ops.db, wid, attempt_id, limit=1, own_operation_id=operation_id)
    if not recent["receipts"]:
        return
    row = recent["receipts"][0]
    exact = pm_attempt_result_reads.read_fixed_receipt(
        ops, principal, wid, attempt_id, row["result_id"], row["digest"])
    if exact["execution_operation_id"] != operation_id:
        return
    rec = exact["receipt"]
    doc = rec["document"]
    session.update(result_id=rec["result_id"], result_checked_at=rec["observed_at"])
    if doc.get("turn_done") is True:
        session["ended_at"] = rec["observed_at"]
    summary = doc.get("changes_summary") or {}
    if (summary.get("complete") is True and _SHA.fullmatch(str(summary.get("base_commit")))
            and _SHA.fullmatch(str(summary.get("head_commit")))
            and all(type(summary.get(k)) is int and summary[k] >= 0
                    for k in ("file_count", "additions", "deletions"))):
        session["diff_stats"] = {"files": summary["file_count"], "additions": summary["additions"],
                                 "deletions": summary["deletions"]}
    if _SHA.fullmatch(str(rec.get("head_commit"))):
        session.update(confidence="inferred", reason="turn_end_head_only",
                       observed_head=rec["head_commit"], checked_at=rec["observed_at"])
    return rec


def _native(ops, principal, wid, child, proof, origin):
    """A hint only. No native resume or claim of control follows from this read."""
    if (not principal.allows("operate") or not pm_attempt_result_reads._is_writer_member(ops, principal, wid)
            or not pm_attempt_result_reads._is_attempt_controller(
                ops, principal, wid, controller_authority.operation_binding(child))):
        return {"available": False, "reason": "permission_required"}
    host, sid = proof["host"], proof["session_id"]
    data = _observed(ops.db, host, sid)
    reg = data.get("registry_origin") or {}
    inventory = ops.db.execute("""SELECT h.reachable,s.last_seen_at FROM hosts_observed h JOIN sessions_observed s
        USING(host) WHERE h.host=? AND s.session_id=?""", (host, sid)).fetchone()
    if not inventory or not inventory[0] or not 0 <= time.time() - inventory[1] <= 120:
        return {"available": False, "reason": "observation_stale"}
    fleet = ops.context.get("fleet")
    if (not fleet or host not in fleet.config.hosts or not data
            or data.get("sdk_session_id") != proof["sdk_session_id"]
            or data.get("workspace_id") != origin.get("bat_workspace_id")
            or data.get("profile_id") != origin.get("profile_id")
            or pm_maintenance_repair_runtime._host_binding(ops, host) != origin.get("host_binding_digest")
            or reg.get("start_operation_id") != child["operation_id"]
            or reg.get("controller_incarnation") != proof["registry_incarnation"]
            or reg.get("created_at") != origin["registry_created_at"]):
        return {"available": False, "reason": "session_changed"}
    return {"available": True, "reason": "revalidate_before_resume"}


def _managed(ops, principal, wid, wi, oid, attempt_id, out):
    child, binding = pm_execution_verification._source(ops, principal, wid, oid)
    if child["params"].get("work_item_id") != wi or binding["contract"]["package"]["work_item_id"] != wi:
        return
    result = child["result"]
    host, sid = result["host"], result["session_id"]
    if not pm_evidence._session_visible(ops, principal, wid, f"{host}/{sid}"):
        return
    saved = ops.db.execute("""SELECT response FROM operation_steps WHERE operation_id=?
        AND name='source.resolve' AND status='succeeded'""", (oid,)).fetchone()
    plan = pm_evidence._body(saved[0]) if saved else {}
    if (not plan or plan.get("operation_id") != oid or plan.get("target") != child["target"]
            or plan.get("session_id") != sid or plan.get("repository_id") != result.get("repository_id")
            or plan.get("binding_digest") != result.get("binding_digest")):
        out["partial"] = True
        return
    # The original registered creation operation names exactly one UUID session.
    identity = pr_delivery.digest({"host": host, "session": sid, "origin": oid})
    session = _session(identity, child["params"].get("agent", "claude"), oid, child["created_at"],
                       child["updated_at"], "coding", "no_fixed_result")
    session.update(repository_id=result["repository_id"], provider_origin=plan["config"]["provider_origin"],
                   attempt_id=attempt_id, ownership="managed")
    out["sessions"].append(session)
    original = _result(ops, principal, wid, attempt_id, oid, session) if attempt_id else None
    _publication(ops, principal, wid, child, session, original, out)
    if not pm_execution_runtime.relation(ops, child):
        return
    proof = pm_execution_runtime.proof(ops, principal, child)
    if (not proof or proof["runtime_status"] != "original_turn_completed"
            or proof["host"] != host or proof["session_id"] != sid
            or proof["workspace_id"] != wid or not _SHA.fullmatch(proof["candidate_commit"])
            or not _SHA.fullmatch(proof["tree_hash"])):
        return
    origin = pm_execution_runtime.origin(ops, child)
    if not origin:
        return
    session["started_at"] = origin["captured_at"]
    candidate = proof["candidate_commit"]
    if candidate != result["source_sha"]:
        session.update(confidence="confirmed", reason="delivered_candidate",
                       commits=[candidate], commit_at={candidate: proof["recorded_at"]},
                       source_ref=proof["observation_operation_id"], checked_at=proof["recorded_at"],
                       ended_at=proof["recorded_at"])
    else:
        session["reason"] = "unchanged_base"
    if not out["native"]["available"]:
        out["native"] = _native(ops, principal, wid, child, proof, origin)


def _manual(ops, principal, wid, row, op, out):
    host, _, sid = row["ref"].partition("/")
    if not pm_evidence._session_visible(ops, principal, wid, row["ref"]):
        return
    # An unclassified association is never a coding claim. Conversely, an
    # explicitly classified origin survives rotation but cannot target its replacement.
    params, result = op["params"], op["result"] or {}
    if (op["action"] != "work_item.link" or op["status"] != "succeeded" or params.get("kind") != "session"
            or params.get("ref") != row["ref"] or op["target"].get("work_item_id") != row["work_item_id"]):
        return
    frozen = result.get("session_identity")
    active = session_identity(ops.db, row["ref"])
    if not frozen and not active:
        return
    current = active and (not frozen or active == frozen)
    data = _observed(ops.db, host, sid) if current else {}
    kind, started = params.get("session_kind"), params.get("started_at")
    classified = (isinstance(frozen, str) and re.fullmatch("[0-9a-f]{64}", frozen)
                  and kind in ("coding", "research") and type(started) in (int, float)
                  and 0 < started <= row["linked_at"])
    session = _session(frozen or active, data.get("agent_kind"), op["operation_id"],
                       started if classified else None, row["linked_at"],
                       kind if classified else "unknown", "manual_read_only" if current else "session_changed")
    session.update(ownership="manual", link_id=row["link_id"])
    out["sessions"].append(session)


def _checkpoint(ops, principal, row, out):
    ref = row["ref"]
    pm_source_lineage.require(ops.db, principal, "checkpoint", ref)
    cp = ops.db.execute("""SELECT checkpoint_id,host,workspace_id,commit_sha,head_sha,captured_at,operation_id
        FROM checkpoints WHERE checkpoint_id=?""", (ref,)).fetchone()
    if not cp or not _SHA.fullmatch(cp["commit_sha"]):
        return
    capture = ops.get(cp["operation_id"], steps=False, principal=principal)
    if (capture["action"] != "checkpoint.create" or capture["status"] != "succeeded"
            or capture["result"].get("checkpoint_id") != ref or capture["result"].get("commit") != cp["commit_sha"]):
        return
    if not principal.allows("start"):
        out["checkpoint"] = {"available": False, "reason": "permission_required"}
        return
    fleet = ops.context.get("fleet")
    if not fleet or cp["host"] not in fleet.config.hosts or not cp["workspace_id"]:
        return
    host, runner = cp["host"], ops.context.get("git_runner")
    if not (fleet.writes_enabled(host) and fleet.orchestrate_enabled(host)
            and fleet.config.host(host).managed_roots and runner and runner.available(host)):
        if not out["checkpoint"]["available"]:
            out["checkpoint"] = {"available": False, "reason": "checkpoint_unavailable"}
        return
    if cp["captured_at"] >= out["checkpoint"].get("checked_at", 0):
        out["checkpoint"] = {"available": True, "checkpoint_id": ref, "checked_at": cp["captured_at"],
                             "commit": cp["commit_sha"], "reason": "revalidate_before_start"}


def _links(ops, principal, wid, wi, out):
    rows = ops.db.execute("""SELECT * FROM work_item_links WHERE work_item_id=? AND removed_at IS NULL
        AND kind IN ('session','checkpoint') ORDER BY link_id DESC LIMIT ?""", (wi, _LIMIT + 1)).fetchall()
    out["partial"] |= len(rows) > _LIMIT
    for row in rows[:_LIMIT]:
        try:
            op = ops.get(row["link_operation"], steps=False, principal=principal)
            if row["kind"] == "session":
                _manual(ops, principal, wid, row, op, out)
            else:
                _checkpoint(ops, principal, row, out)
        except OperationError:
            continue
    if not pm_attempt_result_reads._has_table(ops.db, "pm_external_links"):
        return
    # Excerpts can establish context only. Check their source grant without
    # opening any excerpt or using its body to infer an execution or a commit.
    rows = ops.db.execute("""SELECT link_id, creation_operation_id FROM pm_external_links
        WHERE workspace_id=? AND work_item_id=? AND state='active' ORDER BY sequence DESC LIMIT ?""",
        (wid, wi, _LIMIT + 1)).fetchall()
    out["partial"] |= len(rows) > _LIMIT
    for row in rows[:_LIMIT]:
        if pm_external_history_links.operation_visible(
                ops.db, principal, {"operation_id": row["creation_operation_id"]}):
            out["history_links"].append(row["link_id"])


def empty():
    return {"sessions": [], "deliveries": [], "deployment": "unknown", "partial": False,
           "history_links": [], "native": {"available": False, "reason": "session_unverified"},
           "checkpoint": {"available": False, "reason": "no_verified_checkpoint"}}


def has_sources(db, wid, wi):
    """Cheap absence check after the binding and Work visibility checks.

    Only skip empty evidence readers in the same SQLite snapshot. Never
    project a positive match directly, since each source has its own grant.
    """
    if pm_source_lineage.roots(db, "work_item", wi):
        return True
    return db.execute("""SELECT
        EXISTS(SELECT 1 FROM work_attempts WHERE workspace_id=:wid AND work_item_id=:wi)
        OR EXISTS(SELECT 1 FROM work_item_links WHERE work_item_id=:wi
                  AND removed_at IS NULL AND kind IN ('session','checkpoint'))
        OR EXISTS(SELECT 1 FROM pm_external_links WHERE workspace_id=:wid AND work_item_id=:wi AND state='active')
        OR EXISTS(SELECT 1 FROM pm_evidence_captures WHERE workspace_id=:wid AND work_item_id=:wi)""",
        {"wid": wid, "wi": wi}).fetchone()[0]


@_snapshot_read
def collect(ops, principal, workspace_id, work_item_id):
    """Return bounded, source-filtered facts for one original Work association."""
    wid, wi = workspace_id, work_item_id
    if not principal.allows("observe"):
        raise OperationError("FORBIDDEN", "Work evidence requires observe", 403)
    pm_workspace.require_member(ops.db, principal, wid)
    pm_source_lineage.require(ops.db, principal, "work_item", wi)
    item = work_items._get_item(ops.db, wi, active=True)
    binding = pm_evidence._binding(ops.db, wid, wi)
    if not binding or item["project_id"] != binding["project_id"]:
        raise OperationError("NOT_FOUND", "Work evidence unavailable", 404)
    out = empty()
    _links(ops, principal, wid, wi, out)
    attempts = pm_work_start.list_attempts(ops, principal, wid, wi, limit=_LIMIT)
    pages = pm_delivery_lineage.for_work(ops, principal, wid, wi, limit=_LIMIT)
    out["partial"] |= (attempts["next_cursor"] is not None or attempts["visibility_filtered"]
                       or pages["next_after"] is not None or pages["source_visibility_filtered"])
    # Batch children use the original package and may have no work.start Attempt.
    originals = {p["operation_id"]: None for p in pages["original_packages"]}
    for attempt in attempts["attempts"]:
        if attempt["stage"] == "started" and attempt["execution_operation_id"]:
            originals[attempt["execution_operation_id"]] = attempt["attempt_id"]
    out["partial"] |= len(originals) > _LIMIT
    for oid, attempt_id in list(originals.items())[:_LIMIT]:
        try:
            _managed(ops, principal, wid, wi, oid, attempt_id, out)
        except OperationError:
            out["partial"] = True
    deployed = set()
    for row in pages["deliveries"]:
        try:
            delivery = _merge(ops, principal, row)
        except OperationError:
            out["partial"] = True
            continue
        if delivery:
            out["deliveries"].append(delivery)
        deployment = row.get("deployment") or {}
        if deployment.get("verified") is True and deployment.get("is_current") is True:
            target = row["target"]
            deployed.add((target.get("provider_origin"), target.get("repository_id"), deployment.get("source_sha")))
    merged = {(d["provider_origin"], d["repository_id"], d["merge_sha"])
              for d in out["deliveries"] if d["state"] == "merged"}
    if not out["partial"] and merged and merged <= deployed:
        out["deployment"] = "verified"
    return out
