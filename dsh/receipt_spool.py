"""Native DSH terminal-return spool. No provider calls or scheduling authority.

Persist only an already validated, structured return. Windows encrypts the
payload with user-scope DPAPI and protects the spool directory for that user
and SYSTEM. A file is not an execution release or an accepted delivery.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import tempfile
import time
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5


SCHEMA = "hewitt.yoncode-terminal-return.v1"
MAX_BYTES = 2 * 1024 * 1024
PENDING = ".pending"
FINISH = {"recorded": ".recorded", "review": ".review"}
_NAME = re.compile(r"([0-9a-f-]{36})\.pending\Z")
_FIELDS = frozenset((
    "schema", "event_id", "request_id", "task_id", "item_id", "generation",
    "claim_digest", "stage", "observed_at", "provider", "session_id",
    "process_id", "process_identity", "returncode", "stop_reason", "delivery_keys", "receipt",
))


def canonical_id(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("Expected a canonical UUID")
    return value


def operation_id(request_id):
    return str(uuid5(NAMESPACE_URL, "hewitt:yoncode-terminal-return:v1:" + canonical_id(request_id)))


def claim_digest(token):
    if not isinstance(token, str) or not token:
        raise ValueError("Expected a claim identity")
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _json_bytes(document):
    return json.dumps(document, allow_nan=False, ensure_ascii=True, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def artifact_digest(document):
    return hashlib.sha256(_json_bytes(document)).hexdigest()


def validate(document, *, expected_request=None):
    if not isinstance(document, dict) or set(document) != _FIELDS:
        raise ValueError("Terminal artifact has invalid fields")
    for field in ("task_id", "item_id", "request_id", "event_id"):
        canonical_id(document[field])
    if (document["schema"] != SCHEMA or document["provider"] != "yoncode"
            or document["stage"] != "turn_returned"
            or (expected_request is not None and document["request_id"] != expected_request)
            or document["event_id"] != operation_id(document["request_id"])):
        raise ValueError("Terminal artifact identity does not match")
    if type(document["generation"]) is not int or document["generation"] < 1:
        raise ValueError("Missing terminal generation")
    digest = document["claim_digest"]
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Invalid terminal claim digest")
    observed = document["observed_at"]
    if type(observed) not in (int, float) or not math.isfinite(observed) or observed <= 0:
        raise ValueError("Invalid terminal observation time")
    session = document["session_id"]
    if not isinstance(session, str) or not session.strip() or len(session) > 256:
        raise ValueError("Missing exact provider session")
    pid, identity, rc = (document[k] for k in ("process_id", "process_identity", "returncode"))
    if pid is not None and (type(pid) is not int or not 0 < pid <= 0xffffffff):
        raise ValueError("Invalid provider PID")
    if identity is not None and (
        pid is None or not isinstance(identity, str) or len(identity) > 512
        or not re.fullmatch(r"[0-9a-f]{64}:" + str(pid) + r":[0-9A-Za-z:-]+", identity)
    ):
        raise ValueError("Invalid provider creation identity")
    if rc is not None and (type(rc) is not int or identity is None):
        raise ValueError("Exit observation has no exact process identity")
    reason = document["stop_reason"]
    if reason is not None and (not isinstance(reason, str) or len(reason) > 256):
        raise ValueError("Invalid stop reason")
    keys = document["delivery_keys"]
    if (not isinstance(keys, list) or not keys or len(keys) > 256
            or any(not isinstance(k, str) or not k.strip() or len(k) > 256 for k in keys)
            or len(set(keys)) != len(keys)):
        raise ValueError("Invalid delivery scope")
    from work_handoff import read_receipt
    receipt = read_receipt(_json_bytes(document["receipt"]).decode("utf-8"), document["item_id"], keys)
    if receipt != document["receipt"]:
        raise ValueError("Terminal artifact receipt is not canonical")
    if len(_json_bytes(document)) > MAX_BYTES:
        raise ValueError("Terminal artifact exceeds the local evidence budget")
    return document


def observed_return(*, task_id, item_id, generation, request_id, claim_token, session_id,
                    process_id, process_identity, returncode, stop_reason, delivery_keys, receipt,
                    observed_at=None):
    # A returned turn is not proof of process exit. Keep the observation without
    # an exit code whenever the original handle did not prove creation identity.
    if not process_identity:
        process_identity, returncode = None, None
    return validate({
        "schema": SCHEMA, "event_id": operation_id(request_id), "request_id": request_id,
        "task_id": task_id, "item_id": item_id, "generation": generation,
        "claim_digest": claim_digest(claim_token), "provider": "yoncode", "stage": "turn_returned",
        "observed_at": time.time() if observed_at is None else observed_at, "session_id": session_id,
        "process_id": process_id, "process_identity": process_identity, "returncode": returncode,
        "stop_reason": stop_reason, "delivery_keys": list(delivery_keys), "receipt": receipt,
    })


def _win_protect(data, decrypt=False):
    import ctypes as c
    from ctypes import wintypes as w

    class Blob(c.Structure):
        _fields_ = [("size", w.DWORD), ("data", c.POINTER(c.c_ubyte))]

    raw = (c.c_ubyte * len(data)).from_buffer_copy(data)
    src, dst = Blob(len(data), raw), Blob()
    args = (c.POINTER(Blob), c.c_void_p, c.c_void_p, c.c_void_p, c.c_void_p, w.DWORD,
            c.POINTER(Blob))
    api = c.WinDLL("crypt32", use_last_error=True)
    fn = api.CryptUnprotectData if decrypt else api.CryptProtectData
    fn.argtypes, fn.restype = args, w.BOOL
    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes, kernel.LocalFree.restype = (c.c_void_p,), c.c_void_p
    if not fn(c.byref(src), None, None, None, None, 1, c.byref(dst)):  # CRYPTPROTECT_UI_FORBIDDEN
        raise c.WinError(c.get_last_error())
    try:
        return c.string_at(dst.data, dst.size)
    finally:
        kernel.LocalFree(dst.data)


def _win_current_sid():
    import ctypes as c
    from ctypes import wintypes as w

    kernel = c.WinDLL("kernel32", use_last_error=True)
    adv = c.WinDLL("advapi32", use_last_error=True)
    kernel.GetCurrentProcess.argtypes, kernel.GetCurrentProcess.restype = (), w.HANDLE
    kernel.CloseHandle.argtypes, kernel.CloseHandle.restype = (w.HANDLE,), w.BOOL
    kernel.LocalFree.argtypes, kernel.LocalFree.restype = (c.c_void_p,), c.c_void_p
    adv.OpenProcessToken.argtypes = (w.HANDLE, w.DWORD, c.POINTER(w.HANDLE))
    adv.OpenProcessToken.restype = w.BOOL
    adv.GetTokenInformation.argtypes = (w.HANDLE, c.c_int, c.c_void_p, w.DWORD, c.POINTER(w.DWORD))
    adv.GetTokenInformation.restype = w.BOOL
    adv.ConvertSidToStringSidW.argtypes = (c.c_void_p, c.POINTER(w.LPWSTR))
    adv.ConvertSidToStringSidW.restype = w.BOOL
    token, size, sid = w.HANDLE(), w.DWORD(), w.LPWSTR()
    if not adv.OpenProcessToken(kernel.GetCurrentProcess(), 8, c.byref(token)):
        raise c.WinError(c.get_last_error())
    try:
        adv.GetTokenInformation(token, 1, None, 0, c.byref(size))  # TokenUser
        if not size.value:
            raise c.WinError(c.get_last_error())
        buf = c.create_string_buffer(size.value)
        if (not adv.GetTokenInformation(token, 1, buf, size, c.byref(size))
                or not adv.ConvertSidToStringSidW(c.c_void_p.from_buffer(buf), c.byref(sid))):
            raise c.WinError(c.get_last_error())
        try:
            return sid.value
        finally:
            kernel.LocalFree(c.cast(sid, c.c_void_p))
    finally:
        kernel.CloseHandle(token)


def private_temp(directory, prefix):
    if os.name != "nt":
        return tempfile.mkstemp(dir=directory, prefix=prefix)
    from uuid import uuid4
    path = Path(directory) / (prefix + uuid4().hex)
    return _win_create_private(path, directory=False), str(path)


def _win_private_dir(path):
    _win_create_private(path, directory=True)


def _win_create_private(path, *, directory):
    import ctypes as c
    from ctypes import wintypes as w

    class SecurityAttributes(c.Structure):
        _fields_ = [("size", w.DWORD), ("descriptor", c.c_void_p), ("inherit", w.BOOL)]

    sid = _win_current_sid()
    kernel = c.WinDLL("kernel32", use_last_error=True)
    adv = c.WinDLL("advapi32", use_last_error=True)
    kernel.LocalFree.argtypes, kernel.LocalFree.restype = (c.c_void_p,), c.c_void_p
    convert = adv.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes, convert.restype = (w.LPCWSTR, w.DWORD, c.POINTER(c.c_void_p), c.c_void_p), w.BOOL
    kernel.CreateDirectoryW.argtypes, kernel.CreateDirectoryW.restype = (w.LPCWSTR, c.POINTER(SecurityAttributes)), w.BOOL
    descriptor = c.c_void_p()
    # Elevated Windows accounts may default to group ownership. Set the
    # individual owner at creation, never repair or trust an existing file.
    flags = "OICI" if directory else ""
    acl = f"O:{sid}D:P(A;{flags};FA;;;{sid})(A;{flags};FA;;;SY)"
    if not convert(acl, 1, c.byref(descriptor), None):
        raise c.WinError(c.get_last_error())
    try:
        security = SecurityAttributes(c.sizeof(SecurityAttributes), descriptor, False)
        if not directory:
            import msvcrt
            create = kernel.CreateFileW
            create.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, c.POINTER(SecurityAttributes),
                               w.DWORD, w.DWORD, w.HANDLE)
            create.restype = w.HANDLE
            handle = create(str(path), 0x40000000, 0, c.byref(security), 1, 0x80, None)
            if handle == w.HANDLE(-1).value:
                raise c.WinError(c.get_last_error())
            try:
                return msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
            except OSError:
                kernel.CloseHandle(w.HANDLE(handle))
                raise
        if not kernel.CreateDirectoryW(str(path), c.byref(security)):
            error = c.get_last_error()
            if error != 183:
                raise c.WinError(error)
    finally:
        kernel.LocalFree(descriptor)


def _win_verify_private(path, *, directory):
    """Fail closed for existing paths; never change an existing ACL in-place."""
    import ctypes as c
    from ctypes import wintypes as w

    class AclInfo(c.Structure):
        _fields_ = [("count", w.DWORD), ("bytes_used", w.DWORD), ("bytes_free", w.DWORD)]

    class AceHeader(c.Structure):
        _fields_ = [("kind", w.BYTE), ("flags", w.BYTE), ("size", w.WORD)]

    adv = c.WinDLL("advapi32", use_last_error=True)
    kernel = c.WinDLL("kernel32", use_last_error=True)
    p = c.c_void_p
    kernel.LocalFree.argtypes, kernel.LocalFree.restype = (p,), p
    named = adv.GetNamedSecurityInfoW
    named.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, c.POINTER(p), p, c.POINTER(p), p, c.POINTER(p))
    named.restype = w.DWORD
    ctrl = adv.GetSecurityDescriptorControl
    ctrl.argtypes, ctrl.restype = (p, c.POINTER(w.WORD), c.POINTER(w.DWORD)), w.BOOL
    info = adv.GetAclInformation
    info.argtypes, info.restype = (p, p, w.DWORD, w.DWORD), w.BOOL
    ace = adv.GetAce
    ace.argtypes, ace.restype = (p, w.DWORD, c.POINTER(p)), w.BOOL
    to_sid = adv.ConvertSidToStringSidW
    to_sid.argtypes, to_sid.restype = (p, c.POINTER(w.LPWSTR)), w.BOOL

    def sid_text(address):
        out = w.LPWSTR()
        if not to_sid(address, c.byref(out)):
            raise PermissionError("Cannot verify private terminal spool SID")
        try:
            return out.value
        finally:
            kernel.LocalFree(c.cast(out, p))

    owner, dacl, desc = p(), p(), p()
    error = named(str(path), 1, 5, c.byref(owner), None, c.byref(dacl), None, c.byref(desc))
    if error in (2, 3):
        raise FileNotFoundError(path)
    if error:
        raise PermissionError("Cannot verify private terminal spool ACL")
    try:
        current = _win_current_sid()
        supported = {current, "S-1-5-18"}  # current Windows user and LocalSystem only
        flags, rev, stats = w.WORD(), w.DWORD(), AclInfo()
        if (not owner or sid_text(owner) not in supported or not dacl
                or not ctrl(desc, c.byref(flags), c.byref(rev))
                or (directory and not flags.value & 0x1000)  # SE_DACL_PROTECTED
                or not info(dacl, c.byref(stats), c.sizeof(stats), 2)
                or not 1 <= stats.count <= 2):
            raise PermissionError("Terminal spool ACL is not private")
        for index in range(stats.count):
            entry = p()
            if not ace(dacl, index, c.byref(entry)):
                raise PermissionError("Cannot verify private terminal spool ACE")
            header = AceHeader.from_address(entry.value)
            # Only plain access-allowed ACEs; inherited entries are expected
            # on files, but an inherited/unprotected directory is unsupported.
            if (header.kind != 0 or header.size < 16 or header.flags & ~(0x3 | (0 if directory else 0x10))
                    or sid_text(p(entry.value + 8)) not in supported):
                raise PermissionError("Terminal spool ACL allows an unsupported principal")
    finally:
        kernel.LocalFree(desc)


def _safe_type(path, directory=False):
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    flags = getattr(info, "st_file_attributes", 0)
    if not expected(info.st_mode) or flags & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
        raise ValueError("Unsafe terminal spool filesystem entry")
    if os.name == "nt":
        _win_verify_private(path, directory=directory)
    elif info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError("Terminal spool is not private")


def _publish_no_replace(source, target):
    if os.name == "nt":
        import ctypes as c
        from ctypes import wintypes as w
        kernel = c.WinDLL("kernel32", use_last_error=True)
        kernel.MoveFileExW.argtypes, kernel.MoveFileExW.restype = (w.LPCWSTR, w.LPCWSTR, w.DWORD), w.BOOL
        if not kernel.MoveFileExW(str(source), str(target), 0x8):  # WRITE_THROUGH; no replace
            error = c.get_last_error()
            if error in (80, 183):
                raise FileExistsError(target)
            raise c.WinError(error)
    else:
        os.link(source, target)
        source.unlink()
        fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class ReceiptSpool:
    def __init__(self, db):
        attempts = Path(db).resolve().parent / "dsh-attempts"
        self.path = attempts / ".terminal-returns-v1"

    def _guard_attempt_root(self):
        root = self.path.parent.lstat()
        if (not stat.S_ISDIR(root.st_mode) or getattr(root, "st_file_attributes", 0)
                & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
            raise ValueError("Unsafe attempt artifact directory")

    def ensure_private(self):
        self.path.parent.mkdir(exist_ok=True)
        self._guard_attempt_root()
        if not self.path.exists():
            if os.name == "nt":
                _win_private_dir(self.path)
            else:
                self.path.mkdir(mode=0o700, exist_ok=True)
        _safe_type(self.path, directory=True)

    def _guard_spool(self):
        self._guard_attempt_root()
        _safe_type(self.path, directory=True)

    def _read(self, path, request):
        _safe_type(path)
        with path.open("rb") as stream:
            encoded = stream.read(MAX_BYTES + 65537)
        if len(encoded) > MAX_BYTES + 65536:
            raise ValueError("Encoded terminal return exceeds the artifact budget")
        decoded = _win_protect(encoded, decrypt=True) if os.name == "nt" else encoded
        if len(decoded) > MAX_BYTES:
            raise ValueError("Decoded terminal return exceeds the artifact budget")
        try:
            return validate(json.loads(decoded), expected_request=request)
        except (TypeError, RecursionError, UnicodeError) as exc:
            raise ValueError("Malformed terminal artifact") from exc

    def write(self, document):
        validate(document)
        self.ensure_private()
        request = document["request_id"]
        target = self.path / (request + PENDING)
        for existing in (target, *(self.path / (request + suffix) for suffix in FINISH.values())):
            try:
                stored = self._read(existing, request)
            except FileNotFoundError:
                continue
            if _json_bytes(stored) != _json_bytes(document):
                raise ValueError("Conflicting terminal artifact for the same request")
            return existing
        data = _json_bytes(document)
        encoded = _win_protect(data) if os.name == "nt" else data
        descriptor, name = private_temp(self.path, ".return-")
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                _publish_no_replace(temporary, target)
            except FileExistsError:
                if _json_bytes(self._read(target, request)) != data:
                    raise ValueError("Conflicting terminal artifact for the same request") from None
            return target
        finally:
            temporary.unlink(missing_ok=True)

    def read(self, request):
        request = canonical_id(request)
        self._guard_spool()
        return self._read(self.path / (request + PENDING), request)

    def pending(self, limit=8, after=""):
        """Return bounded work; rotate past a contended/corrupt request on next tick."""
        if type(limit) is not int or not 1 <= limit <= 128:
            raise ValueError("Invalid spool batch limit")
        if not self.path.exists():
            return []
        self._guard_spool()
        ids = sorted(match.group(1) for path in self.path.iterdir()
                     if (match := _NAME.fullmatch(path.name)) and _valid_id(match.group(1)))
        return ([req for req in ids if req > after] + [req for req in ids if req <= after])[:limit]

    def acknowledge(self, request, status, expected_digest=None):
        """Caller must already have a durable matching native operation receipt."""
        if status not in FINISH:
            raise ValueError("Terminal acknowledgment requires a durable decision")
        request = canonical_id(request)
        self._guard_spool()
        pending = self.path / (request + PENDING)
        target = self.path / (request + FINISH[status])
        for disposition, suffix in FINISH.items():
            if disposition != status and (self.path / (request + suffix)).exists():
                raise ValueError("Conflicting archived terminal disposition")
        if expected_digest is not None and artifact_digest(self._read(pending, request)) != expected_digest:
            raise ValueError("Pending terminal artifact differs from its committed receipt")
        try:
            _publish_no_replace(pending, target)
        except FileExistsError:
            # A publisher can finish a no-replace to pending immediately
            # after our earlier pending was first archived. Only this
            # singleton owner retires pending; publishers cannot replace it
            # or the archived file. Re-authenticate the two exact copies and
            # never overwrite the archive or hide a conflicting observation.
            known = self._read(target, request)
            duplicate = self._read(pending, request)
            digest = artifact_digest(duplicate)
            if (expected_digest is None or digest != expected_digest
                    or artifact_digest(known) != digest):
                raise ValueError("Conflicting archived terminal artifact") from None
            pending.unlink()

    def quarantine(self, request, reason="corrupt_or_rejected"):
        """Move an audited corrupt/rejected pending receipt out of the active spool non-destructively."""
        request = canonical_id(request)
        self._guard_spool()
        pending = self.path / (request + PENDING)
        if not pending.exists():
            return None
        target = self.path / (request + ".quarantine")
        if target.exists():
            suffix = hashlib.sha256(f"{request}:{reason}:{time.time()}".encode("utf-8")).hexdigest()[:8]
            target = self.path / (request + f".{suffix}.quarantine")
        _publish_no_replace(pending, target)
        return target


def _valid_id(value):
    try:
        canonical_id(value)
        return True
    except ValueError:
        return False
