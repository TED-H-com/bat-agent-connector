import assert from 'node:assert/strict';
import {execFileSync} from '../../scripts/hidden-child-process.mjs';
import {fileURLToPath} from 'node:url';
import test from 'node:test';
import {cliClass, cliName} from '../src/pm-agents-trend.js';
import {buildDiagnostics} from '../src/diagnostics.js';

test('session agents and their groups match Connector', async () => {
  const agents = await import('../src/session-agents.js');
  const path = fileURLToPath(new URL('../../src/bat_agent_connector/agent_kinds.py', import.meta.url));
  const groups = ['SESSION_KINDS', 'PROGRAM_KINDS', 'SIDECAR_KINDS'];
  const server = JSON.parse(execFileSync(process.platform === 'win32' ? 'python' : 'python3', ['-c', `
import json, runpy, sys
kinds = runpy.run_path(sys.argv[1])
print(json.dumps({key: kinds[key] for key in sys.argv[2:]}))
`, path, ...groups], {encoding: 'utf8'}));
  for (const group of groups) assert.deepEqual(agents[group], server[group]);
  assert.deepEqual(agents.NATIVE_TURN_KINDS, ['claude', 'codex']);
  assert.deepEqual(server.SESSION_KINDS.map(cliName), ['Claude', 'Codex', 'Antigravity', 'Grok']);
});

test('usage labels and classes distinguish Antigravity and preserve unfamiliar IDs', () => {
  assert.equal(cliName('agy'), 'Antigravity');
  assert.equal(cliClass('agy'), 'agy');
  assert.equal(cliName('constructor'), 'constructor');
  assert.equal(cliClass('future'), 'other');
});

test('diagnostics allow only known agent capability flags', () => {
  const capabilities = {agy: true, grok: false, private: true};
  const flags = buildDiagnostics({hosts: [{host: 'demo', bat: {capabilities}}]}).hosts[0].bat.capabilities;
  assert.equal(flags.agy, true);
  assert.equal(flags.grok, false);
  assert.equal(flags.private, undefined);
});

for (const locale of ['en', 'zh-TW']) test(`start refusals explain the outcome in ${locale}`, async () => {
  const {STRINGS} = await import('../src/i18n.js');
  const {errorPresentation} = await import('../src/error-presentation.js');
  const t = key => STRINGS[locale][key] ?? key;
  const messages = {
    AGENT_NOT_OFFERED: /does not offer|未提供/,
    AGENT_TURN_IDS_NOT_OFFERED: /single session|單一工作階段/,
    CLAUDE_TURN_IDS_NOT_OFFERED: /Claude sessions.*choose Codex|Claude 工作階段.*改選 Codex/,
    AGENT_NOT_INSTALLED: /not installed|尚未安裝/,
    START_SESSION_MISMATCH: /unexpected session|工作階段與要求不符/,
    CONFINEMENT_UNSUPPORTED: /host account verified by Connector.*predecessor's protected folders|已驗證的主機帳號.*前一個工作階段的受保護資料夾/,
  };
  for (const [code, expected] of Object.entries(messages)) {
    assert.match(errorPresentation({code, message:'raw diagnostic'}, t).summary, expected);
  }
});

test('start refusal codes have short labels on the operation page', async () => {
  const {reasonLabel, uiStrings} = await import('../src/ui/ui-strings.js');
  for (const language of ['en', 'zh-TW']) {
    const t = key => uiStrings[language][key];
    for (const code of ['AGENT_NOT_OFFERED','AGENT_TURN_IDS_NOT_OFFERED','CLAUDE_TURN_IDS_NOT_OFFERED','AGENT_NOT_INSTALLED','START_SESSION_MISMATCH','CONFINEMENT_UNSUPPORTED']) {
      assert.notEqual(reasonLabel(t, code), t('ui_reason_unavailable'));
    }
  }
});

// Plain objects stand in for DOM options; agentOptions only builds them.
const fakeOption = (tag: string, attrs: any, ...children: any[]) => ({tag, attrs, text: children.join('')});
const shown = (options: any[]) => options.map(option => [option.attrs.value, option.text, option.attrs['data-agent-label'] ?? null]);

for (const [locale, suffix] of [['en', ' (preview)'], ['zh-TW', '（試演模式）']]) test(`agent pickers that start work mark Antigravity and Grok as previews in ${locale}`, async () => {
  const {agentOptions, agentLabel} = await import('../src/session-agents.js');
  const {STRINGS} = await import('../src/i18n.js');
  const t = (key: string, params: Record<string, string> = {}) =>
    (STRINGS[locale][key] ?? key).replace(/\{(\w+)\}/g, (_: string, name: string) => params[name] ?? '');
  assert.deepEqual(shown(agentOptions(fakeOption, {t})), [
    ['claude', 'Claude', 'Claude'], ['codex', 'Codex', 'Codex'],
    ['agy', `Antigravity${suffix}`, `Antigravity${suffix}`], ['grok', `Grok${suffix}`, `Grok${suffix}`]]);
  assert.equal(agentLabel('agy', t), `Antigravity${suffix}`);
  assert.equal(agentLabel('grok', t), `Grok${suffix}`);
  assert.equal(agentLabel('codex', t), 'Codex');
  // An agent this Dashboard does not know keeps its raw ID and gets no stored label.
  assert.deepEqual(shown(agentOptions(fakeOption, {offered: ['future'], t})), [['future', 'future', null]]);
});

test('read-only agent displays keep the plain labels', async () => {
  const {agentOptions, agentLabel} = await import('../src/session-agents.js');
  assert.deepEqual(shown(agentOptions(fakeOption)).map(([value, text]) => [value, text]),
    [['claude', 'Claude'], ['codex', 'Codex'], ['agy', 'Antigravity'], ['grok', 'Grok']]);
  assert.equal(agentLabel('agy'), 'Antigravity');
  assert.equal(agentLabel('grok'), 'Grok');
});

test('a host that does not offer Antigravity or Grok gets neither option where pickers follow its offer', async () => {
  const {agentOptions} = await import('../src/session-agents.js');
  const t = (key: string, params: Record<string, string> = {}) => `${params.label ?? key} (preview)`;
  assert.deepEqual(shown(agentOptions(fakeOption, {offered: ['claude', 'codex'], t})).map(([value]) => value), ['claude', 'codex']);
  assert.deepEqual(shown(agentOptions(fakeOption, {offered: ['codex', 'grok'], t})).map(([value, text]) => [value, text]),
    [['codex', 'Codex'], ['grok', 'Grok (preview)']]);
  // A saved choice the host no longer offers stays visible only as a disabled raw value.
  const kept = agentOptions(fakeOption, {offered: ['claude'], selected: 'agy', t});
  assert.deepEqual(kept.map((option: any) => [option.attrs.value, option.attrs.disabled ?? false, option.text]),
    [['claude', false, 'Claude'], ['agy', true, 'agy']]);
});
