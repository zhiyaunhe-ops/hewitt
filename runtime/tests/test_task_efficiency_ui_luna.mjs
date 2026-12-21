import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
require('../evaluation-ui.js');
const ui = globalThis.EfficiencyUI;

test('unavailable efficiency message is escaped and shows no fabricated metric rows', () => {
  const html = ui.render({available: false, date: '2026-11-16', message: '<img src=x onerror=alert(1)>'});
  assert.match(html, /&lt;img src=x onerror=alert\(1\)&gt;/);
  assert.doesNotMatch(html, /<img/);
  assert.doesNotMatch(html, /accepted_items|效率汇总/);
});

test('summary keeps missing rates and token coverage visibly unknown', () => {
  const html = ui.summary({accepted_items: 2, completed_items: 3, asserted_completions: 1,
    first_claim_accepted_items: 1, first_claim_acceptance_rate: null,
    needs_verification_items: 1,
    time: {lifetime_seconds: {total: null, p50: null, samples: 0},
           claimed_seconds: {total: null, p50: null, samples: 0},
           waiting_seconds: {total: 0, p50: 0, samples: 2}},
    tokens: {covered_items: 0, partial_items: 1, unknown_items: 1,
      input_tokens: null, output_tokens: null, observed_input_tokens: 15,
      observed_output_tokens: null, observed_cached_input_tokens: null,
      tokens_per_accepted_item: null}});
  assert.match(html, /无样本/);
  assert.match(html, /未知/);
  assert.match(html, /已记录小计：输入 15/);
  assert.doesNotMatch(html, /仅为已知下限/);
  assert.doesNotMatch(html, /已验收项总量：输入 0，输出 0/);
});

test('work-item rows label acceptance and usage sources while preserving null values', () => {
  const html = ui.items([{item_id: 'i1', task_id: 't1', task_title: 'Task', title: 'Work',
    project_tag: 'P', kind: 'analysis', state: 'completed', accepted: true,
    in_completion_cohort: true, time: {lifetime_seconds: 30, claimed_seconds: 10, waiting_seconds: 5},
    tokens: {coverage: 'partial', source: 'observed_records', input_tokens: null,
      output_tokens: null, observed_input_tokens: 15, observed_output_tokens: null},
    evidence: [{source: 'events', seq: 2, at: 0}]}]);
  assert.match(html, /已独立验收/);
  assert.match(html, /部分已观测记录/);
  assert.match(html, /未知/);
  assert.doesNotMatch(html, /完整输入 0/);
});

test('duration and coverage helpers retain missing versus known zero', () => {
  assert.equal(ui.duration(null), '未知');
  assert.equal(ui.duration(0), '0秒');
  assert.equal(ui.coverageLabel('unavailable'), '无可用记录');
});
