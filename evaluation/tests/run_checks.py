"""Run and record deterministic evaluator checks without target-skill operations."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
HKT = timezone(timedelta(hours=8))
QUICK_VALIDATE = Path.home() / Path(r".codex\skills\.system\skill-creator\scripts\quick_validate.py")


def execute(check_id: str, args: list[str], cwd: Path) -> dict:
    completed = subprocess.run(args, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    return {"id": check_id, "command": args, "status": "pass" if completed.returncode == 0 else "fail",
            "exit_code": completed.returncode, "stdout": completed.stdout.strip(), "stderr": completed.stderr.strip()}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", default=datetime.now(HKT).date().isoformat(), help="HKT report-folder date")
    args = parser.parse_args()
    checks = [
        execute("evaluator_unit_tests", [sys.executable, "-X", "utf8", "-m", "unittest", "discover", "-s", "tests", "-v"], ROOT),
        execute("function_profile_fixtures", [sys.executable, "-X", "utf8", "tests/functional_checks.py"], ROOT),
        execute("skill_package_validation", [sys.executable, "-X", "utf8", str(QUICK_VALIDATE), str(ROOT / "skill-evaluation")], ROOT),
    ]
    report = {"date_hkt": args.date, "generated_at_hkt": datetime.now(HKT).isoformat(timespec="seconds"),
              "scope": "Evaluator framework checks only; no target skill behavior or business operation is tested.",
              "checks": checks, "status": "pass" if all(c["status"] == "pass" for c in checks) else "fail"}
    output = ROOT / "data" / args.date / "framework-checks.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"path": str(output), "status": report["status"], "checks": len(checks)}, ensure_ascii=False))
    if report["status"] != "pass":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
