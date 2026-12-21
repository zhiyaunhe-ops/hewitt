import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const runtime = fileURLToPath(new URL('../', import.meta.url));
const helperSource = readFileSync(`${runtime}dashboard-navigation.js`, 'utf8');
const ui = readFileSync(`${runtime}workbench-ui.js`, 'utf8');
const dashboard = readFileSync(`${runtime}dashboard.html`, 'utf8');
new vm.Script(helperSource);
new vm.Script(ui);
const context = vm.createContext({});
new vm.Script(helperSource).runInContext(context);
const nav = context.WorkbenchNavigation;

assert.equal(nav.duration(null), '未知');
assert.equal(nav.duration(0), '0秒');
assert.equal(nav.duration(3661), '1小时 1分');
assert.equal(nav.duration(-2), '0秒');

const activity = {
  observed_at: 1800000000, claimed_count: 1, responding_count: 1,
  items: [{ item_id: '1', title: '<script>bad()</script>', worker: 'Agent <one>',
    state: 'running', claim_live: true, contact_state: 'recent', elapsed_seconds: 12,
    total_seconds: 120, lease_until: 1800000300, started_at: 1799999988,
    last_contact_at: 1800000000, last_heartbeat_at: 1800000000,
    last_progress_at: 1799999999, message: '<b>progress</b>', provider: 'local fixture',
    session_id: 'bound-session', session_source: 'claim_binding', attempt: 2 },
  { item_id: '2', title: 'Old attempt', worker: 'Past agent', state: 'waiting',
    claim_live: false, contact_state: 'inactive', elapsed_seconds: 8, total_seconds: 8,
    started_at: 1799990000, message: '', session_id: null },
  ],
};
const html = nav.activityHTML(activity);
assert.match(html, /1 项已接单 · 1 项最近有响应/);
assert.match(html, /data-claim-clock[^>]*data-live="1"/);
assert.match(html, /历史接单记录 · 1 项/);
assert.match(html, /本次接单已过/);
assert.match(html, /最近进展/);
assert.match(html, /执行端 local fixture/);
assert.match(html, /已关联执行会话/);
assert.ok(!html.includes('<script>bad()</script>'), 'activity titles must be escaped');
assert.ok(!html.includes('<b>progress</b>'), 'progress text must be escaped');
assert.ok(html.includes('&lt;script&gt;bad()&lt;/script&gt;'));

const caption = nav.agentCaption({ activity, id: 'task', state: 'running' });
assert.match(caption, /Agent &lt;one&gt;/);
assert.match(caption, /data-claim-clock/);
assert.equal(nav.agentCaption({ activity: { items: [] } }), '');

assert.match(ui, /setInterval\(updateClaimClocks,1000\)/,
  'claim duration should advance locally without provider polling');
assert.match(ui, /Math\.min\(now,Number\(data\.lease\)\|\|now\)/,
  'live duration clock must stop at lease expiry');
assert.match(ui, /workbench\('open_output'/,
  'the output-folder button should invoke the existing workbench action');
assert.match(ui, /class="output-folder"[\s\S]*?id="open-output-folder"/,
  'the recorded output folder should be shown with an open button');
assert.match(ui, /id="agent-activity"/,
  'activity belongs in the existing progress section');
assert.match(ui, /id="output-folder"/,
  'deliveries should show the agreed output folder');

console.log('agent activity navigation and rendering checks passed');
