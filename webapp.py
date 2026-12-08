"""
webapp.py — Telegram Mini App (Web App) backend for Daily Planner Bot.

Endpoints:
  GET  /app                 -> Renders the modern mobile-first Weekly Dashboard
  GET  /api/weekly_stats    -> Returns Mon-Sun accomplished/missed/upcoming tasks & habit targets
  POST /api/task_status     -> Marks a Google Calendar event ✅ done or ❌ missed
  POST /api/habits          -> Adds or updates a weekly habit rule from the Mini App

Security:
  Every /api/* request verifies Telegram's signed `initData` (HMAC-SHA256 using TELEGRAM_TOKEN)
  and confirms the authenticated Telegram user matches YOUR_CHAT_ID.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
from datetime import datetime, timedelta
from urllib.parse import parse_qsl

import pytz
from flask import Blueprint, jsonify, render_template, request

from google_calendar import (
    get_events_in_range,
    mark_task_complete,
    mark_task_incomplete,
    strip_status_icons,
)
from habit_tracker import (
    add_habit,
    evaluate_weekly_habit_targets,
    get_streak,
    get_weekly_streak,
    remove_habit,
    streak_emoji,
)

logger = logging.getLogger(__name__)

webapp_bp = Blueprint("webapp", __name__, template_folder="templates")

DAY_SHORT = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
DAY_FULL  = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def verify_telegram_init_data(init_data: str, bot_token: str, allowed_chat_id: int) -> tuple[bool, str]:
    """
    Validate Telegram WebApp initData signature per Telegram's official spec:
      secret_key = HMAC_SHA256("WebAppData", bot_token)
      hash       = HMAC_SHA256(secret_key, data_check_string)
    Also checks that user.id matches allowed_chat_id.
    """
    if not init_data:
        return False, "Missing Telegram initData"
    if not bot_token:
        return False, "Bot token not configured"

    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop("hash", None)
    if not received_hash:
        return False, "Missing hash in initData"

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    computed_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(computed_hash, received_hash):
        return False, "Invalid Telegram signature"

    user_raw = pairs.get("user")
    if user_raw:
        try:
            user = json.loads(user_raw)
            if int(user.get("id", -1)) != int(allowed_chat_id):
                return False, "Unauthorized Telegram user"
        except Exception:
            return False, "Invalid user payload"

    return True, "ok"


def _get_bot_runtime():
    """Fetch active runtime config (token, chat_id, timezone, name) from bot.py."""
    import bot
    return bot.TELEGRAM_TOKEN, bot.YOUR_CHAT_ID, bot.get_timezone(), bot.NAME


def _require_auth():
    token, chat_id, _, _ = _get_bot_runtime()
    init_data = request.headers.get("X-Telegram-Init-Data") or request.args.get("initData", "")
    ok, reason = verify_telegram_init_data(init_data, token, chat_id)
    if not ok:
        return jsonify({"error": reason}), 401
    return None


def compute_weekly_dashboard_data(
    week_events: list[dict],
    timezone: str = "Asia/Tokyo",
    week_offset: int = 0,
    reference_dt: datetime | None = None,
    history_events: list[dict] | None = None,
) -> dict:
    """
    Aggregate Mon-Sun calendar events into accomplished/missed/upcoming/unmarked stats
    and daily breakdowns, plus weekly habit target progress.
    """
    tz  = pytz.timezone(timezone)
    now = reference_dt.astimezone(tz) if reference_dt else datetime.now(tz)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today_str = today.strftime("%Y-%m-%d")

    base_monday = today - timedelta(days=today.weekday())
    monday = base_monday + timedelta(weeks=week_offset)
    sunday = monday + timedelta(days=6)

    week_dates = [(monday + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(7)]
    days_map = {
        d_str: {
            "date":     d_str,
            "day":      DAY_SHORT[i],
            "day_full": DAY_FULL[i],
            "is_today": d_str == today_str,
            "done":     0,
            "missed":   0,
            "upcoming": 0,
            "unmarked": 0,
            "tasks":    [],
        }
        for i, d_str in enumerate(week_dates)
    }

    total_done = 0
    total_missed = 0
    total_upcoming = 0
    total_unmarked = 0
    unmarked_past = []

    for ev in week_events:
        raw_summary = (ev.get("summary") or "Untitled").strip()
        start = ev.get("start", {})
        end   = ev.get("end", {})

        if "dateTime" in start:
            s_dt = datetime.fromisoformat(start["dateTime"].replace("Z", "+00:00")).astimezone(tz)
            e_dt = (
                datetime.fromisoformat(end["dateTime"].replace("Z", "+00:00")).astimezone(tz)
                if "dateTime" in end
                else s_dt + timedelta(hours=1)
            )
            ev_date = s_dt.strftime("%Y-%m-%d")
            time_label = f"{s_dt.strftime('%H:%M')}–{e_dt.strftime('%H:%M')}"
            sort_key = s_dt.strftime("%H:%M")
        elif "date" in start:
            ev_date = start["date"]
            time_label = "All day"
            sort_key = "99:99"
        else:
            continue

        if ev_date not in days_map:
            continue

        clean_title = strip_status_icons(raw_summary) or raw_summary
        if raw_summary.startswith("✅"):
            status = "done"
            total_done += 1
            days_map[ev_date]["done"] += 1
        elif raw_summary.startswith("❌"):
            status = "missed"
            total_missed += 1
            days_map[ev_date]["missed"] += 1
        elif ev_date < today_str:
            status = "unmarked"
            total_unmarked += 1
            days_map[ev_date]["unmarked"] += 1
            unmarked_past.append({
                "event_id": ev.get("id", ""),
                "date":     ev_date,
                "day":      days_map[ev_date]["day"],
                "title":    clean_title,
                "time":     time_label,
            })
        else:
            status = "upcoming"
            total_upcoming += 1
            days_map[ev_date]["upcoming"] += 1

        days_map[ev_date]["tasks"].append({
            "event_id": ev.get("id", ""),
            "title":    clean_title,
            "time":     time_label,
            "status":   status,
            "_sort":    sort_key,
        })

    days_list = []
    for d_str in week_dates:
        d = days_map[d_str]
        d["tasks"].sort(key=lambda t: t["_sort"])
        for t in d["tasks"]:
            t.pop("_sort", None)
        days_list.append(d)

    reviewed_total = total_done + total_missed
    completion_pct = round((total_done / reviewed_total) * 100) if reviewed_total > 0 else 0

    # Evaluate habit targets for the target week (reference Sunday if past week)
    habit_ref = now if week_offset == 0 else sunday.replace(hour=23, minute=0)
    habit_report = evaluate_weekly_habit_targets(week_events, timezone, reference_dt=habit_ref)
    streak_source = history_events if history_events is not None else week_events
    habits_out = []
    for h in habit_report.get("habits", []):
        s = get_streak(h["name"], timezone)
        ws = get_weekly_streak(
            h.get("_habit_row") or h,
            history_events=streak_source,
            timezone=timezone,
            reference_dt=habit_ref,
        )
        target = max(1, h["weekly_target"])
        pct = min(100, round((h["completed"] / target) * 100))
        habits_out.append({
            "name":                h["name"],
            "completed":           h["completed"],
            "weekly_target":       h["weekly_target"],
            "scheduled":           h["scheduled"],
            "duration_mins":       h["duration_mins"],
            "pct":                 pct,
            "streak":              s["current"],
            "streak_emoji":        streak_emoji(s["current"]),
            "weekly_streak":       ws["current_weeks"],
            "best_weekly_streak":  ws["best_weeks"],
            "weekly_streak_emoji": ws["emoji"],
            "week_dots":           h.get("week_dots", ["none"] * 7),
            "urgent":              h["urgent"],
        })

    # Motivation copy
    if reviewed_total == 0:
        motivation = "Fresh week ahead — let's build momentum!"
    elif completion_pct >= 85:
        motivation = "Unstoppable week! You're crushing your plan."
    elif completion_pct >= 65:
        motivation = "Strong consistency — keep the streak rolling!"
    elif completion_pct >= 40:
        motivation = "Solid progress — every ✅ counts!"
    else:
        motivation = "Tough week so far — pick one win today to turn it around!"

    return {
        "week_offset": week_offset,
        "week_label":  f"{monday.strftime('%d %b')} – {sunday.strftime('%d %b %Y')}",
        "week_start":  monday.strftime("%Y-%m-%d"),
        "week_end":    sunday.strftime("%Y-%m-%d"),
        "today":       today_str,
        "summary": {
            "done":           total_done,
            "missed":         total_missed,
            "upcoming":       total_upcoming,
            "unmarked":       total_unmarked,
            "total":          total_done + total_missed + total_upcoming + total_unmarked,
            "completion_pct": completion_pct,
            "motivation":     motivation,
        },
        "days":          days_list,
        "unmarked_past": unmarked_past,
        "habits":        habits_out,
    }


# ── Routes ────────────────────────────────────────────────────────────────────

@webapp_bp.route("/app")
def mini_app_home():
    _, _, tz_name, user_name = _get_bot_runtime()
    return render_template("dashboard.html", user_name=user_name, timezone=tz_name)


@webapp_bp.route("/api/weekly_stats", methods=["GET"])
def api_weekly_stats():
    auth_err = _require_auth()
    if auth_err:
        return auth_err

    _, _, tz_name, _ = _get_bot_runtime()
    try:
        week_offset = max(-12, min(4, int(request.args.get("week_offset", 0))))
    except ValueError:
        week_offset = 0

    tz = pytz.timezone(tz_name)
    now = datetime.now(tz)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    monday = (today - timedelta(days=today.weekday())) + timedelta(weeks=week_offset)
    sunday_end = (monday + timedelta(days=6)).replace(hour=23, minute=59, second=59, microsecond=0)

    try:
        events = get_events_in_range(monday, sunday_end, tz_name)
        hist_start = monday - timedelta(weeks=11)
        history_events = get_events_in_range(hist_start, sunday_end, tz_name)
    except Exception as e:
        logger.error("Mini App calendar fetch failed: %s", e)
        return jsonify({"error": f"Couldn't load Google Calendar: {e}"}), 500

    data = compute_weekly_dashboard_data(
        events,
        tz_name,
        week_offset=week_offset,
        reference_dt=now,
        history_events=history_events,
    )
    return jsonify(data)


@webapp_bp.route("/api/task_status", methods=["POST"])
def api_task_status():
    auth_err = _require_auth()
    if auth_err:
        return auth_err

    body = request.get_json(silent=True) or {}
    event_id = (body.get("event_id") or "").strip()
    status   = (body.get("status") or "").strip().lower()
    if not event_id or status not in ("done", "missed", "pending"):
        return jsonify({"error": "Invalid event_id or status"}), 400

    try:
        if status == "done":
            mark_task_complete(event_id, True)
        elif status == "pending":
            mark_task_complete(event_id, False)
        elif status == "missed":
            # Ensure even a previously ✅ event can be switched to ❌ cleanly
            mark_task_complete(event_id, False)
            mark_task_incomplete(event_id)
    except Exception as e:
        logger.error("Mini App toggle task failed: %s", e)
        return jsonify({"error": str(e)}), 500

    return jsonify({"ok": True, "event_id": event_id, "status": status})


@webapp_bp.route("/api/habits", methods=["POST"])
def api_add_habit():
    auth_err = _require_auth()
    if auth_err:
        return auth_err

    body = request.get_json(silent=True) or {}
    rule = (body.get("rule") or "").strip()
    if not rule:
        return jsonify({"error": "Please enter a habit rule"}), 400

    saved = add_habit(rule, update_if_exists=True)
    if not saved:
        return jsonify({"error": "Could not save habit"}), 400
    return jsonify({"ok": True, "habit": saved})


@webapp_bp.route("/api/habits", methods=["DELETE"])
def api_delete_habit():
    auth_err = _require_auth()
    if auth_err:
        return auth_err

    body = request.get_json(silent=True) or {}
    name = (body.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Missing habit name"}), 400

    if not remove_habit(name):
        return jsonify({"error": f"Habit '{name}' not found"}), 404
    return jsonify({"ok": True, "removed": name})
