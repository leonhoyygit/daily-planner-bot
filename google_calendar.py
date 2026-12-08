"""
google_calendar.py — Google Calendar sync with flexible date, time, and time-range parsing.

Supported task formats:
  "9am - Team standup"                  → today, 9:00-10:00am
  "9am-11am - Deep work"                → today, 9:00-11:00am (2 hours)
  "9:00-10:30 - Meeting"                → today, 9:00-10:30am
  "3pm tomorrow - Dentist"              → tomorrow, 3:00-4:00pm
  "Friday 2pm-4pm - Team dinner"        → next Friday, 2:00-4:00pm
  "2026-05-15 10am-12pm - Flight prep"  → May 15, 10:00am-12:00pm
  "Go for a walk"                       → today, all-day
  "Buy groceries tomorrow"              → tomorrow, all-day
"""

from __future__ import annotations

import os
import re
import base64
from datetime import datetime, timedelta
import pytz
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from google.auth.exceptions import RefreshError
from googleapiclient.discovery import build

# ── Decode Google credentials from Railway env vars ───────────────────────────
for _fname, _env_key in [
    ("credentials.json", "GOOGLE_CREDENTIALS_B64"),
    ("token.json",       "GOOGLE_TOKEN_B64"),
]:
    _val = os.environ.get(_env_key)
    if _val and not os.path.exists(_fname):
        with open(_fname, "w") as _f:
            _f.write(base64.b64decode(_val).decode())

SCOPES = [
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/gmail.readonly",
]
TOKEN_FILE = "token.json"
CREDS_FILE = "credentials.json"

DAY_NAMES = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

# Timezone aliases for easy switching
TIMEZONE_ALIASES = {
    "hk":      "Asia/Hong_Kong",
    "hongkong": "Asia/Hong_Kong",
    "japan":   "Asia/Tokyo",
    "tokyo":   "Asia/Tokyo",
    "jp":      "Asia/Tokyo",
    "us":      "America/New_York",
    "ny":      "America/New_York",
    "nyc":     "America/New_York",
    "la":      "America/Los_Angeles",
    "sf":      "America/Los_Angeles",
    "london":  "Europe/London",
    "uk":      "Europe/London",
    "sg":      "Asia/Singapore",
    "singapore": "Asia/Singapore",
}

TIMEZONE_DISPLAY = {
    "Asia/Hong_Kong":      "🇭🇰 Hong Kong (HKT)",
    "Asia/Tokyo":          "🇯🇵 Japan (JST)",
    "America/New_York":    "🇺🇸 US East (ET)",
    "America/Los_Angeles": "🇺🇸 US West (PT)",
    "Europe/London":       "🇬🇧 London (GMT/BST)",
    "Asia/Singapore":      "🇸🇬 Singapore (SGT)",
}


def resolve_timezone(tz_input: str) -> str:
    """Resolve a timezone alias or name to a valid pytz timezone string."""
    key = tz_input.strip().lower()
    if key in TIMEZONE_ALIASES:
        return TIMEZONE_ALIASES[key]
    # Try direct pytz lookup
    try:
        pytz.timezone(tz_input)
        return tz_input
    except pytz.UnknownTimeZoneError:
        return None


# ── Time range pattern — matches "9am-11am", "9:00-10:30", "14:00-16:00", "14-16" ─────
TIME_RANGE_PATTERN = re.compile(
    r"(\d{1,4}(?::\d{2})?\s*(?:am|pm)?)\s*[-–]\s*(\d{1,4}(?::\d{2})?\s*(?:am|pm)?)",
    re.IGNORECASE,
)

# Single time pattern
TIME_PATTERN = re.compile(
    r"(\d{1,4}(?::\d{2})?\s*(?:am|pm)|\d{2}:\d{2}|\b\d{1,2}\b(?!\s*[-–]))",
    re.IGNORECASE,
)


def parse_time_str(time_str: str, base_date: datetime, tz, fallback_period: str = None) -> datetime:
    """
    Convert time strings into localized datetime.
    Supports: 9am, 9:30am, 10:30, 14:00, 14, 9, etc.
    """
    time_str = time_str.strip().lower().replace(" ", "")
    naive    = base_date.replace(tzinfo=None)

    # Normalise 3 or 4-digit compact times: 2130 -> 21:30, 0930 -> 09:30, 930am -> 9:30am
    compact_with_period = re.match(r"^(\d{3,4})(am|pm)$", time_str)
    compact_24h         = re.match(r"^(\d{4})$", time_str)
    
    if compact_with_period:
        digits  = compact_with_period.group(1)
        period  = compact_with_period.group(2)
        if len(digits) == 3:
            time_str = digits[0] + ":" + digits[1:] + period
        else:
            time_str = digits[:2] + ":" + digits[2:] + period
    elif compact_24h:
        digits   = compact_24h.group(1)
        time_str = digits[:2] + ":" + digits[2:]

    for fmt in ["%I:%M%p", "%I%p", "%H:%M", "%H"]:
        try:
            t = datetime.strptime(time_str, fmt)
            return tz.localize(naive.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0))
        except ValueError:
            continue

    # Bare number like "11" — try with fallback period
    if fallback_period and re.match(r"^\d{1,2}$", time_str):
        try:
            t = datetime.strptime(time_str + fallback_period, "%I%p")
            return tz.localize(naive.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0))
        except ValueError:
            pass

    return None


def parse_time_range(line: str, base_date: datetime, tz) -> tuple:
    """
    Detect and parse a time range like '9am-11am' or '14:00-16:00'.
    Returns (start_dt, end_dt, cleaned_line) or (None, None, line).
    """
    match = TIME_RANGE_PATTERN.search(line)
    if not match:
        return None, None, line

    start_str = match.group(1).strip()
    end_str   = match.group(2).strip()

    # Infer am/pm for end time from start time if missing
    start_has_period = bool(re.search(r"am|pm", start_str, re.IGNORECASE))
    end_has_period   = bool(re.search(r"am|pm", end_str,   re.IGNORECASE))

    fallback = None
    if start_has_period and not end_has_period:
        fallback = "am" if "am" in start_str.lower() else "pm"

    start_dt = parse_time_str(start_str, base_date, tz)
    end_dt   = parse_time_str(end_str,   base_date, tz, fallback_period=fallback)

    if not start_dt or not end_dt:
        return None, None, line

    # If end time is earlier than start (e.g. 11pm-1am), add 12h or 24h
    while end_dt <= start_dt:
        end_dt += timedelta(hours=12)

    cleaned = TIME_RANGE_PATTERN.sub("", line, count=1).strip(" -–—,").strip()
    if not cleaned:
        cleaned = line

    return start_dt, end_dt, cleaned


def parse_single_time(line: str, base_date: datetime, tz) -> tuple:
    """
    Extract a single time from a line.
    Returns (start_dt, cleaned_line) or (None, line).
    """
    match = TIME_PATTERN.search(line)
    if not match:
        return None, line

    time_str = match.group(1).strip()
    start_dt = parse_time_str(time_str, base_date, tz)
    if not start_dt:
        return None, line

    cleaned = TIME_PATTERN.sub("", line, count=1).strip(" -–—,").strip()
    if not cleaned:
        cleaned = line

    return start_dt, cleaned


def parse_date_from_line(line: str, tz) -> tuple:
    """
    Extract a target date from natural language.
    Returns (target_date: datetime, cleaned_line: str)
    """
    lower = line.lower()
    today = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)

    # ISO date: 2026-05-10
    iso_match = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", line)
    if iso_match:
        try:
            target  = tz.localize(datetime.strptime(iso_match.group(1), "%Y-%m-%d"))
            cleaned = line.replace(iso_match.group(1), "").strip(" -–—,")
            return target, cleaned
        except ValueError:
            pass

    # Slash date: 05/10
    slash_match = re.search(r"\b(\d{1,2})/(\d{1,2})\b", line)
    if slash_match:
        try:
            m, d   = int(slash_match.group(1)), int(slash_match.group(2))
            target = tz.localize(datetime(today.year, m, d))
            if target < today:
                target = tz.localize(datetime(today.year + 1, m, d))
            cleaned = line.replace(slash_match.group(0), "").strip(" -–—,")
            return target, cleaned
        except ValueError:
            pass

    # Written date: "10 May" or "May 10"
    for fmt, pattern in [
        ("%d %B", r"\b(\d{1,2}\s+(?:January|February|March|April|May|June|July|August|September|October|November|December))\b"),
        ("%B %d", r"\b((?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2})\b"),
    ]:
        m = re.search(pattern, line, re.IGNORECASE)
        if m:
            try:
                target = tz.localize(datetime.strptime(m.group(1) + " " + str(today.year), fmt + " %Y"))
                if target < today:
                    target = target.replace(year=today.year + 1)
                cleaned = line.replace(m.group(1), "").strip(" -–—,")
                return target, cleaned
            except ValueError:
                pass

    # "day after tomorrow"
    if "day after tomorrow" in lower:
        cleaned = re.sub(r"day after tomorrow", "", line, flags=re.IGNORECASE).strip(" -–—,")
        return today + timedelta(days=2), cleaned

    # "tomorrow"
    if "tomorrow" in lower:
        cleaned = re.sub(r"tomorrow", "", line, flags=re.IGNORECASE).strip(" -–—,")
        return today + timedelta(days=1), cleaned

    # Day names: "friday", "next monday"
    day_match = re.search(r"\b(?:next\s+)?(" + "|".join(DAY_NAMES) + r")\b", lower)
    if day_match:
        day_name    = day_match.group(1)
        target_dow  = DAY_NAMES.index(day_name)
        days_ahead  = (target_dow - today.weekday()) % 7
        if days_ahead == 0:
            days_ahead = 7
        target  = today + timedelta(days=days_ahead)
        cleaned = re.sub(r"\b(?:next\s+)?" + day_name + r"\b", "", line, flags=re.IGNORECASE).strip(" -–—,")
        return target, cleaned

    return today, line


# ── Auth ──────────────────────────────────────────────────────────────────────

def get_google_credentials(scopes: list[str] | None = None):
    """Load, refresh, or request Google OAuth credentials shared by Calendar and Gmail."""
    target_scopes = scopes or SCOPES
    creds = None
    if os.path.exists(TOKEN_FILE):
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, target_scopes)
        # Check if existing token is missing newly added scopes (e.g. gmail.readonly)
        if creds and creds.scopes:
            missing = set(target_scopes) - set(creds.scopes)
            if missing:
                creds = None

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except RefreshError as e:
                if "invalid_grant" in str(e).lower():
                    # Token is revoked or expired (likely due to "Testing" mode in GCP)
                    if os.path.exists(TOKEN_FILE):
                        os.remove(TOKEN_FILE)
                    raise Exception("REAUTH_NEEDED")
                else:
                    raise e
        else:
            # On Railway/headless servers, don't hang trying to open a local browser
            if os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("PORT") and not os.environ.get("DISPLAY") and os.environ.get("GOOGLE_TOKEN_B64"):
                raise Exception("REAUTH_NEEDED")
            flow  = InstalledAppFlow.from_client_secrets_file(CREDS_FILE, target_scopes)
            creds = flow.run_local_server(port=0, prompt='consent', access_type='offline')
        with open(TOKEN_FILE, "w") as f:
            f.write(creds.to_json())
    return creds


def get_calendar_service():
    creds = get_google_credentials(["https://www.googleapis.com/auth/calendar"])
    return build("calendar", "v3", credentials=creds)


def get_gmail_service():
    creds = get_google_credentials(SCOPES)
    return build("gmail", "v1", credentials=creds)


# ── Create tasks ──────────────────────────────────────────────────────────────

def create_tasks(task_lines: list, timezone: str = "Asia/Tokyo") -> list:
    """
    Parse and create Google Calendar events.
    Returns list of (title, date_str, time_label, event_link).
    time_label examples: "9am-11am", "9am", None (all-day)
    """
    service = get_calendar_service()
    tz      = pytz.timezone(timezone)
    results = []

    for raw_line in task_lines:
        line = raw_line.strip()
        if not line:
            continue

        # 1. Extract date
        target_date, line_after_date = parse_date_from_line(line, tz)
        date_str = target_date.strftime("%Y-%m-%d")

        # 2. Try time range first (9am-11am)
        start_dt, end_dt, title = parse_time_range(line_after_date, target_date, tz)

        if start_dt and end_dt:
            duration_hrs = (end_dt - start_dt).seconds / 3600
            time_label   = start_dt.strftime("%I:%M%p").lstrip("0").lower() + "-" + end_dt.strftime("%I:%M%p").lstrip("0").lower()
            event = {
                "summary":     "🤖 " + title,
                "start":       {"dateTime": start_dt.isoformat(), "timeZone": timezone},
                "end":         {"dateTime": end_dt.isoformat(),   "timeZone": timezone},
                "description": "Added by Daily Planner Bot (" + str(duration_hrs) + "h)",
                "colorId":     "5",
                "reminders":   {"useDefault": False, "overrides": [{"method": "popup", "minutes": 10}]},
            }
            result = service.events().insert(calendarId="primary", body=event).execute()
            results.append((title, date_str, time_label, result.get("htmlLink")))
            continue

        # 3. Try single time (9am → 9am-10am default 1 hour)
        start_dt, title = parse_single_time(line_after_date, target_date, tz)

        if start_dt:
            end_dt     = start_dt + timedelta(hours=1)
            time_label = start_dt.strftime("%I:%M%p").lstrip("0").lower()
            event = {
                "summary":     "🤖 " + title,
                "start":       {"dateTime": start_dt.isoformat(), "timeZone": timezone},
                "end":         {"dateTime": end_dt.isoformat(),   "timeZone": timezone},
                "description": "Added by Daily Planner Bot (1h)",
                "colorId":     "5",
                "reminders":   {"useDefault": False, "overrides": [{"method": "popup", "minutes": 10}]},
            }
            result = service.events().insert(calendarId="primary", body=event).execute()
            results.append((title, date_str, time_label, result.get("htmlLink")))
            continue

        # 4. All-day event
        if not title:
            title = raw_line.strip()
        
        # All-day events: end date is exclusive (should be tomorrow)
        end_date_str = (target_date + timedelta(days=1)).strftime("%Y-%m-%d")
        
        event = {
            "summary":     "🤖 " + title,
            "start":       {"date": date_str},
            "end":         {"date": end_date_str},
            "description": "Added by Daily Planner Bot",
            "colorId":     "5",
        }
        result = service.events().insert(calendarId="primary", body=event).execute()
        results.append((title, date_str, None, result.get("htmlLink")))

    return results


def get_todays_tasks(timezone: str = "Asia/Tokyo") -> list:
    service  = get_calendar_service()
    tz       = pytz.timezone(timezone)
    today    = datetime.now(tz)
    
    # Define a slightly wider window to account for timezone shifts,
    # then filter strictly by the local date.
    time_min = (today - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    time_max = (today + timedelta(days=1)).replace(hour=23, minute=59, second=59, microsecond=0).isoformat()
    
    result   = service.events().list(
        calendarId="primary", timeMin=time_min, timeMax=time_max,
        singleEvents=True, orderBy="startTime",
    ).execute()
    
    events = result.get("items", [])
    today_str = today.strftime("%Y-%m-%d")
    filtered = []
    
    for e in events:
        start = e.get("start", {})
        if "date" in start:
            # All-day event
            if start["date"] == today_str:
                filtered.append(e)
        elif "dateTime" in start:
            # Timed event — convert to bot's timezone and check date
            dt = datetime.fromisoformat(start["dateTime"].replace("Z", "+00:00"))
            if dt.astimezone(tz).strftime("%Y-%m-%d") == today_str:
                filtered.append(e)
                
    return filtered


def mark_task_complete(event_id: str, done: bool = True):
    service = get_calendar_service()
    event   = service.events().get(calendarId="primary", eventId=event_id).execute()
    summary = event["summary"]
    
    if done and not summary.startswith("✅"):
        event["summary"] = "✅ " + summary.replace("🤖 ", "").replace("📝 ", "").replace("❌ ", "")
    elif not done and summary.startswith("✅"):
        event["summary"] = "🤖 " + summary.replace("✅ ", "")
    
    service.events().update(calendarId="primary", eventId=event_id, body=event).execute()


def mark_task_incomplete(event_id: str):
    """Marks a task with a cross symbol if it wasn't completed."""
    service = get_calendar_service()
    event   = service.events().get(calendarId="primary", eventId=event_id).execute()
    summary = event["summary"]
    
    if not summary.startswith("❌") and not summary.startswith("✅"):
        event["summary"] = "❌ " + summary.replace("🤖 ", "").replace("📝 ", "")
        service.events().update(calendarId="primary", eventId=event_id, body=event).execute()


def delete_event(event_id: str):
    service = get_calendar_service()
    service.events().delete(calendarId="primary", eventId=event_id).execute()


def delete_event_by_name(name: str, timezone: str = "Asia/Tokyo") -> str:
    """
    Searches for an event by name in today's calendar and deletes it.
    Returns the summary of the deleted event if successful, else None.
    """
    events = get_todays_tasks(timezone)
    if not events:
        return None

    name_lower = name.lower()
    best_match = None

    for event in events:
        summary = event.get("summary", "").lower()
        # Clean up icons for matching
        clean_summary = summary.replace("🤖", "").replace("✅", "").strip()
        if name_lower in clean_summary:
            best_match = event
            break

    if best_match:
        delete_event(best_match["id"])
        return best_match.get("summary", "Untitled")
    
    return None


# ── Range queries, structured creation & conflict checks ─────────────────────

def strip_status_icons(summary: str) -> str:
    """Remove bot status prefixes (🤖, ✅, ❌, 📧, 📝, 🎯) from an event title."""
    cleaned = summary or ""
    for prefix in ("✅ ", "❌ ", "🤖 ", "📧 ", "📝 ", "🎯 ", "✅", "❌", "🤖", "📧", "📝", "🎯"):
        cleaned = cleaned.replace(prefix, "")
    return cleaned.strip()


def get_events_in_range(start_dt: datetime, end_dt: datetime, timezone: str = "Asia/Tokyo") -> list:
    """Fetch all expanded single events between start_dt and end_dt."""
    service = get_calendar_service()
    tz      = pytz.timezone(timezone)

    if start_dt.tzinfo is None:
        start_dt = tz.localize(start_dt)
    if end_dt.tzinfo is None:
        end_dt = tz.localize(end_dt)

    events = []
    page_token = None
    while True:
        result = service.events().list(
            calendarId="primary",
            timeMin=start_dt.isoformat(),
            timeMax=end_dt.isoformat(),
            singleEvents=True,
            orderBy="startTime",
            maxResults=250,
            pageToken=page_token,
        ).execute()
        events.extend(result.get("items", []))
        page_token = result.get("nextPageToken")
        if not page_token:
            break
    return events


def create_structured_event(
    title: str,
    date_str: str,
    start_time: str | None = None,
    end_time: str | None = None,
    description: str = "Added by Daily Planner Bot",
    location: str | None = None,
    timezone: str = "Asia/Tokyo",
    prefix: str = "🤖 ",
    color_id: str = "5",
) -> tuple[str, str]:
    """
    Create a Google Calendar event from structured fields.
    date_str: 'YYYY-MM-DD'
    start_time / end_time: 'HH:MM' (24h) or None for all-day.
    Returns (event_id, html_link).
    """
    service = get_calendar_service()
    tz      = pytz.timezone(timezone)
    base    = datetime.strptime(date_str, "%Y-%m-%d")

    summary = prefix + title if prefix and not title.startswith(prefix) else title
    event = {
        "summary":     summary,
        "description": description,
        "colorId":     color_id,
    }
    if location:
        event["location"] = location

    if start_time:
        st = datetime.strptime(start_time.strip(), "%H:%M")
        start_dt = tz.localize(base.replace(hour=st.hour, minute=st.minute, second=0, microsecond=0))
        if end_time:
            et = datetime.strptime(end_time.strip(), "%H:%M")
            end_dt = tz.localize(base.replace(hour=et.hour, minute=et.minute, second=0, microsecond=0))
            if end_dt <= start_dt:
                end_dt = start_dt + timedelta(hours=1)
        else:
            end_dt = start_dt + timedelta(hours=1)

        event["start"] = {"dateTime": start_dt.isoformat(), "timeZone": timezone}
        event["end"]   = {"dateTime": end_dt.isoformat(),   "timeZone": timezone}
        event["reminders"] = {"useDefault": False, "overrides": [{"method": "popup", "minutes": 10}]}
    else:
        end_date_str = (base + timedelta(days=1)).strftime("%Y-%m-%d")
        event["start"] = {"date": date_str}
        event["end"]   = {"date": end_date_str}

    result = service.events().insert(calendarId="primary", body=event).execute()
    return result.get("id"), result.get("htmlLink", "")


def find_conflicts(
    date_str: str,
    start_time: str | None,
    end_time: str | None,
    timezone: str = "Asia/Tokyo",
) -> list[dict]:
    """Return existing timed events that overlap the proposed slot on date_str."""
    if not start_time:
        return []
    tz = pytz.timezone(timezone)
    base = datetime.strptime(date_str, "%Y-%m-%d")
    st = datetime.strptime(start_time.strip(), "%H:%M")
    prop_start = tz.localize(base.replace(hour=st.hour, minute=st.minute, second=0, microsecond=0))
    if end_time:
        et = datetime.strptime(end_time.strip(), "%H:%M")
        prop_end = tz.localize(base.replace(hour=et.hour, minute=et.minute, second=0, microsecond=0))
        if prop_end <= prop_start:
            prop_end = prop_start + timedelta(hours=1)
    else:
        prop_end = prop_start + timedelta(hours=1)

    day_start = tz.localize(base.replace(hour=0, minute=0, second=0, microsecond=0))
    day_end   = tz.localize(base.replace(hour=23, minute=59, second=59, microsecond=0))
    events    = get_events_in_range(day_start, day_end, timezone)

    conflicts = []
    for e in events:
        s = e.get("start", {})
        en = e.get("end", {})
        if "dateTime" not in s or "dateTime" not in en:
            continue
        ev_start = datetime.fromisoformat(s["dateTime"].replace("Z", "+00:00")).astimezone(tz)
        ev_end   = datetime.fromisoformat(en["dateTime"].replace("Z", "+00:00")).astimezone(tz)
        if ev_start < prop_end and ev_end > prop_start:
            conflicts.append(e)
    return conflicts


def has_similar_event(
    title: str,
    date_str: str,
    start_time: str | None = None,
    timezone: str = "Asia/Tokyo",
) -> bool:
    """Check if a very similar event already exists on date_str (for deduplication)."""
    tz   = pytz.timezone(timezone)
    base = datetime.strptime(date_str, "%Y-%m-%d")
    day_start = tz.localize(base.replace(hour=0, minute=0, second=0, microsecond=0))
    day_end   = tz.localize(base.replace(hour=23, minute=59, second=59, microsecond=0))
    events    = get_events_in_range(day_start, day_end, timezone)

    norm_target = strip_status_icons(title).lower()
    target_words = set(re.findall(r"[a-z0-9]+", norm_target))

    for e in events:
        ev_title = strip_status_icons(e.get("summary", "")).lower()
        if not ev_title:
            continue
        if norm_target == ev_title or norm_target in ev_title or ev_title in norm_target:
            return True
        ev_words = set(re.findall(r"[a-z0-9]+", ev_title))
        if target_words and ev_words:
            overlap = len(target_words & ev_words) / max(len(target_words), len(ev_words))
            if overlap >= 0.7:
                return True
    return False


def find_free_slots(
    date_str: str,
    duration_mins: int = 60,
    timezone: str = "Asia/Tokyo",
    preferred_window: str = "any",
    existing_events: list[dict] | None = None,
    reserved_slots: list[tuple[str, str]] | None = None,
) -> list[tuple[str, str]]:
    """
    Find non-overlapping open time slots of `duration_mins` on `date_str`
    within waking hours (08:00–22:00), prioritized by `preferred_window`
    ('morning' 08:00-12:00, 'afternoon' 12:00-18:00, 'evening' 18:00-22:00, or 'any').

    Returns list of ('HH:MM', 'HH:MM') tuples.
    """
    tz   = pytz.timezone(timezone)
    base = datetime.strptime(date_str, "%Y-%m-%d")

    if existing_events is None:
        day_start = tz.localize(base.replace(hour=0, minute=0, second=0, microsecond=0))
        day_end   = tz.localize(base.replace(hour=23, minute=59, second=59, microsecond=0))
        existing_events = get_events_in_range(day_start, day_end, timezone)

    # Convert busy intervals into minutes since midnight [start_min, end_min]
    busy = []
    for ev in existing_events:
        s = ev.get("start", {})
        e = ev.get("end", {})
        if "dateTime" not in s or "dateTime" not in e:
            continue
        s_dt = datetime.fromisoformat(s["dateTime"].replace("Z", "+00:00")).astimezone(tz)
        e_dt = datetime.fromisoformat(e["dateTime"].replace("Z", "+00:00")).astimezone(tz)
        if s_dt.strftime("%Y-%m-%d") != date_str and e_dt.strftime("%Y-%m-%d") != date_str:
            continue
        s_min = max(0, s_dt.hour * 60 + s_dt.minute) if s_dt.strftime("%Y-%m-%d") == date_str else 0
        e_min = min(24 * 60, e_dt.hour * 60 + e_dt.minute) if e_dt.strftime("%Y-%m-%d") == date_str else 24 * 60
        if e_min > s_min:
            busy.append((s_min, e_min))

    for rs, re_ in (reserved_slots or []):
        sh, sm = map(int, rs.split(":"))
        eh, em = map(int, re_.split(":"))
        busy.append((sh * 60 + sm, eh * 60 + em))

    # Merge overlapping busy intervals
    busy.sort()
    merged = []
    for s_m, e_m in busy:
        if merged and s_m <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e_m))
        else:
            merged.append((s_m, e_m))

    # If date_str is today, don't suggest slots in the past (round up to next 30-min mark)
    now = datetime.now(tz)
    min_start = 8 * 60  # 08:00
    if now.strftime("%Y-%m-%d") == date_str:
        now_mins = now.hour * 60 + now.minute + 15
        min_start = max(min_start, ((now_mins + 29) // 30) * 30)

    day_limit = 22 * 60  # 22:00
    # Compute free gaps inside [min_start, day_limit]
    gaps = []
    cursor = min_start
    for s_m, e_m in merged:
        if e_m <= cursor:
            continue
        if s_m > cursor:
            gaps.append((cursor, min(s_m, day_limit)))
        cursor = max(cursor, e_m)
        if cursor >= day_limit:
            break
    if cursor < day_limit:
        gaps.append((cursor, day_limit))

    # Preferred time windows in minutes
    window_ranges = {
        "morning":   (8 * 60, 12 * 60),
        "afternoon": (12 * 60, 18 * 60),
        "evening":   (18 * 60, 22 * 60),
    }

    candidates = []
    for g_start, g_end in gaps:
        # Snap start to 30-minute boundaries for clean calendar slots
        slot_start = ((g_start + 29) // 30) * 30
        if slot_start + duration_mins <= g_end:
            candidates.append((slot_start, slot_start + duration_mins))
        # Also consider preferred window start inside a large gap (e.g. evening 18:30)
        if preferred_window in window_ranges:
            w_s, w_e = window_ranges[preferred_window]
            pref_start = max(slot_start, w_s)
            if pref_start + duration_mins <= min(g_end, w_e) and (pref_start, pref_start + duration_mins) not in candidates:
                candidates.append((pref_start, pref_start + duration_mins))

    def _score(slot):
        s_m, e_m = slot
        if preferred_window in window_ranges:
            w_s, w_e = window_ranges[preferred_window]
            if w_s <= s_m and e_m <= w_e:
                return (0, s_m)
            return (1, abs(s_m - w_s))
        # Default preference: evening (18:00-21:00), lunch (12:00-13:30), morning (08:30-11:00)
        if 18 * 60 <= s_m <= 20 * 60 + 30:
            return (0, s_m)
        if 12 * 60 <= s_m <= 13 * 60:
            return (1, s_m)
        return (2, s_m)

    candidates.sort(key=_score)
    return [
        (f"{s_m // 60:02d}:{s_m % 60:02d}", f"{e_m // 60:02d}:{e_m % 60:02d}")
        for s_m, e_m in candidates[:5]
    ]


def rollover_events_to_tomorrow(events: list[dict], timezone: str = "Asia/Tokyo") -> list[dict]:
    """
    Reschedule a list of unfinished Google Calendar events onto tomorrow's calendar.
    - Timed events preserve their original duration and are placed into tomorrow's open free slots.
    - All-day events (or timed events when tomorrow has no open slot) are added as all-day events tomorrow.
    - Skips events that already have a similar event on tomorrow's calendar.
    """
    tz = pytz.timezone(timezone)
    tomorrow = (datetime.now(tz) + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow_str = tomorrow.strftime("%Y-%m-%d")
    day_end = tomorrow.replace(hour=23, minute=59, second=59, microsecond=0)

    tomorrow_events = get_events_in_range(tomorrow, day_end, timezone)
    reserved_slots: list[tuple[str, str]] = []
    moved: list[dict] = []

    for ev in events:
        title = strip_status_icons(ev.get("summary", ""))
        if not title:
            continue

        # Skip if tomorrow already has a matching event
        norm_title = title.lower()
        already_there = any(
            norm_title == strip_status_icons(te.get("summary", "")).lower()
            or norm_title in strip_status_icons(te.get("summary", "")).lower()
            for te in tomorrow_events
        )
        if already_there:
            continue

        start = ev.get("start", {})
        end   = ev.get("end", {})
        start_hm, end_hm = None, None

        if "dateTime" in start and "dateTime" in end:
            s_dt = datetime.fromisoformat(start["dateTime"].replace("Z", "+00:00")).astimezone(tz)
            e_dt = datetime.fromisoformat(end["dateTime"].replace("Z", "+00:00")).astimezone(tz)
            dur_mins = max(15, min(240, int((e_dt - s_dt).total_seconds() // 60)))
            slots = find_free_slots(
                date_str=tomorrow_str,
                duration_mins=dur_mins,
                timezone=timezone,
                existing_events=tomorrow_events,
                reserved_slots=reserved_slots,
            )
            if slots:
                start_hm, end_hm = slots[0]
                reserved_slots.append((start_hm, end_hm))

        event_id, html_link = create_structured_event(
            title=title,
            date_str=tomorrow_str,
            start_time=start_hm,
            end_time=end_hm,
            description="Rolled over from previous day by Daily Planner Bot",
            timezone=timezone,
            prefix="🤖 ",
        )
        moved.append({
            "event_id":   event_id,
            "html_link":  html_link,
            "title":      title,
            "date":       tomorrow_str,
            "start_time": start_hm,
            "end_time":   end_hm,
        })

    return moved


def get_upcoming_events_summary(days_ahead: int = 14, timezone: str = "Asia/Tokyo") -> list[dict]:
    """Return a compact list of upcoming calendar events (today -> +days_ahead) for NL/voice context."""
    tz = pytz.timezone(timezone)
    now = datetime.now(tz)
    start_dt = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end_dt   = (start_dt + timedelta(days=days_ahead)).replace(hour=23, minute=59, second=59, microsecond=0)
    events   = get_events_in_range(start_dt, end_dt, timezone)

    day_names = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    out = []
    for ev in events:
        start = ev.get("start", {})
        end   = ev.get("end", {})
        if "dateTime" in start:
            s_dt = datetime.fromisoformat(start["dateTime"].replace("Z", "+00:00")).astimezone(tz)
            e_dt = (
                datetime.fromisoformat(end["dateTime"].replace("Z", "+00:00")).astimezone(tz)
                if "dateTime" in end
                else s_dt + timedelta(hours=1)
            )
            date_str = s_dt.strftime("%Y-%m-%d")
            day_name = day_names[s_dt.weekday()]
            start_hm = s_dt.strftime("%H:%M")
            end_hm   = e_dt.strftime("%H:%M")
        elif "date" in start:
            date_str = start["date"]
            d = datetime.strptime(date_str, "%Y-%m-%d")
            day_name = day_names[d.weekday()]
            start_hm, end_hm = None, None
        else:
            continue

        out.append({
            "event_id":   ev.get("id", ""),
            "title":      strip_status_icons(ev.get("summary", "Untitled")),
            "raw_summary": ev.get("summary", "Untitled"),
            "date":       date_str,
            "day":        day_name,
            "start_time": start_hm,
            "end_time":   end_hm,
        })
    return out


def reschedule_event(
    event_id: str,
    new_date: str | None = None,
    new_start_time: str | None = None,
    new_end_time: str | None = None,
    new_title: str | None = None,
    timezone: str = "Asia/Tokyo",
) -> dict:
    """
    Update an existing Google Calendar event's date, time, and/or title.
    Preserves original duration when new_start_time is given without new_end_time.
    """
    service = get_calendar_service()
    tz      = pytz.timezone(timezone)
    event   = service.events().get(calendarId="primary", eventId=event_id).execute()

    old_start = event.get("start", {})
    old_end   = event.get("end", {})

    # Determine original date & duration
    orig_duration = timedelta(hours=1)
    if "dateTime" in old_start:
        orig_s = datetime.fromisoformat(old_start["dateTime"].replace("Z", "+00:00")).astimezone(tz)
        orig_date = orig_s.strftime("%Y-%m-%d")
        orig_start_hm = orig_s.strftime("%H:%M")
        if "dateTime" in old_end:
            orig_e = datetime.fromisoformat(old_end["dateTime"].replace("Z", "+00:00")).astimezone(tz)
            if orig_e > orig_s:
                orig_duration = orig_e - orig_s
    else:
        orig_date = old_start.get("date") or datetime.now(tz).strftime("%Y-%m-%d")
        orig_start_hm = None

    target_date = new_date or orig_date
    target_start_hm = new_start_time if new_start_time is not None else orig_start_hm

    if target_start_hm:
        base = datetime.strptime(target_date, "%Y-%m-%d")
        st = datetime.strptime(target_start_hm.strip(), "%H:%M")
        s_dt = tz.localize(base.replace(hour=st.hour, minute=st.minute, second=0, microsecond=0))
        if new_end_time:
            et = datetime.strptime(new_end_time.strip(), "%H:%M")
            e_dt = tz.localize(base.replace(hour=et.hour, minute=et.minute, second=0, microsecond=0))
            if e_dt <= s_dt:
                e_dt = s_dt + orig_duration
        else:
            e_dt = s_dt + orig_duration
        event["start"] = {"dateTime": s_dt.isoformat(), "timeZone": timezone}
        event["end"]   = {"dateTime": e_dt.isoformat(),   "timeZone": timezone}
        final_start_hm = s_dt.strftime("%H:%M")
        final_end_hm   = e_dt.strftime("%H:%M")
    else:
        base = datetime.strptime(target_date, "%Y-%m-%d")
        end_date_str = (base + timedelta(days=1)).strftime("%Y-%m-%d")
        event["start"] = {"date": target_date}
        event["end"]   = {"date": end_date_str}
        final_start_hm, final_end_hm = None, None

    if new_title:
        old_summary = event.get("summary", "")
        prefix = ""
        for p in ("✅ ", "❌ ", "🤖 ", "📧 ", "🎯 "):
            if old_summary.startswith(p):
                prefix = p
                break
        event["summary"] = prefix + new_title.strip()

    updated = service.events().update(calendarId="primary", eventId=event_id, body=event).execute()
    return {
        "event_id":   updated.get("id", event_id),
        "title":      strip_status_icons(updated.get("summary", "")),
        "date":       target_date,
        "start_time": final_start_hm,
        "end_time":   final_end_hm,
    }
