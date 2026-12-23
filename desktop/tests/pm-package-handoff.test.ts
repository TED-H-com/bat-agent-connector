import assert from 'node:assert/strict';
import test from 'node:test';
import * as handoff from '../src/pm-package-handoff.js';
import {pmPackageHandoffStrings} from '../src/pm-package-handoff-strings.js';
import {SESSION_KINDS} from '../src/session-agents.js';

for (const locale of ['en', 'zh-TW']) {
  test(`batch handoff requires a current turn ID offer for the selected program in ${locale}`, () => {
    const t = pmPackageHandoffStrings[locale];
    for (const agent of SESSION_KINDS) {
      const program = ['agy', 'grok'].includes(agent);
      for (const flag of [true, false, undefined, 'true']) {
        const catalog = {agents: [{id: 'other', turn_ids: true}, {id: agent, turn_ids: flag}]};
        const reason = handoff.batchAgentReason(agent, catalog);
        if (program && flag !== true) {
          assert.equal(reason, flag === false ? 'ph_batch_no_turn_ids' : 'ph_batch_unknown_turn_ids');
          assert.match(t[reason], locale === 'en' ? /turn IDs/ : /回合識別碼/);
        } else assert.equal(reason, '');
      }
      for (const catalog of [null, {agents: {}}, {agents: [null]}, {agents: []}, {agents: [{id: agent, stale: true, turn_ids: true}]}]) {
        assert.equal(handoff.batchAgentReason(agent, catalog), program ? 'ph_batch_unknown_turn_ids' : '');
      }
    }
  });
}
