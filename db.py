"""
db.py — Lightweight SQLite persistence for Daily Planner Bot.

Stores:
  - settings          (timezone, preferences)
  - routines          (explicit weekly anchor routines)
  - processed_emails  (Gmail message IDs so emails are never scanned twice)
  - email_proposals   (medium-confidence email events awaiting Telegram approval)
  - weekly_proposals  (weekly schedule drafts awaiting Telegram confirmation)

Set DATA_DIR env var (e.g., /data on a Railway Volume) to persist across deploys.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone

_DB_PATH_OVERRIDE = None


def get_db_path() -> str:
    if _DB_PATH_OVERRIDE:
        return _DB_PATH_OVERRIDE
    data_dir = os.environ.get("DATA_DIR", ".")
    os.makedirs(data_dir, exist_ok=True)
    return os.path.join(data_dir, "planner.db")


def set_db_path(path: str | None):
    """Override DB path (useful for unit tests)."""
    global _DB_PATH_OVERRIDE
    _DB_PATH_OVERRIDE = path


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(get_db_path())
    conn.row_factory = sqlite3.Row
    return conn


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def init_db():
    """Create all tables if they don't already exist."""
    with _connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS routines (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                day_of_week TEXT NOT NULL,
                start_time  TEXT,
                end_time    TEXT,
                title       TEXT NOT NULL,
                created_at  TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS processed_emails (
                message_id        TEXT PRIMARY KEY,
                status            TEXT NOT NULL,
                calendar_event_id TEXT,
                subject           TEXT,
                processed_at      TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS email_proposals (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id TEXT NOT NULL,
                event_json TEXT NOT NULL,
                status     TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS weekly_proposals (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                week_start TEXT NOT NULL,
                items_json TEXT NOT NULL,
                status     TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL
            );
            """
        )


# ── Settings ──────────────────────────────────────────────────────────────────

def get_setting(key: str, default: str | None = None) -> str | None:
    init_db()
    with _connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def set_setting(key: str, value: str):
    init_db()
    with _connect() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


# ── Explicit Routines ─────────────────────────────────────────────────────────

def add_routine(day_of_week: str, title: str, start_time: str | None = None, end_time: str | None = None) -> int:
    """
    day_of_week: 'monday'..'sunday', 'weekday', 'weekend', or 'daily'.
    start_time / end_time: 'HH:MM' 24h format or None for all-day.
    """
    init_db()
    with _connect() as conn:
        cur = conn.execute(
            "INSERT INTO routines (day_of_week, start_time, end_time, title, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (day_of_week.strip().lower(), start_time, end_time, title.strip(), _now_iso()),
        )
        return cur.lastrowid


def list_routines() -> list[dict]:
    init_db()
    with _connect() as conn:
        rows = conn.execute(
            "SELECT id, day_of_week, start_time, end_time, title FROM routines ORDER BY id ASC"
        ).fetchall()
        return [dict(r) for r in rows]


def remove_routine(routine_id: int) -> bool:
    init_db()
    with _connect() as conn:
        cur = conn.execute("DELETE FROM routines WHERE id = ?", (routine_id,))
        return cur.rowcount > 0


# ── Processed Emails ──────────────────────────────────────────────────────────

def is_email_processed(message_id: str) -> bool:
    init_db()
    with _connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM processed_emails WHERE message_id = ?", (message_id,)
        ).fetchone()
        return row is not None


def mark_email_processed(
    message_id: str,
    status: str,
    calendar_event_id: str | None = None,
    subject: str | None = None,
):
    init_db()
    with _connect() as conn:
        conn.execute(
            "INSERT INTO processed_emails (message_id, status, calendar_event_id, subject, processed_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(message_id) DO UPDATE SET "
            "status = excluded.status, "
            "calendar_event_id = COALESCE(excluded.calendar_event_id, processed_emails.calendar_event_id), "
            "processed_at = excluded.processed_at",
            (message_id, status, calendar_event_id, subject, _now_iso()),
        )


def update_email_status_by_event_id(calendar_event_id: str, status: str):
    init_db()
    with _connect() as conn:
        conn.execute(
            "UPDATE processed_emails SET status = ? WHERE calendar_event_id = ?",
            (status, calendar_event_id),
        )


# ── Email Proposals (Medium Confidence) ───────────────────────────────────────

def save_email_proposal(message_id: str, event_data: dict) -> int:
    init_db()
    with _connect() as conn:
        cur = conn.execute(
            "INSERT INTO email_proposals (message_id, event_json, status, created_at) "
            "VALUES (?, ?, 'pending', ?)",
            (message_id, json.dumps(event_data), _now_iso()),
        )
        return cur.lastrowid


def get_email_proposal(proposal_id: int) -> dict | None:
    init_db()
    with _connect() as conn:
        row = conn.execute(
            "SELECT id, message_id, event_json, status FROM email_proposals WHERE id = ?",
            (proposal_id,),
        ).fetchone()
        if not row:
            return None
        return {
            "id": row["id"],
            "message_id": row["message_id"],
            "event": json.loads(row["event_json"]),
            "status": row["status"],
        }


def update_email_proposal_status(proposal_id: int, status: str):
    init_db()
    with _connect() as conn:
        conn.execute(
            "UPDATE email_proposals SET status = ? WHERE id = ?",
            (status, proposal_id),
        )


# ── Weekly Proposals ──────────────────────────────────────────────────────────

def save_weekly_proposal(week_start: str, items: list[dict]) -> int:
    init_db()
    with _connect() as conn:
        cur = conn.execute(
            "INSERT INTO weekly_proposals (week_start, items_json, status, created_at) "
            "VALUES (?, ?, 'pending', ?)",
            (week_start, json.dumps(items), _now_iso()),
        )
        return cur.lastrowid


def get_weekly_proposal(proposal_id: int) -> dict | None:
    init_db()
    with _connect() as conn:
        row = conn.execute(
            "SELECT id, week_start, items_json, status FROM weekly_proposals WHERE id = ?",
            (proposal_id,),
        ).fetchone()
        if not row:
            return None
        return {
            "id": row["id"],
            "week_start": row["week_start"],
            "items": json.loads(row["items_json"]),
            "status": row["status"],
        }


def update_weekly_proposal_items(proposal_id: int, items: list[dict]):
    init_db()
    with _connect() as conn:
        conn.execute(
            "UPDATE weekly_proposals SET items_json = ? WHERE id = ?",
            (json.dumps(items), proposal_id),
        )


def update_weekly_proposal_status(proposal_id: int, status: str):
    init_db()
    with _connect() as conn:
        conn.execute(
            "UPDATE weekly_proposals SET status = ? WHERE id = ?",
            (status, proposal_id),
        )
