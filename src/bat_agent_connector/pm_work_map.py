"""Cross-workspace Work map. A per-request projection of existing authorized records."""
from __future__ import annotations

import hashlib
import json
import re
import time

from . import (
    pm_access,
    pm_evidence,
    pm_lifecycle_gates,
    pm_quality_projections,
    pm_read_cache,
    pm_source_lineage,
    pm_thread_contexts,
    pm_work_map_evidence,
    pm_work_map_sync,
    pm_workspace,
    work_items,
)
from . import (
    pm_work_map_stats as stats,
)
from .operations import OperationError
from .pm_release_baselines import _snapshot

RULES = "funnel_v1"
MAX_WORK = 500


def _validate(principal, **fields):
    if not principal.allows("observe"):
        raise OperationError("FORBIDDEN", "Work Map requires observe", 403)
    for key, value in fields.items():
        if value is not None and (not isinstance(value, str) or not re.fullmatch({
                "workspace_id": r"ws_[0-9a-f]{32}", "project_id": work_items.PROJECT_ID,
                "work_item_id": work_items.WORK_ITEM_ID, "agent": r"[a-zA-Z0-9_.-]{1,64}"}[key], value)):
            raise OperationError("INVALID_PARAMS", "Invalid Work Map selector", 422)


def _bindings(reader, ops, principal, wid, **params):
    after = 0
    while True:
        page = reader(ops, principal, wid, after=after, **params)
        yield from page["bindings"]
        after = page["next_cursor"]
        if after is None:
            break


def _visible(ops, principal, wid, binding):
    pm_thread_contexts.resolve(ops, principal, wid, {"kind": "work_item", "id": binding["work_item_id"]})
    if binding["plan_revision_id"]:
        pm_thread_contexts.resolve(ops, principal, wid, {"kind": "plan_revision", "id": binding["plan_revision_id"]})
    item = work_items._get_item(ops.db, binding["work_item_id"], active=True)
    if item["project_id"] != binding["project_id"]:
        raise OperationError("NOT_FOUND", "Work binding changed", 404)
    return item


def _quality(ops, principal, wid, binding, version):
    capture = pm_evidence.latest_capture(ops, principal, wid, binding["work_item_id"])["capture"]
    if not capture or capture["binding_id"] != binding["binding_id"] or capture.get("source_work_version") != version:
        return "unknown"
    quality = pm_quality_projections.card_quality(ops, principal, wid, binding, capture)
    if "qualified" not in quality:
        return "unknown"
    return "approved" if quality["qualified"] else "pending"


def _linked(item, facts, pulls):
    deliveries = list(facts["deliveries"])
    keys = {stats.pr_key(d) for d in deliveries}
    candidates = {(*stats.repo(s), sha) for s in facts["sessions"] if s["confidence"] == "confirmed"
                  for sha in s["commits"]}
    ext = item.get("external") or {}
    for pr in pulls:
        board = (ext.get("kind") == "pull_request" and ext.get("repository_id") == pr["repository_id"]
                 and ext.get("number") == pr["number"] and ext.get("url") == pr["url"])
        if board or stats.pr_key(pr) in keys or any((*stats.repo(pr), sha) in candidates for sha in pr["commits"]):
            deliveries.append(pr)
    return stats.latest(deliveries)


def _topic(ops, principal, ws, binding, pulls, stopped, *, check_empty=False):
    wid, wi = ws["workspace_id"], binding["work_item_id"]
    item = _visible(ops, principal, wid, binding)
    if check_empty and not pm_work_map_evidence.has_sources(ops.db, wid, wi):
        facts, acceptance = pm_work_map_evidence.empty(), "unknown"
    else:
        facts = pm_work_map_evidence.collect(ops, principal, wid, wi)
        acceptance = _quality(ops, principal, wid, binding, item["version"])
    deliveries = _linked(item, facts, pulls)
    completion = work_items.completion(item)
    state = stopped or completion["display_state"]
    external = item.get("external") or {}
    lane = work_items.source_lane(item)
    # Imported cards keep their original local claim. A provider closing an
    # untouched import neither approves it nor creates a new local to-do.
    if (not stopped and not external.get("manual") and not item["steps"] and not item["acceptance"]
            and not facts.get("blocker") and acceptance != "pending" and lane):
        state = lane if external.get("availability") == "current" else "unknown"
    blocker = facts.get("blocker")
    blocked = not stopped and (state == "waiting" or bool(blocker) or acceptance == "pending")
    next_step = next((s["text"] for s in item["steps"] if not s["done"]), None)
    source = "work.steps" if next_step else None
    if acceptance == "pending" and item["acceptance"]:
        next_step, source = item["acceptance"], "work.acceptance"
    if not next_step:
        next_step, source = facts.get("next_step"), facts.get("next_step_source")
    updates = [item["updated_at"], *(d.get("updated_at") or d.get("merged_at") or d.get("opened_at") or 0 for d in deliveries),
               *(s.get("ended_at") or s.get("started_at") or 0 for s in facts["sessions"])]
    checks = [d.get("checked_at") or 0 for d in deliveries] + [s.get("checked_at") or 0 for s in facts["sessions"]]
    return {"work_item_id": wi, "title": item["title"], "state": state, "work_state": completion["display_state"],
            "locations": [{"workspace_id": wid, "name": ws["name"]}],
            "sessions": facts["sessions"], "deliveries": deliveries, "partial": facts["partial"],
            "blocked": bool(blocked), "blocker": blocker or ("acceptance" if acceptance == "pending" else
                "waiting" if state == "waiting" else None),
            "next_step": next_step[:500] if next_step and not stopped else None,
            "next_step_source": source, "updated_at": max(updates), "checked_at": max(checks or [0]) or item["updated_at"],
            "acceptance": acceptance, "deployment": facts["deployment"],
            "post_merge_churn_14d": None, "work_approved": completion["approved"]}, facts


def _combine(previous, current):
    if previous is None:
        return current
    # Keep the most relevant location first so its blocker, next step and
    # preview all refer to the same workspace.
    def priority(row):
        return (row["state"] not in pm_lifecycle_gates.STOPPED, row["blocked"],
                row["acceptance"] == "pending", row["checked_at"])
    if priority(current) > priority(previous):
        previous, current = current, previous
    previous["locations"].extend(current["locations"])
    previous["sessions"].extend(current["sessions"])
    previous["deliveries"] = stats.latest(previous["deliveries"] + current["deliveries"])
    previous["partial"] |= current["partial"]
    previous["stale"] |= current["stale"]
    for key in ("checked_at", "updated_at"):
        previous[key] = max(previous[key], current[key])
    for key in ("acceptance", "deployment"):
        if current["state"] not in pm_lifecycle_gates.STOPPED and (previous[key] == "unknown" or current[key] == "pending"):
            previous[key] = current[key]
    return previous


def _rank(topic):
    inactive = (topic["state"] not in {"todo", "doing", "waiting", "awaiting_approval"}
                and not (topic["state"] == "done" and topic["acceptance"] == "pending"))
    pending = any(d["state"] == "open" and d["verified"] and not d.get("stale", topic["stale"])
                  for d in topic["deliveries"])
    return (4 if inactive else 0 if topic["blocked"] else 1 if pending else 2, topic["updated_at"])


def _resolve_bat(ops, principal, digest):
    """A route hint is not authority. Require one current exact binding in the caller's visible set."""
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise OperationError("INVALID_PARAMS", "Invalid BAT selector", 422)
    github, fleet = ops.context.get("github_config"), ops.context.get("fleet")
    repos = set()
    for name, repo in (github.repos.items() if github and fleet else ()):
        for host, workspace in repo.sync.bindings if repo.sync else ():
            config = fleet.config.hosts.get(host)
            if not config or not config.profile_id or not config.fingerprint:
                continue
            binding = [config.fingerprint.upper(), config.profile_id, workspace]
            raw = json.dumps(binding, ensure_ascii=False, separators=(",", ":")).encode()
            if hashlib.sha256(raw).hexdigest() == digest:
                repos.add(name.lower())
    matches = set()
    if len(repos) == 1 and pm_source_lineage._table(ops.db, "pm_project_bindings"):
        for ws in pm_workspace.list_workspaces(ops.db, principal):
            wid = ws["workspace_id"]
            for link in _bindings(pm_evidence.list_projects, ops, principal, wid):
                if not pm_access.operation_source_visible(ops.db, principal, link["operation_id"]):
                    continue
                project = work_items._get_project(ops.db, link["project_id"])
                if not project["archived"] and {r.lower() for r in project["repositories"]} == repos:
                    matches.add((wid, project["project_id"]))
    if len(matches) != 1:
        raise OperationError("NOT_FOUND", "No unique authorized workspace binding", 404)
    wid, pid = matches.pop()
    if pm_source_lineage._table(ops.db, "board_github_sync"):
        # The Board can be rebound independently of the project. A scoped
        # route cannot silently switch repositories or inherit retained cards.
        repo, = repos
        mismatch = ops.db.execute("""SELECT
            EXISTS(SELECT 1 FROM board_github_sync WHERE project_id=? AND lower(repository)<>?)
            OR EXISTS(SELECT 1 FROM work_items WHERE project_id=? AND archived_at IS NULL
                      AND github_external IS NOT NULL
                      AND lower(json_extract(github_external, '$.repository')) IS NOT ?)""",
            (pid, repo, pid, repo)).fetchone()[0]
        if mismatch:
            raise OperationError("NOT_FOUND", "Workspace repository binding changed", 404)
    return wid, pid


def _projects(ops, principal, workspaces, selected, scoped=False):
    projects, partial, count = {}, False, 0
    if not pm_source_lineage._table(ops.db, "pm_project_bindings"):
        return projects, True
    check_empty = all(pm_source_lineage._table(ops.db, table) for table in
                      ("work_attempts", "work_item_links", "pm_external_links", "pm_evidence_captures"))
    for ws in workspaces:
        wid = ws["workspace_id"]
        stage = pm_lifecycle_gates.head(ops.db, wid)["stage"]
        for link in _bindings(pm_evidence.list_projects, ops, principal, wid):
            pid = link["project_id"]
            if not pm_access.operation_source_visible(ops.db, principal, link["operation_id"]):
                continue
            project = work_items._get_project(ops.db, pid)
            if project["archived"]:
                continue
            if scoped and pid != selected:
                continue
            group = projects.setdefault(pid, {"name": project["name"], "project_id": pid, "topics": {},
                                               "stale": False, "pulls": []})
            if selected and pid != selected:
                continue
            remote = (pm_work_map_sync.read(ops, principal, wid, pid) if "project.github.sync" in ops.actions
                      else {"partial": True, "stale": True, "deliveries": []})
            group["stale"] |= remote["stale"]
            partial |= remote["partial"]
            group["pulls"].extend(remote["deliveries"])
            for binding in _bindings(pm_evidence.list_work, ops, principal, wid, project_id=pid):
                if binding["project_binding_id"] != link["binding_id"]:
                    continue
                if count >= MAX_WORK:
                    partial = True
                    break
                try:
                    row, _ = _topic(ops, principal, ws, binding, remote["deliveries"],
                                    stage if stage in pm_lifecycle_gates.STOPPED else None,
                                    check_empty=check_empty)
                except OperationError as exc:
                    if exc.status not in (403, 404, 409, 413):
                        raise
                    partial |= exc.status in (409, 413)
                    continue
                row["stale"] = remote["stale"]
                partial |= row["partial"]
                wi = binding["work_item_id"]
                group["topics"][wi] = _combine(group["topics"].get(wi), row)
                count += 1
    return projects, partial


def read(ops, principal, *, workspace_id=None, project_id=None, agent=None, bat_scope=None, period="last7", timezone="America/New_York"):
    _validate(principal, workspace_id=workspace_id, project_id=project_id, agent=agent)
    now = time.time()
    start, end = stats.interval(now, period, timezone)
    with _snapshot(ops.db), pm_read_cache.scope(ops.db, principal):
        if bat_scope is not None:
            wid, pid = _resolve_bat(ops, principal, bat_scope)
            if workspace_id not in (None, wid) or project_id not in (None, pid):
                raise OperationError("NOT_FOUND", "Workspace scope changed", 404)
            workspace_id, project_id = wid, pid
        spaces = ([pm_workspace.require_member(ops.db, principal, workspace_id)] if workspace_id
                  else pm_workspace.list_workspaces(ops.db, principal))
        groups, partial = _projects(ops, principal, spaces, project_id, bat_scope is not None)
    projects, sessions, deliveries, agents = [], [], [], set()
    filters = {"projects": [{"project_id": k, "name": p["name"]} for k, p in groups.items()]}
    for pid, group in groups.items():
        if project_id and project_id != pid:
            continue
        topics = []
        pulls = group.pop("pulls")
        for topic in group["topics"].values():
            topic["agents"] = sorted({s["agent"] for s in topic["sessions"]})
            agents.update(topic["agents"])
            if agent and agent not in topic["agents"]:
                continue
            topics.append(topic)
            sessions.extend(s for s in topic["sessions"] if not agent or s["agent"] == agent)
            deliveries.extend(topic["deliveries"])
            topic["sessions"] = list({s["id"]: s for s in topic["sessions"]}.values())
        if not agent:
            deliveries.extend(pulls)
        if topics or not agent:
            group["topics"] = sorted(topics, key=_rank)
            projects.append(group)
    projects.sort(key=lambda p: _rank(p["topics"][0]) if p["topics"] else (5, 0))
    filters["agents"] = sorted(agents)
    if agent:
        deliveries = stats.agent_deliveries(sessions, deliveries)
    cohort, flow = stats.calculate(sessions, deliveries, start, end, now)
    data = {"version": 1, "workspace_id": workspace_id, "bat_scope": bat_scope, "rules_version": RULES, "timezone": timezone, "period": period,
            "as_of": now, "from": start, "until": end, "projects": projects, "filters": filters,
            "coverage": {"partial": partial, **{key: cohort[key] for key in ("unknown", "research", "unattributed")}},
            "cohort": cohort, "flow": flow}
    data["snapshot_id"] = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    return data


_REASONS = {
    "permission_required": ("Insufficient permission", "權限不足"),
    "observation_stale": ("Session observation expired", "工作階段觀測資料已過期"),
    "session_changed": ("Session identity has changed", "原始工作階段已輪替"),
    "session_unverified": ("Original session unavailable or unverified", "原始工作階段已失效或無法核對"),
    "checkpoint_unavailable": ("Managed continuation is unavailable on the original host",
                               "原主機目前不支援從檢查點建立託管工作"),
    "no_verified_checkpoint": ("No verified checkpoint", "沒有已驗證的檢查點"),
    "revalidate_before_resume": ("Recheck the session before resuming", "續談前須核對原始工作階段"),
    "revalidate_before_start": ("Recheck the fixed commit and HEAD before starting", "開工前須核對固定版本和目前 HEAD"),
    "stopped": ("Workspace paused or closed", "工作區已暫停或結案"),
    "summary": ("Copy only. No agent will be contacted.", "僅供複製，不會聯絡 Agent。"),
}


def preview(ops, principal, *, workspace_id=None, work_item_id=None, locale="en", bat_scope=None):
    """Never run a provider, prepare a PM run, query Git or substitute a newer session."""
    _validate(principal, workspace_id=workspace_id, work_item_id=work_item_id)
    if not workspace_id or not work_item_id or locale not in ("en", "zh-TW"):
        raise OperationError("INVALID_PARAMS", "Choose a workspace, Work and supported language", 422)
    zh = locale == "zh-TW"
    with _snapshot(ops.db), pm_read_cache.scope(ops.db, principal):
        ws = pm_workspace.require_member(ops.db, principal, workspace_id)
        binding = pm_evidence._binding(ops.db, workspace_id, work_item_id)
        if not binding:
            raise OperationError("NOT_FOUND", "Work unavailable", 404)
        if bat_scope is not None and _resolve_bat(ops, principal, bat_scope) != (workspace_id, binding["project_id"]):
            raise OperationError("NOT_FOUND", "Workspace scope changed", 404)
        link = ops.db.execute("SELECT operation_id FROM pm_project_bindings WHERE workspace_id=? AND binding_id=? AND project_id=?",
                              (workspace_id, binding["project_binding_id"], binding["project_id"])).fetchone()
        if not link or not pm_access.operation_source_visible(ops.db, principal, link["operation_id"]):
            raise OperationError("NOT_FOUND", "Work unavailable", 404)
        project = work_items._get_project(ops.db, binding["project_id"], active=True)
        stopped = pm_lifecycle_gates.head(ops.db, workspace_id)["stage"] in pm_lifecycle_gates.STOPPED
        pulls = (pm_work_map_sync.read(ops, principal, workspace_id, project["project_id"])["deliveries"]
                 if "project.github.sync" in ops.actions else [])
        topic, evidence = _topic(ops, principal, ws, binding, pulls, "paused" if stopped else None)

    def option(data):
        code = data["reason"]
        return {**data, "reason_code": code, "reason": _REASONS.get(code, ("Unverified", "未核對"))[zh]}

    prs = ", ".join(f"{d['repository']}#{d['number']} ({d['state']})" for d in topic["deliveries"][:12])
    heading = f"{project['name']} / {topic['title']} ({work_item_id})"
    statuses = f"PR {prs or '—'}"
    if zh:
        details = f"工作 {topic['state']} · 驗收 {topic['acceptance']} · 上線 {topic['deployment']}"
        steps = "下一步依據 " + (topic["next_step_source"] or "待核對") + " · " + (topic["next_step"] or "請先查閱原始工作紀錄。")
        guard = "請先核對主機、工作區、儲存庫、工作樹與目前 HEAD。以下是參考資料，未授權修改或執行命令。"
    else:
        details = f"Work {topic['state']} · Acceptance {topic['acceptance']} · Deployment {topic['deployment']}"
        steps = "Next step (" + (topic["next_step_source"] or "unverified") + ") " + (topic["next_step"] or "Review the original work record.")
        guard = "Check the host, workspace, repository, worktree and HEAD first. The reference below grants no permission to edit or run commands."
    lines = [heading, statuses, details]
    if topic["blocker"]:
        lines.append(("阻塞原因 " if zh else "Blocker ") + topic["blocker"])
    checkpoint = evidence["checkpoint"]
    if checkpoint.get("commit"):
        lines.append(("固定版本 " if zh else "Fixed revision ") + checkpoint["commit"])
    summary = "\n".join([*lines, steps])
    paused = {"available": False, "reason": "stopped"}
    return {"workspace_id": workspace_id, "work_item_id": work_item_id, "bat_scope": bat_scope, "checked_at": topic["checked_at"],
            "summary": summary, "prompt": guard + "\n\n" + summary, "head_status": "unverified",
            "native": option(paused if stopped else evidence["native"]),
            "checkpoint": option(paused if stopped else checkpoint),
            "handoff": option({"available": True, "reason": "summary"})}
