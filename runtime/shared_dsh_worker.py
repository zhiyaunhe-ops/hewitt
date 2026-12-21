"""Claim one shared file ticket and run it with the installed DSH headless profile."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import socket
import subprocess
import sys
import uuid

from shared_hub import RejectedRequest, mutate, request
from shared_tickets import MAX_FILE, SharedStore


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')


def send(base, folder, action, args):
    envelope = {'operation_id': f'{folder.name}-{action}', 'action': action, 'arguments': args}
    # Keep the exact request before transmission. Replaying this file after a lost
    # response observes the same transaction without launching a new model turn.
    save(folder / (action + '.request.json'), envelope)
    result = mutate(base, envelope['operation_id'], action, args)
    save(folder / (action + '.receipt.json'), result)
    return result


def read_events(path):
    final, session, terminal = {}, None, None
    started, ended = set(), {}
    complete = True
    last = None
    for line in path.read_text(encoding='utf-8', errors='replace').splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind, phase = event.get('type'), event.get('phase')
        if kind == 'session':
            session = event.get('sessionId') or session
        elif kind == 'final':
            final = event
        elif kind == 'status' and phase == 'turn_end':
            terminal = event.get('reason')
        elif kind == 'status' and phase in ('step_start', 'step_end'):
            key = (event.get('turn'), event.get('step'))
            if None in key:
                complete = False
            if phase == 'step_start':
                if key in started:
                    complete = False
                started.add(key)
            else:
                native = event.get('usage') or {}
                if key in ended or not native:
                    complete = False
                ended[key] = native
                if native:
                    last = native
    final = {**final, 'sessionId': final.get('sessionId') or session,
             'reason': (final.get('reason') or terminal) if final else None}
    if not last:
        return final, None
    partial = {'source': 'dsh-headless', 'aggregation': 'last_observed_step'}
    for source, target in [('inputTokens','input_tokens'), ('outputTokens','output_tokens')]:
        if type(last.get(source)) is int:
            partial[target] = last[source]
    if not complete or not started or started != set(ended) or not final.get('reason'):
        return final, partial
    totals = {'source': 'dsh-headless', 'aggregation': 'per_attempt', 'input_tokens_semantics': 'includes_cache',
              'input_tokens': 0, 'output_tokens': 0, 'total_tokens': 0}
    for step in ended.values():
        inp, out, total = (step.get(k) for k in ('inputTokens','outputTokens','totalTokens'))
        cache = [step.get(k, 0) for k in ('cacheReadTokens','cacheWriteTokens')]
        if any(type(n) is not int or n < 0 for n in (inp, out, total, *cache)):
            return final, partial
        if total not in (inp + out, inp + out + sum(cache)):
            return final, partial
        totals['input_tokens'] += total - out
        totals['output_tokens'] += out
        totals['total_tokens'] += total
    return final, totals


def run(args):
    host = args.host_id
    task_id = args.task
    if not task_id:
        tickets = json.loads(request(args.url, '/api/tickets'))
        task_id = next((t['task_id'] for t in reversed(tickets)
                        if t['state'] == 'pending' and t['required_host'] == host), None)
        if not task_id:
            return {'claimed': False}
    folder = (args.work_dir / str(uuid.uuid4())).resolve()
    folder.mkdir(parents=True)
    claim = send(args.url, folder, 'claim', {'task_id': task_id, 'host_id': host, 'worker': host + '/dsh',
                                             'harness': 'dsh-headless', 'lease_seconds': args.timeout + 120})
    if not claim:
        return {'claimed': False}
    ownership = {'item_id': claim['item_id'], 'claim_token': claim['claim_token']}
    work = folder / 'work'
    work.mkdir()
    path = work / claim['filename']
    send(args.url, folder, 'checkpoint', {**ownership, 'sequence': claim['sequence'] + 1,
         'checkpoint': {'progress': 'DSH started', 'host_id': host, 'attempt_id': claim['attempt_id']},
         'lease_seconds': args.timeout + 120})
    prompt = (f"Deliver the requested file {path.name} in the current working directory. "
              "For a text or JSON file you may instead return exactly one JSON object with a "
              "content_utf8 string containing the complete file. No Markdown fences. "
              "If writing the actual file, briefly confirm once it exists.\n\n" + claim['goal'])
    stdout = folder / 'dsh.ndjson'
    session, usage = None, None
    try:
        with stdout.open('wb') as out, (folder / 'dsh.stderr').open('wb') as err:
            proc = subprocess.run([args.dsh, '--profile', args.profile, '--json', '-'], cwd=work,
                                  input=prompt.encode(), stdout=out, stderr=err, timeout=args.timeout)
        final, usage = read_events(stdout)
        session = final.get('sessionId')
        if proc.returncode or (final.get('reason') or {}).get('kind') != 'completed' or not session:
            raise ValueError(f'DSH exited {proc.returncode}; see {stdout} and dsh.stderr')
        if not path.exists():
            body = json.loads(final['text'])['content_utf8']
            if not isinstance(body, str):
                raise ValueError('DSH did not produce file content')
            path.write_bytes(body.encode())
        if path.stat().st_size > MAX_FILE:
            raise ValueError('File exceeds the 8 MiB shared ticket limit')
        content = base64.b64encode(path.read_bytes()).decode()
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        if stdout.exists() and usage is None:
            partial, usage = read_events(stdout)
            session = session or partial.get('sessionId')
        send(args.url, folder, 'uncertain', {**ownership, 'note': str(error), 'session_id': session, 'usage': usage})
        raise
    try:
        result = send(args.url, folder, 'deliver', {**ownership, 'session_id': session,
                                                     'usage': usage, 'content_b64': content})
    except RejectedRequest as error:
        send(args.url, folder, 'uncertain', {**ownership, 'note': str(error), 'session_id': session, 'usage': usage})
        raise
    return {**result, 'task_id': task_id, 'attempt_id': claim['attempt_id'], 'session_id': session,
            'host_id': host, 'run_directory': str(folder)}


def reconcile(db, folder):
    """Operator on the hub reads the original, finished DSH attempt and validates its actual file."""
    folder = folder.resolve()
    claim = json.loads((folder / 'claim.receipt.json').read_text(encoding='utf-8'))
    log = folder / 'dsh.ndjson'
    terminal, usage = read_events(log)
    session = terminal.get('sessionId')
    work = folder / 'work'
    if not session or (terminal.get('reason') or {}).get('kind') != 'completed':
        raise ValueError('The saved DSH session has no observed completed turn')
    # Require the native session record to identify this exact run directory.
    identity = (json.loads(line) for line in log.read_text(encoding='utf-8').splitlines() if line.startswith('{'))
    if not any(e.get('type') == 'session' and e.get('sessionId') == session and e.get('cwd')
               and Path(e['cwd']).resolve() == work for e in identity):
        raise ValueError('Native session and working directory do not match the saved claim')
    store = SharedStore(db)
    item_id = claim['item_id']
    with store.tx() as con:
        store.recover_locked(con)
        ticket = store._ticket(con, claim['task_id'])
        item = store.row(con, 'items', item_id)
        attempt = store.row(con, 'attempts', claim['attempt_id'])
        if (ticket['item_id'] != item_id or attempt['item_id'] != item_id
                or attempt['generation'] != item['attempt'] or attempt['provider'] != 'dsh-headless'
                or attempt['claim_token'] != claim['claim_token'] or ticket['filename'] != claim['filename']):
            raise ValueError('Original attempt and current shared ticket must match')
        data = (work / ticket['filename']).read_bytes()
        if item['state'] == 'completed' and attempt['provider_session_id'] == session:
            if hashlib.sha256(data).hexdigest() == ticket['sha256']:
                return {'state': 'completed', 'sha256': ticket['sha256']}
        if item['state'] != 'needs_verification' or attempt['status'] != 'unknown':
            raise ValueError('Only an uncertain original attempt can be reconciled')
        path, digest = store.stage_file(item_id, data)
        store.resolve(item_id, 'verified', f'Read original completed DSH session {session} and file {path.name}')
        provenance = {'session_id': session, 'original_status': attempt['status'],
                      'native_log_sha256': hashlib.sha256(log.read_bytes()).hexdigest(), 'sha256': digest}
        detail = {**json.loads(attempt['detail']), 'recovery': provenance}
        con.execute('UPDATE attempts SET status=?,provider_session_id=?,detail=?,usage=? WHERE id=?',
                    ('done', session, json.dumps(detail), json.dumps(usage or {}), attempt['id']))
        con.execute('UPDATE shared_tickets SET sha256=?,size=? WHERE item_id=?', (digest, len(data), item_id))
        store.event(con, claim['task_id'], item_id, 'provider_evidence_recovered', provenance)
        return {'state': 'completed', 'sha256': digest, 'attempt_id': attempt['id'], 'session_id': session}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url')
    parser.add_argument('--work-dir', type=Path)
    parser.add_argument('--reconcile', type=Path, help='On the hub, read an uncertain run directory without a model turn')
    parser.add_argument('--db', type=Path, help='Dedicated hub database for --reconcile')
    parser.add_argument('--task', help='By default claim the oldest pending ticket assigned to this host')
    parser.add_argument('--host-id', default=socket.gethostname())
    parser.add_argument('--profile', default='headless')
    parser.add_argument('--dsh', default='dsh')
    parser.add_argument('--timeout', type=int, default=240)
    options = parser.parse_args()
    if options.reconcile and not options.db:
        parser.error('--reconcile requires --db')
    if not options.reconcile and not (options.url and options.work_dir):
        parser.error('Running a ticket requires --url and --work-dir')
    if not 1 <= options.timeout <= 86280:
        parser.error('timeout must allow a positive turn and a valid lease')
    try:
        result = reconcile(options.db, options.reconcile) if options.reconcile else run(options)
        print(json.dumps(result, ensure_ascii=False))
    except Exception as error:
        sys.exit(str(error))
