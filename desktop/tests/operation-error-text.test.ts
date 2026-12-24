import assert from 'node:assert/strict';
import {test} from 'node:test';
import {readFileSync} from 'node:fs';
import {parse} from 'acorn';
import {runInNewContext} from 'node:vm';
import * as labels from '../src/global-labels.js';
import {joinLabel} from '../src/label-text.js';
import {STRINGS, setLocale, t} from '../src/i18n.js';

// Run the real view code that shows a recorded operation's error code, with only its
// layout dependencies stubbed. Extract by AST so the tests do not copy the views.
const sources: Record<string, any> = {};
function program(file: string) {
  if (!sources[file]) {
    const text = readFileSync(new URL(`../src/${file}.js`, import.meta.url), 'utf8');
    sources[file] = {text, ast: parse(text, {ecmaVersion: 'latest', sourceType: 'module'})};
  }
  return sources[file];
}
function find(file: string, match: (node: any, text: string) => boolean) {
  const {text, ast} = program(file);
  const found: any[] = [];
  (function walk(node: any) {
    if (!node || typeof node !== 'object') return;
    if (typeof node.type === 'string' && match(node, text)) found.push(node);
    for (const value of Object.values(node)) if (Array.isArray(value)) value.forEach(walk); else walk(value);
  })(ast);
  assert.equal(found.length, 1, `${file}: one match`);
  return text.slice(found[0].start, found[0].end);
}
const named = (file: string, name: string) => find(file, node => node.type === 'FunctionDeclaration' && node.id?.name === name);

const h = (tag: string, _attrs: any, ...children: any[]) => ({tag, children});
const flat = (value: any): any[] => Array.isArray(value) ? value.flatMap(flat) : value == null || value === false ? [] : [value];
const text = (node: any): string => flat(node).map(item => typeof item === 'object' ? text(item.children) : String(item)).join('');
function codeRow(nodes: any) {
  const rows: any[] = [];
  (function walk(value: any) {
    for (const item of flat(value)) if (typeof item === 'object') {
      if (item.tag === 'dd' && flat(item.children).some((child: any) => child?.tag === 'code')
        && flat(item.children).length === 3) rows.push(item);
      walk(item.children);
    }
  })(nodes);
  assert.equal(rows.length, 1, 'one error code row');
  return {text: text(rows[0]), code: text(flat(rows[0].children).find((child: any) => child?.tag === 'code'))};
}

const context = () => ({...labels, h, t, joinLabel, statusPill: () => null, completedEffectsNotice: () => null,
  disclosure: ({body}: any) => body, facts: () => null, timeStamp: () => '', operationTargetText: () => '',
  operationStatusKey: () => 'blocked', operationStatusLabel: (value: string) => value, operationMeta: () => ''});
const views = {
  // The operations list inspector.
  list: (op: any) => codeRow(runInNewContext(`(${named('operation-list', 'body')})`, context())(op)),
  // An operation row in Attention.
  attention: (op: any) => {
    let details: any;
    const opRow = runInNewContext(`(${named('app', 'opRow')})`, {...context(), inboxRow: (row: any) => row});
    opRow(op, (_key: string, _title: string, body: any) => {details = body;}).onOpen();
    return codeRow(details);
  },
  // The operation page status line.
  chip: (op: any) => runInNewContext(`(op => ${find('app', (node, source) => node.type === 'ConditionalExpression'
    && node.consequent?.callee?.name === 'chip' && source.slice(node.start, node.end).includes('reason_unavailable'))})`,
  {...context(), chip: (value: string, tone: string) => ({chip: value, tone})})(op),
};
const operation = (error_code: any) => ({operation_id: 'op_' + '8'.repeat(32), action: 'session.start', status: 'failed',
  error_code, target: {host: 'demo'}, steps: []});

for (const locale of ['en', 'zh-TW'] as const) {
  const copy = STRINGS[locale] as Record<string, string>;
  const unavailable = copy.ui_reason_unavailable;
  test(`${locale}: a recorded refusal code reads as its sentence and other codes keep the reason label`, () => {
    setLocale(locale);
    assert.equal(labels.operationErrorText('CONFINEMENT_MISMATCH'), copy.error_code_CONFINEMENT_MISMATCH);
    assert.equal(labels.operationErrorText('PERMISSIONS_HOST_POLICY'), copy.error_code_PERMISSIONS_HOST_POLICY);
    for (const code of ['FUTURE_REFUSAL_CODE', 'stale', 'binding_changed', 'toString', '__proto__', '', '  ', 'null', null, undefined, 5])
      assert.equal(labels.operationErrorText(code), labels.reasonText(code), String(code));
    assert.equal(labels.operationErrorText('FUTURE_REFUSAL_CODE'), unavailable);
  });
  for (const view of ['list', 'attention'] as const) test(`${locale}: ${view} details explain a recorded refusal and keep the code`, () => {
    setLocale(locale);
    assert.deepEqual(views[view](operation('CONFINEMENT_MISMATCH')),
      {text: `${copy.error_code_CONFINEMENT_MISMATCH} CONFINEMENT_MISMATCH`, code: 'CONFINEMENT_MISMATCH'});
    assert.deepEqual(views[view](operation('FUTURE_REFUSAL_CODE')),
      {text: `${unavailable} FUTURE_REFUSAL_CODE`, code: 'FUTURE_REFUSAL_CODE'});
    assert.deepEqual(views[view](operation('stale')), {text: `${copy.ui_reason_stale} stale`, code: 'stale'});
  });
  test(`${locale}: the operation status chip follows the same rule`, () => {
    setLocale(locale);
    assert.deepEqual(views.chip(operation('CONFINEMENT_MISMATCH')), {chip: copy.error_code_CONFINEMENT_MISMATCH, tone: 'bad'});
    assert.deepEqual(views.chip(operation('FUTURE_REFUSAL_CODE')), {chip: unavailable, tone: 'bad'});
    assert.deepEqual(views.chip(operation('  ')), {chip: copy.reason_unavailable, tone: 'bad'});
    assert.equal(views.chip(operation(null)), null);
  });
}
