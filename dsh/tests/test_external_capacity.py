import json
from pathlib import Path
import sys
import tempfile
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'runtime'))
sys.path.insert(0, str(ROOT / 'dsh'))

from external_capacity import observe
from runtime import Store


class ExternalCapacityObservationTests(unittest.TestCase):
    def test_deduplicates_links_matches_managed_and_counts_only_current_turns(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            store=Store(root / "ledger.db")
            workspace=root / "workspace"
            archives=root / "archives"
            archives.mkdir()
            task=store.create_task("synthetic","No business data")["id"]
            item=store.add_item(task,"managed","Capacity fixture only")
            claim=store.claim(task,"YonCode")
            attempt=store.attempt_start(item["id"],claim["claim_token"],"yoncode")
            managed, external, idle, unresolved, other, approval = [str(uuid.uuid4()) for _ in range(6)]
            store.attempt_event(attempt["id"], {"status":"running","provider_session_id":managed,"process_id":123})
            rows={}
            def binding(name, sid, state, work=workspace):
                path=archives / name
                path.mkdir()
                data=json.dumps({"workspace":str(work),"yoncode_session":sid})
                for filename in ("session.json","live-session.json"):
                    (path / filename).write_text(data, encoding="utf-8")
                rows[path]=state
                return path
            binding("managed",managed,"running")
            running=binding("external",external,"running")
            binding("history",external,"free")
            binding("idle",idle,"idle")
            binding("uncertain",unresolved,"occupied")
            binding("approval",approval,"approval")
            binding("other",other,"running",root / "another_workspace")
            broken=archives / "unreadable"
            broken.mkdir()
            (broken / "session.json").write_text("{",encoding="utf-8")
            initial=observe(store.db,workspace,archives,lambda archive:(rows[archive],None))
            self.assertEqual(sorted([external,approval]), initial["active_external_sids"])
            self.assertEqual([managed], initial["matched_managed_sids"])
            self.assertEqual([idle],initial["idle_sids"])
            self.assertEqual([unresolved],initial["unresolved_sids"])
            self.assertEqual(1,initial["unreadable_or_ambiguous_archives"])
            rows[running]="free"
            ended=observe(store.db,workspace,archives,lambda archive:(rows[archive],None))
            self.assertEqual([approval],ended["active_external_sids"])
            self.assertTrue(ended["not_admission_authority"])
