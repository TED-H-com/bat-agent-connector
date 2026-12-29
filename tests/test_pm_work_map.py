"""Cross-repository projection, evidence cohorts, HTTP/RPC/MCP parity and revocation."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from bat_agent_connector import mcp_server, pm_reads, pm_work_map, pm_work_map_stats, work_items
from bat_agent_connector.operations import OperationError
from tests.test_api_v1 import daemon, http, served, token  # noqa: F401
from tests.test_pm_discussions import OUTSIDER, OWNER, READER, member, workspace
from tests.test_pm_evidence import bind_project, bind_work, item, ops, prepared, project  # noqa: F401
from tests.test_pm_run_api import unpack


def test_same_cohort_squash_and_weekly_traffic_are_distinct():
    day = 86400
    monday = 1767571200
    cutoff = monday + 21 * day
    repo = {"provider_origin": "https://api.github.com", "repository_id": 12}
    c1, c2 = "a" * 40, "b" * 40
    s1 = dict(repo, id="S1", kind="coding", agent="claude", started_at=monday,
              confidence="confirmed", commits=[c1], commit_at={c1: monday + 1800})
    s2 = dict(s1, id="S2", agent="codex", commits=[c2], commit_at={c2: monday + 3900})
    s3 = dict(s2, id="S3", confidence="inferred", reason="same_branch")
    s4 = dict(s3, id="S4", kind="research")
    pr = dict(repo, verified=True, number=8, state="merged", checked_at=cutoff, opened_at=monday + day,
              merged_at=monday + 2 * day, commits=[c1, c2], merge_sha="c" * 40)
    old = dict(pr, number=7, commits=[], opened_at=monday - day)
    def run(*pulls, now=cutoff):
        return pm_work_map_stats.calculate([s1, s1, s2, s3, s4], pulls, monday, monday + 7 * day, now)
    first = dict(old, commits=[c1])
    second = dict(pr, commits=[c2])
    assert pm_work_map_stats.agent_deliveries([s1], [first, second]) == [first]
    assert pm_work_map_stats.agent_deliveries([s2], [first, second]) == [second]
    assert not pm_work_map_stats.agent_deliveries([s3], [first, second])
    cohort, flow = run(pr, pr, old)
    assert [cohort[k] for k in ("sessions", "commit", "pr", "merge")] == [3, 2, 2, 2]
    assert cohort["drilldown"]["unattributed"] == ["S3"]
    assert cohort["drilldown"]["research"] == ["S4"]
    assert flow["prs_opened"] == 1 and flow["prs_merged"] == 2
    assert flow["commits"] == [c1, c2]
    assert run(dict(pr, repository_id=13))[0]["pr"] == 0
    assert run(dict(pr, state="closed", merged_at=None, checked_at=monday + 600000))[0]["merge"] == 0
    assert run(dict(pr, merged_at=cutoff))[0]["merge"] == 0
    early, traffic = run(pr, now=monday + day)
    assert early["observing"] == 3 and early["sessions"] == 0
    assert early["provisional"]["commit"] == 2 and early["provisional"]["merge"] == 0
    assert traffic["prs_merged"] == 0
    recent = run(pr, pr, old, now=monday + 3 * day)[0]["provisional"]
    assert [recent[k] for k in ("sessions", "commit", "pr", "merge")] == [3, 2, 2, 2]
    assert recent["drilldown"]["merge"] == ["S1", "S2"]
    assert not cohort["provisional"]["sessions"]
    assert run(dict(pr, commits=[]))[0]["pr"] == 0
    receipt = dict(pr, opened_at=None, merged_at=None, source_ref="merge-receipt")
    dates = dict(pr, commits=[], merge_sha=None)
    for sources in ((receipt, dates), (dates, receipt)):
        assert run(*sources)[0]["merge"] == 2
    assert run(receipt, dict(dates, merge_sha="d" * 40))[0]["merge"] == 0
    assert run(dict(receipt, state="open"), dates)[0]["merge"] == 0
    assert run(receipt, dict(dates, state="closed", merged_at=None))[0]["merge"] == 0


def test_midnight_crossing_dst_and_invalid_selectors():
    now = datetime(2026, 3, 9, 12, tzinfo=timezone.utc).timestamp()
    left, right = pm_work_map_stats.interval(now, "yesterday", "America/New_York")
    assert right - left == 23 * 3600
    for period, tz in (("all", "../UTC"), ("all", "not/a/zone"), ("bogus", "UTC")):
        with pytest.raises(OperationError):
            pm_work_map_stats.interval(now, period, tz)


async def test_cross_workspace_distinct_work_and_revocation(ops):  # noqa: F811
    target = await prepared(ops)
    wid, wi = target["workspace_id"], target["work_item_id"]
    pid = work_items._get_item(ops.db, wi)["project_id"]
    for index in range(2):
        ws = await workspace(ops)
        await member(ops, ws, READER.actor, "reader")
        if index:
            pid = await project(ops, "Withdrawn project")
            wi = await item(ops, pid, "Withdrawn work")
        await bind_project(ops, ws["workspace_id"], pid)
        await bind_work(ops, {"workspace_id": ws["workspace_id"], "work_item_id": wi})
    assert len(pm_work_map.read(ops, READER)["projects"]) == 2
    await member(ops, ws, READER.actor, None)
    before = ops.db.total_changes
    data = pm_work_map.read(ops, READER)
    assert len(data["projects"]) == 1 and "Withdrawn" not in str(data)
    topics = data["projects"][0]["topics"]
    assert len(topics) == 1 and len(topics[0]["locations"]) == 2
    assert len(pm_work_map.read(ops, READER, workspace_id=wid)["projects"][0]["topics"][0]["locations"]) == 1
    for locale in ("en", "zh-TW"):
        preview = pm_work_map.preview(ops, READER, **target, locale=locale)
        assert preview["handoff"]["available"] and not preview["checkpoint"]["available"]
        assert target["work_item_id"] in preview["prompt"]
    assert pm_work_map.read(ops, OUTSIDER)["projects"] == []
    with pytest.raises(OperationError):
        pm_work_map.preview(ops, READER, workspace_id=ws["workspace_id"], work_item_id=wi)
    assert ops.db.total_changes == before


async def test_http_rpc_mcp_no_writes_and_invalid_body(served, monkeypatch):  # noqa: F811
    d, port = served
    target = await prepared(d.ops)
    auth = token(d, OWNER.actor, *OWNER.scopes)
    other = token(d, "no_access", "observe")
    path = "/api/v1/pm/work-map"
    url = path + "/handoff-preview"
    before = d.journal.db.total_changes
    status, result = await http(port, "GET", path, tok=auth)
    assert status == 200, result
    assert len(result["projects"]) == 1
    assert (await http(port, "GET", path + "?agent=&agent=x", tok=auth))[0] == 422
    assert (await http(port, "POST", url, tok=auth, body=target))[0] == 200
    assert (await http(port, "POST", url, tok=other, body=target))[0] == 404
    assert (await http(port, "POST", url, tok=auth, body={**target, "start": True}))[0] == 422
    rpc = await d.call_api("pm_work_map", {}, OWNER)
    assert result["projects"] == rpc["projects"]
    monkeypatch.setenv("BATC_TASK_URL", f"http://127.0.0.1:{port}/rpc")
    monkeypatch.setenv("BATC_API_TOKEN", auth)
    server, fleet = mcp_server.build_server(d.fleet.config, read_only=True, principal_only=True)
    try:
        assert unpack(await server.call_tool("pm_work_map", {}))["projects"] == result["projects"]
        assert unpack(await server.call_tool("pm_work_handoff_preview", target))["handoff"]["available"]
    finally:
        await fleet.close()
    assert d.journal.db.total_changes == before
    with pytest.raises(OperationError):
        pm_reads.read(d.ops, OWNER, "pm_work_map", {"include_hidden": True})


async def test_suite_scope_must_match_one_authorized_binding_and_survive_recheck(ops):  # noqa: F811
    import hashlib
    import json
    from types import SimpleNamespace

    from bat_agent_connector.config import GitHubConfig, GitHubRepo, HostConfig, RepositorySyncConfig

    target = await prepared(ops)
    wid = target["workspace_id"]
    repo = "example/product"
    pin = "AB" * 32
    host = HostConfig("local", "wss://localhost", pin, "env:TEST_TOKEN", profile_id="personal")
    ops.context["fleet"] = SimpleNamespace(config=SimpleNamespace(hosts={"local": host}))
    sync = RepositorySyncConfig("https://github.com/example/product.git", (("local", "folder-1"),))
    ops.context["github_config"] = GitHubConfig(repos={repo: GitHubRepo(repo, sync=sync)})
    digest = hashlib.sha256(json.dumps([pin, "personal", "folder-1"], separators=(",", ":")).encode()).hexdigest()
    selected = pm_work_map.read(ops, READER, bat_scope=digest)
    assert selected["workspace_id"] == wid and selected["bat_scope"] == digest
    assert pin not in str(selected) and len(selected["projects"]) == 1
    assert pm_work_map.preview(ops, READER, bat_scope=digest, **target)["work_item_id"] == target["work_item_id"]
    with pytest.raises(OperationError):
        pm_work_map.read(ops, READER, bat_scope="0" * 64)
    with pytest.raises(OperationError):
        pm_work_map.read(ops, OUTSIDER, bat_scope=digest)
    from bat_agent_connector import board_github
    board_github.install(ops)
    pid = selected["projects"][0]["project_id"]
    ops.db.execute("""INSERT INTO board_github_sync
        (project_id, workspace_id, repository, revision, enabled, principal) VALUES (?,?,?,1,0,'{}')""",
        (pid, wid, "other/rebound"))
    with pytest.raises(OperationError):
        pm_work_map.read(ops, READER, bat_scope=digest)
    with pytest.raises(OperationError):
        pm_work_map.preview(ops, READER, bat_scope=digest, **target)
    ops.db.execute("UPDATE board_github_sync SET repository=?", (repo,))
    assert pm_work_map.read(ops, READER, bat_scope=digest)["workspace_id"] == wid
    await bind_project(ops, wid, await project(ops, "Second possible match"))
    with pytest.raises(OperationError):
        pm_work_map.preview(ops, READER, bat_scope=digest, **target)
    with pytest.raises(OperationError):
        pm_work_map.read(ops, READER, bat_scope=digest)
