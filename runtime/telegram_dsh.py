"""Send a private Telegram message to the existing DSH orchestrator and collect its reply."""
import json
from urllib.parse import quote
from urllib.request import Request, urlopen


class DshMain:
    def __init__(self, base='http://127.0.0.1:3082/orchestrator/api'):
        self.base = base

    def _request(self, path, payload=None, method=None):
        url = self.base + path
        body = None if payload is None else json.dumps(payload).encode()
        request = Request(url, data=body, method=method, headers={'x-orchestrator-request': '1', 'Content-Type': 'application/json'})
        with urlopen(request, timeout=5) as reply:
            return json.load(reply)

    def submit(self, request_id, text, reply_to):
        payload = {'text': text}
        if reply_to:
            payload['replyTo'] = reply_to
        return self._request('/telegram/messages/' + quote(request_id, safe=''), payload)

    def read(self, request_id):
        return self._request('/telegram/messages/' + quote(request_id, safe=''))

    def settings(self, change=None):
        return self._request('/telegram/settings', change, 'GET' if change is None else 'PUT')
