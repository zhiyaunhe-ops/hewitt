"""One private App Server per watcher, one non-persistent thread per original."""
from concurrent.futures import Future
from contextlib import closing, suppress
import itertools
import json
from pathlib import Path
import queue
import sqlite3
import subprocess
import sys
import threading
from uuid import UUID

from codex_workspace import project_turn
from hud_wake import DependencyWakeNotStarted
from return_signal import notify


class AppServer:
    def __init__(self, executable, workspace):
        self.process = subprocess.Popen(
            [str(executable), "app-server", "--listen", "stdio://"], cwd=workspace,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.lock = threading.Lock()
        self.ids = itertools.count(1)
        self.requests = {}
        self.streams = {}
        self.closed = False
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        try:
            self.call("initialize", {"clientInfo": {"name": "hewitt", "title": "Hewitt", "version": "1"}})
            self._send({"method": "initialized", "params": {}})
        except Exception:
            self.close()
            raise

    def _send(self, message):
        with self.lock:
            if self.closed:
                raise ConnectionError("Hewitt App Server disconnected")
            self.process.stdin.write((json.dumps(message) + "\n").encode())
            self.process.stdin.flush()

    def call(self, method, params):
        key = next(self.ids)
        future = Future()
        with self.lock:
            self.requests[key] = future
        try:
            self._send({"id": key, "method": method, "params": params})
            return future.result(timeout=60)
        finally:
            with self.lock:
                self.requests.pop(key, None)

    def _read(self):
        try:
            for line in self.process.stdout:
                msg = json.loads(line)
                if "id" in msg:
                    if "method" in msg:
                        # No UI and no authority to auto-approve server requests.
                        self._send({"id": msg["id"], "error": {"code": -32601, "message": "No interactive client"}})
                        continue
                    with self.lock:
                        future = self.requests.get(msg["id"])
                    if future:
                        if "error" in msg:
                            future.set_exception(RuntimeError("App Server refused RPC: " + str(msg["error"]["code"])))
                        else:
                            future.set_result(msg["result"])
                elif msg.get("method") in ("item/completed", "turn/completed"):
                    params = msg["params"]
                    with self.lock:
                        stream = self.streams.get(params["threadId"])
                    if stream is not None:
                        stream.put(params)
        finally:
            with self.lock:
                self.closed = True
                for future in self.requests.values():
                    if not future.done():
                        future.set_exception(ConnectionError("App Server disconnected"))
                for stream in self.streams.values():
                    stream.put(None)

    def close(self):
        with suppress(OSError):
            self.process.stdin.close()
        try:
            self.process.wait(5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.reader.join()
        self.process.stdout.close()


def collect_turn(thread_id, turn_id, stream):
    """Reduce native completed items only. Never store transcripts or raw tool payloads."""
    items = {}
    status = "interrupted"
    while True:
        event = stream.get()
        if event is None:
            break
        if event["threadId"] != thread_id:
            continue
        if "turn" in event:
            if event["turn"]["id"] == turn_id:
                status = event["turn"]["status"]
                break
        elif event.get("turnId") == turn_id:
            item = event["item"]
            if item["type"] in ("mcpToolCall", "commandExecution", "agentMessage"):
                items[item["id"]] = item
    result = project_turn(thread_id, {"id": turn_id, "status": status, "items": list(items.values())})
    # Only typed proposals are needed after the process exits.
    try:
        answer = json.loads(result["final_text"] or "")
    except ValueError:
        answer = None
    if not isinstance(answer, dict) or set(answer) not in (
            {"order","route","finding","next"}, {"order","route","finding","next","dependency"},
            {"order","route","finding","next","details"},
            {"version", "reviews"}, {"seq", "evidence_id", "owner", "condition", "observed"},
            {"seq", "evidence_id", "owner", "condition", "observed", "dependency"}):
        result["final_text"] = None
    return result


DEPENDENCY_READ_TOOLS = {
    "yonclaw_tasks": frozenset(("task_get_task","task_get_attempt_evidence","task_get_supervision",
                               "task_get_supervisor_handoff")),
}


def verify_dependency_review_scope(server, thread_id, response):
    """Require effective native read-only policy before any catch-up turn."""
    policy = response.get("sandboxPolicy", response.get("sandbox"))
    if (response.get("approvalPolicy") != "never" or not isinstance(policy, dict)
            or policy.get("type") != "readOnly" or policy.get("networkAccess", False) is not False):
        raise RuntimeError("Dependency review requires a confirmed read-only, non-approval sandbox")
    catalog = server.call("mcpServerStatus/list", {
        "threadId": thread_id, "limit": 100, "detail": "toolsAndAuthOnly"
    })
    if (not isinstance(catalog, dict) or not isinstance(catalog.get("data"), list)
            or catalog.get("nextCursor") or len(catalog["data"]) > 100):
        raise RuntimeError("Dependency review tool inventory is incomplete")
    inspected = set()
    for row in catalog["data"]:
        if (not isinstance(row, dict) or not isinstance(row.get("name"), str)
                or row["name"] in inspected
                or row["name"] not in DEPENDENCY_READ_TOOLS
                or not isinstance(row.get("tools"), dict) or row.get("serverCapabilities") is None
                or set(row["tools"]) - DEPENDENCY_READ_TOOLS.get(row["name"], frozenset())):
            raise RuntimeError("Dependency review has an unproven or writable MCP capability")
        inspected.add(row["name"])
        if row["name"] == "yonclaw_tasks" and not {
                "task_get_task", "task_get_attempt_evidence"}.issubset(row["tools"]):
            raise RuntimeError("Dependency review is missing a required Hewitt evidence tool")
    if "yonclaw_tasks" not in inspected:
        raise RuntimeError("Dependency review has no verified Hewitt evidence connection")


class BackgroundReviews:
    def __init__(self, journal, cursor, route, ledger):
        self.ledger = Path(ledger).resolve()
        self.journal, self.cursor = journal, cursor
        self.target = route["target_id"]
        self.workspace = Path(self.target.removeprefix("workspace:"))
        self.policy = route["review_policy"]
        self.binding_review_policy = self.policy
        self.policy_is_current = None
        self.route_id = route["review_thread_id"]
        if not self.target.startswith("workspace:") or not self.route_id:
            raise ValueError("Hewitt requires a bound workspace and review identity")
        if not self.workspace.is_absolute() or not Path(self.policy["executable"]).is_absolute():
            raise ValueError("Ephemeral reviews require an absolute workspace and App Server executable")
        self.server = None
        self.jobs = {}
        self.lock = threading.Lock()

    def busy(self, route, item):
        if (route.get("target_id") != self.target or route.get("review_policy") != self.binding_review_policy
                or route.get("review_thread_id") != self.route_id):
            raise RuntimeError("Review binding changed; restart the watcher")
        ids = {item["item_id"], *(p["item_id"] for p in item.get("waiting_parents", []))}
        from provider_capacity import memory_admission, memory_mode
        with closing(sqlite3.connect(self.ledger.as_uri() + "?mode=ro", uri=True)) as con:
            dynamic = memory_mode(con)
        with self.lock:
            if any(ids & active for active in self.jobs.values()):
                return True
            return memory_admission()[1] is not None if dynamic else len(self.jobs) >= 2

    def open(self):
        if self.server is None or self.server.closed:
            if self.server:
                self.server.close()
            server = AppServer(self.policy["executable"], self.workspace)
            try:
                models = server.call("model/list", {"limit": 100, "includeHidden": True})["data"]
                chosen = next((m for m in models if m.get("id") == self.policy["model"]), None)
                if chosen is None:
                    raise RuntimeError("Configured review model unavailable")
                allowed = chosen.get("supportedReasoningEfforts")
                if isinstance(allowed,list) and not any(
                        (e.get("reasoningEffort") if isinstance(e,dict) else e)
                        == self.policy["reasoning_effort"] for e in allowed):
                    raise RuntimeError("Configured review reasoning effort unavailable for that model")
            except Exception:
                server.close()
                raise
            self.server = server
        return self.server

    def submit(self, wake_id, item, message, *, verify_current=None):
        if self.policy_is_current and not self.policy_is_current():
            raise DependencyWakeNotStarted("Supervisor route changed before App Server selection")
        server = self.open()
        model, effort = self.policy["model"], self.policy["reasoning_effort"]
        catchup = item.get("dependency_catchup") is True
        params = {
            "cwd": str(self.workspace), "ephemeral": True, "model": model,
            "config": {"model_reasoning_effort": effort, "features": {"memories": False}},
            "developerInstructions": "只处理本次 Hewitt 原项及其直接依赖，从 yonclaw_tasks 读取原项和证据。不要搜索聊天历史、创建或联系其他 Codex 会话。未知写入先只读核证。"}
        if catchup:
            params.update(sandbox="read-only", approvalPolicy="never")
            params["config"]["web_search"] = "disabled"
            params["config"]["features"].update(shell_tool=False, apps=False, plugins=False,
                                                 request_permissions_tool=False, multi_agent=False)
            params["config"]["mcp_servers"] = {
                name: {"enabled_tools": sorted(tools)} for name,tools in DEPENDENCY_READ_TOOLS.items()
            }
            params["developerInstructions"] = (
                "只读复核以下原项和子项证据。只能报告已满足的等待条件及仍缺的验收证据。"
                "不写 Hewitt、业务系统、文件或配置，不启动执行者，不提出可自动执行的决定。")
        response = server.call("thread/start", params)
        thread = response["thread"]
        tid = str(UUID(thread["id"]))
        if (thread.get("ephemeral") is not True or thread.get("path") is not None
                or Path(thread["cwd"]).resolve() != self.workspace.resolve()
                or response["model"] != model or response["reasoningEffort"] != effort):
            server.call("thread/unsubscribe", {"threadId": tid})
            raise RuntimeError("App Server did not confirm ephemeral review policy")
        if catchup:
            try:
                verify_dependency_review_scope(server, tid, response)
                if not callable(verify_current) or verify_current() is not True:
                    raise DependencyWakeNotStarted("Dependency review original or grant changed before the native turn")
            except Exception:
                with suppress(Exception):
                    server.call("thread/unsubscribe", {"threadId": tid})
                raise  # no turn/start was attempted
        if self.policy_is_current and not self.policy_is_current():
            with suppress(Exception):
                server.call("thread/unsubscribe", {"threadId":tid})
            raise DependencyWakeNotStarted("Supervisor route changed before native turn/start")
        stream = queue.Queue()
        with server.lock:
            if tid in server.streams or server.closed:
                raise RuntimeError("No fresh App Server thread")
            server.streams[tid] = stream
        try:
            turn = server.call("turn/start", {"threadId": tid, "input": [{"type": "text", "text": message}]})["turn"]
            turn_id = str(UUID(turn["id"]))
            detail = f"Codex ephemeral {self.workspace}: thread {tid}, turn {turn_id}"
            self.journal.bind_ephemeral(wake_id, self.route_id, tid, turn_id, detail)
        except Exception as exc:
            with server.lock:
                server.streams.pop(tid, None)
            with suppress(Exception):
                server.call("thread/unsubscribe", {"threadId": tid})
            # The native process may already have invoked a tool. Do not replay.
            raise subprocess.TimeoutExpired("ephemeral turn/start", 60) from exc
        with self.lock:
            self.jobs[tid] = {item["item_id"], *(p["item_id"] for p in item.get("waiting_parents", []))}
        threading.Thread(target=self._finish, args=(server, wake_id, tid, turn_id, stream), daemon=True).start()
        notify(self.cursor)
        return {"ok": True, "thread_id": tid, "turn_id": turn_id, "stdout": detail}

    def _finish(self, server, wake_id, tid, turn_id, stream):
        try:
            result = collect_turn(tid, turn_id, stream)
            result["model"] = self.policy["model"]
            self.journal.finish_ephemeral(wake_id, result)
            print(f"Ephemeral {wake_id}: {result['status']}, tools={len(result['effective_tool_items'])}", flush=True)
        finally:
            with server.lock:
                server.streams.pop(tid, None)
            if not server.closed:
                try:
                    server.call("thread/unsubscribe", {"threadId": tid})
                except Exception as exc:
                    print(f"Ephemeral unsubscribe: {exc}", file=sys.stderr, flush=True)
            with self.lock:
                self.jobs.pop(tid, None)
            notify(self.cursor)
