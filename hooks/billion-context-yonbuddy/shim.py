"""Loopback TCP forwarder between bili and the yonbuddy relay.

The relay resets bili's own outbound connections, but answers a plain TCP
forwarder. The forwarder reads its target port from shim.json on every
connection, so the guard can follow the relay's per-launch random port without
restarting anything.
"""

import json
import os
import socket
import sys
import threading
import time

STATE_DIR = os.path.join(os.environ.get("LOCALAPPDATA", ""), "YonClaw", "billion-context")
TARGET_FILE = os.path.join(STATE_DIR, "shim.json")
LOG_PATH = os.path.join(STATE_DIR, "shim.log")
LISTEN_PORT = 18791


def log(message):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as handle:
            handle.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), message))
    except OSError:
        pass


def target_port():
    try:
        with open(TARGET_FILE, "r", encoding="utf-8") as handle:
            port = int(json.load(handle).get("port") or 0)
        return port or None
    except (OSError, ValueError, TypeError):
        return None


def pump(src, dst):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def handle(client):
    port = target_port()
    if not port:
        log("no target port in shim.json - dropping connection")
        client.close()
        return
    try:
        upstream = socket.create_connection(("127.0.0.1", port), timeout=15)
    except OSError as error:
        log("connect 127.0.0.1:%d failed: %s" % (port, error))
        client.close()
        return
    client.settimeout(None)
    upstream.settimeout(None)
    threading.Thread(target=pump, args=(client, upstream), daemon=True).start()
    pump(upstream, client)
    client.close()
    upstream.close()


def main():
    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", LISTEN_PORT))
    server.listen(128)
    log("forwarder listening on %d" % LISTEN_PORT)
    while True:
        try:
            client, _ = server.accept()
        except OSError as error:
            log("accept failed: %s" % error)
            time.sleep(0.2)
            continue
        threading.Thread(target=handle, args=(client,), daemon=True).start()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:  # noqa: BLE001 - log why the forwarder died
        log("forwarder died: %s: %s" % (type(error).__name__, error))
        raise
