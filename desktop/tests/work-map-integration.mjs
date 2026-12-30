// A real loopback Central, SQLite and the generated Dashboard in Chromium.
// No BAT hosts, GitHub connections, model credentials or source conversations.
import assert from 'node:assert/strict';
import {randomUUID} from 'node:crypto';
import {mkdtemp, rm} from 'node:fs/promises';
import {delimiter, resolve} from 'node:path';
import {createInterface} from 'node:readline';
import {setTimeout as sleep} from 'node:timers/promises';
import {chromium, expect as baseExpect} from '@playwright/test';
import {spawn} from '../../scripts/hidden-child-process.mjs';
import {testScratchRoot} from './test-scratch.mjs';

const expect = baseExpect.configure({timeout: 15000});
const root = resolve('..');
const python = process.env.BATC_PM_PYTHON || resolve(root, '.venv', process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python');
const scratch = await mkdtemp(resolve(testScratchRoot(), 'work-map-ui-'));
process.env.TMPDIR = process.env.TEMP = process.env.TMP = scratch;
const child = spawn(python, [resolve('tests/pm-central-fixture.py')], {
  cwd: root, stdio: ['pipe', 'pipe', 'inherit'],
  env: {...process.env, BATC_PM_FIXTURE_TEMP: scratch, PYTHONPATH: [resolve(root, 'src'), root].join(delimiter)},
});
child.stdin.on('error', () => {});
const stopped = new Promise(resolve => {
  child.once('exit', resolve);
  child.once('error', () => resolve(-1));
});
const output = createInterface({input: child.stdout});
const lines = output[Symbol.asyncIterator]();
async function next() {
  let timer;
  try {
    const line = await Promise.race([lines.next(), stopped.then(() => ({done: true})),
      new Promise((_, reject) => {timer = setTimeout(() => reject(Error('Central fixture timed out')), 90000);})]);
    assert(!line.done, 'Central fixture stopped');
    return JSON.parse(line.value);
  } finally {clearTimeout(timer);}
}

let browser;
try {
  const fixture = await next();
  const origin = 'http://127.0.0.1:' + fixture.port;
  const endpoint = origin + '/api/v1';
  const auth = {Authorization: 'Bearer ' + fixture.token};
  const writes = [];
  async function submit(action, target, params, preconditions = {}) {
    const response = await fetch(endpoint + '/operations?wait=3', {
      method: 'POST', headers: {...auth, 'Content-Type': 'application/json', 'Idempotency-Key': randomUUID()},
      body: JSON.stringify({action, target, params, preconditions}),
    });
    assert([200, 202].includes(response.status), action + ' refused with status ' + response.status);
    let {operation} = await response.json();
    for (let i = 0; i < 100 && ['queued', 'running', 'pending'].includes(operation.status); i++) {
      await sleep(100);
      const current = await fetch(endpoint + '/operations/' + operation.operation_id, {headers: auth});
      assert.equal(current.status, 200);
      ({operation} = await current.json());
    }
    assert.equal(operation.status, 'succeeded', action + ' ' + operation.error_code);
    writes.push(action);
    return operation.result;
  }

  async function prepare(label, locations, state) {
    const repository = 'example/' + label;
    const {project_id} = await submit('project.create', {}, {name: label, repositories: [repository]});
    const {work_item_id} = await submit('work_item.create', {project_id}, {
      title: label + ' handoff', state, steps: ['Verify ' + label + ' release evidence'],
    });
    const spaces = [];
    for (const name of locations) {
      const {workspace} = await submit('pm.workspace.create', {}, {name, repositories: [repository]});
      const {workspace_id} = workspace;
      await submit('pm.project.bind', {workspace_id, project_id}, {rationale: 'Review this repository'},
        {expected_workspace_version: workspace.version, expected_project_version: 1});
      await submit('pm.work.bind', {workspace_id, work_item_id}, {rationale: 'Show original delivery evidence'},
        {expected_work_version: 1, expected_binding_id: null});
      spaces.push(workspace_id);
    }
    return {project_id, work_item_id, spaces};
  }
  const verify = async () => {
    child.stdin.write(JSON.stringify({action: 'verify'}) + '\n');
    const report = await next();
    assert.deepEqual(report.actions.sort(), [...writes].sort());
    assert.equal(report.tasks, 0);
    assert.equal(report.hosts, 0);
  };
  const a = await prepare('Alpine', ['Alpine East', 'Alpine West'], 'waiting');
  const b = await prepare('Harbor', ['Harbor East'], 'doing');
  await verify();
  const map = '/pm/work-map';
  const handoff = map + '/handoff-preview';
  const denied = await fetch(endpoint + map);
  assert.equal(denied.status, 401);
  const read = await fetch(endpoint + map, {headers: auth});
  assert.equal(read.status, 200);
  const snapshot = await read.json();
  assert.equal(snapshot.projects.length, 2);
  assert.equal(snapshot.projects.flatMap(p => p.topics).length, 2);
  const topic = snapshot.projects.find(p => p.project_id === a.project_id).topics[0];
  assert.equal(topic.locations.length, 2);
  assert.equal(topic.blocked, true);
  const wrongSpace = await fetch(endpoint + handoff, {
    method: 'POST', headers: {...auth, 'Content-Type': 'application/json'},
    body: JSON.stringify({workspace_id: b.spaces[0], work_item_id: a.work_item_id}),
  });
  assert.equal(wrongSpace.status, 404);

  browser = await chromium.launch();
  for (const locale of ['en', 'zh-TW']) {
    const zh = locale === 'zh-TW';
    const context = await browser.newContext({locale, viewport: zh ? {width: 390, height: 844} : {width: 1366, height: 900}});
    await context.grantPermissions(['clipboard-write', 'clipboard-read'], {origin});
    const page = await context.newPage();
    const errors = [], effects = [];
    const called = (request, path) => new URL(request.url()).pathname === '/api/v1' + path;
    // The bearer-only fixture has no managed browser cookie endpoint.
    // Chromium reports this expected optional bootstrap response on its console.
    const cookieProbe = endpoint + '/browser-session';
    const missingCookieRoute = url => url === cookieProbe;
    page.on('pageerror', error => errors.push(error.name));
    page.on('console', event => {
      if (event.text().includes(fixture.token)) errors.push('credential in console');
      if (event.type() === 'error' && !(missingCookieRoute(event.location().url) && event.text().includes('404'))) {
        errors.push(event.type());
      }
    });
    page.on('request', request => {
      const url = new URL(request.url());
      if (request.url().includes(fixture.token)) errors.push('credential in URL');
      if (!['GET', 'HEAD'].includes(request.method()) && !called(request, handoff)) effects.push(request.method());
      if (['http:', 'https:'].includes(url.protocol) && url.origin !== origin) errors.push('external request');
    });
    page.on('response', response => {
      if (response.request().method() === 'GET' && missingCookieRoute(response.url()) && response.status() === 404) return;
      if (response.status() >= 400) errors.push(response.status());
    });
    await page.addInitScript(({token, locale, origin}) => {
      if (location.origin !== origin) return;
      sessionStorage.setItem('batc.dashboard.token', token);
      localStorage.setItem('batc.lang', locale);
    }, {token: fixture.token, locale, origin});
    const start = performance.now();
    await page.goto(origin + '/dashboard/');
    const region = page.locator('[data-work-map="all"]');
    await expect(region.locator('[data-wm-project]')).toHaveCount(2);
    const elapsed = Math.round(performance.now() - start);
    await expect(region).toContainText(zh ? '工作地圖' : 'Work map');
    const topics = region.locator('[data-wm-topic]');
    await expect(topics).toHaveCount(2);
    await expect(topics.first()).toHaveAttribute('data-wm-topic', a.work_item_id);
    const work = region.locator('[data-wm-topic="' + a.work_item_id + '"]');
    await work.locator('summary').click();
    await expect(work.locator('[data-wm-preview]')).toHaveCount(2);
    const response = page.waitForResponse(r => called(r.request(), handoff));
    await work.locator('[data-wm-preview="' + a.spaces[1] + '"]').click();
    const result = await (await response).json();
    assert.equal(result.workspace_id, a.spaces[1]);
    assert.equal(result.work_item_id, a.work_item_id);
    assert(result.prompt.includes('Verify Alpine release evidence'));
    assert(!result.prompt.includes('Harbor'));
    await expect(work.locator('.wm-preview:visible pre')).toHaveText(result.prompt);
    await work.getByRole('button', {name: zh ? '複製摘要' : 'Copy summary', exact: true}).click();
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(result.summary);
    await work.getByRole('button', {name: zh ? '複製提示詞' : 'Copy prompt', exact: true}).click();
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(result.prompt);
    await region.locator('[data-wm-metric="merge"]').click();
    await expect(region.locator('.wm-drill')).toBeVisible();
    await region.locator('[data-wm-filter="project"]').selectOption(b.project_id);
    await expect(topics).toHaveCount(1);
    await expect(topics.first()).toHaveAttribute('data-wm-topic', b.work_item_id);
    await page.goto(origin + '/dashboard/#/work-map/' + a.spaces[0]);
    const scoped = page.locator('[data-work-map="' + a.spaces[0] + '"]');
    await expect(scoped.locator('[data-wm-topic]')).toHaveCount(1);
    await expect(scoped).not.toContainText('Harbor');
    await scoped.locator('[data-wm-topic] summary').click();
    await expect(scoped.locator('[data-wm-preview]')).toHaveCount(1);
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1), 'Dashboard overflow');
    await verify();
    await context.close();
    assert.deepEqual(effects, []);
    assert.deepEqual(errors, []);
    console.log('Work map', locale, 'rendered in', elapsed, 'ms. Two projects, three locations, no extra journal actions.');
  }
} finally {
  try {await browser?.close();}
  finally {
    child.stdin.end('{"action":"stop"}\n');
    for (const signal of ['SIGTERM', 'SIGKILL']) {
      if (await Promise.race([stopped.then(() => true), sleep(4000, false, {ref: false})])) break;
      child.kill(signal);
    }
    await stopped;
    output.close();
    await rm(scratch, {recursive: true, force: true});
  }
}
