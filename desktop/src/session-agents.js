// Keep the session order and groups aligned with Connector's agent_kinds.
export const sessionAgents = new Map([
  ['claude', {label: 'Claude', mark: 'CL', sidecar: true, nativeTurn: true, failover: true}],
  ['codex', {label: 'Codex', mark: 'CX', nativeTurn: true, nextTurn: true}],
  ['agy', {label: 'Antigravity', mark: 'AG', sidecar: true, program: true}],
  ['grok', {label: 'Grok', mark: 'GK', sidecar: true, program: true}],
]);
export const SESSION_KINDS = [...sessionAgents.keys()];
export const PROGRAM_KINDS = SESSION_KINDS.filter(id => sessionAgents.get(id).program);
export const SIDECAR_KINDS = SESSION_KINDS.filter(id => sessionAgents.get(id).sidecar);
export const NATIVE_TURN_KINDS = SESSION_KINDS.filter(id => sessionAgents.get(id).nativeTurn);

// Fan-out and usage charts have historically put Codex first.
export const CODEX_FIRST = ['codex', ...SESSION_KINDS.filter(id => id !== 'codex')];

export function agentOptions(h, {offered = SESSION_KINDS, order = SESSION_KINDS, selected} = {}) {
  const ids = new Set(offered);
  const known = order.filter(id => ids.has(id));
  const unknown = [...ids].filter(id => typeof id === 'string' && id && !sessionAgents.has(id));
  const options = [...known, ...unknown].map(value => h('option', {value}, sessionAgents.get(value)?.label ?? value));
  if (selected && !ids.has(selected)) options.push(h('option', {value: selected, disabled: true}, selected));
  return options;
}
