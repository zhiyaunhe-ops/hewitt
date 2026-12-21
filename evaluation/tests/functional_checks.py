"""Offline profile smoke checks; no skill commands, apps, APIs, or business data run."""

from __future__ import annotations

import json
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "functional_fixtures.json"


def run() -> list[str]:
    profiles = json.loads((ROOT / "profiles.json").read_text(encoding="utf-8"))
    fixtures = json.loads(FIXTURES.read_text(encoding="utf-8"))
    errors: list[str] = []

    expected_fixtures = {name for name, profile in profiles.items() if profile.get("functions")}
    if expected_fixtures != set(fixtures):
        errors.append(f"function-profile/fixture names differ: {expected_fixtures ^ set(fixtures)}")

    for name, profile in profiles.items():
        call = fixtures.get(name, "")

        for probe in profile.get("functions", []):
            try:
                if not re.search(probe["pattern"], call, re.IGNORECASE):
                    errors.append(f"{name}: fixture misses function probe {probe['id']}")
            except (KeyError, re.error) as exc:
                errors.append(f"{name}: invalid function probe {probe!r}: {exc}")

    return errors


if __name__ == "__main__":
    failures = run()
    if failures:
        raise SystemExit("\n".join(failures))
    profiles = json.loads((ROOT / "profiles.json").read_text(encoding="utf-8"))
    functions = sum(len(p.get("functions", [])) for p in profiles.values())
    print(f"Offline function-pattern fixture checks passed ({functions} probes across {len(profiles)} profiles). These do not test target skill behavior.")
