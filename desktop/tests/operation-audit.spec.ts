import {test, expect} from '@playwright/test';
import {conversationFixture, mountConversation} from './conversation-fixture.ts';
import {STRINGS} from '../src/i18n.js';
import {operationAuditWarnings} from '../src/operation-audit.js';

const id = 'op_' + '8'.repeat(32);
for (const locale of ['en', 'zh-TW']) for (const native of [false, true]) {
  test(`operation audit warning ${locale} ${native ? 'IPC' : 'HTTP'}`, async ({browser}) => {
    const context = await browser.newContext({locale: locale === 'en' ? 'en-US' : locale});
    const page = await context.newPage(), fixture = conversationFixture(), writes: any[] = [];
    let status = 'succeeded';
    const external_refs = {audit_results: Object.fromEntries(['accepted', 'error', 'unknown']
      .map((outcome, i) => [String(i).repeat(64), {state: 'failed', code: 'AUDIT_RESULT_WRITE_FAILED',
        phase: 'result', failure_stage: 'open', effect_outcome: outcome}]))};
    try {
      await mountConversation(page, native, async input => {
        if (input.method === 'POST') writes.push(input);
        if (input.method === 'GET' && input.path === `/operations/${id}`) return {status: 200, data: {operation: {
          operation_id: id, action: 'session.send', status, error_code: null, status_reason: null,
          actor: 'reader', entry: 'http', created_at: 1793664000, idempotency_key: 'original-request',
          target: {host: 'demo', session_id: 'session-a'}, external_refs, result: null, steps: [],
        }}};
        return fixture.dispatch(input);
      });
      for (status of ['succeeded', 'failed', 'uncertain', 'needs_attention', 'cancelled', 'running']) {
        await page.goto(`/dashboard/#/op/${id}`);
        const notice = page.locator('[data-operation-audit]');
        await expect(notice).toBeVisible();
        for (const warning of operationAuditWarnings({external_refs}))
          await expect(notice.locator(`[data-audit-outcome="${warning.outcome}"]`))
            .toHaveText(STRINGS[locale]['audit_result_' + warning.outcome]);
        await expect(notice).toContainText(STRINGS[locale].audit_result_repair);
        await expect(notice.locator('button')).toHaveCount(0);
      }
      expect(writes).toEqual([]);
    } finally { await context.close(); }
  });
}

for (const locale of ['en', 'zh-TW']) {
  test(`failed operation shows completed effects in ${locale}`, async ({browser}) => {
    const context = await browser.newContext({locale: locale === 'en' ? 'en-US' : locale});
    const page = await context.newPage(), fixture = conversationFixture(), writes: any[] = [];
    try {
      await mountConversation(page, false, async input => {
        if (input.method === 'POST') writes.push(input);
        if (input.method === 'GET' && input.path === `/operations/${id}`) return {status: 200, data: {operation: {
          operation_id: id, action: 'session.start', status: 'failed', error_code: 'CONFINEMENT_MISMATCH',
          status_reason: 'permission_options_changed',
          actor: 'reader', entry: 'http', created_at: 1793664000, idempotency_key: 'original-request',
          target: {host: 'demo'}, external_refs: {}, result: null, steps: [],
          completed_effects: [{step: 'worktree.create', effects: ['worktree:create']}],
        }}};
        return fixture.dispatch(input);
      });
      await page.goto(`/dashboard/#/op/${id}`);
      await expect(page.locator('.op-status .chip')).toHaveText(STRINGS[locale].error_code_CONFINEMENT_MISMATCH);
      await expect(page.locator('dl.kv').getByText(STRINGS[locale].reason, {exact: true}).locator('+ dd'))
        .toHaveText('permission_options_changed');
      await expect(page.locator('[data-completed-effects]')).toHaveText(locale === 'en'
        ? 'Starting again may repeat the confirmed actions in worktree.create (worktree:create). A host write is listed only after explicit acceptance or a valid reply accepted by a successful step. The list may be incomplete. A missing name proves nothing. Resends, retries and cleanup never use this list.'
        : '重新執行可能會重複步驟 worktree.create (worktree:create) 中已確認的動作。主機寫入須獲明確確認，或由成功的步驟接受有效回覆，才會列出。清單可能不完整，缺少名稱無法證明動作未發生。重送、重試與清理都不使用這份清單。');
      expect(writes).toEqual([]);
    } finally { await context.close(); }
  });
}
