"""Route yonbuddy model traffic through a billion-context (bili) proxy.

yonbuddy runs on a Codex app-server whose config.toml is owned by the
YonyouBridge host: it is rewritten on every launch and the local relay port
changes each time. This guard owns three things:

1. A bili lane on a fixed local port, restarted if it dies or stalls.
2. A loopback TCP shim in front of the relay. The relay resets bili's own
   outbound connections (verified: direct bili -> relay gives ECONNRESET while
   bili -> plain TCP forwarder -> relay answers 401), so bili always talks to
   the shim (shim.py, a separate process) and the shim talks to the current
   relay port.
3. The [model_providers.yy-relay].base_url line, rewritten to
   http://127.0.0.1:<BILI_PORT>/bili/http://127.0.0.1:<SHIM_PORT>/v1 whenever
   the host rewrites the file, and unwrapped again if the lane is unhealthy. A
   dead proxy therefore degrades to the direct relay instead of breaking the
   model connection.

The lane keeps its own sessions directory and logfile: user sessions are large
enough that sharing the default store with another busy lane starves bili's
event loop (bili's own #4762/#4528 warnings), and a stalled lane stops
listening. A lane that stays unhealthy while its process is alive is killed and
restarted instead of being trusted forever.

Commands: run with no argument to supervise, or `status`, `disable`, `enable`.
"""

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request

BILI_PORT = 18790
SHIM_PORT = 18791
BILI_BASE = "http://127.0.0.1:%d" % BILI_PORT
BILI_PREFIX = BILI_BASE + "/bili/"
SHIM_URL = "http://127.0.0.1:%d/v1" % SHIM_PORT
SECTION = "[model_providers.yy-relay]"
CONTEXT_WINDOW = 240000
POLL_SECONDS = 0.01
HEALTH_SECONDS = 10.0
RESPAWN_SECONDS = 20.0
UNHEALTHY_KILLS = 3

APPDATA = os.environ.get("APPDATA", "")
LOCALAPPDATA = os.environ.get("LOCALAPPDATA", "")
CODEX_CONFIG = os.path.join(APPDATA, "yonyou-bridge", "codex-home", "config.toml")
STATE_DIR = os.path.join(LOCALAPPDATA, "YonClaw", "billion-context")
BILI_CONFIG = os.path.join(STATE_DIR, "bili.json")
RELAY_FILE = os.path.join(STATE_DIR, "relay.json")
SHIM_FILE = os.path.join(STATE_DIR, "shim.json")
DISABLED_FLAG = os.path.join(STATE_DIR, "disabled")
LOG_PATH = os.path.join(STATE_DIR, "guard.log")
SESSIONS_DIR = os.path.join(STATE_DIR, "sessions")
BILI_LOG = os.path.join(STATE_DIR, "bili.log")
SHIM_PY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shim.py")
NODE = shutil.which("node") or r"C:\Program Files\nodejs\node.exe"
BILI_JS = os.path.join(APPDATA, "npm", "node_modules", "billion-context", "dist", "index.js")

_healthy = False
_proxy = None
_shim = None
_foreign_pid = None
_failures = 0
_last_state = None
_last_start = 0.0
_relay_url = None
_lock = threading.Lock()


def log(message):
    os.makedirs(STATE_DIR, exist_ok=True)
    line = "%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), message)
    with open(LOG_PATH, "a", encoding="utf-8") as handle:
        handle.write(line)


def health(timeout=2.0):
    try:
        request = urllib.request.Request(BILI_BASE + "/__bili/health", headers={"Connection": "close"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception:
        return None


def disabled():
    return os.path.exists(DISABLED_FLAG)


def relay_port():
    url = _relay_url or ""
    match = re.search(r"127\.0\.0\.1:(\d+)", url)
    return int(match.group(1)) if match else None


def record_relay(url):
    global _relay_url
    if not url or url == _relay_url:
        return
    _relay_url = url
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(RELAY_FILE, "w", encoding="utf-8") as handle:
        json.dump({"url": url}, handle)
    write_shim_target()
    log("relay seen: %s" % url)


def load_relay():
    global _relay_url
    if _relay_url:
        return
    try:
        with open(RELAY_FILE, "r", encoding="utf-8") as handle:
            record_relay(json.load(handle).get("url"))
    except (OSError, ValueError):
        return


def write_shim_target():
    port = relay_port()
    if not port:
        return
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(SHIM_FILE, "w", encoding="utf-8") as handle:
        json.dump({"port": port}, handle)


def port_open(port, probe_timeout=0.3):
    probe = socket.socket()
    probe.settimeout(probe_timeout)
    try:
        return probe.connect_ex(("127.0.0.1", port)) == 0
    finally:
        probe.close()


def shim_ready():
    return port_open(SHIM_PORT)


def start_shim():
    global _shim
    if not os.path.exists(SHIM_PY):
        log("shim.py missing: %s" % SHIM_PY)
        return
    if shim_ready():
        return
    if _shim is not None and _shim.poll() is None:
        return
    if port_open(SHIM_PORT):
        return
    flags = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS if os.name == "nt" else 0
    _shim = subprocess.Popen(
        [sys.executable, SHIM_PY],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=STATE_DIR,
        creationflags=flags,
        close_fds=True,
    )
    log("started forwarder pid=%d on port %d" % (_shim.pid, SHIM_PORT))


def start_proxy():
    global _proxy, _last_start, _failures, _foreign_pid
    if disabled():
        return
    if _proxy is not None and _proxy.poll() is None:
        if _failures >= UNHEALTHY_KILLS:
            log("bili alive but unhealthy for %d checks - killing pid=%d" % (_failures, _proxy.pid))
            try:
                _proxy.kill()
            except OSError:
                pass
            _proxy = None
            _failures = 0
            _last_start = 0.0
            wait_port_free()
            return start_proxy()
        return
    if health(2.0):
        return
    if port_open(BILI_PORT):
        if _failures >= UNHEALTHY_KILLS and _foreign_pid:
            log("killing adopted stalled lane pid=%d" % _foreign_pid)
            try:
                os.kill(_foreign_pid, 9)
            except OSError as error:
                log("kill %d failed: %s" % (_foreign_pid, error))
            _foreign_pid = None
            _failures = 0
            wait_port_free()
            return
        log("port %d busy with a silent instance - waiting for it to go away" % BILI_PORT)
        return
    if time.time() - _last_start < RESPAWN_SECONDS:
        return
    if not os.path.exists(BILI_JS):
        log("bili entrypoint missing: %s" % BILI_JS)
        return
    _last_start = time.time()
    os.makedirs(SESSIONS_DIR, exist_ok=True)
    env = dict(os.environ)
    env["BILI_SESSIONS_DIR"] = SESSIONS_DIR
    env["ACP_LOG_FILE"] = BILI_LOG
    flags = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS if os.name == "nt" else 0
    _proxy = subprocess.Popen(
        [NODE, BILI_JS, "start", "--host", "127.0.0.1", "--port", str(BILI_PORT), "--config", BILI_CONFIG],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        creationflags=flags,
        close_fds=True,
    )
    log("started bili lane pid=%d on port %d" % (_proxy.pid, BILI_PORT))


def wait_port_free(seconds=8.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if not port_open(BILI_PORT):
            return True
        time.sleep(0.25)
    log("port %d still busy after %.0fs" % (BILI_PORT, seconds))
    return False


def ensure_bili_config():
    os.makedirs(STATE_DIR, exist_ok=True)
    template = {
        "port": BILI_PORT,
        "host": "127.0.0.1",
        "compress": {
            "modelContextLimit": CONTEXT_WINDOW,
            "maxContextLimit": "65%",
            "emergencyThresholdPercent": "90%",
        },
    }
    current = None
    try:
        with open(BILI_CONFIG, "r", encoding="utf-8") as handle:
            current = json.load(handle)
    except (OSError, ValueError):
        current = None
    if current and current.get("compress", {}).get("modelContextLimit") == CONTEXT_WINDOW:
        return
    with open(BILI_CONFIG, "w", encoding="utf-8") as handle:
        json.dump(template, handle, indent=2)
    log("wrote bili config with window %d" % CONTEXT_WINDOW)


def read_config():
    try:
        with open(CODEX_CONFIG, "r", encoding="utf-8", newline="") as handle:
            return handle.read()
    except OSError:
        return None


def parse_base_url(text):
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("base_url") and '"' in stripped:
            return stripped.split('"')[1]
    return ""


def rewrite(text, target):
    """Point the yy-relay base_url at `target`, preserving every other byte."""
    in_section = False
    result = []
    changed = False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_section = stripped == SECTION
            result.append(line)
            continue
        if in_section and stripped.startswith("base_url"):
            match = re.match(r'^(\s*base_url\s*=\s*")([^"]*)(".*)$', line, re.S)
            if match and match.group(2) != target:
                changed = True
                line = match.group(1) + target + match.group(3)
        result.append(line)
    return "".join(result), changed


def write_atomic(text):
    os.makedirs(os.path.dirname(CODEX_CONFIG), exist_ok=True)
    tmp = CODEX_CONFIG + ".bili-guard.tmp"
    last_error = None
    for _ in range(5):
        try:
            with open(tmp, "w", encoding="utf-8", newline="") as handle:
                handle.write(text)
            os.replace(tmp, CODEX_CONFIG)
            return True
        except OSError as error:
            last_error = error
            time.sleep(0.02)
    log("config.toml write failed: %s" % last_error)
    return False


def reconcile(force_health=False):
    global _healthy, _last_state, _failures, _foreign_pid
    if force_health:
        info = health()
        healthy_now = bool(info and info.get("ok"))
        _failures = 0 if healthy_now else _failures + 1
        if healthy_now and _proxy is None and _foreign_pid != info.get("pid"):
            _foreign_pid = info.get("pid")
            log("adopted running lane pid=%s (not started by this guard)" % _foreign_pid)
        if healthy_now and _healthy is not True:
            _healthy = True
            log("bili healthy: %s" % info.get("version"))
        elif not healthy_now and _healthy is not False:
            _healthy = False
            log("bili unhealthy - falling back to direct relay")

    with _lock:
        text = read_config()
        if text is None:
            return
        current = parse_base_url(text)
        if current and not current.startswith(BILI_PREFIX):
            record_relay(current)
        if not _relay_url:
            load_relay()
        wrap = _healthy and not disabled() and bool(_relay_url) and shim_ready()
        target = BILI_PREFIX + SHIM_URL if wrap else _relay_url
        if not target:
            return
        updated, changed = rewrite(text, target)
        if changed:
            if write_atomic(updated):
                state = "wrapped" if wrap else "direct"
                if state != _last_state:
                    log("config.toml -> %s (%s)" % (state, target))
                    _last_state = state


def stats():
    requests = 0
    last_seen = None
    try:
        with urllib.request.urlopen(BILI_BASE + "/__bili/stats", timeout=1.5) as response:
            data = json.loads(response.read().decode("utf-8"))
        for session in data.get("sessions", []):
            requests += int(session.get("requests") or 0)
            seen = session.get("lastSeen")
            if seen and (last_seen is None or seen > last_seen):
                last_seen = seen
    except Exception:
        pass
    return requests, last_seen


def status():
    info = health()
    load_relay()
    url = parse_base_url(read_config())
    requests, last_seen = stats()
    print(json.dumps({
        "enabled": not disabled(),
        "bili_healthy": bool(info and info.get("ok")),
        "bili_version": (info or {}).get("version"),
        "bili_pid": (info or {}).get("pid"),
        "base_url": url,
        "routed_through_bili": url.startswith(BILI_PREFIX),
        "relay_url": _relay_url,
        "shim_port": SHIM_PORT,
        "shim_ready": shim_ready(),
        "context_window": CONTEXT_WINDOW,
        "bili_requests_seen": requests,
        "bili_last_seen": last_seen,
        "sessions_dir": SESSIONS_DIR,
        "bili_log": BILI_LOG,
        "log": LOG_PATH,
    }, ensure_ascii=False, indent=2))


def set_enabled(enabled):
    os.makedirs(STATE_DIR, exist_ok=True)
    if enabled:
        if os.path.exists(DISABLED_FLAG):
            os.remove(DISABLED_FLAG)
        log("enabled")
    else:
        with open(DISABLED_FLAG, "w", encoding="utf-8") as handle:
            handle.write("1\n")
        log("disabled")
    load_relay()
    text = read_config()
    if text is not None and _relay_url:
        updated, changed = rewrite(text, _relay_url)
        if changed:
            write_atomic(updated)
    status()


def rotate_log():
    try:
        if os.path.getsize(LOG_PATH) > 2 * 1024 * 1024:
            os.replace(LOG_PATH, LOG_PATH + ".1")
    except OSError:
        pass


def main():
    command = sys.argv[1] if len(sys.argv) > 1 else "run"
    if command == "status":
        status()
        return
    if command in ("disable", "enable"):
        set_enabled(command == "enable")
        return

    rotate_log()
    log("guard starting (pid=%d)" % os.getpid())
    ensure_bili_config()
    load_relay()
    write_shim_target()
    start_shim()
    time.sleep(0.5)
    reconcile(force_health=True)
    if not disabled():
        start_proxy()
        time.sleep(1.5)
        reconcile(force_health=True)

    def supervisor():
        while True:
            time.sleep(HEALTH_SECONDS)
            try:
                start_shim()
                start_proxy()
                reconcile(force_health=True)
            except Exception as error:
                log("supervisor error: %s" % error)

    threading.Thread(target=supervisor, daemon=True).start()

    while True:
        try:
            reconcile()
        except Exception as error:
            log("reconcile error: %s" % error)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
