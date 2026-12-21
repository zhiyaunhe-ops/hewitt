"""Probe the relay with the real token: direct, via shim, via bili.

Run this from a shell inside the YonBuddy app so YY_CODEX_TOKEN exists.
Status shapes tell the story:
  - 200/400/401        the hop reaches the relay
  - URLError / reset   the relay refused the peer (see bridge.log)
"""

import json
import os
import sys
import urllib.request

STATE_DIR = os.path.join(os.environ.get("LOCALAPPDATA", ""), "YonClaw", "billion-context")
RELAY_FILE = os.path.join(STATE_DIR, "relay.json")
BILI = "http://127.0.0.1:18790/bili/"
SHIM = "http://127.0.0.1:18791/v1"

TOKEN = os.environ.get("YY_CODEX_TOKEN")
BODY = json.dumps({"model": "deepseek-v4.1-flash", "input": "hi", "stream": False}).encode()
SESSION = "probe-%d" % os.getpid()


def relay_url():
    override = os.environ.get("PROBE_RELAY")
    if override:
        return override.rstrip("/")
    with open(RELAY_FILE, "r", encoding="utf-8") as handle:
        return json.load(handle)["url"].rstrip("/")


def probe(url, label):
    request = urllib.request.Request(
        url + "/responses",
        data=BODY,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer %s" % TOKEN,
            "x-session-id": SESSION,
            "Connection": "close",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            text = response.read(200).decode("utf-8", "replace")
        print("%-10s -> %d %s" % (label, response.status, text[:100]))
    except Exception as error:
        body = ""
        if hasattr(error, "read"):
            try:
                body = error.read(160).decode("utf-8", "replace")
            except Exception:
                body = ""
        print("%-10s -> ERR %s %s" % (label, type(error).__name__, body))


def main():
    if not TOKEN:
        print("no YY_CODEX_TOKEN in this shell - run from inside YonBuddy")
        return 2
    relay = relay_url()
    print("relay:", relay)
    probe(relay, "direct")
    probe(SHIM, "shim")
    probe(BILI + SHIM, "bili+shim")
    return 0


if __name__ == "__main__":
    sys.exit(main())
