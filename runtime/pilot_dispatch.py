"""Standalone pilot workers reuse the typed native result path and its writer fence."""
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from daemon import run_claimed
from ledger_writer_fence import require_standalone_dispatch
from pilot_store import PilotStore
from providers import ProviderError
from runtime import TaskError


def run_once(store, provider, worker="pilot", timeout=1800, source=None):
    if not isinstance(store, PilotStore):
        raise TaskError("Routing workers cannot claim a production Hewitt ledger")
    require_standalone_dispatch(store.db)
    store.recover_pending()
    item = store.claim_any(worker, source=source)
    if not item:
        return None
    if hasattr(provider, "for_task"):
        try:
            provider = provider.for_task(item["task_id"])
        except (ProviderError, OSError) as error:
            saved = store.defer(item["id"], item["claim_token"], item["checkpoint"], str(error), blocked=True)
            return {"item_id": item["id"], "state": saved["state"], "provider_called": False}
    return run_claimed(store, provider, item, timeout=timeout)


def run_pool(store, provider_factory, concurrency=1, worker='scheduler', timeout=1800,
             poll=2, once=False, emit=None, source=None):
    """Independent provider objects per slot; SQLite still arbitrates every claim.

    A stopped coordinator drains active turns rather than replaying or killing
    executions whose external effects may be unknown.
    """
    if type(concurrency) is not int or not 1 <= concurrency <= 32:
        raise ValueError('concurrency must be an integer from 1 to 32')
    emit = emit or (lambda result: None)
    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix='yonclaw-worker') as pool:
        active = {}
        due = {slot: 0 for slot in range(concurrency)}
        results = []
        while due or active:
            now = time.monotonic()
            for slot, deadline in list(due.items()):
                if deadline <= now:
                    future = pool.submit(run_once, store, provider_factory(), f'{worker}-{slot + 1}', timeout, source)
                    active[future] = slot
                    del due[slot]
            if active:
                finished, _ = wait(active, timeout=poll, return_when=FIRST_COMPLETED)
                for future in finished:
                    slot = active.pop(future)
                    result = future.result()
                    if result is not None:
                        emit(result)
                        if once:
                            results.append(result)
                    if not once:
                        due[slot] = time.monotonic() + (poll if result is None else 0)
            elif due:
                time.sleep(min(poll, max(0, min(due.values()) - time.monotonic())))
        return results
