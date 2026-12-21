"""Preserve exact original wake ownership across an explicitly changed backend."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

DSH=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(DSH),str(DSH.parent/"runtime")]
from supervisor_execution import ReviewExecution


class SupervisorTransportHandoffTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root=Path(t.name)
        self.binding=self.root/"binding.json"
        self.cfg={"workspace":str(self.root),"db":str(self.root/"ledger.sqlite3")}

    def save(self):
        self.binding.write_text(json.dumps(self.cfg),encoding="utf-8")

    def test_native_technical_wait_moves_only_to_its_exact_readback(self):
        from hud_wake import WakeJournal
        from technical_returns import remember
        from original_flow import Flow
        from types import SimpleNamespace
        journal = WakeJournal(self.root/"journal.sqlite3")
        target = "workspace:" + str(self.root)
        original = dict(item_id="i", generation=2, request_id="req", seq=12)
        remember(journal, target, dict(original, item_key="step", item_title="test"))
        wake = journal.bound_supervision_coverage([original])["i"]
        cfg = dict(sample_return_wake=dict(target_id=target))
        row = dict(id="i", attempt=2, request="req", source=dict(witness=12), state="needs_verification",
                   finished=1, slot="released", checkpoint_generation=2, checkpoint_request="req",
                   intent=False, receipt={}, jobs=[], accepted_at=None, paused=False, claimed=False,
                   dispatch=None, wake_at=None, basis={}, order={})
        flow = SimpleNamespace(background=SimpleNamespace(journal=journal), store=Mock())
        with patch("original_flow.persist") as save:
            Flow.transfer_readback(flow,cfg,dict(row,slot="unknown"),wake,100)
            Flow.transfer_readback(flow,cfg,dict(row,source=dict(witness=13)),wake,100)
            save.assert_not_called()
            save.return_value = False
            Flow.transfer_readback(flow,cfg,row,wake,100)
            self.assertEqual("verify",save.call_args.args[3]["route"])
            self.assertTrue(journal.bound_supervision_coverage([original]))
            row["order"] = dict(technical_wake=wake["id"],seq=23,route="verify",phase="queued",basis={})
            Flow.transfer_readback(flow,cfg,row,wake,100)
            self.assertEqual(1,save.call_count)
            self.assertFalse(journal.bound_supervision_coverage([original]))

            # A pre-existing readback does not need a second order to adopt
            # its marker. A different order, marker or witness cannot do so.
            original = dict(original, seq=18)
            remember(journal, target, dict(original, item_key="step", item_title="test"))
            wake = journal.bound_supervision_coverage([original])["i"]
            row.update(source=dict(witness=18),basis=dict(witness=18))
            order = dict(seq=37, route="verify", phase="queued", basis=row["basis"])
            for other in (dict(order, basis={}), dict(order, technical_wake="other"),
                          dict(order, route="continue"), dict(order, phase="active")):
                Flow.transfer_readback(flow,cfg,dict(row,order=other),wake,100)
                self.assertTrue(journal.bound_supervision_coverage([original]))
            self.assertTrue(Flow.transfer_readback(flow,cfg,dict(row,order=order),wake,100))
            self.assertEqual(1,save.call_count)
            self.assertFalse(journal.bound_supervision_coverage([original]))

    def test_legacy_chat_delivery_yields_only_to_a_later_handback_for_that_item(self):
        from hud_wake import WakeJournal
        journal = WakeJournal(self.root/"journal.sqlite3")
        journal.record_entry(fingerprint="test", item_id=None, item_key="key", item_title="test",
            seqs=[48,49], source_harness="yoncode", target_harness="codex", target_id="chat",
            mode="auto", status="delivered", pass_count=0, message="review")
        ref = dict(item_id="item", generation=2, request_id=None, seq=48)
        wake = journal.bound_supervision_coverage([ref])["item"]["id"]
        at = journal.get_entry(wake)["updated_at"]
        newer = dict(ref, notice_review_at=at + 1)
        sibling = dict(ref, item_id="sibling", seq=49)
        self.assertEqual({"sibling"},set(journal.bound_supervision_coverage([newer,sibling])))
        self.assertTrue(journal.bound_supervision_coverage([dict(newer, request_id="real")]))
        self.assertTrue(journal.bound_supervision_coverage([dict(ref, notice_review_at=at)]))
        self.assertTrue(journal.bound_supervision_coverage([ref]))
        journal.record_entry(fingerprint="pending", item_id="item", item_key="key", item_title="test",
            seqs=[48], source_harness="yoncode", target_harness="codex", target_id="chat",
            mode="auto", status="uncertain", pass_count=0, message="review")
        self.assertTrue(journal.bound_supervision_coverage([newer])["item"]["uncertain"])

    def test_completed_older_turn_only_yields_to_newer_readback(self):
        from hud_wake import WakeJournal
        journal = WakeJournal(self.root/"journal.sqlite3")
        ref = dict(item_id="item", generation=2, request_id="request", seq=48)
        journal.record_entry(fingerprint="test", item_id="item", item_key="key", item_title="test",
            seqs=[48], source_harness="yoncode", target_harness="codex", target_id="workspace:old",
            mode="auto", status="uncertain", pass_count=0, message="review")
        wake = journal.bound_supervision_coverage([ref])["item"]["id"]
        journal.bind_ephemeral(wake, "route", "thread", "turn", "review")
        newer = dict(ref, native_readback_at=journal.get_entry(wake)["updated_at"] + 1)
        self.assertTrue(journal.bound_supervision_coverage([newer]))
        journal.finish_ephemeral(wake, dict(status="completed",thread_id="thread",turn_id="turn"))
        self.assertFalse(journal.bound_supervision_coverage([newer]))
        self.assertTrue(journal.bound_supervision_coverage([ref]))

    def test_newer_ledger_correction_can_read_a_finished_turn_without_acknowledging_it(self):
        from hud_wake import WakeJournal
        from original_flow import Flow
        journal = WakeJournal(self.root/"journal.sqlite3")
        ref = dict(task_id="task", item_id="item", generation=2, request_id="request", seq=48)
        journal.record_entry(fingerprint="test", item_id="item", item_key="key", item_title="test",
            seqs=[48], source_harness="yoncode", target_harness="codex", target_id="workspace:old",
            mode="auto", status="uncertain", pass_count=0, message="review", return_reviews=[ref])
        wake = journal.bound_supervision_coverage([ref])["item"]["id"]
        journal.bind_ephemeral(wake, "route", "thread", "turn", "review")
        journal.finish_ephemeral(wake, dict(status="completed",thread_id="thread",turn_id="turn"))
        row = dict(id="item",task_id="task",attempt=2,request="request",checkpoint_generation=2,
                   checkpoint_request="request",state="needs_verification",slot="released",finished=1,
                   source=dict(witness=48),advice={},order={},correction_at=journal.get_entry(wake)["updated_at"]+1)
        current = Flow.review_identity(row)
        self.assertTrue(journal.bound_supervision_coverage([current]))
        journal.record_return_review_observations(wake,[dict(original=ref,status="review_unconsumed",
            decision_seq=None,cause="four_state_writeback_pending")],"completed")
        self.assertFalse(journal.bound_supervision_coverage([current]))
        self.assertTrue(journal.bound_supervision_coverage([Flow.review_identity(dict(row, slot="unknown"))]))
        self.assertTrue(journal.bound_supervision_coverage([ref]))
        self.assertEqual("review_unconsumed",journal.get_return_reviews(wake)[0]["status"])

    def test_cross_target_journal_only_fences_its_exact_original(self):
        from hud_wake import WakeJournal, send_journaled_wake, DependencyWakeNotStarted
        journal=WakeJournal(self.root/"journal.sqlite3")
        def witness(item,generation,seq):
            return dict(task_id="task",item_id=item,generation=generation,seq=seq,
                        request_id=f"request-{item}-{generation}")
        exact=witness("confirmed",2,7)
        unsure=witness("unknown",3,8)
        unstarted=witness("not-started",1,10)
        for state,original in [("delivered",exact),("uncertain",unsure)]:
            journal.record_entry(fingerprint=original["item_id"],item_id=original["item_id"],
                item_key="key",item_title="Title",seqs=[original["seq"]],source_harness="yoncode",
                target_harness="codex",target_id="workspace:old-target",mode="auto",
                status=state,pass_count=0,message="old exact receipt",return_reviews=[original])
        def no_turn(*args):
            raise DependencyWakeNotStarted("authoritative preturn rejection")
        with self.assertRaises(DependencyWakeNotStarted):
            send_journaled_wake(journal,target_harness="codex",target_id="workspace:old-target",
                item_id=unstarted["item_id"],seqs=[unstarted["seq"]],message="proved not started",
                return_reviews=[unstarted],background_sender=no_turn)
        siblings=[witness("sibling",3,8),unstarted,witness("unknown",4,12),dict(exact,seq=17)]
        covered=journal.bound_supervision_coverage([exact,dict(unsure,seq=18),*siblings])
        self.assertEqual({"confirmed","unknown"},set(covered))
        self.assertFalse(covered["confirmed"]["uncertain"])
        self.assertTrue(covered["unknown"]["uncertain"])
        self.assertFalse(journal.bound_supervision_coverage(siblings))
        sender=Mock()
        duplicate=send_journaled_wake(journal,target_harness="yoncode",target_id="workspace:new-target",
                item_id=exact["item_id"],seqs=[7],message="new address, exact evidence",
                return_reviews=[exact],deduplicate_events=True,background_sender=sender)
        self.assertTrue(duplicate["duplicate"])
        sender.assert_not_called()

    def test_switched_policy_rejects_late_screen_and_capacity_codex(self):
        from sample_return_wake import resume_capacity_waits
        from yoncode_screen import escalate_one
        from unittest.mock import Mock
        self.cfg["supervisor_execution"]={"harness":"yoncode"}
        self.save()
        previous=ReviewExecution("codex","old","low")
        journal,store,background=Mock(),Mock(),Mock()
        self.assertEqual([],resume_capacity_waits(Path(self.cfg["db"]),journal,"workspace:old",
                         None,None,binding=self.binding,background=background,supervisor_policy=previous))
        self.assertIsNone(escalate_one(store,{"late":{"route":"escalate","seq":8}},journal,background,
                                      {},9,binding=self.binding))
        journal.capacity_waits.assert_not_called()
        store.read_snapshot.assert_not_called()
        background.submit.assert_not_called()

    def test_old_unknown_holds_only_that_original_and_sibling_can_continue(self):
        from sample_return_wake import NativeReviewOwnership, deliver
        from hud_wake import WakeJournal
        from runtime import Store
        Store.bootstrap(self.cfg["db"])
        target="workspace:"+str(self.root)
        self.cfg.update(sample_return_wake={"target_id":target,"review_thread_id":"stale",
            "review_policy":{"transport":"ephemeral","model":"old","reasoning_effort":"low"}},
            resident_terminal_recovery=True)
        self.save()
        cursor=self.root/"wake.seq"
        cursor.write_text("6",encoding="ascii")
        journal_path=self.root/"wake-journal.sqlite3"
        journal=WakeJournal(journal_path)
        owner=NativeReviewOwnership(journal,cursor,target)
        unknown=dict(item_id="old-original",generation=1,seq=7,request_id="unknown",
                     item_title="Original that may have run",item_key="unknown",paused=False,state="needs_verification")
        sibling=dict(unknown,item_id="sibling",seq=8,request_id="unstarted",item_key="sibling")
        journal.record_entry(fingerprint="old",item_id="old-original",item_key="unknown",item_title="Old",
            seqs=[7],source_harness="yoncode",target_harness="codex",target_id="workspace:old",
            mode="auto",status="uncertain",pass_count=0,message="previous adapter")
        with patch("sample_return_wake.read_batch_details",return_value=(8,[unknown,sibling])), \
                patch("technical_returns.route_returns",side_effect=lambda _a,_b,_c,_d,ready,*_:ready), \
                patch("yoncode_verdict.consume",return_value=None) as consume, \
                patch("routine_continuation.route_one",return_value="sibling-request") as next_original, \
                patch("codex_workspace.start_supervisor") as old_sender:
            result=deliver(Path(self.cfg["db"]),cursor,None,target,target_harness="yoncode",
                    journal_db=journal_path,binding=self.binding,background=owner,supervisor_policy=ReviewExecution())
        self.assertEqual("sibling-request",result["routine_request"])
        self.assertEqual("8",cursor.read_text(encoding="ascii"))
        self.assertEqual("sibling",consume.call_args.args[3]["item_id"])
        self.assertEqual("sibling",next_original.call_args.args[3]["item_id"])
        self.assertTrue(journal.bound_supervision_coverage([unknown])["old-original"]["uncertain"])
        old_sender.assert_not_called()
