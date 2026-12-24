import {test} from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {STRINGS} from '../src/i18n.js';
import {hostSourceLine, hostSourceText, PROFILE_SOURCE_STATES} from '../src/host-source.js';
import {setupConnectionFacts, setupDraftForStorage} from '../src/managed-setup.js';

const fill = (text: string, vars: Record<string, string> = {}) => text.replace(/\{(\w+)\}/g, (_, key) => vars[key] ?? `{${key}}`);
const translator = (locale: 'en' | 'zh-TW') => (key: string, vars?: Record<string, string>) => {
  const text = (STRINGS as any)[locale][key];
  assert.equal(typeof text, 'string', `${locale} has ${key}`);
  return fill(text, vars);
};
const source = (state: string, follow = true) => ({kind: 'bat_profile', profile_id: 'build-box', profile_name: 'Build box', follow, state});
const host = JSON.parse(readFileSync(new URL('../../tests/fixtures/managed-setup-evidence.json', import.meta.url), 'utf8')).states.checking.hosts[0];

const expected = {
  en: {
    changed: 'The server in the BAT profile "Build box" has a new certificate. This host stays unchanged and keeps its history. To connect with the new certificate, create a new host from this profile.',
    moved: 'Follows the BAT connection profile "Build box" and connects to wss://demo.example:9877/.',
    following: 'Follows the BAT connection profile "Build box".',
    copied: 'Made from the BAT connection profile "Build box"; its address and certificate were copied.',
    PROFILE_DRIFT: 'The BAT connection profile "Build box" now has a different address or certificate.',
    PROFILE_MISSING: 'The BAT connection profile "Build box" is no longer available or is incomplete.',
    PROFILE_ROUTE_UNSUPPORTED: 'The BAT connection profile "Build box" uses an SSH route, which cannot be followed yet.',
    DATA_DIRECTORY: 'The BAT application\'s data folder cannot be read, so the profile "Build box" cannot be checked.',
    PROFILE_INDEX: 'The BAT application\'s profile list cannot be read, so the profile "Build box" cannot be checked.',
    stop: 'This host does not connect until the profile matches again or you import it again.',
    keep: 'This host keeps the copied address and certificate.',
  },
  'zh-TW': {
    changed: 'BAT 連線設定檔「Build box」的伺服器已更換憑證。這台主機會維持原設定並保留歷程。若要用新憑證連線，請從此設定檔建立新主機。',
    moved: '跟隨 BAT 連線設定檔「Build box」，連線至 wss://demo.example:9877/。',
    following: '跟隨 BAT 連線設定檔「Build box」。',
    copied: '由 BAT 連線設定檔「Build box」建立，已複製其位址與憑證指紋。',
    PROFILE_DRIFT: 'BAT 連線設定檔「Build box」的位址或憑證指紋已變更。',
    PROFILE_MISSING: 'BAT 連線設定檔「Build box」已不存在或資料不完整。',
    PROFILE_ROUTE_UNSUPPORTED: 'BAT 連線設定檔「Build box」使用 SSH 路由，目前還無法跟隨。',
    DATA_DIRECTORY: '無法讀取 BAT 應用程式的資料資料夾，因此無法檢查設定檔「Build box」。',
    PROFILE_INDEX: '無法讀取 BAT 應用程式的設定檔清單，因此無法檢查設定檔「Build box」。',
    stop: '在設定檔恢復一致或重新匯入之前，這台主機不會連線。',
    keep: '這台主機保留已複製的位址與憑證指紋。',
  },
} as const;

for (const locale of ['en', 'zh-TW'] as const) {
  const t = translator(locale), copy = expected[locale];
  test(`${locale}: shared port comes from the checked host row`, () => {
    const url = 'wss://127.0.0.1:9877/';
    const line = hostSourceLine({kind: 'manual', url}, 1, 'wss://127.0.0.1:9876/');
    assert.equal(hostSourceText(line, t), locale === 'en'
      ? `Connects to BAT on this computer at ${url}.` : `透過 ${url} 連線到這台電腦上的 BAT。`);
  });
  test(`${locale}: every source state maps to its own text`, () => {
    assert.equal(hostSourceText(hostSourceLine(source(''), 1), t), copy.following);
    assert.equal(hostSourceText(hostSourceLine(source('', false), 1), t), copy.copied);
    for (const state of PROFILE_SOURCE_STATES) {
      const family = state.startsWith('DATA_DIRECTORY_') ? 'DATA_DIRECTORY' : state.startsWith('PROFILE_INDEX_') ? 'PROFILE_INDEX' : state;
      const gap = locale === 'en' ? ' ' : '';
      assert.equal(hostSourceText(hostSourceLine(source(state), 1), t), state === 'PROFILE_DRIFT' ? copy.changed : `${(copy as any)[family]}${gap}${copy.stop}`, state);
      assert.equal(hostSourceText(hostSourceLine(source(state, false), 1), t), `${(copy as any)[family]}${gap}${copy.keep}`, state);
      for (const key of [`setup_observation_reason_${state}`, `error_code_${state}`]) {
        const text = t(key);
        assert.ok(text.length > 0 && !/[A-Z]{2,}_[A-Z]/.test(text) && !text.includes('/'), `${key}: no code or path`);
      }
    }
  });
  for (const follow of [true, false]) for (const differs of [true, false]) {
    test(`${locale}: ${follow ? 'following' : 'copied'} profile with ${differs ? 'a new' : 'the same'} address`, () => {
      const url = 'wss://demo.example:9877/';
      const accepted = differs ? 'wss://demo.example:9876/' : 'wss://DEMO.example:9877';
      for (const state of ['', ...PROFILE_SOURCE_STATES]) {
        const row = source(state, follow);
        const ordinary = hostSourceText(hostSourceLine(row, 1), t);
        assert.equal(hostSourceText(hostSourceLine({...row, url}, 1, accepted), t),
          follow && !state && differs ? copy.moved : ordinary, state);
      }
    });
  }
  test(`${locale}: the follow control and review texts exist`, () => {
    for (const key of ['setup_follow_profile', 'setup_follow_profile_hint', 'setup_follow_profile_route', 'setup_follow_on', 'setup_follow_off']) assert.ok(t(key));
  });
}

test('manual hosts, older centrals and malformed sources show nothing new', () => {
  assert.equal(hostSourceLine({kind: 'manual'}, 1), null);
  assert.equal(hostSourceLine(source(''), undefined), null);
  assert.equal(hostSourceLine(source('PROFILE_DRIFT'), 2), null);
  assert.equal(hostSourceLine({kind: 'bat_profile', follow: true, state: ''}, 1), null);
  assert.equal(hostSourceLine(source('SOMETHING_NEW'), 1)?.key, 'setup_source_state_unknown');
  assert.equal(hostSourceLine({...source(''), profile_name: ''}, 1)?.name, 'build-box');
});

test('a refused host is explained by its state, never as an unknown transport problem', () => {
  for (const state of PROFILE_SOURCE_STATES) {
    const row = structuredClone(host);
    row.connection_observation.facets.transport.reason = state;
    const fact = setupConnectionFacts(row, {now: Date.parse('2027-01-15T08:00:00Z')}).transport;
    assert.equal(fact.value, 'unavailable', state);
    assert.equal(fact.reason, state);
  }
});

test('the follow choice survives in a draft and in a retained request', () => {
  assert.equal(setupDraftForStorage({host: 'demo', follow_profile: true}).follow_profile, true);
  assert.equal(setupDraftForStorage({host: 'demo', follow_profile: 'yes'}).follow_profile, undefined);
  const request = {action: 'setup.host', target: {host: 'demo'}, params: {import_profile_id: 'build-box', follow_profile: true},
    preconditions: {config_revision: 'a'.repeat(64)}};
  assert.deepEqual(setupDraftForStorage({intent: {key: 'k', request}}).intent, {key: 'k', request});
});
