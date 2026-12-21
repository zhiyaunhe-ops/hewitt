/* Personal Codex outcomes are independent of accepted items in the task ledger. */
(() => {
  const root = document.getElementById("worklog");
  const $ = id => document.getElementById(id);
  const status = {solved:"已解决", checking:"验收活动", follow_up:"后续跟进", recorded:"仅留痕", excluded:"已排除"};
  const shifts = (day, n) => new Date(Date.parse(day)+n*86400000).toISOString().slice(0,10);
  const dateTime = text => text ? text.slice(5,16).replace("T"," ") : "未结束";
  const arrow = '<svg viewBox="0 0 20 20" aria-hidden="true"><path d="m7 4 6 6-6 6"/></svg>';
  let esc, showToast, apiPost, data, request = 0, filter = "all";
  let date = new URLSearchParams(location.search).get("date") || "";
  const seconds = ms => {
    if (ms == null) return "—";
    const s = Math.max(1,Math.round(ms/1000));
    if (s >= 3600) return Math.floor(s/3600)+" 小时 "+Math.floor(s%3600/60)+" 分";
    return s >= 60 ? Math.floor(s/60)+" 分 "+s%60+" 秒" : s+" 秒";
  };

  function init() {
    root.innerHTML = `<div class="journal-tools">
        <div class="journal-date">
          <button type="button" data-shift="-1" aria-label="上一天">${arrow}</button>
          <input id="journal-date" type="date" aria-label="统计日期，香港时间" required>
          <button type="button" data-shift="1" aria-label="下一天">${arrow}</button>
          <button type="button" data-today>今天</button>
        </div>
        <div class="journal-meta"><span id="journal-state" role="status"></span>
        <details><summary>统计口径</summary>
          <p>按香港时间（UTC+8）统计。只看由人发起的 Codex 会话，结合 SAMPLE 关键词、项目目录和业务操作识别。一个会话至多算一个问题；只派单、回报进度或中断不算解决。</p>
          <p>解决以首次明确交付的回复为准，不需要再验收。若用户明确说问题仍在，按重新解决的时间计。后续验收和跟进不增加解决数，也不改变 Hewitt 原单验收状态。</p>
          <p>用时按 Codex 轮次估算，不含两轮之间的空档。解决用时累加至解决，含此前尝试。验收从单独请求、开始复测的进度信息或验收操作起算；没有可拆分时段就显示「—」，不计入均值。</p>
          <p>验收和跟进按发生日统计。当日总用时按会话累加，各自并行的会话分别计时，不代表人的工时。每项只对有对应时段的会话求平均。</p>
        </details></div>
      </div>
      <div id="journal-warning" role="alert" hidden></div>
      <div id="journal-report"></div>`;
    $("journal-date").onchange = e => {
      if (e.target.value && e.target.checkValidity()) selectDay(e.target.value);
    };
    root.addEventListener("click", click);
    root.addEventListener("submit", adjust);
  }

  function metric(label, sample) {
    return `<div><span>${label}</span><strong>${seconds(sample.mean_ms)}</strong>
      <small>${sample.samples ? sample.samples+" 个会话" : "无独立计时"}</small></div>`;
  }

  function summary() {
    const s = data.summary;
    const recorded = data.trend.filter(r=>r.solved!==null);
    const sum = recorded.reduce((n,r)=>n+r.solved,0);
    const peak = Math.max(1,...recorded.map(r=>r.solved));
    const total = data.trend.at(-1).solved ?? "—";
    return `<div class="journal-summary">
      <div class="journal-stats">
        <div><span>当日解决</span><strong>${total}<span> 个问题</span></strong><small>当日涉及 ${s.sessions} 个会话</small></div>
        ${metric("平均解决用时",s.solve)}${metric("平均验收用时",s.check)}${metric("平均跟进用时",s.follow_up)}
      </div>
      <div class="journal-history">
        <div><span>近 7 天解决数</span><strong>${recorded.length ? sum+" 个" : "—"}</strong></div>
        <div class="journal-bars" role="group" aria-label="按解决日查看">
          ${data.trend.map(r=>`<button type="button" data-day="${r.date}" aria-pressed="${r.date === data.date}"
            aria-label="${r.date}，${r.solved===null ? "无记录" : "解决 "+r.solved+" 个"}">
            <b>${r.solved??"—"}</b><span><i style="height:${r.solved?Math.max(r.solved/peak*100,5):0}%"></i></span>
            <time datetime="${r.date}">${r.date.slice(5).replace("-","/")}</time></button>`).join("")}
        </div>
      </div>
    </div>`;
  }

  function rowTime(name, value) {
    return `<span class="journal-duration"><small>${name}</small>${seconds(value)}</span>`;
  }

  function turnTitle(event) {
    if (event.state === "open") return "未见结束记录";
    if (event.state === "aborted") return "已中断";
    if (event.solution) return "计入解决" + (event.outcome ? " · "+esc(event.outcome) : "");
    if (event.reopen) return "问题重开";
    if (event.check_ms && !event.work_ms) return "验收";
    if (event.follow_up) return "后续跟进";
    if (event.outcome) return esc(event.outcome);
    return "处理";
  }

  function steps(row) {
    return row.events.map((event,i)=>{
      const stages = event.phases.map(s=>{
        const kind = s.phase === "check" ? "验收" : event.follow_up ? "跟进" : "处理";
        return `<span data-step="${s.phase}">${s.at.slice(11,16)} ${kind} ${seconds(s.duration_ms)}
          <small>${esc(s.reason)}</small></span>`;
      }).join("");
      const end = event.end ? (event.start.slice(0,10)===event.end.slice(0,10) ? event.end.slice(11,16) : dateTime(event.end)) : "…";
      const mixed = event.mentions_check && !event.check_ms ? '<small>回复提及验证，无法单独计时</small>' : "";
      return `<li><div><b>第 ${i+1} 轮 · ${turnTitle(event)}</b><time>${dateTime(event.start)} – ${end}</time></div>
        <div>${stages}${mixed}</div></li>`;
    }).join("");
  }

  function editControls(row) {
    const options = [["auto","自动判断"],["exclude","排除此会话"]];
    row.events.forEach((e,i)=>{
      if (e.state==="complete") options.push([e.id,"按第 "+(i+1)+" 轮计入解决 · "+dateTime(e.end)]);
    });
    return `<form class="journal-adjust" data-session="${esc(row.id)}">
      <label>调整个人统计
        <select name="choice">${options.map(([value,text])=>`<option value="${esc(value)}" ${value===row.choice?"selected":""}>${text}</option>`).join("")}</select>
      </label>
      <button type="submit">保存调整</button>
      <span>只影响此会话的统计，不操作原单。</span>
    </form>`;
  }

  function renderRow(row) {
    const source = row.choice==="auto" ? "" : " · 已调整";
    const isSolved = row.status==="solved";
    const badge = isSolved ? "解决 "+row.solved_at.slice(11,16) : status[row.status];
    return `<details class="journal-item" data-ref="${esc(row.id)}">
      <summary class="journal-columns">
        <div class="journal-issue">${arrow}<div><b>${esc(row.title)}</b>
          <small><span data-state="${row.status}">${badge}</span> · ${row.events.length} 轮${source}</small></div>
        </div>
        ${rowTime("解决",isSolved ? row.solve_ms : null)}
        ${rowTime("验收",row.today_check_ms)}
        ${rowTime("跟进",row.today_follow_up_ms)}
      </summary>
      <div class="journal-detail">
        <div class="journal-source">
          <span>${esc(row.match)}${row.retained ? " · 仅存留痕" : ""}</span>
          <button type="button" data-copy="${esc(row.id)}" title="复制完整 Codex 会话 ID">复制会话 ID · ${esc(row.id.slice(-8))}</button>
        </div>
        <div class="journal-life">
          <span>首次提问 ${dateTime(row.started_at)}</span>
          ${row.solved_at ? `<span>${esc(row.outcome)} · ${dateTime(row.solved_at)}</span>` : ""}
          ${!isSolved && row.today_work_ms ? `<span>当日处理 ${seconds(row.today_work_ms)}</span>` : ""}
          <span>累计验收 ${seconds(row.check_ms)}</span>
        </div>
        <ol>${steps(row)}</ol>
        ${editControls(row)}
      </div></details>`;
  }

  function rows() {
    const included = r=>r.status!=="excluded";
    const filtered = {
      all:data.rows, solved:data.rows.filter(r=>r.status==="solved"),
      check:data.rows.filter(r=>included(r)&&r.today_check_ms),
      other:data.rows.filter(r=>r.status!=="solved"),
    };
    const labels = {all:"全部",solved:"已解决",check:"有验收",other:"其他"};
    const list = filtered[filter];
    const buttons = Object.entries(labels).map(([key,label])=>
      `<button type="button" data-list="${key}" aria-pressed="${filter===key}">${label} <span>${filtered[key].length}</span></button>`);
    if (!data.rows.length) return `<div class="journal-empty">
      ${data.source_available ? "这一天没有识别到 SAMPLE 会话。" : "当前没有可读取的 Codex 会话目录。"}
      ${data.last_solved ? `<button type="button" data-day="${data.last_solved}">查看 ${data.last_solved.slice(5)} 的解决记录 →</button>` : ""}
      </div>`;
    const active = data.summary.active;
    return `<div class="journal-caption-bar">
      <div class="journal-filter" role="group" aria-label="工作记录筛选">${buttons.join("")}</div>
      ${active.samples ? `<small>当日共 ${seconds(active.total_ms)} · 每会话平均 ${seconds(active.mean_ms)}</small>` : ""}
      </div>
      <div class="journal-columns journal-caption" aria-hidden="true"><span>问题与解决时间</span>
        <span>解决用时</span><span>当日验收</span><span>当日跟进</span></div>
      ${list.map(renderRow).join("") || '<div class="journal-empty">当日没有匹配此筛选的工作记录。</div>'}`;
  }

  function paint(result) {
    const open = data?.date===result.date ? [...root.querySelectorAll(".journal-item[open]")].map(r=>r.dataset.ref) : [];
    data = result;
    $("journal-date").value = result.date;
    $("journal-date").max = result.today;
    root.querySelector('[data-shift="1"]').disabled = result.date >= result.today;
    $("journal-export").hidden = !result.rows.length;
    $("journal-export").href = "/api/hud/worklog?format=csv&date="+result.date;
    $("journal-state").textContent = "Codex · " + new Date(result.sampled_at * 1000).toLocaleString("zh-CN",
      {timeZone:"Asia/Hong_Kong",month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit",hourCycle:"h23"}) + " HKT 更新";
    const warnings = [
      !result.source_available ? "未找到本机日志目录，只显示已有留痕。" : "",
      result.skipped ? "有 "+result.skipped+" 处记录无法读取，统计可能不完整。" : "",
      result.warning,
    ].filter(Boolean);
    $("journal-warning").hidden = !warnings.length;
    $("journal-warning").textContent = warnings.join(" ");
    $("journal-report").innerHTML = summary()+`<div id="journal-items">${rows()}</div>`;
    for (const el of root.querySelectorAll(".journal-item")) {
      if (open.includes(el.dataset.ref)) el.open = true;
    }
  }

  async function read(force) {
    const query = new URLSearchParams();
    if (date) query.set("date",date);
    if (force) query.set("refresh","1");
    const res = await fetch("/api/hud/worklog?"+query,{cache:"no-store"});
    const body = await res.json();
    if (!res.ok || !body.ok) throw Error(body.error || "工作记录读取失败");
    return body.data;
  }

  async function load(force = false) {
    const current = ++request;
    $("journal-state").textContent = force ? "正在检查新会话…" : "正在读取会话…";
    $("journal-warning").hidden = true;
    try {
      let result = await read(force);
      if (current!==request) return;
      paint(result);
      if (!force && Date.now()/1000-result.sampled_at>=60) {
        $("journal-state").textContent = "正在更新，先显示上次记录";
        result = await read(true);
        if (current===request) paint(result);
      }
    } catch (error) {
      if (current !== request) return;
      $("journal-state").textContent = data ? "读取失败，显示上次结果" : "未读到工作记录";
      if (data) $("journal-date").value = data.date;
      $("journal-warning").textContent = error.message + " · 请点右上角刷新重试。";
      $("journal-warning").hidden = false;
    }
  }

  function selectDay(value) {
    date = value;
    const url = new URL(location.href);
    if (value) url.searchParams.set("date",value);
    else url.searchParams.delete("date");
    history.replaceState(null,"",url);
    filter = "all";
    load();
  }

  async function click(event) {
    const button = event.target.closest("button");
    if (!button) return;
    const action = button.dataset;
    if (action.today!==undefined) selectDay("");
    else if (!data) return;
    else if (action.day) selectDay(action.day);
    else if (action.shift) selectDay(shifts(data.date,Number(action.shift)));
    else if (action.list) {
      filter = action.list;
      $("journal-items").innerHTML = rows();
      root.querySelector(".journal-filter [aria-pressed=true]").focus({preventScroll:true});
    } else if (action.copy) {
      try {
        await navigator.clipboard.writeText(action.copy);
        showToast("会话 ID 已复制");
      } catch {
        button.textContent = action.copy;
        button.style.userSelect = "text";
      }
    }
  }

  async function adjust(event) {
    event.preventDefault();
    const form = event.target;
    const row = data.rows.find(r=>r.id===form.dataset.session);
    if (!row) return;
    const choice = form.elements.choice.value;
    if (choice===row.choice) return;
    const submit = form.querySelector("button");
    submit.disabled = true;
    try {
      await apiPost("worklog_count",{id:row.id,choice,expected:row.choice});
      filter = "all";
      await load();
      showToast(choice==="auto" ? "已恢复自动统计" : "已更新个人统计");
    } catch (error) {
      showToast(error.message,"err");
    } finally {
      submit.disabled = false;
    }
  }

  window.HudWorklog = {
    open(hud,force) {
      ({esc,showToast,apiPost}=hud);
      if (!$("journal-report")) init();
      return load(force);
    }
  };
})();
