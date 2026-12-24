import {test} from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {connectionUrlFault, normalizeSetupFingerprint, parseBatConnectionUrl, validSetupEndpoint, validSetupHostId,
  validSetupRemoteUrl, setupDraftForStorage} from '../src/managed-setup.js';

test('repository drafts accept credential-free HTTPS and SSH, never credential URLs', () => {
  for (const url of ['https://github.com/o/r.git', 'git@github.com:o/r.git', 'ssh://git@github.com/o/r',
    'HTTPS://GITHUB.COM/O/R.GIT']) {
    assert.equal(validSetupRemoteUrl(url), true);
    assert.equal(setupDraftForStorage({remote_url: url}).remote_url, url);
  }
  for (const url of ['https://user:synthetic-secret@github.com/o/r.git', 'https://synthetic-secret@github.com/o/r',
    'https://github.com/o/r?token=synthetic-secret', 'https://github.com/o/r#synthetic-secret',
    'ssh://git:synthetic-secret@github.com/o/r', 'git@github.com:o/r?token=synthetic-secret',
    'https://github.com/o/r\n', 'https://github.com/o/r%3Ftoken=synthetic-secret']) {
    assert.equal(validSetupRemoteUrl(url), false);
    assert.equal(setupDraftForStorage({remote_url: url}).remote_url, '');
  }
});
test('draft projection removes staged selectors and keeps original-key read recovery', () => {
  const intent = {key: 'original-key', request: {action: 'setup.repository', target: {repository: 'o/r'},
    params: {remote_url: 'https://github.com/o/r.git', secret_ref: 'setup_' + 'b'.repeat(32)},
    preconditions: {config_revision: 'a'.repeat(64)}}};
  const draft = {host: 'demo', writes: false, intent, bat_secret: 'synthetic-bat-secret',
    github_secret: 'synthetic-github-secret', connection_url: 'wss://demo.example:9876?token=synthetic-secret',
    unexpected: 'synthetic-secret'};
  const expected = {host: 'demo', writes: false, intent: {key: intent.key, lookup_only: true,
    request: {action: intent.request.action}, lookup_request: {...intent.request, params: {remote_url: intent.request.params.remote_url}}}};
  assert.deepEqual(setupDraftForStorage(draft), expected);
  assert.deepEqual(setupDraftForStorage(expected), expected);
  // Old clients require request.params/target/preconditions before any replay.
  assert.equal(setupDraftForStorage(draft).intent.request.params, undefined);
  assert.equal(intent.request.params.secret_ref, 'setup_' + 'b'.repeat(32));
  assert.equal(draft.bat_secret, 'synthetic-bat-secret');
});
test('projection allow-lists nested requests and rejects unknown fields without changing their key', () => {
  const request = {action: 'setup.host', target: {host: 'demo'}, params: {
    url: 'wss://demo.example:9876', fingerprint: 'a'.repeat(64), managed_roots: ['/managed'],
    secret_ref: 'setup_' + 'b'.repeat(32)}, preconditions: {config_revision: 'a'.repeat(64)}};
  const extra = {unexpected: {secret: 'synthetic-secret'}};
  for (const broken of [{...request, ...extra}, {...request, params: {...request.params, ...extra}},
    {...request, target: {...request.target, ...extra}}, {...request, preconditions: {...request.preconditions, ...extra}},
    {...request, params: {...request.params, managed_roots: [extra]}},
    {...request, params: {...request.params, profile_id: extra}},
    {action: 'setup.verification', target: {}, params: {commands: {demo: ['node', extra]}, timeout_s: 300}, preconditions: request.preconditions}]) {
    const result = setupDraftForStorage({intent: {key: 'original-key', operation_id: 'op_' + 'c'.repeat(32), request: broken}});
    assert.equal(result.intent.key, 'original-key');
    assert.equal(result.intent.operation_id, 'op_' + 'c'.repeat(32));
    assert.equal(result.intent.problemCode, 'INVALID_CONFIGURATION');
    assert.equal(result.intent.request.params, undefined);
    assert(!JSON.stringify(result).includes('synthetic-secret'));
  }
  assert.deepEqual(setupDraftForStorage({host: extra, writes: extra, verification_base: {commands: extra}}), {});
});
test('unredacted requests and nested verification drafts remain exact and independent', () => {
  for (const [action, target, params] of [
    ['setup.host', {host: 'demo'}, {import_profile_id: 'profile-demo', managed_roots: ['/managed'], writes: false}],
    ['setup.repository', {repository: 'o/r'}, {host: 'demo', remote_url: 'https://github.com/o/r'}],
    ['setup.verification', {}, {commands: {project: ['node', '--test']}, timeout_s: 300}],
  ] as const) {
    const draft = {intent: {key: 'original-key', request: {action, target, params, preconditions: {config_revision: 'a'.repeat(64)}}},
      verification_base: {revision: 'a'.repeat(64), commands: {project: ['node', '--test']}, timeout_s: 300}};
    assert.deepEqual(setupDraftForStorage(draft), draft);
    assert.notEqual(setupDraftForStorage(draft).verification_base.commands, draft.verification_base.commands);
  }
});
test('legacy credential-bearing intents retain identity but cannot become a different replay', () => {
  for (const params of [{remote_url: 'https://user:synthetic-secret@github.com/o/r.git'},
    {url: 'wss://demo.example:9876?token=synthetic-secret'}]) {
    const intent = {key: 'original-key', operation_id: 'op_' + 'c'.repeat(32), request: {
      action: 'remote_url' in params ? 'setup.repository' : 'setup.host', target: {}, params,
      preconditions: {config_revision: 'a'.repeat(64)}}};
    const projected = setupDraftForStorage({intent});
    assert.equal(projected.intent.key, intent.key);
    assert.equal(projected.intent.operation_id, intent.operation_id);
    assert.equal(projected.intent.request.params, undefined);
    assert.equal(projected.intent.problemCode, 'INVALID_CONFIGURATION');
    assert(!JSON.stringify(projected).includes('synthetic-secret'));
    assert.deepEqual(setupDraftForStorage(projected), projected);
  }
});

const fingerprint = 'ab'.repeat(32);
for (const prefix of ['wss://', 'ws://', '']) test(`BAT URL grammar ${prefix || 'scheme-less'} and default port`, () => {
  assert.deepEqual(parseBatConnectionUrl(`${prefix}localhost?token=synthetic-secret&fp=SHA256:${fingerprint}`), {
    endpoint: 'wss://localhost:9876', fingerprint: fingerprint.toUpperCase(), token: 'synthetic-secret', loopback: true});
  assert.equal(parseBatConnectionUrl(`${prefix}demo.example:9999?token=synthetic-secret&fp=${fingerprint}`)?.endpoint, 'wss://demo.example:9999');
});
test('IPv6 loopback is a name suggestion, and URL parsing rejects malformed inputs', () => {
  assert.equal(parseBatConnectionUrl(`ws://[::1]:9876?token=synthetic-secret&fp=${fingerprint}`)?.loopback, true);
  for (const value of ['', 'bad', `https://localhost?token=x&fp=${fingerprint}`, `wss://localhost?fp=${fingerprint}`,
    'wss://localhost?token=synthetic-secret&fp=wrong', `wss://user:pass@localhost?token=x&fp=${fingerprint}`, `wss://localhost:0?token=x&fp=${fingerprint}`])
    assert.equal(parseBatConnectionUrl(value), null);
});
test('redacted BAT display links are rejected with a specific fault while normal tokens parse', () => {
  for (const value of [`wss://demo.example:9876?token=[REDACTED]&fp=${fingerprint}`,
    `wss://demo.example:9876?token=%5BREDACTED%5D&fp=${fingerprint}`,
    `demo.example?token=[REDACTED]&fp=${fingerprint}`]) {
    assert.equal(parseBatConnectionUrl(value), null);
    assert.equal(connectionUrlFault(value), 'setup_redacted_connection_url');
  }
  for (const value of ['', 'bad', `wss://localhost?fp=${fingerprint}`])
    assert.equal(connectionUrlFault(value), 'setup_invalid_connection_url');
  for (const token of ['REDACTED', 'x[REDACTED]'])
    assert.equal(parseBatConnectionUrl(`wss://demo.example:9876?token=${token}&fp=${fingerprint}`)?.token, token);
});
test('host IDs and manually entered origins match central admission rules', () => {
  for (const id of ['local', 'A_1.-', 'a'.repeat(64)]) assert.equal(validSetupHostId(id), true);
  for (const id of ['本機', '-local', '.local', '', 'a'.repeat(65), 'local\n']) assert.equal(validSetupHostId(id), false);
  for (const value of ['wss://localhost:9876', 'wss://[::1]:9876/', 'wss://demo.example:9876/']) assert.equal(validSetupEndpoint(value), true);
  for (const value of ['ws://localhost:9876', 'wss://localhost', 'wss://localhost:0', 'wss://localhost:9876/a',
    'wss://localhost:9876?token=secret', 'wss://user:pass@localhost:9876', 'wss://localhost:9876#frag', 'wss://localhost:9876/../',
    'wss://localhost:9876\n']) assert.equal(validSetupEndpoint(value), false);
});
test('fingerprints normalize optional prefix, spaces and colons without accepting partial values', () => {
  assert.equal(normalizeSetupFingerprint(` sha256:${Array(32).fill('ab').join(': ')} `), fingerprint.toUpperCase());
  assert.equal(normalizeSetupFingerprint('a'.repeat(63)), null);
  assert.equal(normalizeSetupFingerprint('g'.repeat(64)), null);
});
test('explicit protocol-default BAT ports survive URL normalization', () => {
  assert.equal(parseBatConnectionUrl(`wss://localhost:443?token=synthetic-secret&fp=${fingerprint}`)?.endpoint, 'wss://localhost:443');
  assert.equal(parseBatConnectionUrl(`ws://localhost:80?token=synthetic-secret&fp=${fingerprint}`)?.endpoint, 'wss://localhost:80');
  assert.equal(validSetupEndpoint('wss://localhost:443/'), true);
});

test('legacy and unsupported observations cannot establish readiness', async () => {
  const {setupConnectionFacts} = await import('../src/managed-setup.js');
  const unknown = host => assert.equal(setupConnectionFacts(host).connection.value, 'unknown');
  unknown({connected:false}); unknown({}); unknown({connected:true});
  for (const status of ['connected', 'checking', 'unreachable'])
    unknown({connected:true,connection_status:status});
  unknown({connected:true,connection_observation:{version:2}});
});

test('setup status separates the original operation from each current host observation', async () => {
  const {setupStatusLine} = await import('../src/managed-setup.js');
  const {operation, states} = JSON.parse(readFileSync(new URL('../../tests/fixtures/managed-setup-evidence.json', import.meta.url), 'utf8'));
  const status = (hosts: any[], op: any = operation, extra = {}) => setupStatusLine({hosts, operation: op, readReady: true, now:1800000600000, ...extra});
  const past = {key: 'setup_verified_saved', verifiedAt: operation.updated_at};
  for (const condition of ['unreachable', 'checking']) {
    assert.deepEqual(status(states[condition].hosts), past);
    assert.deepEqual(status([...states[condition].hosts, {...states.connected.hosts[0], name: 'other'}]), past);
  }
  assert.deepEqual(status(states.connected.hosts), {key: 'setup_ready'});
  assert.deepEqual(status([{...states.connected.hosts[0], name: 'other'}]), past);
  assert.deepEqual(status([]), past);
  assert.deepEqual(status(states.connected.hosts, operation, {readReady: false}), past);
  assert.deepEqual(status(states.connected.hosts, operation, {busy: true}), {key: 'setup_checking'});
  assert.deepEqual(status(states.connected.hosts, null), {key: 'setup_ready'});
  assert.deepEqual(status([...states.checking.hosts, {...states.connected.hosts[0], name: 'other'}], null), {key: ''});
  assert.deepEqual(status(states.checking.hosts, {...operation, status: 'running'}), {key: 'setup_saving'});
  assert.deepEqual(status(states.checking.hosts, {...operation, status: 'failed'}), {key: 'setup_failed_operation'});
  assert.deepEqual(status([], null), {key: 'setup_waiting'});
  assert.deepEqual(status([], null, {readReady: false}), {key: 'setup_loading'});
});

test('all producer facets use the shared clock and Settings agrees with Work', async () => {
  const {setupConnectionFacts, setupStatusLine} = await import('../src/managed-setup.js');
  const {profileStateFacts} = await import('../src/pm-work-profile-state.js');
  const {healthLabel} = await import('../src/health-display.js');
  const {t,setLocale} = await import('../src/i18n.js');
  const golden = JSON.parse(readFileSync(new URL('../../tests/fixtures/managed-setup-evidence.json', import.meta.url),'utf8'));
  for(const locale of ['en','zh-TW']) {
    setLocale(locale);
    for(const [name,body] of Object.entries(golden.observations) as [string,any][]) {
      const now=1800000780000;
      const facts=setupConnectionFacts(body.setup.hosts[0],{now});
      assert.equal(Object.keys(facts).length,4);
      const work=profileStateFacts(body.work,{now});
      if(work.fact)assert.equal(healthLabel(facts.connection,t),healthLabel(work.fact,t),name);
      if(name==='active_writer')assert.notEqual(setupStatusLine({hosts:body.setup.hosts,readReady:true,now}).key,'setup_ready');
    }
    const host=golden.observations.connected.setup.hosts[0];
    const at=Date.parse(host.connection_observation.facets.connection.valid_until);
    assert.equal(setupConnectionFacts(host,{now:at-1}).connection.freshness,'current');
    assert.equal(setupConnectionFacts(host,{now:at}).connection.freshness,'stale');
    assert.notEqual(setupStatusLine({hosts:[host],readReady:true,now:at}).key,'setup_ready');
  }
});

test('the local choice is a flag in drafts and original requests', () => {
  const draft = {import_local_host: true, intent: {key: 'same-key', request: {action: 'setup.host',
    target: {host: 'local'}, params: {import_local_host: true}, preconditions: {config_revision: 'a'.repeat(64)}}}};
  assert.deepEqual(setupDraftForStorage(draft), draft);
  assert.deepEqual(setupDraftForStorage({import_local_host: 'true'}), {});
});
