"""Discover and replay local bill evidence. Never claims, writes, or votes on a task."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import sys
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "runtime"), str(ROOT / "dsh")]

from bill_archive import Archive, Gap, discover, document_header, expense_detail, invoice_rows, require, snapshot
from bill_restore import propose_restore, restore, visible_expense
from bill_verifier import compare_expense, parse_amount, unknown, valid_id, verify_calculation
from business_acceptance import requires_vat_bill


def scope(criteria):
    """The two known assignment templates; no free-text inference."""
    if requires_vat_bill(criteria):
        return "vat"
    if (isinstance(criteria, str) and "核净额+税=含税与合计" in criteria
            and "正式保存同号重开核持久值" in criteria):
        return "tax"
    return "other"


def bill_completions(ledger, plan):
    rows = ledger.execute("""
        SELECT e.seq, json_extract(i.payload,'$.criteria') FROM events e
        JOIN items i ON i.id=e.item_id AND i.task_id=e.task_id
        JOIN task_classification t ON t.task_id=e.task_id
        WHERE e.action='completed' AND e.seq<=? AND t.project_tag IN (SELECT value FROM json_each(?))
        ORDER BY e.seq""", (plan["through"], json.dumps(plan["projects"])))
    return [seq for seq, criteria in rows if scope(criteria) != "other"]


def historical_return(ledger, plan, seq):
    """Inspect only the proof and latest checkpoint available at completion.

    No review label, current item outcome or later attempt is an input to this check.
    """
    row = ledger.execute("""SELECT e.task_id, e.item_id, e.data, json_extract(i.payload,'$.criteria') AS criteria
        FROM events e JOIN items i ON i.id=e.item_id AND i.task_id=e.task_id
        JOIN task_classification t ON t.task_id=e.task_id
        WHERE e.seq=? AND e.seq<=? AND e.action='completed'
          AND t.project_tag IN (SELECT value FROM json_each(?))""",
        (seq, plan["through"], json.dumps(plan["projects"]))).fetchone()
    require(row, "no matching completion")
    proof = json.loads(row["data"])

    def previous(action):
        event = ledger.execute("""SELECT data FROM events WHERE task_id=? AND item_id=?
            AND action=? AND seq<? ORDER BY seq DESC LIMIT 1""",
            (row["task_id"], row["item_id"], action, seq)).fetchone()
        return json.loads(event[0]) if event else {}

    generation = previous("claimed").get("attempt")
    cp = previous("checkpoint")
    issues = []
    if (type(generation) is not int or cp.get("generation") != generation
            or not ledger.execute("""SELECT 1 FROM attempts WHERE item_id=? AND task_id=?
                AND generation=? AND id=? AND provider='yoncode'""",
                (row["item_id"], row["task_id"], generation, cp.get("request_id"))).fetchone()):
        issues.append("stale_or_missing_checkpoint")
    else:
        receipt = cp.get("receipt") if isinstance(cp.get("receipt"), dict) else {}
        results = receipt.get("results")
        if not results or not isinstance(results, list):
            issues.append("missing_results")
        elif any(not isinstance(r, dict) or r.get("outcome") != "observed"
                 or r.get("blockers") or r.get("error") for r in results):
            issues.append("unfinished_return")
        if (receipt.get("assignment_id") != row["item_id"] or receipt.get("format") != "toolkit.return.v1"
                or receipt.get("receipt_issues") or cp.get("receipt_error")):
            issues.append("invalid_receipt")

    if (proof.get("item_id") != row["item_id"] or type(proof.get("generation")) is not int
            or proof["generation"] != generation or not proof.get("request_id")
            or proof["request_id"] != cp.get("request_id")):
        issues.append("unbound_proof")
    template = scope(row["criteria"])
    observed = proof.get("observed")
    readback = observed.get("bill_readback") if isinstance(observed, dict) else None
    if template != "other" and (not isinstance(readback, dict)
                                or not all(isinstance(readback.get(k), dict) for k in ("save", "reopened"))):
        issues.append("missing_bill_readback")
    same = ("expected" in proof and "observed" in proof
            and json.dumps(proof["expected"], sort_keys=True) == json.dumps(observed, sort_keys=True))
    return dict(completed=seq, item_id=row["item_id"], generation=generation, scope=template, issues=issues,
                same_values=same)


def inspect_detail(archive, sequence, *, expense_only=False):
    step = archive.step(sequence, "observe")
    require(len(archive.requests(step, "detail", "GET", "POST")) == 1, "ambiguous detail requests")
    data = step["result"]
    require(data.get("ok", True) is True and data.get("detailFound", True) is True, "detail not found")
    envelope = data.get("detailEnvelope")
    api = data.get("api")
    if isinstance(api, dict) and "header" in api:
        require(api.get("http") == api.get("code") == 200, "detail API did not succeed")
    require(("responseCode" not in data or data["responseCode"] == 200)
            and (not isinstance(envelope, dict) or envelope.get("code") == 200),
            "detail application error")
    rows = list(invoice_rows(data))
    section, header = document_header(data)
    detail = expense_detail(section, header)
    require(detail is not None if expense_only else bool(rows), "missing selected detail projection")
    document = None
    if detail:
        comparison = compare_expense(*detail)
        document = dict(sequence=sequence, bill_id=header["id"], code=header["code"],
                        execution_id=step["executionId"],
                        observation_id=step["observationId"], comparison=comparison)
        dom = data.get("dom")
        if (isinstance(dom, dict) and isinstance(dom.get("viewport"), dict) and section is api):
            document["visible_expense"] = visible_expense(dom["viewport"], api.get("lines"), header["id"])
    if expense_only:
        return [], document
    result = []
    for path, key, row in rows:
        check = verify_calculation(row)
        prefix = path.split(".", 1)[0]
        source = data[prefix] if prefix in ("api", "detail", "data") else data
        bill_id = header.get("id") if source is section else None
        parent = row.get("pk_expensebill", bill_id)
        if valid_id(bill_id) and str(parent) != str(bill_id):
            check = unknown("row belongs to another bill")
            key = parent = None
        if not valid_id(key):
            key = None
            if check["status"] != "UNKNOWN":
                check = unknown("no stable invoice row id")
        result.append(dict(sequence=sequence, execution_id=step["executionId"],
                           observation_id=step["observationId"], path=path, row_id=key,
                           bill_id=parent if valid_id(parent) else None, check=check))
    return result, document


def replay_run(ledger, recorder, workspace, plan, ref):
    result = dict(checkpoint=ref["checkpoint"], run_id=ref["run_id"], invoices=[], expenses=[])
    try:
        archive = Archive(ledger, recorder, workspace, plan, ref)
    except Gap as exc:
        result["provenance"] = unknown(str(exc))
        if "restore" in ref or ref.get("save_bodies"):
            result["restore"] = result["provenance"]
        return result
    result.update(archive.binding)
    headers = ref.get("expense_only", [])
    for seq in ref.get("invoices", []) + headers:
        try:
            rows, expense = inspect_detail(archive, seq, expense_only=seq in headers)
            result["invoices"].extend(rows)
            if expense:
                result["expenses"].append(expense)
        except Gap as exc:
            if seq in headers:
                result["expenses"].append(dict(sequence=seq, comparison=unknown(str(exc))))
            else:
                result["invoices"].append(dict(sequence=seq, check=unknown(str(exc))))
    if "restore" in ref:
        try:
            result["restore"] = restore(archive, ref["restore"])
        except Gap as exc:
            result["restore"] = unknown(str(exc))
        except (KeyError, TypeError, ValueError, IndexError, AttributeError):
            result["restore"] = unknown("incomplete or unsupported restore evidence")
    elif ref.get("save_bodies"):
        result["restore"] = unknown("select the original restore stages before replay")
    return result


def _combined_status(rows):
    # A split or parent can change even if both versions still balance.
    parents = {str(row["bill_id"]) for row in rows if row.get("bill_id") is not None}
    amounts = {tuple(parse_amount(row["check"].get(k)) for k in ("net", "vat", "gross")) for row in rows}
    states = {row["check"]["status"] for row in rows}
    if len(parents) > 1 or len(amounts) > 1 or len(states) > 1:
        return "MIXED"
    return states.pop()


def summarize(reviews, runs):
    unique = defaultdict(list)
    fields = Counter()
    for run in runs:
        for row in run["invoices"]:
            for key, state in row["check"].get("fields", {}).items():
                fields[key + ":" + state] += 1
            if row.get("row_id") is not None:
                unique[str(row["row_id"])].append(row)
    return {
        "completions": len(reviews),
        "returns_with_gaps": sum(bool(review["issues"]) for review in reviews),
        "scope": Counter(review["scope"] for review in reviews),
        "issues": Counter(issue for review in reviews for issue in review["issues"]),
        "same_expected_observed": sum(review["same_values"] for review in reviews),
        "runs": len(runs),
        "unbound_runs": sum("provenance" in run for run in runs),
        "invoice_checks": Counter(row["check"]["status"] for run in runs for row in run["invoices"]),
        "field_gaps": fields,
        "expense_headers": Counter(doc["comparison"].get("header", doc["comparison"])["status"]
                                   for run in runs for doc in run["expenses"]),
        "visible_expenses": Counter(doc["visible_expense"]["status"] for run in runs
                                    for doc in run["expenses"] if "visible_expense" in doc),
        "unique_invoice_rows": Counter(_combined_status(rows) for rows in unique.values()),
        "persistence": Counter(run["restore"]["status"] for run in runs if "restore" in run),
    }


def replay(ledger, recorder, workspace, plan):
    seqs, sources = plan.get("completions", []), plan.get("runs", [])
    require(seqs or sources, "provide completions or run discovery first")
    require(len(seqs) == len(set(seqs)), "duplicate completion")
    require(len(sources) == len({(r["checkpoint"], r["run_id"]) for r in sources}), "duplicate run anchor")
    for source in sources:
        numbers = source.get("invoices", []) + source.get("expense_only", [])
        require(len(numbers) == len(set(numbers)), "duplicate detail observation")
    reviews = [historical_return(ledger, plan, seq) for seq in seqs]
    runs = [replay_run(ledger, recorder, workspace, plan, ref) for ref in sources]
    return dict(format="hewitt.bill-replay.v1", through=plan["through"],
                summary=summarize(reviews, runs), completions=reviews, runs=runs)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("plan", type=Path, help="local JSON input; use --discover first to collect run references")
    modes = cli.add_mutually_exclusive_group()
    modes.add_argument("--discover", action="store_true", help="emit a candidate plan, not verdicts")
    modes.add_argument("--summary", action="store_true", help="print counts only")
    cli.add_argument("--config", type=Path, default=Path.home() / ".dsh" / "yonclaw-tasks.json")
    cli.add_argument("--recorder", type=Path, default=Path.home() / ".browser-ai" / "browser-ai.sqlite")
    args = cli.parse_args()
    cfg = json.loads(args.config.read_text(encoding="utf-8-sig"))
    plan = json.loads(args.plan.read_text(encoding="utf-8-sig"))
    api = urlsplit(plan["bill_api"])
    if (api.scheme != "https" or not api.hostname or api.username is not None or api.query or api.fragment
            or not api.path.endswith("/bill") or not isinstance(plan["projects"], list) or not plan["projects"]):
        cli.error("expected an HTTPS bill endpoint and project list")
    if ("through" in plan or not args.discover) and type(plan.get("through")) is not int:
        cli.error("expected the last event sequence in through")
    try:
        with snapshot(cfg["db"]) as ledger, snapshot(args.recorder) as recorder:
            if args.discover:
                if "through" not in plan:
                    plan["through"] = ledger.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
                result = discover(ledger, recorder, plan)
                if "completions" not in result:
                    result["completions"] = bill_completions(ledger, plan)
                for ref in result["runs"]:
                    if len(ref["save_bodies"]) == 1:
                        stages = propose_restore(recorder, ref["run_id"], ref["save_bodies"][0])
                        if stages:
                            ref["restore"] = stages
            else:
                result = replay(ledger, recorder, cfg["workspace"], plan)
                if args.summary:
                    result = result["summary"]
    except Gap as exc:
        cli.error(str(exc))
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
