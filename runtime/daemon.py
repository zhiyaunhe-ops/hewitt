"""Dispatch persistent ready work; idle ticks never call a model."""
import argparse
import json
import sqlite3
import sys
import time

from app import DEFAULT_DB
from ledger_writer_fence import WriterFenceError, require_standalone_dispatch
from providers import load_provider, failure_return_review
from attempt_evidence import redact_value
from runtime import Store, TaskError


def run_once(store, provider, worker='scheduler', timeout=1800):
    require_standalone_dispatch(store.db)
    store.recover_pending()
    item = store.claim_any(worker)
    if item is None:
        return None
    return run_claimed(store, provider, item, timeout=timeout)


def run_claimed(store, provider, item, *, timeout=1800, before_provider=None, after_event=None,
                adjust_context=None, verify_transport=None):
    """Execute an already-owned original using the canonical typed result path."""
    item_id, token = item['id'], item['claim_token']
    request_id = None
    try:
        context = store.resume_packet(item_id, token)
        attempt = store.attempt_start(item_id, token, provider.name)
    except (TaskError, sqlite3.IntegrityError) as error:
        try:
            # Capacity / pre-attempt errors should not dump to permanent blocked when retryable;
            # release back to pending with a short wait on capacity contention, else defer cleanly.
            if isinstance(error, sqlite3.IntegrityError):
                result = store.defer(item_id, token, item['checkpoint'], str(error), wake_at=time.time() + 15)
            else:
                result = store.defer(item_id, token, item['checkpoint'], str(error), blocked=True)
        except TaskError:
            store.recover()
            snapshot = store.get_task(item['task_id'])
            result = next(i for i in snapshot['items'] + snapshot['historical_items'] if i['id'] == item_id)
        return {'item_id': item_id, 'state': result['state'], 'note': str(error), 'provider_called': False}
    request_id = attempt['id']

    def tick():
        store.heartbeat(item_id, token)

    def observed(event):
        # Retain host evidence independently of ordinary attempt telemetry.
        if after_event is not None:
            after_event(request_id, event)
        store.attempt_event(request_id, event)

    policy = context['budget'] or {}
    remaining = (policy['max_seconds'] - policy.get('used_seconds', 0)
                 if policy.get('max_seconds') else timeout)
    try:
        if adjust_context is not None:
            adjust_context(context)
        if before_provider is not None:
            before_provider(request_id)
        result = provider.run(context, request_id, timeout=min(timeout, remaining), on_tick=tick, on_event=observed)
        if verify_transport is not None:
            verify_transport(request_id)
        if not isinstance(result, dict) or result.get('decision') not in ('continue', 'wait', 'blocked', 'investigating', 'done'):
            raise TaskError('Provider must return a structured continue/wait/blocked/investigating/done decision')
        decision = result['decision']
        checkpoint = result.get('checkpoint', item['checkpoint'])
        if not isinstance(checkpoint, dict):
            raise TaskError('Provider checkpoint must be an object')
        note = result.get('note') or f'Provider decision: {decision}'
        failure_receipt, receipt_issue = failure_return_review(decision, result.get('failure_receipt'))
        receipt_issue = result.get('receipt_issue') or receipt_issue
        if receipt_issue:
            # Preserve actual partial results on the original. Incomplete
            # classification is neither business failure nor permission to retry.
            review = redact_value({
                'request_id': request_id, 'reported_decision': decision,
                'note': note, 'receipt_issue': receipt_issue,
                'reported_failure_receipt': result.get('reported_failure_receipt', result.get('failure_receipt')),
                'reported_evidence': result.get('evidence'),
                'next_action': 'Inspect the retained observations and actual external effects before continuing.',
            })
            store.checkpoint(item_id, token, {**item['checkpoint'], **checkpoint,
                                            'provider_return_review': review})
            applied = store.abandon(item_id, token, 'Incomplete provider failure classification; verify the original effects.')
            store.attempt_finish(request_id, 'unknown', {'note': note,
                'receipt_issue': receipt_issue, 'provider_session_id': result.get('provider_session_id')},
                result.get('usage'))
            return {'request_id': request_id, 'item_id': item_id, 'decision': decision,
                    'state': applied['state'], 'provider_called': True, 'receipt_issue': receipt_issue}
        if decision == 'done':
            if item['kind'] == 'browser':
                run_id = result['memory_run_id']
                checkpoint = {**checkpoint, 'memory_run_id': run_id, 'bridge_url': result['bridge_url']}
                store.checkpoint(item_id, token, checkpoint)
                applied = store.import_run(item_id, token, result['bridge_url'], run_id)
            else:
                store.checkpoint(item_id, token, checkpoint)
                applied = store.complete(item_id, token, result['evidence'])
        else:
            wake_at, wait_for = result.get('wake_at'), result.get('wait_for')
            if decision == 'wait' and wake_at is None and not wait_for:
                raise TaskError('wait needs a wake_at or wait_for condition')
            if decision in ('continue', 'investigating'):
                wake_at, wait_for = None, None
            applied = store.defer(item_id, token, checkpoint, note, wake_at=wake_at,
                                  wait_for=wait_for, blocked=decision == 'blocked',
                                  investigating=decision == 'investigating',
                                  failure_receipt=failure_receipt)
            if decision != 'investigating' and applied['state'] == 'investigating' and failure_receipt is not None:
                decision = 'investigating'
                note = 'Entered investigating (待调查) for Harness-triggered reflection'
        detail = {'note': note, 'provider_session_id': result.get('provider_session_id')}
        if failure_receipt is not None:
            detail['failure_level'] = failure_receipt['failure_level']
            detail['failure_category'] = failure_receipt['category']
            detail['failure_continuable'] = failure_receipt['continuable']
        store.attempt_finish(request_id, decision, detail, result.get('usage'))
        return {'request_id': request_id, 'item_id': item_id, 'decision': decision,
                'state': applied['state'], 'provider_called': True}
    except BaseException as error:
        # A process/transport failure does not say whether external work happened.
        try:
            store.abandon(item_id, token, str(error) or type(error).__name__)
        except TaskError:
            store.recover()
        detail = {'error': str(error)}
        for key in ('provider_session_id', 'artifact_dir'):
            if getattr(error, key, None) is not None:
                detail[key] = getattr(error, key)
        if request_id is not None:
            store.attempt_finish(request_id, 'unknown', detail)
        if isinstance(error, (KeyboardInterrupt, SystemExit)):
            raise
        return {'request_id': request_id, 'item_id': item_id, 'state': 'needs_verification',
                'error': str(error), 'provider_called': request_id is not None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default=DEFAULT_DB)
    parser.add_argument('--provider', required=True, help='UTF-8 provider configuration JSON')
    parser.add_argument('--worker', default='scheduler')
    parser.add_argument('--poll', type=float, default=2)
    parser.add_argument('--timeout', type=float, default=1800)
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    if args.poll <= 0 or args.timeout <= 0:
        parser.error('poll and timeout must be positive')
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    try:
        store = Store(args.db)
        require_standalone_dispatch(store.db)
        provider = load_provider(args.provider)
        print(json.dumps({'daemon': 'started', 'provider': provider.name,
                          'capabilities': provider.capabilities, 'database': store.db}), flush=True)
        while True:
            result = run_once(store, provider, args.worker, args.timeout)
            if result:
                print(json.dumps(result, ensure_ascii=False), flush=True)
            if args.once:
                return 0
            if result is None:
                time.sleep(args.poll)
    except KeyboardInterrupt:
        return 130
    except WriterFenceError as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
