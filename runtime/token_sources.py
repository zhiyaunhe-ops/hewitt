#!/usr/bin/env python3
"""Discover local AI harness token-usage stores dynamically by file/schema signature.

Never hardcodes a single session subfolder: walks configured/default user & app data
roots with pruning, fingerprints SQLite schemas, Zstd streams, and JSONL transcripts,
and returns deduplicated files grouped by harness.

Run directly as a CLI script:
    python -X utf8 runtime/token_sources.py
    python -X utf8 runtime/token_sources.py --json
    python -X utf8 runtime/token_sources.py --source antigravity yoncode --summary
    python -X utf8 runtime/token_sources.py --root D:/other/folder --deep
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import subprocess
from time import monotonic
from token_imports import HARNESS_NAMES, CURSOR_FIELDS
from hud_usage import stores

ALL_SOURCES = (*HARNESS_NAMES, 'custom')

SQLITE_MAGIC = b'SQLite format 3\x00'
ZSTD_MAGIC = b'\x28\xb5\x2f\xfd'

# Generic cache, build, VCS, browser-profile and scratch directories pruned at any depth.
SKIP_ANYWHERE = frozenset({
    'node_modules', '.git', '.hg', '.svn', '__pycache__', '.pytest_cache', '.mypy_cache',
    'cache', 'code cache', 'gpucache', 'dawngraphitecache', 'dawnwebgpucache', 'shadercache',
    'grshadercache', 'indexeddb', 'local storage', 'session storage', 'service worker',
    'blob_storage', 'crashpad', 'crashes', 'crashdumps', 'bin', 'lib', 'locales',
    'resources', 'extensions', 'plugins', 'file-history', 'shell-snapshots', 'todos',
    'paste-cache', 'image-cache', 'tmp', 'temp', '.tmp', 'webview', 'ebwebview',
    'network', 'databases', 'storage', 'media', 'attachments', 'downloads', 'screenshots',
    'vendor_imports', 'memories', 'memories_v2', 'backups', 'target', 'dist', 'build',
    'site-packages', 'pkgs', 'envs', 'wheels', 'objects', 'packs', 'browser_profiles',
    'user data', 'default', 'profile 1', 'profile 2', 'chromium', 'chrome', 'edge',
    'steps', 'scratch',
})

# Non-config user folders under HOME (AppData is scanned as its own root with its own budget).
SKIP_HOME_TOP = frozenset({
    'appdata', 'desktop', 'documents', 'downloads', 'music', 'pictures', 'videos',
    'onedrive', 'contacts', 'favorites', 'links', 'saved games', 'searches', '3d objects',
    'application data', 'cookies', 'local settings', 'my documents', 'nethood',
    'printhood', 'recent', 'sendto', 'start menu', 'templates', 'intelgraphicsprofiles',
    'tracing', '.conda', '.cache', '.vscode', '.vscode-shared', '.android', '.docker',
    '.eclipse', '.p2', '.m2', '.npm', '.cargo', '.rustup', '.nuget', '.gradle',
    '.ipython', '.jupyter', '.matplotlib', '.modelscope', '.ssh', '.wdm', '.redhat',
    '.azure', '.ms-ad', '.oracle_jre_usage', '.local', '.wechat-cli', '.browser-ai',
    '.workbuddy', '.chrome-ai-recorder', 'ego',
})

# Known heavy OS/browser/unrelated app folders under LOCALAPPDATA / APPDATA (skipped in default fast mode).
SKIP_APPDATA_TOP = frozenset({
    'microsoft', 'google', 'packages', 'programs', 'temp', 'mozilla', 'nvidia',
    'nvidia corporation', 'intel', 'adobe', 'pip', 'npm-cache', 'yarn', 'uv', 'pnpm',
    'pnpm-store', 'jetbrains', 'crashdumps', 'd3dscache', 'elevateddiagnostics',
    'fontcache', 'comms', 'connecteddevicesplatform', 'peerdistrepub', 'publishers',
    'virtualstore', 'squirreltemp', 'docker', 'githubdesktop', 'slack', 'discord',
    'spotify', 'zoom', 'wechat', 'tencent', 'feishu', 'dingtalk', 'code', 'cursor',
    'electron', 'node-gyp', 'python', 'pypoetry', 'go-build', 'playwright',
    'ms-playwright', 'kingsoft', 'wps', 'baidunetdisk', 'sunlogin', 'clash', 'mihomo',
    'v2rayn', 'apple computer', 'autodesk', 'steam', 'epicgameslauncher', 'vmware',
    'oracle', 'powertoys', 'qq', 'trae', 'quark', 'youzone', 'ftnn', 'workbuddy',
    'z-sdks', 'z-runtime', 'z-default', 'z-factory', 'slaythespire2', 'siralimultimate',
    'citro labs', 'com.orcaterm-desktop.app', 'com.tencent.yuanbao',
})

# Deep mode still skips OS-internal / temp / package-manager caches.
SKIP_APPDATA_DEEP = frozenset({
    'microsoft', 'packages', 'programs', 'temp', 'crashdumps', 'd3dscache',
    'elevateddiagnostics', 'fontcache', 'comms', 'connecteddevicesplatform',
    'peerdistrepub', 'publishers', 'virtualstore', 'squirreltemp', 'npm-cache',
    'pnpm', 'pnpm-store', 'pip', 'uv', 'yarn', 'go-build', 'ms-playwright',
})

BACKUP_DIR_RE = re.compile(r'(?:^|[._-])backups?(?:$|[._-])', re.I)

# Known non-token SQLite filenames to skip before opening.
SKIP_SQLITE_NAMES = frozenset({
    'conversation_summaries.db', 'declarative_performance_observer.db',
    'cookies', 'history', 'favicons', 'web data', 'login data',
    'shortcuts', 'top sites', 'quotamanager', 'state.vscdb',
    '.codex-global-state.sqlite',
})


def _norm(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def default_search_roots(extra_roots=None, *, include_env=True):
    """Return ordered, deduplicated (Path, kind) search roots for this machine."""
    candidates = []
    seen = set()

    def add(value, kind):
        if not value:
            return
        p = Path(os.path.expandvars(str(value))).expanduser()
        if not p.is_dir():
            return
        key = _norm(p)
        if key not in seen:
            seen.add(key)
            candidates.append((p, kind))

    for item in extra_roots or ():
        add(item, 'explicit')

    if include_env:
        env_roots = os.environ.get('HEWITT_TOKEN_SEARCH_ROOTS', '')
        for entry in env_roots.split(os.pathsep):
            if entry.strip():
                add(entry.strip(), 'explicit')

    if os.environ.get('LOCALAPPDATA'):
        add(os.environ['LOCALAPPDATA'], 'appdata')
    if os.environ.get('APPDATA'):
        add(os.environ['APPDATA'], 'appdata')
    if os.environ.get('XDG_DATA_HOME'):
        add(os.environ['XDG_DATA_HOME'], 'appdata')
    if os.environ.get('XDG_CONFIG_HOME'):
        add(os.environ['XDG_CONFIG_HOME'], 'appdata')
    home = Path.home()
    # The general home walk deliberately prunes .local. Only visit the
    # known OpenCode store there, not arbitrary application databases.
    add(home / '.local/share/opencode', 'explicit')
    add(home, 'home')
    if sys.platform == 'darwin':
        add(home / 'Library' / 'Application Support', 'appdata')
    return candidates


def classify_sqlite(path: Path, wanted: set[str]) -> str | None:
    """Identify SQLite token stores by schema table names."""
    if not (wanted & {'yoncode', 'antigravity', 'opencode'}):
        return None
    if path.name.lower() in SKIP_SQLITE_NAMES:
        return None
    try:
        with path.open('rb') as stream:
            if stream.read(16) != SQLITE_MAGIC:
                return None
    except OSError:
        return None
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=0.1)) as con:
            tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'opencode' in wanted and {'message', 'part'} <= tables:
                fields = {r[1] for r in con.execute("PRAGMA table_info(part)")}
                if {'id', 'time_created', 'message_id', 'data'} <= fields:
                    return 'opencode'
    except sqlite3.Error:
        return None
    if 'yoncode' in wanted and 'egress_usage' in tables:
        return 'yoncode'
    if 'antigravity' in wanted and 'steps' in tables and 'gen_metadata' in tables:
        return 'antigravity'
    return None


def classify_zstd(path: Path, wanted: set[str]) -> str | None:
    if 'dsh' not in wanted:
        return None
    try:
        with path.open('rb') as stream:
            if stream.read(4) == ZSTD_MAGIC:
                return 'dsh'
    except OSError:
        return None
    return None


def classify_jsonl(path: Path, wanted: set[str]) -> str | None:
    if path.name.lower().endswith('.hewitt-usage.jsonl'):
        return 'custom' if 'custom' in wanted else None
    if not (wanted & {'codex', 'yonbuddy', 'claude', 'openclaw', 'pi', 'gemini'}):
        return None
    try:
        with path.open('rb') as stream:
            head = stream.read(8192)
    except OSError:
        return None
    if not head:
        return None
    first_line = head.split(b'\n', 1)[0]
    if 'gemini' in wanted and b'"sessionId"' in head and b'"projectHash"' in head:
        return 'gemini'
    if b'"session"' in first_line and b'"version"' in first_line and b'"id"' in first_line:
        parts = {part.lower().lstrip('.') for part in path.parts}
        for source in ('openclaw', 'pi'):
            if source in wanted and source in parts:
                return source
    if b'"session_meta"' in first_line:
        low = str(path).lower()
        if 'yonyou-bridge' in low or 'yonbuddy' in low:
            return 'yonbuddy' if 'yonbuddy' in wanted else None
        return 'codex' if 'codex' in wanted else None
    if 'claude' in wanted:
        if b'"sessionId"' in head and (
            b'"cache_read_input_tokens"' in head
            or b'"type":"assistant"' in head
            or b'"type": "assistant"' in head
            or b'"ai-title"' in first_line
            or b'"custom-title"' in first_line
            or b'"queue-operation"' in first_line
            or b'"permissionMode"' in head
        ):
            return 'claude'
    return None


def _cursor_export(path):
    try:
        import csv
        with path.open(encoding='utf-8-sig', newline='') as stream:
            return set(CURSOR_FIELDS) <= set(next(csv.reader(stream), ()))
    except (OSError, UnicodeError, csv.Error):
        return False


def _installed_scanner():
    if sys.platform == 'win32' and os.environ.get('LOCALAPPDATA'):
        binary = Path(os.environ['LOCALAPPDATA']) / 'Programs/Yoncode/Hewitt/sources-v1/hewitt-sources.exe'
        if binary.is_file():
            return binary
    return None


def _candidates(root_str, limit, top_skip, gemini):
    """The optional Windows scanner prunes directories but never opens logs."""
    scanner = _installed_scanner()
    if scanner:
        result = subprocess.run(
            [str(scanner), root_str, str(max(0, limit)), '|'.join(sorted(top_skip)),
             '|'.join(sorted(SKIP_ANYWHERE)), str(int(gemini))],
            stdout=subprocess.PIPE, check=True, creationflags=subprocess.CREATE_NO_WINDOW)
        for entry in result.stdout.decode('utf8').split('\0'):
            if entry:
                yield os.path.split(entry)
        return
    base_depth = root_str.rstrip('\\/').count(os.sep)
    for dirpath, dirnames, filenames in os.walk(root_str, topdown=True):
        depth = dirpath.rstrip('\\/').count(os.sep) - base_depth
        if depth >= limit:
            dirnames[:] = []
        else:
            kept = []
            for name in dirnames:
                low = name.lower()
                if depth == 0 and low in top_skip:
                    continue
                gemini_tmp = low == 'tmp' and gemini and Path(dirpath).name.lower() == '.gemini'
                if (low in SKIP_ANYWHERE and not gemini_tmp) or low.startswith('.venv') or BACKUP_DIR_RE.search(name):
                    continue
                kept.append(name)
            dirnames[:] = kept
        for filename in filenames:
            yield dirpath, filename


def discover_token_sources(
    roots=None,
    *,
    sources=None,
    max_depth=6,
    deep=False,
    include_defaults=True,
):
    """Search roots for token-usage files and return {source: [Path, ...]}.

    When `roots` is provided with `include_defaults=False`, only those roots are walked
    (useful for isolated tests or targeted CLI scans).
    """
    wanted = set(sources or ALL_SOURCES)
    scan_plan = []
    seen_roots = set()

    if include_defaults:
        for path, kind in default_search_roots(roots):
            key = _norm(path)
            if key not in seen_roots:
                seen_roots.add(key)
                scan_plan.append((path, kind))
    else:
        for item in roots or ():
            p = Path(os.path.expandvars(str(item))).expanduser()
            if p.is_dir():
                key = _norm(p)
                if key not in seen_roots:
                    seen_roots.add(key)
                    scan_plan.append((p, 'explicit'))

    found: dict[str, list[Path]] = {s: [] for s in ALL_SOURCES if s in wanted}
    seen_files: set[str] = set()
    # The DSH proxy also has egress_usage. Its requests are already in native
    # DSH sessions and must not become a second set of YonCode settlements.
    proxy = _norm(stores()['dsh'])
    appdata_skip = SKIP_APPDATA_DEEP if deep else SKIP_APPDATA_TOP

    for root, kind in scan_plan:
        root_str = str(root)
        # Explicit roots are user-specified, so never apply top-level HOME/APPDATA skips there.
        top_skip = SKIP_HOME_TOP if kind == 'home' else (appdata_skip if kind == 'appdata' else frozenset())
        limit = max_depth + (1 if kind == 'appdata' else 0)

        for dirpath, filename in _candidates(root_str, limit, top_skip, 'gemini' in wanted):
            low = filename.lower()
            match = None
            path = None
            if low.endswith('.jsonl.zstd'):
                path = Path(dirpath) / filename
                match = classify_zstd(path, wanted)
            elif low.endswith(('.db', '.sqlite', '.sqlite3')):
                path = Path(dirpath) / filename
                if _norm(path) == proxy:
                    continue
                match = classify_sqlite(path, wanted)
            elif low.endswith('.jsonl') or ('gemini' in wanted and low.startswith('session-') and low.endswith('.json')):
                path = Path(dirpath) / filename
                match = classify_jsonl(path, wanted)
            elif 'cursor' in wanted and low.endswith('.csv') and low.startswith(('cursor-usage', 'usage-events')):
                path = Path(dirpath) / filename
                if _cursor_export(path):
                    match = 'cursor'
            if match and path is not None:
                norm = _norm(path)
                if norm not in seen_files:
                    seen_files.add(norm)
                    found[match].append(path)

    for key in found:
        found[key].sort()
    return found


class SourceCache:
    """TTL-cached dynamic discovery for long-lived Hewitt runtime processes."""

    def __init__(self, *, roots=None, sources=None, ttl=120.0, include_defaults=True, deep=False):
        self.roots = tuple(roots or ())
        self.sources = tuple(sources or ALL_SOURCES)
        self.ttl = ttl
        self.include_defaults = include_defaults
        self.deep = deep
        self._expires = 0.0
        self._cached: dict[str, list[Path]] = {}

    def get(self, source=None, *, force=False):
        now = monotonic()
        if force or now >= self._expires:
            self._cached = discover_token_sources(
                self.roots,
                sources=self.sources,
                include_defaults=self.include_defaults,
                deep=self.deep,
            )
            self._expires = monotonic() + self.ttl
        if source is None:
            return {k: list(v) for k, v in self._cached.items()}
        return list(self._cached.get(source, ()))


def _summarize_discovered(discovered):
    """The CLI and the live HUD use the same readers, deduplication and prices."""
    from codex_turns import CodexTurns
    from hud_activity import AgentActivity
    from hud_costs import rollup

    activity = AgentActivity(None, CodexTurns([]), [], include_defaults=False).read(discovered=discovered)
    groups = defaultdict(list)
    for row in activity['usage']:
        groups[row['source']].append(row)
    for name in activity['errors']:
        groups.setdefault(name, [])
    return {name: {**rollup(rows), 'skipped': activity['errors'].get(name, 0)}
            for name, rows in sorted(groups.items())}


def main(argv=None):
    parser = argparse.ArgumentParser(description='Dynamically discover local AI harness token-usage stores.')
    parser.add_argument('--root', action='append', dest='roots', help='Additional search root (repeatable).')
    parser.add_argument('--no-defaults', action='store_true', help='Only search explicit --root directories.')
    parser.add_argument('--source', nargs='+', choices=ALL_SOURCES, help='Filter to specific harness sources.')
    parser.add_argument('--max-depth', type=int, default=6, help='Maximum directory depth per root (default: 6).')
    parser.add_argument('--deep', action='store_true', help='Broader AppData scan with fewer top-level skips.')
    parser.add_argument('--summary', action='store_true', help='Also read discovered stores and summarize token/cost totals.')
    parser.add_argument('--json', action='store_true', help='Emit machine-readable JSON.')
    args = parser.parse_args(argv)

    t0 = monotonic()
    discovered = discover_token_sources(
        args.roots,
        sources=args.source,
        max_depth=args.max_depth,
        deep=args.deep,
        include_defaults=not args.no_defaults,
    )
    elapsed_ms = round((monotonic() - t0) * 1000, 1)
    summary = _summarize_discovered(discovered) if args.summary else None

    if args.json:
        payload = {
            'elapsed_ms': elapsed_ms,
            'sources': {k: [str(p) for p in v] for k, v in discovered.items()},
            'directories': {k: sorted({str(p.parent) for p in v}) for k, v in discovered.items()},
        }
        if summary is not None:
            payload['summary'] = summary
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print(f'Discovered token stores in {elapsed_ms} ms:')
    for source, paths in discovered.items():
        dirs = sorted({str(p.parent) for p in paths})
        print(f'  {source:12s} {len(paths):4d} file(s) across {len(dirs):3d} dir(s)')
        for folder in dirs[:5]:
            print(f'      - {folder}')
        if len(dirs) > 5:
            print(f'      ... +{len(dirs) - 5} more dir(s)')
    if summary is not None:
        print('\nToken & API equivalent summary:')
        for source, info in summary.items():
            cost_str = ', '.join(f'{cur} {amt:.2f}' for cur, amt in info['estimated_cost'].items()) or 'unpriced'
            print(f"  {source:12s} {info['tokens']:>14,d} tokens ({info['calls']:,d} calls) | {cost_str}")
            if info['unpriced_tokens'] or info['skipped']:
                print(f"      Unpriced: {info['unpriced_tokens']:,d} tokens; unreadable: {info['skipped']:,d}")
            for model, tok in sorted(info['models'].items(), key=lambda kv: -kv[1]):
                print(f'      {model}: {tok:,d} tokens')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
