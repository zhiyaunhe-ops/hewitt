import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const runtime = fileURLToPath(new URL('../', import.meta.url));
const helperPath = `${runtime}dashboard-navigation.js`;
const dashboardPath = `${runtime}dashboard.html`;
const workbenchUiPath = `${runtime}workbench-ui.js`;
const helperSource = readFileSync(helperPath, 'utf8');
const dashboard = readFileSync(dashboardPath, 'utf8');
const workbenchUi = readFileSync(workbenchUiPath, 'utf8');

new vm.Script(helperSource, { filename: helperPath });
new vm.Script(workbenchUi, { filename: workbenchUiPath });
assert.match(dashboard, /<script src="\/workbench-ui\.js(?:\?[^\"]*)?"><\/script>/,
  'dashboard should load the business workbench application');

const context = vm.createContext({});
new vm.Script(helperSource, { filename: helperPath }).runInContext(context);
const nav = context.WorkbenchNavigation;
assert.ok(nav, 'navigation helpers should export WorkbenchNavigation');
const plain = value => JSON.parse(JSON.stringify(value));

const unassigned = { id: 'none', title: 'Old task', state: 'pending' };
const fun = { id: 'fun', title: 'Playground', state: 'pending', for_fun: true };
const project = { id: 'project', title: 'Example plan', state: 'pending', project_tag: '示例实施' };
const projectNamedFun = { id: 'project-fun', title: 'Project named fun', state: 'pending', project_tag: '做着好玩' };
assert.deepEqual(plain(nav.category(unassigned)), { key: 'unassigned', label: '未分项目', kind: 'unassigned' });
assert.deepEqual(plain(nav.category(fun)), { key: 'fun', label: '做着好玩', kind: 'fun' });
assert.deepEqual(plain(nav.category(project)), { key: 'project:示例实施', label: '示例实施', kind: 'project' });
assert.equal(nav.category(projectNamedFun).key, 'project:做着好玩', 'real project tags must not collide with the fun category');

const tasks = [
  project,
  unassigned,
  fun,
  { id: 'project-2', title: 'Second project item', state: 'running', project_tag: '示例实施' },
  { id: 'done-project', title: 'Verified project', state: 'completed', project_tag: '示例实施' },
  { id: 'done-fun', title: 'Finished hobby', state: 'completed', for_fun: true },
  { id: 'done-none', title: 'Finished old task', state: 'completed' },
];
const model = plain(nav.groupTasks(tasks));
assert.deepEqual(model.active.map(group => group.key), ['project:示例实施', 'unassigned', 'fun']);
assert.deepEqual(model.verified.map(group => group.key), ['project:示例实施', 'fun', 'unassigned']);
assert.equal(model.active.reduce((n, group) => n + group.tasks.length, 0), 4);
assert.equal(model.verified.reduce((n, group) => n + group.tasks.length, 0), 3);
assert.deepEqual(plain(nav.groupTasks(tasks, '', 'fun').active.map(group => group.tasks.map(task => task.id))), [['fun']]);
assert.deepEqual(plain(nav.groupTasks(tasks, '', 'project:示例实施').verified[0].tasks.map(task => task.id)), ['done-project']);
assert.deepEqual(plain(nav.groupTasks(tasks, 'Example').active.map(group => group.tasks.map(task => task.id))), [['project']]);

const escapedLabel = nav.labelHTML({ project_tag: '<script>&"' });
assert.ok(escapedLabel.includes('&lt;script&gt;&amp;&quot;'));
const sample = [...tasks, { id: 'unsafe', title: '<img src=x>', state: 'pending', project_tag: 'X<&"' }];
const directory = nav.renderDirectory(sample);
const verifiedStart = directory.indexOf('<details id="verified-tasks"');
assert.ok(verifiedStart > 0, 'verified group follows active project groups');
assert.ok(!/<details id="verified-tasks"[^>]*\bopen\b/.test(directory), 'verified tasks start collapsed');
assert.ok(directory.indexOf('id="fun"') < verifiedStart);
assert.ok(directory.indexOf('id="done-project"') > verifiedStart, 'completed cards stay inside the bottom verified group');
assert.ok(directory.indexOf('id="done-none"') > verifiedStart);
assert.ok(!directory.includes('<img src=x>'));
assert.ok(directory.includes('&lt;img src=x&gt;'));
assert.ok(directory.includes('data-project-group="active:project:示例实施"'));
assert.match(directory, /<summary>已完成 <span>3<\/span><\/summary>/,
  'completed tasks are grouped under a neutral completed label');
assert.ok(!directory.includes('已核验'), 'completion must not imply independent business verification');
const stagedProjectCard = nav.renderDirectory([{
  id: 'stage-project', title: 'Project with stages', state: 'running', done: 2, total: 5,
  project_tag: 'SAMPLE', project: { current: { name: '验证阶段' } },
}]);
assert.ok(stagedProjectCard.includes('<span class="nav-stage">验证阶段</span>'));
assert.ok(stagedProjectCard.includes('<span>阶段 2 / 5</span>'), 'staged project progress should retain its phase prefix');

const persistedGroupState = nav.renderDirectory(sample, {
  groups: { 'active:project:示例实施': false }, verifiedOpen: true,
});
assert.match(persistedGroupState, /<details class="nav-group" data-project-group="active:project:示例实施">/);
assert.match(persistedGroupState, /<details id="verified-tasks" class="verified-tasks" open>/);
const defaultGroupState = nav.renderDirectory(sample);
assert.match(defaultGroupState, /<details class="nav-group" data-project-group="active:project:示例实施" open>/);

assert.match(dashboard, /\.task-sidebar,\.detail-outline\{position:sticky;top:18px/,
  'desktop task list and detail outline should stay visible during long-page scrolling');
assert.match(dashboard, /max-height:calc\(100dvh - 36px\);overflow-y:auto/,
  'long navigation lists should scroll inside the fixed-height sidebar');
assert.match(dashboard, /<aside class="task-sidebar" aria-label="项目与任务目录"/);
assert.match(dashboard, /<aside class="detail-outline" aria-label="本页章节目录"/);
assert.match(dashboard, /id="detail-toc"/);
assert.match(workbenchUi, /function renderOutline\(\)/);
assert.match(workbenchUi, /scrollIntoView\(\{behavior:'smooth',block:'start'\}\)/);
assert.match(workbenchUi, /window\.addEventListener\('scroll',schedule/);
assert.match(workbenchUi, /window\.removeEventListener\('scroll',schedule/);
assert.match(workbenchUi, /data-project-group/);
assert.match(workbenchUi, /directoryState\.groups\[group\.dataset\.projectGroup\]=group\.open/,
  'project group expansion should survive automatic list refreshes');
assert.match(workbenchUi, /directoryState\.verifiedOpen=verified\.open/,
  'verified section expansion should survive automatic list refreshes');
assert.match(workbenchUi, /directoryState\.verifiedOpen=!!\$\('#task-search'\)\.value\.trim\(\)/,
  'searching should reveal completed tasks');
assert.match(workbenchUi, /task_classify/);
assert.match(workbenchUi, /if\(!project\)throw Error\(/, 'project category should reject an empty tag');
assert.match(dashboard, /name="category"/);
assert.match(dashboard, /name="project_tag"/);
assert.match(dashboard, /做着好玩 · 无项目/);

console.log('dashboard navigation offline checks passed');

const ownership = [
  {id: 'blocked', title: 'Blocked original', state: 'blocked', done: 0, total: 1,
    presentation: {disposition: 'need_help', code: 'waiting_resource', label: '等资源', reason: 'Agent 排查资源归属'}},
  {id: 'human', title: 'User decision', state: 'needs_verification', done: 0, total: 1,
    presentation: {disposition: 'need_human_action', code: 'review', label: '待复核', requires_human: true}},
  {id: 'capacity', title: 'Capacity queue', state: 'pending', done: 0, total: 1,
    presentation: {disposition: 'executable', code: 'waiting_capacity', label: '等执行位'}},
  {id: 'finished', title: 'Completed original', state: 'completed', done: 1, total: 1,
    presentation: {disposition: 'completed', code: 'completed'}},
];
const projected = nav.renderDirectory(ownership);
assert.match(projected, /待 Agent 处理/);
assert.match(projected, /需要你处理/);
assert.match(projected, /可自动推进/);
assert.doesNotMatch(projected, />needs_verification<|>blocked<|>pending<|>待复核</);
assert.ok(projected.indexOf('data-id="finished"') > projected.indexOf('id="verified-tasks"'),
  'presentation must not change the completion grouping');
assert.equal(nav.taskStatus({state: 'running', presentation: {disposition: 'running', code: 'starting'}}).label, '执行待确认');
console.log('Dashboard directory uses the same business ownership labels');
