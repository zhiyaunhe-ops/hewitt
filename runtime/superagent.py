"""Run a GitHub source, tool-free Router, bounded Workers and durable reply delivery."""
import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import json
from pathlib import Path
import sys
import time

from pilot_dispatch import run_once, run_pool
from github_source import GitHubSource, deliver_once
from providers import load_provider
from router_model import load_router, route_once
from pilot_store import PilotStore


class Service:
    def __init__(self, store, source, router, provider_factory, concurrency=2,
                 poll=5, worker_timeout=1800, delivery_enabled=False):
        if type(concurrency) is not int or not 1 <= concurrency <= 32:
            raise ValueError('concurrency must be between 1 and 32')
        if type(poll) not in (int, float) or not 0 < poll <= 60:
            raise ValueError('poll_seconds must be between 0 and 60')
        if type(worker_timeout) not in (int, float) or not 0 < worker_timeout <= 86400:
            raise ValueError('worker_timeout must be between 0 and 86400')
        if type(delivery_enabled) is not bool:
            raise ValueError('delivery_enabled must be boolean')
        self.store, self.source, self.router, self.provider_factory = store, source, router, provider_factory
        self.concurrency, self.poll, self.worker_timeout = concurrency, poll, worker_timeout
        self.delivery_enabled = delivery_enabled

    def once(self):
        """One bounded cycle for smoke runs; production uses independent lanes."""
        intake = self.source.poll(self.store)
        decisions = []
        for _ in range(20):
            result = route_once(self.store, self.router, self.source.source)
            if result is None:
                break
            decisions.append(result)
        work = run_pool(self.store, self.provider_factory, self.concurrency, timeout=self.worker_timeout,
                        once=True, poll=min(1, self.poll), source=self.source.source)
        self.store.collect_replies()
        replies = []
        if self.delivery_enabled:
            for _ in range(20):
                result = deliver_once(self.store, self.source)
                if result is None:
                    break
                replies.append(result)
        return {'intake': intake, 'routing': decisions, 'workers': work, 'replies': replies}

    def run(self, emit, stop=None):
        """At most one future per control lane; workers never block source intake.

        Leases fence multiple coordinators at routing and delivery boundaries.
        On shutdown the pool drains in-flight requests before this method returns.
        """
        jobs = {
            'source': lambda: self.source.poll(self.store),
            'router': lambda: route_once(self.store, self.router, self.source.source),
        }
        if self.delivery_enabled:
            jobs['delivery'] = lambda: deliver_once(self.store, self.source)
        for slot in range(self.concurrency):
            jobs[f'worker-{slot + 1}'] = lambda slot=slot: run_once(
                self.store, self.provider_factory(), f'superagent-{slot + 1}', self.worker_timeout, self.source.source)
        due, active = {lane: 0 for lane in jobs}, {}
        with ThreadPoolExecutor(max_workers=len(jobs), thread_name_prefix='yonclaw-service') as pool:
            while stop is None or not stop.is_set():
                self.store.collect_replies()
                now = time.monotonic()
                for lane, deadline in list(due.items()):
                    if deadline <= now:
                        active[pool.submit(jobs[lane])] = lane
                        del due[lane]
                finished, _ = wait(active, timeout=min(self.poll, .5), return_when=FIRST_COMPLETED)
                for future in finished:
                    lane = active.pop(future)
                    try:
                        result = future.result()
                        self.store.record_service_health(self.source.source + ':' + lane)
                        if result and (lane != 'source' or result['ingested']):
                            emit({'lane': lane, 'result': result})
                    except Exception as error:
                        self.store.record_service_health(self.source.source + ':' + lane, error)
                        result = None
                        emit({'lane': lane, 'error': str(error)})
                    delay = self.poll if lane == 'source' or result is None else .1
                    due[lane] = time.monotonic() + delay
                if not active:
                    time.sleep(min(.5, self.poll))


def from_config(store, path):
    path = Path(path).expanduser().resolve()
    config = json.loads(path.read_text(encoding='utf-8-sig'))
    source = GitHubSource(config['github'])
    router = load_router(config['router'], path.parent)
    provider_path = Path(config['worker_provider'])
    provider_path = provider_path if provider_path.is_absolute() else path.parent / provider_path
    # Parse now, before creating a policy or launching a source poll.
    load_provider(provider_path)
    service = Service(store, source, router, lambda: load_provider(provider_path),
        concurrency=config.get('concurrency', 2), poll=config.get('poll_seconds', 5),
        worker_timeout=config.get('worker_timeout', 1800), delivery_enabled=config.get('delivery_enabled', False))
    policy = config['policy']
    with store.tx() as con:
        exists = con.execute('SELECT 1 FROM source_policies WHERE source=?', (source.source,)).fetchone()
    if not exists:
        store.configure_source(source.source, expected_revision=0, **policy)
    return service


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True, help='Dedicated source-pilot ledger, never the live Hewitt database')
    parser.add_argument('--config', required=True, help='Local service JSON; no credentials in this file')
    parser.add_argument('--once', action='store_true')
    parser.add_argument('--check', action='store_true', help='Validate local config and bootstrap policy without network calls')
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    try:
        service = from_config(PilotStore(args.db), args.config)
        emit = lambda value: print(json.dumps(value, ensure_ascii=False), flush=True)
        emit({'service': 'configured', 'source': service.source.source,
              'concurrency': service.concurrency, 'delivery_enabled': service.delivery_enabled,
              'credentials': {'github_token_available': bool(service.source.api.token),
                              'router_token_available': bool(service.router.api.token) if hasattr(service.router, 'api') else None}})
        if args.check:
            return 0
        if args.once:
            emit(service.once())
        else:
            service.run(emit)
        return 0
    except KeyboardInterrupt:
        return 130
    except (ValueError, KeyError, OSError, RuntimeError) as error:
        print(json.dumps({'error': str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
