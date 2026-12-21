"""Start a fresh project conversation on the existing Codex daemon."""
from contextlib import contextmanager
import json
import re
from pathlib import Path
import subprocess
import threading


class _ProxyStream:
    """Expose the CLI proxy's full-duplex pipes to websocket-client."""

    def __init__(self, proc):
        self.proc = proc

    def send(self, data):
        return self.proc.stdin.write(data)

    def recv(self, size):
        return self.proc.stdout.read(size)

    def gettimeout(self):
        return None

    def close(self):
        self.proc.stdin.close()


@contextmanager
def daemon(executable):
    import websocket

    proc = subprocess.Popen([str(executable), "app-server", "proxy"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0,
                            stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    # Bound only the private proxy connection, never the daemon or model turn.
    timer = threading.Timer(25, proc.kill)
    timer.start()
    try:
        ws = websocket.create_connection("ws://localhost/", socket=_ProxyStream(proc),
                                         suppress_origin=True, http_no_proxy=["localhost"])
        next_id = 0

        def call(method, params):
            nonlocal next_id
            next_id += 1
            ws.send(json.dumps({"id": next_id, "method": method, "params": params}))
            while True:
                msg = json.loads(ws.recv())
                if msg.get("id") != next_id or "method" in msg:
                    continue
                if "error" in msg:
                    raise RuntimeError(f"Codex {method}: {msg['error']['message']}")
                return msg["result"]

        call("initialize", {"clientInfo": {"name": "hewitt", "title": "Hewitt", "version": "1"}})
        ws.send(json.dumps({"method": "initialized", "params": {}}))
        yield call
    finally:
        timer.cancel()
        proc.stdin.close()
        proc.stdout.close()
        if proc.poll() is None:
            proc.kill()
        proc.wait()


_OUTPUT_REF = re.compile(
    r"(?<![0-9a-f-])(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9a-f]{16,64})(?![0-9a-f-])",
    re.IGNORECASE)


def _hewitt_results(result):
    """Read only structured Hewitt responses, never prompt text or tool inputs."""
    for block in result.get("content") or []:
        if not isinstance(block, dict) or block.get("type") != "text":
            continue
        try:
            body = json.loads(block.get("text", ""))
        except (TypeError, ValueError):
            continue
        if isinstance(body, dict):
            yield body


def _attempt_refs(result):
    for body in _hewitt_results(result):
        if not isinstance(body.get("attempts"), list):
            continue
        for row in body["attempts"]:
            if (isinstance(row, dict) and row.get("item_id") == body.get("item_id")
                    and row.get("attempt") == body.get("attempt_filter")
                    and isinstance(row.get("id"), str)):
                yield row["id"]


def _record_handoff_reads(item, result, handoffs, verifications):
    for body in _hewitt_results(result):
        if (item["tool"] in ("task_call", "task_get_supervisor_handoff")
                and isinstance(body.get("id"), str) and body["id"] == body.get("handoff_id")
                and isinstance(body.get("packet"), dict) and isinstance(body.get("updated"), (float, int))):
            handoffs[body["id"]] = body["updated"]
        request = body.get("recovery")
        if (item["tool"] == "toolkit" and isinstance(request, dict)
                and request.get("purpose") == "verify" and request.get("state") == "queued"
                and body.get("id") == request.get("item_id") and body.get("attempt") == request.get("expected_attempt")
                and isinstance(request.get("id"), str) and type(request.get("revision")) is int):
            verifications[request["id"]] = request["revision"]


def read_supervisor_turn(executable, thread_id, turn_id):
    """Read the exact native turn; a missing result is not termination."""
    with daemon(executable) as call:
        thread = call("thread/read", {"threadId": thread_id, "includeTurns": True})["thread"]
    if thread.get("id") != thread_id:
        return None
    turns = [t for t in thread.get("turns", []) if t.get("id") == turn_id]
    if len(turns)!=1:
        return None
    return project_turn(thread_id, turns[0])


def project_turn(thread_id, turn):
    """Same evidence rules for thread/read and private native event streams."""
    turn_id = turn["id"]
    messages=[i.get("text") for i in turn.get("items",[])
              if i.get("type")=="agentMessage" and i.get("phase")=="final_answer"]
    observed=[]
    refs={}
    attempt_reads = {}
    handoffs, verifications = {}, {}
    for item in turn.get("items",[]):
        if item.get("status")!="completed" or not isinstance(item.get("id"),str):
            continue
        kind=item.get("type")
        if kind=="mcpToolCall":
            result=item.get("result")
            if (not isinstance(result,dict) or item.get("error") or result.get("isError")
                    or not (result.get("content") or result.get("structuredContent"))):
                continue
            # Model-visible result references may be used when the native
            # item UUID is not shown to it. Never inspect tool arguments or
            # export result bodies. Ambiguous references cannot bind proof.
            visible=json.dumps([result.get("content"),result.get("structuredContent")],ensure_ascii=False)[:262144]
            for ref in set(m.group(0).lower() for m in _OUTPUT_REF.finditer(visible)):
                refs.setdefault(ref,set()).add(item["id"])
            if item.get("server") == "yonclaw_tasks":
                if item.get("tool") in ("task_call", "task_get_attempt_evidence"):
                    for ref in _attempt_refs(result):
                        attempt_reads.setdefault(ref, []).append(item["id"])
                if item.get("tool") in ("task_call", "task_get_supervisor_handoff", "toolkit"):
                    _record_handoff_reads(item, result, handoffs, verifications)
        elif kind=="commandExecution":
            if item.get("exitCode")!=0 or not item.get("aggregatedOutput"):
                continue
        else:
            continue
        observed.append(item["id"])
    return {"thread_id":thread_id,"turn_id":turn_id,"status":turn.get("status"),"effective_tool_items":observed,
            "effective_tool_references":{r:sorted(ids) for r,ids in refs.items()},
            "hewitt_result_references": attempt_reads,
            "hewitt_handoff_reads": handoffs, "hewitt_verification_reads": verifications,
            "final_text":messages[0] if len(messages)==1 else None}


def read_turn_status(executable,thread_id,turn_id):
    turn=read_supervisor_turn(executable,thread_id,turn_id)
    return turn.get("status") if turn else None


def review_chat_busy(executable, workspace, thread_id, policy):
    with daemon(executable) as call:
        thread = call("thread/read", {"threadId":thread_id, "includeTurns":True})["thread"]
    if thread["id"] != thread_id or Path(thread["cwd"]).resolve() != Path(workspace).resolve():
        raise ValueError("Fixed review chat does not belong to this workspace")
    if not isinstance(policy,dict) or not all(isinstance(policy.get(k),str) and policy[k].strip()
                                               for k in ("model","reasoning_effort")):
        raise ValueError("监督路由未配置模型及推理强度；回执留在队列")
    actual = (thread.get("model"),thread.get("reasoningEffort"))
    expected = (policy["model"],policy["reasoning_effort"])
    if actual != expected:
        raise ValueError(f"监督路由身份不符：要求 {expected}，宿主返回 {actual}；未投递，回执留队")
    return any(t["status"] == "inProgress" for t in thread["turns"])


def queued_review_turn(executable, thread_id, marker):
    with daemon(executable) as call:
        thread = call("thread/read", {"threadId":thread_id,"includeTurns":True})["thread"]
    matches = [t["id"] for t in thread["turns"] if any(
        i.get("type") == "userMessage" and any(c.get("type")=="text" and c.get("text","").startswith(marker)
                                               for c in i.get("content", [])) for i in t["items"])]
    return matches[0] if len(matches)==1 else None


def start_supervisor(executable, workspace, message, *, output_schema=None, thread_id=None):
    root = Path(workspace)
    if not root.is_absolute() or not root.is_dir():
        raise ValueError("Codex supervisor requires an existing absolute workspace")
    if thread_id:
        import uuid
        marker = "Hewitt-Receipt:" + str(uuid.uuid4())
        payload = marker + "\n" + message
        result = subprocess.run([str(executable),"queue","--thread",thread_id,"--resume","--message",payload],
                                capture_output=True,text=True,encoding="utf8",errors="replace",timeout=25,
                                creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        if result.returncode:
            raise RuntimeError("Codex queue rejected receipt: " + result.stderr[:300])
        return {"ok":True,"thread_id":thread_id,"stdout":f"Codex workspace {root}: thread {thread_id}, queued {marker}"}
    with daemon(executable) as call:
        thread = call("thread/start", {"cwd": str(root)})["thread"]
        if Path(thread["cwd"]).resolve() != root.resolve():
            raise RuntimeError("Codex opened a different supervisor workspace")
        params = {"threadId": thread["id"], "input": [{"type": "text", "text": message}]}
        if output_schema is not None:
            params["outputSchema"] = output_schema
        turn = call("turn/start", params)["turn"]
        if turn.get("status") not in ("inProgress", "completed"):
            raise RuntimeError(f"Codex did not accept the supervisor turn: {turn.get('status')}")
        return {"ok": True, "harness": "codex", "thread_id": thread["id"], "turn_id": turn["id"],
                "stdout": f"Codex workspace {root}: thread {thread['id']}, turn {turn['id']}"}
