/* Hewitt Task HUD frontend: SSE live stream, multi-harness strip,
   attention/held circuit-breaker inbox, project timelines, and Tailscale modal. */

(function () {
  // Restore saved theme
  try {
    const saved = localStorage.getItem("yonclaw-hud-theme");
    if (saved === "light" || saved === "dark") {
      document.documentElement.setAttribute("data-theme", saved);
    }
  } catch (_) {}

  document.getElementById("theme-btn").addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme") || "dark";
    const next = cur === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    try {
      localStorage.setItem("yonclaw-hud-theme", next);
    } catch (_) {}
  });

  if (!document.getElementById("sse-dot")) return;

  const esc = (v) =>
    String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  const fmtTime = (ts) => {
    if (!ts) return "—";
    const d = new Date(Number(ts) * 1000);
    if (Number.isNaN(d.getTime())) return "—";
    const diff = Math.max(0, Math.floor((Date.now() - d.getTime()) / 1000));
    if (diff < 60) return `${diff}秒前`;
    if (diff < 3600) return `${Math.floor(diff / 60)}分钟前`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}小时前`;
    return d.toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
  };

  const fmtDuration = (sec) => {
    if (sec == null || !Number.isFinite(Number(sec))) return "—";
    const n = Math.max(0, Math.floor(Number(sec)));
    const h = Math.floor(n / 3600);
    const m = Math.floor((n % 3600) / 60);
    const s = n % 60;
    return h ? `${h}h ${m}m` : m ? `${m}m ${s}s` : `${s}s`;
  };

  const state = {
    snap: null,
    inboxFilter: "need_human_action",
    harnessFilter: "",
    projectFilter: "",
    laneFilter: "",
    search: "",
    scope: "overview",
    page: "overview",
    pending: null,
    laneLimit: 40,
    itemLimits: new Map(),
    expandedLanes: new Set(),
    sse: null,
    toastTimer: null,
  };

  const $ = (id) => document.getElementById(id);

  function showToast(msg, kind = "ok") {
    const el = $("toast");
    el.textContent = msg;
    el.className = `toast show ${kind}`;
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => {
      el.className = "toast";
    }, 4500);
  }

  async function apiPost(action, args = {}) {
    const res = await fetch("/api/hud", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action, arguments: args }),
    });
    const json = await res.json();
    if (!res.ok || !json.ok) {
      throw new Error(json.error || `HTTP ${res.status}`);
    }
    return json.data;
  }

  async function fetchSnapshot(force = false, scope = state.scope, shared = false) {
    const start = performance.now();
    const res = await fetch(`/api/hud/snapshot?scope=${scope}`, { cache: "no-store", headers: shared ? {"X-HUD-Stream":"1"} : {} });
    const json = await res.json();
    if (!res.ok || !json.ok || !json.data) throw new Error(json.error || "任务状态暂时无法读取");
    if (scope !== state.scope) return;
    const timing = res.headers.get("Server-Timing")?.match(/hud;dur=([\d.]+)/);
    state.timing = {scope, total: Math.round(performance.now() - start),
      server: timing ? Math.round(Number(timing[1])) : null, bytes: Number(res.headers.get("Content-Length"))};
    applySnapshot(json.data);
    if (force) showToast("已刷新任务状态", "ok");
  }

  function disconnect() {
    state.sse?.close();
    state.sse = null;
    clearInterval(state.pollTimer);
    state.pollTimer = null;
  }

  async function useScope(scope) {
    if (state.snap?.scope === scope) renderAll();
    if (state.pending?.scope === scope) return state.pending.promise;
    if (state.scope === scope && state.snap?.scope === scope && state.sse) return;
    disconnect();
    state.scope = scope;
    $("sse-dot").className = "brand-dot";
    if (!$("hud-preview")) $("sse-label").textContent = "同步中";
    const request = {scope, promise: fetchSnapshot(false, scope, true)};
    state.pending = request;
    try {
      await request.promise;
    } finally {
      if (state.pending === request) {
        state.pending = null;
        connectSSE();
      }
    }
  }

  async function ensureFullSnapshot() {
    if (state.snap?.scope !== "tasks" || state.scope !== "tasks") await useScope("tasks");
  }

  function applySnapshot(snap) {
    if (state.scope !== snap.scope) return;
    if (Number.isFinite(snap.generated_at) && Number.isFinite(state.snap?.generated_at)
      && snap.generated_at < state.snap.generated_at) return;
    if (snap.revision && snap.scope === state.snap?.scope && snap.revision === state.snap?.revision) return;
    const firstLoad = !state.snap;
    state.snap = snap;
    if (snap.scope === "desk") {
      for (const handoff of sending) {
        if (!snap.attention_inbox.some(item => item.presentation?.handoff_id === handoff)) {
          sending.delete(handoff);
        }
      }
    }
    if (firstLoad && snap.wake_config && snap.wake_config.target_id && !$("wake-target").value) {
      $("wake-target").value = snap.wake_config.target_id;
      $("wake-harness").value = snap.wake_config.target_harness || "codex";
    }
    renderAll();
  }

  function renderOverview(snap) {
    const count = snap.summary.requires_human;
    $("nav-count").hidden = !count;
    $("nav-count").textContent = count;
    $("nav-count").setAttribute("aria-label", `${count} 项需要你处理`);
    if (state.page !== "overview") return;
    renderKpis(snap.summary);
    window.HudHome.render(snap);
  }

  function renderAll() {
    const snap = state.snap;
    if (!snap) return;
    $("hud-preview")?.remove();
    renderTailscalePill(snap.tailscale || {});
    renderOverview(snap);
    if (state.page === "analysis" && !$("project-map").hidden) renderProjects(snap.project_counts);
    if (state.page === "tasks" && snap.scope === "tasks") {
      renderCoverage(snap);
      renderLanes(snap.task_lanes);
    }
    if (snap.scope !== "desk") return;
    if (state.page === "inbox") {
      const select = $("inbox-harness");
      const choices = '<option value="">全部执行端</option>' + snap.harnesses.map(h =>
        `<option value="${esc(h.id)}">${esc(h.label)}</option>`).join("");
      if (select.lastMarkup !== choices) {
        select.innerHTML = choices;
        select.lastMarkup = choices;
      }
      select.value = state.harnessFilter;
      renderInbox(snap.attention_inbox);
    }
    if (state.page === "running") {
      window.HudBoard.overview(snap);
      renderHarnessStrip(snap.harnesses);
      const running = snap.running_items.filter(item => !state.harnessFilter ||
        state.harnessFilter === item.harness || state.harnessFilter === item.dispatcher);
      renderRunning(running, snap.wake_config);
      renderFlights(snap.flights);
    }
  }

  function businessState(item) {
    const p = item.presentation || {};
    return Object.hasOwn(p, "status_code") ? (p.status_code || "archived") : (p.disposition || "unknown");
  }

  function businessLabel(item) {
    if (item.flow) return item.flow.label;
    if (item.presentation?.status_label) return item.presentation.status_label;
    if (businessState(item) === "running" && item.presentation?.code !== "running") return "执行待确认";
    if (item.presentation?.automatic_wait || item.presentation?.code === "paused")
      return item.presentation.label || "等待条件";
    return ({ executable: "可自动推进", need_help: "待 Agent 处理", need_human_action: "需要你处理",
      running: "执行中", completed: "已完成", superseded: "已替换" })[businessState(item)] || "状态待刷新";
  }

  function presentationText(item) {
    if (item.flow) return item.flow.next;
    const p = item.presentation || {};
    return [p.label && p.label !== businessLabel(item) ? p.label : "", p.reason].filter(Boolean).join(" · ");
  }

  function humanDecisionHTML(item, open = false) {
    const p = item.presentation || {};
    if (!p.requires_human || !p.handoff_id) return "";
    const details = item.human_action || p.human_action || {};
    const fields = [["options", "可选方案"], ["recommendation", "Agent 建议"],
      ["attempted_checks", "已完成的检查"], ["evidence", "证据与依据"],
      ["why_agent_cannot_resolve", "需要你处理的原因"], ["impact", "影响范围"],
      ["resume_plan", "答复后的恢复计划"]];
    const names = {source:"来源", summary:"摘要", result:"结果", check:"检查", description:"说明", label:"方案", impact:"影响"};
    const format = value => {
      if (Array.isArray(value)) return `<ul>${value.map(v => "<li>" + format(v) + "</li>").join("")}</ul>`;
      if (value && typeof value === "object") return Object.entries(value).map(([key, text]) =>
        `<div><b>${esc(Object.hasOwn(names, key) ? names[key] : key)}：</b>${format(text)}</div>`).join("");
      return esc(value ?? "—");
    };
    const sections = fields.filter(([key]) => details[key] != null && details[key] !== "" && (!Array.isArray(details[key]) || details[key].length))
      .map(([key, label]) => {
        const body = `<div class="decision-text">${format(details[key])}</div>`;
        return key === "options" || key === "recommendation"
          ? `<div class="detail-section"><h4>${label}</h4>${body}</div>`
          : `<details class="decision-reference" data-reference="${esc(p.handoff_id)}:${key}"><summary>${label}</summary>${body}</details>`;
      }).join("");
    return sections ? `<details class="technical-detail" data-human-decision="${esc(item.id)}"${open ? " open" : ""}><summary>处理依据、选项与恢复计划</summary>${sections}</details>` : "";
  }

  function renderCoverage(snap) {
    const paging = snap.paging;
    const incomplete = paging && (paging.lanes.returned < paging.lanes.total || paging.items.returned < paging.items.total);
    $("snapshot-coverage").textContent = paging
      ? `已加载 ${paging.lanes.returned} / ${paging.lanes.total} 组 · ${paging.items.returned} / ${paging.items.total} 项（含辅助步骤）${incomplete ? " · 搜索时自动加载全部" : ""}`
      : "列表范围待刷新。";
    $("load-full").hidden = !incomplete;
  }

  function harnessBadge(h) {
    // A cached UI can briefly talk to an older server whose counts mixed
    // review and execution. Do not relabel those numbers as executions.
    if (!h.active_count_kind) return "状态待刷新";
    const parts = [];
    if (h.active_count_kind === "managed_execution") {
      parts.push(h.scheduler_status === "online" ? "调度器在线" : h.scheduler_status === "offline" ? "调度器离线" : "调度器待确认");
      parts.push(`托管执行 ${h.active_count || 0}`);
    } else {
      parts.push(`执行中 ${h.active_count || 0}`);
    }
    if (h.unconfirmed_count > 0) parts.push(`执行待确认 ${h.unconfirmed_count}`);
    if (h.review_count > 0) parts.push(`待 Agent 核对 ${h.review_count}`);
    return parts.join(" · ");
  }

  function renderHarnessStrip(harnesses) {
    const host = $("harness-strip");
    host.innerHTML = harnesses
      .map((h) => {
        const active = state.harnessFilter === h.id ? "active" : "";
        const alert = h.attention_count > 0 ? "has-alert" : "";
        const dotCls = h.status === "running" ? "running" : h.online ? "" : "offline";
        const badge = harnessBadge(h);
        return `<button type="button" class="harness-pill ${active} ${alert}" aria-pressed="${!!active}" data-harness="${esc(h.id)}" title="${esc(h.detail)}">
          <span class="h-dot ${dotCls}" style="background:${esc(h.color)}"></span>
          <span class="h-name">${esc(h.label)}</span>
          <span class="h-count">${esc(badge)}</span>
        </button>`;
      })
      .join("");
  }

  function renderTailscalePill(ts) {
    $("tailscale-btn").disabled = false;
    const dot = $("ts-dot");
    const label = $("ts-label");
    if (ts.serve_active) {
      dot.className = "ts-dot on";
      label.textContent = "Tailscale";
    } else if (ts.connected) {
      dot.className = "ts-dot ready";
      label.textContent = "入口未确认";
    } else if (ts.installed) {
      dot.className = "ts-dot";
      label.textContent = "Tailscale 未登录";
    } else {
      dot.className = "ts-dot";
      label.textContent = "Tailscale 投射";
    }
  }

  function renderKpis(s) {
    if (s.flow) {
      const {counts, labels, today, online, total} = s.flow;
      const root = $("kpi-row");
      root.classList.add("flow-kpis");
      const accepted = counts.accepted ?? 0;
      const states = Object.entries(labels)
        .filter(([key]) => key !== "accepted" && (counts[key] || ["executing", "verifying", "queued"].includes(key)))
        .map(([key,label]) => `<button type="button" data-kpi="flow:${key}">
          <span>${esc(label)}</span><b>${esc(counts[key])}</b></button>`);
      const percent = total ? Math.round(accepted * 100 / total) : null;
      const markup = `<div class="flow-head">
        <button type="button" data-kpi="flow:accepted" title="查看已验收的 SAMPLE 原单">
          <span>SAMPLE 原单验收</span><strong>${esc(accepted)}<small> / ${esc(total)}</small></strong>
        </button>
        <button type="button" data-kpi="flow:today" title="香港时间 00:00 起">今日新增验收 <b>+${esc(today)}</b></button>
        </div>
        <div class="flow-progress"><progress aria-label="SAMPLE 原单验收进度" max="${esc(total || 1)}" value="${esc(accepted)}"></progress>
          <span>${percent == null ? "—" : percent + "%"}</span>
          <a class="worklog-jump" href="#worklog" aria-label="查看 SAMPLE 工作记录">工作记录 →</a>
          <button type="button" class="flow-toggle" aria-controls="flow-states" aria-expanded="${!!state.flowOpen}">状态分布</button>
        </div>
        <div class="flow-states" id="flow-states">${states.join("")}</div>
        ${online ? "" : '<strong role="status">监督进程未连接</strong>'}`;
      if (root.lastMarkup !== markup) {
        root.innerHTML = markup;
        root.lastMarkup = markup;
      }
      return;
    }
    $("kpi-row").classList?.remove("flow-kpis");
    $("kpi-row").lastMarkup = null;
    if (s.status_counts) {
      const counts = s.status_counts, parents = s.parent_task_status_counts || {};
      const cards = [
        ["queued", "", "待推进", `可立即派工 ${s.dispatch_ready || 0} · 单次实际排队 ${s.one_shot_queued || 0} · 未拆解父任务 ${s.unplanned_tasks || 0}`],
        ["running", "c-run", "执行中", `实际托管执行 ${s.executing ?? "待刷新"} · 启动待确认 ${s.unconfirmed_running || 0}`],
        ["review", "c-rev", "待复核", "核对回传证据"],
        ["human_required", "c-crit", "需要你处理", "等待你的答复"],
        ["done", "c-ok", "已完成", "查看完成记录"],
      ];
      $("kpi-row").innerHTML = cards.map(([key, cls, label, sub]) =>
        `<button type="button" class="kpi-card ${cls}" data-kpi="${key}" title="${esc(label)}：${esc(counts[key])} 工作项，${esc(parents[key] ?? "—")} 父任务">
          <span class="kpi-label">${esc(label)}</span><span class="kpi-value">${esc(counts[key] ?? "—")}</span>
          <span class="kpi-sub">${esc(sub)}<span class="parents">父任务 ${esc(parents[key] ?? "—")}</span></span></button>`).join("");
      return;
    }
    const counts = s.dispatch_counts || {};
    const cards = [
      { key: "running", cls: "c-run", label: "托管执行中", val: s.executing ?? "待刷新", sub: `执行待确认 ${s.unconfirmed_running || 0} · 来源待确认 ${s.unknown_provider_running || 0}` },
      { key: "need_human_action", cls: "c-crit", label: "需要你处理", val: s.requires_human ?? counts.need_human_action ?? "待刷新", sub: "等待你的答复" },
      { key: "executable", cls: "", label: "可自动推进", val: counts.executable ?? "待刷新", sub: "满足派工条件，等待执行位时自动排队" },
      { key: "need_help", cls: "c-rev", label: "待 Agent 处理", val: s.requires_agent ?? counts.need_help ?? "待刷新", sub: "待核对结果或处理异常" },
      { key: "completed", cls: "c-ok", label: "已完成", val: counts.completed ?? "待刷新", sub: `辅助步骤 ${s.auxiliary_total ?? 0} 项` },
    ];
    const renderCard = c => `<button type="button" class="kpi-card ${c.cls}" data-kpi="${c.key}">
          <div class="kpi-label">${esc(c.label)}</div>
          <div class="kpi-value">${esc(c.val)}</div>
          <div class="kpi-sub">${esc(c.sub)}</div>
        </button>`;
    const root = $("kpi-row");
    const open = root.querySelector?.(".kpi-secondary")?.open;
    root.innerHTML = cards.slice(0,2).map(renderCard).join("") +
      `<details class="kpi-secondary"${open ? " open" : ""}><summary>其他任务统计</summary>
        <div class="kpi-secondary-grid">${cards.slice(2).map(renderCard).join("")}</div></details>`;
  }

  function renderInbox(items) {
    const expandedDecisions = new Set(Array.from($("inbox-list").querySelectorAll?.("[data-human-decision][open]") || [], element => element.dataset.humanDecision));
    const references = new Set(Array.from($("inbox-list").querySelectorAll?.("[data-reference][open]") || [], el => el.dataset.reference));
    const maintenance = items.filter(item => item.maintenance || item.kind === "held");
    const filtered = items.filter((item) => {
      if (item.maintenance || item.kind === "held" || item.presentation?.independent === false) return false;
      if (state.harnessFilter && ![item.harness, item.dispatcher, item.target_harness].includes(state.harnessFilter)) {
        return false;
      }
      return state.inboxFilter === "all" || (state.inboxFilter === "need_human_action"
        ? item.presentation?.requires_human === true
        : (item.presentation?.disposition || businessState(item)) === state.inboxFilter);
    });
    // Leave the live editor attached: replacing a focused input also cancels
    // its IME composition and selection, even if we put its value back.
    const editing = document.activeElement?.closest("#inbox-list .inline-reply");
    if (editing && [...filtered, ...maintenance].some(item => item.id === editing.closest("article").dataset.cardId
      && (item.kind === "held" || item.presentation?.requires_human && item.presentation.handoff_id === editing.querySelector("[data-handoff]")?.dataset.handoff))) return;
    $("inbox-count").textContent = String(filtered.length);
    const card = (item) => {
        const p = item.presentation || {};
        const human = p.requires_human === true && p.handoff_id;
        let technicalActions = "";
        if (item.kind === "held") {
          technicalActions = `<div class="inline-reply">
            <input type="text" class="hud-input" data-note-for="${esc(item.entry_id)}" value="${esc(replyDrafts.get(item.id))}" placeholder="可选：给监督者的放行备注…">
            <button type="button" class="btn-primary" data-action="release_held" data-entry="${esc(item.entry_id)}">放行并清零</button>
            <button type="button" class="btn-ghost" data-action="dismiss_held" data-entry="${esc(item.entry_id)}">忽略</button>
          </div>`;
        }
        const actionsHtml = human ? `<div class="inline-reply">
          <input type="text" class="hud-input" data-reply-for="${esc(item.id)}" data-draft="${esc(p.handoff_id)}" value="${esc(replyDrafts.get(p.handoff_id))}" placeholder="给原会话下达指令…">
          <button type="button" class="btn-primary" data-action="reply_attention" data-id="${esc(item.id)}" data-handoff="${esc(p.handoff_id)}" ${sending.has(p.handoff_id) ? "disabled" : ""}>${sending.has(p.handoff_id) ? "正在排队…" : "发送到原会话"}</button>
        </div>` : "";
        return `<article class="inbox-card kind-${esc(businessState(item))}" data-card-id="${esc(item.id)}" data-inbox-item="${esc(item.item_id || item.id)}">
          <div class="inbox-top">
            <div>
              <div class="inbox-badges">
                <span class="badge ${esc(businessState(item))}">${esc(businessLabel(item))}</span>
                ${item.project_tag ? `<span class="badge">${esc(item.project_tag)}</span>` : ""}
              </div>
              <h3 class="inbox-title" ${item.item_id ? `data-inspect="${esc(item.item_id)}"` : ""}>${esc(item.title)}</h3>
            </div>
            <div class="decision-tools"><span class="subtle-meta">${esc(fmtTime(item.at))}</span>
              ${human ? '<button type="button" class="btn-ghost" data-compose-reply>写答复</button>' : ""}
            </div>
          </div>
          ${item.affected_pending ? `<p class="inbox-summary">影响 ${esc(item.affected_pending)} 个后续步骤</p>` : ""}
          ${item.mirrored_items?.length ? '<p class="inbox-summary">同一回执的原单和步骤已合并显示</p>' : ""}
          <p class="inbox-summary">${esc(presentationText(item) || "正在同步具体原因。")}</p>
          ${p.next_action ? `<p class="next-action">下一步：${esc(p.next_action)}</p>` : ""}
          ${humanDecisionHTML(item, expandedDecisions.has(item.id))}
          ${actionsHtml}
          <div class="inbox-actions">${item.item_id ? `<button type="button" class="btn-secondary" data-inspect="${esc(item.item_id)}">查看详情</button>` : item.task_id ? `<a class="btn-secondary" href="/?id=${encodeURIComponent(item.task_id)}">查看任务</a>` : ""}</div>
          ${technicalActions || item.summary || item.receipt_status ? `<details class="technical-detail"><summary>技术详情</summary><pre class="detail-pre">${esc(JSON.stringify({type:item.kind, receipt_status:item.receipt_status, consecutive_passes:item.pass_count, diagnostic:item.summary || item.context || ""}, null, 2))}</pre>${technicalActions}</details>` : ""}
        </article>`;
      };
    const clear = state.inboxFilter === "need_human_action" && state.snap?.summary?.requires_human === 0;
    const main = filtered.length ? filtered.map(card).join("") : `<p class="empty-note">${clear ? "目前没有需要你答复的事项。" : state.snap?.scope === "light" && state.snap.paging?.truncated ? "摘要内没有匹配项，点击筛选查看全部。" : "当前筛选下没有待处理事项。"}</p>`;
    const markup = main + (maintenance.length && state.inboxFilter === "all"
      ? `<details class="technical-detail"><summary>自动接力历史与辅助操作 · ${maintenance.length} 条</summary>${maintenance.map(card).join("")}</details>` : "");
    const list = $("inbox-list");
    if (list.lastMarkup === markup && list.childElementCount) return;
    list.innerHTML = markup;
    list.lastMarkup = markup;
    for (const el of list.querySelectorAll?.("[data-reference]") || []) {
      if (references.has(el.dataset.reference)) el.open = true;
    }
  }

  function renderRunning(items, wakeCfg) {
    const unconfirmed = items.filter((it) => it.execution_status !== "running").length;
    $("running-count").textContent = unconfirmed ? `${items.length - unconfirmed} · 待确认 ${unconfirmed}` : String(items.length);
    $("wake-summary").textContent = wakeCfg.configured
      ? "自动唤醒已配置"
      : "未配置自动唤醒";
    if (!items.length) {
      $("running-list").innerHTML = `<p class="empty-note">当前范围内没有托管执行记录。</p>`;
      return;
    }
    $("running-list").innerHTML = items
      .map(
        (it) => `<button type="button" class="run-card" data-inspect="${esc(it.id)}" title="${esc(presentationText(it))}">
          <span class="state-dot ${it.execution_status === "running" ? "running" : "review"}"></span>
          <span class="run-body"><strong>${esc(it.title)}</strong>
            <span class="run-meta">${esc(it.project_tag)} · ${esc(({ yoncode: "YonCode", codex: "Codex", antigravity: "Antigravity" })[it.harness] || "来源待确认")}${it.execution_status !== "running" ? " · 执行待确认" : ""} · ${esc(businessLabel(it))}</span>
          </span>
          <span class="run-clock mono" data-elapsed="${esc(it.elapsed_seconds ?? 0)}" data-base="${state.snap?.generated_at * 1000 || Date.now()}">${esc(fmtDuration(it.elapsed_seconds))}</span>
        </button>`
      )
      .join("");
  }

  function renderProjects(counts = {}) {
    const root = $("project-map");
    const columns = [["human_required", "需要你处理", "crit"], ["review", "待复核", "warn"],
      ["running", "执行中", "accent"], ["queued", "待推进", "text-2"], ["done", "已完成", "ok"]];
    const rows = Object.entries(counts).filter(([, row]) => columns.some(([key]) => row[key]));
    if (!rows.length) {
      root.lastMarkup = null;
      root.textContent = "暂无独立工作项。";
      return;
    }
    const peaks = columns.map(([key]) => Math.max(1, ...rows.map(([, row]) => row[key])));
    rows.sort(([, a], [, b]) => b.human_required - a.human_required || b.review - a.review ||
      b.running - a.running || b.queued - a.queued);
    const html = '<h2>各项目独立工作项</h2>' +
      '<div class="project-scroll"><table><thead><tr><th>项目</th>' +
      columns.map(([, label]) => `<th>${label}</th>`).join("") + '</tr></thead><tbody>' +
      rows.map(([project, row]) => `<tr><th scope="row">${esc(project)}</th>` +
        columns.map(([key, label, color], i) => {
          const n = row[key];
          const heading = key === "human_required" ? "待处理" : label;
          if (!n) return `<td data-label="${heading}"><span>0</span></td>`;
          const strength = Math.round(10 + 38 * Math.sqrt(n / peaks[i]));
          return `<td data-label="${heading}"><button type="button" data-project="${esc(project)}" data-status="${key}"
            aria-label="${esc(project)} · ${label} ${n} 项"
            style="--fill:color-mix(in srgb,var(--${color}) ${strength}%,transparent)">${n}</button></td>`;
        }).join("") + '</tr>').join("") + '</tbody></table></div>';
    if (html !== root.lastMarkup) {
      root.innerHTML = html;
      root.lastMarkup = html;
    }
  }

  const pages = {
    overview: ["任务总览", "overview"], tasks: ["全部任务", "tasks"],
    inbox: ["待办", "desk"], running: ["执行动态", "desk"], analysis: ["分析", "overview"],
    costs: ["成本管理", "overview"]
  };
  const anchors = {
    "task-details":"tasks", "lanes-section":"tasks", "inbox-section":"inbox",
    "operations":"running", "running-section":"running",
    "activity-map":"analysis", "token-map":"analysis", "usage-cost":"analysis", "eval-overview":"analysis",
    "improvements":"analysis", "eval-report":"analysis", "diff-review":"analysis",
    "project-map":"analysis", worklog:"analysis"
  };
  function loadPanel(panel, onload) {
    if (!panel.dataset.src || panel.dataset.loaded) return;
    panel.dataset.loaded = "1";
    if (panel.dataset.style) {
      const link = document.createElement("link");
      link.rel = "stylesheet";
      link.href = panel.dataset.style;
      document.head.append(link);
    }
    const script = document.createElement("script");
    script.src = panel.dataset.src;
    if (onload) script.onload = onload;
    script.onerror = () => {
      delete panel.dataset.loaded;
      showToast("组件加载失败，请刷新重试。", "err");
    };
    document.head.append(script);
  }
  function showCosts(force = false) {
    if (window.HudCosts) return window.HudCosts.open({apiPost, showToast, esc}, force);
    loadPanel($("costs"), () => {
      if (state.page === "costs") showCosts(force);
    });
  }
  function showWorklog(force = false) {
    if (window.HudWorklog) return window.HudWorklog.open({apiPost, showToast, esc}, force);
    loadPanel($("worklog"), () => {
      if (state.page === "analysis" && !$("worklog").hidden) showWorklog(force);
    });
  }
  function showAnalysis(hash) {
    const chart = ["activity-map", "token-map", "usage-cost"].includes(hash) ? "activity"
      : ["eval-overview", "improvements", "eval-report"].includes(hash) ? "eval"
      : hash === "diff-review" ? "diff" : hash === "worklog" ? "worklog" : "projects";
    for (const tab of document.querySelectorAll("[data-chart]")) {
      if (tab.dataset.chart === chart) tab.setAttribute("aria-current", "location");
      else tab.removeAttribute("aria-current");
    }
    for (const panel of document.querySelectorAll("[data-report]")) {
      panel.hidden = panel.dataset.report !== chart;
      if (panel.hidden) continue;
      if (chart === "worklog") showWorklog();
      else loadPanel(panel);
    }
    if (hash === "token-map") $("activity-map").dispatchEvent(new Event("show-tokens"));
  }

  async function showPage(hash) {
    const page = Object.hasOwn(pages, hash) ? hash : Object.hasOwn(anchors, hash) ? anchors[hash] : "overview";
    const [pageTitle, scope] = pages[page];
    const title = hash === "worklog" ? "SAMPLE 工作记录" : pageTitle;
    const changed = page !== state.page;
    state.page = page;
    for (const panel of document.querySelectorAll("[data-panel]")) panel.hidden = panel.dataset.panel !== page;
    for (const link of document.querySelectorAll("[data-page]")) {
      if (link.dataset.page === page) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    }
    document.querySelector(".view-picker").hidden = page !== "overview";
    $("page-title").textContent = title;
    document.title = "Hewitt HUD · " + title;
    if (changed) {
      closeDrawer();
      closeTailscaleModal();
      scrollToTop();
    }
    if (page === "overview") {
      const preview = $("hud-preview");
      if (state.snap) {
        if (state.snap.scope !== "overview") renderOverview(state.snap);
      } else if (preview) {
        const cached = JSON.parse(preview.content.textContent);
        $("sse-label").textContent = "快照 · " + fmtTime(cached.generated_at);
        renderOverview(cached);
      } else window.HudHome.render(null);
    }
    if (page === "analysis") {
      showAnalysis(hash);
      if (hash === "diff-review") $("diff-review").open = true;
      if (hash === "eval-report") $("report-details").open = true;
    }
    if (page === "costs") showCosts();
    if (page === "running") window.HudBoard.pulse();
    if (page === "inbox") {
      if (state.snap?.scope !== "desk") {
        $("inbox-count").textContent = "—";
        $("inbox-list").lastMarkup = null;
        $("inbox-list").innerHTML = '<p class="empty-note" role="status">正在核对待办…</p>';
      }
    }
    if (page === "tasks" && state.snap?.scope !== "tasks") {
      $("snapshot-coverage").textContent = "正在加载全部任务…";
      $("lanes-list").replaceChildren();
    }
    if (page === "analysis" && !["usage-cost", "eval-report", "improvements"].includes(hash)) scrollToTop();
    else if (Object.hasOwn(anchors, hash)) $(hash)?.scrollIntoView({block:"start"});
    await useScope(scope);
  }

  function scrollToTop() {
    document.querySelector(".workspace").scrollTop = 0;
    window.scrollTo(0, 0);
  }

  function navigate(page) {
    if (location.hash !== "#" + page) history.pushState(null, "", "#" + page);
    return showPage(page);
  }

  function resetLanes(filter = "", project = "") {
    state.projectFilter = project;
    state.laneFilter = $("lane-state-filter").value = filter;
    state.search = $("lane-search").value = "";
    state.collapsedMatches = new Set();
    state.expandedLanes.clear();
    state.laneLimit = 40;
    state.itemLimits.clear();
  }

  $("project-map").onclick = event => {
    const cell = event.target.closest("[data-project]");
    if (!cell) return;
    resetLanes(cell.dataset.status, cell.dataset.project);
    navigate("tasks").catch(error => showToast("完整列表暂时无法加载：" + error.message, "err"));
  };

  function renderLanes(lanes) {
    const sel = $("project-select");
    const projects = [...new Set(lanes.map((l) => l.project_tag).filter(Boolean))];
    const prev = state.projectFilter;
    const choices = '<option value="">全部项目</option>' + projects.sort().map(p =>
      `<option value="${esc(p)}">${esc(p)}</option>`).join("");
    if (sel.lastChoices !== choices) {
      sel.innerHTML = choices;
      sel.lastChoices = choices;
    }
    sel.value = prev;

    const q = state.search.trim().toLowerCase();
    $("clear-filters").hidden = !(state.projectFilter || state.laneFilter || q);
    const filtered = lanes.map(l => ({...l, visibleItems: (l.items || []).filter(it => {
      if (state.laneFilter?.startsWith("flow:")) {
        if (state.laneFilter === "flow:today" ? !it.flow?.today : it.flow?.code !== state.laneFilter.slice(5)) return false;
      } else if (state.laneFilter && (it.presentation?.independent === false || businessState(it) !== state.laneFilter)) return false;
      if (!q || `${l.title} ${l.project_tag}`.toLowerCase().includes(q)) return true;
      return `${it.title} ${it.key} ${businessLabel(it)} ${it.presentation?.reason || ""}`.toLowerCase().includes(q);
    })})).filter((l) => {
      if (state.projectFilter && l.project_tag !== state.projectFilter) return false;
      if (state.laneFilter && !l.visibleItems.length) return false;
      if (q && !l.visibleItems.length && !`${l.title} ${l.project_tag}`.toLowerCase().includes(q)) return false;
      return true;
    });

    $("lanes-count").textContent = String(filtered.length);
    const matching = filtered.reduce((count, lane) => count + lane.visibleItems.length, 0);
    $("matching-items").textContent = `${matching} 项`;
    if (!filtered.length) {
      $("lanes-list").lastMarkup = null;
      $("lanes-list").innerHTML = `<p class="empty-note">${state.snap?.scope === "light" && state.snap.paging?.truncated ? "当前摘要中没有匹配项；请加载完整列表后再查看搜索结果。" : "没有匹配的项目或任务。"}</p>`;
      return;
    }

    const shown = filtered.slice(0, state.laneLimit);
    const markup = shown
      .map((l) => {
        const waits = [[l.counts?.dependency_wait, "等前置"], [l.counts?.blocked_dependencies, "受阻塞影响"]]
          .filter(([count]) => count > 0).map(([count, label]) => label + " " + count).join(" · ");
        const counts = l.status_counts || l.dispatch_counts || {};
        const independent = Object.values(counts).reduce((sum, value) => sum + Number(value || 0), 0);
        const pct = (n) => (independent ? ((Number(n || 0) / independent) * 100).toFixed(1) : "0");
        const open = q || state.laneFilter ? !state.collapsedMatches?.has(l.id) : state.expandedLanes.has(l.id);
        const limit = state.itemLimits.get(l.id) || 40;
        const moreItems = l.visibleItems.length > limit ?
          `<button type="button" class="more-work" data-more-items="${esc(l.id)}">查看更多 · 已显示 ${limit} / ${l.visibleItems.length}</button>` : "";
        const rowsHtml = open
          ? `<div class="lane-items">${l.visibleItems.slice(0, limit)
              .map(
                (it) => `<div class="lane-row" tabindex="0" role="button" data-inspect="${esc(it.id)}">
                  <span class="state-dot ${esc(businessState(it))}"></span>
                  <div class="lane-row-content"><div class="lane-row-title" title="${esc(it.title)}">${esc(it.title)}</div>
                    ${presentationText(it) ? `<p class="lane-reason">${esc(presentationText(it))}</p>` : ""}
                    ${!it.flow && it.presentation?.next_action ? `<p class="lane-reason">下一步：${esc(it.presentation.next_action)}</p>` : ""}
                    ${it.presentation?.independent === false ? `<p class="lane-reason">辅助步骤</p>` : ""}
                  </div>
                  <div class="lane-row-meta">
                    <span class="badge ${esc(businessState(it))}">${esc(businessLabel(it))}</span>
                  </div>
                </div>`
              )
              .join("")}${moreItems}${!l.visibleItems.length && l.total === 0 ? `<p class="empty-note">${esc(presentationText(l) || "尚未拆分工作项，由 Agent 整理下一步。")}</p>` : ""}${l.items_truncated ? `<p class="coverage-note">此分组已加载 ${l.items_returned} / ${l.items_total} 项。<button type="button" class="btn-ghost" data-load-full="true">加载完整列表</button></p>` : ""}</div>`
          : "";
        return `<div class="lane-card">
          <div class="lane-head" role="button" tabindex="0" aria-expanded="${open}" data-toggle-lane="${esc(l.id)}">
            <div class="lane-title">
              <span>${open ? "▾" : "▸"}</span>
              <span class="badge">${esc(l.project_tag)}</span>
              ${l.lane_kind ? `<span class="badge ${l.lane_kind === "执行队列" ? "ok" : ""}">${esc(l.lane_kind)}</span>` : ""}
              <span>${esc(l.title)}</span>
              <span class="badge ${esc(businessState(l))}">${esc(businessLabel(l))}</span>
            </div>
            <div class="subtle-meta mono">${esc(l.done)}/${esc(l.total)} · ${waits ? esc(waits) + " · " : ""}${esc(fmtTime(l.updated))}</div>
          </div>
          <div class="lane-bar">
            <div class="seg-done" title="已完成" style="width:${pct(counts.done ?? counts.completed)}%"></div>
            <div class="seg-run" title="执行中" style="width:${pct(counts.running)}%"></div>
            <div class="seg-ready" title="待推进" style="width:${pct(counts.queued ?? counts.executable)}%"></div>
            <div class="seg-rev" title="待复核" style="width:${pct(counts.review ?? counts.need_help)}%"></div>
            <div class="seg-blk" title="需要你处理" style="width:${pct(counts.human_required ?? counts.need_human_action)}%"></div>
          </div>
          ${rowsHtml}
        </div>`;
      })
      .join("") + (filtered.length > shown.length ?
        `<button type="button" class="more-work" data-more-lanes>查看更多任务组 · 已显示 ${shown.length} / ${filtered.length}</button>` : "");
    const list = $("lanes-list");
    if (list.lastMarkup !== markup || !list.childElementCount) {
      list.innerHTML = markup;
      list.lastMarkup = markup;
    }
  }

  function renderFlights(flights) {
    $("flights-count").textContent = String(flights.length);
    if (!flights.length) {
      $("flight-list").innerHTML = `<p class="empty-note">暂无派单或跨 Harness 唤醒记录。</p>`;
      return;
    }
    const statusMap = {
      delivered: { cls: "ok", text: "已送达" },
      held: { cls: "held", text: "已熔断" },
      uncertain: { cls: "blocked", text: "待确认" },
      failed: { cls: "err", text: "失败" },
      released: { cls: "ok", text: "已放行" },
      dismissed: { cls: "", text: "已忽略" },
    };
    $("flight-list").innerHTML = flights
      .map((f) => {
        const reviews = f.original_review_counts || {};
        const st = reviews.review_unconsumed ? {cls:"blocked",text:"已送达，原项未回写 "+reviews.review_unconsumed+" 项"}
          : reviews.awaiting_delivery ? {cls:"blocked",text:"已送达，原项复核待确认"}
          : reviews.acknowledged ? {cls:"ok",text:"原项已回证 "+reviews.acknowledged+" 项"}
          : statusMap[f.status] || { cls: "", text: "状态待确认" };
        const seqTxt = f.seqs && f.seqs.length ? `seq ${f.seqs.join(",")}` : f.seq ? `seq ${f.seq}` : "";
        return `<div class="flight-item">
          <div class="flight-route">
            <span class="route-hops">
              <span>${esc(f.from)}</span>
              <span class="plane">✈</span>
              <span>${esc(f.to)}</span>
            </span>
            <div style="display:flex;gap:6px;align-items:center">
              ${seqTxt ? `<span class="subtle-meta mono">${esc(seqTxt)}</span>` : ""}
              <span class="badge ${st.cls}">${esc(st.text)}</span>
              <span class="subtle-meta">${esc(fmtTime(f.at))}</span>
            </div>
          </div>
          <div class="flight-title" ${f.item_id ? `data-inspect="${esc(f.item_id)}"` : ""}>${esc(f.title)}</div>
          <div class="flight-detail">${esc(f.detail)}</div>
        </div>`;
      })
      .join("");
  }

  function judgmentHTML(d, entry) {
    const saved = entry.feedback || {};
    const scopes = [["item", "仅此原单"], ...(d.module && d.project_tag ? [["module", "同项目 · " + d.module]] : []),
      ...(d.project_tag ? [["project", "整个项目 · " + d.project_tag]] : []), ["global", "所有本地监督复核"]];
    const options = scopes.map(([key, name]) =>
      `<option value="${key}" ${saved.scope === key ? "selected" : ""}>${esc(name)}</option>`).join("");
    return `<article class="judgment" data-item="${esc(d.id)}" data-seq="${entry.seq}" data-vote="${esc(saved.vote)}">
      <h4>${esc(entry.label)} <small>${esc(fmtTime(entry.at))} · #${entry.seq}</small></h4>
      <p>${esc(entry.text)}</p>
      <div class="judgment-votes">
        <button type="button" class="chip" data-action="judge" data-vote="up" aria-pressed="${saved.vote === "up"}">👍 认同</button>
        <button type="button" class="chip" data-action="judge" data-vote="down" aria-pressed="${saved.vote === "down"}">👎 批评</button>
        <small role="status">${saved.vote ? "已记录" : ""}</small>
      </div>
      <div class="judgment-editor" hidden>
        <textarea class="hud-textarea" rows="3" maxlength="600" aria-label="评价理由">${esc(saved.reason)}</textarea>
        <div class="form-foot"><select class="hud-select" aria-label="适用范围">${options}</select>
          <button type="button" data-action="judge_save" class="btn-primary">保存评价</button></div>
        <small>后续复核会参考你的理由。评价不改变验收结果，也不会重新派工。</small>
      </div>
    </article>`;
  }

  async function editJudgment(target) {
    const card = target.closest(".judgment");
    const editor = card.querySelector(".judgment-editor");
    const input = editor.querySelector("textarea");
    const buttons = card.querySelectorAll(".judgment-votes button");
    if (target.dataset.action === "judge") {
      const vote = target.dataset.vote;
      const close = !editor.hidden && card.dataset.vote === vote;
      if (!card.hasAttribute("data-saved")) card.dataset.saved = card.dataset.vote;
      if (close) card.dataset.vote = card.dataset.saved;
      else card.dataset.vote = vote;
      buttons.forEach(b => b.setAttribute("aria-pressed", String(b.dataset.vote === card.dataset.vote)));
      input.placeholder = vote === "up" ? "哪一点判断值得保留？" : "哪一点判断有误？下次应该怎么判断？";
      editor.hidden = close;
      if (!close) input.focus();
      return;
    }
    if (!input.value.trim()) {
      input.focus();
      showToast("写下理由，帮助下次复核。", "err");
      return;
    }
    const controls = card.querySelectorAll("button,textarea,select");
    controls.forEach(el => { el.disabled = true; });
    try {
      const result = await apiPost("judgment_feedback", {item_id: card.dataset.item,
        decision_seq: Number(card.dataset.seq), vote: card.dataset.vote, reason: input.value.trim(),
        scope: editor.querySelector("select").value});
      input.value = result.reason;
      card.dataset.saved = card.dataset.vote;
      card.querySelector('[role="status"]').textContent = "已记录";
      editor.hidden = true;
      showToast("已保存判断反馈");
    } catch (err) {
      showToast("评价未保存：" + err.message, "err");
    } finally {
      controls.forEach(el => { el.disabled = false; });
    }
  }

  async function openItemDrawer(itemId) {
    if ($("detail-drawer").hidden) state.drawerTrigger = document.activeElement;
    const ticket = state.drawerTicket = Symbol();
    $("drawer-backdrop").hidden = false;
    $("detail-drawer").hidden = false;
    $("drawer-title").textContent = "加载任务详情…";
    $("drawer-eyebrow").textContent = "";
    $("drawer-body").scrollTop = 0;
    $("drawer-close").focus();
    setBackgroundInert(true);
    $("drawer-body").innerHTML = `<p class="empty-note">正在按需读取完整回执与事件记录…</p>`;
    try {
      const res = await fetch(`/api/hud/item?id=${encodeURIComponent(itemId)}`, { cache: "no-store" });
      const json = await res.json();
      if (ticket !== state.drawerTicket) return;
      if (!json.ok) throw new Error(json.error || "加载失败");
      const d = json.data;
      $("drawer-eyebrow").textContent = businessLabel(d);
      $("drawer-title").textContent = d.title;
      const pc = d.pass_counter;
      const pcText = pc ? `${pc.consecutive_passes}${pc.limit_cap > 0 ? "/" + pc.limit_cap : " · 未设次数上限"}${pc.held_reason ? " · " + pc.held_reason : ""}` : "未记录";
      const cp = d.checkpoint || {};
      const returnRows = d.original_return_reviews || [];
      const returnSummary = returnRows.map((r) => {
        const status = r.status === 'acknowledged' ?
            (r.verdict === 'completed' ? 'Completed' : 'Not completed')
          : r.status === 'review_unconsumed' ? '回合结束，原项未回写' : '待核原项复核';
        const next = r.recovery === 'queued_existing_typed_supervision'
          ? ' · 已进入现有安全复核队列'
          : r.recovery === 'existing_typed_supervision_owner' ? ' · 由原复核负责人接续'
          : r.status === 'review_unconsumed' ? ' · 未重放旧执行，待核原项负责路径' : '';
        return '#'+r.seq+' · g'+r.generation+' · '+status
          +(r.decision_seq ? ' · 决定 #'+r.decision_seq : '')+next;
      }).join('\n');
      $("drawer-body").innerHTML = `
        <span class="badge ${esc(businessState(d))}">${esc(businessLabel(d))}</span>
        <p class="status-reason">${esc(presentationText(d) || "正在同步具体原因。")}</p>
        ${!d.flow && d.presentation?.next_action ? `<p class="next-action">下一步：${esc(d.presentation.next_action)}</p>` : ""}
        ${d.presentation?.requires_human ? `<button type="button" class="btn-primary" data-kpi="need_human_action" data-target-item="${esc(d.id)}">查看依据并答复</button>` : ""}
        ${d.supervision?.category === "diagnostic_history" ? `<button class="chip" data-inspect="${esc(d.supervision.original_item_id)}">查看业务原单</button>` : ""}
        ${d.diagnostic_history?.length ? `<details class="technical-detail"><summary>原单诊断记录 · ${d.diagnostic_history.length}</summary>
          ${d.diagnostic_history.map(h => `<button class="brief-row" data-inspect="${esc(h.followup_item_id)}">
            <span>${esc(h.title)}</span><small>${h.same_generation && h.generation===d.attempt ? "本代线索" : "历史线索"} · ${h.seq ? "#"+esc(h.seq) : "G"+esc(h.source_generation)}</small></button>`).join("")}</details>` : ""}
        ${d.judgments?.length ? judgmentHTML(d, d.judgments[0]) : ""}
        ${d.history ? window.HudBoard.history(d) : ""}
        ${d.brief ? `<div class="detail-section"><h4>任务说明</h4><pre class="detail-pre">${esc(d.brief)}</pre></div>` : ""}
        ${d.criteria ? `<div class="detail-section"><h4>验收标准</h4><pre class="detail-pre">${esc(d.criteria)}</pre></div>` : ""}
        ${d.judgments?.length > 1 ? `<details class="technical-detail"><summary>此前的判断</summary>
          ${d.judgments.slice(1).map(j => judgmentHTML(d, j)).join("")}</details>` : ""}
        ${returnSummary ? `<div class="detail-section"><h4>回传复核</h4><pre class="detail-pre">${esc(returnSummary)}</pre></div>` : ""}
        <details class="technical-detail"><summary>技术详情与原始证据</summary>
        <pre class="detail-pre">${esc(JSON.stringify({state:d.state, key:d.key, generation:d.attempt, worker:d.worker}, null, 2))}</pre>
        <div class="inbox-actions" style="margin-top:0">
          <span class="badge pass">自动接力 ${esc(pcText)}</span>
          ${d.supervision?.category==="diagnostic_history" ? "" : `<button type="button" class="btn-secondary" data-reset-pass="${esc(d.id)}">清零自动计数</button>
          <button type="button" class="btn-primary" data-nudge-item="${esc(d.id)}" data-nudge-key="${esc(d.key)}">✈ 唤醒 Codex 复核</button>`}
        </div>
        ${cp.receipt_error ? `<div class="detail-section"><h4>回执解析错误</h4><pre class="detail-pre" style="border-color:var(--crit)">${esc(cp.receipt_error)}</pre></div>` : ""}
        ${cp.receipt ? `<div class="detail-section"><h4>结构化回执 (Receipt)</h4><pre class="detail-pre">${esc(JSON.stringify(cp.receipt, null, 2))}</pre></div>` : ""}
        ${cp.reply ? `<div class="detail-section"><h4>YonCode 原始回复</h4><pre class="detail-pre">${esc(cp.reply)}</pre></div>` : ""}
        ${d.evidence && Object.keys(d.evidence).length ? `<div class="detail-section"><h4>已记录证据 (Evidence)</h4><pre class="detail-pre">${esc(JSON.stringify(d.evidence, null, 2))}</pre></div>` : ""}
        <div class="detail-section">
          <h4>近期账本事件 (${(d.events || []).length})</h4>
          <pre class="detail-pre">${esc((d.events || []).map((e) => `#${e.seq} [${fmtTime(e.at)}] ${e.action}`).join("\n") || "无")}</pre>
        </div>
        </details>
      `;
    } catch (err) {
      if (ticket !== state.drawerTicket) return;
      $("drawer-body").innerHTML = `<p class="empty-note" style="color:var(--crit)">${esc(err.message)}</p>`;
    }
  }

  function setBackgroundInert(inert) {
    document.querySelectorAll(".app-header,.workspace,.skip-link").forEach(el => { el.inert = inert; });
  }

  function closeDrawer() {
    if ($("detail-drawer").hidden) return;
    state.drawerTicket = null;
    $("drawer-backdrop").hidden = true;
    $("detail-drawer").hidden = true;
    setBackgroundInert(false);
    state.drawerTrigger?.focus({preventScroll:true});
  }

  function openTailscaleModal() {
    const ts = (state.snap && state.snap.tailscale) || {};
    const linked = ts.serve_active && ts.serve_url;
    const how = ts.connected ? "已连接 Tailscale，未确认此端口的私网 HTTPS 入口。" :
      ts.installed ? "请先登录 Tailscale，再检查私网入口。" : "本机尚未检测到 Tailscale。";
    const command = ts.setup_script ? `pwsh -File "${ts.setup_script}"` : ts.serve_cmd;
    const copy = text => `<div class="code-box"><span>${esc(text)}</span>
      <button type="button" class="btn-secondary" data-copy="${esc(text)}">复制</button></div>`;
    $("ts-modal-body").innerHTML = linked
      ? `<p>在有访问权限的手机或电脑上连接 Tailscale，打开这个地址：</p>
         ${copy(ts.serve_url)}
         <p class="subtle-meta">私网 HTTPS · 任务、Token、每日评估和 PR 共用一个入口。</p>`
      : `<p>${esc(how)}</p>${command ? `<div class="detail-section">
           <h4>在看板主机检查配置</h4>${copy(command)}</div>` : ""}`;
    const t = state.timing;
    if (t) {
      const scope = {overview:"总览", tasks:"任务", desk:"待办与运行"}[t.scope];
      $("ts-modal-body").insertAdjacentHTML("beforeend", `<div class="network-reading">
        <h4>最近一次读取 · ${scope}</h4>
        <dl><div><dt>总耗时</dt><dd>${t.total} ms</dd></div>
        <div><dt>其中服务端</dt><dd>${t.server == null ? "—" : t.server + " ms"}</dd></div>
        <div><dt>传输数据</dt><dd>${t.bytes ? (t.bytes/1024).toFixed(1) + " KB" : "—"}</dd></div></dl>
        <p>总耗时包括服务端处理、网络传输和本机解析。点刷新可重新测量。</p></div>`);
    }
    $("ts-modal-backdrop").hidden = false;
    setBackgroundInert(true);
    $("ts-modal-close").focus();
  }

  function closeTailscaleModal() {
    if ($("ts-modal-backdrop").hidden) return;
    $("ts-modal-backdrop").hidden = true;
    setBackgroundInert(false);
    $("tailscale-btn").focus({preventScroll:true});
  }

  function connectSSE() {
    disconnect();
    if (document.hidden) return;
    const dot = $("sse-dot");
    const label = $("sse-label");
    try {
      const current = state.snap?.scope === state.scope && state.snap.revision;
      const since = current ? "&since=" + encodeURIComponent(current) : "";
      const es = new EventSource(`/api/hud/events?scope=${state.scope}${since}`);
      state.sse = es;
      es.addEventListener("open", () => {
        if (state.sse !== es) return;
        const ready = state.snap?.scope === state.scope;
        dot.className = ready ? "brand-dot live" : "brand-dot";
        label.textContent = ready ? "实时连接" : "同步中";
      });
      es.addEventListener("snapshot", (ev) => {
        if (state.sse !== es) return;
        try {
          applySnapshot(JSON.parse(ev.data));
          dot.className = "brand-dot live";
          label.textContent = "实时连接";
        } catch (error) {
          dot.className = "brand-dot error";
          label.textContent = "更新失败";
          showToast(error.message, "err");
        }
      });
      es.addEventListener("unavailable", () => {
        if (state.sse !== es) return;
        // Retain the last verified snapshot, never substitute zero counts.
        dot.className = "brand-dot error";
        label.textContent = state.snap ? "账本快照已过期" : "账本快照不可用";
      });
      es.onerror = () => {
        if (state.sse !== es) return;
        dot.className = "brand-dot error";
        label.textContent = "重连中…";
      };
    } catch (_) {
      dot.className = "brand-dot error";
      label.textContent = "轮询模式";
      const poll = () => fetchSnapshot(false, state.scope, true).catch(err => showToast(err.message, "err"));
      poll();
      if (!state.pollTimer) state.pollTimer = setInterval(poll, 5000);
    }
  }

  // Event delegation
  async function selectKpi(key, itemId) {
    state.harnessFilter = "";
    if (key === "need_help" || key === "need_human_action") {
      state.inboxFilter = key;
      document.querySelectorAll("#inbox-tabs .chip").forEach(c => c.classList.toggle("active", c.dataset.inbox === key));
      closeDrawer();
      await navigate("inbox");
      if (itemId && state.page === "inbox") {
        const card = document.querySelector(`[data-inbox-item="${CSS.escape(itemId)}"]`);
        if (!card) return showToast("这条待办已更新，请查看当前列表。");
        const basis = card.querySelector("[data-human-decision]");
        if (basis) basis.open = true;
        card.scrollIntoView({block:"start"});
        card.tabIndex = -1;
        card.focus({preventScroll:true});
      }
    } else if (key === "running" && !state.snap?.summary?.status_counts) {
      await navigate("running");
    } else {
      resetLanes(key);
      await navigate("tasks");
    }
  }

  const replyDrafts = new Map();
  const sending = new Set();
  $("inbox-list").addEventListener("click", event => {
    const button = event.target.closest("[data-compose-reply]");
    if (!button) return;
    const input = button.closest("article").querySelector("[data-reply-for]");
    input.scrollIntoView({block:"center"});
    input.focus({preventScroll:true});
  });
  $("inbox-harness").onchange = event => {
    state.harnessFilter = event.target.value;
    renderInbox(state.snap.attention_inbox);
  };
  $("inbox-list").addEventListener("input", ({target}) => {
    if (!target.matches("[data-reply-for],[data-note-for]")) return;
    const key = target.dataset.draft || target.closest("article").dataset.cardId;
    if (target.value) replyDrafts.set(key, target.value);
    else replyDrafts.delete(key);
  });
  document.addEventListener("click", async (ev) => {
    const target = ev.target.closest("[data-harness],[data-inbox],[data-kpi],[data-more-items],[data-more-lanes],[data-toggle-lane],[data-load-full],[data-inspect],[data-action],[data-nudge-item],[data-reset-pass],[data-copy]");
    if (!target) return;

    if (["judge", "judge_save"].includes(target.dataset.action)) {
      await editJudgment(target);
      return;
    }
    if (target.dataset.loadFull) {
      target.disabled = true;
      try { await ensureFullSnapshot(); } catch (err) { showToast(`完整列表暂时无法加载：${err.message}`, "err"); }
      finally { target.disabled = false; }
      return;
    }
    if (target.dataset.harness) {
      state.harnessFilter = state.harnessFilter === target.dataset.harness ? "" : target.dataset.harness;
      renderAll();
      return;
    }
    if (target.dataset.inbox) {
      state.inboxFilter = target.dataset.inbox;
      document.querySelectorAll("#inbox-tabs .chip").forEach((c) => c.classList.toggle("active", c.dataset.inbox === state.inboxFilter));
      renderInbox((state.snap && state.snap.attention_inbox) || []);
      return;
    }
    if (target.dataset.kpi) {
      try { await selectKpi(target.dataset.kpi, target.dataset.targetItem); } catch (err) { showToast(`完整列表暂时无法加载：${err.message}`, "err"); }
      return;
    }
    if (target.dataset.moreLanes != null || target.dataset.moreItems) {
      const id = target.dataset.moreItems;
      if (id) state.itemLimits.set(id, (state.itemLimits.get(id) || 40) + 40);
      else state.laneLimit += 40;
      renderLanes(state.snap.task_lanes);
      return;
    }
    if (target.dataset.toggleLane) {
      const id = target.dataset.toggleLane;
      if (state.laneFilter || state.search.trim()) {
        state.collapsedMatches ??= new Set();
        if (state.collapsedMatches.has(id)) state.collapsedMatches.delete(id);
        else state.collapsedMatches.add(id);
      } else if (state.expandedLanes.has(id)) state.expandedLanes.delete(id);
      else {
        state.expandedLanes.add(id);
        try { await ensureFullSnapshot(); } catch (err) { showToast(`完整列表暂时无法加载：${err.message}`, "err"); }
      }
      renderLanes((state.snap && state.snap.task_lanes) || []);
      return;
    }
    if (target.dataset.copy) {
      try {
        await navigator.clipboard.writeText(target.dataset.copy);
        showToast("已复制到剪贴板", "ok");
      } catch (_) {
        showToast("复制失败，请手动选中复制", "err");
      }
      return;
    }
    if (target.dataset.action === "release_held") {
      const entryId = target.dataset.entry;
      const noteEl = document.querySelector(`[data-note-for="${CSS.escape(entryId)}"]`);
      target.disabled = true;
      try {
        await apiPost("release_held", { entry_id: entryId, send_now: true, note: noteEl ? noteEl.value : "" });
        replyDrafts.delete(target.closest("article").dataset.cardId);
        showToast("已放行并清零 Pass Limit 计数，唤醒已发出", "ok");
        await fetchSnapshot(false);
      } catch (err) {
        showToast(`放行失败：${err.message}`, "err");
      } finally {
        target.disabled = false;
      }
      return;
    }
    if (target.dataset.action === "dismiss_held") {
      const entryId = target.dataset.entry;
      target.disabled = true;
      try {
        await apiPost("dismiss_held", { entry_id: entryId });
        replyDrafts.delete(target.closest("article").dataset.cardId);
        showToast("已忽略并重置熔断状态", "ok");
        await fetchSnapshot(false);
      } catch (err) {
        showToast(`操作失败：${err.message}`, "err");
      } finally {
        target.disabled = false;
      }
      return;
    }
    if (target.dataset.action === "reply_attention") {
      const id = target.dataset.id;
      const handoff = target.dataset.handoff;
      if (!handoff) {
        showToast("这条待办已更新，请刷新后查看当前需要你处理的事项。", "err");
        return;
      }
      const input = document.querySelector(`[data-reply-for="${CSS.escape(id)}"]`);
      const text = input ? input.value.trim() : "";
      if (!text) {
        showToast("请先填写答复", "err");
        return;
      }
      if (sending.has(handoff)) return;
      sending.add(handoff);
      target.disabled = true;
      target.textContent = "正在排队…";
      try {
        const result = await apiPost("reply_attention", { handoff_id: handoff, text });
        replyDrafts.delete(handoff);
        showToast(result.message, "ok");
        target.textContent = "已排队";
        fetchSnapshot(false).catch(() => showToast("已提交，列表刷新失败，请手动刷新。", "err"));
      } catch (err) {
        sending.delete(handoff);
        const button = document.querySelector(`[data-handoff="${CSS.escape(handoff)}"]`);
        if (button) {
          button.disabled = false;
          button.textContent = "发送到原会话";
        }
        showToast(`提交失败：${err.message}`, "err");
      }
      return;
    }
    if (target.dataset.resetPass) {
      target.disabled = true;
      try {
        await apiPost("reset_pass_limit", { item_id: target.dataset.resetPass });
        showToast("已清零该任务项的自动接力计数", "ok");
        await fetchSnapshot(false);
        openItemDrawer(target.dataset.resetPass);
      } catch (err) {
        showToast(`清零失败：${err.message}`, "err");
      } finally {
        target.disabled = false;
      }
      return;
    }
    if (target.dataset.nudgeItem) {
      const itemId = target.dataset.nudgeItem;
      const key = target.dataset.nudgeKey || itemId;
      target.disabled = true;
      try {
        await apiPost("send_wake", {
          item_id: itemId,
          item_key: key,
          message: `【Task HUD 人工唤醒】请核对任务键 ${key}（item_id=${itemId}）的最新 YonCode 回传与原始证据，按现有 SAMPLE 监督规则决定复核结论或下一步。`,
        });
        showToast(`已向监督会话发送唤醒（${key}）`, "ok");
        await fetchSnapshot(false);
      } catch (err) {
        showToast(`唤醒失败：${err.message}`, "err");
      } finally {
        target.disabled = false;
      }
      return;
    }
    if (target.dataset.inspect) {
      openItemDrawer(target.dataset.inspect);
    }
  });

  $("wake-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const btn = $("wake-submit");
    const msg = $("wake-message").value.trim();
    if (!msg) {
      showToast("请输入要发送的唤醒消息", "err");
      return;
    }
    btn.disabled = true;
    try {
      await apiPost("send_wake", {
        target_harness: $("wake-harness").value,
        target_id: $("wake-target").value.trim(),
        message: msg,
      });
      $("wake-message").value = "";
      showToast("跨 Harness 唤醒已发出并写入 Journal", "ok");
      await fetchSnapshot(false);
    } catch (err) {
      showToast(`唤醒发送失败：${err.message}`, "err");
    } finally {
      btn.disabled = false;
    }
  });

  function applyFilters() {
    state.laneLimit = 40;
    state.itemLimits.clear();
    state.collapsedMatches = new Set();
    if (state.page === "tasks" && state.snap?.scope === "tasks") renderLanes(state.snap.task_lanes);
  }
  let searchTimer;
  $("lane-search").addEventListener("input", ev => {
    state.search = ev.target.value;
    clearTimeout(searchTimer);
    searchTimer = setTimeout(applyFilters, 120);
  });
  $("project-select").addEventListener("change", ev => {
    state.projectFilter = ev.target.value;
    applyFilters();
  });
  $("lane-state-filter").addEventListener("change", ev => {
    state.laneFilter = ev.target.value;
    applyFilters();
  });
  $("clear-filters").onclick = () => {
    resetLanes();
    applyFilters();
  };
  $("refresh-btn").addEventListener("click", async () => {
    $("refresh-btn").disabled = true;
    try {
      if (state.page === "costs") await showCosts(true);
      else if (state.page === "analysis" && !$("worklog").hidden) await showWorklog(true);
      else await fetchSnapshot(true);
    } catch (error) {
      showToast(error.message, "err");
    } finally {
      $("refresh-btn").disabled = false;
    }
  });
  $("tailscale-btn").addEventListener("click", openTailscaleModal);
  $("ts-modal-close").addEventListener("click", closeTailscaleModal);
  $("ts-modal-backdrop").addEventListener("click", (ev) => {
    if (ev.target === $("ts-modal-backdrop")) closeTailscaleModal();
  });
  $("drawer-close").addEventListener("click", closeDrawer);
  $("drawer-backdrop").addEventListener("click", closeDrawer);
  function searchTasks() {
    resetLanes();
    navigate("tasks").catch(err => showToast(err.message, "err"));
    $("lane-search").focus({preventScroll:true});
  }
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "/" && !ev.ctrlKey && !ev.altKey && !ev.metaKey && !ev.isComposing &&
        !ev.target.closest("input,select,textarea,[contenteditable],[role=dialog]")) {
      ev.preventDefault();
      searchTasks();
    }
    if ((ev.key === "Enter" || ev.key === " ") && ev.target.matches('[role="button"].lane-head,[role="button"].lane-row')) {
      ev.preventDefault();
      ev.target.click();
    }
    if (ev.key === "Escape") {
      closeDrawer();
      closeTailscaleModal();
    }
  });

  // Live elapsed clock tick for running cards
  setInterval(() => {
    document.querySelectorAll("[data-elapsed]").forEach((el) => {
      const base = Number(el.dataset.base || 0);
      const orig = Number(el.dataset.elapsed || 0);
      const extra = Math.max(0, Math.floor((Date.now() - base) / 1000));
      el.textContent = fmtDuration(orig + extra);
    });
  }, 1000);

  function route() {
    const hash = location.hash.slice(1);
    if (hash === "changes") return location.replace("/hud/insights#changes");
    const page = hash || (new URLSearchParams(location.search).has("date") ? "eval-overview" : "overview");
    showPage(page).catch(error => showToast(error.message, "err"));
  }
  $("kpi-row").addEventListener("click", event => {
    const button = event.target.closest(".flow-toggle");
    if (!button) return;
    state.flowOpen = !state.flowOpen;
    button.setAttribute("aria-expanded", String(state.flowOpen));
    $("kpi-row").lastMarkup = $("kpi-row").innerHTML;
  });
  document.querySelector(".skip-link").onclick = event => {
    event.preventDefault();
    $("page-title").focus();
  };
  document.querySelector(".app-nav").addEventListener("click", event => {
    const link = event.target.closest("a[aria-current]");
    if (link && link.hash === location.hash) {
      event.preventDefault();
      scrollToTop();
    }
  });
  $("home-content").addEventListener("click", event => {
    if (event.ctrlKey || event.metaKey || event.shiftKey) return;
    if (event.target.closest("[data-search]")) {
      event.preventDefault();
      searchTasks();
    } else if (event.target.closest('a[href="#tasks"]')) resetLanes();
  });
  window.addEventListener("hashchange", route);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) disconnect();
    else if (!state.pending) {
      if (state.page === "running") window.HudBoard.pulse();
      connectSSE();
    }
  });
  route();
})();
