"""Work Map's content-free PR observations, inside the existing Board sync.

The Board owner, scheduler and local apply transaction are shared. A board
lane is not a verified delivery. Only an exact, fully enumerated PR head
supplies commit membership, and it never establishes a commit's producer.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import time

from . import pm_access, pm_workspace
from .board_github_provider import INTERVAL, BoardGitHubError
from .operations import OperationError

_SHA = re.compile('[a-f0-9]{40}')
_MAX_COMMITS = 250
_MAX_PULLS = 500


def _time(value):
    if isinstance(value, str) and re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ', value):
        try:
            return dt.datetime.fromisoformat(value[:-1] + '+00:00').timestamp()
        except ValueError:
            pass
    return None


def times(issue, *, detail=False):
    return {'opened_at': _time(issue.get('created_at')), 'closed_at': _time(issue.get('closed_at')),
        'merged_at': _time((issue if detail else issue['pull_request']).get('merged_at')), 'updated_at': _time(issue.get('updated_at'))}


def _sha(value):
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def _frame(payload, repo_id, repo, item):
    if not isinstance(payload, dict):
        return None
    base, head = payload.get('base'), payload.get('head')
    target = base.get('repo') if isinstance(base, dict) else None
    rev = head.get('sha') if isinstance(head, dict) else None
    merged, count = item['state'] == 'merged', payload.get('commits')
    if (not isinstance(target, dict) or type(target.get('id')) is not int or target['id'] != repo_id
            or not isinstance(target.get('full_name'), str) or target['full_name'].lower() != repo
            or type(payload.get('number')) is not int or payload['number'] != item['number']
            or payload.get('state') != ('open' if item['state'] == 'open' else 'closed')
            or payload.get('merged') is not merged or times(payload, detail=True) != item['times']
            or (merged and not _sha(payload.get('merge_commit_sha')))
            or not _sha(rev) or type(count) is not int or count < 1):
        return None
    return rev, count, payload['merge_commit_sha'] if merged else None


def _first_seen(item):
    seen = item.get('first_seen', {})
    # Earlier snapshots recorded one check time for the complete commit set.
    return seen if isinstance(seen, dict) else dict.fromkeys(item.get('commits', []), seen)


def _membership(request, repo_id, repo, item, previous):
    path = f"/repos/{repo}/pulls/{item['number']}"
    code, _, details = request(path)
    frame = _frame(details, repo_id, repo, item) if code == 200 else None
    if frame is None:
        return {}
    sha, count, merge_sha = frame
    result = {'head_sha': sha, 'merge_sha': merge_sha}
    if count > _MAX_COMMITS:
        return result
    # A changed base can change PR membership without moving the head.
    base_sha = details['base'].get('sha')
    if not _sha(base_sha):
        return result
    result['base_sha'] = base_sha
    if (previous.get('head_sha') == sha and previous.get('base_sha') == base_sha
            and len(previous.get('commits', ())) == count):
        return {**result, 'commits': previous['commits'], 'first_seen': _first_seen(previous)}
    commits = []
    for start in range(0, count, 100):
        code, _, values = request(f'{path}/commits?per_page=100&page={start // 100 + 1}')
        if code != 200 or not isinstance(values, list) or len(values) != min(100, count - start):
            return {}
        for value in values:
            if not isinstance(value, dict) or not _sha(value.get('sha')):
                return {}
            commits.append(value['sha'])
    if len(set(commits)) != count or commits[-1] != sha:
        return {}
    code, _, final = request(path)
    if (code != 200 or _frame(final, repo_id, repo, item) != frame
            or final['base'].get('sha') != base_sha):
        return {}
    seen, now = _first_seen(previous), time.time()
    return {**result, 'commits': commits, 'first_seen': {c: seen.get(c, now) for c in commits}}


def collect(request, identity, items, scope, origin, *, authenticated, deadline):
    """Enrich a completed issue traversal without retaining provider payloads."""
    previous = scope['previous']
    if previous.get('identity') != identity or previous.get('origin') != origin:
        previous = {}
    known = {v['node_id']: v for v in previous.get('rows', [])}
    # A PR can open and merge between polls. Include those arrivals without
    # backfilling closures predating the user's polling authorization.
    since = previous.get('since', scope['started_at'])
    candidates = [v for v in items if v['kind'] == 'pull_request']
    # The authorized Board traversal already includes closed PR timestamps.
    # Retain a bounded calendar, even on first opening the map. Closed history
    # never causes an import, a detail request or a new Work association.
    cutoff = scope['started_at'] - 31 * 86400
    pulls, calendar = [], []
    for item in candidates:
        dates = item.get('times', {})
        if (item['state'] == 'open' or scope['include_closed']
                or item['node_id'] in known or item['node_id'] in scope['tracked']
                or (dates.get('opened_at') or 0) >= since):
            pulls.append(item)
        elif (dates.get('closed_at') or 0) >= cutoff:
            calendar.append(item)
    def recent(value):
        return value.get('times', {}).get('updated_at') or 0, value['number']
    pulls.sort(key=recent, reverse=True)
    calendar.sort(key=recent, reverse=True)
    eligible = len(pulls)
    pulls.extend(calendar)
    partial, rows, pending, events = len(pulls) < len(candidates) or len(pulls) > _MAX_PULLS, [], [], []
    for pos, item in enumerate(pulls[:_MAX_PULLS]):
        dates = item.get('times', {})
        opened, closed, merged = (dates.get(key) for key in ('opened_at', 'closed_at', 'merged_at'))
        if (not opened or not dates.get('updated_at') or dates['updated_at'] < opened
                or (item['state'] == 'open') != (closed is None)
                or (item['state'] == 'merged') != (merged is not None)
                or closed is not None and closed < opened or merged is not None and merged < opened):
            partial = True
            continue
        prior = known.get(item['node_id'], {})
        row = {key: item[key] for key in ('node_id', 'number', 'state', 'draft', 'times')}
        if pos >= eligible:
            events.append(row)
            continue
        rows.append(row)
        if (item['state'] != 'open' and prior.get('commits')
                and all(prior.get(key) == value for key, value in row.items())):
            row.update(prior)
            continue
        # Rotate active heads fairly. The first observation of this exact
        # revision matters even when the PR remains open after the cohort cutoff.
        pending.append((prior.get('attempted_at', 0), row, prior))
    # Stay inside the existing worker deadline and leave space for other boards.
    # Anonymous providers enrich at most one pull per polling interval.
    allowance = 10 if authenticated else 1
    for _, row, prior in sorted(pending, key=lambda v: v[0]):
        row['attempted_at'] = prior.get('attempted_at', 0)
        if allowance > 0 and time.monotonic() < deadline:
            allowance -= 1
            row['attempted_at'] = time.time()
            try:
                row.update(_membership(request, identity['id'], identity['full_name'], row, prior))
            except BoardGitHubError as exc:
                if exc.code == 'rate_limited':
                    raise
                allowance = 0
        elif prior.get('commits') and all(prior.get(k) == v for k, v in row.items()):
            # A skipped refresh may retain historical evidence, never stamping
            # it with a newer check time. Changed or inconsistent data is excluded.
            row.update(prior)
            row['deferred'] = True
            partial = True
        if not row.get('commits'):
            # A missed poll cannot establish current membership or erase an
            # earlier observation. Only a new complete list can reuse these
            # private timestamps, intersected with its exact surviving SHAs.
            row['first_seen'] = _first_seen(prior)
            partial = True
    return {'identity': identity, 'origin': origin, 'since': since, 'rows': rows, 'events': events, 'partial': partial}


def bound(db, wid, pid):
    return db.execute('''SELECT 1 FROM pm_project_bindings b JOIN projects p USING(project_id)
        WHERE b.workspace_id=? AND b.project_id=? AND p.archived_at IS NULL''', (wid, pid)).fetchone() is not None


def require_authority(ctx, principal, wid, pid):
    """Check original authority before I/O and again in the final transaction."""
    from .board_github import scheduled_principal

    if not wid:
        return
    credential = ctx.admission_binding.get('credential_id')
    source = {'credential_id': credential, 'principal': json.dumps(pm_workspace.principal_binding(principal))}
    if (pid and not bound(ctx.service.db, wid, pid)) or scheduled_principal(ctx.service, source) is None:
        raise OperationError('FORBIDDEN', 'GitHub synchronization authority changed', 403)


def request_scope(db, row, wid, repo, enabled, include_closed):
    if not wid or not enabled:
        return None
    previous, tracked = {}, set()
    if row and row['workspace_id'] == wid and row['repository'] == repo:
        previous = json.loads(row['work_map_metadata'] or '{}')
        tracked.update(entry[0] for entry in db.execute("""SELECT json_extract(github_external,'$.node_id')
            FROM work_items WHERE project_id=? AND github_external IS NOT NULL
            AND json_extract(github_external,'$.kind')='pull_request'""", (row['project_id'],)))
    return {'previous': previous, 'tracked': tracked, 'include_closed': include_closed, 'started_at': time.time()}


def read(ops, principal, workspace_id, project_id):
    """Read current PM grants and binding, never contact GitHub or run Git."""
    from .board_github import scheduled_principal

    if not principal.allows('observe'):
        raise OperationError('FORBIDDEN', 'Work Map requires observe', 403)
    pm_workspace.require_member(ops.db, principal, workspace_id)
    row = ops.db.execute('''SELECT project_id,workspace_id,repository,principal,credential_id,operation_id,
        work_map_metadata,status,last_sync FROM board_github_sync WHERE project_id=? AND workspace_id=?
        AND enabled=1 AND work_map_metadata IS NOT NULL''', (project_id, workspace_id)).fetchone()
    unavailable = {'partial': True, 'stale': True, 'deliveries': []}
    if not row or not bound(ops.db, workspace_id, project_id):
        return unavailable
    owner = scheduled_principal(ops, row)
    if not owner or row['status'] in ('auth_required', 'authorization_required', 'identity_conflict'):
        return unavailable
    try:
        pm_workspace.require_member(ops.db, owner, workspace_id, write=True, decide=True)
        pm_access.require_visible(ops.db, principal, ops.get(row['operation_id'], steps=False))
    except OperationError:
        return unavailable
    snapshot = json.loads(row['work_map_metadata'])
    identity, checked = snapshot['identity'], row['last_sync']
    if (not checked or identity['full_name'] != row['repository']
            or snapshot['origin'] != ops.context['github_config'].api_url):
        return unavailable
    stale = time.time() - checked > 2 * INTERVAL + 60 or row['status'] not in ('synced', 'empty', 'no_open')
    deliveries = []
    for item in [*snapshot['rows'], *snapshot.get('events', [])]:
        commits = item.get('commits', [])
        state = 'draft' if item['state'] == 'open' and item['draft'] else item['state']
        # Merged results describe the PR's final commit set. Unlike open
        # observations, this fixed set can be established retrospectively.
        observed = item['attempted_at'] if item.get('deferred') else checked
        first, landed = _first_seen(item), item['times']['merged_at']
        member_at = {sha: min(first[sha], landed) if landed else first[sha] for sha in commits}
        deliveries.append({'provider_origin': snapshot['origin'], 'repository_id': identity['id'],
            'repository': row['repository'], 'number': item['number'],
            'url': f"https://github.com/{row['repository']}/pull/{item['number']}", 'state': state,
            'verified': True, 'checked_at': observed, 'commits': commits,
            'member_at': member_at, 'stale': bool(item.get('deferred')) or stale,
            'membership_confidence': 'confirmed' if commits else 'unknown',
            'membership_complete': bool(commits), 'head_sha': item.get('head_sha'), 'merge_sha': item.get('merge_sha'),
            'source_ref': row['operation_id'], **item['times']})
    return {'partial': bool(snapshot['partial']) or stale, 'stale': stale, 'deliveries': deliveries}
