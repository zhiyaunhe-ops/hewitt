"""Select only host-registered supervisor transports after proven termination.

This is transport health, not task ownership or an approval mechanism. The
Coordinator must still acquire the durable handoff and prove its previous
provider terminal before a different executor may run. Persist ``snapshot()``
on that handoff when desired; it contains no provider configuration or secrets.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import threading
import time

from providers import load_provider


def load_supervision_provider(binding):
    if isinstance(binding, dict) and binding.get("type") == "yoncode-supervisor":
        from native_supervisor import NativeSupervisor
        return NativeSupervisor(binding)
    return load_provider(binding)


_DENIAL = re.compile(
    r"approval[ _-]*(?:denied|rejected|required|pending|timed[ _-]*out)|(?:user|policy)[ _-]*(?:denied|rejected)|"
    r"permission[ _-]*denied|access[ _-]*denied|not[ _-]*authori[sz]ed|"
    r"not allowed (?:by|under) (?:the )?policy|批准.{0,8}(?:拒绝|驳回)|用户拒绝|权限拒绝", re.I)
_SECRET_KEY = re.compile(r"password|passwd|secret|token|api[_-]?key|authorization|cookie|credential", re.I)
_BEARER = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/\-=]+", re.I)
_KEY_VALUE = re.compile(r"(?i)((?:api[_-]?key|access[_-]?token|password|secret)\s*[=:]\s*)[^\s,;]+")


def _finite(value, name, minimum=0):
    if type(value) not in (int, float) or not math.isfinite(value) or value < minimum:
        raise ValueError(f"{name} must be a finite number >= {minimum}")
    return float(value)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     default=str, allow_nan=False).encode()).hexdigest()


def _reason(value, config=None):
    text = str(value) or type(value).__name__

    def scrub(obj):
        nonlocal text
        if isinstance(obj, dict):
            for key, val in obj.items():
                if _SECRET_KEY.search(str(key)) and isinstance(val, str) and val:
                    text = text.replace(val, "[redacted]")
                else:
                    scrub(val)
        elif isinstance(obj, (list, tuple)):
            for index, val in enumerate(obj):
                if index and isinstance(obj[index - 1], str) and _SECRET_KEY.search(obj[index - 1]):
                    if isinstance(val, str) and val:
                        text = text.replace(val, "[redacted]")
                scrub(val)

    scrub(config or {})
    text = _BEARER.sub(lambda m: m.group(1) + " [redacted]", text)
    return _KEY_VALUE.sub(lambda m: m.group(1) + "[redacted]", text)[:2000]


def provider_identity(provider):
    """A stable opaque execution identity; aliases/log paths do not add capacity."""
    config = dict(provider.config)
    config.pop("name", None)
    config.pop("artifact_dir", None)
    config["cwd"] = str(provider.cwd)
    return _digest(config)


class ProviderSelectionUnavailable(ValueError):
    def __init__(self, message, *, retry_at=None, observations=(), code="provider_unavailable"):
        super().__init__(message)
        self.retry_at = retry_at
        self.observations = list(observations)
        self.code = code


class ProviderSelector:
    """Primary plus explicitly configured fallbacks, with bounded cooldowns.

    ``select`` is not a launch. ``record_failure`` does not accept a lease expiry
    as termination: only a host-proven terminal/not-started result permits a
    technical failover. An approval boundary pins its exact handoff to the
    original transport so that the original host can diagnose/resume its own
    approval path. It never makes a different transport a way around approval.
    """

    def __init__(self, *, clock=time.time, loader=load_supervision_provider):
        self.clock, self.loader = clock, loader
        self._lock = threading.RLock()
        self._health = {}
        self._denials = {}
        self._unsettled = {}
        self.last_selection = None

    @staticmethod
    def _bindings(options):
        primary = options.get("provider_config")
        fallbacks = options.get("fallback_provider_configs", [])
        if not isinstance(fallbacks, list):
            raise ValueError("supervisor.fallback_provider_configs must be an array of registered provider configurations")
        if primary is None:
            raise ValueError("No supervisor.provider_config is configured")
        return [primary, *fallbacks]

    @staticmethod
    def _preflight(provider):
        executable = getattr(provider, "executable", None)
        if not executable:
            command = getattr(provider, "command", None)
            executable = command[0] if command else None
        if not executable or not (Path(executable).is_file() or shutil.which(executable)):
            raise ValueError("The registered supervisor executable is unavailable")
        if not provider.cwd.is_dir():
            raise ValueError("The registered supervisor workspace is unavailable")
        if provider.config.get("launch_from_desktop_required") and os.environ.get("CODEX_WINDOWS_REGISTERED_CORE") == "1":
            raise ValueError("The registered executor requires its supported Windows desktop launch path")

    def select(self, options, *, handoff_id=None):
        now = self.clock()
        cooldown = _finite(options.get("provider_retry_seconds", 60), "provider_retry_seconds", 1)
        bindings = self._bindings(options)
        with self._lock:
            if handoff_id is not None:
                self._assert_subject(handoff_id)
            pinned = self._denials.get(handoff_id, {}).get("binding_id")
            seen, observations, checks = set(), [], []
            for index, binding in enumerate(bindings):
                provider = None
                identity = _digest({"unloaded_binding": binding})
                try:
                    provider = self.loader(binding)
                    identity = provider_identity(provider)
                    if identity in seen:
                        continue
                    seen.add(identity)
                    if pinned and identity != pinned:
                        observations.append({"binding_id": identity, "provider": provider.name,
                                             "state": "different_approval_path",
                                             "reason": "This handoff must use its original host approval path"})
                        continue
                    health = self._health.get(identity, {})
                    if health.get("retry_at", 0) > now:
                        observations.append({"binding_id": identity, "provider": provider.name,
                                             "state": "cooldown", "reason": health.get("reason", "")})
                        checks.append(health["retry_at"])
                        continue
                    self._preflight(provider)
                except Exception as error:
                    if identity in seen and provider is None:
                        continue
                    seen.add(identity)
                    message = _reason(error, getattr(provider, "config", binding if isinstance(binding, dict) else {}))
                    old = self._health.get(identity, {})
                    health = {"binding_id": identity, "reason": message, "failure_kind": "preflight",
                              "failure_count": int(old.get("failure_count", 0)) + 1,
                              "retry_at": now + cooldown}
                    self._health[identity] = health
                    observations.append({"binding_id": identity, "provider": getattr(provider, "name", None),
                                         "state": "unavailable", "reason": message})
                    checks.append(health["retry_at"])
                    continue
                self.last_selection = {"binding_id": identity, "provider": provider.name,
                                       "configured_index": index, "selected_at": now,
                                       "skipped": observations, "approval_recovery_only": bool(pinned)}
                return provider
            raise ProviderSelectionUnavailable(
                ("The original host approval path is unavailable; restore that registered path: "
                 if pinned else "No registered supervisor executor is ready: ") + "; ".join(dict.fromkeys(
                    entry.get("reason") or entry["state"] for entry in observations)),
                retry_at=min(checks) if checks else now + cooldown, observations=observations,
                code="approval_resolution_required" if pinned else "provider_unavailable")

    def _assert_subject(self, handoff_id):
        if not isinstance(handoff_id, str) or not handoff_id.strip():
            raise ValueError("An exact handoff_id is required before provider execution")
        if handoff_id in self._unsettled:
            raise ProviderSelectionUnavailable("This handoff's prior execution is unknown; inspect its exact process before another launch",
                                                code="execution_outcome_unknown")

    def assert_allowed(self, provider, handoff_id):
        """Mandatory before launch; discovery without a handoff is not approval."""
        with self._lock:
            self._assert_subject(handoff_id)
            identity = provider_identity(provider)
            pinned = self._denials.get(handoff_id, {}).get("binding_id")
            if pinned and pinned != identity:
                raise ProviderSelectionUnavailable(
                    "This handoff has an unresolved approval boundary; diagnose it through the original host instead of a fallback",
                    code="approval_resolution_required")
            return identity

    def record_failure(self, provider, error, *, terminal_confirmed=False,
                       not_started_confirmed=False, handoff_id=None,
                       failure_kind="technical", cooldown_seconds=60,
                       request_id=None):
        """Called only with observations established by the owning host.

        Unknown/live outcomes are returned without changing selection health.
        A real approval refusal is not treated as a broken transport. This
        helper never grants approval or overrides a host decision.
        """
        if type(terminal_confirmed) is not bool or type(not_started_confirmed) is not bool:
            raise ValueError("Termination observations must be explicit booleans")
        if request_id is not None and (not isinstance(request_id, str) or not request_id.strip()):
            raise ValueError("request_id must be the exact nonempty host request or null")
        identity = provider_identity(provider)
        reason = _reason(error, provider.config)
        denial = (failure_kind in ("approval_denied", "approval_required", "policy_denied")
                  or getattr(error, "code", None) == "approval_resolution_required"
                  or bool(_DENIAL.search(str(error))))
        with self._lock:
            outcome_known = terminal_confirmed or not_started_confirmed
            execution = {"binding_id": identity, "provider": provider.name,
                         "request_id": request_id, "reason": reason,
                         "failure_kind": "execution_outcome_unknown"}
            if denial:
                if not isinstance(handoff_id, str) or not handoff_id:
                    raise ValueError("A refusal must identify its exact handoff")
                self._denials.setdefault(handoff_id, {"binding_id": identity, "reason": reason,
                                                     "provider": provider.name, "request_id": request_id,
                                                     "failure_kind": "approval_denied"})
                if not outcome_known:
                    self._unsettled.setdefault(handoff_id, execution)
                return {"switch_allowed": False, "reason": "approval_resolution_required", "binding_id": identity}
            if not outcome_known:
                if not isinstance(handoff_id, str) or not handoff_id:
                    raise ValueError("An unknown execution must identify its exact handoff")
                self._unsettled.setdefault(handoff_id, execution)
                return {"switch_allowed": False, "reason": "execution_outcome_unknown", "binding_id": identity}
            if handoff_id in self._unsettled:
                # A fresh launch failure/boolean cannot settle an earlier
                # unknown request. Reconcile that exact saved receipt first.
                return {"switch_allowed": False, "reason": "execution_outcome_unknown", "binding_id": identity}
            if failure_kind not in ("technical", "transport", "service", "invalid_result", "preflight"):
                return {"switch_allowed": False, "reason": "not_a_transport_failure", "binding_id": identity}
            cooldown = _finite(cooldown_seconds, "cooldown_seconds", 1)
            old = self._health.get(identity, {})
            self._health[identity] = {"binding_id": identity, "reason": reason, "failure_kind": failure_kind,
                                      "failure_count": int(old.get("failure_count", 0)) + 1,
                                      "retry_at": self.clock() + cooldown}
            return {"switch_allowed": True, **self._health[identity]}

    def reconcile_terminal(self, handoff_id, receipt, *, host_confirmed=False):
        """Clear only a matching host-observed prior request's unknown outcome.

        The caller reads the authoritative saved provider receipt, not model
        assertions or a lease timeout. A missing identity remains unresolved;
        the host must recover the exact original observation first.
        """
        with self._lock:
            held = self._unsettled.get(handoff_id)
            if held is None:
                return False
            if host_confirmed is not True or not isinstance(receipt, dict):
                return False
            if not held.get("request_id") or receipt.get("request_id") != held["request_id"]:
                return False
            binding = receipt.get("binding_id")
            provider = receipt.get("provider")
            if binding is not None and binding != held["binding_id"]:
                return False
            if provider is not None and provider != held.get("provider"):
                return False
            if binding is None and (provider is None or not held.get("provider")):
                return False
            if (receipt.get("status") not in ("finished", "failed", "cancelled", "completed", "terminal")
                    or receipt.get("process_exited") is not True
                    or type(receipt.get("returncode")) is not int
                    or type(receipt.get("process_id")) is not int
                    or receipt["process_id"] <= 0):
                return False
            self._unsettled.pop(handoff_id)
            return True

    def record_approval_resolution(self, handoff_id, *, host_confirmed=False, reference=None):
        """Record an existing host approval result; this does not grant approval."""
        if host_confirmed is not True or not isinstance(reference, str) or not reference.strip():
            raise ValueError("The host must supply a supported approval-resolution reference")
        with self._lock:
            self._denials.pop(handoff_id, None)

    def record_success(self, provider):
        with self._lock:
            self._health.pop(provider_identity(provider), None)

    def snapshot(self):
        with self._lock:
            return json.loads(json.dumps({"version": 1, "health": self._health,
                                         "denials": self._denials, "unsettled": self._unsettled,
                                         "last_selection": self.last_selection},
                                        ensure_ascii=False, allow_nan=False))

    def restore(self, snapshot):
        """Restore host-owned health from a saved handoff, never model output."""
        if not isinstance(snapshot, dict) or snapshot.get("version") != 1:
            raise ValueError("Provider health requires snapshot version 1")
        health, denials = snapshot.get("health", {}), snapshot.get("denials", {})
        unsettled = snapshot.get("unsettled", {})
        if not isinstance(health, dict) or not isinstance(denials, dict) or not isinstance(unsettled, dict):
            raise ValueError("Provider health and denials must be objects")
        cleaned = {}
        for identity, entry in health.items():
            if not re.fullmatch(r"[0-9a-f]{64}", identity) or not isinstance(entry, dict):
                raise ValueError("Invalid provider binding identity")
            count = entry.get("failure_count", 0)
            if type(count) is not int or count < 0:
                raise ValueError("Invalid provider failure count")
            cleaned[identity] = {"binding_id": identity, "reason": _reason(entry.get("reason", "")),
                                 "failure_kind": str(entry.get("failure_kind", "technical")),
                                 "failure_count": count, "retry_at": _finite(entry.get("retry_at", 0), "retry_at")}
        def clean_subjects(entries, kind):
            result = {}
            for subject, entry in entries.items():
                if not isinstance(subject, str) or not subject or not isinstance(entry, dict):
                    raise ValueError("Invalid execution subject")
                identity = entry.get("binding_id", "")
                if not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{64}", identity):
                    raise ValueError("Invalid execution provider identity")
                result[subject] = {"binding_id": identity, "reason": _reason(entry.get("reason", "")),
                                   "failure_kind": kind}
                for key in ("request_id", "provider"):
                    value = entry.get(key)
                    if value is not None and (not isinstance(value, str) or not value.strip()):
                        raise ValueError("Invalid execution " + key)
                    result[subject][key] = value
            return result
        cleaned_denials = clean_subjects(denials, "approval_denied")
        cleaned_unsettled = clean_subjects(unsettled, "execution_outcome_unknown")
        with self._lock:
            self._health, self._denials = cleaned, cleaned_denials
            self._unsettled = cleaned_unsettled
            # Selection is an observation of this process, never restored as a
            # claim that a provider was started in the new process.
            self.last_selection = None
