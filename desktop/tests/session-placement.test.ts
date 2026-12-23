import {test} from 'node:test';
import assert from 'node:assert/strict';
import {STRINGS} from '../src/i18n.js';

const target = {host:'demo', session_id:'session-1'};
const row = {terminal_id:'session-1', workspace_id:'space', profile_id:'profile', source:'live', window_id:null};
const result = {...target, version:1, scope:'configured_profile', status:'available', disposition:'located',
  profile_id:'profile', consistency:'sequential', atomic:false, observed_at:'2026-11-01T00:00:00Z', locations:[row]};

test('registration display accepts only the current target, profile and complete sequential read', async () => {
  const {placementMessage} = await import('../src/session-placement.js');
  assert.equal(placementMessage(result, target), null);
  for (const patch of [{host:'other'}, {session_id:'other'}, {profile_id:'other'}, {version:2}, {scope:'all'},
    {atomic:true}, {observed_at:null}, {disposition:'unregistered'}, {locations:null},
    {locations:[{...row, terminal_id:'other'}]}, {locations:[{...row, source:'unknown'}]}]) {
    assert.throws(() => placementMessage({...result,...patch}, target));
  }
});

test('both languages explain each registration state and fixed failure reason', async () => {
  const {placementMessage} = await import('../src/session-placement.js');
  const keys = ['placement_title', 'placement_check', 'placement_help', 'placement_live', 'placement_persisted',
    'placement_ambiguous', 'placement_unregistered', 'placement_unsupported', 'placement_unaddressable', 'placement_unavailable'];
  for (const key of keys) {
    assert.ok(STRINGS.en[key] && STRINGS['zh-TW'][key]);
    assert.notEqual(STRINGS.en[key], STRINGS['zh-TW'][key]);
  }
  for (const status of ['unsupported', 'unaddressable', 'unavailable']) {
    assert.equal(placementMessage({...result, status, locations:null}, target), 'placement_' + status);
  }
  for (const reason of ['timeout', 'connection_failed', 'invalid_reply', 'host_read_failed', 'negotiation_unavailable']) {
    assert.ok(STRINGS.en['placement_' + reason] && STRINGS['zh-TW']['placement_' + reason]);
  }
});
