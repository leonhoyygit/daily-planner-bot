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

            CREATE TABLE IF NOT EXISTS habits (
                key              TEXT PRIMARY KEY,
                name             TEXT NOT NULL,
                weekly_target    INTEGER NOT NULL DEFAULT 7,
                duration_mins    INTEGER NOT NULL DEFAULT 60,
                preferred_window TEXT NOT NULL DEFAULT 'any',
                keywords_json    TEXT NOT NULL DEFAULT '[]',
                reward           TEXT,
                created          TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS habit_logs (
                habit_key TEXT NOT NULL,
                date      TEXT NOT NULL,
                done      INTEGER NOT NULL,
                PRIMARY KEY (habit_key, date)
            );

            CREATE TABLE IF NOT EXISTS habit_suggestions (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                date        TEXT NOT NULL,
                items_json  TEXT NOT NULL,
                status      TEXT NOT NULL DEFAULT 'pending',
                created_at  TEXT NOT NULL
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


def get_email_status(message_id: str) -> str | None:
    init_db()
    with _connect() as conn:
        row = conn.execute(
            "SELECT status FROM processed_emails WHERE message_id = ?", (message_id,)
        ).fetchone()
        return row["status"] if row else None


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


# ── Habits & Logs ─────────────────────────────────────────────────────────────

def upsert_habit(
    key: str,
    name: str,
    weekly_target: int = 7,
    duration_mins: int = 60,
    preferred_window: str = "any",
    keywords: list[str] | None = None,
    reward: str | None = None,
    created: str | None = None,
):
    init_db()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO habits (key, name, weekly_target, duration_mins, preferred_window, keywords_json, reward, created)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                name = excluded.name,
                weekly_target = excluded.weekly_target,
                duration_mins = excluded.duration_mins,
                preferred_window = excluded.preferred_window,
                keywords_json = excluded.keywords_json,
                reward = COALESCE(excluded.reward, habits.reward)
            """,
            (
                key,
                name,
                int(weekly_target),
                int(duration_mins),
                preferred_window or "any",
                json.dumps(keywords or []),
                reward,
                created or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            ),
        )


def get_habit_row(key: str) -> dict | None:
    init_db()
    with _connect() as conn:
        row = conn.execute("SELECT * FROM habits WHERE key = ?", (key,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["keywords"] = json.loads(d.pop("keywords_json") or "[]")
        return d


def list_habit_rows() -> list[dict]:
    init_db()
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM habits ORDER BY LOWER(name) ASC").fetchall()
        out = []
        for row in rows:
            d = dict(row)
            d["keywords"] = json.loads(d.pop("keywords_json") or "[]")
            out.append(d)
        return out


def set_habit_reward_row(key: str, reward: str) -> bool:
    init_db()
    with _connect() as conn:
        cur = conn.execute("UPDATE habits SET reward = ? WHERE key = ?", (reward, key))
        return cur.rowcount > 0


def delete_habit_row(key: str) -> bool:
    init_db()
    with _connect() as conn:
        conn.execute("DELETE FROM habit_logs WHERE habit_key = ?", (key,))
        cur = conn.execute("DELETE FROM habits WHERE key = ?", (key,))
        return cur.rowcount > 0


def set_habit_log(habit_key: str, date: str, done: bool):
    init_db()
    with _connect() as conn:
        conn.execute(
            "INSERT INTO habit_logs (habit_key, date, done) VALUES (?, ?, ?) "
            "ON CONFLICT(habit_key, date) DO UPDATE SET done = excluded.done",
            (habit_key, date, 1 if done else 0),
        )


def get_habit_logs(habit_key: str) -> dict[str, bool]:
    init_db()
    with _connect() as conn:
        rows = conn.execute(
            "SELECT date, done FROM habit_logs WHERE habit_key = ?", (habit_key,)
        ).fetchall()
        return {r["date"]: bool(r["done"]) for r in rows}


# ── Habit Scheduling Suggestions ──────────────────────────────────────────────

def save_habit_suggestion(date: str, items: list[dict]) -> int:
    init_db()
    with _connect() as conn:
        cur = conn.execute(
            "INSERT INTO habit_suggestions (date, items_json, status, created_at) "
            "VALUES (?, ?, 'pending', ?)",
            (date, json.dumps(items), _now_iso()),
        )
        return cur.lastrowid


def get_habit_suggestion(suggestion_id: int) -> dict | None:
    init_db()
    with _connect() as conn:
        row = conn.execute(
            "SELECT id, date, items_json, status FROM habit_suggestions WHERE id = ?",
            (suggestion_id,),
        ).fetchone()
        if not row:
            return None
        return {
            "id":     row["id"],
            "date":   row["date"],
            "items":  json.loads(row["items_json"]),
            "status": row["status"],
        }


def update_habit_suggestion_items(suggestion_id: int, items: list[dict]):
    init_db()
    with _connect() as conn:
        conn.execute(
            "UPDATE habit_suggestions SET items_json = ? WHERE id = ?",
            (json.dumps(items), suggestion_id),
        )


def update_habit_suggestion_status(suggestion_id: int, status: str):
    init_db()
    with _connect() as conn:
        conn.execute(
            "UPDATE habit_suggestions SET status = ? WHERE id = ?",
            (status, suggestion_id),
        )
