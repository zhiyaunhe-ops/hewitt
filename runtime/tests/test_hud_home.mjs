import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

const file = name => readFileSync(new URL('../' + name, import.meta.url), 'utf8');
const html = file('hud.html');
const boot = html.match(/<script>\s*([\s\S]+?)<\/script>/)[1];
const choices = [...html.matchAll(/data-view-choice="(\w+)"/g)].map(([,key]) => ({
  dataset: {viewChoice: key}, setAttribute(name, value) { this[name] = value; },
}));
const storage = new Map();
const root = {dataset:{}}, feed = {contains: () => false}, heading = {};
const handlers = new Map();
const document = {
  documentElement:root, getElementById: id => id === 'home-content' ? feed : heading,
  querySelector: key => ({addEventListener: (_,handler) => handlers.set(key, handler)}),
  querySelectorAll: key => key === '[data-view-choice]' ? choices : [],
};
feed.addEventListener = (_,handler) => handlers.set('feed',handler);
let mobile = true;
const context = vm.createContext({
  document, window: {}, URL, URLSearchParams, location: new URL('https://example.invalid/hud'),
  localStorage: {getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value)},
  matchMedia: query => ({matches: mobile && query.includes('max-width')}),
  history: {replaceState(_state, _title, url) { context.location = url; }},
});
vm.runInContext(boot,context);
assert.equal(root.dataset.view,'focus');
mobile = false;
vm.runInContext(boot,context);
assert.equal(root.dataset.view,'list');
vm.runInContext(file('hud-home.js'),context);
const row = {id:'active', title:'Pickup <script>task</script>', project:'Research & delivery'};
const first = {id:'first', title:'Which date?', question:'Confirm <review>', recommendation:'One & two'};
const second = {id:'second', title:'Which region?'};
const model = {
  decisions:[first,second], highlights:{queued:[],running:[row],review:[],human_required:[first,second],done:[]},
  summary:{requires_human:2,status_counts:{queued:0,running:1,review:0,human_required:2,done:0}},
};
context.window.HudHome.render(model);
assert.match(feed.innerHTML,/list-layout/);
assert.match(feed.innerHTML,/data-inspect="active"/);
assert.match(feed.innerHTML,/data-target-item="second"/);
assert.match(feed.innerHTML,/&lt;script&gt;task/);
assert.doesNotMatch(feed.innerHTML,/<script>/);
const pick = key => handlers.get('.view-picker')({target:{closest:()=>choices.find(c=>c.dataset.viewChoice===key)}});
pick('board');
assert.equal((feed.innerHTML.match(/class="work-group"/g)||[]).length,5);
assert.match(feed.innerHTML,/data-active="human_required"/);
assert.equal(context.location.searchParams.get('view'),'board');
pick('focus');
assert.match(feed.innerHTML,/data-target-item="first"/);
assert.match(feed.innerHTML,/One &amp; two/);
handlers.get('feed')({target:{closest:()=>({dataset:{choose:'second'},hasAttribute:()=>true})}});
assert.match(feed.innerHTML,/data-target-item="second"/);
context.window.HudHome.render({...model,decisions:[]});
assert.match(feed.innerHTML,/class="focus-primary"[^>]+data-inspect="active"/);
assert.doesNotMatch(feed.innerHTML,/查看依据并答复/);
assert.deepEqual([...storage], [['hewitt-hud-view','focus']]);
context.location.search = '?view=list';
vm.runInContext(boot,context);
assert.equal(root.dataset.view,'list','an explicit shared URL takes precedence');
context.location.search = '?view=other';
vm.runInContext(boot,context);
assert.equal(root.dataset.view,'focus','unknown layout names do not replace the saved preference');
console.log('HUD views, device defaults, safe preview, decision targeting and link selection passed');
