"""Single-repository GitHub polling and receipt-aware comment delivery."""
import hashlib
import json
import os
import re
import subprocess
from datetime import datetime, timezone, timedelta
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler


class NetworkError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise NetworkError('API redirected; update the configured endpoint before retrying')


class JsonAPI:
    def __init__(self, base_url, token=None, timeout=20, label='API'):
        parsed = urlparse(base_url)
        if parsed.username or parsed.password or parsed.query or parsed.fragment or not parsed.netloc:
            raise ValueError('API base URL must contain only scheme, host and optional path')
        if parsed.scheme != 'https' and not (parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1', 'localhost', '::1')):
            raise ValueError('API requires HTTPS (loopback HTTP is allowed for local tests)')
        if type(timeout) not in (int, float) or not 0 < timeout <= 120:
            raise ValueError('API timeout must be between 0 and 120 seconds')
        self.base_url, self.token, self.timeout, self.label = base_url.rstrip('/'), token, timeout, label
        self.opener = build_opener(ProxyHandler({}), NoRedirect()) if parsed.hostname in ('127.0.0.1', 'localhost', '::1') else build_opener(NoRedirect())

    def request(self, path, method='GET', payload=None, headers=None):
        if not path.startswith('/') or path.startswith('//'):
            raise ValueError('API path must be relative to the configured endpoint')
        request_headers = {'Accept': 'application/json', 'User-Agent': 'yonclaw-toolkit', **(headers or {})}
        if self.token:
            request_headers['Authorization'] = 'Bearer ' + self.token
        data = None if payload is None else json.dumps(payload, allow_nan=False).encode('utf-8')
        if data is not None:
            request_headers['Content-Type'] = 'application/json'
        request = Request(self.base_url + path, data=data, method=method, headers=request_headers)
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                raw = response.read(8 * 1024 * 1024 + 1)
                if len(raw) > 8 * 1024 * 1024:
                    raise NetworkError(self.label + ' response exceeded 8 MiB; cursor retained')
                return json.loads(raw)
        except HTTPError as error:
            status = error.code
            error.close()
            # Never put response bodies, auth headers or credential-bearing URLs in durable logs.
            raise NetworkError(f'{self.label} HTTP {status}') from None
        except (URLError, TimeoutError, OSError):
            raise NetworkError(self.label + ' transport failed; outcome may be unknown') from None
        except (UnicodeError, ValueError):
            raise NetworkError(self.label + ' returned invalid JSON') from None


def iso_now(offset=0):
    return (datetime.now(timezone.utc) + timedelta(seconds=offset)).isoformat(timespec='seconds').replace('+00:00', 'Z')


def github_token(config):
    provider = config.get('credential_provider', 'env')
    if provider == 'env':
        return os.environ.get(config.get('token_env', 'GITHUB_TOKEN'))
    if provider != 'gh':
        raise ValueError('credential_provider must be env or gh')
    if config.get('api_url', 'https://api.github.com').rstrip('/') != 'https://api.github.com':
        raise ValueError('gh credentials may only be used with the official GitHub API endpoint')
    try:
        result = subprocess.run(['gh', 'auth', 'token', '--hostname', 'github.com'],
                                capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        raise NetworkError('Could not read GitHub CLI credentials; run gh auth login') from None
    if result.returncode or not result.stdout.strip():
        raise NetworkError('GitHub CLI is not authenticated; run gh auth login')
    # Capture in memory only. Never copy this value into config, logs or subprocess argv.
    return result.stdout.strip()


class GitHubSource:
    def __init__(self, config, api=None):
        self.repository = config.get('repository', '')
        if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', self.repository):
            raise ValueError('GitHub repository must be owner/name')
        self.source = 'github:' + self.repository
        self.agent_login = config.get('agent_login', '')
        if not re.fullmatch(r'[A-Za-z0-9_\[\]-]+', self.agent_login):
            raise ValueError('agent_login must identify the account used for replies')
        self.allow_self_requests = config.get('allow_self_requests', False)
        if type(self.allow_self_requests) is not bool:
            raise ValueError('allow_self_requests must be boolean')
        self.command = config.get('command', '/yonclaw')
        if not isinstance(self.command, str) or not self.command.strip():
            raise ValueError('GitHub command must be nonempty text')
        self.max_pages = config.get('max_pages', 20)
        if type(self.max_pages) is not int or not 1 <= self.max_pages <= 100:
            raise ValueError('max_pages must be an integer from 1 to 100')
        self.start_at = config.get('start_at')
        if self.start_at:
            parsed = datetime.fromisoformat(self.start_at.replace('Z', '+00:00'))
            if parsed.tzinfo is None:
                raise ValueError('start_at requires a timezone')
            self.start_at = parsed.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
        self.api = api or JsonAPI(config.get('api_url', 'https://api.github.com'), github_token(config),
                                 config.get('timeout', 20), 'GitHub')
        self.prefix = '/repos/' + self.repository
        self.identity_checked = False

    def pages(self, path, params=None):
        for page in range(1, self.max_pages + 1):
            rows = self.api.request(path + '?' + urlencode({**(params or {}), 'per_page': 100, 'page': page}),
                                    headers={'X-GitHub-Api-Version': '2022-11-28', 'Accept': 'application/vnd.github+json'})
            if not isinstance(rows, list):
                raise NetworkError('GitHub list response must be an array')
            yield from rows
            if len(rows) < 100:
                return
        raise NetworkError('GitHub pagination limit reached; cursor retained')

    def _event(self, record, comment):
        if not isinstance(record, dict):
            raise NetworkError('Malformed GitHub record; cursor retained')
        user = record.get('user') or {}
        actor, kind = user.get('login'), user.get('type')
        body = record.get('body') or ''
        if not isinstance(actor, str) or not isinstance(body, str) or type(record.get('id')) is not int:
            raise NetworkError('GitHub record is missing trusted actor/id/body metadata')
        # Dedicated bots ignore all their own messages. Shared user identities may
        # issue requests, but our marked replies must never wake the agent again.
        if actor.casefold() == self.agent_login.casefold():
            if not self.allow_self_requests or re.search(r'<!-- yonclaw-reply:[^<>\r\n]+ -->\s*\Z', body):
                return None
        if comment:
            path = urlparse(record.get('issue_url', '')).path
            match = re.fullmatch(re.escape(self.prefix) + r'/issues/([1-9][0-9]*)', path)
            if not match:
                raise NetworkError('Comment does not belong to the configured repository')
            number = int(match[1])
        else:
            number = record.get('number')
            if type(number) is not int or number < 1:
                raise NetworkError('GitHub issue number is invalid')
        addressed = bool(re.search(r'(?im)^\s*' + re.escape(self.command) + r'(?=\s|$)', body) or
                         re.search(r'(?i)(?<![\w@])@' + re.escape(self.agent_login) + r'(?![\w-])', body))
        text = body if comment else str(record.get('title', '')) + '\n\n' + body
        # Label/state updates must not turn unchanged request text into another request.
        digest = hashlib.sha256(json.dumps([actor, kind, number, text], ensure_ascii=False).encode()).hexdigest()
        return {'source': self.source, 'event_key': ('comment:' if comment else 'issue:') + str(record['id']) + ':' + digest,
                'thread': 'issues/' + str(number), 'actor': actor, 'body': text, 'addressed': addressed,
                'bot': kind == 'Bot' or actor.endswith('[bot]')}

    def poll(self, store):
        # First start observes new events only, unless the operator explicitly supplies start_at.
        since = store.source_cursor(self.source, self.start_at or iso_now())
        cutoff = iso_now(-2)  # overlap inclusive timestamps and eventual consistency; dedup is durable
        count = 0
        for path, params, comment in (
                (self.prefix + '/issues', {'state': 'all', 'sort': 'updated', 'direction': 'asc', 'since': since}, False),
                (self.prefix + '/issues/comments', {'sort': 'updated', 'direction': 'asc', 'since': since}, True)):
            for record in self.pages(path, params):
                event = self._event(record, comment)
                if event:
                    count += not store.ingest_trigger(**event)['duplicate']
        # Both paginated streams must finish before advancing. Failed polls replay safely.
        store.advance_source(self.source, since, max(since, cutoff))
        return {'ingested': count}

    def send(self, reply):
        if not self.api.token:
            raise NetworkError('Reply delivery requires configured GitHub credentials')
        if reply['source'] != self.source or not re.fullmatch(r'issues/[1-9][0-9]*', reply['thread']):
            raise ValueError('Reply is outside the configured repository or issue channel')
        if not self.identity_checked:
            identity = self.api.request('/user')
            if not isinstance(identity, dict) or str(identity.get('login', '')).casefold() != self.agent_login.casefold():
                raise NetworkError('GitHub token identity differs from agent_login; no reply sent')
            self.identity_checked = True
        path = self.prefix + '/' + reply['thread'] + '/comments'
        marker = '<!-- yonclaw-reply:' + reply['id'] + ' -->'
        for comment in self.pages(path):
            if ((comment.get('user') or {}).get('login', '').casefold() == self.agent_login.casefold()
                    and marker in (comment.get('body') or '')):
                return comment['id']
        result = self.api.request(path, 'POST', {'body': reply['body']},
                                  headers={'X-GitHub-Api-Version': '2022-11-28'})
        if not isinstance(result, dict) or type(result.get('id')) is not int:
            raise NetworkError('GitHub did not return a comment receipt; reconcile before retrying')
        return result['id']


def deliver_once(store, source):
    lease = source.api.timeout * (source.max_pages + 2) + 60
    reply = store.claim_reply(source.source, lease_seconds=lease)
    if reply is None:
        return None
    try:
        remote_id = source.send(reply)
        store.finish_reply(reply['id'], reply['token'], remote_id=remote_id)
        return {'reply_id': reply['id'], 'status': 'sent', 'remote_id': remote_id}
    except Exception as error:
        store.finish_reply(reply['id'], reply['token'], error=error)
        return {'reply_id': reply['id'], 'status': 'pending', 'error': str(error)}
