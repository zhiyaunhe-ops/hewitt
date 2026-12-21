"""Local operator-only lifecycle registry for a Hewitt ledger.

Usage:
  python runtime/capacity_external.py LEDGER register PID LABEL
  python runtime/capacity_external.py LEDGER reconcile
  python runtime/capacity_external.py LEDGER status
  python runtime/capacity_external.py LEDGER policy memory --binding CONFIG --expect-limit 10
  python runtime/capacity_external.py LEDGER policy fixed --binding CONFIG --expect-limit 10

Register only the actual local SDK/CLI executor PID, not its shell,
a browser, a historic session ID, or a reserved business task.
"""
import argparse
from pathlib import Path
import sys
import json
from runtime import Store
import provider_capacity


def set_policy(store, mode, binding, expected_limit):
    """Local Windows operator only; never migrate an online dispatcher's ledger."""
    cfg = json.loads(Path(binding).read_text(encoding="utf-8-sig"))
    if not Path(cfg["db"]).is_absolute() or Path(cfg["db"]).resolve(strict=True) != Path(store.db):
        raise ValueError("Binding and existing capacity ledger must match exactly")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dsh"))
    from bridge import worker_lock
    with worker_lock(store.db) as owner:
        if not owner:
            raise RuntimeError("DSH owner still active; use the supported maintenance handoff first")
        with store.tx() as con:
            if not con.execute("SELECT 1 FROM tasks WHERE id=?", (cfg["queue"],)).fetchone():
                raise ValueError("Bound primary queue not found")
            result = provider_capacity.set_policy(con, mode, expected_limit)
        return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ledger")
    sub=parser.add_subparsers(dest="command",required=True)
    register=sub.add_parser("register")
    register.add_argument("pid",type=int)
    register.add_argument("label")
    sub.add_parser("reconcile")
    sub.add_parser("status")
    policy=sub.add_parser("policy")
    policy.add_argument("mode",choices=("memory","fixed"))
    policy.add_argument("--binding", required=True)
    policy.add_argument("--expect-limit", type=int, required=True)
    args=parser.parse_args()
    store=Store.open_existing(args.ledger) if args.command in ("status","policy") else Store(args.ledger)
    if args.command=="policy":
        result=set_policy(store,args.mode,args.binding,args.expect_limit)
    elif args.command=="register":
        result=provider_capacity.register_external(store,args.pid,args.label)
    elif args.command=="reconcile":
        result=provider_capacity.reconcile(store)
    else:
        with store.read_snapshot() as con:
            result=provider_capacity.status(con)
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=="__main__":
    main()
