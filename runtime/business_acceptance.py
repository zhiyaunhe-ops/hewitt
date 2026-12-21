"""Business completion, distinct from a matched observation of an earlier effect."""
from decimal import Decimal, InvalidOperation, localcontext
import json
import re

from sample_original import sample_task


def _reject(reason):
    from runtime import TaskError
    raise TaskError("Business acceptance not established: " + reason)


def _amount(value):
    if type(value) not in (str, int, float):
        _reject("expected a monetary value")
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        _reject("invalid monetary value")
    if not amount.is_finite() or not -12 <= amount.as_tuple().exponent <= 15 or len(amount.as_tuple().digits) > 15:
        _reject("invalid monetary precision")
    return amount


def check_bill(readback, *, vat_required=False):
    """Validate a save receipt against a fresh list/detail readback, not a page preview."""
    if not isinstance(readback, dict):
        _reject("provide bill_readback with save and reopened values")
    save, reopened = readback.get("save"), readback.get("reopened")
    if not isinstance(save, dict) or not isinstance(reopened, dict):
        _reject("both save and reopened records are required")
    code = save.get("code")
    if (not isinstance(code, str) or not code.strip() or code != reopened.get("code")
            or save.get("billSaved") is not True or reopened.get("draft") is not False):
        _reject("formal save and non-draft reopening must identify the same bill")
    if (not isinstance(save.get("currency"), str) or not save["currency"].strip()
            or save["currency"] != reopened.get("currency")):
        _reject("currency changed on reopening")
    if (type(save.get("attachmentCount")) is not int or save["attachmentCount"] < 0
            or type(reopened.get("attachmentCount")) is not int
            or save["attachmentCount"] != reopened["attachmentCount"]):
        _reject("attachment count is missing or changed on reopening")
    net, vat, total = amounts = tuple(_amount(save.get(k)) for k in ("nuntaxmny", "ntaxmny", "nmny"))
    if amounts != tuple(_amount(reopened.get(k)) for k in ("nuntaxmny", "ntaxmny", "nmny")):
        _reject("bill amounts changed on reopening")
    with localcontext() as ctx:
        ctx.prec = 45
        if net + vat != total:
            _reject("net + VAT differs from total")
    if vat_required and not vat:
        if not (readback.get("vat_applicable") is False and
                all(isinstance(readback.get(k), str) and readback[k].strip()
                    for k in ("business_basis", "page_evidence"))):
            _reject("zero VAT requires both business and page evidence of inapplicability")


def requires_vat_bill(criteria):
    return isinstance(criteria, str) and "净额+VAT=含税" in criteria and "正式保存请求+列表同号重开" in criteria


def config_target(target):
    keys = {"template_id", "version", "fields"}
    if (not isinstance(target, dict) or set(target) != keys
            or any(type(target[k]) not in (str, int) or not str(target[k]).strip() for k in ("template_id", "version"))
            or not isinstance(target["fields"], dict) or not target["fields"]):
        _reject("config_target requires template_id, version and nonempty fields")
    return target


def check_config(target, readback):
    """Compare the requested revision and fields with a persisted configuration snapshot."""
    from runtime import packed
    if not isinstance(readback, dict):
        _reject("configuration needs target and readback")
    for k in ("template_id", "version"):
        if packed(target[k]) != packed(readback.get(k)):
            _reject("missing or changed configuration " + k)
    fields, actual = target.get("fields"), readback.get("fields")
    if not isinstance(actual, dict):
        _reject("expected configuration fields are missing")
    if any(k not in actual or packed(actual[k]) != packed(v) for k, v in fields.items()):
        _reject("configuration field readback does not match the requested values")


BILL_GUIDE = (
    "正式保存后在 evidence.observed.bill_readback 提供 save 与 reopened 两个对象；"
    "各含 code、currency、attachmentCount、nuntaxmny(净额)、ntaxmny(VAT)、nmny(含税)，"
    "另含 save.billSaved=true 与 reopened.draft=false。免税另附 bill_readback.vat_applicable=false、"
    "business_basis 和 page_evidence。按原条件核验每一项，不足返回 partial，不为匹配改写预期。"
)


# These observations are useful for recovery, never the deliverable by themselves.
_TRANSPORT = frozenset("""acceptancemet executionterminal providerinvoked providercalled
    processexited localexitconfirmed attempt generation requestid itemid provider status
    returncode stopreason outcome validation receiptvalid receiptstatus businesswrites
    configwrites writecount sideeffects effects verificationconclusive reportedoutcome
    deliveryoutcome receiptoutcome receiptvalidation returnvalidation terminalreceiptvalid
    attemptexitconfirmed toolcallcount errorcount runstatus businessacceptance
    formalbusinessacceptance""".split())


def _marker(name):
    return re.sub("[_-]", "", name).lower()


def _check_outcome(proof, *, managed):
    for record in (proof, proof.get("expected"), proof.get("observed")):
        if not isinstance(record, dict):
            continue
        for key, value in record.items():
            name = _marker(key)
            if name in ("acceptancemet", "businessacceptance", "formalbusinessacceptance") and (
                    value is False or (managed and value is not True)):
                _reject("acceptance_met must be true, not a matched negative")
            if (managed and name in ("outcome", "reportedoutcome", "deliveryoutcome", "receiptoutcome")
                    and isinstance(value, str) and value.strip().lower() in ("partial", "blocked", "failed", "unknown")):
                _reject("an unfinished outcome is not a pass")


def check_business_values(proof):
    """Do not apply this to recovery.readback: an observed negative can justify a safe next step."""
    _check_outcome(proof, managed=True)
    observed = proof.get("observed")
    if observed is None or observed in ("", []) or type(observed) is bool:
        _reject("missing business observations")
    if isinstance(observed, str) and (not observed.strip()
            or observed.strip().lower() in ("partial", "blocked", "failed", "unknown")):
        _reject("an unfinished outcome is not a business observation")
    if isinstance(observed, dict):
        if not (set(map(_marker, observed)) - _TRANSPORT):
            _reject("execution, receipt or effect observations alone cannot close a business original")
        if "bill_readback" in observed:
            check_bill(observed["bill_readback"])


def open_packet_items(con, payload):
    """Dispatch and acceptance must agree on deliveries already credited to a member."""
    has_reviews = con.execute("SELECT 1 FROM sqlite_master WHERE name='dsh_member_reviews'").fetchone()
    for key in payload["covers"]:
        row = con.execute("SELECT * FROM items WHERE task_id=? AND key=?",
                          (payload["source_task"], key)).fetchone()
        if not row:
            _reject("the original delivery no longer exists: " + key)
        if row["state"] == "completed":
            continue
        review = has_reviews and con.execute("""SELECT decision FROM dsh_member_reviews
            WHERE item_id=? ORDER BY event_seq DESC LIMIT 1""", (row["id"],)).fetchone()
        if not review or review[0] != "accept":
            yield row


def readback_only(con, item):
    """A corrected pass must never be interpreted as fresh permission to execute."""
    return con.execute("""SELECT 1 FROM events WHERE item_id=? AND action='business_review_reopened'
                          AND json_extract(data,'$.generation')=? LIMIT 1""",
                       (item["id"], item["attempt"])).fetchone() is not None


def manual_recovery_held(con, item):
    # A live native reviewer must hand off through the bound dispatch queue.
    # A generic resume would manufacture a new executor claim inside its own turn.
    from supervisor_flow import PROBE
    return readback_only(con, item) or con.execute(
        "SELECT 1 FROM provider_external_processes WHERE label=? AND released_at IS NULL LIMIT 1",
        (PROBE + item["id"],)).fetchone() is not None


def require_completion(con, item, proof):
    """Guard every completion writer, without changing standalone negative tests or recovery proofs."""
    from runtime import Store, packed
    if item["kind"] == "browser":
        return  # Recorder validation owns this contract.
    _check_outcome(proof, managed=False)
    payload = item["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    if "config_target" in payload:
        observed = proof.get("observed")
        check_config(config_target(payload["config_target"]),
                     observed.get("config_readback") if isinstance(observed, dict) else None)
    if not sample_task(con, item["task_id"]):
        return
    cp = item["checkpoint"] or {}
    if isinstance(cp, str):
        cp = json.loads(cp)
    request = con.execute("""SELECT a.id,a.finished,s.state,a.detail FROM attempts a
        LEFT JOIN provider_slots s ON s.request_id=a.id
        WHERE a.item_id=? AND a.generation=? AND a.provider='yoncode'""",
        (item["id"], item["attempt"])).fetchone()
    if not request and not cp.get("receipt") and not cp.get("yoncode_session") and not readback_only(con, item):
        return  # A standalone manual assignment has no provider receipt contract.
    check_business_values(proof)
    if con.execute("SELECT 1 FROM item_validators WHERE item_id=?", (item["id"],)).fetchone():
        return  # The caller already checked the independently configured validator and revision.
    if (not request or not request[1] or request[2] not in (None, "released")
            or cp.get("request_id") != request[0] or cp.get("generation") != item["attempt"]):
        _reject("check the current request, receipt generation and executor exit first")
    receipt = cp.get("receipt")
    if (not isinstance(receipt, dict) or receipt.get("assignment_id") != item["id"]
            or cp.get("receipt_error") or receipt.get("receipt_issues")
            or receipt.get("format") != "toolkit.return.v1" or not receipt.get("results")):
        _reject("missing current original return; use read-only verification, not verified")
    results = receipt["results"]
    if not isinstance(results, list) or any(
            not isinstance(r, dict) or not isinstance(r.get("key"), str)
            or r.get("outcome") != "observed" or r.get("blockers") or r.get("error")
            for r in results):
        _reject("partial/blocked return: record the gap or continue the original after reconciling effects")
    if (proof.get("item_id") != item["id"] or type(proof.get("generation")) is not int
            or proof["generation"] != item["attempt"] or proof.get("request_id") != request[0]):
        _reject("bind evidence.item_id, generation and request_id to this exact return")
    values = {}
    for r in results:
        observed = Store.validate_evidence(r.get("evidence"))
        check_business_values(observed)
        values[r["key"]] = observed["observed"]
    covers = set(payload.get("covers") or [item["key"]])
    due = covers
    if payload.get("source_task") and payload.get("covers"):
        due = {row["key"] for row in open_packet_items(con, payload)}
    scope = json.loads(request[3]).get("terminal_receipt_scope")
    if (scope is not None and (not isinstance(scope, list) or not all(isinstance(k, str) for k in scope)
                               or sorted(scope) != sorted(values))):
        _reject("delivery keys differ from the original execution scope")
    if len(values) != len(results) or not due <= values.keys() <= covers:
        _reject("delivery keys do not cover the original assignment")
    expected = next(iter(values.values())) if len(values) == 1 else values
    if packed(proof.get("observed")) != packed(expected):
        _reject("review does not match the returned business values; do not replace the objective")
    if requires_vat_bill(payload.get("criteria")):
        check_bill(expected.get("bill_readback") if isinstance(expected, dict) else None, vat_required=True)
