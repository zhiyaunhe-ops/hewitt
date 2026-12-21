"""Replay adversarial receipts through in-memory stores, never a live workspace."""
import json
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from replay_bills import bill_completions, replay
from bill_archive import Gap, discover, invoice_rows
from bill_restore import _invoice_views, propose_restore, save_body, visible_expense


RUN = "00000000-0000-4000-8000-000000000001"
API = "https://example.invalid/bill"
STAGES = dict(open=1, before=2, post=3, detail=4, listing=5, rows=6, link=7, reload=8)


def encode(header):
    body = json.dumps(dict(billnum="expense", data=json.dumps(header))).encode()
    return {str(i): b for i, b in enumerate(zlib.compress(body))}


class BillReplayTests(unittest.TestCase):
    def setUp(self):
        db = self.db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE task_classification(task_id,project_tag);
            INSERT INTO task_classification VALUES('t','test');
            CREATE TABLE items(task_id,id,payload);
            INSERT INTO items VALUES('t','i','{"criteria":"核净额+税=含税与合计；正式保存同号重开核持久值"}');
            CREATE TABLE events(seq INTEGER PRIMARY KEY, task_id, item_id, action, data);
            CREATE TABLE attempts(task_id,item_id,id,generation,provider,provider_session_id,started,finished);
            INSERT INTO attempts VALUES('t','i','request',2,'yoncode','session',1,10);
            CREATE TABLE attempt_evidence(task_id,item_id,attempt,session_id,adapter,trace_status);
            INSERT INTO attempt_evidence VALUES('t','i',2,'session','yoncode','captured');
            CREATE TABLE entities(kind,id,json);
            CREATE TABLE evidence(cursor INTEGER PRIMARY KEY,runId,executionId,kind,json);
            CREATE INDEX evidence_run_cursor ON evidence(runId,cursor);
        """)
        self.event(1, "claimed", dict(attempt=2))
        self.cp = dict(generation=2, request_id="request", yoncode_session="session", run_id=RUN,
                       receipt=dict(format="toolkit.return.v1", assignment_id="i", results=[dict(outcome="partial")]))
        self.event(2, "checkpoint", self.cp)
        self.event(3, "completed", dict(expected=1, observed=1))
        self.cp["receipt"]["results"][0]["outcome"] = "observed"
        self.event(4, "checkpoint", self.cp)
        self.ref = dict(checkpoint=2, run_id=RUN, invoices=[4], restore=STAGES.copy())
        self.plan = dict(through=4, projects=["test"], bill_api=API, completions=[3], runs=[self.ref])
        self.run = dict(goal="EXP001 保存还原", createdAt=1000, runId=RUN, browserRole="employee",
                        profileId="staff", spaceId="space", state="completed")
        self.entity("run", RUN, self.run)
        self.calls = []
        self.receipt("run_begin", dict(goal=self.run["goal"]), self.run)
        native = patch("bill_archive.native_turn", return_value=("", self.calls))
        native.start()
        self.addCleanup(native.stop)
        header = dict(code="EXP001", id="42", bustype="travel", itplid="template", cfinaceorg="org",
                      pubts="2020-01-01 00:00:00", vcurrency_name="THB", attachmentCount=1,
                      ntotaluntaxmny=10, ntotaltaxmny=1, nsummny=11)
        self.header = header
        mdf = dict(billNo="expense", transaction="travel", template="template", mode="browse")
        self.step(1, dict(mdf=mdf, code="EXP001", workbench=dict(admin=False)), "detail")
        self.step(2, dict(info=dict(vmData=dict(subset=header))), observe=True)
        self.step(3, dict(mid=dict(saveReqs=[dict(m="POST", u=API + "/save", reqBody=encode(header), code=200)])),
                  "save")
        after = dict(header, pubts="2020-01-01 00:00:01")
        invoice = dict(id="a", nuntaxmny=10, ntaxmny=1, nmny=11)
        data = dict(status=200, code=200, header=after, counts=dict(expensebillbs=1),
                    lines=[dict(id="b", nexpensemny=10, ntaxmny=1, nsummny=11)])
        self.step(4, dict(data=data, inv=[invoice]), "detail", observe=True)
        self.step(5, dict(clicked=True), "list")
        self.step(6, dict(st=dict(rows=["1 EXP001"])), observe=True)
        state = dict(hasBill=True, headerFields={"expense|code_text": "EXP001"}, totals=dict(incl="11.00"))
        self.step(7, dict(r=dict(found=True, viaLink=True), state=state), "detail")
        self.step(8, dict(net=dict(header=after, code=200, http=200, lines=[dict(id="b", exp=10, tax=1, sum=11)]),
                          st=dict(billNo="EXP001", statusTags=["To be Submitted"], totals=dict(incl=11))), "detail")

    def event(self, seq, action, data):
        self.db.execute("INSERT INTO events VALUES(?,'t','i',?,?)", (seq, action, json.dumps(data)))

    def entity(self, kind, key, data):
        self.db.execute("INSERT INTO entities VALUES(?,?,?)", (kind, key, json.dumps(data)))

    def receipt(self, name, args, data):
        call = dict(server_name="browser-ai", tool_name=name, arguments=args)
        self.calls.append((str(len(self.calls)), call, dict(data=data)))

    def step(self, n, result, endpoint=None, *, observe=False):
        key = "x" + str(n)
        start = 1000 + 100 * n
        purpose = "observe" if observe else "execute"
        step = dict(executionId=key, runId=RUN, sequence=n, requestId="r"+key, purpose=purpose,
                    startedAt=start, finishedAt=start+90, profileId="staff", spaceId="space",
                    state="succeeded", result=dict(result, ok=True))
        if observe:
            step["observationId"] = "o"+key
            obs = dict(executionId=key, runId=RUN, sequence=n, observationId="o"+key,
                       observedAt=start+80, value=step["result"])
            self.entity("observation", "o"+key, obs)
        self.entity("execution", key, step)
        self.receipt("browser_run", dict(runId=RUN, purpose=purpose), step)
        if endpoint:
            for kind, delta in (("request", 1), ("response", 2)):
                payload = dict(requestId=key+":1", netType=kind, method="GET" if endpoint == "detail" else "POST",
                               url=API+"/"+endpoint, t=start+delta, status=200 if kind=="response" else None)
                self.db.execute("INSERT INTO evidence(runId,executionId,kind,json) VALUES(?,?,'network',?)",
                                (RUN, key, json.dumps(dict(payload=payload))))

    def report(self):
        return replay(self.db, self.db, "unused", self.plan)

    def run_result(self):
        return self.report()["runs"][0]

    def test_replay_uses_real_stages_and_not_later_checkpoint(self):
        self.assertEqual(bill_completions(self.db, self.plan), [3])
        found = discover(self.db, self.db, self.plan)["runs"]
        self.assertEqual(found, [dict(checkpoint=4, run_id=RUN, invoices=[4], save_bodies=[3])])
        self.assertEqual(propose_restore(self.db, RUN, 3), STAGES)
        report = self.report()
        self.assertIn("unfinished_return", report["completions"][0]["issues"])
        self.assertEqual(report["summary"]["unique_invoice_rows"], dict(PASS=1))
        self.assertEqual(report["summary"]["persistence"], {"PASS": 1})

    def test_discovery_does_not_cherry_pick_among_reopenings(self):
        self.step(9, dict(net=dict(header=self.header)), "detail")
        self.assertIsNone(propose_restore(self.db, RUN, 3))

    def test_return_gap_check_is_not_a_ban_on_equal_values(self):
        self.db.execute("""UPDATE items SET payload='{"criteria":"another objective"}'""")
        self.event(5, "completed", dict(item_id="i", generation=2, request_id="request",
                                        expected=dict(amount=11), observed=dict(amount=11)))
        self.plan.update(through=5, completions=[5])
        self.assertEqual(self.report()["completions"][0]["issues"], [])

    def test_same_run_named_by_another_generation_cannot_transplant_evidence(self):
        self.db.execute("UPDATE attempts SET generation=3")
        self.assertEqual(self.run_result()["provenance"]["status"], "UNKNOWN")

    def test_checkpoint_text_cannot_replace_native_begin(self):
        self.calls.pop(0)
        self.assertEqual(self.run_result()["provenance"]["status"], "UNKNOWN")

    def test_successful_observation_and_native_profile_must_match(self):
        self.calls[4][2]["data"]["profileId"] = "other"
        result = self.run_result()
        self.assertEqual(result["restore"]["status"], "UNKNOWN")
        self.assertEqual(result["invoices"][0]["check"]["status"], "UNKNOWN")
        self.calls[4][2]["data"]["profileId"] = "staff"
        self.db.execute("UPDATE entities SET json=json_set(json,'$.value.inv[0].nmny',12) WHERE id='ox4'")
        self.assertEqual(self.run_result()["invoices"][0]["check"]["status"], "UNKNOWN")

    def test_http_200_for_another_request_is_not_a_save_ack(self):
        self.db.execute("""UPDATE evidence SET json=json_set(json,'$.payload.requestId','other')
                           WHERE executionId='x3' AND json_extract(json,'$.payload.netType')='response'""")
        checks = self.run_result()["restore"]["checks"]
        self.assertEqual(checks["amounts"]["status"], "PASS")
        self.assertEqual(checks["save_ack"]["status"], "UNKNOWN")

    def test_unknown_side_effect_is_not_a_successful_save(self):
        self.db.execute("""UPDATE entities SET json=json_set(json,'$.state','needs_verification')
                           WHERE kind='run'""")
        restore = self.run_result()["restore"]
        self.assertEqual(restore["checks"]["amounts"]["status"], "PASS")
        self.assertEqual(restore["status"], "UNKNOWN")

    def test_late_receipt_only_resolves_the_original_running_execution(self):
        final = self.calls[4][2]["data"]
        self.calls[4][2]["data"] = dict(final, state="running", spaceId=None)
        self.receipt("run_get", dict(runId=RUN), dict(runId=RUN, executions=[dict(final, requestId="other")]))
        self.assertEqual(self.run_result()["restore"]["status"], "UNKNOWN")
        self.receipt("run_get", dict(runId=RUN), dict(runId=RUN, executions=[final]))
        self.assertEqual(self.run_result()["restore"]["status"], "PASS")

    def test_an_intervening_write_makes_the_restore_ambiguous(self):
        self.db.execute("""INSERT INTO evidence(runId,executionId,kind,json)
                           SELECT runId,'another',kind,json FROM evidence WHERE executionId='x3'""")
        self.assertEqual(self.run_result()["restore"]["status"], "UNKNOWN")

    def test_list_and_reload_require_fresh_same_bill(self):
        self.db.execute("""UPDATE entities SET json=json_set(json,'$.result.net.header.pubts','2020-01-01 00:00:00')
                           WHERE id='x8'""")
        self.assertEqual(self.run_result()["restore"]["status"], "UNKNOWN")

    def test_snapshot_must_be_a_real_unambiguous_request(self):
        raw = encode(self.header)
        for invalid in (None, {"type": "object"}, dict(raw, extra=0), dict(raw, **{"1": True}),
                        dict(raw, **{str(len(raw)): 0})):
            with self.assertRaises(Gap):
                save_body(invalid)

    def test_invoice_projection_does_not_take_wallet_hits_or_replace_null_vat(self):
        row = dict(id="7", nmny=1, net=1, tax=0, ntaxmny=None)
        self.assertEqual(list(invoice_rows(dict(wallet=dict(inv=[row])))), [])
        values = list(invoice_rows(dict(detail=dict(inv=[row]))))
        self.assertEqual(values, [("detail.inv.0", "7", row)])

    def test_expense_discovery_keeps_empty_invoices_out_of_invoice_counts(self):
        header = dict(code="EXP", id="42", nexpensemny=10, ntaxmny=0, nsummny=10)
        self.step(9, dict(header=header), "detail", observe=True)
        found = discover(self.db, self.db, self.plan)["runs"][0]
        self.assertEqual(found["expense_only"], [9])
        self.ref.update(expense_only=[9])
        result = self.run_result()
        self.assertEqual(len(result["invoices"]), 1)
        doc = result["expenses"][0]["comparison"]
        self.assertEqual(doc["header"]["vat"], "0")
        self.assertEqual(doc["expense_rows"]["status"], "UNKNOWN")
        self.assertNotIn("invoice_rows", doc)

    def test_projection_rejects_another_bill_and_does_not_invent_header_totals(self):
        values = dict(code="EXP", id="42", nexpensemny=10, ntaxmny=1, nsummny=11, ntotaluntaxmny=None)
        presence = {key: value is not None for key, value in values.items()}
        lines = [dict(values, id="line")]
        row = dict(id="inv", pk_expensebill="43", nuntaxmny=10, ntaxmny=1, nmny=11)
        result = dict(header=dict(values=values, presence=presence), lines=lines, invoiceRows=[row])
        self.step(9, result, "detail", observe=True)
        self.ref["invoices"] = [9]
        run = self.run_result()
        self.assertEqual(run["invoices"][0]["check"]["status"], "UNKNOWN")
        self.assertIsNone(run["invoices"][0]["row_id"])
        self.assertEqual(run["expenses"][0]["comparison"]["invoice_rows"]["status"], "UNKNOWN")
        self.assertEqual(run["expenses"][0]["comparison"]["expense_rows"]["minus_header"], ["0", "0", "0"])
        self.step(10, dict(header=dict(id="42", code="EXP"), invoiceRows=[row]), "detail", observe=True)
        self.ref["invoices"] = [10]
        self.assertEqual(self.run_result()["invoices"][0]["check"]["status"], "UNKNOWN")

    def test_unrelated_header_is_not_the_parent_of_an_invoice(self):
        row = dict(id="a", nmny=11, ntaxmny=1, nuntaxmny=10)
        self.step(9, dict(header=dict(id="42", code="EXP"), api=dict(inv=[row])), "detail", observe=True)
        self.ref["invoices"] = [9]
        self.assertIsNone(self.run_result()["invoices"][0]["bill_id"])

    def test_grid_and_modal_do_not_speak_for_each_other(self):
        table = dict(fid="expense|expinvoicedetails_MDFtable",
                     heads=["Invoice No.", "Incl. VAT", "VAT Amount", "Excl. VAT"],
                     rows=[dict(cells=["inv", "1,100.00", "100", "1,000.00"])])
        grid = dict(out=dict(tables=[table]))
        modal = dict(st=dict(modalOpen=True, invoiceNo="inv", cellIncl="1,100.00", cellTax="100",
                             cellExcl="", headers=[dict(fid="line|nuntaxmny|0_textCell", t="")]))
        source = [dict(no="inv", nuntaxmny=1000, ntaxmny=100, nmny=1100)]
        checks = _invoice_views(grid, modal, "expense", source)
        self.assertEqual((checks["grid"]["status"], checks["modal"]["status"]), ("PASS", "FAIL"))
        modal["st"].pop("cellExcl")
        self.assertEqual(_invoice_views(grid, modal, "expense", source)["modal"]["status"], "UNKNOWN")
        modal["st"]["invoiceNo"] = "another"
        with self.assertRaises(Gap):
            _invoice_views(grid, modal, "expense", source)

    def test_dedup_does_not_hide_a_changed_outcome(self):
        self.step(9, dict(inv=[dict(id="a", nmny=12, ntaxmny=1, nuntaxmny=10)]), "detail", observe=True)
        self.ref["invoices"].append(9)
        self.assertEqual(self.report()["summary"]["unique_invoice_rows"], {"MIXED": 1})

    def test_equal_gross_does_not_hide_a_new_split_or_parent(self):
        row = dict(id="a", nmny="11.00", ntaxmny=1, nuntaxmny=10, pk_expensebill="42")
        self.step(9, dict(inv=[row]), "detail", observe=True)
        self.ref["invoices"] = [4, 9]
        self.assertEqual(self.report()["summary"]["unique_invoice_rows"], {"PASS": 1})
        self.step(10, dict(inv=[dict(row, nuntaxmny=11, ntaxmny=0)]), "detail", observe=True)
        self.step(11, dict(inv=[dict(row, pk_expensebill="43")]), "detail", observe=True)
        for seq in (10, 11):
            self.ref["invoices"] = [9, seq]
            summary = self.report()["summary"]
            self.assertEqual(summary["invoice_checks"], {"PASS": 2})
            self.assertEqual(summary["unique_invoice_rows"], {"MIXED": 1})

    def test_browser_success_does_not_override_a_detail_error(self):
        data = dict(detailEnvelope=dict(code=500), inv=[dict(id="a", nmny=11, ntaxmny=1, nuntaxmny=10)])
        self.step(9, data, "detail", observe=True)
        self.ref["invoices"] = [9]
        self.assertEqual(self.run_result()["invoices"][0]["check"]["status"], "UNKNOWN")

    def test_virtual_grid_matches_only_visible_values_in_its_own_row(self):
        labels = ["Amount Excl. VAT", "VAT Amount", "Amount Incl. VAT"]
        line = dict(id="l", nexpensemny=1000, ntaxmny=70, nsummny=1070)
        cells = [dict(column=k, fieldid="expense|expensebillbs|" + k + "|0_textCell", text=value)
                 for k, value in (("nexpensemny", "1,000.00"), ("ntaxmny", "70.00"), ("nsummny", "1,070"))]
        # The browser scroller remains at zero while the virtual column layer moves.
        view = dict(scrollLeft=0, visibleHeaders=labels, visibleCells=cells)
        api = dict(http=200, code=200, header=dict(line, id="42", code="EXP"), lines=[line])
        self.step(9, dict(dom=dict(viewport=view), api=api), "detail", observe=True)
        self.ref.update(expense_only=[9])
        self.assertEqual(self.report()["summary"]["visible_expenses"], {"PASS": 1})
        for incomplete in (dict(view, visibleHeaders=labels[1:]), dict(view, visibleCells=cells[1:]),
                           dict(view, visibleCells=cells+cells)):
            self.assertEqual(visible_expense(incomplete, [line], "42")["status"], "UNKNOWN")
        self.assertEqual(visible_expense(view, [line, line], "42")["status"], "UNKNOWN")
        self.assertEqual(visible_expense(view, [dict(line, pk_expensebill="43")], "42")["status"], "UNKNOWN")
        cells[1]["text"] = "0.00"
        self.assertEqual(visible_expense(view, [line], "42")["status"], "FAIL")
        cells[1]["fieldid"] = "expense|expensebillbs|ntaxmny|1_textCell"
        self.assertEqual(visible_expense(view, [line], "42")["status"], "UNKNOWN")
