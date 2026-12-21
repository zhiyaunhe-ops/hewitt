"""Offline bill checks. A PASS describes exactly one assertion, never a whole task."""
from decimal import Decimal, InvalidOperation, localcontext
import re


AMOUNTS = ("nuntaxmny", "ntaxmny", "nmny")  # net, VAT, gross
EXPENSE = ("nexpensemny", "ntaxmny", "nsummny")


def unknown(reason):
    return {"status": "UNKNOWN", "reason": reason}


def fail(reason, **values):
    return {"status": "FAIL", "reason": reason, **values}


def passed(**values):
    return {"status": "PASS", **values}


def parse_amount(value):
    if type(value) not in (str, int, float, Decimal):
        return None
    text = str(value)
    if not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", text):
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    parts = number.as_tuple()
    if not -12 <= parts.exponent <= 15 or len(parts.digits) > 15:
        return None
    return number


def _amounts(row):
    return tuple(parse_amount(row.get(key)) for key in AMOUNTS)


def valid_id(value):
    return (type(value) in (str, int) and bool(str(value).strip())
            and str(value).strip().lower() not in ("[missing]", "[null]", "[undefined]"))


def verify_calculation(row):
    """Exact posted values, not tax eligibility, the rate, or an inferred missing VAT."""
    if not isinstance(row, dict):
        return unknown("missing amounts")
    net, vat, gross = amounts = _amounts(row)
    if None in amounts:
        gaps = {}
        for key, value in zip(AMOUNTS, amounts):
            if value is None:
                gaps[key] = "absent" if key not in row else "null" if row[key] is None else "invalid"
        return dict(unknown("missing or invalid: " + ", ".join(gaps)), fields=gaps)
    values = dict(net=str(net), vat=str(vat), gross=str(gross))
    with localcontext() as ctx:
        ctx.prec = 60
        delta = gross - (net + vat)
    if delta:
        return fail("gross differs from net + VAT", delta=str(delta), **values)
    return passed(**values)


def verify_totals(header, lines, expected_count):
    """Only use a complete detail collection. A save payload may contain just a delta."""
    if (not isinstance(lines, list) or not lines or type(expected_count) is not int
            or expected_count != len(lines)):
        return unknown("complete detail collection not established")
    ids = set()
    totals = [Decimal(0)] * len(AMOUNTS)
    with localcontext() as ctx:
        ctx.prec = 60
        for i, line in enumerate(lines):
            if not isinstance(line, dict) or not valid_id(line.get("id")) or str(line["id"]) in ids:
                return unknown("missing or repeated line id")
            ids.add(str(line["id"]))
            check = verify_calculation(line)
            if check["status"] != "PASS":
                return dict(check, line=i)
            totals = [a + b for a, b in zip(totals, _amounts(line))]
    check = verify_calculation(header)
    if check["status"] != "PASS":
        return check
    if tuple(totals) != _amounts(header):
        return fail("line totals differ from header", sums=list(map(str, totals)))
    return passed(lines=len(lines), sums=list(map(str, totals)))


def compare_expense(header, lines, invoices, counts):
    """Reconcile *observed* expense and invoice rows separately, within one detail read.

    Expense VAT can be booked differently from invoice VAT. A difference between
    the two collections is a measured delta, not an assumed accounting error.
    """
    if not valid_id(header.get("id")) or not valid_id(header.get("code")):
        return unknown("missing expense bill identity")

    amounts = tuple(parse_amount(header.get(key)) for key in EXPENSE)
    if None in amounts:
        return unknown("missing or invalid expense header amounts")

    def collection(rows, keys, expected_count):
        if not isinstance(rows, list) or not rows:
            return unknown("no rows observed")
        if expected_count is not None and (type(expected_count) is not int or expected_count != len(rows)):
            return unknown("incomplete row collection")
        ids = set()
        zero = 0
        sums = [Decimal(0)] * 3
        for i, row in enumerate(rows):
            if not isinstance(row, dict) or not valid_id(row.get("id")) or str(row["id"]) in ids:
                return unknown("missing or repeated row id")
            if "pk_expensebill" in row and str(row["pk_expensebill"]) != str(header["id"]):
                return unknown("row belongs to another bill")
            ids.add(str(row["id"]))
            values = tuple(parse_amount(row.get(key)) for key in keys)
            if None in values:
                return unknown(f"missing or invalid row values at {i}")
            zero += not any(values)
            sums = [a + b for a, b in zip(sums, values)]
        return dict(rows=len(rows), count_confirmed=expected_count is not None, zero_rows=zero,
                    sums=list(map(str, sums)),
                    minus_header=[str(a - b) for a, b in zip(sums, amounts)])

    with localcontext() as ctx:
        ctx.prec = 60
        check = verify_calculation(dict(zip(AMOUNTS, amounts)))
        check["expense"] = check.pop("net")
        result = dict(header=check, expense_rows=collection(
            lines, EXPENSE, counts.get("exp", counts.get("expensebillbs"))))
        if invoices:
            result["invoice_rows"] = collection(invoices, AMOUNTS, counts.get("inv"))
        return result


def compare_lines(detail, reopened):
    """Use after both complete detail collections have balanced with unique IDs."""
    before = {str(line["id"]): _amounts(line) for line in detail}
    after = {str(line["id"]): _amounts(line) for line in reopened}
    if before != after:
        return fail("line identity or amounts changed on reopening")
    return passed()


def verify_persistence(target, posted, detail, reopened):
    """Compare normalized records after the caller has bound the source and chronology.

    The target comes from before the write, not from either side of the comparison.
    Currency and attachment evidence can be missing even when amounts are known.
    """
    stages = {"target": target, "posted": posted, "detail": detail, "reopened": reopened}
    fields = ("amounts", "currency", "attachments")
    gap = None
    for name, row in stages.items():
        if not isinstance(row, dict):
            return {key: unknown(name + ": missing bill") for key in fields}
        for key in ("code", "id"):
            value = row.get(key)
            if not valid_id(value) or (key == "code" and not isinstance(value, str)):
                if name == "target":
                    return {field: unknown("missing target " + key) for field in fields}
                gap = gap or unknown(name + ": missing bill " + key)
            elif str(value) != str(target[key]):
                return {field: fail(name + ": wrong bill " + key) for field in fields}
    if gap:
        return {field: gap for field in fields}

    def compare(keys, parse):
        gap = None
        for key in keys:
            known = None
            for name, row in stages.items():
                actual = parse(row.get(key))
                if actual is None:
                    gap = gap or unknown(f"{name}: missing or invalid {key}")
                elif known is None:
                    known = actual
                elif actual != known:
                    return fail(f"{name}: {key} changed")
        return gap or passed()

    count = compare(("attachmentCount",), lambda x: x if type(x) is int and x >= 0 else None)
    if count["status"] == "PASS" and target["attachmentCount"] == 0:
        count = unknown("no attachment present to verify")
    return {
        "amounts": compare(AMOUNTS, parse_amount),
        "currency": compare(("currency",), lambda x: x if isinstance(x, str) and x.strip() else None),
        "attachments": count,
    }
