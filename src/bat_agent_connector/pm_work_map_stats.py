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
    unique = {}
    for row in rows:
        key = pr_key(row)
        if not key[0] or not key[1] or not key[2]:
            continue
        # A receipt check can be newer than an observation without establishing
        # the provider's event time. Never replace a dated PR with an undated one.
        def rank(value):
            return bool(value.get("opened_at")), value.get("checked_at") or 0
        if key not in unique or rank(row) > rank(unique[key]):
            unique[key] = row
    return list(unique.values())


def calculate(sessions, deliveries, start, end, as_of):
    """One start per stage, even with multiple attempts, locations, PRs or models.

    A session delivers a verified candidate. No branch, name or turn-end HEAD
    heuristic can establish that edge. A PR merge preserves its pre-squash set.
    """
    stages = {s: set() for s in (
        "sessions", "commit", "pr", "merge", "observing", "research", "unattributed", "unknown")}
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
        if cutoff > as_of:
            stages["observing"].add(sid)
            continue
        stages["sessions"].add(sid)
        for row in rows:
            if row.get("confidence") != "confirmed" or not all(repo(row)):
                continue
            for sha in row.get("commits", []):
                when = row.get("commit_at", {}).get(sha)
                if not when or not began <= when <= cutoff:
                    continue
                stages["commit"].add(sid)
                for pr in by_commit[(*repo(row), sha)]:
                    created = pr.get("opened_at")
                    if not created or created > cutoff:
                        continue
                    landed = pr.get("merged_at")
                    # A late read of a still-open PR does not timestamp membership in the window.
                    member_at = pr.get("member_at", {}).get(sha) or landed or pr.get("checked_at")
                    if not member_at or not max(when, created) <= member_at <= cutoff:
                        continue
                    stages["pr"].add(sid)
                    if pr["state"] == "merged" and landed and member_at <= landed <= cutoff:
                        stages["merge"].add(sid)
    stages["unattributed"] = stages["sessions"] - stages["commit"]
    cohort = {key: len(value) for key, value in stages.items()}
    cohort.update(window_days=DAYS, drilldown={k: sorted(v) for k, v in stages.items()})
    return cohort, {"prs_opened": len(opened), "prs_merged": len(merged), "opened": opened, "merged": merged,
                    "distinct_commits": len(commits), "commits": [key[2] for key in sorted(commits)]}
