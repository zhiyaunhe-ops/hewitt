"""Runtime selection for automated supervision, independent of business dispatch."""

from dataclasses import dataclass
import importlib
from pathlib import Path
import re
import sys

_CHOICES = frozenset(("yoncode", "codex"))
_EFFORTS = frozenset(("minimal", "low", "medium", "high", "xhigh", "persistent"))
_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,127}$")


@dataclass(frozen=True)
class ReviewExecution:
    harness: str = "yoncode"
    model: str | None = None
    reasoning_effort: str | None = None


def review_execution(config):
    """No detected executable or historical route can switch the selected harness."""
    value = config.get("supervisor_execution", {})
    if (not isinstance(value, dict) or set(value) - {"harness", "model", "reasoning_effort"}):
        raise ValueError("supervisor_execution must contain only harness, model and reasoning_effort")
    harness = value.get("harness", "yoncode")
    model, effort = value.get("model"), value.get("reasoning_effort")
    if not isinstance(harness, str) or harness not in _CHOICES:
        raise ValueError("Supervisor harness is not registered; expected yoncode or codex")
    if model is not None and (not isinstance(model, str) or not _MODEL.fullmatch(model)):
        raise ValueError("Supervisor model must be an exact supported identifier")
    if effort is not None and (not isinstance(effort, str) or effort not in _EFFORTS):
        raise ValueError("Unsupported supervisor reasoning_effort")
    if harness == "codex" and (not model or not effort):
        raise ValueError("Codex supervisor requires both an explicit model and reasoning_effort")
    if harness == "yoncode" and effort is not None:
        raise ValueError("The registered YonCode SDK does not support an independent reasoning_effort")
    return ReviewExecution(harness, model, effort)


def registered_sdk(launcher, selection):
    """Verify the registered SDK, including what model the current SDK can pin.

    The installed SDK launches precisely its MODEL constant, not an arbitrary
    caller-provided label. Do not mutate that process-global constant or silently
    downgrade a named request. Future model-selecting SDKs need a native
    selection and readback contract, not just a different display name.
    """
    if selection.harness != "yoncode" or not launcher:
        raise ValueError("No registered YonCode supervisor launcher")
    path = Path(launcher).resolve()
    source = path / "yoncode.py"
    if not source.is_file():
        raise ValueError("Registered YonCode supervisor SDK is unavailable")
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
    module = importlib.import_module("yoncode")
    loaded = getattr(module, "__file__", None)
    if not loaded or Path(loaded).resolve() != source.resolve():
        raise ValueError("Loaded YonCode SDK does not match the registered supervisor launcher")
    actual = getattr(module, "MODEL", None)
    if (not isinstance(actual, str) or not _MODEL.fullmatch(actual)
            or getattr(module, "NATIVE_LAUNCH_PROTOCOL", None) != 1):
        raise ValueError("Registered YonCode SDK cannot attest the model and native process boundary")
    if selection.model is not None and selection.model != actual:
        raise ValueError(f"Registered YonCode SDK supports {actual}, not the configured supervisor model")
    return module, actual


def native_provider_config(config, selection):
    launcher = Path(config["launcher"]).resolve()
    workspace = Path(config["workspace"]).resolve()
    if not (launcher / "yoncode.py").is_file() or not workspace.is_dir():
        raise ValueError("Registered YonCode supervisor launcher or workspace is unavailable")
    # An audit journal beside the active ledger, never the business provider's
    # artifact root. Configuration comes only from the registered host binding.
    return {"type": "yoncode-supervisor", "name": "yoncode", "cwd": str(workspace),
            "launcher": str(launcher), "python": config.get("python") or sys.executable,
            "model": selection.model, "role": "supervisor", "binding": config.get("_binding_file"),
            "ledger": str(Path(config["db"]).resolve()), "artifact_dir": str(Path(config["db"]).resolve().parent / "supervisor-provider-runs")}


def watcher_mode(config, *, target_id, target_harness):
    """Protect the actual resident route; historical target is not authority."""
    policy = review_execution(config)
    raw = config.get("sample_return_wake")
    if not isinstance(raw, dict) or raw.get("target_id") != target_id:
        raise ValueError("Supervisor watcher has no exact bound target")
    if policy.harness == "yoncode":
        if not target_id.startswith("workspace:"):
            raise ValueError("YonCode supervisor requires an exact local workspace target")
        return policy, None
    legacy = raw.get("review_policy")
    if (target_harness != "codex" or not isinstance(legacy, dict)
            or legacy.get("transport") != "ephemeral" or not legacy.get("executable")):
        raise ValueError("Codex supervisor requires its explicitly authorized ephemeral review route")
    return policy, {**raw, "review_policy": {
        **legacy, "model": policy.model, "reasoning_effort": policy.reasoning_effort}}
