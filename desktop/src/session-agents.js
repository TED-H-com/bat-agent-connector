// Keep the session order and groups aligned with Connector's agent_kinds.
export const sessionAgents = new Map([
  ['claude', {label: 'Claude', mark: 'CL', sidecar: true, nativeTurn: true, failover: true}],
  ['codex', {label: 'Codex', mark: 'CX', nativeTurn: true, nextTurn: true}],
  ['agy', {label: 'Antigravity', mark: 'AG', sidecar: true, program: true, preview: true}],
  ['grok', {label: 'Grok', mark: 'GK', sidecar: true, program: true, preview: true}],
]);
export const SESSION_KINDS = [...sessionAgents.keys()];
export const PROGRAM_KINDS = SESSION_KINDS.filter(id => sessionAgents.get(id).program);
export const SIDECAR_KINDS = SESSION_KINDS.filter(id => sessionAgents.get(id).sidecar);
export const NATIVE_TURN_KINDS = SESSION_KINDS.filter(id => sessionAgents.get(id).nativeTurn);

// Fan-out and usage charts have historically put Codex first.
export const CODEX_FIRST = ['codex', ...SESSION_KINDS.filter(id => id !== 'codex')];

// Pickers that start, hand off or run work pass t, so an agent that is not yet generally available
// reads "(preview)"; read-only displays keep the plain label. The host still decides what it offers.
export function agentLabel(id, t) {
  const agent = sessionAgents.get(id);
  if (!agent) return id;
  return t && agent.preview ? t('agent_preview_label', {label: agent.label}) : agent.label;
}

export function agentOptions(h, {offered = SESSION_KINDS, order = SESSION_KINDS, selected, t} = {}) {
  const ids = new Set(offered);
  const known = order.filter(id => ids.has(id));
  const unknown = [...ids].filter(id => typeof id === 'string' && id && !sessionAgents.has(id));
  // The shown label is kept on the option, so availability notes add to it instead of replacing it.
  const options = [...known, ...unknown].map(value => {
    const label = agentLabel(value, t);
    return h('option', {value, 'data-agent-label': sessionAgents.has(value) ? label : null}, label);
  });
  if (selected && !ids.has(selected)) options.push(h('option', {value: selected, disabled: true}, selected));
  return options;
}
