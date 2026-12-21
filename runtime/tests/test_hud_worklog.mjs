import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";

const script = readFileSync(new URL("../hud-worklog.js",import.meta.url),"utf8");
const html = readFileSync(new URL("../hud.html",import.meta.url),"utf8");
const shell = readFileSync(new URL("../hud-ui.js",import.meta.url),"utf8");
assert.match(html,/href="#worklog" data-chart="worklog"/);
assert.match(shell,/class="worklog-jump" href="#worklog"/);
assert.match(html,/data-report="worklog" data-src="\/hud-worklog.js"/);

const nodes = new Map();
const element = id=>{
  if (!nodes.has(id)) nodes.set(id,{hidden:false,innerHTML:"",textContent:"",value:"",dataset:{},
    querySelector:element,querySelectorAll:()=>[],focus(){}});
  return nodes.get(id);
};
const pending = [],writes = [];
const context = vm.createContext({
  document:{getElementById:element},window:{},location:{search:"?date=2025-12-14"},URLSearchParams,
  fetch:url=>new Promise(resolve=>pending.push({url,send:data=>resolve({ok:true,json:async()=>({ok:true,data})})})),
});
const mount = "  window.HudWorklog = {";
assert.ok(script.includes(mount));
vm.runInContext(script.replace(mount,'  window.ui = {click,adjust,seconds};\n'+mount),context);
const {HudWorklog,ui} = context.window;
const hud = {esc:v=>String(v).replaceAll("<","&lt;"),apiPost:async(action,args)=>writes.push({action,args}),showToast(){}};
const day = "2025-12-14";
const t = "2025-12-14T09:00:00+08:00";
const later = "2025-12-14T09:02:00+08:00";
const avg = {mean_ms:null,total_ms:null,samples:0};
const row = {
  id:"thread-1234", choice:"auto",title:"<script>example",match:"SAMPLE 项目目录",outcome:"修复",status:"solved",
  solved_at:later, started_at:t, solve_ms:120000, today_check_ms:null, today_follow_up_ms:null, check_ms:null,
  events:[{id:"turn",start:t,end:later,state:"complete",outcome:"修复",solution:true,
    phases:[{phase:"solve",at:t,reason:"用户提问",duration_ms:120000}]}],
};
const data = {
  date:day, today:day, sampled_at:Date.now()/1000, skipped:0, source_available:true, rows:[row],
  trend:[{date:"2025-12-13",solved:0},{date:day,solved:1}],
  summary:{solved:1,sessions:1,active:{mean_ms:120000,total_ms:120000,samples:1},
    solve:{...avg,mean_ms:120000,samples:1},check:avg,follow_up:avg},
};
const body = ()=>element("journal-report").innerHTML;
const first = HudWorklog.open(hud);
const call = pending.shift();
assert.match(call.url,/date=2025-12-14/);
call.send(data);
await first;
assert.match(body(),/1<span> 个问题/);
assert.match(body(),/2 分 0 秒/);
assert.match(body(),/每会话平均 2 分 0 秒/);
assert.match(body(),/平均验收用时[^]*?—[^]*?无独立计时/);
assert.match(body(),/计入解决 · 修复/);
assert.match(body(),/&lt;script>/);
assert.doesNotMatch(body(),/<script>/);
assert.match(element("journal-export").href,/format=csv&date=2025-12-14/);
assert.equal(writes.length,0);
assert.equal(ui.seconds(null),"—");
assert.equal(ui.seconds(300),"1 秒");

await ui.click({target:{closest:()=>({dataset:{list:"check"}})}});
assert.match(element("journal-items").innerHTML,/没有匹配/);
const adjustment=ui.adjust({preventDefault(){},target:{
  dataset:{session:row.id},elements:{choice:{value:"exclude"}},querySelector:element}});
await new Promise(resolve=>setImmediate(resolve));
assert.deepEqual(JSON.parse(JSON.stringify(writes)),[
  {action:"worklog_count",args:{id:row.id,choice:"exclude",expected:"auto"}},
]);
const empty = {...data, rows:[],last_solved:"2025-12-13",summary:{...data.summary,solved:0,sessions:0,solve:avg}};
pending.shift().send(empty);
await adjustment;
assert.match(body(),/查看 12-13 的解决记录/);
assert.equal(element("journal-export").hidden,true);

// Opening another day or refreshing must prevent a stale response from replacing the newer count.
const older=HudWorklog.open(hud);
const newer=HudWorklog.open(hud,true);
const a=pending.shift(),b=pending.shift();
assert.match(b.url,/refresh=1/);
b.send(data);await newer;
a.send(empty);await older;
assert.match(body(),/计入解决 · 修复/);
console.log("SAMPLE worklog: independent timing, trace labels, optional personal adjustment and stale read checks passed");
