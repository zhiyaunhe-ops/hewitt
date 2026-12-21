"""Codex personal delivery is not a transition of an SAMPLE business item."""
import csv
from datetime import datetime, timedelta
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from codex_worklog import classify_answer
from hud_worklog import WorkLog, _duration, export_day


START = datetime.fromisoformat("2025-12-14T15:30:00+00:00")  # 23:30 HKT
DAY = "2025-12-14"
NEXT = "2025-12-15"


def header(sid="main", **meta):
    payload = {"id":sid, "source":"vscode", "thread_source":"user", **meta}
    return {"type":"session_meta", "payload":payload}


def event(sec, kind, turn="one", **data):
    return {"type":"event_msg", "timestamp":(START+timedelta(seconds=sec)).isoformat(),
            "payload":{"type":kind,"turn_id":turn, **data}}


def message(sec, text, turn="one", sid="main", phase=None):
    item = {"type":"UserMessage","content":[{"type":"text","text":text}]}
    if phase:
        item = {"type":"AgentMessage","phase":phase,"content":[{"type":"Text","text":text}]}
    return event(sec,"item_completed",turn,item=item,thread_id=sid)


def ask(sec=0, q="修复 SAMPLE UAT 报销金额", *, turn="one", sid="main", trigger="composer"):
    return [event(sec,"task_started",turn,turn_attribution={"turn_trigger":trigger}),
            message(sec+1,q,turn=turn,sid=sid)]


def answer(sec, text="已修复，需要另行验收。", turn="one"):
    return event(sec,"task_complete",turn,last_agent_message=text)


def run(sec, goal, role="yonyou"):
    return event(sec,"item_completed",item=dict(type="McpToolCall",server="browser-ai",tool="run_begin",
                 arguments={"goal":goal,"browserRole":role},status="completed"))


class WorklogTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.roots = [self.root/"sessions",self.root/"archived_sessions"]
        for path in self.roots:
            path.mkdir()
        self.ledger = self.root/"tasks.sqlite3"
        self.log = WorkLog(self.ledger, self.roots)

    def write(self, rows, name="one", archive=False):
        path = self.roots[int(archive)]/(name+".jsonl")
        path.write_text("".join(json.dumps(r,ensure_ascii=False)+"\n" for r in rows), encoding="utf-8")
        return path

    def report(self, day=DAY, log=None):
        return (log or self.log).read(day,refresh=True,cache_allowed=lambda:True)

    def test_delivered_without_acceptance_is_counted_once_not_per_message(self):
        rows = [header(), *ask(), message(8,"另外再看看税额"), answer(200,"问题已解决，尚未验收。"),
                *ask(900,"补充说明",turn="two"), answer(960,"已更新说明。","two")]
        self.write(rows)
        self.write(rows[:4],archive=True)
        view = self.report()
        self.assertEqual(view["summary"]["solve"], {"mean_ms":200000,"samples":1,"total_ms":200000})
        self.assertEqual(view["summary"]["check"], {"mean_ms":None,"samples":0,"total_ms":None})
        self.assertEqual(view["summary"]["follow_up"]["mean_ms"],60000)
        self.assertEqual(view["trend"][-1], {"date":DAY,"solved":1})
        self.assertEqual(view["summary"]["solved"],1)
        row, = view["rows"]
        self.assertEqual(row["solved_at"],DAY+"T23:33:20+08:00")
        self.assertEqual(len(row["events"]),2)
        self.assertIsNone(row["check_ms"])
        self.assertFalse(self.ledger.exists())

    def test_idle_gaps_and_repeated_receipts_are_not_time_spent(self):
        events = [header(), *ask(),answer(60,"还没解决，等待配置。"),
                  *ask(3600,"再试一下",turn="retry"),answer(3780,turn="retry"),
                  *ask(4000,"请验收一下",turn="qa"),answer(4360,"已实测通过。",turn="qa")]
        self.write(events)
        self.write(events,archive=True)
        self.assertEqual(self.report()["summary"]["solved"],0)
        view = self.report(NEXT)
        self.assertEqual(view["summary"]["solved"],1)
        self.assertEqual(view["summary"]["solve"]["mean_ms"],240000)
        self.assertEqual(view["summary"]["check"]["mean_ms"],360000)
        self.assertEqual(view["summary"]["active"]["mean_ms"],540000)
        self.assertEqual(view["rows"][0]["today_work_ms"],180000)

    def test_switch_before_midnight_splits_check_but_does_not_shift_resolution(self):
        self.write([header(),*ask(1600),message(1700,"已修复，现在开始验收。",phase="commentary"),
                    answer(1900,"已修复并验证通过。")])
        a,b = self.report(),self.report(NEXT)
        self.assertEqual(a["summary"]["solved"],1)
        self.assertEqual(a["summary"]["solve"]["mean_ms"],100000)
        self.assertEqual(a["summary"]["check"]["mean_ms"],100000)
        self.assertEqual(b["summary"]["solved"],0)
        self.assertEqual(b["summary"]["check"]["mean_ms"],100000)
        self.assertEqual(b["rows"][0]["status"],"checking")
        self.assertEqual(b["rows"][0]["check_ms"],200000)

    def test_native_duration_includes_delay_before_the_first_logged_event(self):
        self.write([header(),*ask(6),message(100,"现在开始验收",phase="commentary"),
                    event(150,"task_complete",duration_ms=150000,last_agent_message="已解决。")])
        result = self.report()["summary"]
        self.assertEqual(result["solve"]["mean_ms"],100000)
        self.assertEqual(result["check"]["mean_ms"],50000)
        self.assertEqual(result["active"]["total_ms"],150000)

    def test_separate_samples_when_only_one_session_is_checked(self):
        self.write([header(),*ask(),answer(300,"已修复。暂时没有实测记录。")])
        self.write([header("other"),*ask(sid="other"),answer(600),
                    *ask(700,"重新复测",turn="qa",sid="other"),
                    answer(750,"回归通过。",turn="qa")],name="other")
        result = self.report()["summary"]
        self.assertEqual(result["solved"],2)
        self.assertEqual(result["solve"]["mean_ms"],450000)
        self.assertEqual(result["check"]["samples"],1)
        self.assertEqual(result["check"]["mean_ms"],50000)
        self.assertEqual(result["active"],{"samples":2,"mean_ms":475000,"total_ms":950000})

    def test_reopen_supersedes_prior_solution_until_next_fix(self):
        rows = [header(),*ask(),answer(100),
                *ask(1900,"还是报错，请再修一下。",turn="retry"),answer(2000,"尚未修好。",turn="retry")]
        self.write(rows)
        self.assertEqual(self.report()["summary"]["solved"],0)
        self.write([*rows,*ask(2600,"继续处理",turn="fix"),answer(2900,"已修复。",turn="fix")])
        after = self.report(NEXT)
        self.assertEqual(after["summary"]["solved"],1)
        self.assertEqual(after["summary"]["solve"]["mean_ms"],500000)
        self.assertEqual(after["trend"][-2]["solved"],0)

    def test_staff_review_and_return_to_configuration(self):
        self.write([header(),*ask(q="调整加班餐报销限额"),run(40,"SAMPLE UAT 修改单据","configuration"),
                    run(120,"SAMPLE UAT 员工复测限额"),run(200,"修改明细金额","configuration"),answer(300)])
        r = self.report()["rows"][0]
        self.assertEqual(r["match"],"SAMPLE 操作与业务关键词")
        self.assertEqual(r["solve_ms"],220000)
        self.assertEqual(r["check_ms"],80000)
        self.assertEqual(r["solved_at"],DAY+"T23:35:00+08:00")
        self.assertEqual([s["phase"] for s in r["events"][0]["phases"]],["solve","check","solve"])

    def test_diagnosis_and_delegated_verification_are_not_timed_as_acceptance(self):
        self.write([header(),*ask(),run(10,"SAMPLE UAT 员工核对原单定位问题"),
                    message(40,"接下来让 YonCode 负责验收。",phase="commentary"),
                    answer(60,"已修复，实际审批回归已交给 YonCode。")])
        result = self.report()["summary"]
        self.assertEqual(result["solve"]["mean_ms"],60000)
        self.assertIsNone(result["check"]["mean_ms"])

    def test_automation_shells_children_fork_prefix_foreign_user_and_hud_are_excluded(self):
        for i, meta in enumerate((dict(source="exec"),dict(thread_source="subagent"),
                        dict(originator="codex-app-server-sdk"),dict(source={"subagent":"run"}))):
            self.write([header(**meta),*ask(),answer(60)],name="nonuser"+str(i))
        self.write([header(),*ask(trigger="automation_heartbeat_scheduled"),answer(60)],name="auto")
        self.write([header(),*ask(trigger="app_tool_send_message"),answer(60)],name="agent")
        self.write([header(),*ask(sid="other"),answer(60)],name="foreign")
        self.write([header(forked_from_id="p",subagent_history_start_ordinal=4),*ask(),answer(60)],name="fork")
        self.write([header("hud"),*ask(q="Hewitt HUD 统计每天解决多少 SAMPLE 问题",sid="hud"),
                    answer(300,"已更新。")],name="hud")
        self.write([header("web"),*ask(q="修复 SAMPLE.NET 的问题",sid="web"),answer(150)],name="web")
        self.write([header("other"),*ask(q="ERPNext 报销问题",sid="other"),answer(160)],name="other")
        self.assertEqual(self.report()["rows"],[])

    def test_incomplete_abort_progress_no_reproduction_or_checks_alone_do_not_count(self):
        for i, end in enumerate(([],[event(200,"turn_aborted")],[answer(200,"正在处理，尚未解决。")],
                        [answer(210,"已派单，正在执行。")],[answer(220,"实测没有复现报错。")],
                        [answer(230,"已验收通过。")],[answer(240,"")])):
            key = "a"+str(i)
            self.write([header(key),*ask(sid=key),*end],name=key)
        view = self.report()
        self.assertEqual(len(view["rows"]),7)
        self.assertEqual(view["summary"]["solved"],0)
        self.assertEqual(view["summary"]["solve"]["samples"],0)

    def test_durable_history_no_raw_messages_output_or_credentials(self):
        prompt = "SAMPLE 审批条件问题 user-private-content"
        self.write([header(),*ask(q=prompt),answer(120,"已修复。hidden-response-text")])
        (self.root/"session_index.jsonl").write_text(json.dumps(
            dict(id="main",thread_name="secret user@example.invalid")),encoding="utf-8")
        view = self.report()
        self.assertEqual(view["summary"]["solved"],1)
        for secret in ("user-private-content","hidden-response-text","user@example.invalid",str(self.root)):
            self.assertNotIn(secret,json.dumps(view,ensure_ascii=False))
            self.assertNotIn(secret.encode(),self.log.path.read_bytes())
        reloaded = WorkLog(self.ledger,[])
        cached = self.report(log=reloaded)
        self.assertEqual(cached["summary"]["solved"],1)
        self.assertFalse(cached["source_available"])
        self.assertTrue(cached["rows"][0]["retained"])
        self.write([header(),*ask(2000,"复测一下",turn="two"),answer(2200,"复测通过。","two")])
        update = self.report(NEXT)
        self.assertEqual(update["summary"]["solved"],0)
        self.assertEqual(update["summary"]["check"]["mean_ms"],200000)
        self.assertEqual(update["rows"][0]["solve_ms"],120000)

    def test_manual_correction_replay_conflict_and_restore(self):
        self.write([header(),*ask(),answer(90,"这是一个没有匹配关键字的结论。")])
        self.assertEqual(self.report()["summary"]["solved"],0)
        for _ in range(2):
            self.log.adjust("main","one","auto")
        self.assertEqual(self.report()["summary"]["solved"],1)
        with self.assertRaises(ValueError):
            self.log.adjust("main","exclude","auto")
        with self.assertRaises(ValueError):
            self.log.adjust("main","unknown","one")
        self.log.adjust("main","exclude","one")
        self.assertEqual(self.report()["summary"]["sessions"],0)
        self.log.adjust("main","auto","exclude")
        self.assertEqual(self.report()["rows"][0]["status"],"recorded")
        self.assertFalse(self.ledger.exists())

    def test_read_only_and_csv_use_original_date_and_blank_untimed_stage(self):
        self.write([header(cwd="D:/project/sample-uat/runtime"),*ask(q="修复这张单"),answer(150)])
        view = self.log.read(DAY,cache_allowed=lambda:False)
        self.assertFalse(self.log.path.exists())
        self.assertIn("warning",view)
        exported = list(csv.reader(StringIO(export_day(view).decode("utf-8-sig"))))
        self.assertEqual(len(exported),2)
        self.assertEqual(exported[1][0],DAY)
        self.assertEqual(exported[1][5:7],["150.0",""])

    def test_window_clamping_and_overlap(self):
        self.assertEqual(_duration([(1,3),(6,10),(7,12),(18,26)],4,15),6)
        self.assertEqual(_duration([(100,200)],10,50),0)
        self.assertEqual(_duration([(1,8),(7,21)],5,20),15)

    def test_assistant_final_is_only_usable_after_turn_end(self):
        rows = [header(),*ask(),message(100,"问题已解决",phase="final_answer")]
        self.write(rows)
        self.assertEqual(self.report()["summary"]["solved"],0)
        self.write(rows+[event(101,"task_completed")])
        self.assertEqual(self.report()["summary"]["solved"],1)

    def test_english_and_chinese_claims_do_not_need_acceptance(self):
        for text in ("已修复，无需验收。","问题已解决，但暂未进行独立验收。","已完成。",
                     "Fixed the missing workflow field. Awaiting acceptance."):
            with self.subTest(text=text):
                self.assertTrue(classify_answer(text,"请修复 SAMPLE 报销问题"))
        for text in ("修复失败。","未修复，已完成诊断。","我会修复。","Fix pending.",
                     "已经安排测试。", "已完成 1/3，等你确认。", "没有解决。", "已修改，但问题仍然存在。"):
            with self.subTest(text=text):
                self.assertFalse(classify_answer(text,"请修复 SAMPLE 报销问题"))
        self.assertEqual(classify_answer("已定位，根因是版本不一致。","请查明根因"),"定位")


if __name__ == "__main__":
    unittest.main()
