import {test} from 'node:test';
import assert from 'node:assert/strict';
import {ApiError, completedEffectsText, errorPresentation, startRefusal} from '../src/error-presentation.js';

for (const locale of ['en', 'zh-TW']) {
  const descriptor = Object.getOwnPropertyDescriptor(navigator, 'language');
  Object.defineProperty(navigator, 'language', {value: locale, configurable: true});
  const {t} = await import(`../src/i18n.js?error-locale=${locale}`);
  if (descriptor) Object.defineProperty(navigator, 'language', descriptor);
  else delete (navigator as any).language;
  const effects = [{step: 'send', effects: ['future:effect']}];
  test(`${locale}: only failures with completed effects have a repeat warning`, () => {
    for (const status of ['succeeded', 'uncertain', 'needs_attention', 'cancelled', 'running'])
      assert.equal(completedEffectsText({status, completed_effects: effects}, t), '');
    for (const completed_effects of [undefined, [], [{}], [{step: 'send', effects: []}]])
      assert.equal(completedEffectsText({status: 'failed', completed_effects}, t), '');
  });
  test(`${locale}: preserve an unfamiliar effect name`, () => {
    assert.equal(completedEffectsText({status: 'failed', completed_effects: effects}, t), locale === 'en'
      ? 'Starting again may repeat the confirmed actions in send (future:effect). A host write is listed only after explicit acceptance or a valid reply accepted by a successful step. The list may be incomplete. A missing name proves nothing. Resends, retries and cleanup never use this list.'
      : '重新執行可能會重複步驟 send (future:effect) 中已確認的動作。主機寫入須獲明確確認，或由成功的步驟接受有效回覆，才會列出。清單可能不完整，缺少名稱無法證明動作未發生。重送、重試與清理都不使用這份清單。');
  });
  test(`${locale}: an API error retains its diagnosis and the operation warning`, () => {
    const error = Object.assign(new ApiError(409, 'REFUSED', 'detail'), {
      operation: {status: 'failed', completed_effects: effects},
    });
    const summary = t('error_generic');
    const warning = completedEffectsText(error.operation, t);
    assert.deepEqual(errorPresentation(error, t, {summary}), {summary: `${summary} ${warning}`, code: 'REFUSED', message: 'detail'});
  });
  test(`${locale}: name every step and effect in order`, () => {
    const completed_effects = [{step: 'prepare', effects: ['git:worktree-add', 'reconciled']}, ...effects];
    const steps = 'prepare (git:worktree-add, reconciled), send (future:effect)';
    assert.equal(completedEffectsText({status: 'failed', completed_effects}, t), locale === 'en'
      ? `Starting again may repeat the confirmed actions in ${steps}. A host write is listed only after explicit acceptance or a valid reply accepted by a successful step. The list may be incomplete. A missing name proves nothing. Resends, retries and cleanup never use this list.`
      : `重新執行可能會重複步驟 ${steps} 中已確認的動作。主機寫入須獲明確確認，或由成功的步驟接受有效回覆，才會列出。清單可能不完整，缺少名稱無法證明動作未發生。重送、重試與清理都不使用這份清單。`);
  });
  test(`${locale}: plain localized client Error retains its sentence without Details`, () => {
    const message = t('attachment_unsupported_image');
    assert.deepEqual(errorPresentation(new Error(message), t), {summary: message, code: '', message: ''});
  });
  test(`${locale}: known code prefers its sentence with diagnostic code`, () => {
    assert.deepEqual(errorPresentation(new ApiError(404, 'NOT_FOUND', 'Fixture server diagnostic'), t), {
      summary: t('error_code_NOT_FOUND'), code: 'NOT_FOUND', message: 'Fixture server diagnostic'});
  });
  test(`${locale}: unknown server code remains generic even when its message resembles client text`, () => {
    assert.deepEqual(errorPresentation(new ApiError(422, 'UNKNOWN_FIXTURE_CODE', t('offline_actions_paused')), t), {
      summary: t('error_generic'), code: 'UNKNOWN_FIXTURE_CODE', message: t('offline_actions_paused')});
  });
  test(`${locale}: programming TypeError stays generic, rather than network`, () => {
    assert.deepEqual(errorPresentation(new TypeError('Fixture programming failure'), t), {
      summary: t('error_generic'), code: '', message: 'Fixture programming failure'});
  });
  for (const code of ['NETWORK_ERROR', 'TIMEOUT']) test(`${locale}: ${code} uses its explicit transport code`, () => {
    assert.deepEqual(errorPresentation(new ApiError(0, code, 'Fixture transport diagnostic'), t), {
      summary: t(`error_code_${code}`), code, message: 'Fixture transport diagnostic'});
  });
  test(`${locale}: caller summary wins over known code and client sentence`, () => {
    const summary = t('setup_refused');
    assert.deepEqual(errorPresentation(new ApiError(422, 'INVALID_TARGET', t('setup_required'), {localized: true}), t, {summary}), {
      summary, code: 'INVALID_TARGET', message: t('setup_required')});
  });
  test(`${locale}: explicit client localization supports unknown API codes without guessing server messages`, () => {
    const message = t('parent_archived');
    assert.deepEqual(errorPresentation(new ApiError(409, 'ITEM_ARCHIVED', message, {localized: true}), t), {
      summary: message, code: 'ITEM_ARCHIVED', message: ''});
    assert.equal(errorPresentation(new ApiError(0, 'CENTRAL_OFFLINE', t('offline_actions_paused'), {localized: true}), t).summary,
      t('error_code_CENTRAL_OFFLINE'));
    assert.equal(errorPresentation(new ApiError(401, 'UNAUTHORIZED', t('need_token'), {localized: true}), t).summary,
      t('error_code_UNAUTHORIZED'));
  });
  test(`${locale}: session refusals explain the outcome and keep the service diagnosis`, () => {
    const expected: Record<string, RegExp> = locale === 'en'
      ? {HOST_ACCOUNT_UNVERIFIED: /could not verify the host account.*No start request was sent/, PERMISSIONS_HOST_POLICY: /does not allow the Allow all mode/}
      : {HOST_ACCOUNT_UNVERIFIED: /無法驗證.*主機帳號.*未送出啟動要求/, PERMISSIONS_HOST_POLICY: /不允許「全部允許」模式/};
    for (const [code, pattern] of Object.entries(expected)) {
      const presentation = errorPresentation(new ApiError(403, code, 'Fixture service message'), t);
      assert.match(presentation.summary, pattern);
      assert.deepEqual({code: presentation.code, message: presentation.message}, {code, message: 'Fixture service message'});
    }
    assert.match(startRefusal({status: 'failed', error_code: 'HOST_ACCOUNT_UNVERIFIED'}, t), expected.HOST_ACCOUNT_UNVERIFIED);
  });
  test(`${locale}: duplicate summary diagnostics are omitted`, () => {
    const summary = t('error_code_NOT_FOUND');
    assert.deepEqual(errorPresentation(new ApiError(404, 'NOT_FOUND', summary), t), {summary, code: 'NOT_FOUND', message: ''});
    assert.deepEqual(errorPresentation(new Error(summary), t, {summary}), {summary, code: '', message: ''});
  });
}
