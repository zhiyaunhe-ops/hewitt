"""Contract for bills, date allocation, and the cost projection on a phone."""
import calendar
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hud_costs import summarize
from hud_spend import CostBook, bills, report


class CostBookTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.ledger = Path(folder.name) / "ledger.sqlite3"
        self.book = CostBook(self.ledger)
        self.plan = dict(id="plan-A", kind="plan", amount="10.00", currency="USD",
                         label="Shared monthly plan", harnesses=["codex", "claude", "codex"],
                         paid_on="2024-02-28", start="2024-02-28", through="2024-03-01")
        self.agents = SimpleNamespace(latest=None, read=Mock())
        self.query = {"start": "2024-02-28", "through": "2024-02-29"}

    def test_first_view_never_blocks_billing_on_log_scan_or_implies_zero_spend(self):
        view = report(self.book, self.agents, self.query)
        self.agents.read.assert_not_called()
        self.assertIsNone(view["usage"])
        self.assertEqual(view["billing"], {"entries": [], "paid": {}, "allocated": {}})
        self.assertFalse(self.book.path.exists())
        self.book.save(dict(self.plan, amount="0.00"))
        view = report(self.book, self.agents, self.query)
        self.assertEqual(view["billing"]["paid"], {"USD": {"total": 0, "plan": 0}})
        self.assertFalse(self.ledger.exists())

    def test_stable_ids_idempotent_replay_and_stale_edits(self):
        with ThreadPoolExecutor(max_workers=3) as pool:
            ids = [r["version"] for r in pool.map(self.book.save, [self.plan] * 5)]
        self.assertEqual(ids, [1]*5)
        self.assertEqual(len(self.book.entries()), 1)
        self.assertEqual(self.book.entries()[0]["harnesses"], ["claude", "codex"])
        self.assertEqual(self.book.save(dict(self.plan, version=1, amount="9.99"))["version"], 2)
        with self.assertRaisesRegex(ValueError, "已更新"):
            self.book.save(dict(self.plan, version=1))
        self.book.save(dict(self.plan, version=2, amount="9.99", voided=True))
        billing = report(self.book, self.agents, self.query)["billing"]
        self.assertEqual(billing["paid"], {})
        self.assertEqual(billing["allocated"], {})
        self.assertTrue(billing["entries"][0]["voided"])
        self.book.save(dict(self.plan, version=3, amount="9.99"))
        self.assertEqual(self.book.entries()[0]["cents"], 999)

    def test_restart_preview_retains_only_aggregates_and_reprices_counts(self):
        rows = list(summarize("codex", [("2024-02-29T10","gpt-6.2-sol",1000000,100000,0,1000)]))
        snapshot = {"usage":rows, "sampled_at":42, "errors":{}, "turns":{"secret":"omit"}}
        self.agents.read.return_value = snapshot
        query = dict(self.query, refresh="1")
        report(self.book, self.agents, query, cache_allowed=lambda: False)
        self.assertFalse(self.book.path.exists())
        view = report(self.book, self.agents, query, cache_allowed=lambda: True)
        self.assertFalse(view["usage"]["preview"])
        self.book.save(self.plan)
        self.book.remember(dict(snapshot, usage=[], sampled_at=41))
        fresh = SimpleNamespace(latest=None, read=Mock())
        with patch.dict("hud_costs.PRICES", {"gpt-6.2-sol": ("USD", "sol", (1,0,0,1))}):
            restored = report(CostBook(self.ledger), fresh, self.query)
        fresh.read.assert_not_called()
        self.assertTrue(restored["usage"]["preview"])
        self.assertEqual(restored["usage"]["estimated_cost"], {"USD":1.8015})
        self.assertEqual(restored["billing"]["paid"]["USD"]["total"],1000)
        self.assertEqual(restored["usage"]["tokens"], 1001000)
        self.assertNotIn(b"secret", self.book.path.read_bytes())
        self.assertFalse(self.ledger.exists())

    def test_shared_paid_once_by_currency_allocations_conserve_cents_over_leap_day(self):
        self.book.save(self.plan)
        self.book.save(dict(self.plan, id="invoice-1", amount="0.03", kind="api", currency="CNY",
                            harnesses=["claude"], start="2024-02-29", through="2024-02-29"))
        billing = report(self.book, self.agents, self.query)["billing"]
        self.assertEqual(billing["paid"], {"USD": {"total": 1000, "plan": 1000}, "CNY": {"total": 3, "api": 3}})
        self.assertEqual(billing["allocated"]["USD"]["total"], 667)
        self.assertEqual(billing["allocated"]["CNY"]["api"], 3)
        final = bills(self.book.entries(), date(2024,3,1), date(2024,3,1))
        self.assertEqual(final["paid"], {})
        self.assertEqual(final["allocated"], {"USD": {"total": 333, "plan": 333}})
        for month in range(1,13):
            last = calendar.monthrange(2024,month)[1]
            row = dict(self.book.entries()[0], start=date(2024,month,1).isoformat(),
                       through=date(2024,month,last).isoformat(), cents=1999)
            daily = [bills([row], date(2024,month,d), date(2024,month,d))["allocated"]["USD"]["total"]
                     for d in range(1,last+1)]
            self.assertEqual(sum(daily), 1999)

    def test_mixed_models_separate_quotes_from_actual_bills_and_union_associated_usage(self):
        self.book.save(self.plan)
        self.book.save(dict(self.plan, id="overage", kind="api", amount="2", harnesses=["codex"]))
        rows = list(summarize("codex", [
            ("2024-02-27T09", "gpt-6.2-sol", 1000, 0, 0, 8),
            ("2024-02-28T09", "gpt-6.2-sol", 200000, 120000, 10000, 1000),
            ("2024-02-28T09", "deepseek/deepseek-flash", 1000000, 0, 0, 0),
            ("2024-02-29T14", "private-unknown-model", 500, 0, 0, 5),
            ("2024-03-01T09", "gpt-6.2-sol", 200000, 10000, 0, 7),
        ]))
        rows.extend(summarize("claude", [("2024-02-28T09", "claude-opus-5-5", 1000, 0, 0, 0)]))
        rows.extend(summarize("unlinked", [("2024-02-28T09", "unknown", 1000, 0, 0, 0)]))
        self.agents.read.return_value = {"usage":rows, "sampled_at":1234, "errors": {"custom": 2}}
        view = report(self.book, self.agents, dict(self.query, refresh="force"))
        self.agents.read.assert_called_once_with(force=True)
        usage = view["usage"]
        self.assertEqual(usage["tokens"], 1203505)
        self.assertEqual(usage["days"], {"2024-02-28": 1203000, "2024-02-29": 505})
        self.assertEqual(usage["calls"], 5)
        self.assertEqual(usage["unpriced_tokens"], 1505)
        self.assertEqual(usage["estimated_cost"], {"CNY": 2.0, "USD": 0.191})
        self.assertEqual(usage["errors"], {"custom": 2})
        self.assertEqual(len(usage["by_harness"][0]["tiers"]), 3)
        self.assertEqual(view["billing"]["paid"], {"USD":{"plan":1000, "api":200, "total":1200}})
        # Overlapping API and subscription coverage: don't count Codex twice.
        self.assertEqual(view["billing"]["allocated"]["USD"]["related_tokens"], 1202505)
        self.assertNotIn("private-unknown-model", json.dumps(view))

    def test_invalid_amounts_dates_or_source_never_written(self):
        for bad in [dict(amount=n) for n in (-1, 1.2, "1.001", "NaN", "1e3", "0x01", "-0.1")] + [
            dict(id=""), dict(kind="equivalent"), dict(currency="NOT"), dict(label="  "),
            dict(harnesses=[]), dict(harnesses=["<script>"]), dict(voided="false"),
            dict(through="2024-02-26"), dict(paid_on="2999-01-01"), dict(start="2023-02-29")]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.book.save(dict(self.plan, **bad))
        self.assertFalse(self.book.path.exists())
        for query in ({"period":"later"}, {"start":"2024-03-01"},
                      {"start":"2024-03-01", "through":"2024-02-29"}):
            with self.assertRaises(ValueError):
                report(self.book, self.agents, query)


if __name__ == "__main__":
    unittest.main()
