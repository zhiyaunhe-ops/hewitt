import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const ui = readFileSync(new URL('../workbench-ui.js', import.meta.url), 'utf8');
const declarations = ['names', 'displayState', 'displayLabel', 'badge'].map(name => {
  const source = ui.match(new RegExp(`^const ${name}=.*$`, 'm'))?.[0];
  assert.ok(source, `${name} should be present`);
  return source;
});
const functions = ['setHTML', 'executionAction', 'bindForms', 'renderView', 'oneShotExecution'].map(name => {
  const source = ui.match(new RegExp(`^function ${name}\\(.*$`, 'm'))?.[0];
  assert.ok(source, `${name} should be present`);
  return source;
});
const oneShot = ui.match(/^function oneShotStatus\(view\)\s*\{[\s\S]*?^\}/m)?.[0];
assert.ok(oneShot, 'one-shot status function should be present');
functions.push(oneShot);
const elements = new Map();
const element = selector => {
  if (!elements.has(selector)) elements.set(selector, {
    dataset: {}, style: {}, innerHTML: '', textContent: '', hidden: false,
    disabled: false, isConnected: true, querySelectorAll() { return []; },
  });
  return elements.get(selector);
};
element('#detail').dataset.task = 'task';
element('#project-progress').dataset.content = 'null';
const calls = [];
const context = vm.createContext({
  $: element, selected: 'task', last: null,
  escape: value => String(value ?? '').replace(/[&<>"']/g, char => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[char])),
  navigation: { labelHTML() { return ''; } },
  renderActivity() {}, renderAttention() {}, markSelected() {}, restoreDrafts() {},
  clearError() {}, fail(error) { throw error; }, refresh: async () => {},
  workbench: async (action, args) => { calls.push({action, args}); },
});
vm.runInContext([...declarations, ...functions].join('\n'), context);
const view = (state, execution, managed = true) => ({
  managed, task: { id: 'task', title: 'Parent plan', state, done: 0, total: 0 },
  execution, progress: [], updates: [], deliveries: [], attention: [],
});

context.renderView(view('idle', {state: 'idle', label: '尚无工作项／待拆解'}));
assert.match(element('#task-meta').innerHTML, /尚无工作项/);
assert.equal(element('#progress-count').innerHTML, '尚无工作项／待拆解');
assert.match(element('#progress-list').innerHTML, /原任务和历史记录/);
assert.doesNotMatch(element('#progress-count').innerHTML, /正在|已安排|排队/);

context.renderView(view('investigating', {state: 'investigating', label: '待查证'}));
assert.match(element('#task-meta').innerHTML, /待查证/);
assert.doesNotMatch(element('#task-meta').innerHTML, /推进中|正在/);

context.renderView(view('pending', {state: 'disabled', label: '自动推进未启用'}));
assert.equal(element('#execution-label').textContent, '自动推进未启用');
assert.equal(element('#execution-action').textContent, '启用自动推进');
assert.equal(calls.length, 0, 'rendering status must not change automation or dispatch work');
context.bindForms();
await element('#execution-action').onclick();
assert.equal(calls.length, 1);
assert.equal(calls[0].action, 'resume', 'only an explicit enable click requests resume');
assert.equal(calls[0].args.task_id, 'task');

for (const [taskState, executionState, label, action] of [
  ['investigating', 'disabled', '启用自动推进', 'resume'],
  ['investigating', 'limit_reached', '继续推进', 'continue'],
  ['idle', 'disabled', '启用自动推进', 'resume'],
]) {
  const crossState = view(taskState, {state: executionState});
  if (taskState === 'investigating') {
    crossState.task.total = 2;
    crossState.progress = [
      {title: 'Check evidence', status: 'investigating'},
      {title: 'Independent step', status: 'pending'},
    ];
  }
  const before = calls.length;
  context.renderView(crossState);
  assert.equal(element('#execution-action').hidden, false);
  assert.equal(element('#execution-action').textContent, label);
  assert.match(element('#task-meta').innerHTML, taskState === 'idle' ? /尚无工作项/ : /待查证/);
  assert.equal(calls.length, before, 'showing an execution gate must not take its action');
  await element('#execution-action').onclick();
  assert.equal(calls.length, before + 1);
  assert.equal(calls.at(-1).action, action, `${taskState} must not hide the ${executionState} control`);
}

for (const state of ['completed', 'superseded']) {
  context.renderView(view(state, {state}));
  assert.equal(element('#execution-action').hidden, true, `${state} is not pending work`);
}
assert.equal(element('#progress-count').innerHTML, '当前无有效工作项');

const providerView = view('pending', {state:'disabled', label:'自动推进未启用'});
for (const [admission, expected] of [
  [{route:{state:'queued'},ready:true}, /尚未领取/],
  [{route:{state:'queued'},ready:false,reasons:[{code:'provider_capacity'}]}, /等待空闲执行名额/],
  [{route:{state:'claimed'},claim:{current:true}}, /尚未记录提供方请求/],
  [{route:{state:'claimed'},claim:{current:true},provider_attempt:{request_id:'fixture'}}, /尚未确认提供方会话启动/],
  [{route:{state:'claimed'},claim:{current:true},provider_attempt:{session_id:'synthetic'}}, /尚不代表业务完成/],
  [{route:{state:'claimed'},claim:{current:false},provider_attempt:{session_id:'synthetic'}}, /不会自动重试/],
]) {
  const before=calls.length;
  context.renderView({...providerView,provider_admission:[admission]});
  assert.match(element('#execution-message').textContent,expected);
  assert.notEqual(element('#execution-label').textContent,'自动推进未启用');
  assert.equal(element('#execution-action').hidden,true,'single execution must not invite enabling a different recurring provider');
  assert.doesNotMatch(element('#execution-message').textContent,/单次只读|启用后才/);
  assert.equal(calls.length,before,'showing a named provider receipt must not enable automation or dispatch it');
}

console.log('workbench status headless checks passed');

const waiting = view('waiting', {state: 'waiting', label: '等待条件就绪'});
waiting.task.presentation = {disposition: 'need_help', code: 'waiting', label: '等待条件',
  reason: '已登记上游通知条件', next_action: '收到通知后 Agent 自动继续', requires_human: false};
waiting.progress = [{title: 'Wait for recorded event', status: 'waiting', presentation: waiting.task.presentation}];
const beforePresentation = calls.length;
context.renderView(waiting);
assert.match(element('#task-meta').innerHTML, /待 Agent 处理/);
assert.equal(element('#execution-label').textContent, '待 Agent 处理');
assert.match(element('#execution-message').textContent, /上游通知条件.*自动继续/);
assert.match(element('#progress-list').innerHTML, /待 Agent 处理/);
assert.doesNotMatch(element('#progress-list').innerHTML, /等你补充/);
assert.equal(calls.length, beforePresentation, 'showing ownership and a wake condition does not trigger work');
context.renderView(view('waiting', {state: 'waiting'}));
assert.match(element('#task-meta').innerHTML, /等待条件就绪/);
assert.doesNotMatch(element('#task-meta').innerHTML, /等你补充/);

const humanView = view('needs_verification', {state: 'verifying'});
humanView.task.presentation = {disposition: 'need_human_action', code: 'review', label: '待复核',
  reason: 'Agent 已核对并列出必须由用户选择的方案', next_action: '选择方案',
  requires_human: true, handoff_id: 'current-human'};
context.renderView(humanView);
assert.match(element('#task-meta').innerHTML, /需要你处理/);
assert.equal(element('#execution-label').textContent, '需要你处理');
assert.doesNotMatch(element('#task-meta').innerHTML, /needs_verification|待复核/);
assert.match(element('#task-diagnostics').textContent, /needs_verification/);
const historical = view('needs_verification', {state: 'verifying'});
historical.task.unresolved_history_count = 2;
historical.task.presentation = {disposition: 'need_help', code: 'review', label: '待复核',
  reason: '较早版本仍有执行结果待核对', next_action: 'Agent 核对已保存的执行证据'};
context.renderView(historical);
assert.match(element('#progress-count').innerHTML, /当前版本暂无工作项 · 2 项历史待核对/);
assert.match(element('#progress-list').innerHTML, /仍有 2 项历史执行或结果待 Agent 核对/);
assert.doesNotMatch(element('#progress-count').innerHTML, /已完成|待拆解/);

const renderAttentionSource = ui.match(/^function renderAttention\(.*$/m)?.[0];
assert.ok(renderAttentionSource);
vm.runInContext(renderAttentionSource, context);
element('#attention-list').querySelector = () => null;
context.renderAttention([{id: 'legacy', status: 'open', question: 'Old technical question',
  presentation: {disposition: 'need_help', requires_human: false}}]);
assert.match(element('#attention-list').innerHTML, /没有需要你处理/);
assert.doesNotMatch(element('#attention-list').innerHTML, /textarea|Old technical question/);
const humanForm = {elements: {text: {value: '选方案 A'}}};
const humanQuestion = {}, humanContext = {};
const humanCard = {dataset: {attention: 'human-row'},
  querySelector: selector => selector === 'form' ? humanForm : selector === '.attention-question' ? humanQuestion : humanContext};
context.document = {createElement: () => ({firstElementChild: humanCard})};
element('#attention-list').append = () => {};
const attentionHTMLSource = ui.match(/^function attentionHTML\(.*$/m)?.[0];
const humanDecisionSource = ui.match(/^function humanDecisionHTML\([^]*?^}/m)?.[0];
assert.ok(humanDecisionSource);
vm.runInContext(humanDecisionSource, context);
vm.runInContext(attentionHTMLSource, context);
const decision = {id: 'human-row', handoff_id: 'current-human', presentation: humanView.task.presentation,
  human_action: {options: ['方案 A', '<script>不能执行</script>'], recommendation: '建议方案 A',
    attempted_checks: [{check: '核对已授权范围', result: '仍需业务选择'}],
    evidence: [{source: '回执', summary: '<img src=x>'}], why_agent_cannot_resolve: '需要用户选择业务偏好',
    impact: '只影响当前原单', resume_plan: '监督者核对答复后继续当前步骤'}};
const decisionHTML = context.attentionHTML(decision);
for (const label of ['处理依据、选项与恢复计划', '可选方案', 'Agent 建议', '已完成的检查', '证据与依据', '需要你处理的原因', '影响范围', '答复后的恢复计划']) assert.ok(decisionHTML.includes(label));
assert.match(decisionHTML, /方案 A/);
assert.match(decisionHTML, /建议方案 A/);
assert.match(decisionHTML, /监督者核对答复后继续当前步骤/);
assert.match(decisionHTML, /&lt;script&gt;不能执行&lt;\/script&gt;/);
assert.match(decisionHTML, /&lt;img src=x&gt;/);
assert.doesNotMatch(decisionHTML, /<script>|<img src=x/);
assert.equal(context.humanDecisionHTML({...decision, presentation: {...decision.presentation, requires_human: false}}), '');
assert.match(context.humanDecisionHTML(decision, true), /class="human-decision" open/);
const replies = [];
context.submitForm = (form, action, args) => replies.push({action, args});
context.renderAttention([{id: 'human-row', status: 'open', handoff_id: 'current-human',
  question: '请选择已说明的方案', presentation: humanView.task.presentation}]);
humanForm.onsubmit({preventDefault() {}});
assert.deepEqual(JSON.parse(JSON.stringify(replies)), [{action: 'submit',
  args: {task_id: 'task', text: '选方案 A', handoff_id: 'current-human'}}]);
assert.equal(humanQuestion.textContent, '请选择已说明的方案');
context.renderAttention([{id: 'human-row', status: 'answered', handoff_id: 'current-human',
  presentation: {...humanView.task.presentation, disposition: 'need_help', requires_human: false}}]);
assert.match(element('#attention-list').innerHTML, /没有需要你处理/);
console.log('Workbench presentation preserves controls and removes false human waiting');
