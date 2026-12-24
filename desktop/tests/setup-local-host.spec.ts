import {test, expect, type Page} from '@playwright/test';
import {applySetupReview, managedSetupFixture, openSetupAdvanced, reviewSetupConnection} from './managed-setup-fixture.ts';

const local = {code: '', url: 'wss://127.0.0.1:9876', fingerprint: 'ABCDEF01'.repeat(8), hosts: []};
const field = (page: Page, name: string) => page.locator(`[data-setup-field="${name}"]`);
const draft = (page: Page) => page.evaluate(() => JSON.parse(localStorage.getItem(
  Object.keys(localStorage).find(key => key.startsWith('batc.managed.setup.'))!)!));

async function fixture(page: Page, locale: string, profiles = false) {
  const state = await managedSetupFixture(page, false, locale);
  state.localVersion = 1;
  state.localHost = {...local};
  state.hasProfiles = profiles;
  return state;
}

async function privateFields(page: Page) {
  const exposed = await page.evaluate(() => {
    const documentCopy = document.documentElement.cloneNode(true) as HTMLElement;
    documentCopy.querySelector('[data-setup-review]')?.remove();
    return documentCopy.outerHTML + JSON.stringify({...localStorage, ...sessionStorage}) +
      [...document.querySelectorAll('input')].map(node => node.value).join(' ');
  });
  for (const text of [local.fingerprint, local.url, 'local-host.token', 'synthetic-paste-secret'])
    expect(exposed.includes(text)).toBe(false);
}

for (const locale of ['en', 'zh-TW']) test.describe(`${locale} shared connection`, () => {
  const name = locale === 'en' ? 'This computer' : '這台電腦';
  const review = locale === 'en' ? 'Source: Better Agent Terminal on this computer (connection shared by the application)'
    : '來源：這台電腦上的 Better Agent Terminal（由應用程式分享的連線）';
  test('the host row and details show the shared port only while the certificate matches', async ({page}) => {
    const state = await fixture(page, locale);
    state.saved = true;
    state.followVersion = 1;
    state.configuredUrl = 'wss://127.0.0.1:9875/';
    state.localHost.hosts = ['demo'];
    const url = local.url + '/';
    state.configuredSource = {kind: 'manual', url};
    await page.goto('/dashboard/#/settings');
    const source = page.locator('[data-setup-host-state][data-host=demo] [data-setup-host-source]');
    const details = page.locator('[data-setup-details]');
    await expect(source).toHaveText(locale === 'en'
      ? `Connects to BAT on this computer at ${url}.` : `透過 ${url} 連線到這台電腦上的 BAT。`);
    await expect(details).toContainText(url);
    await expect(details).not.toContainText(state.configuredUrl);
    state.localHost.fingerprint = 'B'.repeat(64);
    state.configuredSource = {kind: 'manual'};
    await page.reload();
    await expect(details).toContainText(state.configuredUrl);
    await expect(details).not.toContainText(url);
    await expect(source).toHaveCount(0);
  });

  test('one readable source goes straight to discovery, review and apply', async ({page}) => {
    const state = await fixture(page, locale);
    state.profiles = [{id: 'unavailable', name: 'Other', token_available: false}];
    await page.goto('/dashboard/');
    await reviewSetupConnection(page, locale);
    await expect(page.locator('[data-setup-simple] select')).toBeHidden();
    await expect(page.locator('[data-setup-copy]')).toBeHidden();
    expect(state.discoveries.map(input => input.body)).toEqual([{revision: state.revision, import_local_host: true}]);
    await expect(page.locator('[data-setup-review]')).toContainText(review);
    const request = state.previews[0].body;
    expect(request.target).toEqual({host: 'local'});
    expect(request.params).toEqual({import_local_host: true, profile_id: 'default', source_digest: 'd'.repeat(64),
      writes: false, orchestrate: false, shared_clone_worktrees: false, managed_roots: []});
    expect(state.posts).toHaveLength(0);
    expect((await draft(page)).import_local_host).toBe(true);
    await privateFields(page);
    await applySetupReview(page);
    await expect(page.locator('[data-setup-sessions]')).toBeVisible();
    expect(state.posts.map(input => input.body.params)).toEqual([request.params]);
    expect(state.staged).toHaveLength(0);
    expect((await draft(page)).intent.request.params).toEqual(request.params);
    await privateFields(page);
  });

  test('local comes first but a person chooses between sources', async ({page}) => {
    const state = await fixture(page, locale, true);
    await page.goto('/dashboard/');
    const choice = page.locator('[data-setup-simple] select');
    await expect(choice).toBeVisible();
    await expect(choice.locator('option').nth(1)).toHaveText(name);
    await expect(choice).toHaveValue('');
    await page.locator('.setup-automatic').click();
    await expect(choice).toBeFocused();
    expect(state.discoveries).toHaveLength(0);
    await choice.selectOption({label: name});
    await page.reload();
    await expect(choice.locator('option:checked')).toHaveText(name);
    await reviewSetupConnection(page, locale);
    await expect(page.locator('[data-setup-review]')).toContainText(review);
    await choice.selectOption('profile-demo');
    await reviewSetupConnection(page, locale);
    expect(state.discoveries[1].body).toEqual({revision: state.revision, import_profile_id: 'profile-demo'});
    expect((await draft(page)).import_local_host).toBeUndefined();
  });

  test('the host form clears manual credentials and supports an existing host name', async ({page}) => {
    const state = await fixture(page, locale);
    state.saved = true;
    await page.goto('/dashboard/#/settings');
    await openSetupAdvanced(page);
    await page.locator('[data-setup-connect] > summary').click();
    await page.locator('[data-setup-manual] > summary').click();
    await field(page, 'host').fill('demo');
    await field(page, 'url').fill('wss://demo.example:9876');
    await field(page, 'fingerprint').fill('A'.repeat(64));
    await field(page, 'bat_secret').fill('synthetic-paste-secret');
    const profile = page.locator('[data-setup-profile] select');
    await expect(profile).toBeVisible();
    await profile.selectOption({label: name});
    for (const key of ['url', 'fingerprint', 'bat_secret', 'connection_url']) {
      await expect(field(page, key)).toHaveValue('');
      await expect(field(page, key)).toBeDisabled();
    }
    await reviewSetupConnection(page, locale);
    await expect(page.locator('[data-setup-review]')).toContainText(review);
    expect(state.staged).toHaveLength(0);
    await privateFields(page);
    await profile.selectOption('');
    await expect(field(page, 'url')).toBeEnabled();
    await expect(page.locator('[data-setup-review]')).toBeHidden();
  });

  for (const code of ['LOCAL_HOST_INVALID', 'LOCAL_HOST_TOKEN_UNREADABLE', 'LOCAL_HOST_UNAVAILABLE']) {
    test(`${code} without a host offers the correct fallback`, async ({page}) => {
      const state = await fixture(page, locale);
      state.localHost.code = code;
      await page.goto('/dashboard/');
      await page.locator('.setup-automatic').click();
      await expect(page.locator('[data-setup-copy]')).toBeVisible();
      const notice = page.locator('[data-setup-local-notice]');
      if (code === 'LOCAL_HOST_UNAVAILABLE') await expect(notice).toHaveCount(0);
      else {
        await expect(notice).toHaveClass('muted');
        await expect(notice).toContainText(code);
        await expect(notice).toContainText(locale === 'en' ? 'paste the Connection URL' : '貼上連線網址');
      }
      await privateFields(page);
    });
    test(`${code} with hosts names them once and explains how to share again`, async ({page}) => {
      const state = await fixture(page, locale);
      state.saved = true;
      state.localHost = {...local, code, hosts: ['demo', 'local-2']};
      await page.goto('/dashboard/#/settings');
      const notice = page.locator('[data-setup-local-notice]');
      await expect(notice).toHaveCount(1);
      await expect(notice).toContainText('demo, local-2');
      await expect(notice).toContainText(locale === 'en' ? 'Dashboard dialog' : 'Dashboard 對話框');
      await expect(notice).toContainText(locale === 'en' ? 'no longer shares' : '已停止分享');
    });
  }

  for (const mode of ['older', 'configured']) test(`${mode} keeps the existing connection choices`, async ({page}) => {
    const state = await fixture(page, locale);
    if (mode === 'older') state.localVersion = null;
    else state.localHost.hosts = ['demo'];
    await page.goto('/dashboard/');
    await page.locator('.setup-automatic').click();
    await expect(page.locator('[data-setup-copy]')).toBeVisible();
    await expect(page.locator('[data-setup-local-notice]')).toHaveCount(0);
    await expect(page.locator('[data-setup-profile] option', {hasText: name})).toHaveCount(0);
    expect(state.discoveries).toEqual([]);
  });
});
