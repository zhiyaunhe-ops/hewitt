"""Self-check for guard.py: base_url rewrite, relay parsing, atomic write."""

import importlib.util
import os
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SPEC = importlib.util.spec_from_file_location("guard", os.path.join(HERE, "guard.py"))
guard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(guard)

SAMPLE = """# 由 yonyou-bridge 全量托管
model_provider = "yy-relay"

[model_providers.yy-relay]
name = "yy-relay"
base_url = "http://127.0.0.1:57892/v1"
wire_api = "responses"
env_key = "YY_CODEX_TOKEN"
http_headers = { "X-Trace" = "keep-me" }
"""

WRAPPED = guard.BILI_PREFIX + guard.SHIM_URL


def check(name, condition):
    if not condition:
        raise AssertionError(name)
    print("ok  %s" % name)


def main():
    check("default relay parsed", guard.parse_base_url(SAMPLE) == "http://127.0.0.1:57892/v1")

    wrapped, changed = guard.rewrite(SAMPLE, WRAPPED)
    check("wrap changes the file", changed)
    check("wrap writes the bili prefix", ('base_url = "%s"' % WRAPPED) in wrapped)
    check("wrap keeps other lines", 'http_headers = { "X-Trace" = "keep-me" }' in wrapped)
    check("wrap is idempotent", guard.rewrite(wrapped, WRAPPED) == (wrapped, False))
    check("prefix parses back to the shim", guard.parse_base_url(wrapped).startswith(guard.BILI_PREFIX))

    direct, changed = guard.rewrite(wrapped, "http://127.0.0.1:57892/v1")
    check("unwrap restores the original", direct == SAMPLE and changed)
    check("unwrap on a direct file is a no-op",
          guard.rewrite(SAMPLE, "http://127.0.0.1:57892/v1") == (SAMPLE, False))

    other = SAMPLE.replace("57892", "61200").replace("yy-relay]", "other]")
    check("leaves other provider sections alone", guard.rewrite(other, WRAPPED) == (other, False))

    plain = SAMPLE.replace("base_url", "# base_url")
    check("ignores commented base_url", guard.rewrite(plain, WRAPPED) == (plain, False))

    guard._relay_url = "http://127.0.0.1:61200/v1"
    check("relay port extracted", guard.relay_port() == 61200)
    guard._relay_url = None
    check("no relay means no port", guard.relay_port() is None)

    with tempfile.TemporaryDirectory() as tmp:
        target = os.path.join(tmp, "config.toml")
        original = guard.CODEX_CONFIG
        guard.CODEX_CONFIG = target
        try:
            with open(target, "w", encoding="utf-8", newline="") as handle:
                handle.write(SAMPLE)
            text, _ = guard.rewrite(guard.read_config(), WRAPPED)
            check("atomic write succeeds", guard.write_atomic(text))
            check("atomic write lands", guard.read_config() == text)
            check("no temp file left", not os.path.exists(target + ".bili-guard.tmp"))
        finally:
            guard.CODEX_CONFIG = original

    check("context window is 240k", guard.CONTEXT_WINDOW == 240000)
    check("shim is not the bili port", guard.SHIM_PORT != guard.BILI_PORT)


if __name__ == "__main__":
    main()
    print("all checks passed")
