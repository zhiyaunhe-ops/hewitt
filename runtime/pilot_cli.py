"""Explicit operator CLI for the isolated source/review pilot."""

import argparse
import json
import sys

from pilot_dispatch import run_pool
from pilot_store import PILOT_ACTIONS, PilotStore
from providers import load_provider
from runtime import ACTIONS, TaskError

ROUTER_ACTIONS = frozenset(("routing_state", "get_trigger", "route_trigger", "service_status",
                           "get_task", "get_history", "get_event", "state"))


def tools_list(store):
    result = []
    for action in sorted(ROUTER_ACTIONS):
        desc, fields, required = (PILOT_ACTIONS | ACTIONS)[action]
        params = {key: kind if isinstance(kind, dict) else {"type": kind, **(
            {"items": {"type": "string"}} if kind == "array" else {})} for key, kind in fields.items()}
        result.append({"name": "task_" + action, "description": desc,
            "inputSchema": {"type": "object", "properties": params, "required": required,
                            "additionalProperties": False}})
    return result


def mcp(store):
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except ValueError:
            continue
        if request.get("id") is None:
            continue
        params = request.get("params") or {}
        method = request.get("method")
        response = {"jsonrpc": "2.0", "id": request["id"]}
        if method == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "hewitt-source-pilot-router", "version": "1"}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": tools_list(store)}
        elif method == "tools/call":
            try:
                name = params.get("name") or ""
                if not name.startswith("task_") or name[5:] not in ROUTER_ACTIONS:
                    raise TaskError("Action is unavailable to the isolated router role")
                result = {"content": [{"type": "text", "text": json.dumps(
                    store.call(name[5:], params.get("arguments") or {}), ensure_ascii=False)}], "isError": False}
            except (TaskError, KeyError, TypeError, ValueError) as error:
                result = {"content": [{"type": "text", "text": str(error)}], "isError": True}
        else:
            print(json.dumps({**response, "error": {"code": -32601, "message": "Method not found"}}), flush=True)
            continue
        print(json.dumps({**response, "result": result}, ensure_ascii=False), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, help="Dedicated pilot ledger")
    modes = parser.add_subparsers(dest="mode", required=True)
    call = modes.add_parser("call")
    call.add_argument("action")
    modes.add_parser("mcp")
    run = modes.add_parser("workers")
    run.add_argument("--provider", required=True)
    run.add_argument("--concurrency", type=int, default=1)
    run.add_argument("--once", action="store_true")
    args = parser.parse_args()
    try:
        store = PilotStore(args.db)
        if args.mode == "call":
            print(json.dumps(store.call(args.action, json.load(sys.stdin)), ensure_ascii=False))
        elif args.mode == "mcp":
            mcp(store)
        else:
            print(json.dumps({"daemon": "isolated pilot", "database": store.db}), flush=True)
            run_pool(store, lambda: load_provider(args.provider), concurrency=args.concurrency,
                     once=args.once, emit=lambda result: print(json.dumps(result, ensure_ascii=False), flush=True))
    except (TaskError, OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
