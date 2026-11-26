"""Tiny SQLite layer shared by all threads."""
import os
import sqlite3
import threading

from .config import DATA_DIR

_conn = sqlite3.connect(os.path.join(DATA_DIR, "zippet.db"), check_same_thread=False)
_conn.row_factory = sqlite3.Row
_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS streams (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT, site TEXT, channel TEXT,
    status TEXT, error TEXT,
    created_at REAL, ended_at REAL
);
CREATE TABLE IF NOT EXISTS clips (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stream_id INTEGER, channel TEXT, site TEXT,
    created_at REAL, spike_at REAL, score REAL,
    start_at REAL, end_at REAL,
    chat_sample TEXT,
    path TEXT, thumb TEXT,
    title TEXT, hook TEXT, caption TEXT, hashtags TEXT, transcript TEXT,
    speech_ratio REAL,
    status TEXT, note TEXT
);
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clip_id INTEGER, platform TEXT,
    status TEXT, created_at REAL,
    remote_id TEXT, error TEXT
);
"""

CREATE_JOBS = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT, site TEXT, title TEXT, channel TEXT, duration REAL,
    clips_wanted INTEGER, status TEXT, step TEXT, pct REAL, error TEXT,
    created_at REAL, finished_at REAL
);
"""
MIGRATIONS = [
    "ALTER TABLE clips ADD COLUMN source TEXT DEFAULT 'live'",
    "ALTER TABLE clips ADD COLUMN job_id INTEGER",
    "ALTER TABLE clips ADD COLUMN reason TEXT",
    "ALTER TABLE posts ADD COLUMN scheduled_at REAL",
    "ALTER TABLE posts ADD COLUMN stats TEXT",
    "ALTER TABLE posts ADD COLUMN stats_at REAL",
    "ALTER TABLE jobs ADD COLUMN query TEXT",
    "ALTER TABLE clips ADD COLUMN notified REAL",
    "ALTER TABLE clips ADD COLUMN vibe TEXT",
    "ALTER TABLE posts ADD COLUMN notified REAL",
    "ALTER TABLE clips ADD COLUMN aspect TEXT",
    "ALTER TABLE clips ADD COLUMN viral INTEGER",
    "ALTER TABLE clips ADD COLUMN viral_parts TEXT",
    "ALTER TABLE clips ADD COLUMN campaign_id INTEGER",
    "ALTER TABLE clips ADD COLUMN submitted REAL",
]

with _lock:
    _conn.executescript(SCHEMA + CREATE_JOBS)
    for m in MIGRATIONS:
        try:
            _conn.execute(m)
        except sqlite3.OperationalError:
            pass            # column already exists
    _conn.commit()


def q(sql, args=(), one=False):
    with _lock:
        rows = [dict(r) for r in _conn.execute(sql, args).fetchall()]
    if one:
        return rows[0] if rows else None
    return rows


def ex(sql, args=()):
    with _lock:
        cur = _conn.execute(sql, args)
        _conn.commit()
        return cur.lastrowid


def script(sql):
    """Run several statements (CREATE TABLE IF NOT EXISTS ...) for modules that keep their own tables."""
    with _lock:
        _conn.executescript(sql)
        _conn.commit()
