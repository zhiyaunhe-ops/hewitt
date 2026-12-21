import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const ui = readFileSync(new URL('../hud-ui.js', import.meta.url), 'utf8');
const functions = ['businessState', 'businessLabel', 'presentationText', 'harnessBadge', 'renderHarnessStrip', 'renderKpis', 'renderRunning'].map(name => {
  const source = ui.match(new RegExp(`^  function ${name}\\([^]*?^  }`, 'm'))?.[0];
  assert.ok(source, `${name} should be present`);
  return source;
});
const elements = new Map();
const element = id => {
  if (!elements.has(id)) elements.set(id, {innerHTML: '', textContent: ''});
  return elements.get(id);
};
const ctx = vm.createContext({
  $: element, state: {harnessFilter: ''},
  esc: value => String(value ?? '').replace(/[&<>"']/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c])),
  fmtDuration: value => String(value),
});
vm.runInContext(functions.join('\n'), ctx);

ctx.renderHarnessStrip([
  {id: 'codex', label: 'Codex', active_count: 0, review_count: 13, active_count_kind: 'execution'},
  {id: 'yoncode', label: 'YonCode', active_count: 3, active_count_kind: 'execution'},
  {id: 'dsh', label: 'DSH 调度器', active_count: 3, active_count_kind: 'managed_execution', scheduler_status: 'unconfirmed'},
]);
const strip = element('harness-strip').innerHTML;
assert.match(strip, /执行中 0 · 待 Agent 核对 13/);
assert.match(strip, /执行中 3/);
assert.match(strip, /调度器待确认 · 托管执行 3/);
assert.doesNotMatch(strip, /执行中 13/);
assert.doesNotMatch(ctx.harnessBadge({id: 'codex', active_count: 13}), /执行中 13/);
assert.equal(ctx.harnessBadge({id: 'codex', active_count: 13}), '状态待刷新');

ctx.renderKpis({running: 5, executing: 3, unconfirmed_running: 2, unknown_provider_running: 1, needs_verification: 13});
assert.match(element('kpi-row').innerHTML, /执行待确认 2 · 来源待确认 1/);
assert.doesNotMatch(element('kpi-row').innerHTML, /YonCode 活跃接单/);
ctx.renderRunning([{id: 'unknown', harness: 'unknown', execution_status: 'unconfirmed', title: 'pending evidence'}], {});
assert.equal(element('running-count').textContent, '0 · 待确认 1');
assert.match(element('running-list').innerHTML, /来源待确认 · 执行待确认/);
ctx.renderRunning([], {});
assert.doesNotMatch(element('running-list').innerHTML, /YonCode/);
console.log('HUD execution, review, dispatcher and unknown-source labels passed');
