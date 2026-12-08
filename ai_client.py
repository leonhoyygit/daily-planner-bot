"""
ai_client.py — Gemini 2.5 Flash client for structured weekly prediction and email event extraction.
"""

from __future__ import annotations

import json
import logging
import os
import re

logger = logging.getLogger(__name__)

MODEL_NAME = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
_client = None


def _get_api_key() -> str | None:
    key = os.environ.get("GEMINI_API_KEY")
    if key:
        return key.strip()
    if os.path.exists("config.json"):
        try:
            with open("config.json") as f:
                cfg = json.load(f)
            return cfg.get("gemini_api_key")
        except Exception:
            pass
    return None


def is_ai_configured() -> bool:
    return bool(_get_api_key())


def _get_client():
    global _client
    if _client is not None:
        return _client
    api_key = _get_api_key()
    if not api_key:
        raise RuntimeError(
            "GEMINI_API_KEY is not set. Add it to config.json ('gemini_api_key') or your Railway env vars."
        )
    from google import genai

    _client = genai.Client(api_key=api_key)
    return _client


def _parse_json_response(text: str) -> dict | list:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return json.loads(cleaned)


def _generate_json(prompt: str) -> dict | list:
    from google.genai import types

    client = _get_client()
    response = client.models.generate_content(
        model=MODEL_NAME,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.2,
        ),
    )
    return _parse_json_response(response.text)


# ── Email Event Extraction ────────────────────────────────────────────────────

def extract_event_from_email(
    subject: str,
    sender: str,
    received_date: str,
    body_text: str,
    timezone: str,
) -> dict:
    """
    Analyze an email and extract a single calendar event if one is clearly scheduled.

    Returns dict:
      {
        "has_event": bool,
        "confidence": float (0.0 to 1.0),
        "title": str,
        "date": "YYYY-MM-DD" or None,
        "start_time": "HH:MM" (24h) or None,
        "end_time": "HH:MM" (24h) or None,
        "location": str or None,
        "notes": str or None
      }
    """
    prompt = f"""You are a personal calendar assistant. Decide whether this email describes a concrete calendar event (flight, hotel check-in, restaurant reservation, doctor/dentist appointment, meeting, interview, concert/ticket, bill/task deadline) that should be added to the user's Google Calendar.

Ignore marketing newsletters, shipping updates without a delivery appointment, generic receipts, password resets, or vague "let's catch up sometime" messages.

User timezone: {timezone}
Email received date: {received_date}
From: {sender}
Subject: {subject}

Body:
\"\"\"
{body_text[:4000]}
\"\"\"

Return ONLY valid JSON with this exact schema:
{{
  "has_event": boolean,
  "confidence": number, // 0.0 to 1.0. Use >= 0.85 ONLY when date and event intent are unambiguous (e.g. confirmed booking, flight, invite, appointment). Use 0.55-0.84 when likely an event but needs user confirmation. Use < 0.55 if not an event.
  "title": string, // concise calendar title, max 60 chars
  "date": string or null, // YYYY-MM-DD in user's timezone
  "start_time": string or null, // 24-hour HH:MM, or null for all-day
  "end_time": string or null, // 24-hour HH:MM, or null (default 1h if start_time is set)
  "location": string or null,
  "notes": string or null // brief helpful detail (confirmation #, meeting link, etc.)
}}
"""
    try:
        result = _generate_json(prompt)
        if not isinstance(result, dict):
            return {"has_event": False, "confidence": 0.0}
        return {
            "has_event": bool(result.get("has_event", False)),
            "confidence": float(result.get("confidence", 0.0) or 0.0),
            "title": (result.get("title") or subject or "Email Event").strip()[:80],
            "date": result.get("date"),
            "start_time": result.get("start_time"),
            "end_time": result.get("end_time"),
            "location": result.get("location"),
            "notes": result.get("notes"),
        }
    except Exception as e:
        logger.error("Gemini email extraction failed: %s", e)
        return {"has_event": False, "confidence": 0.0, "error": str(e)}


# ── Weekly Routine & Next-Step Prediction ─────────────────────────────────────

def predict_weekly_plan(
    recurring_patterns: list[dict],
    unfinished_tasks: list[dict],
    existing_next_week: list[dict],
    explicit_routines: list[dict],
    target_week_dates: list[dict],
    timezone: str,
) -> list[dict]:
    """
    Synthesize next week's proposed schedule (Mon-Sun) from:
      - recurring_patterns mined from the past 3 weeks of Google Calendar
      - unfinished_tasks (marked ❌ in the past week)
      - existing_next_week events (to avoid duplicates and time conflicts)
      - explicit_routines defined by the user
      - target_week_dates: [{"day": "Monday", "date": "2026-12-07"}, ...]

    Returns list of dicts:
      [
        {
          "date": "YYYY-MM-DD",
          "day": "Monday",
          "title": "Deep work",
          "start_time": "09:00" or None,
          "end_time": "11:00" or None,
          "reason": "Every Mon/Wed (3/3 wks)",
          "selected": true
        }, ...
      ]
    """
    payload = {
        "timezone": timezone,
        "target_week_dates": target_week_dates,
        "explicit_routines": explicit_routines,
        "recurring_patterns_past_3_weeks": recurring_patterns[:40],
        "unfinished_tasks_this_week": unfinished_tasks[:15],
        "already_scheduled_next_week": existing_next_week[:40],
    }

    prompt = f"""You are a proactive weekly planning assistant. Based on the user's recurring calendar history, explicit routines, and unfinished tasks from this week, propose a realistic, uncluttered schedule for next week (Mon-Sun).

Rules:
1. Include all `explicit_routines` on their matching days unless an identical event is already in `already_scheduled_next_week`.
2. Include strong recurring patterns from `recurring_patterns_past_3_weeks` (preferring routines with good completion rates).
3. For `unfinished_tasks_this_week`, suggest carrying over important unfinished tasks into open slots early next week (Mon-Wed) with reason "Carryover from last week", or suggest a natural next step if appropriate.
4. NEVER duplicate an event that is already in `already_scheduled_next_week` on the same day.
5. Avoid overlapping times with `already_scheduled_next_week` or other proposed events on the same day.
6. Keep the schedule practical (at most 6 proposed events per day, sorted chronologically by date and start_time).

Input data:
{json.dumps(payload, indent=2)}

Return ONLY valid JSON with this exact schema:
{{
  "events": [
    {{
      "date": "YYYY-MM-DD",
      "day": "Monday",
      "title": "Concise event title",
      "start_time": "HH:MM or null",
      "end_time": "HH:MM or null",
      "reason": "Short reason (max 40 chars)"
    }}
  ]
}}
"""
    result = _generate_json(prompt)
    raw_events = result.get("events", []) if isinstance(result, dict) else []
    valid_dates = {d["date"]: d["day"] for d in target_week_dates}

    cleaned = []
    for ev in raw_events:
        date_str = ev.get("date")
        title = (ev.get("title") or "").strip()
        if not date_str or date_str not in valid_dates or not title:
            continue
        cleaned.append(
            {
                "date": date_str,
                "day": valid_dates[date_str],
                "title": title[:80],
                "start_time": ev.get("start_time") or None,
                "end_time": ev.get("end_time") or None,
                "reason": (ev.get("reason") or "Predicted routine").strip()[:50],
                "selected": True,
            }
        )

    cleaned.sort(key=lambda x: (x["date"], x["start_time"] or "99:99"))
    return cleaned


# ── Email Inbox Digest Summarization ──────────────────────────────────────────

def summarize_emails(emails: list[dict], timezone: str = "Asia/Tokyo") -> dict:
    """
    Group and summarize a batch of recent emails into:
      - needs_action
      - fyi
      - receipts_notifications
      - upcoming_events (concrete future events with date/time to ask user about)
    while aggressively dropping any remaining scam, phishing, spam, or marketing emails.
    """
    from datetime import datetime
    import pytz

    today_str = datetime.now(pytz.timezone(timezone)).strftime("%Y-%m-%d")

    compact_emails = [
        {
            "message_id": e.get("id", ""),
            "sender":     (e.get("sender") or "Unknown")[:100],
            "subject":    (e.get("subject") or "(No Subject)")[:150],
            "date":       (e.get("date") or "")[:60],
            "snippet":    (e.get("body") or "")[:600],
        }
        for e in emails[:35]
    ]

    prompt = f"""You are a personal executive assistant summarizing the user's recent Gmail inbox.

User timezone: {timezone}
Today's date: {today_str}

Rules:
1. AGGRESSIVELY EXCLUDE any scam, phishing, spam, cold sales outreach, newsletters, promotional/marketing offers, or social notifications. Count how many you excluded in `dropped_spam_or_marketing`.
2. Group every legitimate email into exactly one category:
   - `needs_action`: requires a reply, decision, payment, RSVP, or task from the user.
   - `fyi`: personal/work updates, meeting notes, shipping/travel updates, or important announcements that don't need immediate action.
   - `receipts_notifications`: order receipts, bank/card alerts, login/security alerts, calendar confirmations.
3. Write ONE concise, clear line per email (max 100 chars) in `summary` — include key dates, amounts, or action needed.
4. Keep `sender` short and human-readable (e.g. "Cathay Pacific", "Alex Chen", "HSBC" instead of raw email headers).
5. ALSO extract EVERY upcoming date-bound event OR action deadline (date >= {today_str}) into `upcoming_events` so the bot can ask the user whether to add it to Google Calendar. This MUST include:
   - Meetings, appointments, flights, reservations, classes, dinners, interviews, webinars
   - Payment / fee / tuition / registration / application / RSVP deadlines (e.g. "Pay $970 registration fee by Dec 12, 2026" -> title "Pay $970 Joyful World registration fee", date "2026-12-12", start_time null).
   If a `needs_action` item mentions any concrete future date, it MUST also appear in `upcoming_events`.

Emails:
{json.dumps(compact_emails, indent=2)}

Return ONLY valid JSON with this exact schema:
{{
  "needs_action": [{{"message_id": "matching message_id from input", "sender": "Short Name", "summary": "One-line summary"}}],
  "fyi": [{{"message_id": "matching message_id from input", "sender": "Short Name", "summary": "One-line summary"}}],
  "receipts_notifications": [{{"message_id": "matching message_id from input", "sender": "Short Name", "summary": "One-line summary"}}],
  "upcoming_events": [
    {{
      "message_id": "matching message_id from input",
      "title": "Concise calendar title (max 60 chars)",
      "date": "YYYY-MM-DD",
      "start_time": "HH:MM (24h) or null if all-day",
      "end_time": "HH:MM (24h) or null",
      "location": "Location or null",
      "sender": "Short Name",
      "subject": "Email subject"
    }}
  ],
  "dropped_spam_or_marketing": 0
}}
"""
    result = _generate_json(prompt)
    if not isinstance(result, dict):
        raise ValueError("Unexpected non-dict JSON from Gemini summarize_emails")

    def _clean_list(items):
        out = []
        for item in items or []:
            if not isinstance(item, dict):
                continue
            sender = (item.get("sender") or "Unknown").strip()[:50]
            summary = (item.get("summary") or "").strip()[:140]
            msg_id = (item.get("message_id") or "").strip()
            if summary:
                out.append({"message_id": msg_id, "sender": sender, "summary": summary})
        return out

    clean_events = []
    for ev in result.get("upcoming_events") or []:
        if not isinstance(ev, dict):
            continue
        title = (ev.get("title") or "").strip()[:80]
        date_str = ev.get("date")
        if not title or not date_str:
            continue
        clean_events.append({
            "message_id": (ev.get("message_id") or "").strip(),
            "title":      title,
            "date":       date_str,
            "start_time": ev.get("start_time") or None,
            "end_time":   ev.get("end_time") or None,
            "location":   ev.get("location") or None,
            "sender":     (ev.get("sender") or "Unknown").strip()[:60],
            "subject":    (ev.get("subject") or "").strip()[:120],
        })

    return {
        "needs_action":              _clean_list(result.get("needs_action")),
        "fyi":                       _clean_list(result.get("fyi")),
        "receipts_notifications":    _clean_list(result.get("receipts_notifications")),
        "upcoming_events":           clean_events,
        "dropped_spam_or_marketing": int(result.get("dropped_spam_or_marketing", 0) or 0),
    }


# ── Gmail Q&A (/askmail) ──────────────────────────────────────────────────────

def answer_email_question(question: str, emails: list[dict], timezone: str = "Asia/Tokyo") -> dict:
    """
    Answer a user's natural-language question using the top matching Gmail messages.

    Returns:
      {
        "answer": str,
        "source_message_ids": [str, ...]
      }
    """
    from datetime import datetime
    import pytz

    today_str = datetime.now(pytz.timezone(timezone)).strftime("%Y-%m-%d")

    compact = [
        {
            "message_id": e.get("id", ""),
            "sender":     (e.get("sender") or "Unknown")[:100],
            "subject":    (e.get("subject") or "(No Subject)")[:150],
            "date":       (e.get("date") or "")[:60],
            "body":       (e.get("body") or "")[:1500],
        }
        for e in emails[:8]
    ]

    prompt = f"""You are a helpful personal assistant answering the user's question based ONLY on the provided Gmail messages.

User timezone: {timezone}
Today's date: {today_str}
User question: "{question}"

Matching emails:
{json.dumps(compact, indent=2)}

Rules:
1. Give a direct, concise, accurate answer (2-5 short lines max) with exact dates, times, amounts, booking/reference numbers, or addresses if present.
2. If the emails do NOT contain the answer, clearly say you couldn't find it in the matching emails.
3. List ONLY the `message_id`(s) of the email(s) you actually used to answer in `source_message_ids` (up to 3 most relevant).

Return ONLY valid JSON with this exact schema:
{{
  "answer": "Concise direct answer",
  "source_message_ids": ["msg_id_1"]
}}
"""
    result = _generate_json(prompt)
    if not isinstance(result, dict):
        raise ValueError("Unexpected non-dict JSON from Gemini answer_email_question")

    answer = (result.get("answer") or "I couldn't find an answer in those emails.").strip()
    source_ids = [
        str(mid).strip()
        for mid in (result.get("source_message_ids") or [])
        if str(mid).strip()
    ][:3]
    return {"answer": answer, "source_message_ids": source_ids}


# ── Natural Language & Voice Schedule Command Parser ──────────────────────────

def parse_schedule_command(
    text: str | None = None,
    audio_bytes: bytes | None = None,
    audio_mime: str = "audio/ogg",
    upcoming_events: list[dict] | None = None,
    timezone: str = "Asia/Tokyo",
) -> dict:
    """
    Understand a natural-language text message OR Telegram voice note (.ogg)
    and translate it into structured calendar / Gmail actions.

    Supported action types:
      - add:        {"type": "add", "title", "date", "start_time", "end_time", "location"}
      - reschedule: {"type": "reschedule", "event_id", "title", "date", "start_time", "end_time", "new_title"}
      - delete:     {"type": "delete", "event_id", "title"}
      - query:      {"type": "query"}  (answer goes in top-level "reply")
      - ask_gmail:  {"type": "ask_gmail", "question"}

    Returns {"transcript": str, "actions": list[dict], "reply": str}.
    """
    from datetime import datetime
    import pytz
    from google.genai import types

    tz = pytz.timezone(timezone)
    now = datetime.now(tz)
    now_str = now.strftime("%Y-%m-%d (%A) %H:%M")

    compact_events = [
        {
            "event_id":   e.get("event_id", ""),
            "date":       e.get("date", ""),
            "day":        e.get("day", ""),
            "start_time": e.get("start_time"),
            "end_time":   e.get("end_time"),
            "title":      e.get("title", ""),
        }
        for e in (upcoming_events or [])[:50]
    ]

    instruction = f"""You are a smart personal calendar & Gmail assistant. The user sent you a {'voice note' if audio_bytes else 'text message'}.
Understand their intent and return structured actions to execute.

Current local date & time: {now_str}
Timezone: {timezone}

User's upcoming Google Calendar events (next 14 days):
{json.dumps(compact_events, indent=2)}

{f'User text message: "{text}"' if text else 'Transcribe the attached voice note first, then extract the actions.'}

Rules:
1. Resolve relative dates accurately ("today", "tomorrow", "this Friday", "next Monday") relative to {now_str}.
2. For `reschedule` or `delete`, match the exact `event_id` from the upcoming events list above.
   - When rescheduling only the time (e.g. "move Playtime with Andrea to 8pm"), keep the event's existing `date` and leave `end_time` null so the original duration is preserved (unless the user gave an explicit end time).
3. For `add`, provide `title`, `date` (YYYY-MM-DD), `start_time` (24h HH:MM or null for all-day), `end_time` (24h HH:MM or null for default 1h), and optional `location`.
4. If the user is asking about their schedule (e.g. "What do I have Friday?", "Am I free tomorrow at 3pm?"), return `actions: [{{"type": "query"}}]` and put the clear, concise answer in `reply`.
5. If the user wants a general summary of their recent Gmail inbox (e.g. "Check my Gmail and summarize today's emails", "Summarize my emails from the last 3 days"), return `actions: [{{"type": "mail_summary", "hours": 24}}]` (use `hours`: 24 for today, 72 for 3 days, etc.).
6. If the user is asking a SPECIFIC question about a particular email/sender/topic (e.g. "Search for the Joyful World email and tell me the deadline", "What is my Cathay booking reference?"), return `actions: [{{"type": "ask_gmail", "question": "..."}}]`.
7. A single message/voice note can contain MULTIPLE actions (e.g., cancel dentist AND add lunch).

Return ONLY valid JSON with this exact schema:
{{
  "transcript": "Exact text or transcription of the voice note",
  "actions": [
    {{
      "type": "add | reschedule | delete | query | mail_summary | ask_gmail",
      "event_id": "existing event_id for reschedule/delete, else null",
      "title": "event title or null",
      "new_title": "only if user wants to rename an event, else null",
      "date": "YYYY-MM-DD or null",
      "start_time": "HH:MM (24h) or null",
      "end_time": "HH:MM (24h) or null",
      "location": "location or null",
      "hours": "integer hours for mail_summary only (e.g. 24), else null",
      "question": "for ask_gmail only, else null"
    }}
  ],
  "reply": "Short friendly reply or schedule answer"
}}
"""
    contents = [instruction]
    if audio_bytes:
        contents.append(types.Part.from_bytes(data=audio_bytes, mime_type=audio_mime))

    client = _get_client()
    response = client.models.generate_content(
        model=MODEL_NAME,
        contents=contents,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.1,
        ),
    )
    result = _parse_json_response(response.text)
    if not isinstance(result, dict):
        raise ValueError("Unexpected non-dict JSON from parse_schedule_command")

    return {
        "transcript": (result.get("transcript") or text or "").strip(),
        "actions":    result.get("actions") or [],
        "reply":      (result.get("reply") or "").strip(),
    }
