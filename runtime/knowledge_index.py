"""Discoverable knowledge-source index & verified reusable path registry (TODO 4).

Indexes existing handbooks, product AI coaches, product KBs, Recorder Domain Memory,
and verified historical paths WITHOUT copying underlying knowledge bases.
Only verified paths backed by concrete evidence and applicability scope can be recorded.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import time
import uuid


MANIFEST_PATH = Path(__file__).resolve().with_name('knowledge-sources.json')

SCHEMA = '''
CREATE TABLE IF NOT EXISTS verified_paths (
 id TEXT PRIMARY KEY,
 key TEXT UNIQUE NOT NULL,
 module TEXT NOT NULL,
 product_version TEXT NOT NULL,
 environment TEXT NOT NULL,
 feature TEXT NOT NULL,
 config_path TEXT NOT NULL,
 steps_summary TEXT NOT NULL,
 evidence_source TEXT NOT NULL,
 verified_by TEXT NOT NULL,
 applicability TEXT NOT NULL,
 caveats TEXT NOT NULL DEFAULT '',
 updated REAL NOT NULL);
CREATE INDEX IF NOT EXISTS verified_paths_by_module
 ON verified_paths(module, product_version);
'''

_UNVERIFIED_EVIDENCE = frozenset({'', 'none', 'n/a', 'guess', 'unverified', 'todo', 'tbd', '猜测', '未验证', '无'})


def _bad(message):
    from runtime import TaskError
    raise TaskError(message)


def _nonempty(value, name):
    if not isinstance(value, str) or not value.strip():
        _bad(f'{name} must be nonempty text')
    return value.strip()


def _tokens(text_value):
    if not isinstance(text_value, str):
        return set()
    parts = re.findall(r'[a-z0-9_]+|[\u4e00-\u9fff]{2,}', text_value.casefold())
    return set(parts)


def load_source_manifest(path=None):
    # Installation-specific handbook locations belong in the existing binding
    # or an external manifest, never in the versioned runtime source.
    manifest_file = Path(path or os.environ.get('YONCLAW_KNOWLEDGE_SOURCES') or MANIFEST_PATH).expanduser()
    if not manifest_file.is_file():
        return []
    data = json.loads(manifest_file.read_text(encoding='utf-8-sig'))
    return list(data.get('sources') or [])


def format_knowledge_hints(lookup, *, max_items=3):
    """Render a compact, bounded knowledge-pointer block for worker/supervisor handoffs."""
    if not isinstance(lookup, dict):
        return ''
    lines = []
    verified = list(lookup.get('verified_paths') or [])[:max_items]
    sources = list(lookup.get('sources') or [])[:max_items]
    if verified:
        lines.append('Verified reusable paths (verify version/env/role match before applying):')
        for vp in verified:
            lines.append(
                f'  - [{vp["module"]} | {vp["product_version"]} | {vp["environment"]}] '
                f'{vp["feature"]}: {vp["config_path"]} — {vp["steps_summary"]} '
                f'(evidence: {vp["evidence_source"]})'
            )
    if sources:
        lines.append('Relevant knowledge entrypoints (query on demand with exact error/version; do not dump full KBs):')
        for src in sources:
            lines.append(f'  - {src["id"]} ({src["locator"]}): {src["query_hint"]}')
    if lookup.get('targeted_query_reminder'):
        lines.append('Targeted lookup rule: ' + lookup['targeted_query_reminder'])
    return '\n'.join(lines)


class KnowledgeIndexMixin:
    def record_verified_path(
        self,
        key,
        module,
        product_version,
        environment,
        feature,
        config_path,
        steps_summary,
        evidence_source,
        verified_by,
        applicability,
        caveats='',
    ):
        """Persist a newly verified reusable configuration path (rejects unverified guesses)."""
        key = _nonempty(key, 'key')
        module = _nonempty(module, 'module')
        product_version = _nonempty(product_version, 'product_version')
        environment = _nonempty(environment, 'environment')
        feature = _nonempty(feature, 'feature')
        config_path = _nonempty(config_path, 'config_path')
        steps_summary = _nonempty(steps_summary, 'steps_summary')
        evidence_source = _nonempty(evidence_source, 'evidence_source')
        verified_by = _nonempty(verified_by, 'verified_by')
        applicability = _nonempty(applicability, 'applicability')
        if evidence_source.casefold() in _UNVERIFIED_EVIDENCE or len(evidence_source) < 4:
            _bad('verified path requires a concrete verified evidence_source; do not record unverified guesses')
        caveats_text = '' if caveats is None else str(caveats).strip()
        now = time.time()
        with self.tx() as con:
            existing = con.execute('SELECT id FROM verified_paths WHERE key=?', (key,)).fetchone()
            ident = existing['id'] if existing else str(uuid.uuid4())
            con.execute(
                '''INSERT INTO verified_paths
                   (id, key, module, product_version, environment, feature, config_path,
                    steps_summary, evidence_source, verified_by, applicability, caveats, updated)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(key) DO UPDATE SET
                    module=excluded.module, product_version=excluded.product_version,
                    environment=excluded.environment, feature=excluded.feature,
                    config_path=excluded.config_path, steps_summary=excluded.steps_summary,
                    evidence_source=excluded.evidence_source, verified_by=excluded.verified_by,
                    applicability=excluded.applicability, caveats=excluded.caveats,
                    updated=excluded.updated''',
                (
                    ident, key, module, product_version, environment, feature, config_path,
                    steps_summary, evidence_source, verified_by, applicability, caveats_text, now,
                ),
            )
            return dict(con.execute('SELECT * FROM verified_paths WHERE id=?', (ident,)).fetchone())

    def list_verified_paths(self, module=None, product_version=None, limit=20):
        if type(limit) is not int or not 1 <= limit <= 100:
            _bad('limit must be an integer between 1 and 100')
        clauses, params = [], []
        if module:
            clauses.append('lower(module)=lower(?)')
            params.append(module.strip())
        if product_version:
            clauses.append('lower(product_version) LIKE lower(?)')
            params.append(f'%{product_version.strip()}%')
        where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
        params.append(limit)
        with self.read_snapshot() as con:
            rows = con.execute(
                f'SELECT * FROM verified_paths {where} ORDER BY updated DESC LIMIT ?',
                tuple(params),
            ).fetchall()
        return [dict(r) for r in rows]

    def knowledge_lookup(
        self,
        query=None,
        *,
        module=None,
        product_version=None,
        environment=None,
        error_text=None,
        limit=5,
        manifest_path=None,
    ):
        """Return bounded, high-signal knowledge source pointers and matching verified paths."""
        if type(limit) is not int or not 1 <= limit <= 15:
            _bad('limit must be an integer between 1 and 15')
        q_tokens = _tokens(' '.join(x for x in (query, module, product_version, environment, error_text) if isinstance(x, str)))

        with self.read_snapshot() as con:
            vp_rows = [dict(r) for r in con.execute('SELECT * FROM verified_paths ORDER BY updated DESC LIMIT 100')]

        scored_vp = []
        for row in vp_rows:
            haystack = ' '.join([
                row['key'], row['module'], row['product_version'], row['environment'],
                row['feature'], row['config_path'], row['steps_summary'], row['applicability'],
            ])
            score = len(q_tokens & _tokens(haystack))
            if module and row['module'].casefold() == module.strip().casefold():
                score += 4
            if product_version and product_version.strip().casefold() in row['product_version'].casefold():
                score += 2
            if environment and environment.strip().casefold() in row['environment'].casefold():
                score += 2
            if score > 0 or not q_tokens:
                scored_vp.append((score, row['updated'], row))
        scored_vp.sort(key=lambda pair: (-pair[0], -pair[1]))
        matched_paths = [row for _, _, row in scored_vp[:limit]]

        sources = load_source_manifest(manifest_path)
        scored_src = []
        for src in sources:
            mods = [m.casefold() for m in src.get('modules', ())]
            vers = [v.casefold() for v in src.get('versions', ())]
            haystack = ' '.join([src.get('id', ''), src.get('kind', ''), src.get('title', ''), src.get('query_hint', '')] + mods + vers)
            score = len(q_tokens & _tokens(haystack))
            if module and (module.strip().casefold() in mods or 'all' in mods):
                score += 3
            if product_version and any(product_version.strip().casefold() in v or v == 'all' for v in vers):
                score += 2
            if error_text and src.get('kind') in ('handbook', 'product_ai', 'product_kb'):
                score += 2
            scored_src.append((score, src))
        scored_src.sort(key=lambda pair: -pair[0])
        matched_sources = [src for _, src in scored_src[:limit]]

        reminder = None
        if error_text:
            reminder = (
                f'Search with the exact error ({error_text.strip()[:160]}), page location, product version '
                f'({product_version or "current"}), and config inputs. Product AI answers are unverified leads until tested.'
            )

        return {
            'query': query,
            'module': module,
            'product_version': product_version,
            'environment': environment,
            'error_text': error_text,
            'verified_paths': matched_paths,
            'sources': matched_sources,
            'targeted_query_reminder': reminder,
        }


ACTIONS = {
    'knowledge_lookup': (
        'Find bounded pointers to existing handbooks, product AI, product KBs, Recorder Domain Memory, and verified historical paths.',
        {
            'query': 'string',
            'module': 'string',
            'product_version': 'string',
            'environment': 'string',
            'error_text': 'string',
            'limit': 'integer',
        },
        [],
    ),
    'record_verified_path': (
        'Record a verified reusable configuration path with concrete evidence and applicability scope (rejects unverified guesses).',
        {
            'key': 'string',
            'module': 'string',
            'product_version': 'string',
            'environment': 'string',
            'feature': 'string',
            'config_path': 'string',
            'steps_summary': 'string',
            'evidence_source': 'string',
            'verified_by': 'string',
            'applicability': 'string',
            'caveats': 'string',
        },
        ['key', 'module', 'product_version', 'environment', 'feature', 'config_path', 'steps_summary', 'evidence_source', 'verified_by', 'applicability'],
    ),
    'list_verified_paths': (
        'List verified reusable configuration paths stored in the Toolkit ledger.',
        {'module': 'string', 'product_version': 'string', 'limit': 'integer'},
        [],
    ),
}
