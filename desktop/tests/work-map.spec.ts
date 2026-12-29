import {test, expect} from '@playwright/test';
import {mountConversation} from './conversation-fixture.ts';
import {attentionFixture} from './attention-fixture.ts';
import {workspaceId, workId} from './pm-workbench-fixture.ts';
import {STRINGS} from '../src/i18n.js';

const second = 'ws_' + '2'.repeat(32);
const project = 'prj_' + '1'.repeat(20);
const sha = 'a'.repeat(40);
const origin = {repository_id: '42', provider_origin: 'https://github.com'};

function mapFixture() {
  const central = attentionFixture();
  const state = {requests: [] as any[], revoked: false, hold: null as Promise<void> | null, wrongScope: false, enabled: true, manage: false};
  const now = Date.now() / 1000;
  const pull = (number: number) => ({repository: 'owner/demo', number, url: 'https://github.com/owner/demo/pull/' + number,
    ...origin, repository_id: number === 7 ? '98' : '42', commits: [sha, 'b'.repeat(40)], verified: true, state: 'merged', checked_at: now});
  const dispatch = async (input: any) => {
    const url = new URL(input.path, 'http://fixture');
    const path = url.pathname;
    state.requests.push(input);
    if (path === '/projects') return {status: 200, data: {projects: [{project_id: project, name: 'First project', children: []}]}};
    if (path === '/pm/work-map/handoff-preview') {
      if (state.hold) await state.hold;
      return {status: 200, data: {bat_scope: input.body.bat_scope, workspace_id: input.body.workspace_id, work_item_id: input.body.work_item_id, summary: 'Original work is awaiting acceptance.', prompt: 'Verify AC-03.',
        native: {available: false, reason: 'Session rotated'}, checkpoint: {available: true}, handoff: {available: true}, checked_at: now}};
    }
    if (path === '/pm/work-map') {
      if (state.revoked) return {status: 403, data: {error: {code: 'FORBIDDEN'}}};
      const bat = url.searchParams.get('bat_scope');
      const scope = bat ? second : url.searchParams.get('workspace_id');
      const locations = [{workspace_id: workspaceId, name: 'First workspace'}, {workspace_id: second, name: 'Second workspace'}]
        .filter(loc => !scope || loc.workspace_id === scope || state.wrongScope);
      const sessions = [{id: 'S1', agent: 'claude', ...origin, confidence: 'confirmed', commits: [sha]},
        {id: 'S2', agent: 'codex', ...origin, confidence: 'confirmed', commits: ['b'.repeat(40)]},
        {id: 'S3', agent: 'codex', confidence: 'inferred', reason: 'Shared branch', commits: []}];
      const topic = {work_item_id: workId(1), title: 'Fix clean install', state: 'waiting', blocked: true, blocker: 'AC-03',
        next_step: 'Verify installer', next_step_source: 'work.acceptance', updated_at: now, checked_at: now,
        locations, agents: ['claude', 'codex'], deliveries: [pull(8)], sessions, acceptance: 'pending', deployment: 'unknown'};
      const paused = {...topic, work_item_id: workId(2), title: 'Paused', state: 'paused', blocked: true, blocker: null, next_step: null,
        updated_at: now - 10 * 86400, sessions: [], deliveries: [{...pull(11), state: 'open', url: 'https://wrong.example/'}]};
      const projects = [{project_id: project, name: 'First project', topics: [paused, topic]},
        {project_id: 'prj_' + '2'.repeat(20), name: 'Stale project', stale: true, topics: []}]
        .filter(row => !bat || row.project_id === project).filter(row => !url.searchParams.has('project_id') || url.searchParams.get('project_id') === row.project_id);
      return {status: 200, data: {version: 1, bat_scope: bat, workspace_id: scope, as_of: now, timezone: 'America/New_York', projects,
        coverage: {partial: false, unknown: 0, unattributed: 1, research: 1},
        filters: {projects, agents: ['claude', 'codex']},
        cohort: {window_days: 14, sessions: 3, commit: 2, pr: 2, merge: 2, observing: 0,
          drilldown: {sessions: ['S1','S2','S3'], commit: ['S1','S2'], pr: ['S1','S2'], merge: ['S1','S2'],
            observing: [], unknown: [], research: ['S4'], unattributed: ['S3']}},
        flow: {distinct_commits: 2, commits: [sha, 'b'.repeat(40)], prs_opened: 1, prs_merged: 2, opened: [pull(8)], merged: [pull(7),pull(8)]}}};
    }
    if (path === '/operations' && input.method === 'POST' && state.manage)
      return {status: 200, data: {operation: {operation_id: 'op_' + 'c'.repeat(32), status: 'succeeded'}}};
    const result = await central.dispatch(input);
    if (path === '/bootstrap' || path === '/capabilities') {
      const caps = path === '/bootstrap' ? result.data.capabilities : result.data;
      if (state.enabled) caps.features.pm_work_map = {version: 1};
      if (state.manage) {caps.scopes.push('manage'); caps.actions.push({action: 'work_item.link', allowed: true});}
    }
    return result;
  };
  return {central, state, dispatch};
}

for (const [locale, width, native] of [['en', 1440, false], ['zh-TW', 390, true]] as const) {
  test(`global Work map, cohort and read-only handoff ${locale} ${width}`, async ({browser, baseURL}, testInfo) => {
    const context = await browser.newContext({baseURL, locale, viewport: {width, height: 890}});
    try {
      const page = await context.newPage();
      const fixture = mapFixture();
      await mountConversation(page, native, fixture.dispatch);
      await page.goto('/dashboard/');
      await expect(page.getByRole('heading', {name: STRINGS[locale].wm_title, exact: true})).toBeVisible();
      const map = page.locator('[data-work-map]');
      await expect(map.locator('[data-wm-project]')).toHaveCount(2);
      await expect(map.locator('[data-wm-topic]').first()).toContainText('Fix clean install');
      await expect(map.locator('[data-wm-state=ready]')).toContainText('0');
      await expect(map.locator('[data-wm-state=idle]')).toContainText('0');
      const bounds = await map.locator('.wm-heading').first().evaluate(node =>
        ['.wm-subject', '.wm-next'].map(sel => node.querySelector(sel)!.getBoundingClientRect()));
      expect(bounds[1].y).toBeGreaterThanOrEqual(bounds[0].bottom);
      await expect(map.locator('[data-wm-metric=merge]')).toContainText('66.7%');
      await map.locator('[data-wm-metric=merge]').click();
      await expect(map.locator('.wm-drill li')).toHaveCount(2);
      await expect(map.locator('.wm-drill')).not.toContainText('S3');
      await map.locator('[data-wm-metric=prs_merged]').click();
      await expect(map.locator('.wm-drill')).toContainText('#7');
      await expect(map.locator('.wm-drill')).toContainText('#8');
      await expect(map.locator('.wm-drill li').first().locator('[data-wm-contributor]')).toHaveCount(0);
      await expect(map.locator('.wm-drill li').last().locator('[data-wm-contributor]')).toHaveCount(2);
      await map.locator('[data-wm-metric=unattributed]').click();
      await expect(map.locator('.wm-drill')).toContainText('S3');
      await testInfo.attach('work-map', {body: await page.screenshot({fullPage: true}), contentType: 'image/png'});
      await map.locator('[data-wm-filter=period]').selectOption('yesterday');
      await map.locator('[data-wm-filter=agent]').selectOption('codex');
      await map.locator('[data-wm-filter=project]').selectOption(project);
      await expect(map.locator('[data-wm-project]')).toHaveCount(1);
      const request = new URL(fixture.state.requests.filter(row => row.path.startsWith('/pm/work-map?')).at(-1).path, 'http://fixture');
      expect(Object.fromEntries(request.searchParams)).toMatchObject({period: 'yesterday', agent: 'codex', project_id: project});
      await map.locator('[data-wm-state=blocked]').click();
      await expect(map.locator('[data-wm-topic]')).toHaveCount(1);
      await map.locator('.wm-topic > summary').click();
      await expect(map.locator('.wm-detail')).toContainText('Shared branch');
      await expect(map.locator('[data-wm-preview]')).toHaveCount(2);
      await expect(map.locator('.wm-target a').last()).toHaveAttribute('href', `#/pm/${second}/board?select=${workId(1)}`);
      await map.locator('[data-wm-preview]').last().click();
      await expect(map.locator('.wm-preview:visible')).toContainText('Session rotated');
      await expect(map.locator('.wm-preview:visible')).toContainText('Verify AC-03.');
      const writes = fixture.state.requests.filter(item => item.method !== 'GET');
      expect(writes).toHaveLength(1);
      expect(writes[0]).toMatchObject({path: '/pm/work-map/handoff-preview', body: {workspace_id: second, work_item_id: workId(1), locale}});
      expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(1);
      await expect(map.locator('a[href*="wrong.example"]')).toHaveCount(0);
      fixture.state.revoked = true;
      fixture.central.data.cursor++;
      await expect(map).not.toContainText('Fix clean install');
      await expect(map.locator('option')).not.toContainText(['First project']);
      await expect(map).not.toContainText('Verify AC-03.');
      await expect(map.locator('[data-wm-metric]')).toHaveCount(0);
      await map.locator('a[href="#/home"]').click();
      await expect(map).toHaveCount(0);
    } finally {await context.close();}
  });
}

test('work map never broadens the workspace on a failed scope or reveals a late preview after revocation', async ({page}) => {
  const fixture = mapFixture();
  const {state} = fixture;
  await mountConversation(page, false, fixture.dispatch);
  await page.goto('/dashboard/#/work-map/' + second);
  await page.locator('.wm-topic > summary').first().click();
  await expect(page.locator('[data-wm-preview]')).toHaveCount(1);
  let release!: () => void;
  state.hold = new Promise(resolve => {release = resolve;});
  await page.locator('[data-wm-preview]').click();
  await expect.poll(() => state.requests.filter(row => row.method === 'POST').length).toBe(1);
  state.wrongScope = true;
  fixture.central.data.cursor++;
  await expect(page.locator('.work-map')).toContainText(STRINGS.en.wm_unavailable);
  release();
  await expect(page.locator('.work-map')).not.toContainText('Verify AC-03.');
  expect(state.requests.filter(row => row.path.startsWith('/pm/work-map?')).every(row => row.path.includes('workspace_id=' + second))).toBe(true);
});

test('external work classification is optional, requires time and is only sent on session link', async ({page}) => {
  const {state, central, dispatch} = mapFixture();
  state.manage = true;
  await mountConversation(page, false, dispatch);
  await page.goto('/dashboard/#/item/' + central.data.items[0].work_item_id);
  await page.getByLabel(STRINGS.en.wm_kind).selectOption('coding');
  await page.getByLabel(STRINGS.en.link_ref_hint).fill('demo/session-1');
  await page.getByRole('button', {name: STRINGS.en.link, exact: true}).click();
  await expect(page.getByText(STRINGS.en.wm_start_invalid)).toBeVisible();
  const started = '2026-01-12T13:05';
  await page.getByLabel(STRINGS.en.wm_started).fill(started);
  await page.getByRole('button', {name: STRINGS.en.link, exact: true}).click();
  await expect.poll(() => state.requests.filter(row => row.method === 'POST').length).toBe(1);
  const sent = state.requests.find(row => row.method === 'POST');
  expect(sent.body.params).toMatchObject({kind: 'session', ref: 'demo/session-1', session_kind: 'coding',
    started_at: await page.evaluate(value => Date.parse(value) / 1000, started)});
});

test('Suite deep link retains the pinned BAT scope through filters and previews and refuses malformed links', async ({page}) => {
  const fixture = mapFixture();
  await mountConversation(page, false, fixture.dispatch);
  const token = 'b'.repeat(64);
  const reads = () => fixture.state.requests.filter(row => row.path.startsWith('/pm/work-map?'));
  await page.goto('/dashboard/#/work-map/bat/' + token.slice(1));
  await expect(page.getByText(STRINGS.en.wm_unavailable)).toBeVisible();
  expect(reads()).toHaveLength(0);
  await page.goto('/dashboard/#/work-map/bat/' + token);
  await page.locator('[data-wm-filter=period]').selectOption('week');
  await expect.poll(() => reads().length).toBe(2);
  await page.locator('.wm-topic > summary').first().click();
  await expect(page.locator('[data-wm-preview]')).toHaveCount(1);
  await page.locator('[data-wm-preview]').click();
  await expect(page.locator('.wm-preview:visible')).toContainText('Session rotated');
  for (const {path} of reads()) {
    const query = new URL(path, 'http://fixture').searchParams;
    expect(query.get('bat_scope')).toBe(token);
    expect(query.has('workspace_id')).toBe(false);
  }
  expect(fixture.state.requests.find(row => row.method === 'POST').body).toMatchObject({workspace_id: second, bat_scope: token});
});

test('legacy Connector stays on Pending and declines work map deep links', async ({page}) => {
  const fixture = mapFixture();
  fixture.state.enabled = false;
  await mountConversation(page, false, fixture.dispatch);
  await page.goto('/dashboard/');
  await expect(page.locator('[data-shell-pending]')).toHaveAttribute('aria-current', 'page');
  await expect(page.locator('[data-shell-work-map]')).toHaveCount(0);
  await page.goto('/dashboard/#/work-map');
  await expect(page.getByText(STRINGS.en.wm_unavailable)).toBeVisible();
  expect(fixture.state.requests.some(row => row.path.startsWith('/pm/work-map'))).toBe(false);
});
