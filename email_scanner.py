"""
email_scanner.py — Daily Gmail scanner that extracts concrete events via Gemini 2.5 Flash.

Behavior:
  - Queries recent emails (newer_than:1d -category:promotions -category:social).
  - Skips already-processed message IDs (tracked in db.py).
  - Applies a fast local pre-filter so newsletters/noise spend 0 Gemini tokens.
  - High confidence (>= 0.85): Auto-adds to Google Calendar with 📧 prefix & returns info for a Telegram Undo alert.
  - Medium confidence (0.55 - 0.84): Saves proposal & returns info for a Telegram Confirm card.
  - Low confidence (< 0.55) or duplicate: Silently marks processed.
"""

from __future__ import annotations

import base64
import html
import logging
import re
from datetime import datetime

import ai_client
import db
from google_calendar import (
    create_structured_event,
    delete_event,
    find_conflicts,
    get_gmail_service,
    has_similar_event,
    strip_status_icons,
)

logger = logging.getLogger(__name__)

AUTO_ADD_THRESHOLD = 0.85
CONFIRM_THRESHOLD  = 0.55

GMAIL_QUERY = "newer_than:1d -category:promotions -category:social"

STRONG_EVENT_KEYWORDS = re.compile(
    r"\b("
    r"flight|itinerary|boarding pass|hotel|check-in|reservation|booking confirmed|"
    r"appointment|dentist|doctor|clinic|calendar invite|invitation:|"
    r"zoom\.us|meet\.google\.com|teams\.microsoft\.com|webinar|interview|rsvp|"
    r"e-ticket|concert|eventbrite|luma|lu\.ma"
    r")\b",
    re.IGNORECASE,
)

SOFT_EVENT_KEYWORDS = re.compile(
    r"\b("
    r"meeting|call|sync|catch up|dinner|lunch|coffee|breakfast|session|"
    r"schedule|scheduled|deadline|due date|due by|reminder|class|workshop|demo|"
    r"conference|flight|booking|ticket|event|confirm|pay|payment|fee|tuition|"
    r"registration|register|enroll|enrollment|invoice|submit"
    r")\b",
    re.IGNORECASE,
)

DATE_OR_TIME_PATTERN = re.compile(
    r"(\b\d{1,2}:\d{2}\s*(?:am|pm)?\b|\b\d{1,2}\s*(?:am|pm)\b|"
    r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}/\d{1,2}/\d{2,4}\b|"
    r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{1,2}\b|"
    r"\b\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b)",
    re.IGNORECASE,
)


def _decode_b64url(data: str) -> str:
    if not data:
        return ""
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded.encode("utf-8")).decode("utf-8", errors="replace")


def _strip_html(raw_html: str) -> str:
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw_html, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</p>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def extract_email_content(payload: dict) -> tuple[str, bool]:
    """
    Recursively extract clean body text from a Gmail message payload.
    Returns (body_text, has_ics_attachment).
    """
    plain_parts = []
    html_parts  = []
    has_ics     = False

    def _walk(part: dict):
        nonlocal has_ics
        mime = (part.get("mimeType") or "").lower()
        filename = (part.get("filename") or "").lower()

        if mime == "text/calendar" or filename.endswith(".ics"):
            has_ics = True

        body_data = part.get("body", {}).get("data")
        if body_data:
            if mime == "text/plain":
                plain_parts.append(_decode_b64url(body_data))
            elif mime == "text/html":
                html_parts.append(_decode_b64url(body_data))

        for sub in part.get("parts", []) or []:
            _walk(sub)

    _walk(payload or {})

    if plain_parts:
        text = "\n".join(plain_parts).strip()
    elif html_parts:
        text = _strip_html("\n".join(html_parts))
    else:
        text = ""

    return text[:4500], has_ics


def looks_like_event_email(subject: str, body: str, has_ics: bool = False) -> bool:
    """Fast local pre-filter so non-event emails never consume Gemini tokens."""
    if has_ics:
        return True
    combined = f"{subject}\n{body[:2000]}"
    if STRONG_EVENT_KEYWORDS.search(combined):
        return True
    if SOFT_EVENT_KEYWORDS.search(combined) and DATE_OR_TIME_PATTERN.search(combined):
        return True
    return False


def _valid_iso_date(date_str: str | None) -> bool:
    if not date_str:
        return False
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _valid_hhmm(time_str: str | None) -> str | None:
    if not time_str:
        return None
    m = re.match(r"^(\d{1,2}):(\d{2})$", time_str.strip())
    if not m:
        return None
    h, mn = int(m.group(1)), int(m.group(2))
    if 0 <= h <= 23 and 0 <= mn <= 59:
        return f"{h:02d}:{mn:02d}"
    return None


def scan_recent_emails(timezone: str = "Asia/Tokyo", max_messages: int = 25) -> dict:
    """
    Scan recent Gmail messages and classify/add calendar events.

    Returns:
      {
        "scanned": int,
        "skipped_prefilter": int,
        "auto_added": [
          {"event_id", "title", "date", "start_time", "end_time", "location", "sender", "subject", "conflicts"}
        ],
        "needs_confirm": [
          {"proposal_id", "title", "date", "start_time", "end_time", "location", "sender", "subject", "confidence", "conflicts"}
        ],
      }
    """
    if not ai_client.is_ai_configured():
        raise RuntimeError("GEMINI_API_KEY is not configured.")

    service = get_gmail_service()
    res = service.users().messages().list(
        userId="me",
        q=GMAIL_QUERY,
        maxResults=max_messages,
    ).execute()

    messages = res.get("messages", []) or []
    scanned = 0
    skipped_prefilter = 0
    auto_added = []
    needs_confirm = []

    for msg_meta in messages:
        msg_id = msg_meta["id"]
        if db.is_email_processed(msg_id):
            continue

        msg = service.users().messages().get(userId="me", id=msg_id, format="full").execute()
        payload = msg.get("payload", {})
        headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}

        subject = headers.get("subject", "(No Subject)")
        sender  = headers.get("from", "Unknown Sender")
        date_hdr = headers.get("date", "")
        body_text, has_ics = extract_email_content(payload)
        if not body_text:
            body_text = msg.get("snippet", "")

        scanned += 1

        if not looks_like_event_email(subject, body_text, has_ics):
            db.mark_email_processed(msg_id, "filtered_out", subject=subject)
            skipped_prefilter += 1
            continue

        extracted = ai_client.extract_event_from_email(
            subject=subject,
            sender=sender,
            received_date=date_hdr,
            body_text=body_text,
            timezone=timezone,
        )

        if not extracted.get("has_event") or not _valid_iso_date(extracted.get("date")):
            db.mark_email_processed(msg_id, "ignored", subject=subject)
            continue

        confidence = float(extracted.get("confidence", 0.0))
        if confidence < CONFIRM_THRESHOLD:
            db.mark_email_processed(msg_id, "ignored", subject=subject)
            continue

        title      = extracted["title"]
        date_str   = extracted["date"]
        start_time = _valid_hhmm(extracted.get("start_time"))
        end_time   = _valid_hhmm(extracted.get("end_time"))
        location   = extracted.get("location")
        notes      = extracted.get("notes")

        # Deduplicate against existing calendar events on that day
        if has_similar_event(title, date_str, start_time, timezone):
            db.mark_email_processed(msg_id, "duplicate", subject=subject)
            continue

        conflicts_raw = find_conflicts(date_str, start_time, end_time, timezone)
        conflict_names = [strip_status_icons(c.get("summary", "Busy")) for c in conflicts_raw]

        desc_lines = [f"Added from Gmail by Daily Planner Bot", f"From: {sender}", f"Subject: {subject}"]
        if notes:
            desc_lines.append(f"Notes: {notes}")
        description = "\n".join(desc_lines)

        if confidence >= AUTO_ADD_THRESHOLD:
            event_id, html_link = create_structured_event(
                title=title,
                date_str=date_str,
                start_time=start_time,
                end_time=end_time,
                description=description,
                location=location,
                timezone=timezone,
                prefix="📧 ",
                color_id="7",
            )
            db.mark_email_processed(msg_id, "auto_added", calendar_event_id=event_id, subject=subject)
            auto_added.append({
                "event_id":   event_id,
                "html_link":  html_link,
                "title":      title,
                "date":       date_str,
                "start_time": start_time,
                "end_time":   end_time,
                "location":   location,
                "sender":     sender,
                "subject":    subject,
                "conflicts":  conflict_names,
            })
        else:
            event_payload = {
                "title":       title,
                "date":        date_str,
                "start_time":  start_time,
                "end_time":    end_time,
                "location":    location,
                "description": description,
                "sender":      sender,
                "subject":     subject,
                "confidence":  confidence,
            }
            proposal_id = db.save_email_proposal(msg_id, event_payload)
            db.mark_email_processed(msg_id, "pending", subject=subject)
            needs_confirm.append({
                "proposal_id": proposal_id,
                **event_payload,
                "conflicts":   conflict_names,
            })

    return {
        "scanned":           scanned,
        "skipped_prefilter": skipped_prefilter,
        "auto_added":        auto_added,
        "needs_confirm":     needs_confirm,
    }


def approve_email_proposal(proposal_id: int, timezone: str = "Asia/Tokyo") -> dict | None:
    """Confirm a medium-confidence email proposal and insert it into Google Calendar."""
    prop = db.get_email_proposal(proposal_id)
    if not prop or prop["status"] != "pending":
        return None

    ev = prop["event"]
    event_id, html_link = create_structured_event(
        title=ev["title"],
        date_str=ev["date"],
        start_time=ev.get("start_time"),
        end_time=ev.get("end_time"),
        description=ev.get("description", "Added from Gmail by Daily Planner Bot"),
        location=ev.get("location"),
        timezone=timezone,
        prefix="📧 ",
        color_id="7",
    )
    db.update_email_proposal_status(proposal_id, "approved")
    db.mark_email_processed(prop["message_id"], "approved", calendar_event_id=event_id, subject=ev.get("subject"))
    return {**ev, "event_id": event_id, "html_link": html_link}


def ignore_email_proposal(proposal_id: int) -> bool:
    prop = db.get_email_proposal(proposal_id)
    if not prop or prop["status"] != "pending":
        return False
    db.update_email_proposal_status(proposal_id, "ignored")
    db.mark_email_processed(prop["message_id"], "user_ignored")
    return True


def undo_auto_added_event(event_id: str):
    """Delete an auto-added email event from Google Calendar and record undo in DB."""
    delete_event(event_id)
    db.update_email_status_by_event_id(event_id, "undone")


# ── Email Digest (summaries) ──────────────────────────────────────────────────

SUMMARY_QUERY = "in:inbox -in:spam -category:promotions -category:social -category:forums"

_BLOCKED_LABELS = {"SPAM", "TRASH", "CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL", "CATEGORY_FORUMS"}

_MARKETING_SUBJECT = re.compile(
    r"(\b\d{1,2}% off\b|\bsale\b|\bdeal(s)?\b|\bdiscount\b|\bpromo(tion)?\b|\bcoupon\b|"
    r"\bnewsletter\b|\bunsubscribe\b|\blimited time\b|\bflash sale\b|\bfree shipping\b|"
    r"\bwebinar\b|\bspecial offer\b|\bexclusive offer\b|\bbest price\b|"
    r"\bclaim your prize\b|\byou(?:'ve| have)? won\b|\blottery\b|\bcrypto giveaway\b|"
    r"\bact now\b|\burgent.*account suspended\b)",
    re.IGNORECASE,
)

_SCAM_SUBJECT = re.compile(
    r"(\bclaim your (?:prize|reward|winnings)\b|\byou(?:'ve| have)? won\b|\blottery\b|"
    r"\bcrypto giveaway\b|\bdouble your bitcoin\b|\binheritance fund\b|"
    r"\baccount (?:will be )?suspended\b|\bverify your (?:bank|wallet|password)\b)",
    re.IGNORECASE,
)


def is_marketing_or_bulk(headers: dict, labels: list[str] | None, subject: str = "") -> bool:
    """
    Local filter for marketing, bulk, and obvious scam mail so it never reaches Gemini.
    `headers` keys must be lower-cased.
    """
    if set(labels or []) & _BLOCKED_LABELS:
        return True
    if _SCAM_SUBJECT.search(subject or ""):
        return True
    precedence = (headers.get("precedence") or "").lower()
    if precedence in ("bulk", "list", "junk"):
        return True
    # Newsletters/marketing almost always carry List-Unsubscribe; transactional mail
    # (receipts, security alerts) sometimes does too, so only drop it when the
    # subject also reads like marketing.
    if headers.get("list-unsubscribe") and _MARKETING_SUBJECT.search(subject or ""):
        return True
    if _MARKETING_SUBJECT.search(subject or "") and headers.get("list-id"):
        return True
    return False


def fetch_emails_for_summary(hours: int = 12, max_messages: int = 40) -> dict:
    """
    Fetch inbox emails from the last `hours` hours for the digest.

    Returns {"emails": [{"sender","subject","date","body"}], "filtered": int}
    """
    import time

    after_epoch = int(time.time()) - hours * 3600
    service = get_gmail_service()
    res = service.users().messages().list(
        userId="me",
        q=f"{SUMMARY_QUERY} after:{after_epoch}",
        maxResults=max_messages,
    ).execute()

    emails = []
    filtered = 0
    for msg_meta in res.get("messages", []) or []:
        msg = service.users().messages().get(userId="me", id=msg_meta["id"], format="full").execute()
        payload = msg.get("payload", {})
        headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}
        subject = headers.get("subject", "(No Subject)")

        if is_marketing_or_bulk(headers, msg.get("labelIds"), subject):
            filtered += 1
            continue

        body_text, _ = extract_email_content(payload)
        thread_id = msg.get("threadId") or msg_meta["id"]
        rfc822_id = (headers.get("message-id") or "").strip().strip("<>")
        emails.append({
            "id":        msg_meta["id"],
            "thread_id": thread_id,
            "rfc822_id": rfc822_id,
            "gmail_url": f"https://mail.google.com/mail/u/0/#all/{thread_id}",
            "sender":    headers.get("from", "Unknown Sender"),
            "subject":   subject,
            "date":      headers.get("date", ""),
            "body":      (body_text or msg.get("snippet", ""))[:1500],
        })

    return {"emails": emails, "filtered": filtered}


def _create_proposals_from_summary_events(upcoming_events: list[dict], timezone: str) -> list[dict]:
    """
    Validate upcoming events spotted during an email summary, skip past/already-handled/duplicate
    events, check calendar conflicts, and persist pending proposals in SQLite for Telegram confirmation.
    """
    import pytz

    today_str = datetime.now(pytz.timezone(timezone)).strftime("%Y-%m-%d")
    proposals = []

    for ev in upcoming_events or []:
        date_str = ev.get("date")
        title = (ev.get("title") or "").strip()
        if not title or not _valid_iso_date(date_str) or date_str < today_str:
            continue

        msg_id = (ev.get("message_id") or "").strip()
        if msg_id:
            existing_status = db.get_email_status(msg_id)
            # Only skip if already added, explicitly ignored by the user, or already pending confirmation.
            # Do NOT skip if an earlier background scan merely marked it 'filtered_out' or 'ignored'!
            if existing_status in ("auto_added", "approved", "duplicate", "undone", "user_ignored", "pending"):
                continue

        start_time = _valid_hhmm(ev.get("start_time"))
        end_time   = _valid_hhmm(ev.get("end_time"))
        location   = ev.get("location")
        sender     = ev.get("sender", "Unknown")
        subject    = ev.get("subject", title)

        # Skip if an equivalent event is already on Google Calendar
        try:
            if has_similar_event(title, date_str, start_time, timezone):
                if msg_id:
                    db.mark_email_processed(msg_id, "duplicate", subject=subject)
                continue
            conflicts_raw = find_conflicts(date_str, start_time, end_time, timezone)
            conflict_names = [strip_status_icons(c.get("summary", "Busy")) for c in conflicts_raw]
        except Exception as e:
            logger.warning("Calendar check skipped for summary event '%s': %s", title, e)
            conflict_names = []

        description = (
            f"Added from Gmail Summary by Daily Planner Bot\n"
            f"From: {sender}\n"
            f"Subject: {subject}"
        )
        event_payload = {
            "title":       title,
            "date":        date_str,
            "start_time":  start_time,
            "end_time":    end_time,
            "location":    location,
            "description": description,
            "sender":      sender,
            "subject":     subject,
        }
        proposal_key = msg_id or f"summary_{date_str}_{title[:30]}"
        proposal_id = db.save_email_proposal(proposal_key, event_payload)
        if msg_id:
            db.mark_email_processed(msg_id, "pending", subject=subject)

        proposals.append({
            "proposal_id": proposal_id,
            **event_payload,
            "conflicts":   conflict_names,
        })

    return proposals


def build_email_digest(hours: int = 24, timezone: str = "Asia/Tokyo", max_messages: int = 40) -> dict:
    """
    Fetch recent inbox emails, filter out scam/marketing/bulk mail, and summarize
    into grouped categories via Gemini (with a plain-list fallback if AI fails).
    Also returns pending `event_proposals` for any upcoming events spotted in the summary.
    """
    fetched = fetch_emails_for_summary(hours=hours, max_messages=max_messages)
    emails = fetched["emails"]
    filtered = fetched["filtered"]

    if not emails:
        return {
            "hours":           hours,
            "total_fetched":   0,
            "filtered":        filtered,
            "used_ai":         False,
            "groups":          {"needs_action": [], "fyi": [], "receipts_notifications": []},
            "event_proposals": [],
            "raw_emails":      [],
        }

    if ai_client.is_ai_configured():
        try:
            ai_result = ai_client.summarize_emails(emails, timezone=timezone)
            dropped = int(ai_result.get("dropped_spam_or_marketing", 0) or 0)
            id_to_meta = {
                e.get("id"): {
                    "gmail_url": e.get("gmail_url") or f"https://mail.google.com/mail/u/0/#all/{e.get('thread_id') or e.get('id')}",
                    "thread_id": e.get("thread_id") or e.get("id"),
                    "rfc822_id": e.get("rfc822_id") or "",
                }
                for e in emails
                if e.get("id")
            }

            def _attach_urls(items):
                enriched = []
                for it in items or []:
                    copy = dict(it)
                    mid = copy.get("message_id")
                    if mid and mid in id_to_meta:
                        copy.update(id_to_meta[mid])
                    enriched.append(copy)
                return enriched

            event_proposals = _create_proposals_from_summary_events(
                ai_result.get("upcoming_events", []),
                timezone=timezone,
            )
            return {
                "hours":           hours,
                "total_fetched":   len(emails),
                "filtered":        filtered + dropped,
                "used_ai":         True,
                "groups": {
                    "needs_action":           _attach_urls(ai_result.get("needs_action")),
                    "fyi":                    _attach_urls(ai_result.get("fyi")),
                    "receipts_notifications": _attach_urls(ai_result.get("receipts_notifications")),
                },
                "event_proposals": event_proposals,
                "raw_emails":      emails,
            }
        except Exception as e:
            logger.warning("Gemini email digest failed, falling back to plain list: %s", e)

    return {
        "hours":           hours,
        "total_fetched":   len(emails),
        "filtered":        filtered,
        "used_ai":         False,
        "groups":          {"needs_action": [], "fyi": [], "receipts_notifications": []},
        "event_proposals": [],
        "raw_emails":      emails,
    }


# ── Gmail Q&A Search (/askmail) ───────────────────────────────────────────────

_QUERY_STOPWORDS = {
    "what", "when", "where", "who", "why", "how", "which", "is", "are", "was", "were",
    "do", "does", "did", "can", "could", "would", "should", "the", "a", "an", "my", "me",
    "i", "you", "your", "about", "from", "to", "for", "of", "in", "on", "at", "with",
    "find", "check", "tell", "show", "give", "get", "any", "email", "emails", "mail",
    "gmail", "message", "messages", "inbox", "say", "said", "there", "have", "has",
}


def build_gmail_search_query(question: str) -> str:
    """Turn a natural-language question into a clean Gmail search query."""
    words = re.findall(r"[A-Za-z0-9@._-]+", question)
    keywords = [w for w in words if w.lower() not in _QUERY_STOPWORDS and len(w) >= 2]
    if not keywords:
        return question.strip()
    # Keep top 6 distinctive terms so Gmail search stays focused without over-constraining
    return " ".join(keywords[:6])


def search_and_answer_gmail(
    question: str,
    timezone: str = "Asia/Tokyo",
    max_results: int = 8,
) -> dict:
    """
    Search Gmail for emails relevant to `question`, ask Gemini to answer concisely,
    and return the answer plus direct source email metadata for Gmail app deep-links.

    Returns:
      {
        "query": str,
        "matched_count": int,
        "answer": str,
        "sources": [{"id", "thread_id", "rfc822_id", "gmail_url", "sender", "subject", "date"}],
      }
    """
    if not ai_client.is_ai_configured():
        raise RuntimeError("GEMINI_API_KEY is not configured.")

    service = get_gmail_service()
    query = build_gmail_search_query(question)

    res = service.users().messages().list(
        userId="me",
        q=f"{query} -in:spam -in:trash",
        maxResults=max_results,
    ).execute()
    msg_metas = res.get("messages", []) or []

    # If the full keyword query was too narrow, retry with OR across top terms
    if not msg_metas and " " in query:
        or_query = " OR ".join(query.split()[:4])
        res = service.users().messages().list(
            userId="me",
            q=f"({or_query}) -in:spam -in:trash",
            maxResults=max_results,
        ).execute()
        msg_metas = res.get("messages", []) or []

    if not msg_metas:
        return {
            "query":         query,
            "matched_count": 0,
            "answer":        f"I couldn't find any emails matching '{query}'.",
            "sources":       [],
        }

    emails = []
    for meta in msg_metas:
        msg = service.users().messages().get(userId="me", id=meta["id"], format="full").execute()
        payload = msg.get("payload", {})
        headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}
        body_text, _ = extract_email_content(payload)
        thread_id = msg.get("threadId") or meta["id"]
        rfc822_id = (headers.get("message-id") or "").strip().strip("<>")
        emails.append({
            "id":        meta["id"],
            "thread_id": thread_id,
            "rfc822_id": rfc822_id,
            "gmail_url": f"https://mail.google.com/mail/u/0/#all/{thread_id}",
            "sender":    headers.get("from", "Unknown Sender"),
            "subject":   headers.get("subject", "(No Subject)"),
            "date":      headers.get("date", ""),
            "body":      (body_text or msg.get("snippet", ""))[:2000],
        })

    qa = ai_client.answer_email_question(question, emails, timezone=timezone)
    by_id = {e["id"]: e for e in emails}
    sources = [by_id[mid] for mid in qa.get("source_message_ids", []) if mid in by_id]
    if not sources and emails:
        sources = emails[:2]

    return {
        "query":         query,
        "matched_count": len(emails),
        "answer":        qa["answer"],
        "sources":       sources,
    }
