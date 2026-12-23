import assert from 'node:assert/strict';
import test from 'node:test';
import * as handoff from '../src/pm-package-handoff.js';
import {pmPackageHandoffStrings} from '../src/pm-package-handoff-strings.js';
import {SESSION_KINDS} from '../src/session-agents.js';

for (const locale of ['en', 'zh-TW']) {
  test(`batch handoff requires a current turn ID offer for the selected agent in ${locale}`, () => {
    const t = pmPackageHandoffStrings[locale];
    for (const agent of SESSION_KINDS) {
      const named = agent !== 'codex';
      for (const flag of [true, false, undefined, 'true']) {
        const catalog = {agents: [{id: 'other', turn_ids: true}, {id: agent, turn_ids: flag}]};
        const reason = handoff.batchAgentReason(agent, catalog);
        if (named && flag !== true) {
          assert.equal(reason, flag === false ? 'ph_batch_no_turn_ids' : 'ph_batch_unknown_turn_ids');
          assert.match(t[reason], locale === 'en' ? /turn IDs/ : /回合識別碼/);
        } else assert.equal(reason, '');
      }
      for (const catalog of [null, {agents: {}}, {agents: [null]}, {agents: []}, {agents: [{id: agent, stale: true, turn_ids: true}]}]) {
        assert.equal(handoff.batchAgentReason(agent, catalog), named ? 'ph_batch_unknown_turn_ids' : '');
      }
    }
  });
}

test('a Claude batch needs the host to name Claude turns while Codex needs nothing', () => {
  const row = (fields: object) => ({agents: [{id: 'agy', turn_ids: true, stale: false}, {id: 'claude', label: 'Claude', ...fields}]});
  const cases: [unknown, string][] = [
    [row({turn_ids: true}), ''],
    [row({turn_ids: false}), 'ph_batch_no_turn_ids'],
    [row({}), 'ph_batch_unknown_turn_ids'],
    [row({turn_ids: true, stale: true}), 'ph_batch_unknown_turn_ids'],
    [row({turn_ids: false, stale: true}), 'ph_batch_unknown_turn_ids'],
    [{agents: [{id: 'agy', turn_ids: true}]}, 'ph_batch_unknown_turn_ids'],
    [undefined, 'ph_batch_unknown_turn_ids'],
    [null, 'ph_batch_unknown_turn_ids'],
  ];
  for (const [catalog, reason] of cases) {
    assert.equal(handoff.batchAgentReason('claude', catalog), reason, JSON.stringify(catalog));
    assert.equal(handoff.batchAgentReason('codex', catalog), '', JSON.stringify(catalog));
  }
});
