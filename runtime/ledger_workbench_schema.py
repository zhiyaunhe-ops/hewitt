"""Versioned Workbench schema; view and service construction are not migrations."""

SCHEMA = '''
CREATE TABLE IF NOT EXISTS workbench_managed (
 task_id TEXT PRIMARY KEY REFERENCES tasks(id), created REAL NOT NULL,
 seed_requested INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS workbench_attention (
 id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
 item_id TEXT NOT NULL REFERENCES items(id), generation INTEGER NOT NULL,
 question TEXT NOT NULL, context TEXT NOT NULL, status TEXT NOT NULL,
 created REAL NOT NULL, answered REAL, response_id TEXT);
CREATE TABLE IF NOT EXISTS workbench_submissions (
 id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
 attention_id TEXT, text TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS workbench_updates (
 seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL REFERENCES tasks(id),
 text TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS workbench_executor (
 slot INTEGER PRIMARY KEY CHECK(slot=1), owner TEXT NOT NULL, pid INTEGER NOT NULL,
 state TEXT NOT NULL, message TEXT NOT NULL, heartbeat REAL NOT NULL,
 task_id TEXT, item_id TEXT, request_id TEXT, attempt_status TEXT);
'''
