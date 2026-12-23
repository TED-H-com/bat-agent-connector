import assert from 'node:assert/strict';
import {execFileSync} from '../../scripts/hidden-child-process.mjs';
import {fileURLToPath} from 'node:url';
import test from 'node:test';
import {cliClass, cliName} from '../src/pm-agents-trend.js';
import {buildDiagnostics} from '../src/diagnostics.js';

test('session agents and their groups match Connector', async () => {
  const agents = await import('../src/session-agents.js');
  const path = fileURLToPath(new URL('../../src/bat_agent_connector/agent_kinds.py', import.meta.url));
  const groups = ['SESSION_KINDS', 'PROGRAM_KINDS', 'SIDECAR_KINDS', 'NATIVE_TURN_KINDS'];
  const server = JSON.parse(execFileSync(process.platform === 'win32' ? 'python' : 'python3', ['-c', `
import json, runpy, sys
kinds = runpy.run_path(sys.argv[1])
print(json.dumps({key: kinds[key] for key in sys.argv[2:]}))
`, path, ...groups], {encoding: 'utf8'}));
  for (const group of groups) assert.deepEqual(agents[group], server[group]);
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
