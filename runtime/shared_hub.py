"""Serve or call the shared-ticket pilot, without starting a model on the hub."""
import argparse
import base64
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

from providers import ProviderError
from runtime import TaskError
from shared_tickets import MAX_FILE, SharedStore


class RejectedRequest(TaskError):
    """The hub returned a definitive validation error for a mutation."""


def request(base, path, payload=None):
    body = json.dumps(payload).encode() if payload is not None else None
    req = Request(base.rstrip('/') + path, data=body, headers={'Content-Type': 'application/json'})
    try:
        with urlopen(req, timeout=60) as response:
            return response.read()
    except HTTPError as error:
        message = f'Hub HTTP {error.code}: {error.read().decode(errors="replace")}'
        if error.code in (400, 413):
            raise RejectedRequest(message) from error
        raise TaskError(message) from error


def mutate(base, operation_id, action, arguments):
    return json.loads(request(base, '/api/call', {
        'operation_id': operation_id, 'action': action, 'arguments': arguments}))


def page(title, body):
    return (f'<!doctype html><html lang="en"><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1"><title>{escape(title)}</title>'
            '<style>body{font:16px/1.6 system-ui,sans-serif;max-width:52rem;margin:6vh auto;padding:0 1.5rem}'
            'a{color:#174c8a}code,pre{white-space:pre-wrap;overflow-wrap:anywhere}dt{font-weight:600}dd{margin:0 0 .8rem}'
            'li{margin:.7rem 0}</style>'
            f'<main><h1>{escape(title)}</h1>{body}</main></html>').encode()


def handler(store):
    class Handler(BaseHTTPRequestHandler):
        def send_data(self, data, mime, status=200, filename=None):
            self.send_response(status)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(data)))
            if filename:
                self.send_header('Content-Disposition', "attachment; filename*=UTF-8''" + quote(filename))
            self.end_headers()
            self.wfile.write(data)

        def send_json(self, value, status=200):
            self.send_data(json.dumps(value, ensure_ascii=False, allow_nan=False).encode(),
                           'application/json; charset=utf-8', status)

        def do_POST(self):
            if urlsplit(self.path).path != '/api/call':
                return self.send_json({'error': 'Unknown endpoint'}, 404)
            try:
                length = int(self.headers.get('Content-Length', 0))
                if not 0 < length <= MAX_FILE * 4 // 3 + 65536:
                    return self.send_json({'error': 'Invalid request size'}, 413)
                body = json.loads(self.rfile.read(length))
                self.send_json(store.mutate(body['operation_id'], body['action'], body['arguments']))
            except (TypeError, ValueError, KeyError, ProviderError) as error:
                self.send_json({'error': str(error)}, 400)

        def do_GET(self):
            path = urlsplit(self.path).path.strip('/')
            try:
                if not path:
                    rows = ''.join(f'<li><a href="/tickets/{r["task_id"]}">{escape(r["title"])}</a>'
                                   f' · {escape(r["state"])}</li>' for r in store.tickets())
                    return self.send_data(page('Shared tickets', f'<ul>{rows}</ul>'), 'text/html; charset=utf-8')
                if path == 'api/tickets':
                    return self.send_json(store.tickets())
                parts = path.split('/')
                if len(parts) not in (2, 3) or parts[0] != 'tickets':
                    return self.send_json({'error': 'Unknown endpoint'}, 404)
                task_id = parts[1]
                route = parts[2] if len(parts) == 3 else ''
                if route == 'artifact':
                    name, content = store.artifact(task_id)
                    return self.send_data(content, 'application/octet-stream', filename=name)
                if route == 'eval':
                    return self.send_json(store.evaluation(task_id))
                view = store.view(task_id)
                if route == 'json':
                    return self.send_json(view)
                if route:
                    return self.send_json({'error': 'Unknown endpoint'}, 404)
                artifact = view['artifact']
                delivery = (f'<a href="{artifact["url"]}">{escape(artifact["name"])}</a>'
                            if artifact else 'Awaiting delivery')
                metrics = store.evaluation(task_id).get('item') or {}
                attempts = view['attempts']
                latest = attempts[0] if attempts else {}
                usage = latest.get('usage', {})
                fields = {'State': view['state'], 'Created on': view['creator'],
                          'Executed on': latest.get('host_id'), 'Harness': latest.get('provider'),
                          'Accepted': metrics.get('accepted'), 'Attempt duration (s)': latest.get('duration'),
                          'Reported input tokens': usage.get('input_tokens'), 'Reported output tokens': usage.get('output_tokens')}
                details = ''.join(f'<dt>{key}</dt><dd>{escape(str(value)) if value is not None else "—"}</dd>'
                                  for key, value in fields.items())
                body = (f'<p>{escape(view["goal"])}</p><dl>{details}<dt>Delivery</dt><dd>{delivery}</dd></dl>'
                        f'<p><a href="{view["eval_url"]}">Eval details (JSON)</a> · '
                        f'<a href="/tickets/{task_id}/json">Ticket (JSON)</a></p>')
                self.send_data(page(view['title'], body), 'text/html; charset=utf-8')
            except (TaskError, OSError, ValueError) as error:
                self.send_json({'error': str(error)}, 404)

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    serve = commands.add_parser('serve')
    serve.add_argument('--db', required=True)
    serve.add_argument('--host', default='127.0.0.1', choices=['127.0.0.1'],
                       help='Loopback only; use a separately authorized SSH forward for the pilot')
    serve.add_argument('--port', type=int, default=9342)
    call = commands.add_parser('call', help='Send a mutation. Read arguments from a JSON file or stdin.')
    call.add_argument('--url', required=True)
    call.add_argument('--operation-id', required=True)
    call.add_argument('--input', type=Path)
    call.add_argument('--file', type=Path, help='Upload this file with the deliver action')
    call.add_argument('action', choices=['create','claim','checkpoint','deliver','uncertain'])
    read = commands.add_parser('read', help='List tickets or read a ticket, its Eval or its file')
    read.add_argument('--url', required=True)
    read.add_argument('--task')
    read.add_argument('--eval', action='store_true')
    read.add_argument('--download', type=Path)
    args = parser.parse_args()
    if args.command == 'serve':
        store = SharedStore(args.db)
        with ThreadingHTTPServer((args.host, args.port), handler(store)) as server:
            server.serve_forever()
    elif args.command == 'call':
        payload = json.loads(args.input.read_text(encoding='utf-8-sig') if args.input else sys.stdin.read())
        if args.file:
            if args.action != 'deliver':
                parser.error('--file requires deliver')
            payload['content_b64'] = base64.b64encode(args.file.read_bytes()).decode()
        print(json.dumps(mutate(args.url, args.operation_id, args.action, payload), ensure_ascii=False))
    else:
        if (args.download or args.eval) and not args.task:
            parser.error('Specify --task')
        path = f'/tickets/{quote(args.task, safe="")}' if args.task else None
        if args.download:
            args.download.write_bytes(request(args.url, path + '/artifact'))
        else:
            print(request(args.url, path + ('/eval' if args.eval else '/json') if path else '/api/tickets').decode())


if __name__ == '__main__':
    main()
