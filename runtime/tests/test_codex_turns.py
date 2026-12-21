import json
from collections import defaultdict
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from codex_turns import CodexTurns


class CodexTurnsTest(unittest.TestCase):
    def test_inherited_usage_and_quota_snapshots_do_not_double_count(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'legacy.jsonl'
            def line(kind, **payload):
                return json.dumps(dict(type=kind, timestamp='2026-12-15T16:05:00Z', payload=payload)) + '\n'
            u = dict(input_tokens=100, cached_input_tokens=80, output_tokens=20, total_tokens=120)
            prefix = (line("session_meta", id="child", forked_from_id="parent", subagent_history_start_ordinal=2)
                      + line("token_usage_record", response_id="inherited", usage=u))
            last = line("event_msg", type="token_count", info=dict(
                last_token_usage=u, total_token_usage=dict(total_tokens=10000)))
            body = (prefix + line("event_msg", type="task_started", turn_id="t")
                    + line("turn_context", turn_id="t", model="gpt-6.2-sol") + last + last)
            for log in (body, body + line("token_usage_record", response_id="new", usage=u) + last):
                path.write_text(log, encoding="utf8")
                usage = {}
                CodexTurns([Path(folder)]).daily(usage=usage)
                self.assertEqual(list(usage.values()), [("2026-12-16T00", "gpt-6.2-sol", 100,80,0,20)])

    def test_models_follow_turn_identity_and_parallel_minutes_are_unique(self):
        with tempfile.TemporaryDirectory() as folder:
            rows = [('session_meta', dict(id='native', source='vscode'))]
            for turn, model in [('a', 'gpt-6.3-astra'), ('b', 'gpt-6.2-sol')]:
                rows.append(('event_msg', dict(type='task_started', turn_id=turn)))
                rows.append(('turn_context', dict(turn_id=turn, model=model)))
            rows.append(('event_msg',dict(type='item_completed', turn_id='a', item={'type':'AgentMessage'})))
            path = Path(folder) / 'model.jsonl'
            with path.open('w', encoding='utf8') as stream:
                for i,(kind,payload) in enumerate(rows):
                    stamp = '2026-12-15T16:06:00Z' if i==5 else '2026-12-15T16:05:00Z'
                    print(json.dumps(dict(timestamp=stamp, type=kind, payload=payload)), file=stream)
            activity, models = set(), defaultdict(set)
            CodexTurns([Path(folder)]).daily(activity, models)
            self.assertEqual(len(activity), 2)
            self.assertEqual(len(models['gpt-6.3-astra']), 2)
            self.assertEqual(len(models['gpt-6.2-sol']), 1)

    def test_count_human_turns_across_archives_and_refresh(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            def line(kind, **payload):
                return json.dumps(dict(type=kind, timestamp='2026-12-15T16:05:00Z', payload=payload)) + '\n'

            def message(turn, text, kind='UserMessage'):
                item = dict(type=kind, content=[dict(type='text', text=text)])
                return line('event_msg', type='item_completed', turn_id=turn, thread_id='t', item=item)

            def start(turn, trigger):
                return line('event_msg', type='task_started', turn_id=turn,
                            turn_attribution=dict(turn_trigger=trigger))

            body = (start('1', 'composer') + message('1', 'yonCODE YonCode提及') +
                    message('1', 'Hewitt') + message('1', 'SAMPLE', 'AgentMessage') +
                    start('2', 'automation_heartbeat_scheduled') + message('2', 'SAMPLE') +
                    start('3', 'remote_android') + message('3', 'grasp'))
            log = line('session_meta', id='t', source='vscode') + body
            live = root / 'live.jsonl'
            live.write_text(log, encoding='utf8')
            (root / 'archive.jsonl').write_text(log, encoding='utf8')
            (root / 'worker.jsonl').write_text(line('session_meta', id='t', source='exec') +
                                              start('4', 'composer') + message('4', 'SAMPLE'), encoding='utf8')
            stats = CodexTurns([root])
            self.assertEqual(stats.daily()['days'], {'2026-12-16': {'total': 2, 'project': 2}})

            def other(body):
                return (line('session_meta', id='other', source='vscode') +
                        body.replace('"thread_id": "t"', '"thread_id": "other"'))

            early = (start('5', 'queue') + message('5', 'grasp') +
                     message('5', 'SAMPLE', 'AgentMessage') +
                     start('6', 'automation_heartbeat_scheduled') + message('6', '用友'))
            (root / 'early.jsonl').write_text(other(early).replace('16:05', '15:55'), encoding='utf8')
            self.assertEqual(stats.daily()['days']['2026-12-15'], {'total': 1})

            later = start('7', 'composer') + message('7', '用友') + start('8', 'queue') + message('8', '继续')
            (root / 'later.jsonl').write_text(other(later), encoding='utf8')
            result = stats.daily()
            self.assertEqual(result['days'], {'2026-12-15': {'total': 1, 'project': 1},
                                              '2026-12-16': {'total': 4, 'project': 4}})
            self.assertEqual(result['hours']['2026-12-16T00'], {'total': 4, 'project': 4})
            self.assertNotIn('yoncode', json.dumps(result))
            self.assertNotIn('用友', json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    unittest.main()
