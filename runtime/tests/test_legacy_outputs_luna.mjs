import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const runtime = fileURLToPath(new URL('../', import.meta.url));
const navSource = readFileSync(`${runtime}dashboard-navigation.js`, 'utf8');
const uiSource = readFileSync(`${runtime}workbench-ui.js`, 'utf8');
const dashboard = readFileSync(`${runtime}dashboard.html`, 'utf8');
new vm.Script(navSource);
new vm.Script(uiSource);
const context = vm.createContext({});
new vm.Script(navSource).runInContext(context);
const nav = context.WorkbenchNavigation;

const task = {
  output_folder: 'C:\\Project\\outputs\\task-1',
  output_history: {
    status: 'partial', needs_attention: true, note: 'One old location needs review <script>',
    directories: [
      { path: 'C:\\Project\\outputs\\task-1', role: 'deliverable', available: true },
      { path: 'D:\\Archive\\legacy', role: 'deliverable', available: true },
      { path: 'E:\\Offline\\proofs', role: 'evidence', available: false },
    ],
    unresolved: [{ path: 'Z:\\missing', reason: 'Original volume unavailable <script>', recorded_path: 'Z:\\missing\\report.pdf' }],
  },
};

const html = nav.outputHistoryHTML(task);
assert.match(html, /产出文件夹/);
assert.match(html, /历史产出目录/);
assert.match(html, /历史记录目录/, 'evidence directories should not be labeled as executed business results');
assert.match(html, /部分已关联，仍有目录待核对/);
assert.match(html, /data-output-path="D:\\Archive\\legacy"/);
assert.match(html, /data-output-path="E:\\Offline\\proofs" disabled/);
assert.match(html, /原关联和依据仍保留/);
assert.match(html, /Original volume unavailable &lt;script&gt;/);
assert.ok(!html.includes('<script>'), 'historical path notes must be escaped');
assert.equal((html.match(/data-output-path=/g) || []).length, 3,
  'the primary directory should appear once, alongside each distinct linked historical folder');
assert.match(nav.outputCaption(task), /部分产出目录待核对/);
assert.equal(nav.outputCaption({ output_history: { needs_attention: false, directories: [] } }), '');

const missing = nav.outputHistoryHTML({ output_folder: null, output_history: {
  status: 'missing', needs_attention: true, directories: [], unresolved: [{ reason: 'Path not found' }],
}});
assert.match(missing, /产出目录待补/);
assert.match(missing, /Path not found/);
assert.ok(!missing.includes('data-output-path='), 'unresolved locations must not be openable');

assert.match(uiSource, /navigation\.outputHistoryHTML\(view\.task\)/,
  'the detail view should render saved output-history status');
assert.match(uiSource, /data-output-path/,
  'only rendered, linked paths should be sent to open_output');
assert.match(uiSource, /workbench\('open_output',\{task_id:selected,path:button\.dataset\.outputPath\}\)/);
assert.match(navSource, /function outputHistoryHTML\(task\)/);
assert.match(dashboard, /\.output-warning/);
assert.match(dashboard, /\.nav-output-warning/);

console.log('legacy output history UI checks passed');
