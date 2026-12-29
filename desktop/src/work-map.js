import {locale, t} from './i18n.js';
import {agentLabel} from './session-agents.js';
import {boardGitHubLink} from './board-github.js';
import {button, emptyState, iconButton, pageHeader, skeleton} from './ui/components.js';
import {icon} from './ui/icons.js';
import {timeStamp, timeLabel} from './ui/stamps.js';

const workspacePattern = /^ws_[0-9a-f]{32}$/;
const workPattern = /^wi_[0-9a-f]{20}$/;
const statuses = ['todo', 'doing', 'waiting', 'awaiting_approval'];
const checked = value => Number.isFinite(value) ? timeLabel(t, 'wm_checked', {date: timeStamp(value)}) : t('wm_unchecked');
const stage = row => t('wm_' + (['merged', 'open', 'closed', 'draft'].includes(row.state) ? row.state : 'unknown'));
const stateLabel = value => statuses.includes(value) || value === 'done' ? t('wi_state_' + value)
  : ['superseded', 'paused', 'archived'].includes(value) ? t('wm_' + value)
  : value === 'closed' ? t('wm_stopped') : t('wm_unknown');
const sources = new Map([['work.steps', 'wm_steps'], ['work.acceptance', 'wm_acceptance'],
  ['waiting', 'wm_waiting'], ['acceptance', 'wm_pending'], ['delivered_candidate', 'wm_published'],
  ...['no_fixed_result', 'manual_read_only', 'session_changed', 'turn_end_head_only', 'unchanged_base'].map(key => [key, 'wm_' + key])]);
const reason = value => sources.has(value) ? t(sources.get(value)) : value;
const commitKey = (record, sha) => JSON.stringify([record.provider_origin, record.repository_id, sha]);

// Radar filters only affect current work. Counts from Central belong to the
// selected period and must not be recomputed from the visible map rows.
function flags(topic, asOf) {
  const unfinished = statuses.includes(topic.state);
  const blocked = unfinished && topic.blocked === true;
  const ready = unfinished && !topic.stale && topic.deliveries.some(row => row.state === 'open' && !row.stale);
  const idle = unfinished && Number.isFinite(topic.updated_at) && asOf - topic.updated_at >= 72 * 3600;
  const review = topic.sessions.some(s => s.kind !== 'research' && s.confidence !== 'confirmed');
  return {unfinished, blocked, ready, idle, review, rank: blocked ? 0 : ready ? 1 : idle ? 2 : unfinished ? 3 : 4};
}

export function workMapView({main, h, api, workspaceId, batScope, available, guard, onEvents, debounceRefresh, online, onOnline}) {
  const bat = batScope !== undefined;
  const scope = bat || workspaceId !== undefined;
  const anchor = (href, title, attrs) => h('a', {href, ...attrs}, title);
  const tag = (text, tone = 'neutral') => h('span', {class: 'ui-pill tone-' + tone}, text);
  const meta = (...text) => h('span', {class: 'ui-meta'}, ...text);
  const pending = anchor('#/home', t('ui_pending'), {class: 'ui-button ghost'});
  if (!available || (bat ? !/^[0-9a-f]{64}$/.test(batScope) : scope && !workspacePattern.test(workspaceId))) {
    main.append(emptyState({title: t('wm_unavailable'), action: pending}));
    return;
  }
  const region = h('section', {class: 'work-map', 'data-work-map': bat ? 'bat' : workspaceId || 'all'});
  main.append(region);
  let generation = 0, snapshot = null, filter = 'any', previousOnline = online(), disposed = false;
  const valid = ticket => {
    if (disposed || !region.isConnected || generation !== ticket) return false;
    try {guard(); return true;} catch {return false;}
  };
  const headerMeta = h('p', {class: 'ui-meta'});
  const content = h('div', {class: 'wm-content'}, skeleton());
  const reload = iconButton({icon: 'refresh-cw', label: t('global_refresh'), onClick: () => refresh()});
  const selector = name => h('select', {'aria-label': t('wm_' + name), 'data-wm-filter': name, onchange: () => refresh()});
  const project = selector('project'), agent = selector('agent'), period = selector('period');
  const option = (value, label) => h('option', {value}, label);
  period.append(...['last7', 'yesterday', 'week', 'last30', 'all'].map(value => option(value, t(value === 'all' ? 'wm_allTime' : 'wm_' + value))));
  const reset = () => {project.value = ''; agent.value = ''; filter = 'any'; period.value = 'last7'; void refresh();};
  const controls = h('div', {class: 'wm-controls', hidden: true},
    h('label', {hidden: bat}, t('wm_project'), project), h('label', {}, t('wm_agent'), agent), h('label', {}, t('wm_period'), period),
    button({variant: 'ghost', label: t('wm_reset'), onClick: reset}));
  const actions = [pending, reload];
  if (scope && !bat) actions.unshift(anchor('#/work-map', t('wm_all'), {class: 'ui-button ghost'}));
  region.append(pageHeader({title: t(scope ? 'wm_scoped' : 'wm_title'), meta: headerMeta, actions}), controls, content);

  function withdraw(key) {
    generation++;
    snapshot = null;
    content.removeAttribute('aria-busy');
    project.replaceChildren(); agent.replaceChildren();
    controls.hidden = true;
    reload.disabled = false;
    headerMeta.replaceChildren();
    content.replaceChildren(emptyState({title: t(key), action: button({label: t('wm_retry'), onClick: () => refresh()})}));
  }

  const proof = record => /^op_[0-9a-f]{32}$/.test(record.source_ref)
    ? anchor('#/op/' + record.source_ref, t('wm_proof')) : null;
  const code = id => h('code', {title: id}, id.slice(0, 12));

  function delivery(row, byCommit) {
    const matching = new Map();
    if (row.verified && row.provider_origin && row.repository_id) {
      for (const sha of row.commits || []) for (const entry of byCommit.get(commitKey(row, sha)) || []) {
        matching.set(entry.session.id, entry);
      }
    }

    const link = boardGitHubLink({...row, kind: 'pull_request'});
    const label = row.repository + ' #' + row.number;
    return h('li', {class: 'wm-line'},
      link ? anchor(link.url, label, {target: '_blank', rel: 'noopener noreferrer'}) : h('span', {}, label),
      tag(stage(row), row.state === 'merged' && row.verified ? 'review' : 'neutral'),
      row.verified ? meta(t('wm_verified')) : meta(t('wm_unconfirmed')), meta(checked(row.checked_at)), proof(row),
      row.stale ? tag(t('wm_stale'), 'warn') : null,
      [...matching.values()].map(({session, topic}) => anchor('#/item/' + topic.work_item_id,
        agentLabel(session.agent) + ' · ' + session.id.slice(0, 12), {title: session.id, 'data-wm-contributor': ''})));
  }

  function preview(work, location) {
    const panel = h('section', {class: 'wm-preview', hidden: true});
    let ticket = 0;
    const show = button({label: t('wm_handoff'), size: 'sm', 'data-wm-preview': location.workspace_id, 'aria-expanded': 'false',
      onClick: async () => {
        const request = ++ticket;
        show.setAttribute('aria-expanded', String(panel.hidden));
        if (!panel.hidden) {
          panel.hidden = true; panel.replaceChildren(); show.textContent = t('wm_handoff'); return;
        }
        panel.hidden = false;
        show.textContent = t('wm_close');
        panel.replaceChildren(skeleton(2));
        const active = () => request === ticket && panel.isConnected && valid(generation);
        try {
          const result = await api('POST', '/pm/work-map/handoff-preview', {
            workspace_id: location.workspace_id, work_item_id: work.work_item_id, locale, ...(bat ? {bat_scope: batScope} : {}),
          });
          if (!active()) return;
          if ((bat && result.bat_scope !== batScope) || result.workspace_id !== location.workspace_id || result.work_item_id !== work.work_item_id) {
            withdraw('wm_unavailable'); return;
          }
          const outcome = h('span', {role: 'status', class: 'ui-meta'});
          const copy = (name, text) => button({label: t('wm_copy_' + name), size: 'sm', disabled: !text, onClick: async () => {
            if (!active()) return;
            try {await navigator.clipboard.writeText(text); outcome.textContent = t('wm_copied');}
            catch {outcome.textContent = t('wm_copy_failed');}
          }});
          panel.replaceChildren(meta(t('wm_handoff_note'), ' · ', checked(result.checked_at)),
            ...[['native', 'native'], ['checkpoint', 'checkpoint'], ['handoff', 'summary']].map(([field, label]) => {
              const mode = result[field];
              return h('div', {class: 'wm-line'}, h('strong', {}, t('wm_' + label)),
                mode?.available ? tag(t('wm_available'), 'ok') : tag(t('wm_unavailable_mode')), meta(mode?.reason));
            }),
            h('div', {class: 'wm-line'}, copy('summary', result.summary), copy('prompt', result.prompt), outcome),
            h('p', {}, result.summary), h('pre', {}, result.prompt));
        } catch (error) {
          if (!active()) return;
          if ([401,403,404].includes(error.status)) withdraw('wm_unavailable');
          else panel.replaceChildren(h('p', {role: 'alert'}, t('wm_unavailable')));
        }
      }});
    return h('div', {class: 'wm-target'}, h('div', {class: 'wm-line'},
      anchor(`#/pm/${location.workspace_id}/board?select=${work.work_item_id}`, location.name || location.workspace_id), show), panel);
  }

  function evidence(session) {
    const confirmed = session.confidence === 'confirmed';
    const confidence = confirmed ? 'confirmed' : session.confidence === 'inferred' ? 'inferred' : 'unconfirmed';
    return h('li', {class: 'wm-line'}, h('strong', {}, agentLabel(session.agent) || t('wm_unknown')),
      code(session.id), tag(t('wm_' + confidence), confirmed ? 'ok' : 'warn'),
      (session.commits || []).map(code), meta(reason(session.reason)), meta(checked(session.checked_at)), proof(session));
  }

  function topicRow({topic, flags: f}, open, byCommit) {
    const id = topic.work_item_id, pr = topic.deliveries;
    const heading = h('summary', {class: 'wm-heading'},
      icon('chevron-right'),
      h('span', {class: 'wm-subject'}, h('strong', {}, topic.title),
        meta(topic.agents.map(id => agentLabel(id)).join(' · '))),
      h('span', {class: 'wm-progress'},
        tag(stateLabel(topic.state), topic.state === 'done' ? 'ok' : 'neutral'),
        topic.stale ? tag(t('wm_stale'), 'warn') : null, f.blocked ? tag(t('wm_blocked'), 'bad') :
          f.ready ? tag(t('wm_ready'), 'review') : f.idle ? tag(t('wm_idle'), 'warn') : null,
        pr.slice(0, 2).map(row => tag('#' + row.number + ' · ' + stage(row), row.state === 'merged' ? 'review' : 'neutral')),
        pr.length > 2 ? meta('+' + (pr.length - 2)) : null),
      h('span', {class: 'wm-dates'},
        meta(Number.isFinite(topic.updated_at) ? timeLabel(t, 'wm_updated', {date: timeStamp(topic.updated_at)}) : t('age_unknown')),
        meta(checked(topic.checked_at))),
      h('span', {class: 'wm-next'},
        f.blocked && topic.blocker ? h('span', {class: 'wm-blocker'}, h('strong', {}, t('wm_blocker'), ' '), reason(topic.blocker)) : null,
        f.unfinished ? h('span', {}, h('strong', {}, t('wm_next'), ' '), topic.next_step || t('wm_no_step')) : null,
        f.unfinished && topic.next_step && topic.next_step_source ? meta(t('wm_sources'), ' · ', reason(topic.next_step_source)) : null));
    const detail = h('div', {class: 'wm-detail'});
    const row = h('details', {class: 'wm-topic', open, 'data-wm-topic': id}, heading, detail);
    const populate = () => {
      if (!row.open) {detail.replaceChildren(); return;}
      if (detail.childElementCount) return;
      const status = value => ['approved', 'pending', 'verified'].includes(value) ? t('wm_' + value) : t('wm_unknown');
      const locations = topic.locations.filter(item => workspacePattern.test(item.workspace_id));
      detail.append(h('div', {class: 'wm-line'}, h('strong', {}, t('wm_approval')), status(topic.acceptance),
        h('strong', {}, t('wm_deployment')), status(topic.deployment),
        topic.work_approved === true ? tag(t('wm_work_ok'), 'ok') : null, anchor('#/item/' + id, t('wv_work_details'))));
      if (topic.sessions.length) detail.append(h('h3', {}, t('wm_evidence')), h('ul', {}, topic.sessions.map(evidence)));
      if (pr.length) detail.append(h('h3', {}, t('wm_prs')), h('ul', {}, pr.map(row => delivery(row, byCommit))));
      if (locations.length) detail.append(h('h3', {}, t('wm_locations')), ...locations.map(loc => preview(topic, loc)));
    };
    row.addEventListener('toggle', populate);
    if (open) populate();
    return row;
  }

  function activity(data, byCommit) {
    const {flow, cohort, coverage} = data;
    const drill = h('section', {class: 'wm-drill', hidden: true});
    let chosen = null;
    const metric = (key, number, rows, row, percentage) => {
      const label = t('wm_' + key);
      const chip = h('button', {type: 'button', class: 'wm-metric', 'data-wm-metric': key,
        disabled: !Array.isArray(rows), 'aria-expanded': 'false', onclick: () => {
          chosen?.setAttribute('aria-expanded', 'false');
          chosen = chosen === chip ? null : chip;
          drill.hidden = !chosen;
          drill.replaceChildren();
          if (!chosen) return;
          chosen.setAttribute('aria-expanded', 'true');
          drill.append(h('h3', {}, label), rows.length ? h('ul', {}, rows.map(row)) : meta(t('wm_no_records')));
        }}, h('span', {}, label), h('strong', {}, number ?? '—'));
      if (percentage != null) chip.append(meta(percentage.toLocaleString(locale, {style: 'percent', maximumFractionDigits: 1})),
        h('progress', {value: percentage, max: 1, 'aria-hidden': 'true'}));
      return chip;
    };
    const sessions = new Map();
    for (const project of data.projects) for (const topic of project.topics) for (const session of topic.sessions) {
      if (!sessions.has(session.id)) sessions.set(session.id, []);
      sessions.get(session.id).push({session, topic});
    }
    const source = id => h('li', {class: 'wm-line'}, code(id),
      (sessions.get(id) || []).map(({topic, session}) => [
        anchor('#/item/' + topic.work_item_id, agentLabel(session.agent) + ' · ' + topic.title),
        meta(reason(session.reason)), proof(session)]).flat());
    const ids = cohort.drilldown || {};
    return h('section', {class: 'wm-activity'},
      h('div', {class: 'wm-flow'}, h('h2', {}, t('wm_flow')), meta(t('wm_flow_hint')),
        h('div', {class: 'wm-stats'},
          metric('distinct_commits', flow.distinct_commits, flow.commits, sha => h('li', {}, h('code', {}, sha))),
          metric('prs_opened', flow.prs_opened, flow.opened, row => delivery(row, byCommit)),
          metric('prs_merged', flow.prs_merged, flow.merged, row => delivery(row, byCommit)))),
      h('div', {class: 'wm-funnel'}, h('h2', {}, t('wm_funnel')), meta(t('wm_funnel_hint', {n: cohort.window_days})),
        h('div', {class: 'wm-stats'}, ['sessions', 'commit', 'pr', 'merge'].map(key =>
          metric(key, cohort[key], ids[key], source, cohort.sessions > 0 ? cohort[key] / cohort.sessions : null)))),
      h('div', {class: 'wm-coverage'}, [['observing', cohort.observing], ['unattributed', coverage.unattributed],
        ['research', coverage.research], ['unknown', coverage.unknown]].map(([key, n]) =>
        metric(key === 'unknown' ? 'missing' : key, n, ids[key], source))), drill);
  }

  function render(data) {
    const open = new Set([...content.querySelectorAll('[data-wm-topic][open]')].map(row => row.dataset.wmTopic));
    const closed = new Set([...content.querySelectorAll('[data-wm-project]:not([open])')].map(row => row.dataset.wmProject));
    const groups = data.projects.map(group => {
      const rows = group.topics.map(topic => ({topic, flags: flags(topic, data.as_of)}));
      return {group, rows};
    });
    const allRows = groups.flatMap(({rows}) => rows);
    // PR drilldowns reference verified deliveries across the visible topics,
    // including the original commits retained on a squashed PR.
    const byCommit = new Map();
    for (const {topic} of allRows) for (const session of topic.sessions) {
      if (session.confidence !== 'confirmed' || !session.provider_origin || !session.repository_id) continue;
      for (const sha of session.commits) {
        const key = commitKey(session, sha);
        if (!byCommit.has(key)) byCommit.set(key, []);
        byCommit.get(key).push({session, topic});
      }
    }
    const radar = h('div', {class: 'wm-radar', role: 'group', 'aria-label': t('wm_radar')});
    const projectList = h('div', {class: 'wm-projects'});
    const order = (a, b) => a.flags.rank - b.flags.rank || (a.topic.updated_at ?? Infinity) - (b.topic.updated_at ?? Infinity);
    const showProjects = () => {
      for (const control of radar.children) control.setAttribute('aria-pressed', String(control.dataset.wmState === filter));
      const visible = groups.map(({group, rows}) => ({group, rows: rows.filter(row => filter === 'any' || row.flags[filter]).sort(order)}))
        .filter(({rows}) => rows.length || filter === 'any')
        .sort((a, b) => a.rows.length && b.rows.length ? order(a.rows[0], b.rows[0]) : b.rows.length - a.rows.length);
      projectList.replaceChildren(...visible.map(({group, rows}) => h('details', {
        class: 'wm-project', open: !closed.has(group.project_id), 'data-wm-project': group.project_id,
      }, h('summary', {}, icon('chevron-right'), h('h2', {}, group.name),
        group.stale ? tag(t('wm_stale'), 'warn') : null, meta(t('wm_topics', {n: rows.length}))),
      rows.length ? rows.map(row => topicRow(row, open.has(row.topic.work_item_id), byCommit)) : h('p', {class: 'ui-meta'}, t('wm_no_topics')))));
      if (!visible.length) projectList.append(emptyState({title: t('wm_none'), action: button({label: t('wm_reset'), onClick: reset})}));
    };
    for (const key of ['any', 'blocked', 'ready', 'idle', 'unfinished', 'review']) {
      const count = key === 'any' ? allRows.length : allRows.filter(row => row.flags[key]).length;
      radar.append(h('button', {type: 'button', 'data-wm-state': key, onclick: () => {
        filter = key === filter ? 'any' : key;
        showProjects();
      }}, t('wm_' + key), h('strong', {}, count)));
    }
    showProjects();
    content.replaceChildren(h('div', {class: 'wm-current'}, h('h2', {}, t('wm_radar')), radar),
      projectList, activity(data, byCommit), meta(t('wm_period_hint'), ' · ', data.timezone));
    if (data.coverage.partial) content.prepend(h('p', {class: 'note warn', role: 'status'}, t('wm_partial')));
    if (!data.projects.length && !agent.value && !project.value) projectList.replaceChildren(
      emptyState({title: t('wm_no_projects'), text: t('wm_setup'), action: anchor('#/projects', t('nav_projects'))}));
  }

  async function refresh() {
    const ticket = ++generation;
    const query = new URLSearchParams({period: period.value, timezone: 'America/New_York',
      ...(scope ? {[bat ? 'bat_scope' : 'workspace_id']: bat ? batScope : workspaceId} : {})});
    if (project.value) query.set('project_id', project.value);
    if (agent.value) query.set('agent', agent.value);
    reload.disabled = true;
    content.setAttribute('aria-busy', 'true');
    try {
      const data = await api('GET', `/pm/work-map?${query}`);
      if (!valid(ticket)) return;
      if (bat && (data.bat_scope !== batScope || !workspacePattern.test(data.workspace_id) ||
          data.projects.length > 1 || data.filters.projects.length > 1)) throw new Error();
      const expected = bat ? data.workspace_id : workspaceId;
      if ((scope && data.workspace_id !== expected) || data.version !== 1 || !Array.isArray(data.projects) || data.projects.some(group =>
        group.topics.some(topic => !workPattern.test(topic.work_item_id) || (scope &&
          (!topic.locations.length || topic.locations.some(loc => loc.workspace_id !== expected)))))) throw new Error();
      const choices = data.filters || {projects: data.projects, agents: [...new Set(data.projects.flatMap(p => p.topics.flatMap(w => w.agents)))]};
      const selected = [project.value, agent.value];
      project.replaceChildren(option('', t('wm_all')), ...choices.projects.map(row => option(row.project_id, row.name)));
      agent.replaceChildren(option('', t('wm_agents')), ...choices.agents.map(id => option(id, agentLabel(id))));
      project.value = selected[0]; agent.value = selected[1];
      controls.hidden = false;
      headerMeta.replaceChildren(checked(data.as_of));
      const signature = JSON.stringify([query.toString(), data.projects, data.coverage, data.flow, data.cohort,
        data.projects.map(p => p.topics.map(w => flags(w, data.as_of).idle))]);
      if (signature !== snapshot) {render(data); snapshot = signature;}
    } catch {
      if (valid(ticket)) withdraw('wm_unavailable');
    } finally {
      if (ticket === generation) {reload.disabled = false; content.removeAttribute('aria-busy');}
    }
  }

  // Keep the shared poller in charge of continuity. Discard the old projection
  // and its options immediately if Central can no longer confirm access.
  const changed = debounceRefresh(refresh, 350);
  const offEvent = onEvents(event => {
    if (event.resource_type?.startsWith('pm_') || ['operation', 'host', 'work_item', 'project', 'session', 'deployment'].includes(event.resource_type)) return changed();
  });
  const offOnline = onOnline(() => {
    const current = online();
    if (previousOnline === current) return;
    previousOnline = current;
    if (!current) withdraw('wm_offline');
    else void refresh();
  });
  const timer = setInterval(() => {
    if (!document.hidden && online() && !reload.disabled) void refresh();
  }, 60000);
  void refresh();
  return () => {
    disposed = true; generation++; snapshot = null; clearInterval(timer);
    offOnline(); offEvent(); region.replaceChildren();
  };
}
