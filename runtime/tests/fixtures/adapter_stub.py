"""Small model-neutral stand-in for a command harness in worker integration tests."""
import json
import subprocess
import sys
import time

context = json.load(sys.stdin)
mode = sys.argv[1]
if mode == "success":
    print(json.dumps({"checkpoint": {"phase": "observed"},
                      "evidence": {"summary": "Observed expected state", "source": "adapter fixture",
                                   "expected": {"status": "ready"}, "observed": {"status": "ready"}}}))
elif mode == "fail-after-checkpoint":
    args = {"item_id": context["item"]["id"], "claim_token": context["item"]["claim_token"],
            "checkpoint": {"phase": "saved-before-failure", "cursor": 12}}
    command = [sys.executable, str(__import__("pathlib").Path(__file__).resolve().parents[2] / "app.py"),
               "--db", context["database"], "call", "checkpoint"]
    result = subprocess.run(command, input=json.dumps(args), text=True, capture_output=True)
    if result.returncode:
        print(result.stderr, file=sys.stderr)
        raise SystemExit(result.returncode)
    print("simulated harness failure", file=sys.stderr)
    raise SystemExit(9)
elif mode == "hang":
    time.sleep(10)
else:
    raise SystemExit("unknown fixture mode")
