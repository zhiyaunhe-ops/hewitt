"""A matched save and reopening can both be wrong."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bill_verifier import compare_expense, compare_lines, verify_calculation, verify_persistence, verify_totals


def bill(net="0.10", vat="0.20", gross="0.30", **fields):
    return dict(dict(id="17", code="EXP01", currency="THB", attachmentCount=1,
                     nuntaxmny=net, ntaxmny=vat, nmny=gross), **fields)


class BillVerifierTests(unittest.TestCase):
    def test_money_is_decimal_and_no_rounding_is_inferred(self):
        self.assertEqual(verify_calculation(bill(0.1, 0.2, 0.3))["status"], "PASS")
        mismatch = verify_calculation(bill(100, "7.004", 107))
        self.assertEqual((mismatch["status"], mismatch["delta"]), ("FAIL", "-0.004"))
        self.assertEqual(verify_calculation(bill(20, 0, 20))["status"], "PASS")

    def test_empty_is_not_exempt_and_bool_is_not_money(self):
        for value in (None, False, "", "NaN", "Infinity", "1,23", 1e-13, "1e99", "0_0"):
            with self.subTest(value=value):
                self.assertEqual(verify_calculation(bill(10, value, 10))["status"], "UNKNOWN")

    def test_distinguish_an_absent_vat_from_null_and_zero(self):
        row = dict(nuntaxmny=10, nmny=10)
        self.assertEqual(verify_calculation(row)["fields"], {"ntaxmny": "absent"})
        self.assertEqual(verify_calculation(dict(row, ntaxmny=None))["fields"], {"ntaxmny": "null"})
        self.assertEqual(verify_calculation(dict(row, ntaxmny=0))["status"], "PASS")

    def test_face_amount_difference_is_distinct_from_reimbursement(self):
        header = dict(id="42", code="EXP", nexpensemny=15, ntaxmny=1, nsummny=16)
        lines = [dict(header, id="line"), dict(id="zero", nexpensemny=0, ntaxmny=0, nsummny=0)]
        invoices = [bill(10, 1, 12), bill(5, 0, 5, id="18")]
        check = compare_expense(header, lines, invoices, dict(inv=2, exp=2))
        self.assertEqual(check["header"]["status"], "PASS")
        self.assertEqual(check["expense_rows"]["zero_rows"], 1)
        self.assertEqual(check["expense_rows"]["minus_header"], ["0", "0", "0"])
        self.assertEqual(check["invoice_rows"]["minus_header"], ["0", "0", "1"])
        # Even equal gross amounts do not prove the same net/VAT split.
        split = compare_expense(header, lines, [bill(14, 2, 16)], {})
        self.assertEqual(split["invoice_rows"]["minus_header"], ["-1", "1", "0"])
        self.assertFalse(split["invoice_rows"]["count_confirmed"])

    def test_foreign_duplicate_and_partial_rows_do_not_produce_delta(self):
        header = dict(id="42", code="EXP", nexpensemny=15, ntaxmny=1, nsummny=16)
        for rows in ([bill(pk_expensebill=43)], [bill(), bill()], [bill(id="[missing]")], [bill(vat=None)]):
            result = compare_expense(header, [], rows, {})
            self.assertEqual(result["invoice_rows"]["status"], "UNKNOWN")
        self.assertEqual(compare_expense(header, [], [bill()], dict(inv=2))["invoice_rows"]["status"], "UNKNOWN")

    def test_totals_check_every_line_and_all_three_columns(self):
        rows = [bill(9, 1, 10), bill(6, 0, 6, id="18")]
        self.assertEqual(verify_totals(bill(15, 1, 16), rows, 2)["status"], "PASS")
        self.assertEqual(verify_totals(bill(14, 2, 16), rows, 2)["status"], "FAIL")
        # Two errors cancel at the header.
        rows[0]["nmny"], rows[1]["nmny"] = 9, 7
        self.assertEqual(verify_totals(bill(15, 1, 16), rows, 2)["status"], "FAIL")

    def test_duplicate_or_delta_rows_do_not_prove_totals(self):
        for rows in ([], [bill()], [bill(), bill(id=17)], [bill(), bill(id="")]):
            self.assertEqual(verify_totals(bill(), rows, 2)["status"], "UNKNOWN")

    def test_reordering_is_safe_but_offsetting_line_changes_are_not(self):
        rows = [bill(10, 1, 11), bill(20, 2, 22, id=18)]
        self.assertEqual(compare_lines(rows, rows[::-1])["status"], "PASS")
        changed = [bill(11, 1, 12), bill(19, 2, 21, id=18)]
        self.assertEqual(compare_lines(rows, changed)["status"], "FAIL")

    def test_consistent_wrong_results_are_not_a_target(self):
        for other, field in ((bill(10, 1, 11), "amounts"), (bill(code="EXP02"), "amounts"),
                             (bill(id="18"), "amounts"), (bill(currency="USD"), "currency"),
                             (bill(attachmentCount=0), "attachments")):
            with self.subTest(field=field, other=other):
                checks = verify_persistence(bill(), other, other, other)
                self.assertEqual(checks[field]["status"], "FAIL")

    def test_missing_context_does_not_authorize_or_erase_a_contradiction(self):
        target = bill(attachmentCount=None, currency=None)
        checks = verify_persistence(target, bill(), bill(), bill(currency="USD"))
        self.assertEqual(checks["amounts"]["status"], "PASS")
        self.assertEqual(checks["currency"]["status"], "FAIL")
        self.assertEqual(checks["attachments"]["status"], "UNKNOWN")
        empty = bill(attachmentCount=0)
        self.assertEqual(verify_persistence(empty, empty, empty, empty)["attachments"]["status"], "UNKNOWN")
        for missing in (None, bill(id=None), bill(code=" ")):
            self.assertEqual(verify_persistence(missing, bill(), bill(), bill())["amounts"]["status"], "UNKNOWN")

    def test_missing_or_changed_post_is_not_repaired_by_good_readbacks(self):
        for changed, expected in ((bill(1, 0, 1), "FAIL"), (bill(0.1, None, 0.3), "UNKNOWN")):
            checks = verify_persistence(bill(), changed, bill(), bill())
            self.assertEqual(checks["amounts"]["status"], expected)
            self.assertEqual(checks["attachments"]["status"], "PASS")
