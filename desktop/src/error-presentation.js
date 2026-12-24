import {clientActionCode, clientActionReason, clientActionMessageKey} from './central-service-status.js';
import {joinLabel} from './label-text.js';

// Only client-created messages may become a summary without a known error code.
// Server diagnostics and programming errors remain behind Details.
export class ApiError extends Error {
  constructor(status, code, message, {localized = false} = {}) {
    super(message || code); this.status = status; this.code = code; this.localized = localized;
  }
}
export const clientActionError = (reason, t, status = 0) => new ApiError(status, clientActionCode(reason),
  t(clientActionMessageKey(reason)), {localized: true});

const SESSION_ERROR_LINES = {SESSION_BUSY: 'session_err_busy', PENDING_CHANGED: 'session_err_changed', NOT_FOUND: 'session_err_gone',
  PAYLOAD_TOO_LARGE: 'session_err_too_large', INTERNAL: 'session_err_server', FORBIDDEN: 'session_err_forbidden'};
export function sessionErrorLine(error, t) {
  const code = typeof error?.code === 'string' ? error.code : '';
  const clientReason = clientActionReason(code);
  if (clientReason) return t(clientActionMessageKey(clientReason));
  if (Object.hasOwn(SESSION_ERROR_LINES, code)) return t(SESSION_ERROR_LINES[code]);
  if (error?.status === 403) return t('session_err_forbidden');
  if (error?.status === 404 || error?.status === 410) return t('session_err_gone');
  if (error?.status === 413) return t('session_err_too_large');
  if (error?.status >= 500) return t('session_err_server');
  if (error?.status === 0 && error?.code === 'CENTRAL_OFFLINE') return t('offline_actions_paused');
  return t('session_err_unknown');
}
export function errorPresentation(error, t, {summary, fallback} = {}) {
  const code = error?.code || '';
  const message = error?.message || String(error);
  const key = `error_code_${code}`;
  const known = code && t(key) !== key;
  const client = error?.localized === true || (!code && error?.constructor === Error);
  const text = summary ?? (known ? t(key) : client ? message : t(fallback || 'error_generic'));
  const warning = completedEffectsText(error?.operation, t);
  return {summary: warning ? `${text} ${warning}` : text, code: code === text ? '' : code, message: message === text ? '' : message};
}

export function completedEffectsText(operation, t) {
  if (operation?.status !== 'failed' || !Array.isArray(operation.completed_effects)) return '';
  const steps = operation.completed_effects
    .filter(item => item?.step && Array.isArray(item.effects) && item.effects.length)
    .map(item => `${item.step} (${item.effects.join(', ')})`);
  return steps.length ? t('operation_completed_effects', {steps: steps.join(', ')}) : '';
}

export function completedEffectsNotice(operation, {h, t}) {
  const text = completedEffectsText(operation, t);
  return text ? h('span', {class: 'note warn', 'data-completed-effects': ''}, text) : null;
}

// A start can also be refused after admission, on the original operation.
const startErrors = new Set(['AGENT_NOT_OFFERED', 'AGENT_NOT_INSTALLED', 'AGENT_TURN_IDS_NOT_OFFERED', 'CLAUDE_TURN_IDS_NOT_OFFERED', 'START_SESSION_MISMATCH', 'CONFINEMENT_UNSUPPORTED',
  'CONFINEMENT_MISMATCH', 'CONFINEMENT_START_UNSETTLED', 'CONFINEMENT_RAISE_REFUSED', 'HOST_ACCOUNT_UNVERIFIED', 'START_NOT_SENT']);
export function startRefusal(operation, t) {
  const code = operation?.error_code ?? operation?.error?.code;
  return startErrors.has(code) ? t('error_code_' + code) : '';
}

export function startDialogReason(operation, t) {
  return joinLabel([startRefusal(operation, t), operation?.status_reason]);
}
