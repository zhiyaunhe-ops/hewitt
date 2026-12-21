"""Telegram transport for one existing Codex thread, using its local IPC owner."""
import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5



class SubmissionUnconfirmed(RuntimeError):
    """The owner may already have accepted the message."""


class CodexMain:
    def __init__(self, thread_id, owner=None, catalog=None):
        if not thread_id:
            raise ValueError('Configure the Telegram supervisor Codex thread')
        self.thread_id = thread_id
        self.home = Path.home() / '.codex'
        self.owner = owner or self._owner
        self.catalog = catalog or self._models

    def _models(self):
        return json.loads((self.home / 'models_cache.json').read_text())['models']

    @asynccontextmanager
    async def _owner(self):
        from connector.runtimes.codex.ipc.client import CodexIpcClient
        from connector.runtimes.codex.ipc.follower import ThreadFollower

        client = CodexIpcClient(self.home, client_type='yonclaw-telegram', allow_router=False)
        follower = ThreadFollower(client, discovery_timeout_ms=4000)
        follower.attach()
        await client.start()
        try:
            await client.wait_until_initialized(4)
            found = await follower.follow(self.thread_id)
            if found.status != 'following':
                raise RuntimeError('当前 Codex 线程的主进程未连接')
            thread = await follower.wait_until_state(self.thread_id, timeout=8)
            if not thread or not thread.state:
                raise RuntimeError('Codex 主进程还未提供线程状态')
            async def call(method, params):
                response = await client.request('thread-follower-' + method, {'conversationId': self.thread_id, **params},
                                                target_client_id=thread.owner_client_id, host_id='local', timeout_ms=12000)
                if not response.ok:
                    raise RuntimeError(f'Codex {method}: {response.error}')
                return response.result
            yield thread.state, call
        finally:
            await client.stop()

    @staticmethod
    def tag(request_id):
        return '[Telegram ' + str(uuid5(NAMESPACE_URL, request_id)) + ']'

    def _match(self, turns, request_id, turn_id=None):
        marker = self.tag(request_id) + '\n'
        for turn in reversed(turns):
            if turn_id and turn['id'] != turn_id:
                continue
            items = turn.get('items', [])
            for index, item in enumerate(items):
                if item.get('type') == 'userMessage' and any(
                    part.get('text', '').startswith(marker) for part in item.get('content', []) if part.get('type') == 'text'
                ):
                    return turn, items[index + 1:]
        return None, []

    def submit(self, request_id, text, reply_to):
        return asyncio.run(self._submit(request_id, text, reply_to))

    async def _submit(self, request_id, text, reply_to):
        from connector.runtimes.codex.ipc.client import IpcClientError
        from connector.runtimes.codex.ipc.timeline import thread_snapshot_from_conversation_state

        async with self.owner() as (state, call):
            turns = thread_snapshot_from_conversation_state(state)['turns']
            found, _ = self._match(turns, request_id)
            if found:
                return {'turn_id': found['id'], 'answer': None}
            content = self.tag(request_id) + '\n' + text
            if reply_to:
                content += '\n\n引用的 Telegram 消息：\n' + reply_to
            content += '\n\n[Telegram 回执偏好] 任务结束请反馈完成情况、实际验证结果及未决项。'
            inputs = [{'type': 'text', 'text': content, 'text_elements': []}]
            message_id = str(uuid5(NAMESPACE_URL, request_id))
            active = turns[-1] if turns and turns[-1].get('status') in ('inProgress', 'running', 'in_progress') else None
            try:
                if active:
                    await call('steer-turn', {'input': inputs, 'clientUserMessageId': message_id,
                                              'expectedTurnId': active['id']})
                    turn_id = active['id']
                else:
                    request = {'threadId': self.thread_id, 'input': inputs, 'clientUserMessageId': message_id}
                    response = await call('start-turn', {'turnStart': {'request': request,
                                                                        'context': {'inheritThreadSettings': True}}})
                    turn_id = response['result']['turn']['id']
            except (IpcClientError, TimeoutError, ConnectionError) as error:
                raise SubmissionUnconfirmed('请等待 Codex 确认收件') from error
            return {'turn_id': turn_id, 'answer': None}

    def read(self, request_id, turn_id=None):
        return asyncio.run(self._read(request_id, turn_id))

    async def _read(self, request_id, turn_id):
        from connector.runtimes.codex.ipc.timeline import thread_snapshot_from_conversation_state

        async with self.owner() as (state, _):
            turns = thread_snapshot_from_conversation_state(state)['turns']
            turn, items = self._match(turns, request_id, turn_id)
            if not turn:
                return {'answer': None}
            next_input = next((i for i, item in enumerate(items) if item.get('type') == 'userMessage'), len(items))
            own_items = items[:next_input]
            progress = [item['text'].strip() for item in own_items if item.get('type') == 'agentMessage'
                        and item.get('phase') == 'commentary' and (item.get('text') or '').strip()]
            answer = None
            if turn.get('status') == 'completed':
                answer = next((item['text'] for item in reversed(own_items) if item.get('type') == 'agentMessage'
                               and item.get('phase') == 'final_answer' and item.get('text')), None)
                if answer is None and next_input < len(items):
                    answer = '这条消息已并入同一轮对话，见后续消息的回复。'
                elif answer is None:
                    answer = 'Codex 本轮已结束，没有返回文字答复。'
            elif turn.get('status') in ('interrupted', 'cancelled', 'aborted', 'failed'):
                answer = 'Codex 本轮已中断。' if turn['status'] != 'failed' else 'Codex 本轮执行失败。'
            result = {'turn_id': turn['id'], 'answer': answer}
            if answer is None and next_input == len(items):
                labels = {'commandExecution': '运行命令', 'fileChange': '编辑文件',
                          'mcpToolCall': '调用工具', 'webSearch': '检索资料'}
                latest = own_items[-1] if own_items else {}
                if latest.get('type') == 'agentMessage' and latest.get('phase') == 'final_answer':
                    result['draft'] = latest.get('text') or ''
                elif latest.get('type') in labels:
                    result['activity'] = labels[latest['type']]
                    if latest.get('status') in ('completed', 'failed'):
                        result['activity'] += ' · ' + ('已结束' if latest['status'] == 'completed' else '失败')
            if progress:
                result['progress'] = progress
            return result

    def settings(self, change=None):
        return asyncio.run(self._settings(change))

    async def _settings(self, change):
        from connector.runtimes.codex.domain.catalogs import codex_permission_catalog_items
        from connector.runtimes.codex.domain.selections import PERMISSION_PROFILE_IDS

        async with self.owner() as (state, call):
            live = state['latestThreadSettings']
            provider = state['modelProvider']
            models = [{'provider': provider, 'model': m['slug'], 'efforts': [e['effort'] for e in m['supported_reasoning_levels']],
                       'default_effort': m.get('default_reasoning_level')} for m in self.catalog() if m.get('visibility') == 'list']
            presets = {p['id']: p['nativeSettings'] for p in codex_permission_catalog_items()}
            profile = (live.get('activePermissionProfile') or {}).get('id')
            permission = next((k for k, v in presets.items() if PERMISSION_PROFILE_IDS[v['sandbox']] == profile
                               and live.get('approvalPolicy') == v['approvalPolicy']
                               and ('approvalsReviewer' not in v or live.get('approvalsReviewer') == v['approvalsReviewer'])), 'custom')
            current = {'provider': provider, 'model': live['model'], 'effort': live.get('effort'),
                       'permission': permission, 'models': models, 'permissions': list(presets)}
            if change is None:
                return current
            if 'permission' in change:
                native = presets[change['permission']]
                fields = {'permissions': PERMISSION_PROFILE_IDS[native['sandbox']], 'approvalPolicy': native['approvalPolicy']}
                if 'approvalsReviewer' in native:
                    fields['approvalsReviewer'] = native['approvalsReviewer']
            else:
                model = next((m for m in models if (m['provider'], m['model']) == (change['provider'], change['model'])), None)
                if not model or ('effort' in change and live['model'] != model['model']):
                    raise ValueError('所选模型已更改')
                effort = change.get('effort', live.get('effort'))
                if effort is None or ('effort' not in change and effort not in model['efforts']):
                    effort = model['default_effort']
                if effort not in model['efforts']:
                    raise ValueError('此模型不支持所选推理强度')
                fields = {'model': model['model'], 'effort': effort}
            response = await call('update-thread-settings', {'threadSettings': fields})
            if not response.get('applied'):
                raise ValueError('Codex 未应用这组选项')
        return await self._settings(None)
