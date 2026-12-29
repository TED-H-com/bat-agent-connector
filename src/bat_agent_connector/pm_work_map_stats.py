"""Session cohort and calendar traffic. All inputs are already visibility-filtered."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .operations import OperationError

DAYS = 14
WINDOW = DAYS * 86400
PERIODS = ("yesterday", "week", "last7", "last30", "all")


def interval(as_of, period, timezone):
    if period not in PERIODS or not isinstance(timezone, str) or not 0 < len(timezone) <= 96:
        raise OperationError("INVALID_PARAMS", "Invalid time range", 422)
    try:
        now = datetime.fromtimestamp(as_of, ZoneInfo(timezone))
    except (ValueError, ZoneInfoNotFoundError, OSError):
        raise OperationError("INVALID_PARAMS", "Use an IANA time zone", 422) from None
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "all":
        return 0, as_of
    days = {"week": now.weekday(), "last7": 6, "last30": 29, "yesterday": 1}
    return (today - timedelta(days=days[period])).timestamp(), today.timestamp() if period == "yesterday" else as_of


def repo(row):
    return row.get("provider_origin"), row.get("repository_id")


def pr_key(row):
    return (*repo(row), row["number"])


def latest(rows):
    unique, fixed = {}, {}
    for row in rows:
        key = pr_key(row)
        if not key[0] or not key[1] or not key[2]:
            continue
        if (row.get("verified") and row["state"] == "merged" and row.get("merge_sha")
                and row.get("commits") and not row.get("opened_at")):
            fixed[key] = row
        # A receipt check can be newer than an observation without establishing
        # the provider's event time. Never replace a dated PR with an undated one.
        def rank(value):
            return bool(value.get("opened_at")), value.get("checked_at") or 0
        if key not in unique or rank(row) > rank(unique[key]):
            unique[key] = row
    # A verified Connector merge can supply exact pre-squash membership
    # when the provider returned calendar dates but no commit details.
    for key, receipt in fixed.items():
        event = unique[key]
        if (event["state"] == "merged" and event.get("merged_at") and event.get("verified")
                and not event.get("commits") and event.get("merge_sha") in (None, receipt["merge_sha"])):
            unique[key] = dict(event, commits=receipt["commits"], merge_sha=receipt["merge_sha"],
                               member_at=dict.fromkeys(receipt["commits"], event["merged_at"]),
                               membership_source=receipt["source_ref"], membership_checked_at=receipt["checked_at"],
                               membership_confidence="confirmed")
    return list(unique.values())


def agent_deliveries(sessions, deliveries):
    """Keep shared-topic context in cards, but only count attributable PRs."""
    confirmed = {(*repo(s), sha) for s in sessions if s["confidence"] == "confirmed"
                 and s["kind"] == "coding" and all(repo(s)) for sha in s["commits"]}
    return [pr for pr in latest(deliveries) if any((*repo(pr), sha) in confirmed for sha in pr["commits"])]


def calculate(sessions, deliveries, start, end, as_of):
    """One start per stage, even with multiple attempts, locations, PRs or models.

    A session delivers a verified candidate. No branch, name or turn-end HEAD
    heuristic can establish that edge. A PR merge preserves its pre-squash set.
    """
    stages = {s: set() for s in (
        "sessions", "commit", "pr", "merge", "observing", "research", "unattributed", "unknown")}
    provisional = {k: set() for k in ("sessions", "commit", "pr", "merge")}
    end = min(as_of, end)
    commits, opened, merged = set(), [], []
    by_commit = defaultdict(list)
    for delivery in latest(deliveries):
        if not delivery.get("verified"):
            continue
        created, landed = delivery.get("opened_at"), delivery.get("merged_at")
        if created and start <= created < end:
            opened.append(delivery)
        if delivery["state"] == "merged" and landed and start <= landed < end:
            merged.append(delivery)
        for sha in delivery.get("commits", []):
            by_commit[(*repo(delivery), sha)].append(delivery)
    grouped = defaultdict(list)
    for row in sessions:
        grouped[row["id"]].append(row)
    for sid, rows in grouped.items():
        times = {row.get("started_at") for row in rows}
        kinds = {row.get("kind") for row in rows}
        if len(times) != 1 or not (began := next(iter(times))) or began > as_of:
            stages["unknown"].add(sid)
            continue
        # Traffic is independent of the starting cohort.
        for row in rows:
            if row.get("confidence") == "confirmed" and all(repo(row)) and kinds == {"coding"}:
                commits.update((*repo(row), sha) for sha in row.get("commits", [])
                               if (ts := row.get("commit_at", {}).get(sha)) and began <= ts and start <= ts < end)
        if not start <= began < end:
            continue
        if kinds != {"coding"}:
            stages["research" if kinds == {"research"} else "unknown"].add(sid)
            continue
        cutoff = began + WINDOW
        counts = stages
        if cutoff > as_of:
            stages["observing"].add(sid)
            counts, cutoff = provisional, as_of
        counts["sessions"].add(sid)
        for row in rows:
            if row.get("confidence") != "confirmed" or not all(repo(row)):
                continue
            for sha in row.get("commits", []):
                when = row.get("commit_at", {}).get(sha)
                if not when or not began <= when <= cutoff:
                    continue
                counts["commit"].add(sid)
                for pr in by_commit[(*repo(row), sha)]:
                    created = pr.get("opened_at")
                    if not created or created > cutoff:
                        continue
                    landed = pr.get("merged_at")
                    # A late read of a still-open PR does not timestamp membership in the window.
                    member_at = pr.get("member_at", {}).get(sha) or landed or pr.get("checked_at")
                    if not member_at or not max(when, created) <= member_at <= cutoff:
                        continue
                    counts["pr"].add(sid)
                    if pr["state"] == "merged" and landed and member_at <= landed <= cutoff:
                        counts["merge"].add(sid)
    stages["unattributed"] = stages["sessions"] - stages["commit"]
    cohort = {key: len(value) for key, value in stages.items()}
    cohort.update(window_days=DAYS, drilldown={k: sorted(v) for k, v in stages.items()})
    cohort["provisional"] = {k: len(v) for k, v in provisional.items()}
    cohort["provisional"]["drilldown"] = {k: sorted(v) for k, v in provisional.items()}
    return cohort, {"prs_opened": len(opened), "prs_merged": len(merged), "opened": opened, "merged": merged,
                    "distinct_commits": len(commits), "commits": [key[2] for key in sorted(commits)]}
