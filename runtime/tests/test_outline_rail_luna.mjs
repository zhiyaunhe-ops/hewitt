import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const runtime = fileURLToPath(new URL('../', import.meta.url));
const html = readFileSync(runtime + 'dashboard.html', 'utf8');
const ui = readFileSync(runtime + 'workbench-ui.js', 'utf8');

assert.match(html, /\.detail-outline\{position:fixed;top:50%;right:\d+px/);
assert.match(html, /\.outline-mark\{display:block;width:\d+px;height:\d+px/);
assert.match(html, /\.outline-link\.active \.outline-mark\{width:\d+px;background:/);
assert.match(html, /\.outline-link:hover \.outline-popover,\.outline-link:focus \.outline-popover\{visibility:visible;opacity:1/);
assert.match(html, /@media\(max-width:\d+px\)\{main\{padding-right:/);
assert.match(html, /@media\(prefers-reduced-motion:reduce\)\{\.outline-mark,\.outline-popover\{transition:none\}\}/);
assert.match(html, /<aside class="detail-outline" aria-label="本页章节目录"/);

const source = ui.match(/function renderOutline\(\)\{[\s\S]*?\n\}/)?.[0];
assert.ok(source, 'renderOutline should be present');
class FakeClassList {
  constructor(){ this.values = new Set(); }
  toggle(name, force){ if(force) this.values.add(name); else this.values.delete(name); }
  contains(name){ return this.values.has(name); }
}
class FakeLink {
  constructor(section, title, label, describedBy){
    this.dataset = {section}; this.title = title; this.label = label; this.describedBy = describedBy;
    this.attributes = new Map([['aria-label',label],['aria-describedby',describedBy]]);
    this.classList = new FakeClassList(); this.preview = {textContent:''}; this.scroll = null;
  }
  setAttribute(k,v){ this.attributes.set(k,v); }
  removeAttribute(k){ this.attributes.delete(k); }
  getAttribute(k){ return this.attributes.get(k) ?? null; }
  querySelector(selector){ return selector === '.outline-preview' ? this.preview : null; }
}
class FakeNav {
  set innerHTML(markup){
    this.markup = markup;
    const re=/<a class="outline-link" href="#([^"]+)" data-section="([^"]+)" aria-label="([^"]+)" aria-describedby="([^"]+)">([\s\S]*?)<\/a>/g;
    this.links=[...markup.matchAll(re)].map(m=>{
      const title=m[5].match(/<strong>([\s\S]*?)<\/strong>/)?.[1]||'';
      const link=new FakeLink(m[2],title,m[3],m[4]);
      link.href='#'+m[1]; link.markup=m[5]; return link;
    });
  }
  get innerHTML(){ return this.markup || ''; }
}
const sectionData=[
  {id:'goal',title:'目标',text:'目标说明'},
  {id:'progress',title:'进度',text:'进度说明'},
  {id:'deliveries',title:'交付',text:'交付结果 ' + '详细内容 '.repeat(20)},
  {id:'attention',title:'需要我处理',text:'待确认内容'},
];
const sections=sectionData.map((data,index)=>({
  id:data.id, top:[60,450,800,1200][index], text:data.text, scrolled:null,
  querySelector(selector){ if(selector==='h2')return {textContent:data.title}; return {innerText:this.text,textContent:this.text}; },
  getBoundingClientRect(){return {top:this.top};},
  scrollIntoView(options){this.scrolled=options;}
}));
const nav=new FakeNav(), listeners={scroll:new Set(),resize:new Set()};
const window={innerHeight:800,scrollY:0,addEventListener(name,fn){listeners[name].add(fn);},removeEventListener(name,fn){listeners[name].delete(fn);}};
let frameId=0,frames=new Map();
const history={replaceState(_a,_b,url){this.url=url;}};
const context=vm.createContext({
  $:selector=>selector==='#detail-toc'?nav:null,
  document:{querySelector(selector){return selector==='#detail-toc'?nav:null;},querySelectorAll(selector){if(selector==='#detail > section')return sections;if(selector==='.outline-link')return nav.links;return[];},
    getElementById(id){return sections.find(section=>section.id===id)||null;},documentElement:{scrollHeight:2000}},
  window,history,location:{pathname:'/dashboard'},
  requestAnimationFrame(fn){const id=++frameId;frames.set(id,fn);return id;},
  cancelAnimationFrame(id){frames.delete(id);},selected:'task with spaces',
  escape:value=>String(value).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])),
  outlineObserver:null,
});
const runFrame=()=>{const pending=[...frames.values()];frames.clear();pending.forEach(fn=>fn());};
vm.runInContext(source,context);
context.renderOutline();
assert.equal(nav.links.length,4,'rail should include each of the four task sections');
for(const link of nav.links){
  assert.equal(link.href,'#'+link.dataset.section,'each tick links to its section hash');
  assert.match(link.getAttribute('aria-label'),/跳转到/,'each tick has a keyboard-accessible label');
  assert.ok(link.getAttribute('aria-describedby'),'each tick describes its popover');
  assert.match(link.markup,/class="outline-mark" aria-hidden="true"/,'visual tick is hidden from screen readers');
  assert.match(link.markup,/role="tooltip"/,'preview is exposed as a tooltip');
}
const goal=nav.links[0], progress=nav.links[1], delivery=nav.links[2], attention=nav.links[3];
assert.equal(goal.getAttribute('aria-current'),'location','initial scroll position highlights first section');
delivery.onfocus();
assert.equal(delivery.preview.textContent,sections[2].text.slice(0,90)+'…','focus fills a bounded preview from current section content');
let prevented=false;
delivery.onclick({preventDefault(){prevented=true;}});
assert.equal(prevented,true);
assert.equal(sections[2].scrolled.behavior,'smooth');assert.equal(sections[2].scrolled.block,'start');
assert.equal(delivery.getAttribute('aria-current'),'location','click immediately highlights destination');
assert.ok(history.url.endsWith('#deliveries'));
sections[0].top=-350;sections[1].top=40;sections[2].top=400;sections[3].top=700;
for(const fn of listeners.scroll)fn(); runFrame();
assert.equal(progress.getAttribute('aria-current'),'location','scroll spy highlights the section crossing its threshold');
window.scrollY=1200;for(const fn of listeners.scroll)fn();runFrame();
assert.equal(attention.getAttribute('aria-current'),'location','the last section is highlighted at page bottom');
assert.equal(listeners.scroll.size,1);assert.equal(listeners.resize.size,1);
context.renderOutline();
assert.equal(listeners.scroll.size,1,'re-render removes previous scroll listener');
assert.equal(listeners.resize.size,1,'re-render removes previous resize listener');

console.log('outline rail headless checks passed');
