import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

// Exercise the shipped projections without installing a DOM or browser runner.
const source = readFileSync(new URL('../hud-insights.js', import.meta.url), 'utf8');
const mount = source.indexOf('  $("tool-reviews").innerHTML =');
assert.ok(mount > 0);
const elements = new Map();
const element = id => {
  if (!elements.has(id)) elements.set(id, {dataset: {}, innerHTML: '', querySelectorAll: () => []});
  return elements.get(id);
};
const requests = [];
const ctx = vm.createContext({
  document: {getElementById: element},
  AbortController, setTimeout, clearTimeout,
  fetch: (url, options) => new Promise(resolve => requests.push({url, options, resolve})),
});
vm.runInContext(source.slice(0, mount) + `
  globalThis.ui = {data, hkt, load, aggregate, renderUsage, dayEvent, prRow, toolDetail,
    select(date) { selected = date; }};
})();`, ctx);
const {ui} = ctx;
assert.equal(ui.hkt('2025-01-01T16:00:00Z'), '2025-01-02');
ui.select('2025-01-02');

const total = {input: 100, cached: 80, cache_input: 100, output: 10, samples: 1, folds: 3,
  cache_samples: 1, output_samples: 1};
const blank = Object.fromEntries(Object.keys(total).map(k => [k, 0]));
const lane = {state: 'ok', hours: [total, ...Array(23).fill(blank)], total,
  sessions: 1, last_ms: Date.parse('2025-01-01T16:10:00Z'), previous_tokens: 55, invalid: 0};
ui.data.usage = {state: 'ok', as_of: lane.last_ms / 1000, data: {yoncode: lane, dsh: {state: 'empty'}}};
ui.renderUsage();
const chart = element('token-usage').innerHTML;
assert.match(chart, /<b>110<\/b>/); // cached input is a subset
assert.match(chart, /80\.0%/);
assert.match(chart, /YonCode 较前一天/);
assert.match(chart, /DSH 无结算样本/);
assert.equal((chart.match(/data-hour=/g) || []).length, 24);
assert.equal(ui.aggregate('dsh').total, undefined);
ui.data.usage.data.dsh = {...lane, total: {...total, input: 150, cache_samples: 0, cache_input: 0, cached: 0}};
assert.equal(ui.aggregate('all').total.cache_input, 100);
assert.match(ui.aggregate('all').notice, /缺少计量/);

const change = {number: 7, title: '<img src=x>', baseRefName: 'main', state: 'MERGED',
  createdAt: '2025-01-01T16:00:00Z', mergedAt: '2025-01-03T09:00:00Z', updatedAt: '2025-01-03T09:00:00Z',
  ci: 'FAILURE'};
ui.data.prs = {state: 'ok', data: {owner: 'sample', projects: {billion: {repo: 'billion-context', items: [change]}}}};
ui.data.review = {state: 'ok', data: {billion: {finding: '<script>', source: 'Review', next: 'Verify', prs: [7]}}};
assert.equal(ui.dayEvent(change)[0], '创建');
const detail = ui.toolDetail('billion');
assert.match(detail, /已记录 Token<\/dt><dd>270<\/dd>/);
assert.match(detail, /缓存 \/ 输出样本<\/dt><dd>1 \/ 2<\/dd>/);
assert.doesNotMatch(detail, /<script>|<img /);
assert.match(detail, /CI 未通过/);
assert.match(detail, /已合并/);
assert.equal((detail.match(/billion-context\/pull\/7/g) || []).length, 1);

ui.data.hewitt = {state: 'ok', data: {lifetime: {samples: 1, p50: 746465.8}}};
assert.match(ui.toolDetail('hewitt'), /8 天 15 小时/);
assert.match(ui.toolDetail('hewitt'), /1 个计时样本/);
ui.data.hewitt.data.lifetime = {samples: 0, p50: null};
assert.match(ui.toolDetail('hewitt'), /验收周期中位数<\/dt><dd>—<\/dd>/);

// An old request may finish after a date switch, including after the new render.
const old = ui.load('report');
ui.select('2025-01-03');
const current = ui.load('report');
assert.equal(requests[0].options.signal.aborted, true);
const reply = date => ({ok: true, json: async () => ({ok: true, data: {
  state: 'ok', date, data: {available: false, latest: date},
}})});
requests[1].resolve(reply('2025-01-03'));
await current;
requests[0].resolve(reply('2025-01-02'));
await old;
assert.match(element('log-report').innerHTML, /2025-01-03/);
console.log('HUD day, settlement, PR evidence, escaping and stale reply checks passed');
