import {disclosure} from './ui/components.js';

export function placementMessage(data, target) {
  if (data?.version !== 1 || data.scope !== 'configured_profile' || data.host !== target.host
      || data.session_id !== target.session_id || typeof data.profile_id !== 'string') throw Error();
  if (['unsupported', 'unaddressable', 'unavailable'].includes(data.status)) return 'placement_' + data.status;
  const rows = data.locations;
  if (data.status !== 'available' || data.consistency !== 'sequential' || data.atomic !== false
      || typeof data.observed_at !== 'string' || !Number.isFinite(Date.parse(data.observed_at))
      || !Array.isArray(rows) || rows.some(row => row?.profile_id !== data.profile_id
        || row.terminal_id !== target.session_id || !['persisted', 'live'].includes(row.source)
        || typeof row.workspace_id !== 'string' || !(row.window_id === null || typeof row.window_id === 'string'))
      || data.disposition !== (rows.length === 0 ? 'unregistered' : rows.length === 1 ? 'located' : 'ambiguous')) throw Error();
  return data.disposition === 'located' ? null : 'placement_' + data.disposition;
}

export function sessionPlacementPanel({h, t, when, request, guard, target}) {
  let generation = 0, pending = null;
  const output = h('div', {role:'status', 'aria-live':'polite'});
  const check = h('button', {type:'button', class:'ui-button secondary', onclick:lookup}, t('placement_check'));
  const box = disclosure({label:t('placement_title'), body:h('div', {},
    h('p', {class:'ui-meta'}, t('placement_help')), check, output)});
  box.dataset.sessionPlacement = '';
  box.classList.add('workspace-evidence');

  function clear() {
    ++generation;
    pending?.abort();
    pending = null;
    check.disabled = false;
    output.replaceChildren();
    box.open = false;
  }
  box.addEventListener('toggle', () => {if (!box.open) clear();});
  const field = (label, value) => [h('dt', {}, t(label)), h('dd', {}, value)];
  function render(data) {
    const key = placementMessage(data, target);
    const available = data.status === 'available';
    const reasons = ['timeout', 'connection_failed', 'invalid_reply', 'host_read_failed', 'negotiation_unavailable',
      'host_contract_unsupported', 'session_locate_unsupported'];
    const reason = !available && reasons.includes(data.reason) ? t('placement_' + data.reason) : null;
    const rows = available ? data.locations.map(row => h('li', {'data-registration':''},
      h('strong', {}, t('placement_' + row.source)),
      h('dl', {}, field('placement_workspace', row.workspace_id), field('placement_terminal', row.terminal_id),
        field('placement_window', row.window_id ?? '—')))) : [];
    output.replaceChildren(h('dl', {}, field('placement_profile', data.profile_id),
      available ? field('observed', when(data.observed_at)) : null));
    if (key) output.append(h('p', {}, t(key)));
    if (reason) output.append(h('p', {class:'ui-meta'}, reason));
    if (rows.length) output.append(h('ul', {}, rows));
  }
  async function lookup() {
    if (pending || !box.open) return;
    try {guard();} catch {clear(); return;}
    const ticket = ++generation;
    const controller = new AbortController();
    pending = controller;
    check.disabled = true;
    output.replaceChildren(h('p', {}, t('placement_checking')));
    const current = () => {
      if (!box.open || ticket !== generation) return false;
      try {guard(); return true;} catch {clear(); return false;}
    };
    const timer = setTimeout(() => controller.abort(), 35000);
    try {
      const data = await request(controller.signal);
      if (current()) render(data);
    } catch (error) {
      if (current()) {
        const key = error.code === 'TIMEOUT' ? 'placement_timeout'
          : error.code === 'PLACEMENT_TARGET_CHANGED' ? 'placement_changed'
          : [401,403,404].includes(error.status) ? 'placement_access' : 'placement_unavailable';
        output.replaceChildren(h('p', {}, t(key)));
      }
    } finally {
      clearTimeout(timer);
      if (ticket === generation) {pending = null; check.disabled = false;}
    }
  }
  return {box, clear};
}
