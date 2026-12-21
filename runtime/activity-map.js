/* Civil dates are HKT. Calendar math uses UTC to avoid the viewer's timezone. */
(() => {
  const root = document.getElementById("activity-map");
  const harnesses = {all:"全部执行端", codex:"Codex", yoncode:"YonCode", dsh:"DSH",
    dots:"Dots", antigravity:"Antigravity", claude:"Claude", yonbuddy:"YonBuddy"};
  const measures = {time:"活跃时间", turns:"轮数", tokens:"Token"};
  const families = {all:"全部模型", astra:"Astra", sol:"Sol", deepseek:"DeepSeek", gemini:"Gemini",
    opus:"Opus", sonnet:"Sonnet", haiku:"Haiku", terra:"Terra", luna:"Luna", gpt:"GPT", unknown:"未标注"};
  const range = n => Array.from({length:n}, (_,i) => i);
  const iso = d => d.toISOString().slice(0,10);
  const shift = (d,n) => iso(new Date(Date.parse(d) + n*86400000));
  const weekdays = Array.from("一二三四五六日");
  const monday = d => (new Date(d).getUTCDay()+6)%7;
  const pad = n => String(n).padStart(2,"0");
  const clock = () => new Date(Date.now()+8*3600000).toISOString().slice(0,13);
  let now = clock(), today = now.slice(0,10);
  let anchor = new URLSearchParams(location.search).get("date");
  if (!/^\d{4}-\d\d-\d\d$/.test(anchor) || !Number.isFinite(Date.parse(anchor)) || anchor > today) anchor = today;
  let period = "month", harness = "all", metric = "all", selected, agents, busy = false;
  let measure = "time";
  const modelView = () => harness !== "all";
  const data = () => measure === "time" ? agents : agents[measure];
  const source = () => modelView() ? data().models[harness] : data();
  const labels = () => modelView() ? families : harnesses;
  const first = key => source().first[key]?.slice(0,10);
  const read = (date,key) => source()[date.length>10 ? "hours" : "days"][date]?.[key] ?? 0;
  const options = (names,series) => Object.keys(names).filter(key=>key==="all" || series.first[key]);
  const available = () => options(labels(),source());
  const unit = () => measure==="time" ? "分钟" : measure==="tokens" ? "Token" : "轮";
  const format = n => measure==="time" && n>=60 ? Math.floor(n/60)+" 小时"+(n%60?" "+n%60+" 分":"") : integer(n)+" "+unit();
  const costs = document.createElement("section");
  costs.className = "card-block usage-cost";
  costs.id = "usage-cost";
  root.after(costs);
  costs.hidden = true;
  const compact = new Intl.NumberFormat("en",{notation:"compact",maximumSignificantDigits:3});
  const integer = n => n.toLocaleString("en-US");
  const money = (n,currency) => n.toLocaleString("en-US",{style:"currency",currency,
    maximumFractionDigits:n>0&&n<0.01?6:2});
  const bands = {peak:"高峰", idle:"空闲", standard:"标准", long:"长上下文"};
  const modelNames = {
    "gemini-4-carbon": "Gemini 4 Carbon",
    "gemini-4-neon": "Gemini 4 Neon",
    "gemini-4-hydrogen": "Gemini 4 Hydrogen",
    "claude-opus-5-5": "Opus 5.5",
  };
  const modelLabel = r => {
    const base = modelNames[r.model] || r.model;
    return base + (r.band === "standard" ? "" : " · " + bands[r.band]);
  };
  const vendorLabel = list => {
    const vendors = {gemini:"Gemini", claude:"Claude", gpt:"OpenAI", deepseek:"DeepSeek"};
    return [...new Set(list.map(r=>vendors[r.model.split("-")[0]]).filter(Boolean))].join(" · ") || "未定价";
  };
  let lifetime = false, focusHour, focusDay;
  function tokenSeries(rows) {
    const series = () => ({hours:{},days:{},first:{}});
    const totals = {...series(),models:{}};
    for (const row of rows) {
      const {hour,source,family,input,output,cached,write,rates} = row;
      harnesses[source] ??= source;
      const model = totals.models[source] ??= series();
      row.tokens = input+output;
      row.parts = [input-cached-write,cached,write,output];
      if (row.amount === undefined) row.amount = rates ? row.parts.reduce((n,v,i)=>n+v*rates[i],0)/1e6 : null;
      for (const [s,k] of [[totals,source],[model,family]]) {
        for (const key of ["all",k]) {
          if (!s.first[key] || hour<s.first[key]) s.first[key]=hour;
          for (const map of [s.hours[hour]??={},s.days[hour.slice(0,10)]??={}])
            map[key]=(map[key]||0)+row.tokens;
        }
      }
    }
    return totals;
  }
  function drawCosts(start,end,caption) {
    const open=costs.querySelector("details")?.open;
    const scope=lifetime?"累计":focusHour?focusHour.replace("T"," ")+":00":caption;
    const rows=agents.usage.filter(r=>(harness==="all"||r.source===harness) &&
      (metric==="all"||r.family===metric) &&
      (lifetime || (focusHour ? r.hour===focusHour : r.hour>=start && r.hour.slice(0,10)<=end)));
    const sum=(list,key)=>list.reduce((n,r)=>n+r[key],0);
    const breakdown=[];
    const order=[...new Set(["yoncode","codex","dsh","antigravity",...rows.map(r=>r.source)])];
    const cards=order.map(key=>{
      const list=rows.filter(r=>r.source===key);
      if (!list.length) return "";
      const priced=list.filter(r=>r.rates);
      const currencies=[...new Set(priced.map(r=>r.currency))].sort();
      const hits=sum(list,"cached"), input=sum(list,"input"), output=sum(list,"output");
      const count=input+output, unknown=count-sum(priced,"tokens");
      const groups=new Map();
      for (const r of priced) {
        const id=r.model+" · "+bands[r.band];
        if (!groups.has(id)) groups.set(id,[]);
        groups.get(id).push(r);
      }
      const lines=Array.from(groups,([id,group])=>{
        const rates=group[0].rates;
        const parts=rates.map((rate,i)=>{
          const n=group.reduce((v,r)=>v+r.parts[i],0);
          return n?'<td>'+integer(n)+'<small>× '+rate+' / 百万</small></td>':"<td>—</td>";
        });
        const price=money(sum(group,"amount"),group[0].currency);
        breakdown.push('<tr><th>'+(harnesses[key]||key)+'<small>'+id+'</small></th>'+parts.join("")+'<td>'+price+'</td></tr>');
        const label=modelLabel(group[0]);
        return '<div><span>'+label+' · '+compact.format(sum(group,"tokens"))+'</span><b>'+price+'</b></div>';
      });
      const price=currencies.map(currency=>money(sum(priced.filter(r=>r.currency===currency),"amount"),currency)).join("<br>")||"—";
      return `<article data-cost="${key}">
        <div><strong>${harnesses[key]||key}</strong><span>${vendorLabel(list)}</span></div>
        <strong>${price}</strong>
        <p>${integer(count)} Token</p>
        <div class="token-bar" title="缓存命中 / 其余输入 / 输出">
          <i style="width:${100*hits/(count||1)}%"></i><i style="width:${100*(input-hits)/(count||1)}%"></i></div>
        <div><span>输入 ${compact.format(input)} · 输出 ${compact.format(output)}</span><span>命中 ${input?(hits/input*100).toFixed(1):0}%</span></div>
        ${lines.join("")}${unknown?`<div>未定价 ${integer(unknown)} Token</div>`:""}</article>`;
    }).join("");
    costs.innerHTML=`<header><h2>成本统计</h2><span>API 等值 · ${scope} · ${integer(sum(rows,"tokens"))} Token</span>
      <a href="#costs">查看用量与实付 →</a>
      <div class="heat-measures"><button data-life="0" aria-pressed="${!lifetime}">所选时段</button><button data-life="1" aria-pressed="${lifetime}">累计</button></div></header>
      <div class="cost-cards">${cards||"所选范围暂无 Token 记录"}</div>
      ${breakdown.length?`<details ${open?"open":""}><summary>计价明细</summary>
        <p>北京时间周一至周五 09–12、14–18 点为高峰，法定节假日除外。空闲时段半价。
        <a href="https://api-docs.deepseek.com/zh-cn/quick_start/pricing">DeepSeek 分时价</a> ·
        <a href="https://developers.openai.com/api/docs/pricing">OpenAI 标准价</a> ·
        <a href="https://ai.google.dev/gemini-api/docs/pricing">Gemini API 标准价</a> ·
        <a href="https://docs.anthropic.com/en/docs/about-claude/pricing">Anthropic 标准价</a></p>
        <div><table><thead><tr><th>模型与时段</th><th>普通输入</th><th>缓存读取</th><th>缓存写入</th><th>输出</th><th>等值</th></tr></thead>
        <tbody>${breakdown.join("")}</tbody></table></div></details>`:""}`;
  }
  costs.onclick=e=>{
    if (e.target.dataset.life==null) return;
    lifetime=e.target.dataset.life==="1";
    focusHour=null;
    draw();
  };
  function syncFilters() {
    if (modelView() && !data().first[harness]) harness = "all";
    if (!available().includes(metric)) metric = "all";
  }
  function dates(offset=0) {
    if (period==="day") return [shift(anchor,offset)];
    if (period==="week") return range(7).map(i=>shift(anchor,7*offset+i-monday(anchor)));
    const date = new Date(anchor);
    const year = period==="year";
    const start = new Date(Date.UTC(date.getUTCFullYear()+(year?offset:0),year?0:date.getUTCMonth()+offset,1));
    const end = new Date(start);
    end.setUTCMonth(start.getUTCMonth()+(year?12:1));
    return range((end-start)/86400000).map(i=>shift(iso(start),i));
  }
  const sum = (days,key) => days.reduce((total,d)=>total+read(d,key),0);
  function detail(d) {
    const keys = available();
    return d.replace("T"," ")+(d.length>10?":00":"")+" · "+
      keys.filter(k=>first(k) && d.slice(0,10)>=first(k)).map(k=>
        labels()[k]+" "+format(read(d,k))).join(" / ");
  }
  function showDetail(bin) {
    const note = root.querySelector(".map-note");
    if (measure !== "tokens" || modelView()) {
      note.textContent = detail(bin);
      return;
    }
    note.textContent = bin.replace("T"," ") + (bin.length>10 ? ":00" : "") + " · ";
    for (const key of available()) {
      if (!first(key) || bin.slice(0,10) < first(key)) continue;
      const text = harnesses[key] + " " + format(read(bin,key));
      if (key === "all") {
        note.append(text);
        continue;
      }
      const button = document.createElement("button");
      button.type = "button";
      button.dataset.source = key;
      button.dataset.costBin = bin;
      button.textContent = text;
      button.title = "查看该时段成本";
      note.append(" / ", button);
    }
  }
  function draw() {
    const days=dates(), start=days[0], end=days.at(-1);
    const hourly=period==="day", annual=period==="year", weekly=period==="week";
    const bins=hourly ? range(24).map(i=>start+"T"+pad(i)) : days;
    const keys=weekly && metric==="all" ? available() : [metric];
    const peak=Math.max(1,...bins.map(d=>read(d,metric)));
    const known=(d,k)=>first(k) && d.slice(0,10)>=first(k) && d<=now;
    const caption=annual?start.slice(0,4)+" 年":hourly?start:weekly?start+" — "+end:start.slice(0,7);
    const hasData=days.some(d=>known(d,metric));
    const total=hasData?format(sum(days,metric)):"暂无记录";
    function cell(d,k,text) {
      const n=read(d,k);
      const level=measure==="tokens"?Math.ceil(4*Math.sqrt(n/peak)):n?Math.ceil(4*Math.log1p(n)/Math.log1p(peak)):0;
      if (!known(d,k)) return `<span class="absent" title="${d>now?"尚未发生":"暂无记录"}">${text}</span>`;
      const label=detail(d);
      const value=measure==="tokens"?compact.format(n):n;
      const inner=annual?"":hourly||weekly?value:`<small>${text}</small><b>${value}</b>`;
      const attrs=`class="heat-${level}" title="${label}" aria-label="${label}" data-bin="${d}"`;
      const pressed = hourly ? focusHour === d : (focusDay || selected) === d;
      return `<button type="button" aria-pressed="${pressed}" ${attrs}>${inner}</button>`;
    }
    let grid;
    if (hourly) {
      grid = [0,6,12,18].map(offset=>`<div class="hour-grid">${range(6).map(i=>`<span>${pad(i+offset)}</span>`).join("")}
        ${bins.slice(offset,offset+6).map(d=>cell(d,metric,"·")).join("")}</div>`).join("");
    } else if (weekly) {
      grid = `<div class="week-grid"><span></span>${days.map((d,i)=>`<span>周${weekdays[i]}<br>${d.slice(5)}</span>`).join("")}
        ${keys.map(k=>`${measure==="tokens" && !modelView() && k!=="all"
          ? `<button type="button" class="row-label" data-source="${k}">${labels()[k]}</button>`
          : `<span class="row-label">${labels()[k]}</span>`}${days.map(d=>cell(d,k,"·")).join("")}`).join("")}</div>`;
    } else if (annual) {
      const count=Math.ceil((monday(start)+days.length)/7);
      const cols=range(count).map(i=>{
        const d=shift(start,i*7-monday(start));
        const label=range(7).map(j=>shift(d,j)).find(x=>x>=start&&x<=end&&x.endsWith("-01"));
        return `<span>${label?Number(label.slice(5,7))+"月":""}</span>`+range(7).map(j=>{
          const key=shift(d,j);
          return key<start||key>end?"<span></span>":cell(key,metric,"");
        }).join("");
      }).join("");
      grid=`<div class="year-grid" style="--weeks:${count}"><span></span>${weekdays.map(w=>"<span>"+w+"</span>").join("")}${cols}</div>`;
    } else {
      grid=`<div class="month-grid">${weekdays.map(w=>"<span>周"+w+"</span>").join("")}
        ${"<span></span>".repeat(monday(start))}${days.map(d=>cell(d,metric,Number(d.slice(8)))).join("")}</div>`;
    }
    const option=(key,label,current)=>`<option value="${key}" ${key===current?"selected":""}>${label}</option>`;
    const errors=Object.keys(agents.errors).map(k=>harnesses[k]).filter(Boolean);
    root.classList.toggle("annual",annual);
    root.classList.toggle("token-view",measure==="tokens");
    if (!hourly || !focusHour?.startsWith(start)) focusHour=null;
    drawCosts(start,end,caption);
    root.innerHTML=`<div class="map-head"><h2>活跃热力图</h2>
      <div>${Object.entries({day:"天",week:"周",month:"月",year:"年"}).map(([k,label])=>
        `<button type="button" data-period="${k}" aria-pressed="${k===period}">${label}</button>`).join("")}</div></div>
      <div class="map-filters">
        <div class="heat-measures" role="group" aria-label="统计指标">
          ${Object.entries(measures).map(([key,name])=>`<button type="button" data-measure="${key}" aria-pressed="${measure===key}">${name}</button>`).join("")}
        </div>
        <label>Harness<select id="heat-harness">
          <optgroup label="执行端">${options(harnesses,data()).map(k=>option(k,harnesses[k],harness)).join("")}</optgroup>
        </select></label>
        <label>模型<select id="heat-model" ${modelView()?"":"disabled"}>
          ${(modelView()?available():["all"]).map(k=>option(k,families[k],metric)).join("")}
        </select></label>
      </div>
      <div class="period-nav"><button data-move="-1" aria-label="上一期">‹</button><strong>${caption}</strong>
        <button data-move="1" aria-label="下一期" ${end>=today?"disabled":""}>›</button><button data-move="0">今天</button><span>HKT</span></div>
      <div class="map-total"><b>${total}</b><span>${hourly?"按小时":"按天"} · ${unit()}</span>
        <span class="heat-scale">少 ${range(5).map(i=>`<i class="heat-${i}"></i>`).join("")} 多</span></div>
      <div class="activity-scroll">${grid}</div>
      ${!weekly?`<div class="agent-totals">${available().slice(1).map(k=>
        `<button data-source="${k}" aria-pressed="${k===metric}">${labels()[k]} <b>${days.some(d=>known(d,k))?format(sum(days,k)):"—"}</b></button>`).join("")}</div>`:""}
      <div class="map-note" role="status"></div>${errors.length?`<small>${errors.join("、")} 部分记录不可读</small>`:""}`;
    const day = focusDay || selected;
    const focus = hourly ? focusHour || start+(start===today?now.slice(10):"T00")
      : day && days.includes(day) ? day : end>today ? today : end;
    if (known(focus,metric)) showDetail(focus);
    if (annual) root.querySelector(".activity-scroll").scrollLeft=Math.max(0,(days.indexOf(focus)/7-9)*17);
  }
  function chooseHarness(key) {
    harness = key;
    metric = "all";
    const showCost = measure === "tokens" && key !== "all";
    if (showCost) lifetime = false;
    draw();
    if (showCost) costs.scrollIntoView({block:"start"});
  }
  root.onchange=e=>{
    if (e.target.id==="heat-harness") chooseHarness(e.target.value);
    if (e.target.id==="heat-model") {
      metric=e.target.value;
      draw();
    }
  };
  root.onclick=e=>{
    const button=e.target.closest("button");
    if (!button) return;
    const {period:next,move,source:key,bin}=button.dataset;
    if (button.dataset.measure) {
      measure=button.dataset.measure;
      syncFilters();
      draw();
      return;
    }
    if (bin) {
      root.querySelectorAll("[data-bin][aria-pressed]").forEach(b=>b.setAttribute("aria-pressed","false"));
      showDetail(bin);
      if (period !== "day") {
        focusDay = bin;
        root.querySelectorAll(`[data-bin="${bin}"]`).forEach(b=>b.setAttribute("aria-pressed","true"));
        return;
      }
      focusHour=focusHour===bin?null:bin;
      button.setAttribute("aria-pressed",String(Boolean(focusHour)));
      lifetime=false;
      drawCosts(anchor,anchor,anchor);
      return;
    }
    if (key) {
      if (button.dataset.costBin) {
        const stamp = button.dataset.costBin;
        period = "day";
        anchor = focusDay = stamp.slice(0,10);
        focusHour = stamp.length > 10 ? stamp : null;
      }
      if (!modelView()) return chooseHarness(key);
      metric = key===metric ? "all" : key;
    }
    if (next) {
      if (focusDay) anchor = focusDay;
      period=next;
    }
    if (move!=null) {
      focusDay = null;
      const target=Number(move)?dates(Number(move))[0]:today;
      anchor=target>today?today:target;
    }
    draw();
  };
  root.onmouseover=root.onfocusin=e=>{
    const cell=e.target.closest("[data-bin]");
    if (cell) showDetail(cell.dataset.bin);
  };
  root.onmouseout=e=>{
    if (!e.target.closest("[data-bin]") || e.relatedTarget?.closest?.("[data-bin]")) return;
    const pinned = period === "day" ? focusHour : focusDay;
    if (pinned && first(metric) && pinned.slice(0,10) >= first(metric)) showDetail(pinned);
  };
  root.addEventListener("select-day",e=>{
    if (selected && e.detail!==selected) {
      anchor=e.detail;
      focusDay=null;
    }
    selected=e.detail;
    if (agents) draw();
  });
  async function get(name) {
    const res=await fetch("/api/evaluation/"+name,{cache:"no-store"});
    const json=await res.json();
    if (!res.ok||!json.ok) throw Error(name);
    return json.data;
  }
  async function refresh(reuse = false) {
    if (busy) return;
    busy=true;
    const initial = !agents;
    try {
      const combined=await get(reuse ? "agents?reuse=1" : "agents");
      Object.assign(harnesses,combined.harness_names);
      combined.tokens=tokenSeries(combined.usage);
      now=combined.now;
      if (anchor===today) anchor=now.slice(0,10);
      today=now.slice(0,10);
      agents=combined;
      syncFilters();
      draw();
      costs.hidden = false;
      if (initial && location.hash === "#usage-cost") costs.scrollIntoView({block:"start"});
    } catch {
      if (agents) root.querySelector(".map-note").textContent="更新失败，显示上次记录";
      else root.textContent="活动数据暂不可用，请刷新重试";
    } finally {busy=false;}
  }
  function openTokens() {
    measure = "tokens";
    harness = metric = "all";
    lifetime = false;
    focusHour = null;
    const link = document.getElementById("costs")?.querySelector("[data-until]");
    if (link) {
      const {from,until} = link.dataset;
      anchor = selected = until;
      period = from === until ? "day" : from.slice(0,7) === until.slice(0,7) ? "month" : "year";
    }
    if (agents) draw();
    refresh(true);
  }
  root.addEventListener("show-tokens", openTokens);
  if (location.hash === "#token-map") openTokens();
  else refresh(true);
  const refreshVisible = () => { if (!document.hidden && !root.closest("[hidden]")) refresh(); };
  setInterval(refreshVisible, 300000);
  document.getElementById("refresh-btn")?.addEventListener("click",refreshVisible);
})();
