"""Functional coverage for the WORKER-PC Telegram and mailbox bridge."""
import json
from contextlib import asynccontextmanager
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import runtime
from importlib.util import find_spec
from pilot_store import PilotStore
import telegram_hepc
import telegram_codex


class TelegramDouble:
    def __init__(self):
        self.updates = []
        self.messages = []
        self.calls = []
        self.edits = []

    def call(self, method, payload):
        self.calls.append((method, payload))
        if method == "getUpdates":
            return [u for u in self.updates if u['update_id'] >= payload.get('offset', 0)]
        if method == "sendMessage":
            self.messages.append(payload)
            return {"message_id": len(self.messages)}
        if method == "editMessageText":
            self.edits.append(payload)
            return {"message_id": payload['message_id']}
        if method == "answerCallbackQuery":
            return True
        raise AssertionError(method)


class MailDouble:
    def __init__(self):
        self.orders = []
        self.inbox = []

    def send(self, order):
        self.orders.append(order)
        return '<order@example.test>'

    def replies(self, request_id, message_id):
        return iter(self.inbox)


class SupervisorDouble:
    def __init__(self):
        self.submissions = []
        self.answers = {}
        self.changes = []
        self.current = {'provider': 'p', 'model': 'one', 'effort': None, 'permission': 'danger-full-access',
                        'models': [{'provider': 'p', 'model': 'one', 'efforts': ['low', 'high']},
                                   {'provider': 'p', 'model': 'two', 'efforts': []}],
                        'permissions': ['danger-full-access', 'default']}

    def settings(self, change=None):
        if change is not None:
            self.changes.append(change)
            self.current.update(change)
        return self.current.copy()

    def submit(self, request_id, text, reply_to):
        self.submissions.append((request_id, text, reply_to))
        return {'turn_id': request_id, 'answer': self.answers.get(request_id)}

    def read(self, request_id, turn_id):
        assert turn_id == request_id
        return {'answer': self.answers.get(request_id)}


class TelegramHepcTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = PilotStore(Path(self.temp.name) / 'state.sqlite3')
        self.telegram = TelegramDouble()
        self.mailbox = MailDouble()
        self.supervisor = SupervisorDouble()
        self.bridge = telegram_hepc.Bridge(self.store, self.telegram, self.mailbox, 42, 99, supervisor=self.supervisor)

    def tearDown(self):
        self.temp.cleanup()

    def update(self, update_id, text, chat_id=42, chat_type='private'):
        self.telegram.updates.append({'update_id': update_id, 'message': {
            'message_id': update_id, 'chat': {'id': chat_id, 'type': chat_type},
            'from': {'id': 1, 'is_bot': False}, 'text': text}})

    def test_settings_commands_and_buttons_apply_without_forwarding_text(self):
        self.update(1, '/help')
        self.bridge.poll()
        buttons = [button for row in self.telegram.messages[-1]['reply_markup']['inline_keyboard'] for button in row]
        self.assertTrue(any(button['callback_data'] == 'settings' for button in buttons))
        self.bridge.on_callback({'id': 'open-settings', 'from': {'id': 42}, 'message': {
            'message_id': 1, 'chat': {'id': 42, 'type': 'private'}}, 'data': 'settings'})
        self.assertIn('Codex 主控设置', self.telegram.messages[-1]['text'])
        for update_id, command in enumerate(('/settings', '/model', '/effort', '/permission'), 2):
            self.update(update_id, command)
            self.bridge.poll()
            self.assertIn('reply_markup', self.telegram.messages[-1])
            self.assertIn('Codex', self.telegram.messages[-1]['text'])
            self.assertNotIn('DSH', self.telegram.messages[-1]['text'])
        buttons = [button for row in self.telegram.messages[-1]['reply_markup']['inline_keyboard'] for button in row]
        choice = next(button['callback_data'] for button in buttons if button['text'] == 'default')
        self.telegram.updates.append({'update_id': 6, 'callback_query': {
            'id': 'settings-choice', 'from': {'id': 42}, 'message': {
                'message_id': 5, 'chat': {'id': 42, 'type': 'private'}}, 'data': choice}})
        self.bridge.poll()
        self.assertEqual([{'permission': 'default'}], self.supervisor.changes)
        self.update(7, '/model p/two')
        self.bridge.poll()
        self.assertEqual({'provider': 'p', 'model': 'two'}, self.supervisor.changes[-1])
        self.bridge.on_callback({'id': 'stale', 'from': {'id': 42}, 'message': {
            'message_id': 5, 'chat': {'id': 42, 'type': 'private'}}, 'data': 'pick:effort:obsolete'})
        self.assertEqual(2, len(self.supervisor.changes))
        self.bridge.collect_supervisor()
        self.assertEqual([], self.supervisor.submissions)

    def test_dispatch_receipts_status_and_restart_deduplication(self):
        self.update(1, '/hepc')
        self.bridge.poll()
        self.assertEqual(1, len(self.mailbox.orders))
        tasks = self.store.list_tasks()
        self.assertEqual(1, len(tasks))
        task_id = tasks[0]['id']
        uuid.UUID(task_id)
        self.assertTrue(any(task_id in message['text'] for message in self.telegram.messages))
        order = self.mailbox.orders[0]
        checkpoint = self.store.get_task(task_id)['items'][0]['checkpoint']
        self.assertEqual(order['request_id'], checkpoint['request_id'])
        self.assertEqual('<order@example.test>', checkpoint['mail_message_id'])
        self.assertTrue(order['files'])

        self.bridge = telegram_hepc.Bridge(self.store, self.telegram, self.mailbox, 42, 99)
        self.bridge.poll()
        self.assertEqual(1, len(self.mailbox.orders))
        self.assertEqual(1, len(self.store.list_tasks()))
        self.update(2, '/status ' + task_id[:8])
        self.bridge.poll()
        self.assertIn(task_id, self.telegram.messages[-1]['text'])

        self.mailbox.inbox = [{'uid': 1, 'message_id': '<ack@example.test>', 'report': None}]
        card_id = 1
        self.bridge.collect()
        self.assertEqual(card_id, self.telegram.edits[-1]['message_id'])
        report = {'request_id': order['request_id'], 'hostname': 'WORKER-PC',
                  'repository': order['repository'], 'git_head': 'a' * 40,
                  'files': [{'path': path, 'present': True} for path in order['files']]}
        self.mailbox.inbox.append({'uid': 2, 'message_id': '<result@example.test>', 'report': report})
        self.bridge.collect()
        item = self.store.get_task(task_id)['items'][0]
        self.assertEqual(report, item['evidence']['report'])
        self.assertEqual('completed', item['state'])
        self.assertEqual(card_id, self.telegram.edits[-1]['message_id'])
        self.assertIn('WORKER-PC', self.telegram.edits[-1]['text'])
        self.update(3, '/status ' + task_id[:8])
        self.bridge.poll()
        detail = self.telegram.messages[-1]['text']
        for entry in ('执行记录', '盘点要求已发出', 'WORKER-PC 回复接单', '盘点报告已核对'):
            self.assertIn(entry, detail)
        self.assertIn(task_id, detail)
        message_count = len(self.telegram.messages)
        self.bridge = telegram_hepc.Bridge(self.store, self.telegram, self.mailbox, 42, 99)
        self.bridge.collect()
        self.assertEqual(message_count, len(self.telegram.messages))

    def test_menu_tasks_inventory_and_detail_callback(self):
        self.update(1, '/start')
        self.bridge.poll()
        buttons = [button['text'] for row in self.telegram.messages[-1]['reply_markup']['inline_keyboard']
                   for button in row]
        self.assertTrue(any('最近任务' in button for button in buttons))
        self.assertTrue(any('盘点 WORKER-PC' in button for button in buttons))
        self.update(2, '/help')
        self.bridge.poll()
        self.assertIn('inline_keyboard', self.telegram.messages[-1]['reply_markup'])
        self.update(3, '/inventory')
        self.bridge.poll()
        self.assertEqual(1, len(self.mailbox.orders))
        task_id = self.store.list_tasks()[0]['id']
        order = self.mailbox.orders[0]
        report = {'request_id': order['request_id'], 'hostname': 'WORKER-PC',
                  'repository': order['repository'], 'git_head': 'b' * 40,
                  'files': [{'path': path, 'present': index != 0}
                            for index, path in enumerate(order['files'])]}
        self.mailbox.inbox = [{'uid': 1, 'message_id': '<result@example.test>', 'report': report}]
        self.bridge.collect()
        self.update(4, '/tasks')
        self.bridge.poll()
        buttons = [button for row in self.telegram.messages[-1]['reply_markup']['inline_keyboard']
                   for button in row]
        self.assertTrue(any(task_id in button['callback_data'] for button in buttons))
        self.telegram.updates.append({'update_id': 5, 'callback_query': {
            'id': 'callback-1', 'from': {'id': 42, 'is_bot': False},
            'message': {'message_id': 4, 'chat': {'id': 42, 'type': 'private'}},
            'data': 'detail:' + task_id}})
        self.bridge.poll()
        self.assertEqual(1, len(self.mailbox.orders))
        self.assertTrue(any(method == 'answerCallbackQuery' for method, _ in self.telegram.calls))
        rendered = [payload['text'] for method, payload in self.telegram.calls
                    if method in ('sendMessage', 'editMessageText')]
        self.assertTrue(any(all(path in text for path in order['files']) for text in rendered))

    def test_lost_telegram_reply_replays_without_dispatching_again(self):
        self.update(1, '/hepc')
        original_call = self.telegram.call
        def fail_reply(method, payload):
            if method == 'sendMessage':
                raise OSError('response lost')
            return original_call(method, payload)
        self.telegram.call = fail_reply
        with self.assertRaises(OSError):
            self.bridge.poll()
        self.telegram.call = original_call
        self.bridge = telegram_hepc.Bridge(self.store, self.telegram, self.mailbox, 42, 99)
        self.bridge.poll()
        self.assertEqual(1, len(self.mailbox.orders))
        self.assertEqual(1, len(self.store.list_tasks()))
        self.assertEqual(1, len(self.telegram.messages))

    def test_mailbox_parses_reply_json_without_treating_quoted_order_as_report(self):
        mailbox = telegram_hepc.Mailbox()
        mailbox.address = "worker@example.invalid"
        request_id = 'WORKER-TK-123'
        original_id = '<order@example.test>'
        report = {'request_id': request_id, 'hostname': 'WORKER-PC',
                  'repository': telegram_hepc.REPOSITORY, 'git_head': 'a' * 40,
                  'files': [{'path': path, 'present': True} for path in telegram_hepc.FILES]}
        quoted = ('\n-----Original Message-----\n```json\n' +
                  json.dumps({'request_id': request_id, 'files': telegram_hepc.FILES}) + '\n```')
        messages = {
            1: {'uid': 1, 'message_id': '<other@example.test>', 'in_reply_to': original_id,
                'body_text': '处理中。' + quoted, 'attachments': []},
            2: {'uid': 2, 'message_id': '<result@example.test>', 'in_reply_to': original_id,
                'body_text': '盘点完成。\n```json\n' + json.dumps(report) + '\n```' + quoted,
                'attachments': []},
        }
        def read(path, **_params):
            if not path:
                return {'items': [{'uid': uid, 'message_id': message['message_id'],
                                   'from_addr': mailbox.address}
                                  for uid, message in reversed(list(messages.items()))]}
            return {'item': messages[int(path[1:])]}
        mailbox.read = read
        self.assertEqual([{'uid': 2, 'message_id': '<result@example.test>', 'report': report}],
                         list(mailbox.replies(request_id, original_id)))

    def test_group_messages_do_not_dispatch(self):
        self.update(1, '/hepc', chat_type='group')
        self.bridge.poll()
        self.assertEqual([], self.mailbox.orders)
        self.assertEqual([], self.store.list_tasks())

    def test_private_text_survives_restart_and_receives_its_own_reply(self):
        self.update(1, '请查看进度')
        self.telegram.updates[-1]['message']['reply_to_message'] = {'text': '此前讨论'}
        self.bridge.poll()
        with self.store.tx() as con:
            row = con.execute('SELECT text, reply_to FROM telegram_codex_messages').fetchone()
        self.assertEqual(('请查看进度', '此前讨论'), tuple(row))
        self.assertEqual([], self.supervisor.submissions)
        self.bridge = telegram_hepc.Bridge(self.store, self.telegram, self.mailbox, 42, 99, supervisor=self.supervisor)
        self.bridge.poll()
        self.bridge.collect_supervisor()
        request_id = 'telegram:99:42/1'
        self.assertEqual([(request_id, '请查看进度', '此前讨论')], self.supervisor.submissions)
        self.assertEqual(1, self.telegram.messages[-1]['reply_parameters']['message_id'])
        card_id = len(self.telegram.messages)
        self.supervisor.answers[request_id] = '**进度正常**，执行 `a < b & c`，<script>是文本</script>'
        self.bridge = telegram_hepc.Bridge(self.store, self.telegram, self.mailbox, 42, 99, supervisor=self.supervisor)
        self.bridge.collect_supervisor()
        self.assertEqual(card_id, self.telegram.edits[-1]['message_id'])
        self.assertEqual('HTML', self.telegram.edits[-1]['parse_mode'])
        self.assertIn('<b>进度正常</b>', self.telegram.edits[-1]['text'])
        self.assertIn('<code>a &lt; b &amp; c</code>', self.telegram.edits[-1]['text'])
        self.assertIn('&lt;script&gt;是文本&lt;/script&gt;', self.telegram.edits[-1]['text'])
        self.bridge.collect_supervisor()
        self.assertEqual(1, len(self.supervisor.submissions))
        self.assertEqual(1, len(self.telegram.edits))

    def test_regular_cards_omit_settings_but_menu_retains_it(self):
        self.update(1, '请处理')
        self.bridge.poll()
        self.bridge.collect_supervisor()
        request_id = 'telegram:99:42/1'
        self.supervisor.answers[request_id] = '完成'
        self.bridge.collect_supervisor()
        for payload in self.telegram.messages + self.telegram.edits:
            buttons = [button for row in payload.get('reply_markup', {}).get('inline_keyboard', []) for button in row]
            self.assertFalse(any(button.get('callback_data') == 'settings' for button in buttons))
        self.update(2, '/help')
        self.bridge.poll()
        buttons = [button for row in self.telegram.messages[-1]['reply_markup']['inline_keyboard'] for button in row]
        self.assertTrue(any(button.get('callback_data') == 'settings' for button in buttons))

    def test_live_public_draft_and_activity_are_rendered(self):
        self.update(1, '请处理')
        self.bridge.poll()
        self.bridge.collect_supervisor()
        self.supervisor.read = lambda request, turn: {'answer': None, 'activity': '调用工具'}
        self.bridge.collect_supervisor()
        self.assertIn('调用工具', self.telegram.edits[-1]['text'])
        self.supervisor.read = lambda request, turn: {'answer': None, 'draft': '公开答复预览 <文本>'}
        self.bridge.collect_supervisor()
        self.assertIn('公开答复预览 &lt;文本&gt;', self.telegram.edits[-1]['text'])
        self.assertNotIn('settings', str(self.telegram.edits[-1].get('reply_markup')))

    def test_progress_refresh_is_deduplicated_and_available_after_answer(self):
        self.update(1, '请处理')
        self.bridge.poll()
        self.bridge.collect_supervisor()
        request_id = 'telegram:99:42/1'
        progress = ['正在查看', '已完成检查']
        self.supervisor.read = lambda request, turn: {
            'answer': self.supervisor.answers.get(request), 'progress': progress}
        self.bridge.collect_supervisor()
        self.assertEqual(1, self.telegram.edits[-1]['message_id'])
        self.assertIn('正在查看', self.telegram.edits[-1]['text'])
        self.assertIn('已完成检查', self.telegram.edits[-1]['text'])
        edit_count = len(self.telegram.edits)
        self.bridge.collect_supervisor()
        self.assertEqual(edit_count, len(self.telegram.edits))
        progress.append('准备答复')
        self.bridge.collect_supervisor()
        self.assertEqual(edit_count + 1, len(self.telegram.edits))
        self.assertIn('准备答复', self.telegram.edits[-1]['text'])
        self.supervisor.answers[request_id] = '处理完成'
        self.bridge.collect_supervisor()
        final = self.telegram.edits[-1]
        self.assertIn('处理完成', final['text'])
        buttons = [button for row in final['reply_markup']['inline_keyboard'] for button in row]
        self.assertTrue(any(button['callback_data'] == 'progress:1' for button in buttons))
        self.bridge.on_callback({'id': 'show-progress', 'from': {'id': 42}, 'message': {
            'message_id': 1, 'chat': {'id': 42, 'type': 'private'}}, 'data': 'progress:1'})
        rendered = [payload['text'] for method, payload in self.telegram.calls
                    if method in ('sendMessage', 'editMessageText')]
        self.assertIn('准备答复', rendered[-1])


@unittest.skipUnless(find_spec("connector"), "native Codex IPC connector is not installed in this fixture")
class CodexAdapterTests(unittest.TestCase):
    def setUp(self):
        self.state = {'turns': [], 'modelProvider': 'openai', 'latestThreadSettings': {
            'model': 'model-one', 'effort': 'low', 'activePermissionProfile': {'id': ':danger-full-access'},
            'approvalPolicy': 'never', 'approvalsReviewer': 'user'}}
        self.calls = []
        self.models = [{'slug': 'model-one', 'visibility': 'list',
                        'supported_reasoning_levels': [{'effort': 'low'}, {'effort': 'high'}],
                        'default_reasoning_level': 'low'}]
        self.adapter = telegram_codex.CodexMain('thread-123', owner=self.owner, catalog=lambda: self.models)

    @asynccontextmanager
    async def owner(self):
        async def call(method, params):
            self.calls.append((method, params))
            if method == 'start-turn':
                return {'result': {'turn': {'id': 'new-turn'}}}
            if method == 'update-thread-settings':
                self.state['latestThreadSettings'].update(params['threadSettings'])
                return {'applied': True}
            return {}
        yield self.state, call

    def test_idle_start_and_busy_steer_preserve_thread_and_reply_context(self):
        result = self.adapter.submit('tg-1', '查看进度', '上一条消息')
        self.assertEqual('new-turn', result['turn_id'])
        method, params = self.calls[-1]
        self.assertEqual('start-turn', method)
        request = params['turnStart']['request']
        self.assertEqual('thread-123', request['threadId'])
        self.assertTrue(request['input'][0]['text'].startswith(self.adapter.tag('tg-1') + '\n'))
        self.assertIn('上一条消息', request['input'][0]['text'])
        self.assertTrue(params['turnStart']['context']['inheritThreadSettings'])
        self.state['turns'] = [{'id': 'active-turn', 'status': 'inProgress', 'items': []}]
        result = self.adapter.submit('tg-2', '继续', None)
        self.assertEqual('active-turn', result['turn_id'])
        method, params = self.calls[-1]
        self.assertEqual('steer-turn', method)
        self.assertEqual('active-turn', params['expectedTurnId'])
        self.assertTrue(params['input'][0]['text'].startswith(self.adapter.tag('tg-2') + '\n'))

    def test_only_final_answer_for_tagged_turn_is_returned(self):
        marker = self.adapter.tag('tg-1')
        self.state['turns'] = [
            {'id': 'mine', 'status': 'inProgress', 'items': [
                {'type': 'userMessage', 'content': [{'type': 'text', 'text': marker + '\n问题'}]},
                {'type': 'agentMessage', 'phase': 'commentary', 'text': '中间消息'},
                {'type': 'agentMessage', 'phase': 'final_answer', 'text': '我的答案'}]},
            {'id': 'other', 'status': 'completed', 'items': [
                {'type': 'agentMessage', 'phase': 'final_answer', 'text': '别人的答案'}]}]
        self.assertIsNone(self.adapter.read('tg-1', 'mine')['answer'])
        self.assertIsNone(self.adapter.read('tg-1', 'other')['answer'])
        self.assertIsNone(self.adapter.read('tg-2', 'mine')['answer'])
        self.state['turns'][0]['status'] = 'completed'
        self.assertEqual('我的答案', self.adapter.read('tg-1', 'mine')['answer'])
        before = len(self.calls)
        self.assertEqual('mine', self.adapter.submit('tg-1', '问题', None)['turn_id'])
        self.assertEqual(before, len(self.calls))

    def test_multiple_messages_in_one_turn_keep_answers_separate(self):
        def message(request):
            return {'type': 'userMessage', 'content': [
                {'type': 'text', 'text': self.adapter.tag(request) + '\n问题'}]}
        def final(text):
            return {'type': 'agentMessage', 'phase': 'final_answer', 'text': text}
        items = [message('tg-1'), final('第一条答复'), message('tg-2'), final('第二条答复')]
        self.state['turns'] = [{'id': 'shared', 'status': 'completed', 'items': items}]
        self.assertEqual('第一条答复', self.adapter.read('tg-1', 'shared')['answer'])
        self.assertEqual('第二条答复', self.adapter.read('tg-2', 'shared')['answer'])
        items.pop(1)
        self.assertEqual('这条消息已并入同一轮对话，见后续消息的回复。',
                         self.adapter.read('tg-1', 'shared')['answer'])
        self.assertEqual('第二条答复', self.adapter.read('tg-2', 'shared')['answer'])

    def test_progress_is_public_commentary_between_request_and_next_message(self):
        def message(request):
            return {'type': 'userMessage', 'content': [
                {'type': 'text', 'text': self.adapter.tag(request) + '\n问题'}]}
        self.state['turns'] = [{'id': 'shared', 'status': 'inProgress', 'items': [
            message('tg-1'),
            {'type': 'agentMessage', 'phase': 'commentary', 'text': '第一条进展'},
            {'type': 'reasoning', 'text': '不可公开的推理'},
            {'type': 'commandExecution', 'output': '不可公开的工具输出'},
            {'type': 'agentMessage', 'phase': 'analysis', 'text': '不可公开的分析'},
            message('tg-2'),
            {'type': 'agentMessage', 'phase': 'commentary', 'text': '第二条进展'},
        ]}]
        self.assertEqual(['第一条进展'], self.adapter.read('tg-1', 'shared').get('progress', []))
        self.assertEqual(['第二条进展'], self.adapter.read('tg-2', 'shared').get('progress', []))
        self.assertEqual([], self.adapter.read('tg-3', 'shared').get('progress', []))

    def test_in_progress_final_draft_and_tool_activity_exclude_private_fields(self):
        marker = self.adapter.tag('tg-1')
        items = [{'type': 'userMessage', 'content': [{'type': 'text', 'text': marker + '\n问题'}]},
                 {'type': 'agentMessage', 'phase': 'analysis', 'text': '私有分析'},
                 {'type': 'agentMessage', 'phase': 'final_answer', 'text': '公开预览'}]
        self.state['turns'] = [{'id': 'mine', 'status': 'inProgress', 'items': items}]
        result = self.adapter.read('tg-1', 'mine')
        self.assertIsNone(result['answer'])
        self.assertEqual('公开预览', result['draft'])
        self.assertNotIn('私有分析', str(result))
        items.append({'type': 'commandExecution', 'status': 'inProgress',
                      'command': '私有命令', 'output': '私有输出'})
        result = self.adapter.read('tg-1', 'mine')
        self.assertIsNone(result['answer'])
        self.assertTrue(result.get('activity'))
        for private in ('私有分析', '私有命令', '私有输出'):
            self.assertNotIn(private, str(result))

    def test_settings_use_native_owner_and_catalog(self):
        settings = self.adapter.settings()
        self.assertEqual('model-one', settings['model'])
        self.assertEqual(['low', 'high'], settings['models'][0]['efforts'])
        self.assertIn('full_access', settings['permissions'])
        self.assertEqual('full_access', settings['permission'])
        self.adapter.settings({'permission': 'full_access'})
        self.assertEqual(('update-thread-settings', {'threadSettings': {
            'permissions': ':danger-full-access', 'approvalPolicy': 'never'}}), self.calls[-1])
        self.adapter.settings({'provider': 'openai', 'model': 'model-one', 'effort': 'high'})
        self.assertEqual(('update-thread-settings', {'threadSettings': {'model': 'model-one', 'effort': 'high'}}),
                         self.calls[-1])


if __name__ == '__main__':
    unittest.main()
