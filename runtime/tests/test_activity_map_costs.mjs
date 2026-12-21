import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const source = readFileSync(new URL('../activity-map.js', import.meta.url), 'utf8');

function makeElement(id = '') {
  const listeners = new Map();
  const el = {
    id,
    dataset: {},
    className: '',
    innerHTML: '',
    textContent: '',
    classList: { toggle() {} },
    closest() { return null; },
    after(node) { el._after = node; },
    querySelector() { return { textContent: '', open: false, scrollLeft: 0, append() {} }; },
    querySelectorAll() { return []; },
    addEventListener(type, fn) { listeners.set(type, fn); },
    setAttribute() {},
  };
  return el;
}

const root = makeElement('activity-map');
let costsEl = null;
const payload = {
  now: '2026-12-18T16',
  days: { '2026-12-18': { all: 10, antigravity: 10 } },
  hours: { '2026-12-18T15': { all: 10, antigravity: 10 } },
  first: { all: '2026-12-18T15', antigravity: '2026-12-18T15' },
  models: { antigravity: { days: {}, hours: {}, first: {} } },
  turns: { days: {}, hours: {}, first: {}, models: {} },
  errors: {},
  usage: [
    {
      hour: '2026-12-18T15', source: 'antigravity', model: 'gemini-4-neon', family: 'gemini',
      currency: 'USD', band: 'standard', rates: [3, 0.15, 3, 15],
      input: 1000000, cached: 800000, write: 0, output: 10000, calls: 5,
    },
    {
      hour: '2026-12-18T15', source: 'antigravity', model: 'claude-opus-5-5', family: 'opus',
      currency: 'USD', band: 'standard', rates: [4, 0.2, 5, 20],
      input: 500000, cached: 400000, write: 0, output: 5000, calls: 2,
    },
    {
      hour: '2026-12-18T15', source: 'yoncode', model: 'deepseek-flash', family: 'deepseek',
      currency: 'CNY', band: 'peak', rates: [2, 0.04, 2, 8],
      input: 100000, cached: 50000, write: 0, output: 2000, calls: 3,
    },
    {
      hour: '2026-12-18T15', source: 'custom-agent', model: 'deepseek-flash', family: 'deepseek',
      currency: 'CNY', band: 'peak', rates: [2, 0.04, 2, 8], amount: 2,
      input: 1000000, cached: 0, write: 0, output: 0, calls: 5,
    },
    {
      hour: '2026-12-18T15', source: 'custom-agent', model: 'gpt-6.3-astra', family: 'astra',
      currency: 'USD', band: 'standard', rates: [8, 0.4, 10, 40], amount: 8,
      input: 1000000, cached: 0, write: 0, output: 0, calls: 5,
    },
  ],
};

const ctx = vm.createContext({
  URLSearchParams,
  Intl,
  CustomEvent: class {},
  location: { search: '?date=2026-12-18', hash: '#token-map' },
  document: {
    hidden: false,
    getElementById(id) { return id === 'activity-map' ? root : null; },
    createElement(tag) {
      if (tag !== 'section') return makeElement();
      costsEl = makeElement('usage-cost');
      return costsEl;
    },
  },
  fetch: async () => ({ ok: true, json: async () => ({ ok: true, data: payload }) }),
  setInterval() {},
});

vm.runInContext(source, ctx);
await new Promise(resolve => setImmediate(resolve));

assert.ok(costsEl, 'cost section created');
assert.equal(costsEl.hidden, false);
assert.match(root.innerHTML, /data-measure="tokens" aria-pressed="true"/);
assert.match(costsEl.innerHTML, /data-cost="antigravity"/);
assert.match(costsEl.innerHTML, /data-cost="yoncode"/);
assert.match(costsEl.innerHTML, /Gemini · Claude/);
assert.match(costsEl.innerHTML, /Gemini 4 Neon/);
assert.match(costsEl.innerHTML, /Opus 5\.5/);
assert.match(costsEl.innerHTML, /ai\.google\.dev\/gemini-api\/docs\/pricing/);
assert.match(costsEl.innerHTML, /docs\.anthropic\.com\/en\/docs\/about-claude\/pricing/);
// Gemini 4 Neon: 0.2M*3 + 0.8M*0.15 + 0.01M*15 = 0.60 + 0.12 + 0.15 = $0.87
// Claude Opus 5.5: 0.1M*4 + 0.4M*0.2 + 0.005M*20 = 0.40 + 0.08 + 0.10 = $0.58
// Total Antigravity = $1.45
assert.match(costsEl.innerHTML, /\$1\.45/);
const custom = costsEl.innerHTML.split('data-cost="custom-agent"')[1].split('</article>')[0];
assert.match(custom, /¥2\.00<br>\$8\.00/);
assert.doesNotMatch(custom, /10\.00/);
assert.match(costsEl.innerHTML, /href="#costs"/);
console.log('activity-map cost rendering ok');
