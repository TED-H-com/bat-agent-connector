import {test, expect, type Page} from '@playwright/test';
import {readFileSync} from 'node:fs';
import {mountSetupObservation} from './setup-observation-fixture.ts';

// The status line is a live region. A display tick that changes nothing must
// not touch it or any other Setup node, but a real change still paints.
const golden = JSON.parse(readFileSync(new URL('../../tests/fixtures/managed-setup-evidence.json', import.meta.url), 'utf8'));
const start = 1800000600000;
const copy: Record<string, Record<string, string>> = {
  en: {waiting: 'Ready to set up', ready: 'Setup is complete. You’re ready to go.', fact: 'Ready',
    verified: 'Connector verified the connection and saved the configuration for fixture at',
    expired: 'Ready · 3 min ago · Could not confirm (OBSERVATION_NOT_RENEWED)'},
  'zh-TW': {waiting: '可以開始設定了', ready: '設定完成，可以開始使用了。', fact: '已就緒',
    verified: 'Connector 已驗證連線並儲存設定：fixture · ',
    expired: '已就緒 · 3 分鐘前 · 無法確認（OBSERVATION_NOT_RENEWED）'},
};
const barrier = (page: Page) => page.evaluate(() => (window as any).__setupReadBarrier());
const dispatch = (page: Page) => page.evaluate(() => document.dispatchEvent(new Event('health-display-tick')));
// The shell's display clock: one second, then the event app.js tickHealth dispatches.
async function ticks(page: Page, count = 3) {
  for (let index = 0; index < count; index++) {await page.clock.runFor(1000); await dispatch(page);}
  await barrier(page);
}
// Record every change below the panel, including a write of the same value.
const watch = (page: Page) => page.locator('[data-managed-setup]').evaluate(node => {
  const seen: string[] = [];
  const describe = (record: MutationRecord) => {
    const target = record.target instanceof Element ? record.target : record.target.parentElement;
    const marks = [...target?.attributes || []].filter(attr => attr.name.startsWith('data-') || attr.name === 'role')
      .map(attr => `[${attr.name}]`).join('');
    seen.push(`${record.type}${record.attributeName ? ':' + record.attributeName : ''} ${target?.tagName.toLowerCase()}${marks}`);
  };
  const observer = new MutationObserver(records => records.forEach(describe));
  observer.observe(node, {subtree: true, childList: true, attributes: true, characterData: true});
  (window as any).__setupChanges = () => {observer.takeRecords().forEach(describe); observer.disconnect(); return seen;};
});
const changes = (page: Page) => page.evaluate(() => (window as any).__setupChanges());

for (const locale of ['en', 'zh-TW']) test.describe(`${locale} Setup display ticks`, () => {
  test.beforeEach(async ({page}) => {
    await page.setViewportSize({width: 1440, height: 900});
    await page.clock.install({time: new Date(start)}); await page.clock.pauseAt(start);
  });

  test('an unchanged status stays in place until the setup state changes', async ({page}) => {
    const empty = structuredClone(golden.observations.connected.setup); empty.hosts = [];
    let current = empty;
    const f = await mountSetupObservation(page, empty, golden.operation, locale,
      async route => {await route.fulfill({status: 200, json: current});}, {draft: {host: 'retained-draft'}, manualTicks: true});
    const progress = f.panel.locator('[data-setup-progress]');
    await expect(progress).toHaveText(copy[locale].waiting);
    await watch(page); await ticks(page);
    expect(await changes(page)).toEqual([]);
    await expect(progress).toHaveText(copy[locale].waiting);
    current = golden.observations.connected.setup;
    await page.evaluate(() => (window as any).__setupObservation.reload());
    await expect(progress).toHaveText(copy[locale].ready);
    await expect(progress).toBeVisible();
    await expect(f.fact('connection')).toHaveText(copy[locale].fact);
    expect(f.posts).toEqual([]);
  });

  test('host facets and the status repaint only when the observation expires', async ({page}) => {
    const f = await mountSetupObservation(page, golden.observations.connected.setup, golden.operation, locale,
      undefined, {manualTicks: true});
    const progress = f.panel.locator('[data-setup-progress]');
    await expect(f.fact('connection')).toHaveText(copy[locale].fact);
    await expect(progress).toHaveText(copy[locale].ready);
    await watch(page); await ticks(page);
    expect(await changes(page)).toEqual([]);
    // The deadline is the next real change; the same tick paints the expired facts.
    await page.clock.fastForward(180000); await dispatch(page); await barrier(page);
    await expect(f.fact('connection')).toHaveText(copy[locale].expired);
    await expect(f.panel.locator('[data-setup-facet="connection"]')).toHaveAttribute('data-freshness', 'stale');
    await expect(progress).toContainText(copy[locale].verified);
    await expect(progress.locator('time')).toHaveAttribute('datetime', new Date(golden.operation.updated_at * 1000).toISOString());
    // A status with a time stamp and expired facts stays in place as well.
    await watch(page); await ticks(page);
    expect(await changes(page)).toEqual([]);
    await expect(f.fact('connection')).toHaveText(copy[locale].expired);
    await expect(progress).toContainText(copy[locale].verified);
    expect(f.reads.filter(path => path.endsWith('/managed/setup'))).toHaveLength(3);
    expect(f.posts).toEqual([]);
  });
});
