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
  en: {copied: 'Made from the BAT connection profile "Demo profile"; its address and certificate were copied.',
    changed: 'The server in the BAT profile "Build box" has a new certificate. This host stays unchanged and keeps its history. To connect with the new certificate, create a new host from this profile.',
    driftReason: 'Not connecting because the BAT profile has a different certificate.',
    moved: 'Follows the BAT connection profile "Demo profile" and connects to wss://demo.example:9877/.', create: 'Create a new host from this profile',
    follow: 'Follow the BAT connection profile', route: 'This profile reaches BAT through an SSH route, which cannot be followed yet.',
    refusal: 'The BAT profile has a different certificate. Use a new host name to connect.',
    review: 'Review connection', on: 'Following', off: 'Not following'},
  'zh-TW': {copied: '由 BAT 連線設定檔「Demo profile」建立，已複製其位址與憑證指紋。',
    changed: 'BAT 連線設定檔「Build box」的伺服器已更換憑證。這台主機會維持原設定並保留歷程。若要用新憑證連線，請從此設定檔建立新主機。',
    driftReason: '未連線，因為 BAT 連線設定檔的憑證指紋已變更。',
    moved: '跟隨 BAT 連線設定檔「Demo profile」，連線至 wss://demo.example:9877/。', create: '從此設定檔建立新主機',
    follow: '跟隨 BAT 連線設定檔', route: '這個設定檔經由 SSH 路由連到 BAT，目前還無法跟隨。',
    refusal: 'BAT 連線設定檔的憑證指紋已變更。請使用新的主機名稱連線。',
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
    const state = await existingHost(page, locale, {...profileSource(true), url: 'wss://demo.example:9877/'});
    state.extraHosts = [hostRow('build', profileSource(true, 'PROFILE_DRIFT', 'build-box', 'Build box'), 'PROFILE_DRIFT'),
      hostRow('manual', {kind: 'manual'}), hostRow('copied', profileSource(false))];
    await page.goto('/dashboard/#/settings');
    const row = (name: string) => page.locator(`[data-setup-host-state][data-host="${name}"]`);
    await expect(row('demo').locator('[data-setup-host-source]')).toHaveText(text.moved);
    await expect(row('build').locator('[data-setup-host-source]')).toHaveText(text.changed);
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

  test('a changed certificate opens a new host import for that profile without accepting it', async ({page}) => {
    const state = await existingHost(page, locale, profileSource(true, 'PROFILE_DRIFT'));
    state.profiles![0].fingerprint = 'b'.repeat(64);
    state.profiles!.unshift({...state.profiles![0], id: 'other', name: 'Other'});
    state.extraHosts = [hostRow('copy', profileSource(false, 'PROFILE_DRIFT'))];
    await page.goto('/dashboard/#/settings');
    const entry = page.getByRole('button', {name: text.create, exact: true});
    await expect(entry).toHaveCount(1);
    await page.locator('[data-setup-host-state][data-host="demo"]').getByRole('button', {name: text.create}).click();
    const host = page.locator('[data-setup-field=host]');
    await expect(host).toBeFocused();
    await expect(host).toHaveValue('');
    await expect(page.locator('[data-setup-profile] select')).toHaveValue('profile-demo');
    await expect(page.locator('[data-setup-field=fingerprint]')).toHaveValue('b'.repeat(64));
    await expect(page.locator('[data-setup-follow] input')).not.toBeChecked();
    expect(state.staged).toEqual([]);
    expect(state.discoveries).toEqual([]);
    expect(state.previews).toEqual([]);
    await host.fill('another');
    await page.locator('[data-setup-discover]').click();
    await page.locator('[data-setup-host]').getByRole('button', {name: text.review, exact: true}).click();
    await expect(page.locator('[data-setup-review]')).toBeVisible();
    expect(state.discoveries[0].body.import_profile_id).toBe('profile-demo');
    expect(state.previews[0].body).toMatchObject({action: 'setup.host', target: {host: 'another'},
      params: {import_profile_id: 'profile-demo'}});
    expect(state.posts).toEqual([]);
  });

  test('a listed profile without a token still opens a fresh form without old credentials or access', async ({page}) => {
    const state = await existingHost(page, locale, profileSource(true, 'PROFILE_DRIFT'));
    state.profiles![0].token_available = false;
    await openHostForm(page, state);
    await page.locator('[data-setup-field=bat_secret]').fill('synthetic-bat-secret');
    const access = page.locator('[data-setup-host] details').filter({has: page.locator('[data-setup-field=ssh_alias]')});
    await access.locator('summary').click();
    await access.locator('input[type=checkbox]').first().check();
    await access.locator('[data-setup-field=ssh_alias]').fill('previous');
    const entry = page.getByRole('button', {name: text.create, exact: true});
    await expect(entry).toHaveCount(1);
    await entry.click();
    await expect(page.locator('[data-setup-profile] select')).toHaveValue('profile-demo');
    for (const field of ['host', 'bat_secret', 'ssh_alias']) await expect(page.locator(`[data-setup-field=${field}]`)).toHaveValue('');
    await expect(access.locator('input[type=checkbox]').first()).not.toBeChecked();
    expect([...state.posts, ...state.staged, ...state.discoveries, ...state.previews]).toEqual([]);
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

  test('one URL edit restores the saved follow choice before review', async ({page}) => {
    const state = await existingHost(page, locale, profileSource(true));
    await openHostForm(page, state);
    const follow = page.locator('[data-setup-follow] input');
    await expect(follow).toBeChecked();
    await follow.uncheck();
    const url = page.locator('[data-setup-field=url]');
    await url.press('End');
    await url.press('Backspace');
    await expect(url).toHaveValue(state.configuredUrl.slice(0, -1));
    const checkedBeforeReview = await follow.isChecked();
    await page.locator('[data-setup-host]').getByRole('button', {name: text.review, exact: true}).click();
    await expect(page.locator('[data-setup-review]')).toBeVisible();
    expect(state.previews[0].body.params).not.toHaveProperty('follow_profile');
    expect(checkedBeforeReview).toBe(true);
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
    await expect(page.locator('[data-error-summary]')).toHaveText(text.refusal);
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
