"""Windows local typed pause transport; not an independently launched server.

The existing DSH singleton embeds it with a fixed queue allowlist. No network,
ambient app role, caller-supplied principal, raw command or database path goes
over the pipe. Importing the module never activates a route.
"""
from dataclasses import asdict
import ctypes
from ctypes import wintypes
import json
import os
import sys
from threading import Event, Lock, Thread
import time
import uuid

from ledger_commands import CommandAuthority, CommandResult, LedgerCommand, LedgerCommandExecutor
from ledger_pause_route import (PROTOCOL, PauseRouteError, Route, install_route,
                                operation_uuid, pause_connection_setup, read_route)
from ledger_task_commands import _INTAKE_FIELDS, build_intake_handler, build_task_handlers
from process_identity import identity_exited, observe_process

_MAX_FRAME = 24576
_OWNERS = set()
_OWNER_LOCK = Lock()
_CLIENT_ACCESS = 0x100103  # SYNCHRONIZE, FILE_WRITE_ATTRIBUTES, WRITE_DATA, READ_DATA.
_PIPE_DACL_ACCESS = 0x12019b  # Windows pipe access check also requires generic metadata/read-control.


class _ImpersonationLost(RuntimeError):
    pass


def _win():
    if sys.platform != "win32":
        raise PauseRouteError("owner_transport_unsupported")
    try:
        import pywintypes
        import win32api
        import win32file
        import win32pipe
        import win32security
    except ImportError as exc:
        raise PauseRouteError("owner_win32_dependency_unavailable") from exc
    return pywintypes, win32api, win32file, win32pipe, win32security


def _sid(security, token):
    try:
        return security.GetTokenInformation(token, security.TokenUser)[0]
    finally:
        token.Close()


def _current_sid(api, security):
    return _sid(security, security.OpenProcessToken(api.GetCurrentProcess(), 0x8))


def _acl(aw, security, sid):
    dacl = security.ACL()
    # No FILE_CREATE_PIPE_INSTANCE (the same bit as FILE_APPEND_DATA).
    dacl.AddAccessAllowedAce(security.ACL_REVISION, _PIPE_DACL_ACCESS, sid)
    sd = security.SECURITY_DESCRIPTOR()
    sd.SetSecurityDescriptorDacl(True, dacl, False)
    attr = aw.SECURITY_ATTRIBUTES()
    attr.SECURITY_DESCRIPTOR = sd
    attr.bInheritHandle = False
    return attr


def _peer_sid(api, security, handle):
    # Call AFTER a bounded read to use this message's impersonation context.
    security.ImpersonateNamedPipeClient(handle)
    try:
        return _sid(security, security.OpenThreadToken(api.GetCurrentThread(), 0x8, True))
    finally:
        try:
            security.RevertToSelf()
        except Exception as exc:
            raise _ImpersonationLost() from exc


def _kernel_server_pid(handle):
    fn = ctypes.WinDLL("kernel32", use_last_error=True).GetNamedPipeServerProcessId
    fn.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG))
    fn.restype = wintypes.BOOL
    pid = wintypes.ULONG()
    if not fn(int(handle), ctypes.byref(pid)):
        raise ctypes.WinError(ctypes.get_last_error())
    return pid.value


def _frame(value):
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if not 0 < len(data) <= _MAX_FRAME:
        raise ValueError("Invalid pause IPC frame size")
    return data


def _read(file_api, pipe_api, handle, wait, stopping=None):
    until = time.monotonic() + wait
    while True:
        _, _, count = pipe_api.PeekNamedPipe(handle, 0)
        if count:
            if count > _MAX_FRAME:
                raise ValueError("Invalid pause IPC frame size")
            status, data = file_api.ReadFile(handle, count)
            if status != 0 or len(data) != count:
                raise ValueError("Incomplete pause IPC frame")
            return data
        if time.monotonic() >= until or (stopping is not None and stopping.is_set()):
            raise TimeoutError("No pause IPC frame")
        time.sleep(0.005)


def _send(file_api, handle, data):
    status, written = file_api.WriteFile(handle, data)
    if status != 0 or written != len(data):
        raise OSError("Incomplete pause IPC write")


def _parse_request(blob, route):
    req = json.loads(blob)
    if not isinstance(req, dict):
        raise ValueError("Invalid pause IPC request")
    if type(req.get("protocol")) is not int or req["protocol"] != PROTOCOL or req.get("epoch") != route.epoch:
        raise ValueError("Incompatible pause IPC request")
    if not operation_uuid(req.get("operation_id")) or not operation_uuid(req.get("task_id")):
        raise ValueError("Invalid pause IPC identity")
    base = {"protocol", "epoch", "operation_id", "task_id"}
    if req.get('action') == 'add_item':
        if (set(req) != base | {'action', 'expected_goal_revision', 'expected_plan_revision', 'params'}
                or not isinstance(req['params'], dict) or set(req['params']) != _INTAKE_FIELDS
                or type(req['expected_goal_revision']) is not int or req['expected_goal_revision'] < 1
                or type(req['expected_plan_revision']) is not int or req['expected_plan_revision'] < 0):
            raise ValueError('Exact intake operation and revision required')
        return req
    required = base | {'paused', 'expected_pause_seq'}
    if not required <= set(req) <= required | {'actor', 'reason'}:
        raise ValueError('Invalid pause IPC request')
    if type(req["paused"]) is not bool or type(req["expected_pause_seq"]) is not int or req["expected_pause_seq"] < 0:
        raise ValueError("Expected pause sequence and requested flag are required")
    return req


class PauseOwner:
    def __init__(self, store, owner_guard, task_ids, intake_task_ids):
        self._store = store
        self._guard = owner_guard
        self._stop = Event()
        self._closed = False
        self._thread = None
        self._handle = None
        self._writer = None
        self._win = _win()
        aw, api, _, pipe, security = self._win
        self._sid = _current_sid(api, security)
        principal = security.ConvertSidToStringSid(self._sid)
        self._authority = CommandAuthority(principal, "authorized_local_pause", task_ids)
        self._intake = CommandAuthority(principal, 'authorized_local_intake', intake_task_ids)
        pid = os.getpid()
        process = observe_process(pid)
        if process["state"] != "live" or not process["identity"] or not self._guard():
            raise PauseRouteError("owner_identity_unavailable")
        self._route = Route(PROTOCOL, str(uuid.uuid4()), pid, process["identity"])
        self.handler = build_task_handlers(store, allow_pause=self._can_pause,
                                           allow_heartbeat=lambda *_: False)["task_pause"]
        self.handlers = {'task_pause': self.handler}
        if intake_task_ids:
            self.handlers['task_add_item'] = build_intake_handler(store, authorize=self._can_append)
        self.setup = lambda con: pause_connection_setup(con, self._route.epoch)

    def start(self, writer, *, permit_first_fence=False, before_serve=None):
        """Embed this one adapter into the existing singleton's command writer."""
        if (self._closed or self._writer is not None or type(permit_first_fence) is not bool
                or (before_serve is not None and not callable(before_serve))
                or not isinstance(writer, LedgerCommandExecutor)
                or not all(writer.owns_handler(self._store.db, kind, fn, self.setup, self._guard)
                           for kind, fn in self.handlers.items())
                or not self._guard()):
            raise PauseRouteError("owner_writer_binding_invalid")
        aw, _, _, pipe, security = self._win
        # FILE_FLAG_FIRST_PIPE_INSTANCE, PIPE_READMODE_MESSAGE /
        # PIPE_TYPE_MESSAGE / PIPE_NOWAIT / PIPE_REJECT_REMOTE_CLIENTS.
        self._handle = pipe.CreateNamedPipe(self._route.pipe_name, 0x3 | 0x80000,
                                            0x2 | 0x4 | 0x1 | 0x8,
                                            1, _MAX_FRAME * 2, _MAX_FRAME * 2, 50,
                                            _acl(aw, security, self._sid))
        try:
            # Do not publish the pipe until its real OS instance and writer
            # exist. If a replacement cannot open it, the old marker stays
            # required and affordances fail closed rather than bypassing it.
            install_route(self._store.db, self._route, owner_guard=self._guard,
                          permit_first_fence=permit_first_fence,
                          connection_setup=writer.setup_owner_connection,
                          require_previous=lambda old: (old.pid == self._route.pid
                                                        and old.process_identity == self._route.process_identity)
                          or identity_exited(old.process_identity, old.pid, observe_process(old.pid)))
            if before_serve is not None:
                # Optional trusted rollout attestation under the same singleton
                # before this pipe will take a client's first command.
                before_serve()
            self._writer = writer
            self._thread = Thread(target=self._serve, name="ledger-pause-ipc", daemon=True)
            self._thread.start()
        except BaseException:
            self._handle.Close()
            self._handle = None
            raise

    def _can_pause(self, con, authority, command):
        # Decision inside the same writer transaction, including allowlist and
        # exact route epoch; a retired process cannot mutate after handoff.
        return (not self._stop.is_set() and authority == self._authority
                and command.task_id in self._authority.task_ids
                and read_route(con) == self._route)

    def _can_append(self, con, authority, command):
        return (not self._stop.is_set() and authority == self._intake
                and command.task_id in self._intake.task_ids and read_route(con) == self._route)

    def _serve(self):
        aw, api, file, pipe, security = self._win
        while not self._stop.is_set():
            try:
                state = pipe.ConnectNamedPipe(self._handle, None)
                # On a nonblocking pipe: ERROR_PIPE_LISTENING before first
                # client; ERROR_PIPE_CONNECTED is a normal first-client race.
                if state not in (None, 0, 535):
                    self._stop.wait(0.02)
                    continue
            except aw.error as exc:
                if exc.winerror != 535:
                    if exc.winerror not in (232, 536):
                        self._stop.set()
                        break
                    if exc.winerror == 232:
                        try:
                            pipe.DisconnectNamedPipe(self._handle)
                        except aw.error:
                            pass
                    self._stop.wait(0.02)
                    continue
            try:
                blob = _read(file, pipe, self._handle, 0.5, self._stop)
                if _peer_sid(api, security, self._handle) != self._sid or not self._guard():
                    continue
                req = _parse_request(blob, self._route)
                if req.get('action') == 'add_item':
                    cmd = LedgerCommand('task_add_item', req['operation_id'], req['task_id'], params=req['params'],
                                        expected_goal_revision=req['expected_goal_revision'],
                                        expected_plan_revision=req['expected_plan_revision'])
                    result = self._writer.submit(cmd, self._intake, wait=0.4)
                else:
                    cmd = LedgerCommand("task_pause", req["operation_id"], req["task_id"],
                                        params={key: req[key] for key in ("paused", "expected_pause_seq", "actor", "reason") if key in req})
                    result = self._writer.submit(cmd, self._authority, wait=0.4)
                if self._stop.is_set():
                    continue
                _send(file, self._handle, _frame(asdict(result)))
                # An immediate DisconnectNamedPipe can discard unread reply.
                # Reader ACK is transport-only, not a business receipt.
                _read(file, pipe, self._handle, 0.4, self._stop)
            except _ImpersonationLost:
                # Stop this thread, never accept another request or enter a
                # writer with unrecovered/ambiguous impersonation context.
                self._stop.set()
            except (aw.error, OSError, ValueError, RecursionError):
                pass
            finally:
                try:
                    pipe.DisconnectNamedPipe(self._handle)
                except aw.error:
                    pass

    def close(self):
        with _OWNER_LOCK:
            if self._closed:
                return
            self._closed = True
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        if self._handle is not None:
            self._handle.Close()
        # If ownership/drain is uncertain, retain the registration fail-closed.
        if self._thread is None or not self._thread.is_alive():
            with _OWNER_LOCK:
                _OWNERS.remove(self._store.db)


def prepare_pause_owner(store, *, owner_guard, allowed_task_ids, intake_task_ids=()):
    """Call only inside the established, still-held DSH singleton context.

    First-time activation additionally needs verified maintenance/exclusion;
    this library never self-starts or negotiates wider authority.
    """
    if not callable(owner_guard) or not owner_guard():
        raise PauseRouteError("owner_not_current")
    task_ids = frozenset(allowed_task_ids)
    intake_task_ids = frozenset(intake_task_ids)
    if not task_ids or not all(operation_uuid(t) for t in task_ids | intake_task_ids):
        raise PauseRouteError("explicit_authorized_queue_scope_required")
    with _OWNER_LOCK:
        if store.db in _OWNERS:
            raise PauseRouteError("owner_route_already_active")
        _OWNERS.add(store.db)
    try:
        return PauseOwner(store, owner_guard, task_ids, intake_task_ids)
    except BaseException:
        with _OWNER_LOCK:
            _OWNERS.remove(store.db)
        raise


def submit_pause(route, task_id, paused, *, expected_pause_seq, transition_id, actor=None, reason=None):
    req = {"protocol": PROTOCOL, "epoch": route.epoch, "operation_id": transition_id,
           "task_id": task_id, "paused": paused, "expected_pause_seq": expected_pause_seq}
    req.update({k: v for k, v in {'actor': actor, 'reason': reason}.items() if v is not None})
    return _submit(route, req, transition_id, 'exact_pause_operation_and_sequence_required')


def submit_intake(route, task_id, *, operation_id, expected_goal_revision, expected_plan_revision, params):
    req = {'protocol': PROTOCOL, 'epoch': route.epoch, 'operation_id': operation_id,
           'task_id': task_id, 'action': 'add_item', 'expected_goal_revision': expected_goal_revision,
           'expected_plan_revision': expected_plan_revision, 'params': params}
    return _submit(route, req, operation_id, 'exact_intake_operation_and_revision_required')


def _submit(route, req, transition_id, identity_error):
    try:
        data = _frame(req)
        _parse_request(data, route)
    except (ValueError, TypeError, RecursionError) as exc:
        raise PauseRouteError(identity_error) from exc
    aw, _, file, pipe, _ = _win()
    handle = None
    sent = False
    try:
        # No arbitrary address from callers. OS-only local named pipe, bounded
        # connect jitter, actual server PID+creation bound to committed route.
        finish = time.monotonic() + 0.6
        while True:
            try:
                handle = file.CreateFile(route.pipe_name, _CLIENT_ACCESS, 0, None, 3,
                                         0x100000 | 0x10000, None)
                break
            except aw.error as exc:
                if exc.winerror not in (2, 231) or time.monotonic() >= finish:
                    raise
                time.sleep(0.025)
        pid = _kernel_server_pid(handle)
        observation = observe_process(pid)
        if (pid != route.pid or observation["state"] != "live"
                or observation["identity"] != route.process_identity):
            raise PauseRouteError("owner_identity_mismatch")
        pipe.SetNamedPipeHandleState(handle, 0x2, None, None)  # read message mode
        # A partial transport write must be considered possibly delivered.
        sent = True
        _send(file, handle, data)
        doc = json.loads(_read(file, pipe, handle, 1.4))
        res = CommandResult(**doc)
        if res.operation_id != transition_id:
            raise ValueError("Pause receipt did not match operation identity")
        # This one-byte transport cleanup must not hide a real durable result.
        try:
            _send(file, handle, b"1")
        except (aw.error, OSError):
            pass
        return res
    except (aw.error, OSError, ValueError, TypeError, RecursionError) as exc:
        raise PauseRouteError("owner_ack_unknown" if sent else "owner_transport_unavailable",
                              transition_id) from exc
    finally:
        if handle is not None:
            handle.Close()
