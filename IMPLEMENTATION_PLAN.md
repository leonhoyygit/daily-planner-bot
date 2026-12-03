# Implementation Plan — Daily Planner Bot v2

Based on your choices, here is the concrete architecture and file-by-file plan for **Phase 1–3**:
- **Email Provider:** Gmail API via existing Google OAuth (`gmail.readonly` scope)
- **AI Engine:** Gemini API (`gemini-2.5-flash` via `google-genai` SDK with structured JSON output)
- **Email Auto-Add:** Auto-add high-confidence events (`>= 0.85`) immediately + send Telegram alert with `[↩️ Undo]`; ask `[✅ Add]` / `[❌ Ignore]` for medium-confidence events (`0.55–0.84`)
- **Scope:** Persistence + Weekly Routine Predictor + Gmail Event Scanner

---

## System Architecture

```mermaid
flowchart TD
    subgraph Triggers["Triggers (scheduler.py & bot.py)"]
        T1["Sunday 8:30 PM / /planweek"]
        T2["Daily 8:15 AM / /checkmail"]
        T3["Daily 8:30 AM Morning Digest"]
    end

    subgraph Core["New Modules"]
        DB["db.py (SQLite: planner.db)"]
        AI["ai_client.py (Gemini 2.5 Flash)"]
        RP["routine_predictor.py"]
        ES["email_scanner.py"]
    end

    subgraph Google["Google APIs (Shared OAuth)"]
        GC["Google Calendar API v3"]
        GM["Gmail API v1 (readonly)"]
    end

    T1 --> RP
    RP --> GC
    RP --> DB
    RP --> AI
    RP -->|"Weekly Draft + Inline Buttons"| TG["Telegram Bot"]

    T2 --> ES
    ES --> GM
    ES --> DB
    ES --> AI
    ES -->|"High Conf: Auto-Add + Undo\nMed Conf: Confirm Card"| GC
    ES --> TG

    T3 --> GC
    T3 -->|"Today's Pre-Planned Digest"| TG
```

---

## Proposed Changes

### 1. Dependencies & Configuration
#### [MODIFY] `requirements.txt`
- Add `google-genai>=1.0.0` for Gemini 2.5 Flash structured JSON outputs.
- Uses Python's built-in `sqlite3` (no extra database driver required).

> [!IMPORTANT]
> **One-time setup required after implementation:**
> 1. Add `GEMINI_API_KEY` to your local `config.json` and Railway environment variables.
> 2. Enable the **Gmail API** in your Google Cloud Console project (same project as Calendar).
> 3. Run the bot once locally to re-authenticate with the new `gmail.readonly` scope, then update `GOOGLE_TOKEN_B64` on Railway.
> 4. *(Recommended on Railway)* Attach a small Railway Volume mounted at `/data` and set `DATA_DIR=/data` so `planner.db` persists across deploys.

---

### 2. Persistence Layer (Phase 1)
#### [NEW] `db.py`
SQLite database stored at `{DATA_DIR}/planner.db` (defaults to `./planner.db` locally):
- `processed_emails`: tracks Gmail `message_id`, status (`auto_added`, `pending`, `ignored`, `undone`), and created `calendar_event_id` so emails are never scanned or added twice.
- `email_proposals`: stores medium-confidence parsed events awaiting Telegram confirmation (`id`, `message_id`, `event_json`, `status`).
- `weekly_proposals`: stores the Sunday weekly schedule draft (`id`, `week_start`, `items_json`, `status`) so inline buttons keep working even if Railway restarts.
- `routines`: stores optional user-defined anchor routines (`id`, `day_of_week`, `start_time`, `end_time`, `title`) managed via `/routines`.
- `settings`: persists key-value settings (like active timezone).

---

### 3. Gemini AI Client (Phase 1)
#### [NEW] `ai_client.py`
Uses `google-genai` with `gemini-2.5-flash` and strict JSON response schemas:
- `predict_weekly_plan(recurring_patterns, unfinished_tasks, existing_next_week, explicit_routines, target_week_dates, timezone)` → returns a structured list of proposed Mon–Sun events with `date`, `title`, `start_time`, `end_time`, and a short `reason` (e.g., *"Weekly Mon/Wed routine"*, *"Carryover from Thu"*, *"Next step"*).
- `extract_event_from_email(subject, sender, received_date, body_text, timezone)` → returns structured JSON: `has_event`, `confidence` (`0.0–1.0`), `title`, `date`, `start_time`, `end_time`, `location`, `notes`.

---

### 4. Shared Google Auth & Calendar Helpers
#### [MODIFY] `google_calendar.py`
- Expand `SCOPES` to:
  - `https://www.googleapis.com/auth/calendar`
  - `https://www.googleapis.com/auth/gmail.readonly`
- Factor out `get_google_credentials()` so both Calendar and Gmail share token loading, auto-refresh, and `REAUTH_NEEDED` handling.
- Add `get_events_in_range(start_dt, end_dt, timezone)` for 6-week history fetching, conflict checks, and deduplication.
- Add `create_structured_event(title, date_str, start_time, end_time, description, location, timezone, prefix="🤖 ")` returning `(event_id, html_link)`.
- Add `find_conflicts(date_str, start_time, end_time, timezone)` to detect overlapping events.

---

### 5. Weekly Routine Predictor (Phase 2)
#### [NEW] `routine_predictor.py`
- Fetches the past **6 weeks** of Google Calendar events via `get_events_in_range`.
- Normalizes event titles (strips `🤖`, `✅`, `❌`, `📧`) and aggregates recurrence by `(day_of_week, title, typical_time_slot)` along with completion rates.
- Collects unfinished (`❌`) tasks from the current week and any events already on next week's calendar (to avoid duplicates).
- Calls `ai_client.predict_weekly_plan(...)` to synthesize a clean Mon–Sun draft and persists it in `db.py`.

---

### 6. Gmail Event Scanner (Phase 3)
#### [NEW] `email_scanner.py`
- Connects to Gmail v1 using `get_google_credentials()`.
- Queries recent messages: `newer_than:1d -category:promotions -category:social`.
- Skips any `message_id` already recorded in `db.py` and applies a lightweight local pre-filter (checks for dates/times, `.ics` attachments, or event keywords like booking/flight/meeting/appointment/invite/reservation) so non-event emails never consume Gemini tokens.
- Extracts clean text from MIME parts (plain text preferred, HTML tag-stripped fallback, capped at 4,000 chars).
- Calls `ai_client.extract_event_from_email(...)`.
- Checks Google Calendar for duplicates/conflicts on that date/time:
  - **Confidence `>= 0.85`:** Auto-inserts into Google Calendar with `📧 ` prefix, logs in `db.py`, and notifies Telegram with `[↩️ Undo]` (plus a conflict warning if overlapping).
  - **Confidence `0.55–0.84`:** Saves to `email_proposals` and sends a Telegram confirmation card with `[✅ Add to Calendar]` and `[❌ Ignore]`.
  - **Confidence `< 0.55` or no event:** Silently marks as processed.

---

### 7. Scheduler & Telegram UI Wiring
#### [MODIFY] `scheduler.py`
- Add **Sunday 8:30 PM** job: generates next week's predicted schedule and sends the Telegram confirmation flow.
- Add **Daily 8:15 AM** job: runs `email_scanner` once a day (right before the 8:30 AM morning digest, minimizing Gemini token usage while ensuring new email events appear in today's briefing). Also available anytime on demand via `/checkmail`.
- Upgrade **Morning 8:30 AM** prompt: fetches today's already-scheduled Google Calendar events and displays them as a morning briefing (*"Here's your schedule for today — reply only if you want to add or change anything!"*).

#### [MODIFY] `bot.py`
- Add new commands:
  - `/planweek` — Generate and preview next week's predicted schedule on demand.
  - `/checkmail` — Trigger an immediate Gmail scan for new events.
  - `/routines`, `/addroutine`, `/removeroutine` — Optional anchor routines to guarantee specific recurring blocks.
- Add inline button callbacks in `button_callback`:
  - **Weekly plan:** `✅ Approve All`, `✏️ Review Day-by-Day` (toggle individual items on/off per day), `💾 Confirm Selected`, `❌ Cancel`.
  - **Email events:** `↩️ Undo` (deletes auto-added calendar event), `✅ Add to Calendar`, `❌ Ignore`.
- Update `/start` command list.

---

## Verification Plan

### Automated Tests
Create a lightweight `tests/` suite using Python's `unittest` (with mocked Google APIs and Gemini responses) and run `python -m unittest discover tests`:
1. **`tests/test_db.py`**: Verify SQLite table creation, email deduplication (`is_email_processed` / `mark_email_processed`), and weekly proposal round-trip persistence.
2. **`tests/test_routine_predictor.py`**: Feed 6 weeks of synthetic calendar events (recurring weekday standups, Mon/Wed gym, unfinished `❌` tasks) and verify pattern extraction, deduplication against existing next-week events, and proposal generation.
3. **`tests/test_email_scanner.py`**: Verify MIME text extraction, confidence routing (`>= 0.85` auto-add vs `0.55–0.84` confirm vs `< 0.55` ignore), and duplicate-event suppression.

### Manual End-to-End Verification
1. Set `GEMINI_API_KEY` locally and re-run Google OAuth once to grant `gmail.readonly`.
2. Start the bot locally (`python bot.py`) and run `/planweek` in Telegram — verify the Mon–Sun draft renders, test toggling items in day-by-day review, and verify approved events appear in Google Calendar.
3. Send yourself a test email (e.g., *"Team lunch next Tuesday 12:30pm-1:30pm at Sushi Bar"*) and run `/checkmail` — verify it auto-adds to Google Calendar and sends the Telegram alert with a working `[↩️ Undo]` button.
4. Update `GOOGLE_TOKEN_B64` and `GEMINI_API_KEY` on Railway and deploy.
