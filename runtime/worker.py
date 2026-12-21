"""Dispatch ready items to any harness command that speaks the JSON adapter contract."""
import argparse
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

from app import DEFAULT_DB
from ledger_writer_fence import require_standalone_dispatch
from runtime import Store, TaskError


def execute(store, task_id, command, worker='command-worker', timeout=1800):
    require_standalone_dispatch(store.db)
    item = store.claim(task_id, worker)
    if item is None:
        return None
    token, item_id = item['claim_token'], item['id']
    task = store.get_task(task_id)
    context = {'protocol': 'yonclaw-task/1', 'task': {'id': task['id'], 'title': task['title'], 'goal': task['goal']},
               'item': item, 'database': store.db,
               'instructions': 'Resume from checkpoint; observe business results. Output one JSON object containing checkpoint and evidence (manual), or checkpoint, bridge_url and memory_run_id (browser). Use MCP/CLI to save intermediate checkpoints. Never infer business success from command exit.'}
    process = None
    stop = threading.Event()
    heartbeat_error = []

    def heartbeat():
        while not stop.wait(30):
            try:
                store.heartbeat(item_id, token)
            except Exception as error:
                heartbeat_error.append(str(error))
                if process and process.poll() is None:
                    process.terminate()
                return

    beat = None
    try:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, encoding='utf-8', creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        beat = threading.Thread(target=heartbeat, daemon=True)
        beat.start()
        stdout, stderr = process.communicate(json.dumps(context, ensure_ascii=False), timeout=timeout)
        stop.set()
        beat.join()
        if heartbeat_error:
            raise TaskError('Lost task lease: ' + heartbeat_error[0])
        if process.returncode:
            raise TaskError(f'Harness exited {process.returncode}: {stderr[-2000:]}')
        result = json.loads(stdout)
        if not isinstance(result, dict):
            raise TaskError('Harness output must be one JSON object')
        # The harness may already have checkpointed through MCP while running.
        snapshot = store.get_task(task_id)
        current = next(i for i in snapshot['items'] + snapshot['historical_items'] if i['id'] == item_id)
        checkpoint = result.get('checkpoint', current['checkpoint'])
        if not isinstance(checkpoint, dict):
            raise TaskError('Harness checkpoint must be an object')
        if item['kind'] == 'browser':
            checkpoint = {**checkpoint, 'memory_run_id': result['memory_run_id'], 'bridge_url': result['bridge_url']}
        store.checkpoint(item_id, token, checkpoint)
        if item['kind'] == 'browser':
            return store.import_run(item_id, token, result['bridge_url'], result['memory_run_id'])
        return store.complete(item_id, token, result['evidence'])
    except BaseException as error:
        if process and process.poll() is None:
            process.kill()
            process.communicate()
        stop.set()
        if beat:
            beat.join()
        try:
            store.abandon(item_id, token, str(error) or type(error).__name__)
        except TaskError:
            store.recover()
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default=DEFAULT_DB)
    parser.add_argument('--task', required=True)
    parser.add_argument('--command-file', required=True, help='UTF-8 JSON argv array for the harness adapter')
    parser.add_argument('--worker', default='command-worker')
    parser.add_argument('--timeout', type=float, default=1800)
    parser.add_argument('--poll', type=float, default=5)
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    if args.timeout <= 0 or args.poll <= 0:
        parser.error('timeout and poll must be positive')
    try:
        store = Store(args.db)
        require_standalone_dispatch(store.db)
        command = json.loads(Path(args.command_file).read_text(encoding='utf-8-sig'))
        if not isinstance(command, list) or not command or any(not isinstance(v, str) or not v for v in command):
            parser.error('command file must contain a nonempty JSON array of command arguments')
        while True:
            result = execute(store, args.task, command, args.worker, args.timeout)
            if result:
                print(json.dumps({'completed': result['id']}, ensure_ascii=False), flush=True)
            task = store.get_task(args.task)
            if args.once or task['state'] == 'completed':
                return 0
            if result is None:
                time.sleep(args.poll)
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
