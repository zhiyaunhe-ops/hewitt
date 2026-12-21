"""Existing DSH metadata schemas at explicit ledger migration time.

This is not a DSH process or a read-time registry. No configuration, member
decision, recovery request, browser grant or capacity is created by migration.
"""
from ledger_connections import apply_schema_sql


RECOVERY_FIELDS = {
    'revision': 'INTEGER NOT NULL DEFAULT 0',
    'purpose': "TEXT NOT NULL DEFAULT 'legacy_plan'",
    'permission_mode': "TEXT NOT NULL DEFAULT 'PLAN'",
    'workspace': 'TEXT', 'project_tag': 'TEXT',
    'goal_revision': 'INTEGER', 'plan_revision': 'INTEGER',
    'objective': 'TEXT', 'criteria': 'TEXT', 'evidence': 'TEXT',
    'reviewed_checkpoint': 'TEXT', 'linked_plan': 'TEXT',
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS dsh_workspace_queues (
    workspace TEXT NOT NULL, project_tag TEXT NOT NULL,
    queue TEXT NOT NULL UNIQUE REFERENCES tasks(id), PRIMARY KEY(workspace,project_tag));
CREATE TABLE IF NOT EXISTS dsh_item_plans (
    item_id TEXT PRIMARY KEY REFERENCES items(id), plan_id TEXT UNIQUE REFERENCES tasks(id));
CREATE TABLE IF NOT EXISTS dsh_member_reviews (
    id TEXT PRIMARY KEY, item_id TEXT NOT NULL REFERENCES items(id), revision INTEGER NOT NULL,
    decision TEXT NOT NULL, note TEXT NOT NULL, actor TEXT NOT NULL, at REAL NOT NULL,
    event_seq INTEGER NOT NULL, UNIQUE(item_id,revision));
CREATE TABLE IF NOT EXISTS dsh_issue_workflow (
    item_id TEXT PRIMARY KEY REFERENCES items(id), native_state TEXT NOT NULL, state TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS dsh_recovery_dispatch (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    item_id TEXT NOT NULL REFERENCES items(id),
    expected_attempt INTEGER NOT NULL,
    previous_request_id TEXT NOT NULL REFERENCES attempts(id),
    note TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('queued', 'claimed', 'rejected')),
    created_at REAL NOT NULL,
    decided_at REAL,
    generation INTEGER,
    session_id TEXT,
    error TEXT,
    UNIQUE(item_id, expected_attempt)
);
CREATE TABLE IF NOT EXISTS dsh_recovery_request_history (
    request_id TEXT NOT NULL, revision INTEGER NOT NULL, snapshot TEXT NOT NULL,
    replaced_at REAL NOT NULL, PRIMARY KEY(request_id,revision));
"""


def migrate(con):
    if not con.in_transaction:
        raise RuntimeError('DSH metadata migration requires the existing offline schema transaction')
    apply_schema_sql(con,_SCHEMA)
    fields={row[1] for row in con.execute('PRAGMA table_info(dsh_recovery_dispatch)')}
    for name,definition in RECOVERY_FIELDS.items():
        if name not in fields:
            con.execute(f'ALTER TABLE dsh_recovery_dispatch ADD COLUMN {name} {definition}')
