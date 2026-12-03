"""
routine_predictor.py — Mines 6 weeks of Google Calendar history + explicit routines
to predict next week's Mon-Sun schedule and confirm it in Telegram.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from datetime import datetime, timedelta
import pytz

import ai_client
import db
from google_calendar import (
    create_structured_event,
    get_events_in_range,
    strip_status_icons,
)

logger = logging.getLogger(__name__)

WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def get_target_week_dates(timezone: str = "Asia/Tokyo", reference_dt: datetime | None = None) -> list[dict]:
    """
    Return the upcoming Monday–Sunday date list:
      [{"day": "Monday", "date": "2026-12-07"}, ...]
    If today is Sunday, next Monday is tomorrow (+1 day).
    If today is Mon-Sat, targets the upcoming Monday.
    """
    tz  = pytz.timezone(timezone)
    now = reference_dt.astimezone(tz) if reference_dt else datetime.now(tz)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)

    days_until_monday = (7 - today.weekday()) % 7
    if days_until_monday == 0:
        days_until_monday = 7
    next_monday = today + timedelta(days=days_until_monday)

    return [
        {
            "day":  WEEKDAYS[i],
            "date": (next_monday + timedelta(days=i)).strftime("%Y-%m-%d"),
        }
        for i in range(7)
    ]


def _parse_event_times(event: dict, tz) -> tuple[str | None, str | None, str | None, str | None]:
    """Return (date_str, day_name, start_hhmm, end_hhmm) for a Google Calendar event."""
    start = event.get("start", {})
    end   = event.get("end", {})

    if "dateTime" in start:
        s_dt = datetime.fromisoformat(start["dateTime"].replace("Z", "+00:00")).astimezone(tz)
        e_dt = (
            datetime.fromisoformat(end["dateTime"].replace("Z", "+00:00")).astimezone(tz)
            if "dateTime" in end
            else s_dt + timedelta(hours=1)
        )
        return (
            s_dt.strftime("%Y-%m-%d"),
            WEEKDAYS[s_dt.weekday()],
            s_dt.strftime("%H:%M"),
            e_dt.strftime("%H:%M"),
        )
    elif "date" in start:
        d = datetime.strptime(start["date"], "%Y-%m-%d")
        return start["date"], WEEKDAYS[d.weekday()], None, None

    return None, None, None, None


def mine_recurring_patterns(events: list[dict], timezone: str = "Asia/Tokyo", min_occurrences: int = 2) -> list[dict]:
    """
    Analyze historical events and return recurring (day_of_week, title) clusters
    with typical time slot, frequency, and completion rate.
    """
    tz = pytz.timezone(timezone)
    clusters = defaultdict(lambda: {
        "display_titles": Counter(),
        "time_slots":     Counter(),
        "dates":          set(),
        "completed":      0,
        "missed":         0,
    })

    for ev in events:
        raw_summary = ev.get("summary", "").strip()
        if not raw_summary:
            continue
        clean_title = strip_status_icons(raw_summary)
        if not clean_title:
            continue

        date_str, day_name, start_hm, end_hm = _parse_event_times(ev, tz)
        if not date_str or not day_name:
            continue

        key = (day_name, clean_title.lower())
        c = clusters[key]
        c["display_titles"][clean_title] += 1
        c["time_slots"][(start_hm, end_hm)] += 1
        c["dates"].add(date_str)
        if raw_summary.startswith("✅"):
            c["completed"] += 1
        elif raw_summary.startswith("❌"):
            c["missed"] += 1

    patterns = []
    for (day_name, _), c in clusters.items():
        occurrences = len(c["dates"])
        if occurrences < min_occurrences:
            continue
        title = c["display_titles"].most_common(1)[0][0]
        start_hm, end_hm = c["time_slots"].most_common(1)[0][0]
        tracked = c["completed"] + c["missed"]
        completion_rate = round((c["completed"] / tracked) * 100) if tracked > 0 else None

        patterns.append({
            "day":             day_name,
            "title":           title,
            "start_time":      start_hm,
            "end_time":        end_hm,
            "occurrences":     occurrences,
            "completion_rate": completion_rate,
        })

    patterns.sort(key=lambda p: (WEEKDAYS.index(p["day"]), -p["occurrences"], p["start_time"] or "99:99"))
    return patterns


def extract_unfinished_tasks(events: list[dict], timezone: str = "Asia/Tokyo", days_back: int = 7, reference_dt: datetime | None = None) -> list[dict]:
    """Return events marked ❌ within the last `days_back` days."""
    tz  = pytz.timezone(timezone)
    now = reference_dt.astimezone(tz) if reference_dt else datetime.now(tz)
    cutoff_str = (now - timedelta(days=days_back)).strftime("%Y-%m-%d")

    unfinished = []
    for ev in events:
        raw_summary = ev.get("summary", "").strip()
        if not raw_summary.startswith("❌"):
            continue
        date_str, day_name, start_hm, end_hm = _parse_event_times(ev, tz)
        if not date_str or date_str < cutoff_str:
            continue
        unfinished.append({
            "date":       date_str,
            "day":        day_name,
            "title":      strip_status_icons(raw_summary),
            "start_time": start_hm,
            "end_time":   end_hm,
        })
    return unfinished


def summarize_existing_week(events: list[dict], timezone: str = "Asia/Tokyo") -> list[dict]:
    """Compact summary of events already on next week's calendar."""
    tz = pytz.timezone(timezone)
    result = []
    for ev in events:
        raw_summary = ev.get("summary", "").strip()
        if not raw_summary:
            continue
        date_str, day_name, start_hm, end_hm = _parse_event_times(ev, tz)
        if not date_str:
            continue
        result.append({
            "date":       date_str,
            "day":        day_name,
            "title":      strip_status_icons(raw_summary),
            "start_time": start_hm,
            "end_time":   end_hm,
        })
    return result


def expand_explicit_routines(routines: list[dict], target_week_dates: list[dict]) -> list[dict]:
    """Expand DB routine rules ('daily', 'weekday', 'weekend', 'monday'..) onto concrete dates."""
    expanded = []
    for r in routines:
        rule = r["day_of_week"].strip().lower()
        for td in target_week_dates:
            day_lower = td["day"].lower()
            matches = (
                rule == "daily"
                or (rule in ("weekday", "weekdays") and day_lower in ("monday", "tuesday", "wednesday", "thursday", "friday"))
                or (rule in ("weekend", "weekends") and day_lower in ("saturday", "sunday"))
                or rule == day_lower
                or rule == day_lower[:3]
            )
            if matches:
                expanded.append({
                    "date":       td["date"],
                    "day":        td["day"],
                    "title":      r["title"],
                    "start_time": r.get("start_time"),
                    "end_time":   r.get("end_time"),
                    "reason":     "Saved routine",
                    "selected":   True,
                })
    return expanded


def _deterministic_fallback(
    recurring_patterns: list[dict],
    existing_next_week: list[dict],
    explicit_routines: list[dict],
    target_week_dates: list[dict],
) -> list[dict]:
    """Build next week's schedule without LLM if GEMINI_API_KEY is not configured."""
    day_to_date = {d["day"]: d["date"] for d in target_week_dates}
    existing_keys = {(e["date"], e["title"].lower()) for e in existing_next_week}

    proposed = []
    seen = set(existing_keys)

    # 1. Explicit routines first
    for item in expand_explicit_routines(explicit_routines, target_week_dates):
        k = (item["date"], item["title"].lower())
        if k not in seen:
            seen.add(k)
            proposed.append(item)

    # 2. Recurring historical patterns
    for p in recurring_patterns:
        date_str = day_to_date.get(p["day"])
        if not date_str:
            continue
        k = (date_str, p["title"].lower())
        if k in seen:
            continue
        seen.add(k)
        proposed.append({
            "date":       date_str,
            "day":        p["day"],
            "title":      p["title"],
            "start_time": p["start_time"],
            "end_time":   p["end_time"],
            "reason":     f"Recurring ({p['occurrences']}x in 6 wks)",
            "selected":   True,
        })

    proposed.sort(key=lambda x: (x["date"], x["start_time"] or "99:99"))
    return proposed


def generate_weekly_proposal(timezone: str = "Asia/Tokyo", history_weeks: int = 6) -> dict:
    """
    Main entry point: mines past calendar history + explicit routines, generates
    next week's Mon-Sun proposal (via Gemini if configured, else statistical fallback),
    persists it in SQLite, and returns the proposal dict.
    """
    tz  = pytz.timezone(timezone)
    now = datetime.now(tz)
    target_week_dates = get_target_week_dates(timezone, now)

    hist_start = (now - timedelta(weeks=history_weeks)).replace(hour=0, minute=0, second=0, microsecond=0)
    hist_end   = now.replace(hour=23, minute=59, second=59, microsecond=0)
    history_events = get_events_in_range(hist_start, hist_end, timezone)

    next_start = tz.localize(datetime.strptime(target_week_dates[0]["date"], "%Y-%m-%d"))
    next_end   = tz.localize(datetime.strptime(target_week_dates[-1]["date"], "%Y-%m-%d").replace(hour=23, minute=59, second=59))
    next_week_events = get_events_in_range(next_start, next_end, timezone)

    recurring_patterns = mine_recurring_patterns(history_events, timezone)
    unfinished_tasks   = extract_unfinished_tasks(history_events, timezone, reference_dt=now)
    existing_next_week = summarize_existing_week(next_week_events, timezone)
    explicit_routines  = db.list_routines()

    used_ai = False
    if ai_client.is_ai_configured() and (recurring_patterns or unfinished_tasks or explicit_routines):
        try:
            items = ai_client.predict_weekly_plan(
                recurring_patterns=recurring_patterns,
                unfinished_tasks=unfinished_tasks,
                existing_next_week=existing_next_week,
                explicit_routines=explicit_routines,
                target_week_dates=target_week_dates,
                timezone=timezone,
            )
            used_ai = True
        except Exception as e:
            logger.warning("Gemini weekly prediction failed, falling back to statistical predictor: %s", e)
            items = _deterministic_fallback(recurring_patterns, existing_next_week, explicit_routines, target_week_dates)
    else:
        items = _deterministic_fallback(recurring_patterns, existing_next_week, explicit_routines, target_week_dates)

    week_start = target_week_dates[0]["date"]
    proposal_id = db.save_weekly_proposal(week_start, items)
    return {
        "proposal_id": proposal_id,
        "week_start":  week_start,
        "week_end":    target_week_dates[-1]["date"],
        "items":       items,
        "used_ai":     used_ai,
    }


def commit_weekly_proposal(proposal_id: int, timezone: str = "Asia/Tokyo") -> list[dict]:
    """Insert all selected items from a weekly proposal into Google Calendar."""
    proposal = db.get_weekly_proposal(proposal_id)
    if not proposal or proposal["status"] != "pending":
        return []

    created = []
    for item in proposal["items"]:
        if not item.get("selected", True):
            continue
        desc = f"Weekly plan by Daily Planner Bot ({item.get('reason', 'Routine')})"
        event_id, html_link = create_structured_event(
            title=item["title"],
            date_str=item["date"],
            start_time=item.get("start_time"),
            end_time=item.get("end_time"),
            description=desc,
            timezone=timezone,
            prefix="🤖 ",
        )
        created.append({**item, "event_id": event_id, "html_link": html_link})

    db.update_weekly_proposal_status(proposal_id, "approved")
    return created
