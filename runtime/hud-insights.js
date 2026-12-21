/* One date for settlement, evaluation and PR activity. Live task/context
   counters have their own clocks and never follow the historical picker. */
(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const escape = v => String(v ?? "").replace(/[&<>"']/g, c =>
    ({"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"})[c]);
  const num = n => Number.isFinite(n) ? n.toLocaleString("en-US") : "—";
  const duration = seconds => {
    if (!Number.isFinite(seconds)) return "—";
    if (seconds < 1) return seconds > 0 ? "不足 1 秒" : "0 秒";
    const n = Math.round(seconds);
    return [[Math.floor(n / 86400), "天"], [Math.floor(n / 3600) % 24, "小时"],
      [Math.floor(n / 60) % 60, "分"], [n % 60, "秒"]]
      .filter(([value]) => value).slice(0, 2).map(([value, unit]) => value + " " + unit).join(" ");
  };
  const ratio = (a, b) => Number.isFinite(a) && b > 0 ? (100 * a / b).toFixed(1) + "%" : "—";
  const short = n => {
    if (!Number.isFinite(n)) return "—";
    for (const [divisor, unit] of [[1e9,"B"], [1e6,"M"], [1e3,"K"]]) {
      if (n >= divisor) return +(n / divisor).toFixed(2) + unit;
    }
    return num(n);
  };
  const clock = sec => sec ? new Date(sec * 1000).toLocaleTimeString("zh-CN",
    {timeZone: "Asia/Hong_Kong", hour: "2-digit", minute: "2-digit", hour12: false}) : "—";
  const hkt = time => new Date(new Date(time).getTime() + 8 * 3600000).toISOString().slice(0, 10);
  const offset = (day, by) => new Date(Date.parse(day) + by * 86400000).toISOString().slice(0, 10);
  const tools = {hewitt: "Hewitt", billion: "Billion Context", browser: "Browser AI MCP"};
  const lanes = {yoncode: "YonCode", dsh: "DSH"};
  const glyph = {
    hewitt: "M4 4v16M20 4v16M4 12h4l3-6 2 12 3-6h4",
    billion: "M3 7l9-4 9 4-9 4zM3 12l9 4 9-4M3 17l9 4 9-4",
    browser: "M3 4h18v16H3zM3 9h18M6 6.5h.5M9 6.5h.5M10 12l-2 2 2 2M14 12l2 2-2 2",
    pr: "M6 8v8M8 5a2 2 0 1 1-4 0 2 2 0 1 1 4 0M8 19a2 2 0 1 1-4 0 2 2 0 1 1 4 0M20 19a2 2 0 1 1-4 0 2 2 0 1 1 4 0M18 16V9q0-4-4-4h-2M14 2l-3 3 3 3",
  };
  const icon = name => `<svg aria-hidden="true" viewBox="0 0 24 24"><path d="${glyph[name]}"/></svg>`;
  const data = {};
  const inflight = new Map();
  let today = hkt(Date.now()), selected = today, lane = "all";
  let prFilter = "day", prLimit = 5, selectedHour = null;
  const daily = ["usage", "hewitt", "review", "report", "browser"];
  const sources = [...daily, "context", "prs"];
  const payload = source => data[source]?.data;
  const freshness = source => {
    const record = data[source];
    if (!record) return "读取中…";
    if (record.state === "stale") return `更新失败，上次成功 ${clock(record.as_of)} HKT`;
    if (record.state === "unavailable") return "数据暂不可用";
    return "";
  };
  const empty = text => `<p class="empty-note">${escape(text)}</p>`;
  const chevron = '<svg class="chevron" aria-hidden="true" viewBox="0 0 24 24"><path d="m9 6 6 6-6 6"/></svg>';

  function dateControls() {
    $("day-picker").max = today;
    $("day-picker").value = selected;
    $("day-scope").textContent = selected === today ? "HKT · 今日累计" : "HKT · 按日统计";
    document.querySelector('[data-date-step="1"]').disabled = selected >= today;
    document.querySelectorAll("[data-day]").forEach(b => {
      const day = b.dataset.day === "today" ? today : offset(today, -1);
      b.setAttribute("aria-pressed", day === selected);
    });
  }

  function setDay(day) {
    if (!day || day > today || day === selected) { dateControls(); return; }
    selected = day;
    selectedHour = null;
    for (const source of daily) delete data[source];
    prFilter = "day";
    prLimit = 5;
    dateControls();
    if ($("insight-dialog").open) $("insight-dialog").close();
    renderUsage();
    renderReviews();
    renderPRs();
    renderLog();
    daily.forEach(load);
  }

  async function load(source) {
    const day = selected;
    const dated = daily.includes(source);
    const key = dated ? day : "*";
    if (inflight.get(source)?.key === key) return;
    inflight.get(source)?.controller.abort();
    const controller = new AbortController();
    inflight.set(source, {controller, key});
    const timeout = setTimeout(() => controller.abort(), 25000);
    try {
      const url = `/api/hud/insights?source=${source}` + (dated ? `&date=${day}` : "");
      const res = await fetch(url, {cache: "no-store", signal: controller.signal});
      const json = await res.json();
      if (!res.ok || !json.ok || (dated && json.data.date !== day)) throw new Error("source");
      if (controller !== inflight.get(source)?.controller) return;
      data[source] = json.data;
    } catch {
      if (controller !== inflight.get(source)?.controller) return;
      data[source] = data[source]?.as_of ? {...data[source], state: "stale"} : {state: "unavailable"};
    } finally {
      clearTimeout(timeout);
      if (controller === inflight.get(source)?.controller) inflight.delete(source);
    }
    if (source === "usage") renderUsage();
    if (source === "context") renderContext();
    if (source === "prs") renderPRs();
    if (source === "report") renderLog();
    if (source !== "context" && source !== "report") renderReviews();
    const dialog = $("insight-dialog");
    const active = dialog.dataset.view;
    if (dialog.open && (active === source || (active === "billion" && source === "usage") ||
      (tools[active] && (source === "prs" || source === "review")))) showView(active, true);
  }

  function aggregate(filter) {
    const rows = Object.entries(payload("usage") || {}).filter(([id]) => filter === "all" || filter === id);
    const sources = rows.filter(([, r]) => r.state === "ok");
    const covered = sources.map(([, r]) => r);
    const missing = rows.filter(([, r]) => r.state !== "ok").map(([id, r]) =>
      lanes[id] + ({empty: " 无结算样本", missing: " 未接入", unavailable: " 暂不可读"})[r.state]);
    const notice = [freshness("usage"), ...missing].filter(Boolean).join(" · ");
    if (!covered.length) return {notice};
    const sum = records => Object.fromEntries(Object.keys(records[0]).map(k =>
      [k, records.reduce((n, item) => n + item[k], 0)]));
    const total = sum(covered.map(r => r.total));
    const hours = covered[0].hours.map((_, i) => sum(covered.map(r => r.hours[i])));
    const sessions = covered.reduce((n, r) => n + r.sessions, 0);
    const invalid = covered.reduce((n, r) => n + r.invalid, 0);
    const gap = total.output_samples < total.samples || total.cache_samples < total.samples || invalid;
    const comparable = !invalid && total.samples === total.output_samples &&
      covered.every(r => Number.isFinite(r.previous_tokens));
    const previous = comparable ? covered.reduce((sum, r) => sum + r.previous_tokens, 0) : null;
    const latest = Math.max(...covered.map(r => r.last_ms));
    const only = filter === "all" && sources.length === 1 ? lanes[sources[0][0]] : "";
    return {total, hours, sessions, previous, latest, only,
      notice: [notice, gap ? "部分样本缺少计量" : ""].filter(Boolean).join(" · ")};
  }

  function hourLabel(hour, index) {
    const label = String(index).padStart(2, "0") + ":00";
    return hour.samples ? `${label} · 输入 ${num(hour.input)} · 输出 ${num(hour.output_samples ? hour.output : null)} · 命中 ${ratio(hour.cached, hour.cache_input)}`
      : `${label} · 无结算样本`;
  }

  function renderUsage() {
    const {total, hours, previous, latest, only, notice} = aggregate(lane);
    const root = $("token-usage");
    if (!total) {
      root.innerHTML = `<div class="no-samples">${empty(notice || "暂无用量记录")}</div>`;
      return;
    }
    const amount = total.input + total.output;
    const delta = previous > 0 ? (amount - previous) / previous * 100 : null;
    const comparison = delta == null ? "" : `<span>${only} 较${selected === today ? "昨日同期" : "前一天"}
      <b>${delta > 0 ? "+" : ""}${delta.toFixed(1)}%</b></span>`;
    const peak = Math.max(...hours.map(h => h.input + h.output), 1);
    const elapsed = selected === today ? Number(clock(data.usage.as_of).slice(0, 2)) : 23;
    const bars = hours.map((h, i) => {
      const size = 100 * (h.input + h.output) / peak;
      const cached = 100 * h.cached / peak;
      const label = hourLabel(h, i);
      return `<button type="button" data-hour="${i}" aria-pressed="${selectedHour === i}" aria-label="${label}" ${i > elapsed ? "disabled" : ""}>
        <span class="column" style="height:${size}%"><span style="height:${size ? 100 * cached / size : 0}%"></span></span>
      </button>`;
    }).join("");
    root.innerHTML = `
      <div class="usage-head">
        <button class="total-link" type="button" data-view="usage" title="查看逐项统计">
          <b>${num(amount)}</b><span>Tokens ${chevron}</span>
        </button>
        <span class="hit-rate"><strong>${ratio(total.cached, total.cache_input)}</strong> 缓存命中</span>
      </div>
      <div class="usage-breakdown">
        <span>输入 <b>${short(total.input)}</b></span><span>输出 <b>${short(total.output_samples ? total.output : null)}</b></span>
        <span>已缓存 <b>${short(total.cache_samples ? total.cached : null)}</b></span>
        <span>折叠 <b>${num(total.folds)}</b></span>
      </div>
      <div class="usage-benchmark">${comparison}<span>最近结算 ${clock(latest / 1000)} HKT</span></div>
      <div class="histogram" aria-label="每小时 Token 用量，HKT">
        <div class="scale"><span>${short(peak)}</span><span>${short(Math.round(peak/2))}</span><span>0</span></div>
        <div class="bars">${bars}</div>
        <div class="ticks"><span>00</span><span>04</span><span>08</span><span>12</span><span>16</span><span>20</span><span>24</span></div>
      </div>
      <div class="chart-legend" id="chart-legend">
        <span class="legend-key">缓存输入</span><span class="legend-key rest">其他输入与输出</span>
        <span class="chart-notice">${escape(notice || "每小时 · HKT")}</span>
      </div>`;
    if (selectedHour !== null) inspectHour(selectedHour);
  }

  function inspectHour(index) {
    const legend = $("chart-legend");
    if (!legend) return;
    if (!legend.dataset.normal) legend.dataset.normal = legend.innerHTML;
    if (index == null) legend.innerHTML = legend.dataset.normal;
    else legend.textContent = hourLabel(aggregate(lane).hours[index], index);
    $("token-usage").querySelectorAll("[data-hour]").forEach(b => b.setAttribute("aria-pressed", Number(b.dataset.hour) === index));
  }

  function renderContext() {
    const current = payload("context");
    const root = $("context-link");
    if (!current) { root.textContent = "实时上下文 · " + freshness("context"); return; }
    const rows = Object.entries(lanes).map(([id, label]) => {
      const live = current[id];
      const top = live.sessions[0];
      const status = live.instances ? `${live.sessions.length} 会话` : live.unreachable ? "代理未响应" : "未发现代理";
      return `<span><b>${label}</b> ${status}${top ? ` · 最大 ${top.estimate ? "≈" : ""}${short(top.tokens)}${top.window && top.tokens != null ? " (" + ratio(top.tokens,top.window) + ")" : ""}` : ""}</span>`;
    });
    root.innerHTML = `<span class="live-label">${escape(freshness("context") || "实时上下文")}</span>${rows.join("")}${chevron}`;
  }

  function renderLog() {
    const report = payload("report");
    let title = "运行日志";
    if (!report) title += " · " + freshness("report");
    else if (report.available) {
      const summary = report.harnesses.map(h => `${h.id === "codex" ? "Codex" : h.id} ${num(h.calls)} 次调用`).join(" · ");
      title += " · " + (summary || "无分端样本");
    } else title += report.latest ? ` · 最近报告 ${report.latest}` : " · 当日暂无报告";
    if (report && freshness("report")) title += " · " + freshness("report");
    $("log-report").innerHTML = `<span>${escape(title)}</span>${chevron}`;
  }

  function metrics(tool) {
    if (tool === "billion") {
      const {total, sessions, notice} = aggregate("all");
      if (!total) return notice;
      return `${num(sessions)} 个会话 · ${num(total.samples)} 次结算 · 命中率 ${ratio(total.cached, total.cache_input)}`;
    }
    const row = payload(tool);
    if (!row) return freshness(tool) || "当日没有样本";
    if (tool === "browser") {
      if (!row.total) return "当日没有执行样本";
      return `${num(row.total)} 次执行 · ${num(row.states.failed || 0)} 失败 · ${num(row.states.unknown || 0)} 未知`;
    }
    return `${num(row.completed_items)} 项完成记录 · ${num(row.accepted_items)} 项独立验收`;
  }

  function dayFinding(tool) {
    const row = payload(tool);
    if (tool === "hewitt" && row) return `仅声明完成 ${num(row.asserted_completions)} 项，统计截止时待核验 ${num(row.needs_verification_items)} 项。`;
    if (tool === "browser" && row?.timed) return `P95 耗时 ${+(row.p95_ms / 1000).toFixed(2)} 秒，基于 ${num(row.timed)} 次已结束执行。`;
    if (tool === "billion") {
      const {total, notice} = aggregate("all");
      if (total) return `已缓存输入 ${short(total.cache_samples ? total.cached : null)} Token，折叠 ${num(total.folds)} 次。` + notice;
    }
    return "没有足够的记录形成判断。";
  }

  const projects = () => payload("prs")?.projects ?? {};
  const dayEvent = r => [["合并", r.mergedAt], ["关闭", r.closedAt], ["创建", r.createdAt], ["更新", r.updatedAt]]
    .find(([, t]) => t && hkt(t) === selected);
  const changesOnDay = r => !!dayEvent(r);
  const status = p => p.state === "MERGED" ? "已合并" : p.state === "CLOSED" ? "已关闭" : p.isDraft ? "草稿" : "开放中";
  const ciLabel = p => ({SUCCESS:"通过", FAILURE:"未通过", ERROR:"错误", PENDING:"进行中", EXPECTED:"等待中"})[p.ci] || "无记录";
  const reviewLabel = p => ({APPROVED:"已批准", CHANGES_REQUESTED:"要求修改", REVIEW_REQUIRED:"待评审"})[p.reviewDecision] || "无决定";
  const linked = (id, n) => projects()[id]?.items.find(item => item.number === n);

  function renderReviews() {
    const notes = payload("review") || {};
    const count = Object.keys(notes).length;
    $("reviews-meta").textContent = freshness("review") || (count ? `${count} 项有复盘记录` : "按运行记录统计");
    for (const [id, label] of Object.entries(tools)) {
      const note = notes[id];
      const pr = note?.prs?.[0];
      const exact = linked(id, pr);
      const changed = projects()[id]?.items.filter(changesOnDay).length;
      const related = pr ? `#${pr} ${exact ? status(exact) : "关联 PR"}${note.prs.length > 1 ? " +" + (note.prs.length - 1) : ""}`
        : changed ? `${changed} 个 PR 有变更` : "";
      const stale = freshness(id === "billion" ? "usage" : id);
      const button = $("review-" + id);
      button.innerHTML = `<span class="tool-icon ${id}">${icon(id)}</span>
        <span class="tool-text"><span class="tool-line"><strong>${label}</strong>
        ${related ? `<span class="pr-ref">${escape(related)}</span>` : ""}</span>
        <span class="tool-metrics">${escape(metrics(id))}</span>
        <span class="tool-result">${escape(stale && data[id === "billion" ? "usage" : id]?.state === "stale" ? stale : note?.finding || dayFinding(id))}</span></span>${chevron}`;
    }
  }

  function prRow(id, pr, byDay = false) {
    const project = projects()[id];
    const url = `https://github.com/${payload("prs").owner}/${project.repo}/pull/${pr.number}`;
    const checkClass = pr.ci === "SUCCESS" ? "good" : ["ERROR","FAILURE"].includes(pr.ci) ? "bad" : "";
    const [event, when] = byDay ? dayEvent(pr) : ["", pr.updatedAt];
    const date = hkt(when);
    const time = event ? `${event} ${clock(Date.parse(when) / 1000)}` :
      date === today ? clock(Date.parse(when) / 1000) : date.slice(5);
    const ended = pr.mergedAt || pr.closedAt || pr.updatedAt;
    return `<details class="change-row" data-change="${id}-${pr.number}">
      <summary>
        <span class="pr-glyph ${pr.state.toLowerCase()}">${icon("pr")}</span>
        <span class="change-text"><span class="change-meta">${tools[id]} <b>#${pr.number}</b>
          <span class="pr-state ${pr.state.toLowerCase()}">${status(pr)}</span>
          <span class="${checkClass}">${pr.ci ? "CI " + ciLabel(pr) : ""}</span>
          <time datetime="${escape(when)}">${time}</time>
        </span><strong>${escape(pr.title)}</strong></span>${chevron}
      </summary>
      <div class="change-body">
        <span>目标分支 <b>${escape(pr.baseRefName)}</b></span>
        <span>评审：${reviewLabel(pr)}</span>
        <span>检查：${ciLabel(pr)}</span>
        <span>创建：${hkt(pr.createdAt)}</span>
        <span>${pr.mergedAt ? "合并" : pr.closedAt ? "关闭" : "更新"}：${hkt(ended)} ${clock(Date.parse(ended)/1000)} HKT</span>
        <a href="${escape(url)}" target="_blank" rel="noreferrer">GitHub ↗</a>
      </div></details>`;
  }

  function renderPRs() {
    const root = $("pr-list");
    const project = $("pr-project").value;
    const groups = Object.entries(projects()).filter(([id]) => project === "all" || id === project);
    const rows = groups.flatMap(([id, r]) => (r?.items || []).map(pr => ({id, pr})));
    const tabs = {
      day: rows.filter(({pr}) => changesOnDay(pr)),
      open: rows.filter(({pr}) => pr.state === "OPEN"),
      merged: rows.filter(({pr}) => pr.state === "MERGED"),
      all: rows,
    };
    const eventTime = pr => Date.parse(prFilter === "day" ? dayEvent(pr)[1] : pr.updatedAt);
    const current = tabs[prFilter].sort((a, b) => eventTime(b.pr) - eventTime(a.pr));
    const absent = groups.filter(([, p]) => !p).map(([id]) => tools[id]);
    const partial = groups.some(([, p]) => p && p.total > p.items.length);
    const available = groups.some(([, p]) => p);
    $("pr-count").textContent = available ? String(current.length) : "—";
    $("pr-tabs").querySelectorAll("button").forEach(btn => {
      btn.setAttribute("aria-pressed", btn.dataset.pr === prFilter);
      if (!btn.dataset.label) btn.dataset.label = btn.textContent;
      btn.textContent = btn.dataset.label + (available ? " " + num(tabs[btn.dataset.pr].length) : "");
    });
    const opened = new Set([...root.querySelectorAll("details[open]")].map(el => el.dataset.change));
    root.innerHTML = current.length ? current.slice(0, prLimit).map(({id, pr}) => prRow(id, pr, prFilter === "day")).join("") :
      empty(available ? "当前范围内没有 PR。" : freshness("prs") || "暂时无法读取仓库。");
    root.querySelectorAll("details").forEach(el => { if (opened.has(el.dataset.change)) el.open = true; });
    $("pr-more").hidden = current.length <= prLimit;
    const area = prFilter === "day" ? selected.slice(5) + " 创建、关闭、合并或最近更新" : "按最近更新排序";
    $("pr-meta").textContent = [
      freshness("prs") || "同步于 " + clock(data.prs.as_of) + " HKT",
      available ? area : "", partial ? "每库仅最近 100 条" : "", absent.length ? absent.join("、") + " 不可读" : "",
    ].filter(Boolean).join(" · ");
  }

  function facts(entries) {
    return `<dl class="facts">${entries.map(([k,v]) => `<div><dt>${escape(k)}</dt><dd>${escape(v)}</dd></div>`).join("")}</dl>`;
  }

  function tokenFacts(filter) {
    const {total, sessions, notice, previous, latest, only} = aggregate(filter);
    return (total ? facts([
      ["已记录 Token", num(total.input + total.output)], ["结算次数", num(total.samples)],
      ["输入 Token", num(total.input)], ["输出 Token", num(total.output_samples ? total.output : null)],
      ["其中已缓存输入", num(total.cache_samples ? total.cached : null)],
      ["缓存命中率", ratio(total.cached, total.cache_input)],
      ["缓存可计量输入", num(total.cache_samples ? total.cache_input : null)],
      ["缓存 / 输出样本", num(total.cache_samples) + " / " + num(total.output_samples)],
      ["会话数", num(sessions)], ["折叠事件", num(total.folds)],
      [`${only}${selected === today ? "昨日同期" : "前一天"} Token`, num(previous)],
      ["最近结算 · HKT", clock(latest / 1000)],
    ]) : "") + (notice ? empty(notice) : "");
  }

  function contextDetail() {
    const ctx = payload("context");
    if (!ctx) return empty(freshness("context"));
    const memory = ctx.memory;
    const pressure = memory && Math.abs(Date.now()/1000 - memory.sampled_at) < 60 && ctx.yoncode.instances ?
      "<h3>YonCode 常驻代理 · " + clock(memory.sampled_at) + " HKT</h3>" + facts([
        ["进程私有提交", num(memory.private_mib) + " MiB"], ["系统可用内存", num(memory.available_mib) + " MiB"],
        ["系统剩余可提交", num(memory.commit_free_mib) + " MiB"]]) : "";
    return (freshness("context") ? empty(freshness("context")) : "") + pressure +
      Object.entries(lanes).map(([id,label]) => {
        const row = ctx[id];
        return `<h3>${label} · ${row.instances ? row.instances + " 个代理在线" : row.unreachable ? "代理未响应" : "未发现代理"}</h3>` +
          row.sessions.map((s, i) => {
            const pct = ratio(s.tokens, s.window);
            const meter = pct === "—" ? "" : `<meter min="0" max="${s.window}" value="${s.tokens}"
              aria-label="会话 ${i+1} 上下文占比"></meter>`;
            return `<div class="pressure-line"><span>会话 ${i+1}</span>
              <span>${s.estimate ? "≈ " : ""}${num(s.tokens)} / ${num(s.window)}</span>
              <b>${pct}</b><span>${num(s.requests)} 请求 · ${num(s.blocks)} 折叠</span>
              ${meter}
            </div>`;
          }).join("");
      }).join("") + empty("按当前上下文从大到小排列。≈ 表示估算，仅列在线代理可读的会话；历史结算仍在日报中。");
  }

  function evidence(id) {
    if (id === "billion") return tokenFacts("all") +
      empty("结算量按输入 + 输出计算。缓存已包含在输入中；命中率仅以有缓存报告的输入为分母。");
    const row = payload(id);
    if (!row) return empty(freshness(id) || "当日暂无样本。");
    if (id === "hewitt") {
      return facts([
        ["记录完成", num(row.completed_items)], ["独立验收", num(row.accepted_items)],
        ["仅声明完成", num(row.asserted_completions)], ["首次领取即验收", num(row.first_claim_accepted_items)],
        ["截止时待核验", num(row.needs_verification_items)],
        ["验收周期中位数", duration(row.lifetime.p50)],
      ]) + empty(`独立验收取自验证器或独立回读。周期从首次记录算到验收，共 ${num(row.lifetime.samples)} 个计时样本。待核验是截止时的存量。`);
    }
    const verdict = row.verdicts;
    const count = Object.values(verdict).reduce((sum, v) => sum + v, 0);
    return facts([
      ["执行成功", num(row.states.succeeded || 0)], ["执行失败", num(row.states.failed || 0)],
      ["结果未知", num(row.states.unknown || 0)], ["运行 / 排队", num(row.states.running || 0) + " / " + num(row.states.queued || 0)],
      ["P50 耗时", row.timed ? num(row.p50_ms) + " ms" : "—"],
      ["P95 耗时", row.timed ? num(row.p95_ms) + " ms" : "—"],
      ["计时样本", num(row.timed)], ["当日独立评审", num(count)],
    ]) + empty("按执行开始时间分组，状态以最新回读为准。计时取有起止时间的执行。独立评审按提交时间另计。") +
      (count ? facts([["评审通过", num(verdict.pass || 0)], ["未通过", num(verdict.fail || 0)],
        ["证据不足", num(verdict.insufficient_evidence || 0)]]) : "");
  }

  function toolDetail(id) {
    const note = payload("review")?.[id];
    const reviews = note ? `<p class="finding">${escape(note.finding)}</p>
        <p><b>下一步</b>　${escape(note.next)}</p><small>依据：${escape(note.source)}</small>` :
      empty(freshness("review") || "当天没有单独的复盘记录，以下为运行统计。");
    const related = note?.prs?.length ? note.prs.map(n => {
      const row = linked(id, n);
      return row ? prRow(id, row) : empty(`关联 PR #${n} · 状态未取到`);
    }).join("") : "";
    const others = (projects()[id]?.items || []).filter(pr => changesOnDay(pr) && !note?.prs?.includes(pr.number));
    const src = id === "billion" ? "usage" : id;
    return reviews + `<h3>当日实测 · ${escape(freshness(src) || "同步于 " + clock(data[src]?.as_of) + " HKT")}</h3>` +
      evidence(id) + (id === "billion" ? '<button type="button" class="inline-link" data-view="usage">按运行端查看用量 ›</button>' : "") +
      (related ? "<h3>复盘关联的 PR</h3>" + related : "") +
      (others.length ? "<h3>同日仓库动态</h3>" + others.map(pr => prRow(id, pr, true)).join("") : "") +
      (freshness("prs") ? empty("GitHub · " + freshness("prs")) : "");
  }

  function logDetail() {
    const report = payload("report");
    if (!report) return empty(freshness("report"));
    if (!report.available) return empty("所选日期暂无日志报告。三项工具统计从各自的本机记录独立读取。") +
      (report.latest ? `<button class="inline-link" data-report-day="${escape(report.latest)}">切到 ${escape(report.latest)} 查看报告 ›</button>` : "");
    const rows = report.harnesses.map(h => `<h3>${escape(h.id === "codex" ? "Codex" : h.id)} · ${num(h.sessions)} 个会话</h3>` + facts([
      ["工具调用", num(h.calls)], ["失败 / 未知", num(h.failures) + " / " + num(h.unknown)],
      ["输入 Token", num(h.tokens.input_tokens)], ["其中已缓存", num(h.tokens.cached_input_tokens)],
      ["输出 Token", num(h.tokens.output_tokens)], ["计量覆盖", ({partial:"部分", complete:"完整"})[h.coverage] || "未覆盖"],
    ])).join("");
    const generated = report.generated ? `${report.generated.slice(0,10)} ${clock(Date.parse(report.generated)/1000)} HKT` : "—";
    return empty(`${report.window === "complete" ? "完整日期窗口" : "部分日期窗口"} · 生成于 ${generated}`) +
      (rows || empty("此报告未包含分端统计。")) + empty("仅统计完整落在当日的用量区间。与代理结算口径不同，不相加。");
  }

  function showView(id, updating = false) {
    const dialog = $("insight-dialog");
    const content = $("insight-content");
    dialog.dataset.view = id;
    $("insight-scope").textContent = id === "context" ? "实时快照 · " + clock(data.context?.as_of) + " HKT" : selected + " · HKT";
    $("insight-title").textContent = tools[id] || {usage: "Token 结算明细", context:"当前上下文", report:"运行日志报告"}[id];
    let body;
    if (id === "context") body = contextDetail();
    else if (id === "usage") body = Object.entries(lanes).map(([key,label]) =>
      `<h3>${label}</h3>${tokenFacts(key)}`).join("") + empty("仅计代理结算事件，不重复计入分叉会话继承的记录。输入已含缓存；无样本不表示没有使用。");
    else if (id === "report") body = logDetail();
    else body = toolDetail(id);
    const scroll = updating ? content.scrollTop : 0;
    const open = new Set(updating ? [...content.querySelectorAll(".change-row[open]")].map(el => el.dataset.change) : []);
    content.innerHTML = body;
    content.querySelectorAll(".change-row").forEach(el => { if (open.has(el.dataset.change)) el.open = true; });
    content.scrollTop = scroll;
    if (!dialog.open) dialog.showModal();
  }

  function refresh(force = false) {
    if (document.hidden && !force) return;
    const next = hkt(Date.now());
    if (today !== next) {
      const follow = today === selected;
      today = next;
      if (follow) setDay(today);
      else dateControls();
    }
    for (const src of sources) {
      const interval = ({context:20, usage:60, hewitt:120, browser:300, prs:300, review:60, report:120})[src];
      if (force || !data[src]?.as_of || Date.now()/1000 - data[src].as_of >= interval) load(src);
    }
  }

  $("tool-reviews").innerHTML = Object.keys(tools).map(id =>
    `<button type="button" class="review-row" id="review-${id}" data-view="${id}"></button>`).join("");
  $("day-picker").addEventListener("change", event => setDay(event.target.value));
  $("pr-project").addEventListener("change", () => { prLimit = 5; renderPRs(); });
  $("pr-more").addEventListener("click", () => { prLimit += 10; renderPRs(); });
  $("insight-close").addEventListener("click", () => $("insight-dialog").close());
  $("insight-dialog").addEventListener("click", event => {
    if (event.target === $("insight-dialog")) $("insight-dialog").close();
  });
  document.addEventListener("click", async event => {
    const btn = event.target.closest("button");
    if (!btn) return;
    const d = btn.dataset;
    if (d.dateStep) setDay(offset(selected, Number(d.dateStep)));
    if (d.day) setDay(d.day === "today" ? today : offset(today, -1));
    if (d.lane) {
      lane = d.lane;
      selectedHour = null;
      $("lane-toggle").querySelectorAll("button").forEach(b => b.setAttribute("aria-pressed", b.dataset.lane === lane));
      renderUsage();
    }
    if (d.hour != null) {
      selectedHour = selectedHour === Number(d.hour) ? null : Number(d.hour);
      inspectHour(selectedHour);
    }
    if (d.pr) { prFilter = d.pr; prLimit = 5; renderPRs(); }
    if (d.view) showView(d.view);
    if (d.reportDay) {
      setDay(d.reportDay);
      showView("report");
    }
  });
  for (const type of ["pointerover", "focusin"]) $("token-usage").addEventListener(type, event => {
    const b = event.target.closest("[data-hour]");
    if (b && !b.disabled) inspectHour(Number(b.dataset.hour));
  });
  for (const type of ["pointerleave", "focusout"]) $("token-usage").addEventListener(type, () => inspectHour(selectedHour));
  const nav = [...document.querySelectorAll(".monitor-nav a")];
  function trackSection() {
    const edge = document.querySelector(".monitor-bar").offsetHeight + 50;
    const changes = $("changes").getBoundingClientRect().top;
    let target = $("daily").getBoundingClientRect().top <= edge ? "#daily" : "#overview";
    // On desktop these panels share a row. Keep the user's last target there.
    if (changes <= edge &&
        $("changes").getBoundingClientRect().bottom > edge) target = "#changes";
    for (const link of nav) {
      if (link.hash === target) link.setAttribute("aria-current", "location");
      else link.removeAttribute("aria-current");
    }
  }
  window.addEventListener("scroll", trackSection, {passive:true});
  window.addEventListener("hashchange", trackSection);
  window.addEventListener("resize", trackSection);
  trackSection();
  $("refresh-btn").addEventListener("click", () => refresh(true));
  document.addEventListener("visibilitychange", () => refresh());
  setInterval(refresh, 20000);
  dateControls();
  renderReviews();
  refresh(true);
})();
