/* Token observations, list-price equivalents and confirmed payments are distinct. */
(() => {
  const root = document.getElementById("costs");
  const $ = id => document.getElementById(id);
  const number = n => n.toLocaleString("en-US");
  const amount = (n, currency) => `<span class="cost-money"><small>${currency}</small> ${n.toLocaleString("en-US",
    {minimumFractionDigits:2, maximumFractionDigits:n > 0 && n < .01 ? 8 : 2})}</span>`;
  const prices = values => Object.entries(values).map(([c,n]) => amount(n,c)).join("") || "未定价";
  const pct = (n,d) => d ? (n / d * 100).toFixed(1) + "%" : "—";
  const dates = (a,b) => a === b ? a : a + " 至 " + b;
  const parts = row => [row.input-row.cached-row.write, row.cached, row.write, row.output];
  const partLabels = ["普通输入", "缓存读取", "缓存写入", "输出"];
  const bands = {standard:"标准", long:"长上下文", peak:"高峰", idle:"空闲"};
  const periods = {today:"今天", week:"近 7 天", month:"本月", last_month:"上月", all:"累计", custom:"自选"};
  const chevron = '<svg viewBox="0 0 20 20" aria-hidden="true"><path d="m7 4 6 6-6 6"/></svg>';
  const plus = '<svg viewBox="0 0 20 20" aria-hidden="true"><path d="M10 3v14M3 10h14"/></svg>';
  let apiPost, showToast, esc, data, scan, editing;
  let range = {period:"month"}, basis = "paid", showAll = false, revision = 0;
  const name = key => esc(data.harnesses[key] || key);
  const links = entry => entry.harnesses.map(name).join("、");
  const kindLabel = kind => kind === "api" ? "API" : "套餐";
  const inRange = e => e.in_cash || e.allocated_cents !== null;
  const switcher = (labels, attr, value) => Object.entries(labels).map(([key,label]) =>
    `<button type="button" data-${attr}="${key}" aria-pressed="${key === value}">${label}</button>`).join("");

  function setup() {
    root.innerHTML = `<div class="cost-tools">
        <div id="cost-presets" class="cost-switch" role="group" aria-label="统计周期">
          ${switcher(periods,"range",range.period)}
        </div>
        <button type="button" class="cost-primary cost-add" data-add disabled>${plus}记账单</button>
      </div>
      <form id="cost-custom" class="cost-dates" hidden>
        <label>开始日<input name="start" type="date" required></label>
        <label>结束日<input name="through" type="date" required></label>
        <button class="cost-secondary">应用</button>
      </form>
      <div class="cost-meta"><span id="cost-window"></span><span id="cost-sync" role="status"></span></div>
      <div id="cost-error" class="cost-warning" role="alert" hidden></div>
      <div id="cost-body"></div>
      <dialog id="cost-editor" aria-labelledby="cost-edit-title"></dialog>`;
    $("cost-custom").onsubmit = event => {
      event.preventDefault();
      range = Object.fromEntries(new FormData(event.target));
      load();
    };
    root.addEventListener("click", onClick);
    window.addEventListener("hashchange", () => {
      if (root.hidden && $("cost-editor").open) $("cost-editor").close();
    });
  }

  function trend(usage) {
    const days = Object.keys(usage.days).sort();
    if (days.length < 2) return "";
    const begin = Date.parse(data.start);
    const length = Math.round((Date.parse(data.through)-begin)/86400000) + 1;
    const stride = Math.ceil(length/40);
    const bins = Array(Math.ceil(length/stride)).fill(0);
    let peak = days[0];
    for (const day of days) {
      const n = usage.days[day];
      bins[Math.floor((Date.parse(day)-begin)/86400000/stride)] += n;
      if (n > usage.days[peak]) peak = day;
    }
    const max = Math.max(...bins, 1);
    const unit = stride === 1 ? "每天" : "每 " + stride + " 天";
    const caption = `单日最高 ${peak.slice(5).replace("-","/")} · ${number(usage.days[peak])}`;
    return `<div class="cost-trend">
        <div class="cost-bars" role="img" aria-label="${unit} Token 用量，${caption}">${bins.map(n=>
          `<i style="height:${n ? Math.max(3,n/max*100) : 0}%" title="${number(n)} Token"></i>`).join("")}</div>
        <small>${unit}一柱 · ${caption}</small>
      </div>`;
  }

  function volume(usage) {
    if (!usage) return `<div class="cost-wait"><progress aria-label="正在汇总用量"></progress>
      <span>正在汇总本机记录…</span><small>首次读取需要一点时间，可以先记账。</small></div>`;
    if (!usage.calls) return '<p class="cost-muted">所选时间内没有读到 Token 记录。</p>';
    const values = parts(usage);
    return `<div class="cost-volume">
        <div><div class="cost-big">${number(usage.tokens)}</div>
          <small>${number(usage.calls)} 次调用 · ${usage.by_harness.length} 个执行端</small></div>
        ${trend(usage)}
      </div>
      <div class="cost-composition" aria-hidden="true">${values.map(n=>`<i style="width:${100*n/(usage.tokens||1)}%"></i>`).join("")}</div>
      <div class="cost-parts">${values.map((n,i)=>`<div><small>${partLabels[i]}</small><b>${number(n)}</b></div>`).join("")}</div>`;
  }

  function estimate(usage) {
    if (!usage || !usage.calls) return '<span class="cost-muted">—</span>';
    return `<div class="cost-estimates">${prices(usage.estimated_cost)}</div>
      <small>按标准单价估算，不计入实付。</small>
      ${usage.unpriced_tokens ? `<p class="cost-warning">${number(usage.unpriced_tokens)} Token 未定价</p>` : ""}`;
  }

  function payments() {
    const groups = Object.entries(data.billing[basis]);
    const allocated = basis === "allocated";
    const empty = data.billing.entries.some(e=>!e.voided) ?
      (allocated ? "所选期间没有对应服务。" : "所选期间没有登记付款。") : "还没有登记账单";
    return `<div class="cost-heading">
      <h2>${allocated ? "本期分摊" : "实付金额"}</h2>
      <div class="cost-switch" role="group" aria-label="费用口径">
        ${switcher({paid:"付款日",allocated:"服务期"},"basis",basis)}</div></div>
      ${groups.map(([currency,totals]) => `<div class="cost-payment">
        <strong>${amount(totals.total/100,currency)}</strong>
        <div>${["api","plan"].map(k=>`<span>${kindLabel(k)}
          ${k in totals ? (totals[k]/100).toLocaleString("en-US",{minimumFractionDigits:2}) : "未登记"}</span>`).join("")}</div>
        ${totals.related_tokens ? `<small>关联 ${number(totals.related_tokens)} Token<br>每百万分摊
          ${amount(totals.total*10000/totals.related_tokens,currency)}</small>` : ""}
      </div>`).join("") || `<div class="cost-no-bill">
        <strong>${empty}</strong>
        <span>${allocated ? "按服务天数分摊已付账单。" : "可登记 API 扣款或套餐，共用只记一笔。"}</span>
        <button type="button" data-add class="cost-text">${plus}登记实付</button></div>`}
      ${groups.length ? `<small>${allocated ? "按服务天数分摊，含起止日。" : "按付款日归集，币种分别合计。"}</small>` : ""}`;
  }

  function tier(r) {
    return `<div class="cost-tier">
      <div><strong>${r.model === "unknown" ? "模型未匹配" : esc(r.model)}</strong>
        <small>${r.rates ? bands[r.band] + " · " : ""}${number(r.calls)} 次 · ${number(r.tokens)} Token</small></div>
      ${parts(r).map((n,i)=>`<div><small>${partLabels[i]}</small>${number(n)}
        ${r.rates ? `<small>× ${r.rates[i]} / 百万</small>` : ""}</div>`).join("")}
      <strong>${r.amount === null ? "未定价" : amount(r.amount, r.currency)}</strong>
    </div>`;
  }

  function sources(usage) {
    if (!usage?.calls) return "";
    const linked = data.billing.entries.filter(e=>e.allocated_cents !== null);
    return `<section class="cost-list">
      <div class="cost-heading"><h2>执行端用量</h2>
        <a href="#token-map" data-from="${data.start}" data-until="${data.through}">Token 热力图 →</a></div>
      <div class="cost-columns cost-labels" aria-hidden="true"><span>执行端</span><span>Token 占比</span>
        <span>输入命中率</span><span>API 等值</span><span>服务期内账单</span></div>
      ${usage.by_harness.map(row => {
        const bills = linked.filter(e=>e.harnesses.includes(row.source));
        const kinds = [...new Set(bills.map(e=>kindLabel(e.kind)))].join("、");
        return `<details data-source-cost="${esc(row.source)}">
          <summary class="cost-columns">
            <strong>${chevron}${name(row.source)}</strong>
            <div class="cost-share"><span>${number(row.tokens)} <small>${pct(row.tokens,usage.tokens)}</small></span>
              <div><i style="width:${row.tokens/(usage.tokens||1)*100}%"></i></div></div>
            <span class="cost-hit"><small>输入命中 </small>${pct(row.cached,row.input)}</span>
            <div class="cost-equivalent">${prices(row.estimated_cost)}</div>
            <span class="cost-link-state">${kinds || "待核对"}${bills.some(e=>e.harnesses.length>1) ? " · 共用" : ""}</span>
          </summary>
          <div class="cost-tiers">${row.tiers.map(tier).join("")}
            ${bills.length ? `<p>关联账单：${bills.map(e=>esc(e.label)).join("、")}</p>` : ""}
          </div></details>`;
      }).join("")}
    </section>`;
  }

  function ledger() {
    const entries = data.billing.entries.filter(e=>showAll || inRange(e));
    return `<div class="cost-heading">
      <h2>账单明细</h2>
      <div class="cost-switch" role="group" aria-label="账单范围">
        ${switcher({current:"本期",all:"全部"},"entries",showAll ? "all" : "current")}
      </div></div>
      ${entries.map(e=>`<button type="button" class="cost-entry" data-edit="${esc(e.id)}">
        <span><strong>${esc(e.label)}${e.voided ? " · 已作废" : ""}</strong>
          <small>${kindLabel(e.kind)} · ${links(e)}${e.harnesses.length>1 ? " 共用" : ""}</small></span>
        <span>${e.paid_on} 付款<small>服务期 ${dates(e.start,e.through)}</small></span>
        <span><strong>${amount(e.cents/100,e.currency)}</strong>
          <small>${e.allocated_cents === null ? "" : "本期分摊 " + amount(e.allocated_cents/100,e.currency)}</small></span>
        ${chevron}
      </button>`).join("") || `<p class="cost-muted">${showAll ? "还没有登记账单。" : "本期没有付款或分摊记录。"}</p>`}`;
  }

  function coverage(usage) {
    const failures = Object.entries(usage?.errors || {});
    return `<details class="cost-info" id="cost-info">
      <summary>${chevron}计价与数据来源</summary>
      <p>按香港时间（UTC+8）统计。Token = 输入 + 输出。输入含缓存读取和写入，输出含已报告的推理。命中率 = 缓存读取 ÷ 输入。</p>
      <p>API 等值使用同一版公开标准文本单价估算，不含工具费、折扣、税费或套餐抵扣。GPT-6 缓存写入按 30 分钟、Claude 按 5 分钟计。对支持长上下文费率的 GPT，单次输入超过 272,000 Token 时整次按长档计算。
      DeepSeek 按北京时间工作日 09–12、14–18 时计高峰，周末及法定节假日除外。未匹配价格的用量仍计入 Token。</p>
      <p class="cost-docs"><a href="https://developers.openai.com/api/docs/pricing" target="_blank" rel="noreferrer">OpenAI</a>
        <a href="https://api-docs.deepseek.com/zh-cn/quick_start/pricing" target="_blank" rel="noreferrer">DeepSeek</a>
        <a href="https://ai.google.dev/gemini-api/docs/pricing" target="_blank" rel="noreferrer">Gemini</a>
        <a href="https://platform.claude.com/docs/en/about-claude/pricing" target="_blank" rel="noreferrer">Claude</a></p>
      <p>实付只汇总已登记账单。共用账单只合计一次。服务期按天分摊，不与付款日金额相加。
        每百万分摊 = 本期分摊金额 ÷ 关联 Token 数 × 100 万。同一币种、同一执行端的服务期重叠时，用量只算一次；无法区分同端内的不同账号。</p>
      <p>执行端：${Object.values(data.harnesses).map(esc).join("、")}。未读到记录不代表从未使用。其他执行端可通过脚本输出 <code>*.hewitt-usage.jsonl</code>，放在运行 Hewitt 的用户目录 <code>~/.hewitt/usage/</code> 后刷新。</p>
      ${failures.length ? `<p class="cost-warning">本次读取跳过的文件或记录：${failures.map(([k,n])=>name(k) + " " + n).join("、")}</p>` : ""}
    </details>`;
  }

  function paint(result) {
    data = result;
    root.querySelector(".cost-add").disabled = false;
    if (data.cache_warning) showToast(data.cache_warning, "err");
    const usage = data.usage;
    const custom = $("cost-custom");
    if (custom.hidden || !custom.elements.start.value) {
      custom.elements.start.value = data.start;
      custom.elements.through.value = data.through;
    }
    custom.elements.start.max = custom.elements.through.max = data.today;
    $("cost-window").textContent = dates(data.start,data.through) + " · HKT";
    const expanded = [...root.querySelectorAll("details[open]")].map(el=>el.dataset.sourceCost || el.id);
    $("cost-body").innerHTML = `<div class="cost-summary">
        <div class="cost-usage">
          <div class="cost-heading"><h2>Token 用量</h2>
            ${usage?.input ? `<span>输入命中率 ${pct(usage.cached,usage.input)}</span>` : ""}</div>
          ${volume(usage)}
        </div>
        <div class="cost-price"><h2>API 等值</h2>${estimate(usage)}</div>
        <div class="cost-pay" id="cost-pay">${payments()}</div>
      </div>
      ${Object.keys(usage?.errors || {}).length ? '<p class="cost-warning">部分记录未读到，汇总可能偏低。请查看下方「计价与数据来源」。</p>' : ""}
      ${sources(usage)}
      ${data.billing.entries.length ? `<section id="cost-ledger">${ledger()}</section>` : ""}
      ${coverage(usage)}`;
    for (const el of root.querySelectorAll("details")) {
      if (expanded.includes(el.dataset.sourceCost || el.id)) el.open = true;
    }
    $("cost-sync").textContent = usage ? "用量更新于 " + new Date(usage.sampled_at*1000).toLocaleString("zh-CN",
      {timeZone:"Asia/Hong_Kong",month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit",hourCycle:"h23"}) : "";
  }

  async function read(query) {
    const response = await fetch("/api/hud/costs?" + new URLSearchParams(query), {cache:"no-store"});
    const json = await response.json();
    if (!response.ok || !json.ok) throw Error(json.error || "读取失败");
    return json.data;
  }

  async function load(force = false) {
    const rev = ++revision;
    const selected = range;
    $("cost-error").hidden = true;
    $("cost-sync").textContent = "读取中…";
    try {
      const initial = await read(selected);
      if (revision !== rev) return;
      paint(initial);
      if (!force && !scan && initial.usage && !initial.usage.preview && Date.now()/1000 - initial.usage.sampled_at < 120) return;
      $("cost-sync").textContent = initial.usage ? "正在更新用量，显示上次结果" : "正在读取本机用量…";
      // Allow date changes and bill entry while a single, possibly slow scan is running.
      scan ??= read({...selected,refresh:force ? "force" : "1"})
        .then(fresh=>({rev,fresh})).finally(()=>{scan = null;});
      const result = await scan;
      if (revision !== rev) return;
      const fresh = result.rev === rev ? result.fresh : await read(range);
      if (revision === rev) paint(fresh);
    } catch (error) {
      if (revision !== rev) return;
      $("cost-sync").textContent = data?.usage ? "更新失败，显示上次结果" : "未完成读取";
      $("cost-error").textContent = error.message + " · 请点右上角刷新重试。";
      $("cost-error").hidden = false;
      root.querySelector(".cost-wait")?.replaceChildren("暂未读到用量");
    }
  }

  function onClick(event) {
    const button = event.target.closest("button");
    if (!button) return;
    const key = button.dataset;
    if (key.range) {
      const custom = key.range === "custom";
      $("cost-custom").hidden = !custom;
      for (const el of $("cost-presets").children) el.setAttribute("aria-pressed", String(el === button));
      if (custom) $("cost-custom").elements.start.focus();
      else {
        range = {period:key.range};
        load();
      }
    }
    if (key.basis) {
      basis = key.basis;
      $("cost-pay").innerHTML = payments();
      $("cost-pay").querySelector("[aria-pressed=true]").focus({preventScroll:true});
    }
    if (key.entries) {
      showAll = key.entries === "all";
      $("cost-ledger").innerHTML = ledger();
      $("cost-ledger").querySelector("[aria-pressed=true]").focus({preventScroll:true});
    }
    if (key.add !== undefined && data) edit();
    if (key.edit) edit(data.billing.entries.find(e=>e.id === key.edit));
  }

  // A monthly or yearly cycle ends the day before the next calendar renewal.
  function periodEnd(start, months) {
    if (!start || !months) return start;
    const day = new Date(start);
    const month = day.getUTCMonth() + months;
    const last = new Date(Date.UTC(day.getUTCFullYear(), month+1, 0)).getUTCDate();
    day.setUTCMonth(month, Math.min(day.getUTCDate(),last));
    day.setUTCDate(day.getUTCDate()-1);
    return day.toISOString().slice(0,10);
  }

  function edit(entry) {
    const dialog = $("cost-editor");
    const paid = entry?.paid_on || data.through;
    const selected = entry?.harnesses || [];
    const known = new Set([...(data.usage?.by_harness || []).map(r=>r.source), ...selected, ...Object.keys(data.harnesses)]);
    const fields = Array.from(known,key=>`<label><input type="checkbox" name="harnesses" value="${esc(key)}"
      ${selected.includes(key) ? "checked" : ""}><span>${name(key)}</span></label>`).join("");
    editing = entry ? {id:entry.id,version:entry.version}
      : {id:crypto.getRandomValues(new Uint32Array(4)).join("-"),version:0};
    dialog.innerHTML = `<form id="cost-form">
      <div class="cost-heading"><h2 id="cost-edit-title">${entry ? "编辑账单" : "登记实付"}</h2>
        <button type="button" class="cost-close" aria-label="关闭账单">×</button></div>
      <div class="cost-fields">
        <div class="cost-kind">
          <label><input type="radio" name="kind" value="plan" ${entry?.kind !== "api" ? "checked" : ""}><span>套餐</span></label>
          <label><input type="radio" name="kind" value="api" ${entry?.kind === "api" ? "checked" : ""}><span>API</span></label>
        </div>
        <label>账单名称<input type="text" name="label" autocomplete="off" maxlength="64" required
          value="${esc(entry?.label || "")}" placeholder="例如：开发工具月费"></label>
        <div class="cost-paid">
          <label>实付金额<input type="text" name="amount" inputmode="decimal" required placeholder="0.00"
            value="${entry ? (entry.cents/100).toFixed(2) : ""}"></label>
          <label>币种<select name="currency">${data.currencies.map(c=>
            `<option ${entry?.currency === c ? "selected" : ""}>${c}</option>`).join("")}</select></label>
          <label>付款日<input name="paid_on" type="date" required value="${paid}" max="${data.today}"></label>
        </div>
        <label>服务期<select name="cycle">
          <option value="1">一个月</option><option value="12">一年</option>
          <option value="0">单日</option><option value="custom" ${entry ? "selected" : ""}>自选起止日</option>
        </select></label>
        <div class="cost-dates">
          <label>开始日<input name="start" type="date" required value="${entry?.start || paid}"></label>
          <label>结束日（含）<input name="through" type="date" required value="${entry?.through || periodEnd(paid,1)}"></label>
        </div>
        <fieldset><legend>关联执行端</legend><small>共用同一笔费用时可多选，金额只记一次。</small>
          <div class="cost-choices">${fields}</div>
          <label>其他执行端 ID<input type="text" name="other" autocomplete="off" maxlength="36" placeholder="例如 dots，可留空"></label>
        </fieldset>
        ${entry ? `<label class="cost-void"><input type="checkbox" name="voided" ${entry.voided ? "checked" : ""}>作废此账单，保留记录并移出合计</label>` : ""}
      </div>
      <div class="cost-save">
        <span role="alert" id="cost-issue"></span>
        <button type="submit" class="cost-primary">${entry ? "保存修改" : "保存账单"}</button>
      </div>
    </form>`;
    const form = $("cost-form");
    const f = form.elements;
    const recalc = () => {
      if (f.cycle.value !== "custom") f.through.value = periodEnd(f.start.value, Number(f.cycle.value));
    };
    form.onchange = e => {
      if (e.target.name === "kind" && !entry && f.cycle.value !== "custom") {
        f.cycle.value = f.kind.value === "api" ? "0" : "1";
      }
      if (e.target === f.paid_on && f.cycle.value !== "custom") f.start.value = f.paid_on.value;
      if (e.target === f.through) f.cycle.value = "custom";
      recalc();
    };
    form.onsubmit = save;
    form.querySelector(".cost-close").onclick = () => dialog.close();
    dialog.showModal();
    form.querySelector(".cost-fields").scrollTop = 0;
  }

  async function save(event) {
    event.preventDefault();
    const form = event.target;
    const dialog = $("cost-editor");
    const formData = new FormData(form);
    const {cycle, other, ...fields} = Object.fromEntries(formData);
    fields.harnesses = formData.getAll("harnesses");
    if (other.trim()) fields.harnesses.push(other.trim().toLowerCase());
    fields.voided = formData.has("voided");
    fields.amount = fields.amount.trim();
    const submit = form.querySelector("button[type=submit]");
    submit.disabled = true;
    $("cost-issue").textContent = "保存中…";
    try {
      const result = await apiPost("save_charge", {...fields,...editing});
      if (form === $("cost-form")) dialog.close();
      showToast(result.voided ? "账单已作废，在全部账单中可恢复。" : "账单已保存");
      showAll = result.voided || (result.paid_on < data.start || result.paid_on > data.through);
      load();
    } catch (error) {
      form.querySelector("[role=alert]").textContent = error.message;
    } finally {
      submit.disabled = false;
    }
  }

  window.HudCosts = {
    open(hud, force) {
      ({apiPost, showToast, esc} = hud);
      if (!$("cost-body")) setup();
      return load(force);
    }
  };
})();
