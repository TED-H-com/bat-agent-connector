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
    CONFINEMENT_UNSUPPORTED: /verified host account|已驗證的主機帳號/,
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
