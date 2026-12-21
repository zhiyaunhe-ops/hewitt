/* One read-only sample per work-item state. All three views lead to the same
   filtered queue or the original item; changing the layout never fetches data. */
(() => {
  const $ = id => document.getElementById(id);
  const root = document.documentElement;
  const feed = $("home-content");
  const labels = {queued: "待推进", running: "执行中", review: "待复核", human_required: "需要你处理", done: "已完成"};
  const viewTitles = {list: "任务总览", board: "状态看板", focus: "专注处理"};
  const priority = ["human_required", "running", "review", "queued", "done"];
  const arrows = '<svg viewBox="0 0 20 20" aria-hidden="true"><path d="m7.5 5 5 5-5 5"/></svg>';
  const stamp = new Intl.DateTimeFormat("zh-CN", {month:"2-digit", day:"2-digit", hour:"2-digit", minute:"2-digit", hour12:false});
  const esc = text => String(text ?? "").replace(/[&<>"']/g, c =>
    ({"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"})[c]);
  const mark = '<i class="stage-mark" aria-hidden="true"></i>';
  let model, stage, chosen;

  function time(at) {
    if (!at) return "";
    const delta = Math.max(0, Math.floor((Date.now()/1000 - at) / 60));
    const display = !delta ? "刚刚" : delta < 60 ? delta + " 分钟前" :
      delta < 1440 ? Math.floor(delta/60) + " 小时前" : stamp.format(at*1000).split(" ")[0];
    return `<time title="${stamp.format(at*1000)}" datetime="${new Date(at*1000).toISOString()}">${display}</time>`;
  }

  function groupTitle(key, count, title = labels[key]) {
    return `<button class="group-title" data-kpi="${key}" type="button">
      ${mark}<span>${title}</span><b>${count}</b>${arrows}</button>`;
  }

  function target(row, key) {
    if (key === "human_required") return `data-kpi="need_human_action" data-target-item="${esc(row.id || row.card_id)}"`;
    return `data-inspect="${esc(row.id)}"`;
  }

  function rowHTML(row, key) {
    return `<button type="button" class="work-row" ${target(row, key)} title="${esc(row.title)}">
      <span class="project-name">${esc(row.project)}</span><span class="work-title">${esc(row.title)}</span>
      ${time(row.at)}${arrows}</button>`;
  }

  function group(key, limit, board = false) {
    const total = model.summary.status_counts[key];
    const sample = model.highlights[key].slice(0, limit);
    return `<section class="work-group" data-stage="${key}">
      <h2>${groupTitle(key, total)}</h2>
      ${sample.map(row => rowHTML(row, key)).join("") || '<p class="quiet">暂无任务</p>'}
      ${board && total > limit ? `<button type="button" class="more-work" data-kpi="${key}">查看全部 ${total} 项 ${arrows}</button>` : ""}
    </section>`;
  }

  function list() {
    const decisions = model.decisions.slice(0, 3).map(row =>
      `<button class="decision" type="button" ${target(row, "human_required")}>
        <span class="decision-meta">${esc(row.project)}${time(row.at)}</span>
        <strong>${esc(row.title)}</strong>${row.question ? `<span class="question">${esc(row.question)}</span>` : ""}
        <span class="decision-link">查看依据并答复 ${arrows}</span>
      </button>`).join("");
    return `<div class="list-layout">
      <div class="list-main">
        <div class="list-caption"><h2>近期任务</h2><a href="#tasks" data-search>搜索全部任务 ${arrows}</a></div>
        ${["running", "review", "queued"].map(key => group(key, 5)).join("")}
      </div>
      <aside class="list-aside">
        <section class="decision-list" data-stage="human_required">
          <h2>${groupTitle("need_human_action", model.summary.requires_human, "需要你决定")}</h2>
          ${decisions || '<p class="quiet">目前没有需要你答复的事项。</p>'}
        </section>
        ${group("done", 3)}
      </aside>
    </div>`;
  }

  function board() {
    const counts = model.summary.status_counts;
    const current = stage || priority.find(k => counts[k]) || "queued";
    const tabs = Object.keys(labels).map(key =>
      `<button type="button" data-choose-stage="${key}" aria-pressed="${key === current}">
        ${key === "human_required" ? "待决定" : labels[key]}<b>${counts[key]}</b></button>`).join("");
    return `<div class="list-caption"><h2>独立工作项</h2><a href="#tasks">全部任务 ${arrows}</a></div>
      <div class="stage-tabs" role="group" aria-label="查看状态列">${tabs}</div>
      <div class="board-layout" data-active="${current}">${Object.keys(labels).map(key => group(key, 5, true)).join("")}</div>`;
  }

  function focus() {
    const choices = priority.flatMap(key => (key === "human_required" ? model.decisions.slice(0, 5) :
      model.highlights[key].slice(0, 3)).map(row => ({...row, key})));
    if (!choices.length) return '<p class="quiet">目前没有工作项。</p>';
    const keyFor = row => row.id || row.card_id;
    const index = Math.max(0, choices.findIndex(row => keyFor(row) === chosen));
    const current = choices[index];
    const human = current.key === "human_required";
    const others = choices.map((row, i) =>
      `<button type="button" data-stage="${row.key}" data-choose="${esc(keyFor(row))}" aria-pressed="${i === index}">
        ${mark}<span class="focus-label">${labels[row.key]}</span>
        <span class="work-title">${esc(row.title)}</span>${time(row.at)}</button>`).join("");
    const pager = choices.length === 1 ? "" : `<div class="focus-pager">
      <button type="button" data-choose="${esc(keyFor(choices.at(index-1)))}" aria-label="上一项">${arrows}</button>
      <span>${index+1} / ${choices.length}</span>
      <button type="button" data-choose="${esc(keyFor(choices[(index+1)%choices.length]))}" aria-label="下一项">${arrows}</button>
    </div>`;
    return `<article class="focus-lead" data-stage="${current.key}">
        <div class="focus-meta"><span>${mark}${human ? "需要你决定" : labels[current.key]}</span>
          ${pager}</div>
        <h2>${esc(current.title)}</h2>
        <div class="focus-context">${esc(current.project)} ${time(current.at)}</div>
        ${current.question ? `<p class="focus-question">${esc(current.question)}</p>` : ""}
        ${current.recommendation ? `<p class="suggestion"><b>建议</b>${esc(current.recommendation)}</p>` : ""}
        <div class="focus-actions">
          <button class="focus-primary" type="button" ${target(current, current.key)}>${human ? "查看依据并答复" : "查看任务详情"} ${arrows}</button>
          ${human && current.id ? `<button type="button" data-inspect="${esc(current.id)}">任务详情</button>` : ""}
        </div>
      </article>
      <section class="focus-queue">
        <div class="list-caption"><h2>近期任务</h2><a href="#tasks">全部任务 ${arrows}</a></div>
        ${others}
      </section>`;
  }

  function draw() {
    const view = root.dataset.view;
    $("page-title").textContent = viewTitles[view];
    document.title = "Hewitt HUD · " + viewTitles[view];
    for (const b of document.querySelectorAll("[data-view-choice]"))
      b.setAttribute("aria-pressed", String(b.dataset.viewChoice === view));
    if (!model) return;
    const html = ({list, board, focus})[view]();
    if (feed.lastMarkup !== html) {
      const active = document.activeElement;
      const focusKey = feed.contains(active) && active.getAttribute("aria-label");
      feed.innerHTML = html;
      feed.lastMarkup = html;
      if (focusKey) feed.querySelector(`[aria-label="${CSS.escape(focusKey)}"]`)?.focus({preventScroll:true});
    }
  }

  document.querySelector(".view-picker").addEventListener("click", e => {
    const b = e.target.closest("[data-view-choice]");
    if (!b) return;
    root.dataset.view = b.dataset.viewChoice;
    const url = new URL(location.href);
    url.searchParams.set("view", root.dataset.view);
    history.replaceState(null, "", url);
    try { localStorage.setItem("hewitt-hud-view", root.dataset.view); } catch {}
    draw();
  });
  feed.addEventListener("click", e => {
    const b = e.target.closest("[data-choose-stage],[data-choose]");
    if (!b) return;
    if (b.dataset.chooseStage) {
      stage = b.dataset.chooseStage;
      feed.querySelector(".board-layout").dataset.active = stage;
      for (const tab of feed.querySelectorAll("[data-choose-stage]")) tab.setAttribute("aria-pressed", String(tab === b));
      feed.lastMarkup = board();
    } else {
      chosen = b.dataset.choose;
      draw();
      if (!b.hasAttribute("aria-label")) {
        feed.querySelector(".focus-lead").scrollIntoView({block:"nearest"});
      }
    }
  });
  window.HudHome = {render(data) { model = data; draw(); }};
})();
