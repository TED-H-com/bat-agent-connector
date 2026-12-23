import {execFileSync} from '../../scripts/hidden-child-process.mjs';
import {dirname, resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {STRINGS} from '../src/i18n.js';

const here = dirname(fileURLToPath(import.meta.url));
const root = resolve(here, '../..');

// Codes the scanned producers raise that never reach a person. Every entry needs its reason.
const neverShown = new Set([
  // The AHP grant checks in resource_policy.py are an internal seam: no registered action mints
  // or checks these grants (mint_ahp_grant, mint_ahp_create_grant and ahp_owned_transport.py
  // have no caller outside the tests).
  'AHP_ABSENCE_UNPROVEN', 'AHP_BINDING_CHANGED', 'AHP_BUDGET_EXPIRED', 'AHP_BUSY', 'AHP_CANCELLED',
  'AHP_CREATE_INTENT_UNPROVEN', 'AHP_GRANT_MISMATCH', 'AHP_GRANT_REQUIRED', 'AHP_HANDOFF_REQUIRED',
  'AHP_MANAGED_DIRECTORY_CHANGED', 'AHP_PERMISSION_REQUIRED', 'AHP_SCOPE_CHANGED', 'AHP_SENT_UNKNOWN',
  // Only lifecycle.approve_pending raises or reports it, and nothing calls that function:
  // session.approve_pending runs through bulk_approval.py.
  'LEGACY_PERMISSION_RAISE_DISABLED',
]);

function refusalCodes() {
  const output = execFileSync('python3', [resolve(here, 'scan-refusal-codes.py'), resolve(root, 'src/bat_agent_connector')], {encoding: 'utf8'});
  const families = new Map<string, Set<string>>();
  for (const line of output.split('\n').map(row => row.trim()).filter(Boolean)) {
    const [family, code] = line.split(' ');
    if (!families.has(family)) families.set(family, new Set());
    families.get(family)!.add(code);
  }
  return families;
}

test('session start, permission, resource policy and unsent refusals have English and Traditional Chinese texts', () => {
  const families = refusalCodes();
  // One code per way the scanner finds codes, so a scanner regression cannot pass silently.
  const sentinels: Record<string, string[]> = {
    confinement: ['HOST_ACCOUNT_UNVERIFIED', 'CONFINEMENT_START_UNSETTLED', 'FAILOVER_SUCCESSOR_MISMATCH', 'START_IN_PROGRESS'],
    permissions: ['PERMISSIONS_HOST_POLICY', 'PERMISSIONS_STREAMING', 'LEGACY_PERMISSION_RAISE_DISABLED'],
    resource_policy: ['GRANT_REQUIRED', 'MANUAL_READ_ONLY', 'NOT_A_BAT_WORKTREE', 'AHP_BUSY'],
    not_sent: ['START_NOT_SENT', 'MERGE_NOT_SENT', 'TASK_CLEANUP_STOP_NOT_SENT'],
  };
  for (const [family, codes] of Object.entries(sentinels)) for (const code of codes)
    assert.ok(families.get(family)?.has(code), `scanner missed ${family} ${code}`);
  const all = new Set([...families.values()].flatMap(codes => [...codes]));
  assert.deepEqual([...neverShown].filter(code => !all.has(code)), [], 'remove codes that are no longer raised');
  const missing = [];
  for (const [family, codes] of families) for (const code of codes) {
    if (neverShown.has(code)) continue;
    const key = `error_code_${code}`, en = STRINGS.en[key], zh = STRINGS['zh-TW'][key];
    if (typeof en !== 'string' || !en.trim() || typeof zh !== 'string' || !zh.trim() || en === zh) missing.push(`${family} ${code}`);
  }
  assert.deepEqual(missing, []);
});
