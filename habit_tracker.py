"""
habit_tracker.py — Rule-based habit management, weekly targets, keyword calendar matching,
strict ✅ completion tracking, unmarked past-event flagging, streaks, and rewards.
"""

from __future__ import annotations

import calendar
import json
import os
import re
from datetime import datetime, timedelta
import pytz

import db
from google_calendar import (
    create_structured_event,
    find_free_slots,
    get_events_in_range,
    strip_status_icons,
)

HABITS_FILE = "habits.json"

__all__ = [
    "parse_habit_rule",
    "add_habit",
    "set_reward",
    "remove_habit",
    "list_habits",
    "mark_habit",
    "get_habits_for_date",
    "get_streak",
    "get_weekly_streak",
    "streak_emoji",
    "weekly_streak_emoji",
    "get_weekly_summary",
    "get_monthly_progress",
    "check_month_complete",
    "event_matches_habit",
    "evaluate_weekly_habit_targets",
    "build_daily_habit_plan",
    "schedule_habit_suggestion_item",
]

_STOPWORDS = {
    "a", "an", "the", "to", "for", "of", "in", "on", "at", "with", "my",
    "practice", "practicing", "practising", "session", "daily", "weekly",
    "time", "times", "min", "mins", "minute", "minutes", "hr", "hrs", "hour", "hours",
    "every", "day", "days", "week", "per",
}

_MIGRATED = False


# ── Storage & one-time migration from habits.json ─────────────────────────────

def _ensure_migrated():
    global _MIGRATED
    if _MIGRATED:
        return
    _MIGRATED = True
    db.init_db()
    if db.list_habit_rows():
        return
    if not os.path.exists(HABITS_FILE):
        return
    try:
        with open(HABITS_FILE) as f:
            legacy = json.load(f)
        for key, h in legacy.items():
            name = h.get("name") or key
            db.upsert_habit(
                key=key.strip().lower(),
                name=name,
                weekly_target=7,
                duration_mins=60,
                preferred_window="any",
                keywords=_derive_keywords(name),
                reward=h.get("reward"),
                created=h.get("created"),
            )
            for d_str, done in (h.get("log") or {}).items():
                db.set_habit_log(key.strip().lower(), d_str, bool(done))
    except Exception:
        pass


def _derive_keywords(name: str) -> list[str]:
    """Build smart word-boundary matching keywords from a habit name."""
    norm = re.sub(r"[^\w\s-]", " ", name.lower()).strip()
    keywords = []
    if norm:
        keywords.append(norm)

    words = [w for w in re.split(r"[\s\-_/]+", norm) if len(w) >= 3 and w not in _STOPWORDS]
    # Include individual distinctive words (e.g. 'gym', 'voicetube', 'book')
    for w in words:
        if w not in keywords:
            keywords.append(w)
    # Include 2-word phrases (e.g. 'oral english', 'read book')
    for i in range(len(words) - 1):
        phrase = f"{words[i]} {words[i + 1]}"
        if phrase not in keywords:
            keywords.append(phrase)
    return keywords


# ── Natural Rule Parsing ──────────────────────────────────────────────────────

def parse_habit_rule(raw_text: str) -> dict:
    """
    Parse natural habit descriptions into structured rules.

    Examples:
      "Gym - 4 times a week"
      "Read book 3 times a week"
      "VoiceTube oral English practicing 30 mins 4 times a week"
      "Gym | 4x/week | 60m | evening"
      "Exercise" -> weekly_target=7, duration_mins=60, preferred_window='any'
    """
    text = raw_text.strip()
    weekly_target = 7
    duration_mins = 60
    preferred_window = "any"

    # Extract preferred window (morning / afternoon / evening)
    win_match = re.search(r"\b(morning|afternoon|evening)\b", text, re.IGNORECASE)
    if win_match:
        preferred_window = win_match.group(1).lower()
        text = re.sub(r"\b(?:in the\s+)?(morning|afternoon|evening)\b", "", text, count=1, flags=re.IGNORECASE)

    # Extract weekly frequency: "4 times a week", "4 times/week", "4x a week", "4x/wk", "4/week"
    freq_match = re.search(
        r"\b([1-7])\s*(?:times?\s*(?:a|per|/)\s*week|x\s*(?:a|per|/)?\s*(?:week|wk)|/\s*(?:week|wk))\b",
        text,
        re.IGNORECASE,
    )
    if freq_match:
        weekly_target = int(freq_match.group(1))
        text = text[:freq_match.start()] + " " + text[freq_match.end():]
    elif re.search(r"\b(?:every\s*day|daily)\b", text, re.IGNORECASE):
        weekly_target = 7
        text = re.sub(r"\b(?:every\s*day|daily)\b", "", text, count=1, flags=re.IGNORECASE)

    # Extract duration: "30 mins", "45m", "1.5 hours", "1 hr"
    dur_min_match = re.search(r"\b(\d{1,3})\s*(?:mins?|minutes?|m)\b", text, re.IGNORECASE)
    dur_hr_match  = re.search(r"\b(\d+(?:\.\d+)?)\s*(?:hrs?|hours?|h)\b", text, re.IGNORECASE)
    if dur_min_match:
        duration_mins = max(10, min(240, int(dur_min_match.group(1))))
        text = text[:dur_min_match.start()] + " " + text[dur_min_match.end():]
    elif dur_hr_match:
        duration_mins = max(15, min(240, int(round(float(dur_hr_match.group(1)) * 60))))
        text = text[:dur_hr_match.start()] + " " + text[dur_hr_match.end():]

    # Clean separators & extra spaces
    name = re.sub(r"\s*[\|\-–—,]+\s*$", "", text)
    name = re.sub(r"^\s*[\|\-–—,]+\s*", "", name)
    name = re.sub(r"\s*\|\s*", " ", name)
    name = re.sub(r"\s{2,}", " ", name).strip(" -–—,")

    if not name:
        name = raw_text.strip()

    return {
        "name":             name,
        "weekly_target":    weekly_target,
        "duration_mins":    duration_mins,
        "preferred_window": preferred_window,
        "keywords":         _derive_keywords(name),
    }


# ── CRUD ──────────────────────────────────────────────────────────────────────

def add_habit(
    name: str,
    reward: str | None = None,
    weekly_target: int | None = None,
    duration_mins: int | None = None,
    preferred_window: str | None = None,
    update_if_exists: bool = False,
) -> dict | bool:
    """
    Add a habit (supports natural rule strings like 'Gym - 4 times a week').
    Returns the saved habit dict if created/updated, or False if it already exists and update_if_exists=False.
    """
    _ensure_migrated()
    parsed = parse_habit_rule(name)
    clean_name = parsed["name"]
    key = clean_name.strip().lower()

    existing = db.get_habit_row(key)
    if existing and not update_if_exists:
        return False

    wt  = weekly_target if weekly_target is not None else parsed["weekly_target"]
    dur = duration_mins if duration_mins is not None else parsed["duration_mins"]
    win = preferred_window if preferred_window is not None else parsed["preferred_window"]

    db.upsert_habit(
        key=key,
        name=clean_name,
        weekly_target=wt,
        duration_mins=dur,
        preferred_window=win,
        keywords=parsed["keywords"],
        reward=reward.strip() if reward else (existing["reward"] if existing else None),
    )
    return db.get_habit_row(key)


def set_reward(name: str, reward: str) -> bool:
    _ensure_migrated()
    return db.set_habit_reward_row(name.strip().lower(), reward.strip())


def remove_habit(name: str) -> bool:
    _ensure_migrated()
    return db.delete_habit_row(name.strip().lower())


def list_habits() -> list[dict]:
    _ensure_migrated()
    rows = db.list_habit_rows()
    for r in rows:
        r["log"] = db.get_habit_logs(r["key"])
    return rows


# ── Daily logging ─────────────────────────────────────────────────────────────

def mark_habit(name: str, done: bool, date: str | None = None) -> bool:
    _ensure_migrated()
    key = name.strip().lower()
    if not db.get_habit_row(key):
        return False
    if date is None:
        date = datetime.now().strftime("%Y-%m-%d")
    db.set_habit_log(key, date, done)
    return True


def get_habits_for_date(date: str) -> list[dict]:
    _ensure_migrated()
    result = []
    for h in list_habits():
        done = h["log"].get(date, None)
        result.append({
            "name":          h["name"],
            "done":          done,
            "date":          date,
            "reward":        h.get("reward"),
            "weekly_target": h.get("weekly_target", 7),
            "duration_mins": h.get("duration_mins", 60),
        })
    return result


# ── Streaks ───────────────────────────────────────────────────────────────────

def get_streak(name: str, timezone: str = "Asia/Tokyo") -> dict:
    _ensure_migrated()
    key = name.strip().lower()
    if not db.get_habit_row(key):
        return {"current": 0, "best": 0}

    log        = db.get_habit_logs(key)
    tz         = pytz.timezone(timezone)
    today      = datetime.now(tz).strftime("%Y-%m-%d")
    check_date = datetime.now(tz)

    if today not in log:
        check_date = check_date - timedelta(days=1)

    current_streak = 0
    while True:
        date_str = check_date.strftime("%Y-%m-%d")
        if log.get(date_str) is True:
            current_streak += 1
            check_date = check_date - timedelta(days=1)
        else:
            break

    best_streak  = 0
    run          = 0
    sorted_dates = sorted(log.keys())
    for i, d in enumerate(sorted_dates):
        if log[d] is True:
            run += 1
            if i > 0:
                prev = datetime.strptime(sorted_dates[i - 1], "%Y-%m-%d")
                curr = datetime.strptime(d, "%Y-%m-%d")
                if (curr - prev).days != 1:
                    run = 1
            best_streak = max(best_streak, run)
        else:
            run = 0

    return {"current": current_streak, "best": best_streak}


def streak_emoji(streak: int) -> str:
    if streak >= 30: return "🏆"
    if streak >= 14: return "⚡"
    if streak >= 7:  return "🔥"
    if streak >= 3:  return "✨"
    return "🌱"


def weekly_streak_emoji(weeks: int) -> str:
    if weeks >= 8: return "🏆"
    if weeks >= 4: return "⚡"
    if weeks >= 2: return "🔥"
    if weeks >= 1: return "✨"
    return "🌱"


def get_weekly_streak(
    habit: dict,
    history_events: list[dict] | None = None,
    timezone: str = "Asia/Tokyo",
    max_weeks: int = 12,
    reference_dt: datetime | None = None,
) -> dict:
    """
    Compute consecutive Mon–Sun weeks where `habit` met its `weekly_target`
    (counting both ✅ habit logs and ✅ matching Google Calendar events).
    Rest days within a week do NOT break a weekly streak.

    Returns {"current_weeks": int, "best_weeks": int, "emoji": str}.
    """
    tz  = pytz.timezone(timezone)
    now = reference_dt.astimezone(tz) if reference_dt else datetime.now(tz)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    this_monday = today - timedelta(days=today.weekday())
    target = max(1, int(habit.get("weekly_target", 7)))

    # Collect all completed dates (YYYY-MM-DD) from habit logs + ✅ calendar events
    completed_dates: set[str] = {
        d for d, done in (habit.get("log") or {}).items() if done is True
    }
    for ev in (history_events or []):
        raw_summary = (ev.get("summary") or "").strip()
        if not raw_summary.startswith("✅"):
            continue
        if not event_matches_habit(raw_summary, habit):
            continue
        ev_date = _extract_event_date(ev, tz)
        if ev_date:
            completed_dates.add(ev_date)

    # Evaluate each week from oldest -> current week
    week_hits: list[bool] = []
    for w_ago in range(max_weeks - 1, -1, -1):
        wk_mon = this_monday - timedelta(weeks=w_ago)
        wk_dates = {(wk_mon + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(7)}
        done_in_wk = len(completed_dates & wk_dates)
        week_hits.append(done_in_wk >= target)

    # Best consecutive run across the window
    best_weeks = 0
    run = 0
    for hit in week_hits:
        if hit:
            run += 1
            best_weeks = max(best_weeks, run)
        else:
            run = 0

    # Current streak: if current week already hit target, include it;
    # otherwise start counting from last week so you don't lose your streak mid-week.
    idx = len(week_hits) - 1
    if not week_hits[idx]:
        idx -= 1
    current_weeks = 0
    while idx >= 0 and week_hits[idx]:
        current_weeks += 1
        idx -= 1

    return {
        "current_weeks": current_weeks,
        "best_weeks":    best_weeks,
        "emoji":         weekly_streak_emoji(current_weeks),
    }


# ── Monthly progress & rewards ────────────────────────────────────────────────

def get_monthly_progress(name: str, year: int | None = None, month: int | None = None, timezone: str = "Asia/Tokyo") -> dict:
    _ensure_migrated()
    key = name.strip().lower()
    row = db.get_habit_row(key)
    if not row:
        return {}

    tz = pytz.timezone(timezone)
    if year is None or month is None:
        now   = datetime.now(tz)
        year  = now.year
        month = now.month

    days_in_month = calendar.monthrange(year, month)[1]
    log           = db.get_habit_logs(key)
    reward        = row.get("reward")
    weekly_target = row.get("weekly_target", 7)

    days_done = 0
    for day in range(1, days_in_month + 1):
        date_str = "%04d-%02d-%02d" % (year, month, day)
        if log.get(date_str) is True:
            days_done += 1

    tz_now       = datetime.now(tz)
    days_elapsed = min(tz_now.day, days_in_month) if (tz_now.year == year and tz_now.month == month) else days_in_month

    month_target   = days_in_month if weekly_target >= 7 else max(1, round(weekly_target * days_in_month / 7))
    elapsed_target = max(1, round(weekly_target * days_elapsed / 7)) if weekly_target < 7 else max(1, days_elapsed)
    completion_rate = min(100.0, (days_done / elapsed_target * 100)) if elapsed_target > 0 else 0.0
    reward_earned   = days_done >= month_target

    return {
        "name":            row["name"],
        "year":            year,
        "month":           month,
        "days_done":       days_done,
        "days_elapsed":    days_elapsed,
        "days_in_month":   month_target,
        "weekly_target":   weekly_target,
        "completion_rate": completion_rate,
        "reward":          reward,
        "reward_earned":   reward_earned,
    }


def check_month_complete(timezone: str = "Asia/Tokyo") -> list[dict]:
    tz  = pytz.timezone(timezone)
    now = datetime.now(tz)
    if now.day == 1:
        first_of_month = now.replace(day=1)
        last_month     = first_of_month - timedelta(days=1)
        year, month    = last_month.year, last_month.month
    else:
        year, month = now.year, now.month

    earned = []
    for habit in list_habits():
        progress = get_monthly_progress(habit["name"], year, month, timezone)
        if progress.get("reward_earned") and progress.get("reward"):
            earned.append(progress)
    return earned


# ── Weekly summary ────────────────────────────────────────────────────────────

def get_weekly_summary(timezone: str = "Asia/Tokyo") -> dict:
    _ensure_migrated()
    tz    = pytz.timezone(timezone)
    today = datetime.now(tz)
    dates = [(today - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(6, -1, -1)]

    summary = {}
    for habit in list_habits():
        log    = habit["log"]
        days   = [log.get(d) for d in dates]
        done   = [d for d in days if d is True]
        target = habit.get("weekly_target", 7)
        rate   = min(100.0, len(done) / max(1, target) * 100)
        streak = get_streak(habit["name"], timezone)["current"]
        summary[habit["name"]] = {
            "days":          days,
            "dates":         dates,
            "done_count":    len(done),
            "weekly_target": target,
            "rate":          rate,
            "streak":        streak,
            "reward":        habit.get("reward"),
        }

    return {"habits": summary, "dates": dates}


# ── Keyword Calendar Matching & Weekly Target Pace Engine ─────────────────────

def event_matches_habit(event_summary: str, habit: dict) -> bool:
    """
    Match a calendar event title (e.g. '🤖 Gym - Chest Muscle') to a habit
    (e.g. 'Gym') using case-insensitive word-boundary keyword matching.
    """
    clean = strip_status_icons(event_summary or "").lower()
    if not clean:
        return False

    keywords = habit.get("keywords") or _derive_keywords(habit.get("name", ""))
    for kw in keywords:
        kw = kw.strip().lower()
        if not kw:
            continue
        if re.search(r"\b" + re.escape(kw) + r"\b", clean):
            return True
    return False


def _extract_event_date(event: dict, tz) -> str | None:
    start = event.get("start", {})
    if "dateTime" in start:
        dt = datetime.fromisoformat(start["dateTime"].replace("Z", "+00:00")).astimezone(tz)
        return dt.strftime("%Y-%m-%d")
    if "date" in start:
        return start["date"]
    return None


def evaluate_weekly_habit_targets(
    week_events: list[dict],
    timezone: str = "Asia/Tokyo",
    reference_dt: datetime | None = None,
) -> dict:
    """
    Evaluate Mon–Sun progress for every habit against its weekly target.

    Strict completion rules:
      - Past days (Mon -> yesterday):
          * ONLY events with '✅' (or habit_logs[date] == True) count as Completed.
          * Past matching events still marked '🤖' (or unmarked, neither ✅ nor ❌)
            do NOT count as completed — they are returned in `unconfirmed_past`
            so the bot flags them and asks the user to confirm done/missed!
      - Today -> Sunday:
          * '✅' counts as Completed.
          * '🤖' / unmarked counts as Scheduled upcoming (won't nag to add again).
          * '❌' counts as Missed.
    """
    _ensure_migrated()
    tz  = pytz.timezone(timezone)
    now = reference_dt.astimezone(tz) if reference_dt else datetime.now(tz)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today_str = today.strftime("%Y-%m-%d")

    monday = today - timedelta(days=today.weekday())
    sunday = monday + timedelta(days=6)
    week_dates = [(monday + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(7)]
    week_date_set = set(week_dates)
    days_left = 7 - today.weekday()  # inclusive of today through Sunday

    habits = list_habits()
    habit_statuses = []
    unconfirmed_past = []
    seen_unconfirmed_ids = set()
    needs_scheduling_today = []

    for h in habits:
        target = h.get("weekly_target", 7)
        completed_dates = set()
        scheduled_dates = set()
        scheduled_today = False
        habit_unconfirmed = []

        # 1. Include explicit ✅ habit check-in logs from this week
        for d_str in week_dates:
            if h["log"].get(d_str) is True:
                completed_dates.add(d_str)

        # 2. Scan this week's calendar events matching this habit's keywords
        for ev in week_events:
            raw_summary = (ev.get("summary") or "").strip()
            if not event_matches_habit(raw_summary, h):
                continue
            ev_date = _extract_event_date(ev, tz)
            if not ev_date or ev_date not in week_date_set:
                continue

            is_done   = raw_summary.startswith("✅")
            is_missed = raw_summary.startswith("❌")

            if is_done:
                completed_dates.add(ev_date)
            elif is_missed:
                continue
            else:
                # Unmarked or 🤖 event
                if ev_date < today_str:
                    # Past unmarked event! Do NOT count as completed; flag for user confirmation.
                    if ev_date not in completed_dates:
                        ev_id = ev.get("id", "")
                        item = {
                            "event_id":    ev_id,
                            "date":        ev_date,
                            "summary":     raw_summary,
                            "clean_title": strip_status_icons(raw_summary),
                            "habit_name":  h["name"],
                        }
                        habit_unconfirmed.append(item)
                        if ev_id and ev_id not in seen_unconfirmed_ids:
                            seen_unconfirmed_ids.add(ev_id)
                            unconfirmed_past.append(item)
                else:
                    # Today or future scheduled event
                    if ev_date not in completed_dates:
                        scheduled_dates.add(ev_date)
                    if ev_date == today_str:
                        scheduled_today = True

        completed_count  = len(completed_dates)
        scheduled_count  = len(scheduled_dates)
        remaining_needed = max(0, target - completed_count - scheduled_count)
        completed_today  = today_str in completed_dates
        urgent           = remaining_needed > 0 and remaining_needed >= days_left

        status = {
            "name":             h["name"],
            "weekly_target":    target,
            "duration_mins":    h.get("duration_mins", 60),
            "preferred_window": h.get("preferred_window", "any"),
            "completed":        completed_count,
            "scheduled":        scheduled_count,
            "scheduled_today":  scheduled_today,
            "completed_today":  completed_today,
            "remaining_needed": remaining_needed,
            "unconfirmed_past": habit_unconfirmed,
            "urgent":           urgent,
            "week_dots": [
                "done" if d in completed_dates else ("scheduled" if d in scheduled_dates else "none")
                for d in week_dates
            ],
            "_habit_row":       h,
        }
        habit_statuses.append(status)

        if remaining_needed > 0 and not scheduled_today and not completed_today:
            needs_scheduling_today.append(status)

    return {
        "week_start":             monday.strftime("%Y-%m-%d"),
        "week_end":               sunday.strftime("%Y-%m-%d"),
        "today":                  today_str,
        "days_left":              days_left,
        "habits":                 habit_statuses,
        "unconfirmed_past":       unconfirmed_past,
        "needs_scheduling_today": needs_scheduling_today,
    }


def build_daily_habit_plan(timezone: str = "Asia/Tokyo") -> dict:
    """
    Fetch this week's Google Calendar events, evaluate weekly habit targets,
    find non-overlapping free slots today for any unscheduled habits still behind target,
    and persist the suggestion bundle in SQLite for Telegram one-tap buttons.
    """
    _ensure_migrated()
    tz  = pytz.timezone(timezone)
    now = datetime.now(tz)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    monday = today - timedelta(days=today.weekday())
    sunday_end = (monday + timedelta(days=6)).replace(hour=23, minute=59, second=59, microsecond=0)

    week_events = get_events_in_range(monday, sunday_end, timezone)
    report = evaluate_weekly_habit_targets(week_events, timezone, reference_dt=now)

    # Filter today's events for free-slot search
    today_str = report["today"]
    today_events = [e for e in week_events if _extract_event_date(e, tz) == today_str]

    suggestions = []
    reserved_slots = []
    for h in report["needs_scheduling_today"]:
        slots = find_free_slots(
            date_str=today_str,
            duration_mins=h["duration_mins"],
            timezone=timezone,
            preferred_window=h["preferred_window"],
            existing_events=today_events,
            reserved_slots=reserved_slots,
        )
        if slots:
            start_hm, end_hm = slots[0]
            reserved_slots.append((start_hm, end_hm))
        else:
            start_hm, end_hm = None, None

        suggestions.append({
            "habit_name":       h["name"],
            "date":             today_str,
            "start_time":       start_hm,
            "end_time":         end_hm,
            "duration_mins":    h["duration_mins"],
            "remaining_needed": h["remaining_needed"],
            "urgent":           h["urgent"],
            "added":            False,
        })

    suggestion_id = db.save_habit_suggestion(today_str, suggestions) if suggestions else None
    report["suggestion_id"] = suggestion_id
    report["suggestions"]   = suggestions
    return report


def schedule_habit_suggestion_item(suggestion_id: int, item_index: int, timezone: str = "Asia/Tokyo") -> dict | None:
    """Insert one suggested habit slot into Google Calendar and mark it added."""
    bundle = db.get_habit_suggestion(suggestion_id)
    if not bundle or bundle["status"] != "pending":
        return None
    items = bundle["items"]
    if not (0 <= item_index < len(items)):
        return None
    item = items[item_index]
    if item.get("added"):
        return item

    event_id, html_link = create_structured_event(
        title=item["habit_name"],
        date_str=item["date"],
        start_time=item.get("start_time"),
        end_time=item.get("end_time"),
        description=f"Weekly habit target by Daily Planner Bot ({item['duration_mins']}m)",
        timezone=timezone,
        prefix="🎯 ",
        color_id="10",
    )
    item["added"]     = True
    item["event_id"]  = event_id
    item["html_link"] = html_link
    db.update_habit_suggestion_items(suggestion_id, items)
    if all(i.get("added") for i in items):
        db.update_habit_suggestion_status(suggestion_id, "completed")
    return item
