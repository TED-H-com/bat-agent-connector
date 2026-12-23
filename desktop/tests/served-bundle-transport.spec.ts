import {test, expect, type Page} from '@playwright/test';
import {readFile} from 'node:fs/promises';

// A program that hosts the Dashboard in a Tauri webview defines these globals in
// every page. A bundle that a central served keeps its browser transport anyway.
const placeholder = '__BATC_FRONTEND_DIGEST_PLACEHOLDER______________________________';
const caps = {actor: 'observer', scopes: ['observe'], api_version: 1, contract_version: '2026-10-08',
  hosts: [], features: {}, actions: []};
const csrf = 'c'.repeat(43);

async function hostedPage(page: Page, stamped: boolean) {
  await page.addInitScript(() => {
    const calls: string[] = [];
    Object.defineProperty(window, '__hostCalls', {value: calls});
    Object.defineProperty(window, 'isTauri', {value: true, writable: false, configurable: false});
    Object.defineProperty(window, '__TAURI_INTERNALS__', {value: {invoke: async (command: string) => {
      calls.push(command);
      throw new Error('Host program has no such command');
    }}, writable: false, configurable: false});
  });
  if (stamped) await page.route('**/dashboard/app.js', async route => {
    const source = await readFile(new URL('../../src/bat_agent_connector/dashboard/app.js', import.meta.url), 'utf8');
    expect(source.split(placeholder).length).toBe(2);
    await route.fulfill({body: source.replace(placeholder, 'a'.repeat(64)), contentType: 'text/javascript'});
  });
  const reads = {session: 0, capabilities: 0, withoutCsrf: 0};
  await page.route('**/api/v1/**', async route => {
    const request = route.request(), path = new URL(request.url()).pathname.slice('/api/v1'.length);
    if (path === '/browser-session' && request.method() === 'GET') {
      reads.session++;
      await route.fulfill({json: {csrf, expires_at: '2099-01-01T00:00:00Z', actor: caps.actor,
        server_id: 'fixture-server', principal_id: 'fixture-principal'}});
      return;
    }
    if (request.headers()['x-batc-csrf'] !== csrf) reads.withoutCsrf++;
    if (path === '/capabilities' || path === '/bootstrap') reads.capabilities++;
    const after = Number(new URL(request.url()).searchParams.get('after') || 0);
    await route.fulfill({json: path === '/capabilities' ? caps
      : path === '/bootstrap' ? {capabilities: caps, sync: {version: 1, server_id: 'fixture-server',
        principal_id: 'fixture-principal', checkpoint: {cursor: 0, token: 'proof'}}}
      : path === '/events' ? {events: [], head_cursor: after, next_cursor: after, has_more: false,
        sync: {checkpoint: {cursor: after, token: 'proof'}}}
      : {sessions: [], hosts: [], work_items: [], operations: [], projects: []}});
  });
  return reads;
}

test('a served bundle signs in through the browser session under Tauri globals', async ({page}) => {
  const reads = await hostedPage(page, true);
  await page.goto('/dashboard/');
  await expect(page.locator('#live')).toHaveAttribute('data-connection', 'connected');
  await expect(page.locator('body')).toHaveClass(/has-workspace/);
  expect(reads.session).toBe(1);
  // Capabilities arrive through an authenticated capabilities or bootstrap read.
  expect(reads.capabilities).toBeGreaterThan(0);
  expect(reads.withoutCsrf).toBe(0);
  expect(await page.evaluate(() => (window as any).__hostCalls)).toEqual([]);
});

test('the unstamped bundle still takes the native path under Tauri globals', async ({page}) => {
  const reads = await hostedPage(page, false);
  await page.goto('/dashboard/');
  await expect.poll(() => page.evaluate(() => (window as any).__hostCalls[0] ?? null)).toBe('native_status');
  expect(reads.session).toBe(0);
});
