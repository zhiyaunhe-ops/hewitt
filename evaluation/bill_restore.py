"""Adapter for recorded MDF restore runs. It never executes the archived script."""
from datetime import datetime
from decimal import Decimal
import json
import re
import zlib

from bill_archive import Gap, require
from bill_verifier import (AMOUNTS, EXPENSE, compare_lines, fail, parse_amount, passed, unknown, valid_id,
                           verify_calculation, verify_persistence, verify_totals)
from readback_evidence import _unique


# Pointers, never expected values. Ambiguity calls for selecting the original
# stages, not searching the possible combinations for one that passes.
STAGES = {
    "open": ("execute", "mdf.billNo"),
    "before": ("observe", "info.vmData.subset.id"),
    "post": ("execute", "mid.saveReqs"),
    "detail": ("observe", "data.counts.expensebillbs"),
    "listing": ("execute", "clicked"),
    "rows": ("observe", "st.rows"),
    "link": ("execute", "r.viaLink"),
    "grid": ("observe", "out.tables"),
    "modal": ("observe", "st.cellExcl"),
    "reload": ("execute", "net.header.id"),
}


def propose_restore(recorder, run, post):
    selected = {}
    last = 0
    for name, (purpose, field) in STAGES.items():
        rows = recorder.execute("""
            SELECT json_extract(json,'$.sequence') FROM entities WHERE kind='execution'
            AND json_extract(json,'$.runId')=? AND json_extract(json,'$.sequence')>?
            AND json_extract(json,'$.purpose')=?
            AND json_extract(json,'$.state')='succeeded' AND json_type(json,?) IS NOT NULL
        """, (run, last, purpose, "$.result." + field))
        matches = [seq for seq, in rows if name not in ("open", "before") or seq < post]
        if len(matches) != 1:
            if name in ("grid", "modal"):
                continue
            return None
        last = selected[name] = matches[0]
        if name == "post" and last != post:
            return None
    return selected


def save_body(body):
    """A byte-indexed zlib POST, not network requestShape, a preview or the response."""
    require(isinstance(body, dict) and 0 < len(body) <= 2**20, "missing save bytes")
    try:
        require(all(type(v) is int for v in body.values()), "invalid save bytes")
        packed = bytes(body[str(n)] for n in range(len(body)))
        decoder = zlib.decompressobj()
        raw = decoder.decompress(packed, 4 * 2**20)
        require(decoder.eof and not decoder.unused_data, "partial or oversized save body")
        envelope = json.loads(raw, object_pairs_hook=_unique)
        data = json.loads(envelope["data"], parse_float=Decimal, object_pairs_hook=_unique)
        require(isinstance(data, dict), "missing posted header")
        return envelope["billnum"], data
    except (ValueError, KeyError, TypeError, zlib.error) as exc:
        raise Gap("unreadable save bytes") from exc


def _amounts(row, keys):
    return {name: row.get(key) for name, key in zip(AMOUNTS, keys)}


def _header(row):
    return dict(_amounts(row, ("ntotaluntaxmny", "ntotaltaxmny", "nsummny")),
                id=row.get("id"), code=row.get("code"), currency=row.get("vcurrency_name"),
                attachmentCount=row.get("attachmentCount"))


def _lines(rows, keys):
    return [dict(_amounts(row, keys), id=row.get("id")) for row in rows]


def _display(value):
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,3}(,[0-9]{3})+(\.[0-9]+)?", value):
        return value.replace(",", "")
    return value


def visible_expense(viewport, lines, bill_id):
    """Compare one visible expense row with its same-observation detail.

    A virtual grid can translate its columns without changing scrollLeft.
    Neither an offscreen column nor a template label proves what is visible.
    """
    if (not isinstance(lines, list) or len(lines) != 1 or not isinstance(lines[0], dict)
            or not valid_id(lines[0].get("id")) or str(lines[0].get("pk_expensebill", bill_id)) != str(bill_id)):
        return unknown("ambiguous detail row")
    labels, cells = viewport.get("visibleHeaders"), viewport.get("visibleCells")
    if not isinstance(labels, list) or not isinstance(cells, list):
        return unknown("missing viewport")
    required = ("Amount Excl. VAT", "VAT Amount", "Amount Incl. VAT")
    if any(labels.count(name) != 1 for name in required):
        return unknown("VAT columns not uniquely visible in this viewport")
    displayed, table, difference = {}, None, None
    for key in EXPENSE:
        matches = [cell for cell in cells if isinstance(cell, dict) and cell.get("column") == key]
        if len(matches) != 1:
            return unknown("no unique visible " + key)
        cell = matches[0]
        parts = str(cell.get("fieldid", "")).split("|")
        if len(parts) != 4 or not parts[0] or parts[1:] != ["expensebillbs", key, "0_textCell"]:
            return unknown("visible field belongs to another grid or row")
        if table and table != parts[0]:
            return unknown("mixed grids")
        table = parts[0]
        value = parse_amount(_display(cell.get("text")))
        expected = parse_amount(lines[0].get(key))
        if value is None or expected is None:
            return unknown("missing display or detail value for " + key)
        if value != expected:
            difference = fail("visible value differs from detail: " + key,
                              displayed=str(value), detail=str(expected))
        displayed[key] = str(value)
    return difference or passed(displayed=displayed)


def _invoice_views(grid, modal, bill, invoices):
    """Compare two distinct surfaces. An empty cell is different from an absent probe."""
    tables = [t for t in grid["out"]["tables"] if t["fid"] == bill + "|expinvoicedetails_MDFtable"]
    require(len(tables) == 1 and len(invoices) == 1, "ambiguous invoice table")
    table, view = tables[0], modal["st"]
    rows = [r["cells"] for r in table["rows"] if r["cells"]]
    require(len(rows) == 1 and view["modalOpen"] is True and view["invoiceNo"] == invoices[0]["no"]
            and view["invoiceNo"]
            and rows[0][table["heads"].index("Invoice No.")] == view["invoiceNo"], "different invoice")
    grid_row = [_display(rows[0][table["heads"].index(k)]) for k in ("Excl. VAT", "VAT Amount", "Incl. VAT")]
    stored = verify_calculation(invoices[0])
    require(stored["status"] == "PASS", "invalid source invoice")
    checks = {}
    for key, values in (("grid", grid_row), ("modal", [view.get(k) for k in ("cellExcl", "cellTax", "cellIncl")])):
        record = dict(zip(AMOUNTS, map(_display, values)))
        if key == "modal" and record["nuntaxmny"] == "" and any(
                cell.get("fid", "").endswith("|nuntaxmny|0_textCell") and cell.get("t") == ""
                for cell in view["headers"]):
            checks[key] = fail("invoice modal: net cell is blank")
        else:
            check = verify_calculation(record)
            if check["status"] == "PASS" and any(Decimal(check[k]) != Decimal(stored[k])
                                                 for k in ("net", "vat", "gross")):
                check = fail(key + ": amounts differ from detail")
            checks[key] = check
    return checks


def restore(archive, selectors):
    """Read A before editing, B at POST, C by GET and again through the list."""
    steps = {}
    last, finished = 0, 0
    for name, (purpose, _) in STAGES.items():
        if name in ("grid", "modal") and name not in selectors:
            continue
        step = archive.step(selectors[name], purpose)
        require(last < step["sequence"] and finished <= step["startedAt"], "ambiguous stage order")
        require(step["result"].get("ok") is True, "unsuccessful " + name)
        steps[name] = step
        last, finished = step["sequence"], step["finishedAt"]
    results = {name: step["result"] for name, step in steps.items()}
    for name in ("open", "detail", "link", "reload"):
        require(len(archive.requests(steps[name], "detail", "GET")) == 1, "ambiguous detail read")
    archive.requests(steps["listing"], "list", "POST")
    save = archive.requests(steps["post"], "save", "POST", response=False)
    writes = [e for e in archive.network if e["kind"] == "request"
              and e["url"].rsplit("/", 1)[-1].lower().startswith(("save", "submit"))
              and steps["open"]["startedAt"] <= e["at"] <= finished]
    require(len(save) == 1 and writes == save, "cannot isolate one save")

    opening = results["open"]
    mdf = opening["mdf"]
    before = results["before"]["info"]["vmData"]["subset"]
    code, goal = before["code"], archive.run["goal"]
    require(code and code == opening["code"] and re.search(r"\b" + re.escape(code) + r"\b", goal)
            and "保存还原" in goal and mdf["mode"] == "browse", "no predeclared restore of this bill")
    require(archive.run.get("browserRole") and opening["workbench"]["admin"] is False,
            "employee context not established")
    bodies = results["post"]["mid"]["saveReqs"]
    require(len(bodies) == 1 and bodies[0]["u"].split("?")[0] == archive.api + "/save"
            and bodies[0]["m"] == "POST", "unbound posted body")
    bill, posted = save_body(bodies[0]["reqBody"])
    require(bill and bill == mdf["billNo"] and before["pubts"] == posted["pubts"]
            and before["cfinaceorg"]
            and before["cfinaceorg"] == posted["cfinaceorg"], "wrong record version or organization")

    detail, reload = results["detail"]["data"], results["reload"]["net"]
    require(detail["status"] == detail["code"] == reload["http"] == reload["code"] == 200,
            "detail did not succeed")
    stored, reopened = detail["header"], reload["header"]
    require(mdf["transaction"] and mdf["template"]
            and mdf["transaction"] == before["bustype"] == posted["bustype"] == stored["bustype"]
            and mdf["template"] == posted["itplid"] == stored["itplid"] == reopened["itplid"],
            "different transaction or template")
    require(datetime.fromisoformat(stored["pubts"]) > datetime.fromisoformat(before["pubts"])
            and stored["pubts"] == reopened["pubts"], "stale or changed detail revision")
    link, ui = results["link"], results["reload"]["st"]
    require(results["listing"]["clicked"] is True and any(
            code in row.split() for row in results["rows"]["st"]["rows"])
            and link["r"]["found"] is True and link["r"]["viaLink"] is True
            and link["state"]["hasBill"] is True, "list navigation not established")
    require(link["state"]["headerFields"][bill + "|code_text"] == code == ui["billNo"]
            and set(ui["statusTags"]) == {"To be Submitted"}, "same non-draft bill not established")

    checks = verify_persistence(*map(_header, (before, posted, stored, reopened)))
    if any(row.get("draft") is True for row in (posted, stored, reopened)):
        checks["draft"] = fail("draft flag contradicts formal reopening")
    expected = parse_amount(before.get("nsummny"))
    for name, source in (("link", link["state"]), ("reload", ui)):
        gross = parse_amount(_display(source.get("totals", {}).get("incl")))
        if gross is None or expected is None:
            checks["displayed_gross"] = unknown(name + ": no displayed total")
            break
        if gross != expected:
            checks["displayed_gross"] = fail(name + ": displayed total differs from original")
            break
    else:
        checks["displayed_gross"] = passed()
    count = detail["counts"]["expensebillbs"]
    first = _lines(detail["lines"], ("nexpensemny", "ntaxmny", "nsummny"))
    second = _lines(reload["lines"], ("exp", "tax", "sum"))
    checks["detail_totals"] = verify_totals(_header(stored), first, count)
    checks["reopened_totals"] = verify_totals(_header(reopened), second, count)
    if checks["detail_totals"]["status"] == checks["reopened_totals"]["status"] == "PASS":
        checks["lines"] = compare_lines(first, second)
    checks["save_ack"] = unknown("missing matched save response or business acknowledgement")
    try:
        archive.requests(steps["post"], "save", "POST")
    except Gap:
        pass
    else:
        if bodies[0].get("code") == 200:
            checks["save_ack"] = passed()
    if archive.run["state"] != "completed":
        checks["recorder"] = unknown("Recorder run not completed")
    # A display defect is a separate assertion, not a discrepancy in storage.
    outcomes = {v["status"] for k, v in checks.items() if k != "displayed_gross"}
    status = "FAIL" if "FAIL" in outcomes else "UNKNOWN" if "UNKNOWN" in outcomes else "PASS"
    if "grid" in results and "modal" in results:
        try:
            checks.update(_invoice_views(results["grid"], results["modal"], bill, reload["inv"]))
        except (Gap, KeyError, IndexError, ValueError, TypeError):
            checks["invoice_views"] = unknown("incomplete or ambiguous UI evidence")
    return dict(status=status, checks=checks, target=verify_calculation(_header(before)),
                recorder_state=archive.run["state"],
                executions={k: s["executionId"] for k, s in steps.items()})
