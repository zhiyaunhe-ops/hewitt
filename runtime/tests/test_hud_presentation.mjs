import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const source = readFileSync(new URL('../hud-ui.js', import.meta.url), 'utf8');
const html = readFileSync(new URL('../hud.html', import.meta.url), 'utf8');
const names = ['businessState', 'businessLabel', 'presentationText', 'humanDecisionHTML', 'renderKpis', 'renderInbox',
  'renderLanes', 'renderRunning', 'renderCoverage', 'openItemDrawer', 'fetchSnapshot',
  'disconnect', 'useScope', 'ensureFullSnapshot', 'applySnapshot', 'resetLanes', 'selectKpi',
  'renderOverview', 'renderAll', 'renderTailscalePill', 'setBackgroundInert', 'closeDrawer', 'closeTailscaleModal',
  'showPage', 'scrollToTop', 'navigate', 'judgmentHTML', 'editJudgment'];
const functions = names.map(name => {
  const match = source.match(new RegExp(`^  (?:async )?function ${name}\\([^]*?^  }`, 'm'));
  assert.ok(match, `${name} is exercised from the shipped source`);
  return match[0];
});
const elements = new Map();
const element = id => {
  if (!elements.has(id)) elements.set(id, {
    innerHTML: '', textContent: '', value: '', hidden: false, disabled: false,
    scrollIntoView() {}, focus() {}, setAttribute() {}, replaceChildren() {}, remove() {},
  });
  return elements.get(id);
};
const state = {scope: 'desk', page: 'inbox', snap: null, inboxFilter: 'all', harnessFilter: '',
  sse: {close() {}}, itemLimits: new Map(), laneLimit: 40,
  projectFilter: '', laneFilter: '', search: '', expandedLanes: new Set()};
const reads = [], writes = [], streams = [], listeners = new Map();
const ctx = vm.createContext({
  $: element, state, replyDrafts: new Map(), sending: new Set(),
  esc: value => String(value ?? '').replace(/[&<>"']/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c])),
  fmtTime: () => '', fmtDuration: n => String(n), performance, clearInterval,
  window: {scrollTo() {}}, location: {hash: '#inbox'}, history: {pushState() {}},
  connectSSE: () => streams.push(state.scope), showToast() {},
  apiPost: async (action, args) => { writes.push({action, args}); return {message: "已排队"}; },
  CSS: {escape: value => value},
  document: {activeElement: null, querySelectorAll: () => [], querySelector: element,
    addEventListener: (name, fn) => listeners.set(name, fn)},
});
vm.runInContext(source.slice(source.indexOf('  const pages ='), source.indexOf('  function showAnalysis')) + functions.join('\n'), ctx);
const visible = value => value.replace(/<details\b[^>]*>[^]*?<\/details>/g, '');
const item = (id, lifecycle, disposition, code = disposition, extra = {}) => ({
  id, item_id: id, task_id: 'task', key: id, title: `Task ${id}`,
  state: lifecycle, kind: lifecycle === 'needs_verification' ? 'review' : 'agent',
  presentation: {disposition, code, label: code === 'review' ? '待复核' : '系统检查',
    reason: '已记录具体原因', next_action: 'Agent 根据已有证据继续处理', independent: true,
    requires_human: false, handoff_id: null, ...extra},
});
const review = item('review', 'needs_verification', 'need_help', 'review');
const blocked = item('blocked', 'blocked', 'need_help', 'waiting_resource');
blocked.summary = 'Auto-compacting conversation…';
const investigating = item('investigation', 'investigating', 'need_help', 'investigating');
const human = item('human', 'blocked', 'need_human_action', 'need_human_action',
  {requires_human: true, handoff_id: 'current-handoff', next_action: '请提供明确的业务选择',
    human_action: {options: ['方案 A：保留现有记录', '方案 B：<script>选择不会自动执行</script>'],
      recommendation: '建议方案 A，保留已完成证据',
      attempted_checks: [{check: '核对原业务记录', result: '已核对，仅剩业务选择'}],
      evidence: [{source: '原任务回执', summary: '<img src=x onerror=alert(1)>'}],
      why_agent_cannot_resolve: '这项业务偏好须由用户选择', impact: '仅影响后续一步',
      resume_plan: '收到答复后核对原单，再继续当前任务'}});
const legacyQuestion = {...blocked, id: 'legacy-question', item_id: 'legacy-question', kind: 'question'};
const held = {...blocked, id: 'held:journal', kind: 'held', entry_id: 'journal', maintenance: true,
  presentation: {...blocked.presentation, independent: false}};
const initial = [review, blocked, investigating, human, legacyQuestion, held];
state.snap = {scope: 'desk', harnesses: [], summary: {requires_human: 1}, paging: {truncated: true}, attention_inbox: initial};
ctx.renderKpis({executing: 0, dispatch_counts: {need_help: 4, need_human_action: 1, executable: 0, completed: 0}, auxiliary_total: 1});
assert.match(element('kpi-row').innerHTML, /data-kpi="need_help"[^]*?class="kpi-value">4</);
assert.doesNotMatch(element('kpi-row').innerHTML, /待复核 Review|熔断 \/ 阻塞|排队 Pending/);
assert.match(element('kpi-row').innerHTML, /托管执行中/);
const primary = element('kpi-row').innerHTML.split('<details class="kpi-secondary"')[0];
assert.equal((primary.match(/data-kpi=/g) || []).length, 2);
assert.match(primary, /data-kpi="running"/);
assert.match(primary, /data-kpi="need_human_action"/);
assert.doesNotMatch(primary, /data-kpi="need_help"/);

// Clicking the global count selects the identical original-item set, even if
// the previous harness filter or an auxiliary wake record would hide/duplicate it.
state.harnessFilter = 'unrelated-provider';
await ctx.selectKpi('need_help');
assert.equal(state.harnessFilter, '');
assert.equal(element('inbox-count').textContent, '4');
assert.doesNotMatch(visible(element('inbox-list').innerHTML), /data-action="reply_attention"|Auto-compacting|needs_verification/);
assert.match(visible(element('inbox-list').innerHTML), /待 Agent 处理/);
await ctx.selectKpi('need_human_action');
assert.equal(element('inbox-count').textContent, '1');
assert.match(element('inbox-list').innerHTML, /data-handoff="current-handoff"/);
assert.match(element('inbox-list').innerHTML, /发送到原会话/);
assert.doesNotMatch(element('inbox-list').innerHTML, /回复并解锁/);
const humanHTML = element('inbox-list').innerHTML;
assert.match(humanHTML, /<summary>处理依据、选项与恢复计划<\/summary>/);
for (const label of ['可选方案', 'Agent 建议', '已完成的检查', '证据与依据', '需要你处理的原因', '影响范围', '答复后的恢复计划']) assert.ok(humanHTML.includes(label));
assert.match(humanHTML, /保留现有记录/);
assert.match(humanHTML, /建议方案 A，保留已完成证据/);
assert.match(humanHTML, /收到答复后核对原单，再继续当前任务/);
assert.match(humanHTML, /&lt;script&gt;选择不会自动执行&lt;\/script&gt;/);
assert.match(humanHTML, /&lt;img src=x onerror=alert\(1\)&gt;/);
assert.doesNotMatch(humanHTML, /<script>|<img src=x/);
assert.equal(ctx.humanDecisionHTML({...human, presentation: {...human.presentation, requires_human: false}}), '');
element('inbox-list').querySelectorAll = () => [{dataset: {humanDecision: 'human'}}];
ctx.renderInbox([human]);
assert.match(element('inbox-list').innerHTML, /data-human-decision="human" open/,
  'a live refresh preserves the decision details while the user reads them');
element('inbox-list').querySelectorAll = () => [];
state.inboxFilter = 'all';
ctx.renderInbox(initial);
assert.equal(element('inbox-count').textContent, '5', 'maintenance is not another original');
assert.match(element('inbox-list').innerHTML, /<details[^]*?自动接力历史与辅助操作/);

// A diagnosed live provider remains visible as execution as well as needing
// Agent help. A claimed-but-unproved request never gets an executing label.
const liveHelp = {...item('live', 'running', 'need_help', 'investigating'),
  harness: 'yoncode', execution_status: 'running'};
ctx.renderRunning([liveHelp], {});
assert.equal(element('running-count').textContent, '1');
assert.match(element('running-list').innerHTML, /待 Agent 处理/);
assert.equal(ctx.businessLabel(item('starting', 'running', 'running', 'starting')), '执行待确认');

// All-item loading must make records beyond both light limits searchable and
// survive a late light SSE event. Read-only expansion never submits work.
const parent = item('parent', 'pending', 'executable', 'waiting_capacity');
const child = item('child', 'pending', 'executable', 'waiting_capacity', {independent: false});
const fullLanes = Array.from({length: 27}, (_, i) => ({id: `lane-${i}`, title: `Lane ${i}`,
  project_tag: `Project ${i}`, presentation: parent.presentation,
  items: i === 0 ? [parent, child] : [item(`row-${i}`, 'pending', 'executable')],
  total: i === 0 ? 2 : 1, done: 0, dispatch_counts: {executable: 1}, updated: 1}));
fullLanes[26].items[0].title = 'deep-match beyond light snapshot';
const full = {scope: 'tasks', summary: {requires_human: 1}, task_lanes: fullLanes, attention_inbox: initial, wake_config: {},
  generated_at: 200,
  paging: {scope: 'tasks', truncated: true, lanes: {returned: 27, total: 27},
    items: {returned: 28, total: 28}, inbox: {returned: 0, total: 6}}};
state.scope = 'light';
state.snap = {scope: 'light', task_lanes: fullLanes.slice(0, 25), paging: {truncated: true}};
ctx.fetch = async url => { reads.push(url); return {ok: true, headers: new Headers(), json: async () => ({ok: true, data: full})}; };
await ctx.selectKpi('executable');
assert.equal(reads.at(-1), '/api/hud/snapshot?scope=tasks');
assert.deepEqual(streams, ['tasks']);
assert.equal(element('page-title').textContent, '全部任务');
assert.equal(state.page, 'tasks');
assert.ok(element('lanes-list').innerHTML.includes('data-inspect="parent"'));
assert.ok(!element('lanes-list').innerHTML.includes('data-inspect="child"'), 'KPI filters exclude auxiliary children');
state.search = 'deep-match';
state.laneFilter = '';
state.expandedLanes.add('lane-26');
ctx.renderLanes(state.snap.task_lanes);
assert.equal(element('lanes-count').textContent, '1');
assert.match(element('lanes-list').innerHTML, /deep-match beyond light snapshot/);
ctx.applySnapshot({scope: 'light', task_lanes: []});
assert.equal(state.snap, full);
ctx.applySnapshot({scope: 'tasks', generated_at: 199, task_lanes: []});
assert.equal(state.snap, full, 'a late older read cannot restore an obsolete status after a live update');
assert.equal(writes.length, 0, 'rendering, filtering and loading complete data are read-only');
ctx.renderCoverage(full);
assert.match(element('snapshot-coverage').textContent, /27 \/ 27/);
assert.equal(element('load-full').hidden, true);
assert.doesNotMatch(html, /id="execution-scope"/);

// The drawer uses the same main state; machine state is available only inside
// the collapsed technical section, not as the drawer title or main badge.
ctx.fetch = async () => ({ok: true, json: async () => ({ok: true, data: {...review, checkpoint: {}, events: []}})});
await ctx.openItemDrawer('review');
assert.equal(element('drawer-eyebrow').textContent, '待 Agent 处理');
assert.doesNotMatch(visible(element('drawer-body').innerHTML), /needs_verification/);
assert.match(element('drawer-body').innerHTML, /<details[^]*?needs_verification/);
ctx.fetch = async () => ({ok: true, json: async () => ({ok: true, data: {
  ...review, checkpoint: {}, project_tag: 'SAMPLE', module: 'Expense', judgments: [
    {seq: 42, label: '复核决定', text: '<script>unsafe</script>', feedback: {vote: 'down', reason: 'save & reopen'}},
    {seq: 39, label: '初审意见', text: 'old'},
  ],
}})});
await ctx.openItemDrawer('review');
const judgments = element('drawer-body').innerHTML;
assert.match(judgments, /data-seq="42"[^]*?&lt;script&gt;unsafe[^]*?save &amp; reopen/);
assert.match(judgments, /data-vote="down" aria-pressed="true"/);
assert.match(judgments, /同项目 · Expense[^]*?此前的判断[^]*?data-seq="39"/);
const input = {value: 'needs readback', focus() {}}, select = {value: 'module'};
const editor = {hidden: true, querySelector: tag => tag === 'textarea' ? input : select};
const card = {dataset: {item: 'review', seq: '42'}, hasAttribute: () => false, querySelector: key => key === '.judgment-editor' ? editor : {},
  querySelectorAll: () => []};
await ctx.editJudgment({dataset: {action: 'judge', vote: 'down'}, closest: () => card});
assert.equal(editor.hidden, false);
await ctx.editJudgment({dataset: {action: 'judge_save'}, closest: () => card});
assert.equal(editor.hidden, true);
assert.deepEqual(JSON.parse(JSON.stringify(writes.pop())), {action: 'judgment_feedback', args: {
  item_id: 'review', decision_seq: 42, vote: 'down', scope: 'module', reason: 'needs readback'}});
for (const limit of [0, null, 5]) {
  ctx.fetch = async () => ({ok: true, json: async () => ({ok: true, data: {
    ...review, checkpoint: {}, events: [],
    pass_counter: {consecutive_passes: 12, limit_cap: limit, limit_enabled: limit > 0},
  }})});
  await ctx.openItemDrawer('review');
  assert.match(element('drawer-body').innerHTML, limit > 0 ? /自动接力 12\/5/ : /自动接力 12 · 未设次数上限/);
  assert.doesNotMatch(element('drawer-body').innerHTML, /自动接力 12\/(?:0|null)/);
}

ctx.fetch = async () => ({ok:true,json:async()=>({ok:true,data:{...review,
  attempt:4,diagnostic_history:[{title:"VAT <check>",seq:72,followup_item_id:"child",generation:4,same_generation:true}],
  events:[]}})});
await ctx.openItemDrawer("review");
assert.match(element("drawer-body").innerHTML,/data-inspect="child"[^]*?VAT &lt;check&gt;[^]*?本代线索/);
ctx.fetch = async () => ({ok:true,json:async()=>({ok:true,data:{...review,events:[],
  supervision:{category:"diagnostic_history",original_item_id:"original"}}})});
await ctx.openItemDrawer("child");
assert.match(element("drawer-body").innerHTML,/data-inspect="original"/);
assert.doesNotMatch(element("drawer-body").innerHTML,/data-nudge-item/);

// Exercise the shipped click handler: a human reply is bound to the current
// handoff and cannot fall back to an item-id wake/replay path.
const click = source.match(/^  document\.addEventListener\("click", async \(ev\) => \{[^]*?^  \}\);/m)?.[0];
assert.ok(click);
vm.runInContext(click, ctx);
ctx.document.querySelector = () => ({value: 'Confirmed business choice'});
ctx.fetchSnapshot = async () => {};
const button = {dataset: {action: 'reply_attention', id: 'human', handoff: 'current-handoff'}, disabled: false};
await listeners.get('click')({target: {closest: () => button}});
assert.equal(writes.length, 1);
assert.deepEqual(JSON.parse(JSON.stringify(writes[0])), {action: 'reply_attention',
  args: {handoff_id: 'current-handoff', text: 'Confirmed business choice'}});
assert.equal(button.textContent, "已排队");
await listeners.get('click')({target: {closest: () => button}});
assert.equal(writes.length, 1, 'a second click cannot enqueue twice');
delete button.dataset.handoff;
button.dataset.item = 'old-item';
await listeners.get('click')({target: {closest: () => button}});
assert.equal(writes.length, 1, 'a stale/legacy answer control cannot unlock an item');
assert.match(html, /data-inbox="need_help"/);
assert.match(html, /data-inbox="need_human_action"/);
assert.doesNotMatch(html, /data-inbox="(?:held|blocked|review)"/);
element("kpi-row").classList = {add() {}};
ctx.renderKpis({flow:{counts:{accepted:4,human:0,unowned:2,verifying:3},labels:{accepted:"已验收",human:"需要你决定",unowned:"待接管",verifying:"核验中"},
  today:4,online:true,total:9}});
assert.match(element("kpi-row").innerHTML, /flow:today[^]*?今日新增验收[^]*?>\+4</);
assert.match(element("kpi-row").innerHTML, /flow:unowned[^]*?待接管[^]*?>2</);
assert.match(element("kpi-row").innerHTML, /<progress[^>]+max="9" value="4"/);
assert.doesNotMatch(element("kpi-row").innerHTML, /flow:human/);
assert.equal(element("kpi-row").innerHTML.match(/flow:accepted/g).length, 1);
state.search = state.projectFilter = "";
state.laneFilter = "flow:verifying";
state.expandedLanes.add("originals");
ctx.renderLanes([{id:"originals", title:"原单", total:2, counts:{},items:[
  {...review,flow:{code:"verifying",label:"核验中",next:"读取单号"}},blocked]}]);
assert.match(element("lanes-list").innerHTML, /读取单号/);
assert.doesNotMatch(element("lanes-list").innerHTML, /Task blocked/);
console.log('HUD business states, coverage, exact filtering and human handoff regressions passed');
