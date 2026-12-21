/**
 * Dispatch synthetic hook events against a temporary database and assert what landed.
 * Run with: node test-handler.mjs
 */
import { spawnSync } from "node:child_process";
import { createRequire } from "node:module";
import { mkdtempSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const runtime = join(here, "..", "..", "runtime");
const db = join(mkdtempSync(join(tmpdir(), "yonclaw-hook-")), "tasks.sqlite3");
const PYTHON = process.env.YONCLAW_PYTHON || (process.platform === "win32" ? "python" : "python3");
process.env.YONCLAW_HOME = runtime;
process.env.YONCLAW_TASK_DB = db;

const failures = [];
function check(name, condition, detail) {
  if (condition) {
    console.log(`  ok   ${name}`);
  } else {
    failures.push(name);
    console.log(`  FAIL ${name}${detail ? ` -> ${detail}` : ""}`);
  }
}

function cli(action, args = {}) {
  const result = spawnSync(PYTHON, ["-X", "utf8", join(runtime, "app.py"), "--db", db, "call", action], {
    input: JSON.stringify(args),
    encoding: "utf8",
  });
  if (result.status !== 0) throw new Error(`${action}: ${result.stderr}`);
  return JSON.parse(result.stdout).data;
}

const task = cli("create_task", { title: "hook smoke", goal: "prove the bridge writes" });
cli("add_item", { task_id: task.id, key: "batch-001", title: "batch 1" });
const claim = cli("claim", { task_id: task.id, worker: "sess-1" });

const require = createRequire(import.meta.url);
const viaRequire = require(join(here, "handler.js"));
const viaImport = (await import(pathToFileURL(join(here, "handler.js")).href)).default;

console.log("module loading");
check("require returns a function", typeof viaRequire === "function");
check("dynamic import exposes default", typeof viaImport === "function");

console.log("session:compact:before");
const before = { type: "session", action: "compact:before", messages: [], context: { messageCount: 42, tokenCount: 240000, sessionKey: "sess-1" } };
await viaImport(before);
check("pushes one chat notice", before.messages.length === 1, JSON.stringify(before.messages));
check("notice names the recovery tool", before.messages.some((line) => line.includes("task_reattach")));

const afterRenew = cli("reattach", { worker: "sess-1" });
check("claim still live", afterRenew.live === 1);
check("lease renewed past the default 300s", afterRenew.items[0].seconds_left > 600, String(afterRenew.items[0].seconds_left));
check("token unchanged", afterRenew.items[0].claim_token === claim.claim_token);

const stateBefore = cli("state");
check("digest records compact with token count", stateBefore.tasks[0].last_session?.tokens?.before === 240000, JSON.stringify(stateBefore.tasks[0].last_session));

console.log("session:compact:after");
await viaRequire({ type: "session", action: "compact:after", messages: [], context: { tokensBefore: 240000, tokensAfter: 61000, sessionKey: "sess-1" } });
const stateAfter = cli("state");
check("after event adds tokens.after", stateAfter.tasks[0].last_session?.tokens?.after === 61000, JSON.stringify(stateAfter.tasks[0].last_session));

console.log("gateway:shutdown");
await viaImport({ type: "gateway", action: "shutdown", context: { reason: "shutdown", sessionKey: "sess-1" } });
const events = cli("get_task", { task_id: task.id }).events.map((event) => event.action);
check("shutdown writes session_exit", events.includes("session_exit"), events.slice(0, 6).join(","));

console.log("command:stop");
await viaImport({ type: "command", action: "stop", context: { sessionKey: "sess-1" } });
const afterStop = cli("get_task", { task_id: task.id }).events.map((event) => event.action);
check("stop writes session_stop", afterStop.includes("session_stop"));

console.log("unrelated event");
await viaImport({ type: "message", action: "sent", context: {} });
check("unknown events are ignored without throwing", true);

console.log("log file");
const logPath = join(process.env.USERPROFILE || process.env.HOME || "", ".openclaw", "logs", "yonclaw-runtime-bridge.log");
const logText = readFileSync(logPath, "utf8");
check("log records the dispatched events", logText.includes("compact:before") && logText.includes("compact_after"));

if (failures.length) {
  console.error(`\n${failures.length} failing check(s): ${failures.join(", ")}`);
  process.exit(1);
}
console.log("\nall hook checks passed");
