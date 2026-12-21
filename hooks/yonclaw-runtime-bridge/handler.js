/**
 * Keep YonClaw task claims alive across compaction and record why a session stopped.
 *
 * Compaction and quota exhaustion end a turn without a tool call, so nothing in the
 * conversation can report them. This hook writes what the model cannot: a lease renewal
 * before the transcript is summarized, and a session event with the reason afterwards.
 *
 * CommonJS on purpose: a hook folder has no package.json "type", so Node treats handler.js
 * as CJS. OpenClaw loads it through dynamic import(), which bridges CJS and reads `default`.
 */
const { spawnSync } = require("node:child_process");
const { appendFileSync, existsSync, mkdirSync, readFileSync, statSync, writeFileSync } = require("node:fs");
const { homedir } = require("node:os");
const { dirname, join } = require("node:path");

const DEFAULT_RUNTIME = join(__dirname, "..", "..", "runtime");
const LEASE_SECONDS = 900;
const CALL_TIMEOUT_MS = 12000;
const LOG_LIMIT = 262144;

const ROUTES = {
  "session:compact:before": "compact_before",
  "session:compact:after": "compact_after",
  "gateway:shutdown": "exit",
  "gateway:pre-restart": "exit",
  "command:new": "exit",
  "command:reset": "exit",
  "command:stop": "stop",
};

function here() {
  return typeof __dirname === "string" ? __dirname : process.cwd();
}

function readTarget() {
  try {
    const raw = JSON.parse(readFileSync(join(here(), "target.json"), "utf8"));
    return { runtime: raw.runtime, python: raw.python };
  } catch {
    return {};
  }
}

function resolveRuntime() {
  const target = readTarget();
  const runtime = process.env.YONCLAW_HOME || target.runtime || DEFAULT_RUNTIME;
  const python = process.env.YONCLAW_PYTHON || target.python || "python";
  return {
    python,
    app: join(runtime, "app.py"),
    db: process.env.YONCLAW_TASK_DB || join(runtime, "data", "tasks.sqlite3"),
  };
}

function log(line) {
  try {
    const dir = join(homedir(), ".openclaw", "logs");
    mkdirSync(dir, { recursive: true });
    const file = join(dir, "yonclaw-runtime-bridge.log");
    if (existsSync(file) && statSync(file).size > LOG_LIMIT) writeFileSync(file, "");
    appendFileSync(file, `${new Date().toISOString()} ${line}\n`);
  } catch {
    /* logging must never break a hook */
  }
}

function call(action, args) {
  const { python, app, db } = resolveRuntime();
  if (!existsSync(app)) throw new Error(`runtime not found: ${app}`);
  const result = spawnSync(python, ["-X", "utf8", app, "--db", db, "call", action], {
    input: JSON.stringify(args || {}),
    encoding: "utf8",
    timeout: CALL_TIMEOUT_MS,
    windowsHide: true,
  });
  if (result.error) throw new Error(`${action}: ${result.error.message}`);
  if (result.status !== 0) throw new Error(`${action}: ${String(result.stderr || "").trim().slice(0, 300)}`);
  const parsed = JSON.parse(String(result.stdout || "").trim());
  if (parsed.ok !== true) throw new Error(`${action}: ${parsed.error}`);
  return parsed.data;
}

function optionalNumber(value) {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? Math.round(value) : undefined;
}

function workerName(context) {
  return String((context && (context.sessionKey || context.sessionId)) || "openclaw").slice(0, 80);
}

function liveClaims(context) {
  const view = call("reattach", { worker: workerName(context), limit: 5 });
  const items = Array.isArray(view.items) ? view.items : [];
  return { view, items, live: items.filter((item) => item.claim_token) };
}

function uniqueTasks(items, limit) {
  return [...new Set(items.map((item) => item.task_id))].slice(0, limit);
}

function beforeTokens(context) {
  const value = optionalNumber(context && context.tokenCount);
  return value === undefined ? undefined : { before: value };
}

function afterTokens(context) {
  const before = optionalNumber(context && context.tokensBefore);
  const after = optionalNumber(context && context.tokensAfter);
  const counts = {};
  if (before !== undefined) counts.before = before;
  if (after !== undefined) counts.after = after;
  return Object.keys(counts).length ? counts : undefined;
}

function record(route, event) {
  const context = event.context || {};
  const worker = workerName(context);

  if (route === "compact_before") {
    const { live } = liveClaims(context);
    for (const item of live.slice(0, 3)) {
      call("heartbeat", { item_id: item.item_id, claim_token: item.claim_token, lease_seconds: LEASE_SECONDS });
    }
    const messageCount = optionalNumber(context.messageCount);
    const tokens = beforeTokens(context);
    for (const taskId of uniqueTasks(live, 2)) {
      call("session_event", {
        reason: "compact",
        task_id: taskId,
        worker,
        note: `compaction start${messageCount !== undefined ? ` (${messageCount} messages)` : ""}`,
        ...(tokens ? { tokens } : {}),
      });
    }
    if (live.length && Array.isArray(event.messages)) {
      const kept = live.map((item) => item.key).slice(0, 3).join(", ");
      event.messages.push(
        `🧷 yonclaw-tasks：压缩前已为 ${kept} 续租 ${LEASE_SECONDS / 60} 分钟。压缩后先调 task_reattach 取回 claim_token，不要重新 claim。`,
      );
    }
    return `compact_before live=${live.length}`;
  }

  if (route === "compact_after") {
    const { items } = liveClaims(context);
    const tokens = afterTokens(context);
    const tasks = uniqueTasks(items, 2);
    for (const taskId of tasks) {
      call("session_event", {
        reason: "compact",
        task_id: taskId,
        worker,
        note: "compaction complete",
        ...(tokens ? { tokens } : {}),
      });
    }
    if (tasks.length && Array.isArray(event.messages)) {
      const delta =
        tokens && tokens.before !== undefined && tokens.after !== undefined
          ? ` ${tokens.before.toLocaleString()} → ${tokens.after.toLocaleString()} tokens。`
          : "";
      event.messages.push(`🧷 压缩完成。${delta}先调 task_reattach，再继续；不要重新 claim。`);
    }
    return `compact_after tasks=${tasks.length}`;
  }

  const { live } = liveClaims(context);
  const reason = route === "stop" ? "stop" : "exit";
  const source = typeof context.reason === "string" ? ` (${context.reason})` : "";
  let recorded = 0;
  for (const taskId of uniqueTasks(live, 3)) {
    call("session_event", { reason, task_id: taskId, worker, note: `${route}${source}`.slice(0, 200) });
    recorded += 1;
  }
  return `${reason} tasks=${recorded}`;
}

const handler = async (event) => {
  try {
    if (!event || typeof event !== "object") return;
    const route = ROUTES[`${event.type}:${event.action}`];
    if (!route) return;
    log(`${event.type}:${event.action} ${record(route, event)}`);
  } catch (error) {
    log(`${event.type}:${event.action} failed: ${error instanceof Error ? error.message : String(error)}`);
  }
};

module.exports = handler;
module.exports.default = handler;
module.exports.handler = handler;
