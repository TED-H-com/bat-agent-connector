import {httpEventDelivery} from './event-delivery.mjs';
// Actual central admission and receipts; browser reply loss is injected after its request reached central.
import {spawn} from '../../scripts/hidden-child-process.mjs';
import {createInterface} from 'node:readline';
import {delimiter, resolve} from 'node:path';
import {once} from 'node:events';
import {setTimeout as delay} from 'node:timers/promises';
import assert from 'node:assert/strict';
import {chromium, expect} from '@playwright/test';
const backend = resolve(process.env.BATC_START_ROOT || '..');
const python = process.env.BATC_START_PYTHON || resolve(backend, '.venv', process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python');
const child = spawn(python, [resolve('tests/session-start-fixture.py')], {cwd: backend,
  env: {...process.env, PYTHONPATH: [resolve(backend, 'src'), backend].join(delimiter)}, stdio: ['pipe', 'pipe', 'inherit']});
const stopped = once(child, 'exit'), lines = createInterface({input: child.stdout})[Symbol.asyncIterator]();
const next = async () => {const line = await lines.next(); if (line.done) throw new Error('Start fixture stopped'); return JSON.parse(line.value);};
const control = async command => {child.stdin.write(JSON.stringify(command)+'\n'); return next();};
const browser = await chromium.launch();
try {
  const fixture = await next(), origin = `http://127.0.0.1:${fixture.port}`;
  const page = await browser.newPage({locale: 'en-US'}), posts = [], errors = [];
  const events = await httpEventDelivery(page);
  page.on('pageerror', e => errors.push(e.message));
  await page.addInitScript(token => sessionStorage.setItem('batc.dashboard.token', token), fixture.token);
  let lose = true;
  await page.route('**/api/v1/operations?wait=3', async route => {
    const req = route.request(); posts.push({body: req.postDataJSON(), key: req.headers()['idempotency-key']});
    const response = await route.fetch();
    if (lose) {lose = false; await route.abort('failed');} else await route.fulfill({response});
  });
  await page.goto(origin+'/dashboard/#/start'); const form = page.locator('[data-session-start]');
  await form.getByRole('combobox', {name: 'Host', exact: true}).selectOption('h1');
  await expect(form.getByRole('combobox', {name: 'Workspace', exact: true})).toBeEnabled();
  await form.getByRole('combobox', {name: 'Workspace', exact: true}).selectOption('ws-1');
  const original = '  Keep my original words.\nDo not replace them.  ';
  await form.getByRole('textbox', {name: 'Original instructions (optional)', exact: true}).fill(original);
  await events.post(form.getByRole('button', {name: 'Start session', exact: true})); await expect(form.locator('.error')).toBeVisible();
  await control({action: 'writes', enabled: false}); await page.reload();
  await events.post(form.getByRole('button', {name: 'Retry original request'})); await expect(form).toContainText('Initial instructions were accepted');
  const id = async () => (await form.locator('a[href^="#/op/"]').getAttribute('href')).split('/').at(-1);
  const first = await id(); assert.deepEqual(posts[0], posts[1]);
  await page.reload(); await expect(form).toContainText('Start confirmed'); assert.equal(posts.length, 2);
  await control({action: 'verify', operation_id: first, operations: 1, frames: 3, status: 'succeeded', prompt: original});
  await control({action: 'writes', enabled: true}); await page.reload();
  await form.getByRole('button', {name: 'Prepare another session'}).click();
  await form.getByRole('combobox', {name: 'Workspace', exact: true}).selectOption('ws-1');
  await form.getByRole('combobox', {name: 'Agent', exact: true}).selectOption('codex');
  await form.getByRole('textbox', {name: 'Original instructions (optional)', exact: true}).fill('second original');
  await control({action: 'lose-send'});
  await events.post(form.getByRole('button', {name: 'Start session', exact: true}));
  await expect(form).toContainText('Started, but acceptance of the initial instructions is unconfirmed', {timeout: 30000});
  const second = await id(); assert.notEqual(first, second);
  await page.reload(); await expect(form).toContainText('Started, but acceptance');
  await expect(form.getByRole('button', {name: 'Prepare another session'})).toBeHidden();
  await form.getByRole('button', {name: 'Check original operation'}).click();
  await control({action: 'verify', operation_id: second, operations: 2, frames: 6, status: 'uncertain', prompt: 'second original'});
  assert.equal(posts.length, 3); assert.notEqual(posts[1].key, posts[2].key); assert.deepEqual(errors, []);
  console.log('Real central standalone start: explicit workspace, original prompt, lost reply replay before changed tier, accepted reload, distinct explicit key and uncertain Codex send without resend passed');
  const refusals = [];
  for (const locale of ['en-US', 'zh-TW']) {
    const zh = locale === 'zh-TW';
    const tab = await browser.newPage({locale});
    await tab.addInitScript(token => sessionStorage.setItem('batc.dashboard.token', token), fixture.token);
    await control({action: 'programs', offered: true});
    await tab.goto(origin+'/dashboard/#/start');
    const panel = tab.locator('[data-session-start]');
    const picker = name => panel.getByRole('combobox', {name, exact:true});
    const choose = async () => {
      await picker(zh ? '工作區' : 'Workspace').selectOption('ws-1');
      await picker(zh ? '代理' : 'Agent').selectOption('agy');
    };
    const submit = async () => {
      await panel.getByRole('button', {name:zh ? '開始工作階段' : 'Start session', exact:true}).click();
      const link = panel.locator('a[href^="#/op/"]');
      await expect(link).toHaveCount(1);
      return control({action:'effects', operation_id:(await link.getAttribute('href')).split('/').at(-1)});
    };
    await picker(zh ? '主機' : 'Host').selectOption('h1');
    await choose();
    const first = await submit();
    assert.equal(first.status, 'succeeded', JSON.stringify(first));
    await expect(panel).toContainText(zh ? '已確認啟動' : 'Start confirmed');
    await panel.getByRole('button', {name:zh ? '準備另一個工作階段' : 'Prepare another session'}).click();
    await choose();
    // The offer can disappear between selection and the final host check.
    await control({action:'programs', offered:false});
    const refused = await submit();
    assert.deepEqual(refused, {...first, status:'failed', code:'AGENT_NOT_OFFERED'});
    refusals.push({locale, shown:(await panel.innerText()).includes(zh
      ? '這台主機未提供所選的代理或啟動方式' : 'This host does not offer the selected agent or start mode')});
    await tab.close();
    console.log(locale, 'Antigravity start confirmed and withdrawn offer refused without host writes');
  }
  assert.deepEqual(refusals, [{locale:'en-US', shown:true}, {locale:'zh-TW', shown:true}]);
} finally {
  await browser.close();
  if (child.exitCode === null && child.signalCode === null) child.stdin.end(JSON.stringify({action: 'stop'})+'\n');
  await Promise.race([stopped, delay(3000, undefined, {ref: false}).then(() => child.kill())]);
}
