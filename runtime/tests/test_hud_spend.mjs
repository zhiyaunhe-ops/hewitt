import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

const script = readFileSync(new URL('../hud-costs.js', import.meta.url), 'utf8');
const nodes = new Map();
const element = id => {
  if (!nodes.has(id)) nodes.set(id, {
    hidden: true, innerHTML: '', textContent: '', elements: {start:{}, through:{}},
    querySelectorAll: () => [], querySelector: element, focus() {},
  });
  return nodes.get(id);
};
const queue = [];
const context = vm.createContext({
  document: {getElementById: element}, window: {}, URLSearchParams,
  fetch: url => new Promise(resolve=>queue.push({url, send: data=>resolve({ok:true,json:async()=>({ok:true,data})})})),
});
const hook = '  window.HudCosts = {';
assert.ok(script.includes(hook));
vm.runInContext(script.replace(hook, '  window.ui = {periodEnd, onClick};\n'+hook), context);
const {HudCosts, ui} = context.window;
assert.equal(ui.periodEnd('2024-01-31', 1), '2024-02-28');
assert.equal(ui.periodEnd('2026-12-20', 1), '2027-01-19');
assert.equal(ui.periodEnd('2024-02-29', 12), '2025-02-27');
const hud = {esc: v => String(v).replaceAll('<','&lt;'), showToast() {}, apiPost() {assert.fail('no write on read');}};
const payload = {
  start:'2026-12-01', through:'2026-12-20', today:'2026-12-20',
  billing:{paid:{},allocated:{},entries:[]}, harnesses:{codex:'Codex'}, usage:null,
};
const next = () => new Promise(resolve=>setImmediate(resolve));
const body = () => element('cost-body').innerHTML;
const initial = HudCosts.open(hud);
queue.shift().send(payload);
await next();
assert.match(body(), /正在汇总/);
assert.match(body(), /还没有登记账单/);
assert.doesNotMatch(body(), /USD|CNY/);
const pending = queue.shift();
assert.match(pending.url,/refresh=1/);

// A bill saved during the first scan must survive the slower response.
const bill = {id:'receipt',label:'<script>example',harnesses:['codex'],kind:'plan',currency:'USD',
  paid_on:'2026-12-20',start:'2026-12-20',through:'2027-01-19',in_cash:true,allocated_cents:100,cents:3100};
const billing = {paid:{USD:{total:3100,plan:3100}},allocated:{USD:{total:100,plan:100,related_tokens:2000000}},entries:[bill]};
const second = HudCosts.open(hud);
queue.shift().send({...payload,billing});
await next();
assert.equal(queue.length,0,'no concurrent duplicate scan');
assert.match(body(),/31\.00/);
assert.doesNotMatch(body(),/<script>/);
const row = {source:'codex',tiers:[],calls:20,tokens:2000000,input:1900000,cached:1800000,write:30000,
  output:100000,estimated_cost:{CNY:3.25,USD:7.75},unpriced_tokens:50};
const usage = {...row,sampled_at:Date.now()/1000,by_harness:[row],days:{'2026-12-20':row.tokens},errors:{}};
pending.send({...payload,usage});
await next();
const updated = queue.shift();
assert.doesNotMatch(updated.url,/refresh/);
updated.send({...payload,usage,billing});
await Promise.all([initial,second]);
assert.match(body(),/2,000,000/);
assert.match(body(),/70,000/);
assert.match(body(),/输入命中率 94\.7%/);
assert.match(body(),/50 Token 未定价/);
assert.match(body(),/CNY<\/small> 3\.25/);
assert.match(body(),/USD<\/small> 7\.75/);
assert.match(body(),/USD<\/small> 31\.00/);
assert.doesNotMatch(body(),/11\.00|42\.00|<script>/);
ui.onClick({target:{closest:()=>({dataset:{basis:'allocated'}})}});
assert.match(element('cost-pay').innerHTML,/本期分摊/);
assert.match(element('cost-pay').innerHTML,/0\.50/);
assert.doesNotMatch(element('cost-pay').innerHTML,/31\.00/);
console.log('HUD spending: separate currencies, period allocation, escaped records and in-flight edits passed');
