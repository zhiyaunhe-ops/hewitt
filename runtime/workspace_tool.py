"""Shared workspace tool contract and deployment binding for local clients."""
import json
import os
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parent
TOOL = json.loads((ROOT / "workspace-tool.json").read_text(encoding="utf-8"))


def binding_path():
    configured = os.environ.get("YONCLAW_TOOLKIT_CONFIG")
    if configured:
        return Path(configured).expanduser().resolve()
    legacy = Path.home() / ".dsh" / "yonclaw-tasks.json"
    return legacy if legacy.is_file() else Path.home() / ".yonclaw" / "toolkit.json"


def unpack(arguments):
    allowed_ops = sorted(k for k in TOOL["inputSchema"]["properties"] if k not in ("workspace", "project_tag"))
    if not isinstance(arguments, dict) or not isinstance(arguments.get("workspace"), str) or not arguments["workspace"]:
        raise ValueError('Supply the authorized absolute workspace directory (e.g. {"workspace": "D:\\\\work", "status": {}})')
    scope = {k: arguments[k] for k in ("workspace", "project_tag") if k in arguments}
    requests = arguments.keys() - scope.keys()
    if len(requests) > 1 or not requests.issubset(TOOL["inputSchema"]["properties"]):
        raise ValueError(
            f"Pass exactly one named Toolkit operation, or none for the overview "
            f"(got={sorted(requests)}; allowed_operations={allowed_ops})"
        )
    if not requests:
        return "overview", scope
    action, = requests
    payload = arguments[action]
    schema = TOOL["inputSchema"]["properties"][action]
    allowed_fields = sorted(schema["properties"].keys())
    if not isinstance(payload, dict):
        raise ValueError(f"Invalid arguments for {action}: expected an object (allowed={allowed_fields})")
    # Accept the retired field only for old one-shot clients replaying an
    # existing request key. It is audit metadata, not a permit or a policy
    # override, and is deliberately absent from the advertised tool schema.
    legacy_fields = {"authorization"} if action == "one_shot" else set()
    unexpected = sorted(payload.keys() - schema["properties"].keys() - legacy_fields)
    if unexpected:
        raise ValueError(
            f"Invalid arguments for {action}: unexpected={unexpected}; allowed={allowed_fields}; "
            "select workspace and project_tag outside the operation"
        )
    missing = set(schema["required"]) - payload.keys()
    if missing:
        raise ValueError(f"Missing {action} arguments: " + ", ".join(sorted(missing)))
    return action, {**payload, **scope}


def invoke(config, arguments):
    # The deployment owns its interpreter (and the worker it will start),
    # independently of the Python installation running the MCP server.
    python = json.loads(config.read_text(encoding="utf-8-sig"))["python"]
    result = subprocess.run([python, "-X", "utf8", str(ROOT.parent / "dsh" / "bridge.py"),
                             str(config), "toolkit"], input=json.dumps(arguments),
                            capture_output=True, text=True, encoding="utf-8")
    if result.returncode:
        raise ValueError(result.stderr.strip() or f"Toolkit exited {result.returncode}")
    return json.loads(result.stdout)
