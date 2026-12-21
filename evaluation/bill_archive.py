"""Read-only joins: Hewitt checkpoint -> native MCP call -> Recorder -> observation."""
from collections import defaultdict
from contextlib import closing, contextmanager
from decimal import Decimal
import json
from pathlib import Path
import re
import sqlite3

from bill_verifier import AMOUNTS, EXPENSE, valid_id
from readback_evidence import native_turn, _object


@contextmanager
def snapshot(path):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        yield db


class Gap(Exception):
    """Missing or ambiguous provenance: do not grade the business value."""


def require(condition, reason):
    if not condition:
        raise Gap(reason)


# The checkpoint text narrows the search. It never proves who ran the browser.
CHECKPOINT = """
    SELECT e.seq, e.item_id, e.task_id, e.data, a.id AS request_id, a.generation,
           a.started, a.finished, a.provider_session_id AS session
      FROM events e JOIN task_classification t ON t.task_id=e.task_id
      JOIN attempts a ON a.task_id=e.task_id AND a.item_id=e.item_id
       AND a.id=json_extract(e.data,'$.request_id')
       AND a.generation=json_extract(e.data,'$.generation')
       AND a.provider_session_id=json_extract(e.data,'$.yoncode_session')
     WHERE e.action='checkpoint' AND t.project_tag IN (SELECT value FROM json_each(?))
       AND a.provider='yoncode' AND a.finished IS NOT NULL
"""
UUID = re.compile(r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b")


def invoice_rows(result):
    """Recognize invoice collections, not wallet search hits or duplicate projections."""
    if not isinstance(result, dict):
        return
    for parent in ("", "detail", "data", "api"):
        section = result.get(parent) if parent else result
        if not isinstance(section, dict):
            continue
        for key in ("expinvoicedetails", "invoiceRows", "invoices", "invoice", "invRows", "inv",
                    "invoiceAll", "invCore", "billingRows", "invRaw", "inv0", "invoice0"):
            rows = section.get(key)
            for i, row in enumerate(rows if isinstance(rows, list) else [rows]):
                if not isinstance(row, dict):
                    continue
                values = row.get("sums") if key == "invRaw" else row
                # Older detail.inv projections renamed just these two invoice
                # fields. Do not map expense-line net, or fill explicit nulls.
                if (parent == "detail" and key == "inv" and {"net", "tax", "nmny"} <= row.keys()
                        and not {"nuntaxmny", "ntaxmny"} & row.keys()):
                    values = dict(row, nuntaxmny=row["net"], ntaxmny=row["tax"])
                if isinstance(values, dict) and any(k in values for k in AMOUNTS):
                    yield ".".join(filter(None, (parent, key, str(i)))), row.get("id"), values


def document_header(result):
    """Do not attribute invoices by a user goal, an adjacent script or a partial match."""
    candidates = []
    for section in (result, result.get("detail"), result.get("data"), result.get("api")):
        if not isinstance(section, dict):
            continue
        for name in ("hdr", "header", "head", "detailHead", "scalarHeader"):
            header = section.get(name)
            if not isinstance(header, dict):
                continue
            if isinstance(header.get("presence"), dict) and isinstance(header.get("values"), dict):
                header = {k: v for k, v in header["values"].items() if header["presence"].get(k) is True}
            if valid_id(header.get("id")) and valid_id(header.get("code")):
                candidates.append((section, header))
    return candidates[0] if len(candidates) == 1 else ({}, {})


def expense_detail(section, header):
    if not all(k in header for k in EXPENSE):
        return None
    counts = section.get("counts", section.get("rawCounts"))
    counts = counts if isinstance(counts, dict) else {}
    for expense, invoice in (("exp", "inv"), ("expRows", "invRows"), ("expenseLines", "invoiceRows"),
                             ("expenseRows", "invoiceRows"), ("lines", "invoiceRows")):
        if expense in section:
            return header, section[expense], section.get(invoice), counts
    return header, None, None, {}


def discover(ledger, recorder, plan):
    """Propose pointers only. Replay reopens and verifies every selected source."""
    events = recorder.execute("""
        SELECT DISTINCT runId, executionId, json_extract(json,'$.payload.url') AS url
          FROM evidence WHERE kind='network' AND instr(json,?)>0
           AND json_extract(json,'$.payload.netType')='request'
           AND json_extract(json,'$.payload.url') IN (?,?)
    """, (plan["bill_api"], plan["bill_api"] + "/detail", plan["bill_api"] + "/save"))
    runs = defaultdict(list)
    for run, execution, url in events:
        runs[run].append((execution, url.endswith("/detail")))

    starts = {run: at / 1000 for run, at in recorder.execute(
        "SELECT id, json_extract(json,'$.createdAt') FROM entities WHERE kind='run'") if run in runs}
    anchors = {}
    for row in ledger.execute(CHECKPOINT + " AND e.seq<=? ORDER BY e.seq",
                              (json.dumps(plan["projects"]), plan["through"])):
        for run in set(UUID.findall(row["data"])) & starts.keys():
            if row["started"] <= starts[run] <= row["finished"]:
                anchors[run, row["request_id"]] = row["seq"]

    sources = []
    for (run, _), checkpoint in sorted(anchors.items(), key=lambda kv: kv[1]):
        observed, posted, headers = set(), set(), set()
        for execution, detail in runs[run]:
            row = recorder.execute("""
                SELECT json_extract(json,'$.sequence'), json_extract(json,'$.result')
                  FROM entities WHERE kind='execution' AND id=? AND json_extract(json,'$.runId')=?
                   AND json_extract(json,'$.state')='succeeded' AND json_extract(json,'$.purpose')=?
                   AND json_type(json,'$.result')='object'
            """, (execution, run, "observe" if detail else "execute")).fetchone()
            if not row:
                continue
            result = json.loads(row[1])
            if detail and any(invoice_rows(result)):
                observed.add(row[0])
            elif detail and expense_detail(*document_header(result)):
                headers.add(row[0])
            if not detail and isinstance(result.get("mid"), dict) and result["mid"].get("saveReqs"):
                posted.add(row[0])
        if observed or posted or headers:
            ref = dict(checkpoint=checkpoint, run_id=run, invoices=sorted(observed), save_bodies=sorted(posted))
            if headers:
                ref["expense_only"] = sorted(headers)
            sources.append(ref)
    return dict(plan, runs=sources, inventory={"checkpoint_candidates": len({r for r, _ in anchors})})


def _native_receipts(workspace, session, run):
    try:
        _, calls = native_turn(workspace, session)
    except (ValueError, OSError) as exc:
        raise Gap("original native session unavailable") from exc
    begin, executions = [], {}
    for _, call, output in calls:
        if call.get("server_name") != "browser-ai":
            continue
        args, data = _object(call.get("arguments")), _object(output)
        reply = data.get("data", data)
        if not isinstance(reply, dict) or reply.get("runId") != run["runId"]:
            continue
        if call.get("tool_name") == "run_begin":
            # Some older runs acquired their profile on the first execution.
            # Every actual execution must still bind the exact profile and space.
            require(args.get("goal") == run["goal"] == reply.get("goal")
                    and reply.get("profileId") in (None, run["profileId"])
                    and all(run.get(k) == reply.get(k) for k in ("createdAt", "browserRole")),
                    "run began with another goal or identity")
            begin.append(reply)
        if call.get("tool_name") == "browser_run" and args.get("runId") == run["runId"]:
            if (args.get("purpose") == reply.get("purpose") and reply.get("executionId")
                    and args.get("requestId", reply.get("requestId")) == reply.get("requestId")):
                executions[reply["executionId"]] = reply
        if call.get("tool_name") == "run_get" and args.get("runId") == run["runId"]:
            for final in reply.get("executions") or []:
                if not isinstance(final, dict):
                    continue
                key = final.get("executionId")
                pending = executions.get(key)
                if (pending and pending.get("state") == "running" and final.get("state") == "succeeded"
                        and all(pending.get(k) == final.get(k) for k in
                                ("runId", "requestId", "sequence", "startedAt", "purpose", "profileId"))
                        and pending.get("spaceId") in (None, final.get("spaceId"))):
                    executions[key] = final
    require(len(begin) == 1, "missing or ambiguous native run_begin")
    return executions


class Archive:
    def __init__(self, ledger, recorder, workspace, plan, ref):
        self.db = recorder
        self.api = plan["bill_api"]
        self.run = self.entity("run", ref["run_id"])
        require(self.run["runId"] == ref["run_id"] and self.run.get("spaceId")
                and self.run.get("profileId"), "missing run identity")
        row = ledger.execute(CHECKPOINT + " AND e.seq=? AND e.seq<=?",
                             (json.dumps(plan["projects"]), ref["checkpoint"], plan["through"])).fetchone()
        require(row and ref["run_id"] in UUID.findall(row["data"])
                and row["started"] <= self.run["createdAt"] / 1000 <= row["finished"],
                "wrong project, generation, request, run or time")
        require(ledger.execute("""SELECT 1 FROM attempt_evidence WHERE task_id=? AND item_id=?
            AND attempt=? AND session_id=? AND adapter='yoncode' AND trace_status='captured'""",
            (row["task_id"], row["item_id"], row["generation"], row["session"])).fetchone(),
            "no matching captured attempt")
        self.end = row["finished"] * 1000
        self.binding = {k: row[k] for k in ("item_id", "generation", "request_id")}
        self.receipts = _native_receipts(workspace, row["session"], self.run)
        self.network = [dict(event) for event in recorder.execute("""
            SELECT executionId AS execution, json_extract(json,'$.payload.netType') AS kind,
                   json_extract(json,'$.payload.requestId') AS request,
                   json_extract(json,'$.payload.t') AS at, json_extract(json,'$.payload.url') AS url,
                   json_extract(json,'$.payload.method') AS method, json_extract(json,'$.payload.status') AS status
              FROM evidence INDEXED BY evidence_run_cursor
             WHERE runId=? AND kind='network' AND instr(json,?)>0 ORDER BY cursor
        """, (ref["run_id"], self.api + "/"))]

    def entity(self, kind, key):
        row = self.db.execute("SELECT json FROM entities WHERE kind=? AND id=?", (kind, key)).fetchone()
        require(row, "missing Recorder " + kind)
        return json.loads(row[0], parse_float=Decimal)

    def step(self, seq, purpose):
        require(type(seq) is int, "invalid sequence")
        rows = self.db.execute("""SELECT id FROM entities WHERE kind='execution'
            AND json_extract(json,'$.runId')=? AND json_extract(json,'$.sequence')=?""",
            (self.run["runId"], seq)).fetchall()
        require(len(rows) == 1, "missing or ambiguous execution")
        key = rows[0][0]
        step = self.entity("execution", key)
        reply = self.receipts.get(key)
        # A native response can still say running. The terminal record must exist independently.
        require(reply and step.get("requestId") and reply.get("state") in ("running", "succeeded")
                and all(reply.get(k) == step.get(k) for k in
                        ("executionId", "requestId", "runId", "sequence", "purpose",
                         "spaceId", "profileId", "startedAt")), "unbound native execution")
        require(step.get("state") == "succeeded" and step["purpose"] == purpose
                and isinstance(step.get("result"), dict)
                and self.run["createdAt"] <= step["startedAt"] <= step["finishedAt"] <= self.end
                and all(step[k] == self.run[k] for k in ("runId", "profileId", "spaceId")),
                "wrong stage, time or browser identity")
        value = reply.get("result")
        if value is not None and not (isinstance(value, dict) and value.get("truncated") is True):
            require(json.loads(json.dumps(value), parse_float=Decimal) == step["result"],
                    "native result differs from Recorder")
        if purpose == "observe":
            obs = self.entity("observation", step.get("observationId"))
            require(all(obs[k] == step[k] for k in ("runId", "executionId", "sequence", "observationId"))
                    and reply.get("observationId", step["observationId"]) == step["observationId"]
                    and step["startedAt"] <= obs["observedAt"] <= self.end
                    and obs["value"] == step["result"], "observation differs from terminal execution")
        return step

    def requests(self, step, endpoint, *methods, response=True):
        events = [e for e in self.network if e["execution"] == step["executionId"]
                  and e["url"] == self.api + "/" + endpoint and e["method"] in methods
                  and type(e["at"]) in (int, float) and step["startedAt"] <= e["at"] <= step["finishedAt"]]
        requests = [e for e in events if e["kind"] == "request" and e["request"]]
        require(requests, "missing " + endpoint + " request")
        if response:
            for request in requests:
                matches = [e for e in events if e["kind"] == "response" and e["method"] == request["method"]
                           and e["request"] == request["request"] and e["at"] >= request["at"]]
                require(len(matches) == 1 and matches[0]["status"] == 200,
                        "missing successful " + endpoint + " response")
        return requests
