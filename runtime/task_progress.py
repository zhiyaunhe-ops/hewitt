"""Read-only dependency presentation used by the digest and Task HUD."""
from collections import defaultdict
import json


def dependency_progress(items):
    """Map pending item IDs to unmet direct prerequisites and causal blocker IDs.

    A normal chain produces no blocker IDs. Traverse only incomplete links, so
    an old issue behind a completed prerequisite cannot affect later work.
    """
    states = {item["id"]: item["state"] for item in items}
    unmet = {}
    followers = defaultdict(list)
    for item in items:
        if item["state"] in ("completed", "superseded"):
            continue
        deps = item["deps"]
        if isinstance(deps, str):
            try:
                deps = json.loads(deps)
            except ValueError:
                deps = None
        if not isinstance(deps, list) or not all(isinstance(dep, str) for dep in deps):
            # Corrupt metadata does not make an item ready or break the HUD.
            unmet[item["id"]] = [None]
            continue
        missing = [dep for dep in deps if states.get(dep) != "completed"]
        unmet[item["id"]] = missing
        for dep in missing:
            followers[dep].append(item["id"])
    roots = defaultdict(set)
    for root, state in states.items():
        if state != "blocked":
            continue
        seen = {root}
        queue = [root]
        while queue:
            for successor in followers[queue.pop()]:
                if successor not in seen:
                    seen.add(successor)
                    queue.append(successor)
                    roots[successor].add(root)
    return {ident: (deps, sorted(roots[ident])) for ident, deps in unmet.items()
            if states[ident] == "pending"}
