"""Resolve an independent readback against its own successful native tool calls."""
import json
import re
from pathlib import Path
from uuid import UUID

from attempt_evidence import redact_text

RECONCILED = "supervisor_readback_reconciled"
WITNESS_VERSION = 5
INSPECT = {"attempt_status", "certainty", "outcome", "known", "execution_terminal",
           "provider_called", "local_exit_confirmed", "remote_polling"}


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate fields in readback")
    return data


def _object(value):
    if isinstance(value, str):
        try:
            value = json.loads(value, object_pairs_hook=_unique)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _normalize_mcp_call(tool_name, raw_input):
    """Support both wrapper `mcp` tool calls and direct `mcp__<server>__<tool>` calls."""
    obj = _object(raw_input)
    if tool_name == "mcp":
        return obj
    if isinstance(tool_name, str) and tool_name.startswith("mcp__"):
        rest = tool_name[len("mcp__"):]
        if "__" in rest:
            server, name = rest.split("__", 1)
            return {"server_name": server, "tool_name": name, "arguments": obj}
    return None


def native_turn(workspace, session):
    """Use the final assistant message, not ACP progress or compression notices."""
    if str(UUID(session)) != session:
        raise ValueError("Invalid readback session")
    project = str(Path(workspace).resolve()).replace(':','-').replace('\\','-')
    path = Path.home()/'.yoncode'/'projects'/project/'transcripts'/f'{session}.jsonl'
    calls, results, final = {}, [], ""
    with path.open(encoding="utf8") as stream:
        for line in stream:
            event = json.loads(line)
            if event.get("sessionId") != session:
                raise ValueError("Readback session changed")
            message = event.get("message") or {}
            for part in message.get("content",[]):
                if not isinstance(part,dict):
                    continue
                key = part.get("toolUseId")
                if message.get("role")=="ASSISTANT":
                    if part.get("type")=="text":
                        final = part.get("text","")
                    if part.get("type")=="tool_use" and key:
                        normalized = _normalize_mcp_call(part.get("toolName"), part.get("input"))
                        if normalized is not None:
                            calls[key] = normalized
                            final = ""
                elif (message.get("role")=="USER" and part.get("type")=="tool_result"
                        and key in calls and part.get("isError") is False):
                    results.append((key,calls.pop(key),part.get("output")))
    return final, results


def _fields(answer):
    # A projection of exact JSON members is different from a verbatim text quote.
    fields = answer.get("fields")
    quote = answer.get("quote")
    if fields is None and isinstance(quote,str) and 8<=len(quote)<=120:
        fields = _object(quote) if quote.startswith("{") else _object("{"+quote+"}")
    if (isinstance(fields,dict) and set(fields)=={"attempt_filter","attempts","available"}
            and type(fields["attempt_filter"]) is int and fields["attempts"]==[] and fields["available"] is False):
        return fields
    if (isinstance(fields,dict) and 2<=len(fields) and set(fields)<=INSPECT
            and all(type(v) in (str,bool) for v in fields.values())):
        return fields
    return {}


def _same(row, data):
    return (data.get("item_id")==row["id"] and type(data.get("generation")) is int
            and data["generation"]==row["attempt"])


def _scope(row, call, data):
    args = call.get("arguments") or {}
    if not isinstance(args,dict):
        return None
    name = call.get("tool_name")
    if call.get("server_name")=="browser-ai" and name=="run_get":
        run = args.get("runId")
        result = data.get("data",data)
        if (run and isinstance(result,dict) and result.get("runId")==run
                and run in row.get("run_ids",())):
            return "run_get"
    if call.get("server_name")!="yonclaw_tasks":
        return None
    if name=="toolkit":
        request = args.get("status") or args.get("evidence")
        if not isinstance(request,dict):
            return None
        key = request.get("key")
        if key!=row["key"] or args.get("project_tag")!=row["project_tag"]:
            return None
        if data.get("id")==row["id"] and data.get("attempt")==row["attempt"]:
            return "status"
        if data.get("item_id")==row["id"] and data.get("attempt_filter")==row["attempt"]:
            return "evidence"
    if name!="task_call":
        return None
    action = args.get("action")
    params = args.get("arguments") or {}
    if not isinstance(params,dict):
        return None
    if (action=="inspect_attempt" and _same(row,data) and row["request"]
            and data.get("request_id")==params.get("request_id")==row["request"]):
        return action
    if action=="get_attempt_evidence" and data.get("item_id")==params.get("item_id")==row["id"]:
        if data.get("attempt_filter")==params.get("attempt")==row["attempt"]:
            return action
        if ("attempt" not in params and data.get("attempt_filter") is None
                and data.get("attempts")==[] and data.get("available") is False):
            return "empty_history"
    if (action=="get_supervision" and _same(row,data) and params.get("item_id")==row["id"]
            and data.get("task_id")==row["task_id"] and data.get("original_item_id")==row["id"]
            and data.get("goal_revision")==row["goal"] and data.get("plan_revision")==row["plan"]
            and data.get("independent") is True and data.get("lifecycle_state")==row["state"]):
        return "lifecycle"
    if (action=="get_supervisor_handoff" and _same(row,data) and data.get("state")!="stale"
            and params.get("handoff_id")==data.get("id") and data.get("task_id")==row["task_id"]
            and data.get("goal_revision")==row["goal"] and data.get("plan_revision")==row["plan"]):
        return action
    return None


def resolve(row, raw, results, facts=()):
    """Bind one exact observation. Neither this result nor a process exit is a write grant."""
    answer = _object(raw.strip().removeprefix("```json").removesuffix("```").strip())
    if (answer.get("route") not in ("continue","acceptance","wait","escalate")
            or not all(isinstance(answer.get(k),str) and answer[k].strip() for k in ("finding","next"))):
        return {}, {"error":"Invalid final readback"}
    fields, quote = _fields(answer), answer.get("quote")
    literal = isinstance(quote,str) and 8<=len(quote)<=120
    # A browser observation must trace to a run named in the original evidence,
    # not merely a different successful query from the same session.
    runs = set()
    for _, call, output in results:
        if (_scope(row,call,_object(output)) in ("evidence","get_attempt_evidence")
                and isinstance(output,str)):
            runs.update(re.findall(r'"runId"\s*:\s*"([a-zA-Z0-9_-]+)"',output.replace(chr(92)+'"', '"')))
    row = dict(row,run_ids=runs)
    reason = "No matching tool quote"
    for key, call, output in reversed(results):
        data = _object(output)
        scope = _scope(row,call,data)
        if not scope:
            if literal and isinstance(output,str) and quote in output:
                reason = "Unbound or stale tool result"
            continue
        if scope=="lifecycle":
            # A current reason can explain why dispatch is held even if the previous
            # handoff is stale. It cannot establish a dependency or business outcome.
            if literal and answer["route"]=="escalate":
                for reason_row in data.get("reasons") or ():
                    if isinstance(reason_row,dict) and quote in (reason_row.get("message") or ""):
                        return answer, dict(tool=key,source="lifecycle",state=row["state"],
                                            reason=reason_row.get("code"),quote=redact_text(quote))
            continue
        if fields and all(type(data.get(k)) is type(v) and data[k]==v for k,v in fields.items()):
            if scope=="inspect_attempt" and set(fields)<=INSPECT:
                return answer, dict(tool=key,source="inspect_attempt",fields=fields,request_id=row["request"])
            if scope in ("evidence","get_attempt_evidence") and "attempt_filter" in fields:
                return answer, dict(tool=key,source="evidence",fields=fields,item_id=row["id"],
                                    generation=row["attempt"])
        if literal and isinstance(output,str) and quote in output and not fields:
            return answer, dict(tool=key,source="mcp",operation=scope,quote=redact_text(quote))
    if literal and not fields:
        for fact in facts:
            if quote in fact["observation"]:
                return answer, dict(tool=fact["tool"],source="prior_trace",trace=row["trace"],
                                    quote=redact_text(quote))
    return {}, {"error":reason}


def readback(workspace, session, row, facts=()):
    raw, calls = native_turn(workspace,session)
    answer, proof = resolve(row,raw,calls,facts)
    return answer, dict(proof,completed_mcp=len(calls),witness_version=WITNESS_VERSION)


def review_turn(workspace, session, row, *, facts=(), mode=None):
    """A recommendation needs a live original query unless host PLAN mode forbids tools."""
    raw, calls = native_turn(workspace, session)
    answer = _object(raw.strip().removeprefix("```json").removesuffix("```").strip())
    if (answer.get("order") == row["order"]["seq"]
            and all(isinstance(answer.get(k),str) and answer[k].strip() for k in ("finding","next"))):
        for key, call, output in reversed(calls):
            source = _scope(row,call,_object(output))
            if source in ("get_attempt_evidence","inspect_attempt","status","evidence","lifecycle"):
                return answer, dict(tool=key,source=source)
        # In host-restricted PLAN mode, MCP tool calls are prohibited by the host;
        # accept a review grounded in the already-captured facts instead of failing into a deadlock.
        if mode == "PLAN":
            quote = answer.get("quote")
            if isinstance(quote, str) and 8 <= len(quote) <= 120:
                for fact in facts:
                    if quote in fact.get("observation", ""):
                        return answer, dict(tool=fact["tool"], source="prior_trace",
                                            trace=row.get("trace"), quote=redact_text(quote))
            if facts:
                return answer, dict(tool=facts[-1]["tool"], source="plan_prior_trace", trace=row.get("trace"))
    return {}, {"error":"Missing current order or generation-bound review query"}
