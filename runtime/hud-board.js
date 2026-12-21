/* Independent reads: a slow queue snapshot never holds the rest of the board. */
(() => {
  const $ = id => document.getElementById(id);
  const esc = value => String(value ?? "").replace(/[&<>"']/g, c =>
    ({"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"})[c]);
  const number = x => Number.isFinite(x) ? x.toLocaleString("zh-CN", {maximumFractionDigits: 2}) : "—";
  const date = ts => new Date(ts * 1000).toLocaleString("zh-CN", {timeZone:"Asia/Hong_Kong",
    month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hour12:false});
  const day = offset => new Date(Date.now() + 8*3600000 + offset*86400000).toISOString().slice(0,10);
  const request = async path => {
    const res = await fetch("/api/hud/" + path, {cache:"no-store"});
    const result = await res.json();
    if (!res.ok || !result.ok) throw Error(path);
    return result.data;
  };
  const itemLink = row => `<button type="button" class="brief-row" ${row.id ?
    'data-inspect="' + esc(row.id) + '"' : 'data-kpi="human_required"'}>
    <span>${esc(row.title)}</span><small>${esc(row.project)}${row.at ? " · " + date(row.at) : ""}</small></button>`;
  const stat = (label, value, note) => `<div><span>${label}</span><b>${value}</b><small>${note}</small></div>`;
  let reading = false;
  async function pulse() {
    if (reading || document.hidden || $("running").hidden) return;
    reading = true;
    try {
      const r = await request("pulse"), m = r.memory;
      const gib = x => x == null ? "—" : number(Math.round(x/102.4)/10) + " GiB";
      $("pulse-time").textContent = date(r.at) + " HKT";
      $("machine").innerHTML =
        stat("近 5 分钟有进展", number(r.progress_items) + " 项", number(r.progress_events) + " 条进展记录") +
        stat("YonCode 输出", r.rate.tps == null ? "—" : number(r.rate.tps) + " tok/s", "5 分钟中位数 · " + number(r.rate.samples) + " 次") +
        stat("可用内存", gib(m?.available), "提交余量 " + gib(m?.commit)) +
        stat("登录暂停", r.login_pause == null ? "未知" : r.login_pause ? "需扫码" : "无",
             "执行状态待核实 " + number(r.slots.unknown || 0));
      $("machine").classList.toggle("paused", r.login_pause === true);
    } catch {
      $("pulse-time").textContent = "运行数据读取失败";
    } finally { reading = false; }
  }
  function overview(snap) {
    const s = snap.summary;
    $("active-status").innerHTML = stat("确认执行", number(s.executing), "待确认 " + number(s.unconfirmed_running)) +
      stat("可立即派工", number(s.dispatch_ready), "阻塞 " + number(s.blocked));
  }
  function history(d) {
    const h = d.history;
    if (!h) return "";
    const notes = h.attempts.map(a => `<li>${date(a.started)} · 第 ${number(a.generation)} 代 · ${esc(a.provider)}
      <b>${esc(a.status)}</b><small>${esc(a.session)}</small></li>`).join("");
    const evidence = h.evidence.map(e => `<li>${date(e.created)} · ${esc(e.adapter)} · ${esc(e.trace_status)}
      <small>工具调用 ${number(e.tool_call_count)} · 错误 ${number(e.error_count)}</small></li>`).join("");
    return `<section class="delivery-trail"><h4>${esc(d.task_title)}</h4>
      ${d.goal && d.goal !== d.task_title ? '<details><summary>原始目标</summary><p>' + esc(d.goal) + '</p></details>' : ""}
      ${h.reviews.map(r => '<p>交付复核 · ' + esc(r.verdict) + ' · ' + date(r.updated) + '</p>').join("")}
      ${notes ? '<details><summary>执行会话 · ' + h.attempts.length + '</summary><ol>' + notes + '</ol></details>' : ""}
      ${evidence ? '<details><summary>执行证据 · ' + h.evidence.length + '</summary><ol>' + evidence + '</ol></details>' : ""}
      </section>`;
  }
  window.HudBoard = {overview, history, pulse};
  const ratio = (n,d) => d ? n/d : null;
  const pct = x => x == null ? "—" : number(x * 100) + "%";
  const elapsed = x => x == null ? "—" : x >= 3600 ? number(x/3600) + " 小时" : number(x/60) + " 分钟";
  const measures = [
    ["完成工作项", x => x.completed, number],
    ["独立验收", x => x.accepted, number],
    ["首次领取后验收占比", x => x.first, pct],
    ["完成历时中位数", x => x.median, elapsed],
    ["每个验收项 Token", x => x.unit, number],
    ["每百万 Token 验收项", x => x.yield, number],
    ["重复检索会话占比", x => ratio(x.strategy.repeats, x.strategy.searches), pct],
    ["标准路径使用率", x => ratio(x.strategy.hits, x.strategy.routes), pct]
  ];
  const period = p => p.start.slice(5) + " 至 " + p.end.slice(5);
  const routes = {ui:"模板配置",script:"前端脚本",workflow:"审批步骤",kit:"Ego Kit",handbook:"Handbook",knowledge:"已有路径",native:"原生工具"};
  let version = 0, mode = "day", harness, selectedDay, dailySeries;
  let routesOpen = false;
  const dateInput = $("compare-end");
  const moveDay = (date, n) => new Date(Date.parse(date) + n * 86400000).toISOString().slice(0,10);
  const seconds = n => n == null ? "—" : number(n/1000) + " s";
  function delta(a,b,fmt) {
    if (!Number.isFinite(a) || !Number.isFinite(b)) return "—";
    const diff = b-a;
    if (!diff) return "0";
    return (diff > 0 ? "+" : "−") +
      (fmt === pct ? number(Math.abs(diff)*100) + " pp" : fmt(Math.abs(diff)));
  }
  function compactMetric(label, before, after, fmt, tone="", trend="") {
    const change = delta(before,after,fmt).replace(" pp", " 个百分点");
    const content = `<span>${label}</span><strong>${fmt(after)}</strong>
      <span>${trend ? "前日" : "上期"} ${fmt(before)}</span><span class="${tone}">变化 ${change}</span>`;
    return trend
      ? `<details class="metric-trend"><summary class="metric-pair">${content}</summary>${trend}</details>`
      : `<div class="metric-pair">${content}</div>`;
  }
  function showDays(days) {
    const current = days.at(-1), prior = days.at(-2);
    const agent = harness || days.slice().reverse().map(x=>Object.keys(x.tools)[0]).find(Boolean);
    const tool = key => row => row.tools[agent]?.[key];
    const rows = [
      ["工具调用", tool("calls"), number],
      ["确认失败", tool("failures"), number, -1],
      ["失败率", tool("tool_failure_rate"), pct, -1],
      ["结果未知", tool("unknown"), number, -1],
      ["精确重复调用", tool("exact_repeat_calls"), number, -1],
      ["调用耗时 P95", tool("p95_call_to_output_ms"), seconds, -1],
      measures[0], measures[1], ["待验收", x=>x.pending, number],
      [...measures[2],1], ["验收历时中位数", x=>x.median, elapsed, -1],
      measures[4], measures[5], [...measures[6],-1], [...measures[7],1],
    ];
    const dateLabel = x => x.date.slice(5) + (x.partial ? " *" : "");
    const renderRow = ([label,read,fmt,better]) => {
      const values = days.map(read);
      const peak = Math.max(0,...values.filter(Number.isFinite));
      const before = values.at(-2), after = values.at(-1);
      const direction = better && Number.isFinite(before) && Number.isFinite(after) ? Math.sign(after-before)*better : 0;
      const tone = direction>0 ? "gain" : direction<0 ? "loss" : "";
      const share = v => Number.isFinite(v) && peak ? v/peak*100 : 0;
      const cells = values.map(v => `<td style="--share:${share(v)}%">${fmt(v)}</td>`).join("");
      const trend = days.map((day,i) => `<button type="button" data-compare-date="${day.date}">
        ${dateLabel(day)}<i style="--share:${share(values[i])}%"></i>${fmt(values[i])}</button>`).join("");
      return {
        row: `<tr><th scope="row">${label}</th>${cells}<td class="${tone}">${delta(before,after,fmt)}</td></tr>`,
        compact: compactMetric(label,before,after,fmt,tone,trend)
      };
    };
    const header = days.map(x=>`<th><button type="button" data-compare-date="${x.date}" title="${x.date}">${dateLabel(x)}</button></th>`).join("");
    const paths = Object.keys(routes).filter(key=>days.some(x=>x.strategy.paths[key]?.[1]))
      .map(key=>[routes[key], x=>ratio(...(x.strategy.paths[key]||[])), pct, 1]);
    const missing = days.filter(x=>!x.available).map(x=>x.date.slice(5));
    const anchor = dateLabel(current) + " 对比 " + dateLabel(prior);
    const note = [agent && esc(agent), anchor, days.some(x=>x.partial) && "* 当日未结束",
      missing.length && "无日志报告："+missing.join("、")].filter(Boolean).join(" · ");
    const table = list => {
      const metrics = list.map(renderRow);
      return `<div class="board-scroll day-series"><table><thead><tr><th>指标</th>${header}<th>较前日</th></tr></thead>
        <tbody>${metrics.map(m=>m.row).join("")}</tbody></table></div>
        <div class="compact-series">${metrics.map(m=>m.compact).join("")}</div>`;
    };
    const pathTable = paths.length ? `<details id="route-trends"><summary>各路径使用率</summary>${table(paths)}</details>` : "";
    $("comparison").innerHTML = `<small>${note}</small>${table(rows)}${pathTable}`;
    const align = box => { box.scrollLeft = box.scrollWidth; };
    align($("comparison").querySelector(".day-series"));
    const panel = $("route-trends");
    if (panel) {
      panel.ontoggle = () => {
        if (!panel.isConnected) return;
        routesOpen = panel.open;
        if (routesOpen) align(panel.querySelector(".day-series"));
      };
      panel.open = routesOpen;
    }
  }
  function updateControls() {
    dateInput.max = mode==="day" ? day(0) : day(-1);
    $("compare-next").disabled = dateInput.value >= dateInput.max;
    for (const b of document.querySelectorAll("[data-compare-mode]")) {
      b.setAttribute("aria-pressed",b.dataset.compareMode === mode);
    }
  }
  async function compare() {
    updateControls();
    const end = dateInput.value, ticket = ++version;
    routesOpen = $("route-trends")?.open ?? routesOpen;
    if (!end || end > dateInput.max) {
      $("comparison").textContent = "请选择有效日期。";
      return;
    }
    $("comparison").textContent = mode==="day" ? "正在读取每日评估…" : "正在对比两周数据…";
    try {
      const data = await request("comparison?period="+mode+"&date="+end);
      if (ticket !== version) return;
      if (mode==="day") {
        dailySeries = data;
        showDays(data);
        return;
      }
      const [a,b] = data;
      const s = b.strategy;
      const compact = measures.map(([label,read,fmt]) => compactMetric(label,read(a),read(b),fmt)).join("");
      const rows = measures.map(([label, read, fmt]) => {
        const old = read(a), current = read(b);
        return `<tr><th scope="row">${label}</th><td>${fmt(old)}</td><td>${fmt(current)}</td><td>${delta(old,current,fmt)}</td></tr>`;
      }).join("");
      const findings = [];
      if (s.repeats) findings.push(`${s.searches} 个检索会话中，${s.repeats} 个重复检索。`);
      if (s.missed.length) findings.push("未使用标准路径最多：" + s.missed.map(([id,n]) => esc(routes[id] || id) + " " + n + " 次").join("、") + "。");
      if (s.calls.calls) findings.push(`日志覆盖 ${s.reports} 天 · 工具调用 ${number(s.calls.calls)}，精确重复 ${number(s.calls.exact_repeat_calls)}，失败 ${number(s.calls.failures)}。`);
      $("comparison").innerHTML = `<div class="compare-grid"><div class="board-scroll"><table><thead><tr>
        <th>指标</th><th>${period(a)}</th><th>${period(b)}</th><th>变化</th></tr></thead><tbody>${rows}</tbody></table></div>
        <div class="compact-series"><small>本期 ${period(b)}<br>上期 ${period(a)}</small>${compact}</div>
        <div class="findings"><h3>本期改进线索</h3>${findings.map(t => "<p>"+t+"</p>").join("") || "暂无可比较样本"}
        <small>策略样本：前期 ${a.strategy.days} 天 · 本期 ${s.days} 天<br>完整 Token 样本：前期 ${a.covered} 项 · 本期 ${b.covered} 项</small></div></div>`;
    } catch {
      if (ticket === version) $("comparison").textContent = "对比数据读取失败，请刷新。";
    }
  }

  $("improvement-log").ontoggle = async () => {
    const target = $("improvement-entries");
    if (!$("improvement-log").open || target.children.length || target.dataset.loading) return;
    target.dataset.loading = "1";
    try {
      const entries = await request("improvements");
      target.innerHTML = entries.map(row => {
        const end = new Date(Date.parse(row.date) + 6 * 86400000).toISOString().slice(0,10);
        const ready = row.date <= day(0);
        return `<button type="button" class="brief-row" data-week="${end}" data-commit-day="${row.date}" ${ready ? "" : "disabled"}>
          <span>${esc(row.title)}</span><small>${row.date} · ${esc(row.commit)} · ${ready ? "查看对比" : "观察中"}</small></button>`;
      }).join("") || "当前版本没有 Git 记录";
    } catch { target.textContent = "工具改进记录暂不可读"; }
    finally { delete target.dataset.loading; }
  };
  $("improvement-entries").onclick = event => {
    const pick = event.target.closest("[data-week]");
    if (!pick || pick.disabled) return;
    if (mode==="week" && pick.dataset.week > day(-1)) mode = "day";
    updateControls();
    chooseDate(mode==="day" ? pick.dataset.commitDay : pick.dataset.week, pick.querySelector("span").textContent);
    $("improvements").scrollIntoView({block:"start"});
  };
  let groups, readingChanges = false;
  const value = x => x === true ? "是" : x === false ? "否" : x == null || x === "" ? "—" : esc(x);
  function filterChanges() {
    const query = $("diff-search").value.trim().toLowerCase();
    const kind = $("diff-kind").value;
    const matches = groups.filter(g => (!kind || g.kind === kind) &&
      (!query || [g.object,g.file,g.commit,...g.rows.flat()].join(" ").toLowerCase().includes(query)));
    $("diff-count").textContent = matches.length + " 组";
    $("diff-list").innerHTML = matches.map(g => `<details><summary>${g.date} · ${esc(g.object)} <b>${g.rows.length} 处</b></summary>
      <small>${esc(g.commit)} · ${esc(g.file)}</small>
      <div class="board-scroll"><table><thead><tr><th>配置项</th><th>变更前</th><th>变更后</th></tr></thead>
      <tbody>${g.rows.map(row => "<tr>" + row.map(v=>"<td>"+value(v)+"</td>").join("") + "</tr>").join("")}</tbody></table></div>
      ${g.links.length ? "<h3>引用此快照的工作项</h3>" + g.links.map(itemLink).join("") : ""}
      </details>`).join("") || "没有匹配的配置变更";
  }
  async function changes() {
    if (readingChanges) return;
    readingChanges = true;
    $("diff-list").textContent = "正在读取已提交的配置快照…";
    try {
      groups = await request("changes");
      filterChanges();
    } catch { $("diff-list").textContent = "配置快照暂不可读"; }
    finally { readingChanges = false; }
  }
  $("diff-review").ontoggle = () => { if ($("diff-review").open && !groups) changes(); };
  $("diff-kind").onchange = $("diff-search").oninput = () => { if (groups) filterChanges(); };
  if ($("diff-review").open) changes();
  if ($("improvement-log").open) $("improvement-log").ontoggle();
  function chooseDate(date, title="") {
    if (!date || date > dateInput.max) {
      dateInput.value = selectedDay || day(-1);
      updateControls();
      return;
    }
    dateInput.value = date;
    $("comparison-anchor").textContent = title;
    updateControls();
    if (mode==="day" && selectedDay!==date) {
      routesOpen = $("route-trends")?.open ?? routesOpen;
      $("comparison").textContent = "正在读取每日评估…";
      ++version;
      $("eval-overview").dispatchEvent(new CustomEvent("choose-date", {detail:date}));
    } else compare();
  }
  $("eval-overview").addEventListener("evaluated", event => {
    const {date, id} = event.detail;
    const changed = date!==selectedDay;
    selectedDay = date;
    harness = id;
    if (mode!=="day") return;
    if (dateInput.value!==date) $("comparison-anchor").textContent = "";
    dateInput.value = date;
    if (!changed && dailySeries?.at(-1).date===date && !event.detail.refresh) showDays(dailySeries);
    else compare();
  });
  $("comparison").onclick = event => {
    const button = event.target.closest("[data-compare-date]");
    if (button) chooseDate(button.dataset.compareDate);
  };
  document.querySelectorAll("[data-compare-mode]").forEach(button => {
    button.onclick = () => {
      mode = button.dataset.compareMode;
      updateControls();
      chooseDate(mode==="day" ? selectedDay||day(-1) : day(-1));
    };
  });
  $("compare-prev").onclick = () => chooseDate(moveDay(dateInput.value, -1));
  $("compare-next").onclick = () => chooseDate(moveDay(dateInput.value, 1));
  dateInput.onchange = () => chooseDate(dateInput.value);
  dateInput.value = day(-1);
  updateControls();
  $("refresh-btn").addEventListener("click", () => {
    pulse();
    if ($("analysis").hidden) return;
    if (mode==="week" && !$("improvements").closest("[data-report]").hidden) compare();
    groups = null;
    if (!$("diff-review").hidden && $("diff-review").open) changes();
  });
  setInterval(pulse, 30000);
})();
