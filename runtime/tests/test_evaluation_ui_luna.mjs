import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
require('../evaluation-ui.js');
const ui = globalThis.EvaluationUI;

test('operational table escapes observed values and only exposes triage for failures', () => {
  const html = ui.table([
    {name: '<script>x</script>', repository: 'repo & path', failures: 1, unknown: 2,
     evidence: [{status: 'failures', file: '<log>', line: 7, call_id: 'x&y'}]},
    {name: 'healthy', failures: 0, unknown: 1, evidence: []},
  ]);
  assert.match(html, /&lt;script&gt;x&lt;\/script&gt;/);
  assert.match(html, /repo &amp; path/);
  assert.match(html, /call_id=x&amp;y/);
  assert.equal((html.match(/data-triage=/g) || []).length, 1);
});

test('dashboard identifies MCP namespace as observed transport group, not package', async () => {
  const html = await readFile(new URL('../hud.html', import.meta.url), 'utf8');
  assert.match(html, /id="eval-overview"/);
  assert.match(html, /id="eval-report"/);
  assert.doesNotMatch(html, /href="\/evaluation/);
  assert.match(html, /id="eval-coverage"/);
  assert.doesNotMatch(html, /统计边界|不等于插件安装包/);
  assert.match(html, /id="run-evaluation"/);
  assert.match(html, /id="eval-kind"/);
});
