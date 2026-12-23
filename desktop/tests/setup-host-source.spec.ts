import {test, expect, type Page} from '@playwright/test';
import {readFileSync} from 'node:fs';
import {managedSetupFixture, openSetupAdvanced} from './managed-setup-fixture.ts';

// Host rows and setup.host fields from the central that follows application profiles; the
// shapes are the producer's (see tests/test_managed_setup_follow.py).
const golden = JSON.parse(readFileSync(new URL('../../tests/fixtures/managed-setup-evidence.json', import.meta.url), 'utf8')).states.checking.hosts[0];
const profileSource = (follow: boolean, state = '', id = 'profile-demo', name = 'Demo profile') =>
  ({kind: 'bat_profile', profile_id: id, profile_name: name, follow, state});

function hostRow(name: string, source: any, transportReason: string | null = null) {
  const row = structuredClone(golden);
  row.name = name;
  for (const facet of Object.values(row.connection_observation.facets) as any[]) {
    facet.source.host = name; facet.source.ref = `${facet.source.kind}:${name}`;
  }
  if (transportReason) row.connection_observation.facets.transport.reason = transportReason;
  row.source = source;
  return row;
}

const copy = {
  en: {following: 'Follows the BAT connection profile "Demo profile".',
    copied: 'Made from the BAT connection profile "Demo profile"; its address and certificate were copied.',
    drifted: 'The BAT connection profile "Build box" now has a different address or certificate. This host does not connect until the profile matches again or you import it again.',
    driftReason: 'Not connecting: the BAT connection profile now has a different address or certificate.',
    follow: 'Follow the BAT connection profile', route: 'This profile reaches BAT through an SSH route, which cannot be followed yet.',
    refused: 'The BAT connection profile no longer has this host\'s address or certificate, so the host cannot follow it.',
    review: 'Review connection', on: 'Following', off: 'Not following'},
  'zh-TW': {following: '跟隨 BAT 連線設定檔「Demo profile」。',
    copied: '由 BAT 連線設定檔「Demo profile」建立，已複製其位址與憑證指紋。',
    drifted: 'BAT 連線設定檔「Build box」的位址或憑證指紋已變更。在設定檔恢復一致或重新匯入之前，這台主機不會連線。',
    driftReason: '未連線：BAT 連線設定檔的位址或憑證指紋已變更。',
    follow: '跟隨 BAT 連線設定檔', route: '這個設定檔經由 SSH 路由連到 BAT，目前還無法跟隨。',
    refused: 'BAT 連線設定檔已不是這台主機的位址或憑證指紋，因此無法跟隨。',
    review: '預覽連線', on: '跟隨', off: '不跟隨'},
} as const;

async function existingHost(page: Page, locale: string, source: any, {routed = false, version = 1 as number | null} = {}) {
  const state = await managedSetupFixture(page, false, locale);
  state.saved = true; state.followVersion = version; state.configuredSource = source;
  const name = locale === 'zh-TW' ? '示範連線設定檔' : 'Demo profile';
  state.profiles = [{id: 'profile-demo', name, url: 'wss://demo.example:9876/', fingerprint: 'a'.repeat(64), profile_id: 'default',
    token_available: true, ...(version === 1 ? {ssh_route: routed, hosts: ['demo']} : {})}];
  return state;
}

async function openHostForm(page: Page, state: any) {
  await page.goto('/dashboard/#/settings'); await openSetupAdvanced(page);
  await page.locator('[data-setup-connect] > summary').click();
  await page.locator('[data-setup-manual] > summary').click();
  await page.locator('[data-setup-field=host]').fill('demo');
  await page.locator('[data-setup-field=url]').fill(state.configuredUrl);
  await page.locator('[data-setup-field=fingerprint]').fill('A'.repeat(64));
}

for (const locale of ['en', 'zh-TW'] as const) test.describe(`${locale} host connection source`, () => {
  const text = copy[locale];
  test.use({viewport: {width: 1280, height: 800}});

  test('host rows say where each connection comes from', async ({page}, info) => {
    const state = await existingHost(page, locale, profileSource(true));
    state.extraHosts = [hostRow('build', profileSource(true, 'PROFILE_DRIFT', 'build-box', 'Build box'), 'PROFILE_DRIFT'),
      hostRow('manual', {kind: 'manual'}), hostRow('copied', profileSource(false))];
    await page.goto('/dashboard/#/settings');
    const row = (name: string) => page.locator(`[data-setup-host-state][data-host="${name}"]`);
    await expect(row('demo').locator('[data-setup-host-source]')).toHaveText(text.following);
    await expect(row('build').locator('[data-setup-host-source]')).toHaveText(text.drifted);
    await expect(row('build').locator('[data-setup-host-source]')).toHaveAttribute('data-state', 'PROFILE_DRIFT');
    await expect(row('build').locator('[data-setup-facet=transport] [data-setup-fact-reason]')).toHaveText(text.driftReason);
    await expect(row('copied').locator('[data-setup-host-source]')).toHaveText(text.copied);
    await expect(row('manual').locator('[data-setup-host-source]')).toHaveCount(0);
    // Three host rows do not fit 800 pixels at full size; the picture is scaled, the page is not.
    await page.locator('[data-setup-host-status]').evaluate(node => {(node as HTMLElement).style.zoom = '0.5';
      const first = node.querySelector('[data-host="demo"]') as HTMLElement;
      first.style.scrollMarginTop = '220px'; first.scrollIntoView({block: 'start'});});
    await page.screenshot({path: info.outputPath(`host-sources-${locale}.png`)});
  });

  test('the follow choice is sent only when changed and the review lists it', async ({page}, info) => {
    const state = await existingHost(page, locale, profileSource(false));
    await openHostForm(page, state);
    const follow = page.locator('[data-setup-follow] input');
    await expect(follow).toBeVisible(); await expect(follow).not.toBeChecked(); await expect(follow).toBeEnabled();
    await expect(page.locator('[data-setup-follow]')).toContainText(text.follow);
    const submit = page.locator('[data-setup-host]').getByRole('button', {name: text.review, exact: true});
    await submit.click();
    await expect(page.locator('[data-setup-review]')).toBeVisible();
    expect(state.previews[0].body.params).not.toHaveProperty('follow_profile');
    await page.locator('[data-setup-review]').getByRole('button').nth(1).click();
    await follow.check();
    await submit.click();
    const row = page.locator('[data-setup-review] tbody tr').filter({hasText: text.follow});
    await expect(row.locator('td')).toHaveText([text.off, text.on]);
    await expect(page.locator('[data-setup-review]')).not.toContainText('null');
    expect(state.previews[1].body.params.follow_profile).toBe(true);
    await page.locator('[data-setup-review]').scrollIntoViewIfNeeded();
    await page.screenshot({path: info.outputPath(`review-follow-${locale}.png`)});
  });

  test('importing a profile offers the choice off by default', async ({page}) => {
    const state = await existingHost(page, locale, {kind: 'manual'});
    await page.goto('/dashboard/#/settings'); await openSetupAdvanced(page);
    await page.locator('[data-setup-connect] > summary').click();
    await page.locator('[data-setup-manual] > summary').click();
    await page.locator('[data-setup-field=host]').fill('imported');
    const follow = page.locator('[data-setup-follow]');
    await expect(follow).toBeHidden();
    await page.locator('[data-setup-profile] select').selectOption('profile-demo');
    await expect(follow).toBeVisible(); await expect(follow.locator('input')).not.toBeChecked();
    await follow.locator('input').check();
    const saved = await page.evaluate(() => Object.entries(localStorage).find(([key]) => key.startsWith('batc.managed.setup.'))?.[1]);
    expect(JSON.parse(saved!).follow_profile).toBe(true);
    expect(state.previews).toEqual([]);
  });

  test('switching profiles resets following and respects the new route', async ({page}) => {
    const state = await existingHost(page, locale, profileSource(true));
    state.profiles!.push({...state.profiles![0], id: 'other', name: 'Other', ssh_route: true});
    await openHostForm(page, state);
    const follow = page.locator('[data-setup-follow] input');
    await expect(follow).toBeChecked();
    await page.locator('[data-setup-profile] select').selectOption('other');
    await expect(follow).not.toBeChecked();
    await expect(follow).toBeDisabled();
    await expect(page.locator('[data-setup-follow-route]')).toHaveText(text.route);
    await page.locator('[data-setup-profile] select').selectOption('profile-demo');
    await expect(follow).toBeChecked();
    await expect(follow).toBeEnabled();
  });

  test('replacing a credential shows following ending in review', async ({page}) => {
    const state = await existingHost(page, locale, profileSource(true));
    await openHostForm(page, state);
    await page.locator('[data-setup-field=bat_secret]').fill('synthetic-bat-secret');
    await expect(page.locator('[data-setup-follow]')).toBeHidden();
    await page.locator('[data-setup-discover]').click();
    await page.locator('[data-setup-host]').getByRole('button', {name: text.review, exact: true}).click();
    const row = page.locator('[data-setup-review] tbody tr').filter({hasText: text.follow});
    await expect(row.locator('td')).toHaveText([text.on, text.off]);
    expect(state.previews[0].body.params).not.toHaveProperty('follow_profile');
  });

  test('a profile with an SSH route cannot start following', async ({page}) => {
    const state = await existingHost(page, locale, profileSource(false, 'PROFILE_ROUTE_UNSUPPORTED'), {routed: true});
    await openHostForm(page, state);
    await expect(page.locator('[data-setup-follow] input')).toBeDisabled();
    await expect(page.locator('[data-setup-follow-route]')).toHaveText(text.route);
  });

  test('a refused change shows the text of its state', async ({page}) => {
    const state = await existingHost(page, locale, profileSource(false));
    state.previewRefused = true; state.refusalCode = 'PROFILE_DRIFT'; state.refusalStatus = 409;
    await openHostForm(page, state);
    await page.locator('[data-setup-follow] input').check();
    await page.locator('[data-setup-host]').getByRole('button', {name: text.review, exact: true}).click();
    await expect(page.locator('[data-error-summary]')).toHaveText(text.refused);
    expect(state.previews[0].body.params.follow_profile).toBe(true);
    expect(state.posts).toEqual([]);
  });

  test('an older central shows nothing new', async ({page}) => {
    const state = await existingHost(page, locale, profileSource(true, 'PROFILE_DRIFT'), {version: null});
    await openHostForm(page, state);
    await expect(page.locator('[data-setup-host-state][data-host="demo"]')).toBeVisible();
    await expect(page.locator('[data-setup-host-source]')).toHaveCount(0);
    await expect(page.locator('[data-setup-follow]')).toBeHidden();
    await page.locator('[data-setup-host]').getByRole('button', {name: text.review, exact: true}).click();
    await expect(page.locator('[data-setup-review]')).toBeVisible();
    expect(state.previews[0].body.params).not.toHaveProperty('follow_profile');
  });
});
