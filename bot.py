from __future__ import annotations

import logging
import json
import os
import re
import threading
from flask import Flask, request
from urllib.parse import quote, urlencode
import html as html_lib
from datetime import datetime
import pytz
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand, WebAppInfo
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    CallbackQueryHandler, ContextTypes, filters
)
from google_calendar import (
    create_tasks, get_todays_tasks, mark_task_complete,
    mark_task_incomplete,
    resolve_timezone, TIMEZONE_DISPLAY, delete_event,
    delete_event_by_name, strip_status_icons,
    parse_time_range, parse_single_time,
    rollover_events_to_tomorrow,
    get_upcoming_events_summary,
    reschedule_event,
    create_structured_event,
)
from scheduler import setup_scheduler
from storage import save_tasks, load_tasks, update_task_status
from habit_tracker import (
    add_habit, set_reward, remove_habit, list_habits,
    mark_habit, get_habits_for_date,
    get_streak, streak_emoji,
    get_weekly_summary, get_monthly_progress, check_month_complete,
    build_daily_habit_plan, schedule_habit_suggestion_item,
)
import db
import ai_client
from routine_predictor import (
    WEEKDAYS,
    generate_weekly_proposal,
    commit_weekly_proposal,
)
from email_scanner import (
    scan_recent_emails,
    approve_email_proposal,
    ignore_email_proposal,
    undo_auto_added_event,
    build_email_digest,
    search_and_answer_gmail,
)

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
# httpx logs full request URLs (which contain the bot token) at INFO level
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────────────
if os.path.exists("config.json"):
    with open("config.json") as f:
        config = json.load(f)
    TELEGRAM_TOKEN = config["telegram_token"]
    YOUR_CHAT_ID   = int(config["your_chat_id"])
    TIMEZONE       = config.get("timezone", "Asia/Tokyo")
    NAME           = config.get("name", "friend")
else:
    TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
    YOUR_CHAT_ID   = int(os.environ["YOUR_CHAT_ID"])
    TIMEZONE       = os.environ.get("TIMEZONE", "Asia/Tokyo")
    NAME           = os.environ.get("NAME", "friend")

# Active timezone — persisted in SQLite, can be changed at runtime with /settimezone
db.init_db()
_active_timezone = db.get_setting("timezone", TIMEZONE) or TIMEZONE


def get_timezone() -> str:
    return _active_timezone


# ── /start ────────────────────────────────────────────────────────────────────
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tz_display = TIMEZONE_DISPLAY.get(get_timezone(), get_timezone())
    await update.message.reply_text(
        "Hi " + NAME + "! I'm your personal productivity assistant.\n\n"
        "TASK & WEEKLY PLANNING\n"
        "/dashboard     - Open Weekly Progress Mini App 📊\n"
        "/plan          - Add today's tasks\n"
        "/planweek      - Predict & confirm next week's schedule\n"
        "/review        - Evening task check-in\n"
        "/delete        - Delete a calendar event\n\n"
        "ROUTINES & EMAIL SYNC\n"
        "/routines      - View saved weekly routines\n"
        "/addroutine    - Add a recurring routine anchor\n"
        "/removeroutine - Remove a routine by ID\n"
        "/checkmail     - Scan Gmail for calendar events now\n"
        "/mailsummary   - Summarize recent Gmail (e.g. /mailsummary 3d)\n"
        "/askmail       - Ask a question across your Gmail\n\n"
        "HABIT COMMANDS\n"
        "/addhabit      - Add a habit rule (e.g. Gym - 4 times a week)\n"
        "/habitplan     - Check weekly habit targets & schedule free slots\n"
        "/setreward     - Set a monthly reward\n"
        "/removehabit   - Remove a habit\n"
        "/habits        - View habits, targets & streaks\n"
        "/habitcheck    - Log today's habits\n"
        "/weeklyhabits  - Weekly habit summary\n"
        "/monthlyhabits - Monthly progress + rewards\n\n"
        "SETTINGS\n"
        "/settimezone   - Switch timezone (HK/Japan/US etc.)\n"
        "/timezone      - Show current timezone\n\n"
        "Current timezone: " + tz_display + "\n"
        "Chat ID: " + str(update.effective_chat.id),
    )


# ── /timezone ─────────────────────────────────────────────────────────────────
async def cmd_timezone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tz_display = TIMEZONE_DISPLAY.get(get_timezone(), get_timezone())
    tz         = pytz.timezone(get_timezone())
    now        = datetime.now(tz).strftime("%I:%M %p, %A %d %b %Y")
    await update.message.reply_text(
        "Current timezone: " + tz_display + "\n"
        "Local time now: " + now + "\n\n"
        "To switch, use:\n"
        "/settimezone hk\n"
        "/settimezone japan\n"
        "/settimezone us\n"
        "/settimezone la\n"
        "/settimezone london\n"
        "/settimezone singapore"
    )


# ── /settimezone ──────────────────────────────────────────────────────────────
async def cmd_settimezone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _active_timezone

    if not context.args:
        await update.message.reply_text(
            "Usage: /settimezone <zone>\n\n"
            "Available shortcuts:\n"
            "hk / hongkong   → 🇭🇰 Hong Kong\n"
            "japan / tokyo   → 🇯🇵 Japan\n"
            "us / ny / nyc   → 🇺🇸 US East\n"
            "la / sf         → 🇺🇸 US West\n"
            "london / uk     → 🇬🇧 London\n"
            "sg / singapore  → 🇸🇬 Singapore\n\n"
            "Or use full name: /settimezone Asia/Hong_Kong"
        )
        return

    tz_input   = " ".join(context.args)
    resolved   = resolve_timezone(tz_input)

    if not resolved:
        await update.message.reply_text(
            "I didn't recognise '" + tz_input + "', " + NAME + ".\n\n"
            "Try: hk, japan, us, la, london, singapore\n"
            "Or full name like: Asia/Hong_Kong"
        )
        return

    _active_timezone = resolved
    db.set_setting("timezone", resolved)
    tz         = pytz.timezone(resolved)
    now        = datetime.now(tz).strftime("%I:%M %p, %A %d %b %Y")
    tz_display = TIMEZONE_DISPLAY.get(resolved, resolved)

    await update.message.reply_text(
        "Timezone updated, " + NAME + "!\n\n"
        "Now using: " + tz_display + "\n"
        "Local time: " + now + "\n\n"
        "All your tasks and schedules will use this timezone."
    )


# ── /plan ─────────────────────────────────────────────────────────────────────
async def plan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tz_display = TIMEZONE_DISPLAY.get(get_timezone(), get_timezone())
    await update.message.reply_text(
        "Good morning, " + NAME + "! What do you want to achieve?\n\n"
        "Send your tasks one per line.\n"
        "You can include a time range, time, and/or date:\n\n"
        "9am-11am - Deep work session      (2 hours)\n"
        "9am-10:30am - Team meeting        (1.5 hours)\n"
        "3pm - Quick call                  (1 hour default)\n"
        "3pm tomorrow - Dentist            (tomorrow)\n"
        "Friday 2pm-4pm - Team dinner      (next Friday)\n"
        "2026-05-15 10am-12pm - Flight     (specific date)\n"
        "Go for a walk                     (today, all-day)\n\n"
        "Current timezone: " + tz_display + "\n"
        "Use /settimezone to switch (hk/japan/us/london)"
    )
    context.user_data["waiting_for_tasks"] = True


# ── Receive tasks & Natural Language / Voice commands ─────────────────────────

_NL_COMMAND_PATTERN = re.compile(
    r"(\?$|"
    r"\b(?:move|reschedule|shift|postpone|push back|delay|cancel|delete|remove|rename|change)\b|"
    r"\b(?:what(?:'s| is| do i have)|when is|am i free|do i have|my schedule|busy)\b|"
    r"\b(?:check (?:my )?(?:e?mail|gmail)|search (?:my )?(?:e?mail|gmail)|find (?:my )?(?:e?mail|gmail))\b)",
    re.IGNORECASE,
)


def _looks_like_nl_command(text: str) -> bool:
    """Detect conversational edit/reschedule/cancel/query messages vs. plain task lines."""
    stripped = text.strip()
    if not stripped:
        return False
    # Multi-line lists are usually classic /plan task lines unless they ask a question
    if "\n" in stripped and not stripped.endswith("?"):
        return False
    return bool(_NL_COMMAND_PATTERN.search(stripped))


async def _execute_nl_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE | None = None,
    text: str | None = None,
    audio_bytes: bytes | None = None,
    audio_mime: str = "audio/ogg",
):
    """Route a natural-language text message or Telegram voice note through Gemini."""
    if not ai_client.is_ai_configured():
        await update.message.reply_text(
            "GEMINI_API_KEY isn't configured yet, so voice notes and smart schedule edits aren't active."
        )
        return

    tz = get_timezone()
    try:
        upcoming = get_upcoming_events_summary(days_ahead=14, timezone=tz)
    except Exception as e:
        logger.error("Failed to fetch upcoming events for NL command: %s", e)
        if "REAUTH_NEEDED" in str(e):
            await update.message.reply_text("🚨 Google Calendar token needs re-authentication.")
            return
        upcoming = []

    try:
        parsed = ai_client.parse_schedule_command(
            text=text,
            audio_bytes=audio_bytes,
            audio_mime=audio_mime,
            upcoming_events=upcoming,
            timezone=tz,
        )
    except Exception as e:
        logger.error("NL/Voice command parsing failed: %s", e)
        await update.message.reply_text(f"Sorry {NAME}, I couldn't understand that request.\nError: {e}")
        return

    transcript = parsed.get("transcript", "")
    actions    = parsed.get("actions", [])
    reply_text = parsed.get("reply", "")

    header = f"🎙️ Heard: \"{transcript}\"\n\n" if audio_bytes and transcript else ""
    results = []
    gmail_question = None
    mail_summary_hours = None

    for act in actions:
        atype = (act.get("type") or "").lower()
        try:
            if atype == "add":
                title = (act.get("title") or "").strip()
                date_str = act.get("date")
                if not title or not date_str:
                    continue
                st = act.get("start_time")
                et = act.get("end_time")
                create_structured_event(
                    title=title,
                    date_str=date_str,
                    start_time=st,
                    end_time=et,
                    location=act.get("location"),
                    description="Added via voice/natural language by Daily Planner Bot",
                    timezone=tz,
                    prefix="🤖 ",
                )
                results.append(f"➕ Added: {title} ({date_str}, {_format_time_slot(st, et)})")

            elif atype == "reschedule":
                eid = act.get("event_id")
                if not eid:
                    results.append(f"⚠️ Couldn't find '{act.get('title', 'that event')}' on your calendar to move.")
                    continue
                updated = reschedule_event(
                    event_id=eid,
                    new_date=act.get("date"),
                    new_start_time=act.get("start_time"),
                    new_end_time=act.get("end_time"),
                    new_title=act.get("new_title"),
                    timezone=tz,
                )
                t_str = _format_time_slot(updated.get("start_time"), updated.get("end_time"))
                results.append(f"🔄 Moved: {updated['title']} → {updated['date']} ({t_str})")

            elif atype == "delete":
                eid = act.get("event_id")
                if not eid:
                    results.append(f"⚠️ Couldn't find '{act.get('title', 'that event')}' on your calendar to cancel.")
                    continue
                delete_event(eid)
                results.append(f"🗑️ Cancelled: {act.get('title') or 'Event'}")

            elif atype == "mail_summary":
                h = act.get("hours")
                mail_summary_hours = max(1, min(168, int(h))) if h else 24

            elif atype == "ask_gmail":
                gmail_question = (act.get("question") or transcript or text or "").strip()

            elif atype == "query":
                if reply_text:
                    results.append(reply_text)
        except Exception as e:
            logger.error("Failed executing NL action %s: %s", atype, e)
            results.append(f"⚠️ Couldn't complete '{atype}': {e}")

    if mail_summary_hours is not None and context is not None:
        if header:
            await update.message.reply_text(header.strip())
        await send_email_summary(
            context.application,
            update.effective_chat.id,
            hours=mail_summary_hours,
            label=None,
            silent_if_empty=False,
        )
        return

    if gmail_question:
        if header:
            await update.message.reply_text(header.strip())
        try:
            qa = search_and_answer_gmail(gmail_question, timezone=tz)
            msg = f"🔎 Gmail Answer\n\n{qa['answer']}"
            keyboard = []
            for src in qa.get("sources", [])[:3]:
                sender_short = src["sender"].split("<")[0].strip().strip('"') or src["sender"]
                url = _make_gmail_button_url(
                    thread_id=src.get("thread_id"),
                    rfc822_id=src.get("rfc822_id"),
                    fallback_url=src.get("gmail_url", "https://mail.google.com/mail/u/0/#inbox"),
                )
                label = f"📧 {sender_short}: {src['subject']}"
                if len(label) > 48:
                    label = label[:45] + "..."
                keyboard.append([InlineKeyboardButton(label, url=url)])
            await update.message.reply_text(
                msg,
                reply_markup=InlineKeyboardMarkup(keyboard) if keyboard else None,
            )
        except Exception as e:
            await update.message.reply_text(f"Couldn't search Gmail right now.\nError: {e}")
        return

    if results:
        await update.message.reply_text(header + "\n".join(results))
    elif reply_text:
        await update.message.reply_text(header + reply_text)
    else:
        await update.message.reply_text(header + "Done! Let me know if you need anything else.")


async def receive_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle Telegram voice notes and audio messages natively via Gemini."""
    voice = update.message.voice or update.message.audio
    if not voice:
        return
    await update.message.reply_text("🎙️ Listening to your voice note...")
    try:
        tg_file = await voice.get_file()
        data = await tg_file.download_as_bytearray()
        mime = getattr(voice, "mime_type", None) or "audio/ogg"
    except Exception as e:
        logger.error("Failed downloading Telegram voice note: %s", e)
        await update.message.reply_text("Couldn't download that voice note — please try again!")
        return

    await _execute_nl_command(update, context=context, audio_bytes=bytes(data), audio_mime=mime)


async def receive_tasks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw_text = (update.message.text or "").strip()
    if not raw_text:
        return

    # Route conversational edits, reschedules, cancellations, and questions to Gemini
    if ai_client.is_ai_configured() and _looks_like_nl_command(raw_text):
        context.user_data["waiting_for_tasks"] = False
        await _execute_nl_command(update, context=context, text=raw_text)
        return

    lines = [l.strip() for l in raw_text.split("\n") if l.strip()]
    if not lines:
        return

    # Clear the manual /plan flag if it was set
    context.user_data["waiting_for_tasks"] = False

    tz    = pytz.timezone(get_timezone())
    today = datetime.now(tz).strftime("%Y-%m-%d")
    save_tasks(today, [{"title": t, "done": False} for t in lines])

    await update.message.reply_text("Syncing to Google Calendar...")
    try:
        results   = create_tasks(lines, get_timezone())
        task_list = ""
        today_str = datetime.now(tz).strftime("%Y-%m-%d")
        for title, date_str, time_label, _ in results:
            date_label = "today" if date_str == today_str else date_str
            if time_label:
                task_list += "- " + time_label + " " + date_label + " — " + title + "\n"
            else:
                task_list += "- " + title + " (" + date_label + ", all day)\n"

        await update.message.reply_text(
            "Got it, " + NAME + "! " + str(len(results)) + " tasks added:\n\n" +
            task_list + "\nCrush it! 💪"
        )
    except Exception as e:
        logger.error("Calendar sync error: " + str(e))
        if "REAUTH_NEEDED" in str(e):
            await update.message.reply_text(
                "🚨 **Google Calendar Token Expired**\n\n"
                "To fix this permanently, please follow these steps:\n\n"
                "1️⃣ Go to [Google Cloud Console](https://console.cloud.google.com/apis/credentials/consent)\n"
                "2️⃣ Change your 'Publishing Status' from **Testing** to **In Production**.\n"
                "3️⃣ Run the bot locally on your Mac once to re-authenticate.\n"
                "4️⃣ Update your `GOOGLE_TOKEN_B64` variable on Railway with the new token.\n\n"
                "This stops the token from expiring every 7 days.",
                parse_mode="Markdown"
            )
        else:
            await update.message.reply_text(
                "Tasks saved locally " + NAME + ", but Calendar sync failed.\nError: " + str(e)
            )


# ── /review ───────────────────────────────────────────────────────────────────
async def review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_evening_review(context.application, update.effective_chat.id)


async def send_evening_review(app, chat_id: int):
    tz    = pytz.timezone(get_timezone())
    today = datetime.now(tz).strftime("%Y-%m-%d")
    
    try:
        events = get_todays_tasks(get_timezone())
    except Exception as e:
        logger.error("Failed to fetch calendar for review: " + str(e))
        if "REAUTH_NEEDED" in str(e):
            await app.bot.send_message(
                chat_id, 
                "🚨 **Google Calendar Token Expired**\n\n"
                "To fix this permanently, please follow these steps:\n\n"
                "1️⃣ Go to [Google Cloud Console](https://console.cloud.google.com/apis/credentials/consent)\n"
                "2️⃣ Change your 'Publishing Status' from **Testing** to **In Production**.\n"
                "3️⃣ Run the bot locally on your Mac once to re-authenticate.\n"
                "4️⃣ Update your `GOOGLE_TOKEN_B64` variable on Railway with the new token.",
                parse_mode="Markdown"
            )
        else:
            await app.bot.send_message(chat_id, "Couldn't reach Google Calendar for your review, " + NAME + ".")
        return

    if not events:
        await app.bot.send_message(chat_id, "Good evening, " + NAME + "! No calendar events found for today.")
        return

    # Store events in user_data for callback access
    app.user_data[chat_id]["review_events"] = events

    keyboard = []
    for i, event in enumerate(events):
        summary = event.get("summary", "Untitled")
        icon    = "✅" if summary.startswith("✅") else "⬜"
        keyboard.append([InlineKeyboardButton(icon + " " + summary, callback_data="toggle_" + str(i))])
    keyboard.append([InlineKeyboardButton("Save & Close", callback_data="save_done")])

    done_count = sum(1 for e in events if e.get("summary", "").startswith("✅"))
    await app.bot.send_message(
        chat_id,
        "Good evening, " + NAME + "! Time to wrap up.\n\n"
        "Calendar Check-In - " + today + "\n"
        "Completed " + str(done_count) + "/" + str(len(events)) + " activities.\n"
        "Tap each to mark it done:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


# ── /delete ───────────────────────────────────────────────────────────────────
async def cmd_delete(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tz    = pytz.timezone(get_timezone())
    today = datetime.now(tz).strftime("%Y-%m-%d")
    
    try:
        events = get_todays_tasks(get_timezone())
    except Exception as e:
        logger.error("Failed to fetch calendar for delete: " + str(e))
        await update.message.reply_text("Couldn't reach Google Calendar, " + NAME + ".")
        return

    if not events:
        await update.message.reply_text("No calendar events found for today to delete, " + NAME + ".")
        return

    # Store events in user_data for callback access
    context.user_data["delete_events"] = events

    keyboard = []
    for i, event in enumerate(events):
        summary = event.get("summary", "Untitled")
        keyboard.append([InlineKeyboardButton("🗑️ " + summary, callback_data="delete_" + str(i))])
    keyboard.append([InlineKeyboardButton("Cancel", callback_data="delete_cancel")])

    await update.message.reply_text(
        "Which event would you like to PERMANENTLY delete, " + NAME + "?\n\n"
        "Tap to remove from Google Calendar:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


# ── /siri_delete ──────────────────────────────────────────────────────────────
async def cmd_siri_delete(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Silent deletion for Siri integration."""
    if not context.args:
        return

    query = " ".join(context.args)
    deleted_name = delete_event_by_name(query, get_timezone())
    
    if deleted_name:
        await update.message.reply_text("🗑️ Siri Deleted: " + deleted_name)
    else:
        await update.message.reply_text("❓ Siri couldn't find '" + query + "' to delete.")


# ── /siri_summary ─────────────────────────────────────────────────────────────
async def cmd_siri_summary(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Text-only summary of achieved and pending tasks for Siri to read aloud."""
    try:
        events = get_todays_tasks(get_timezone())
    except Exception as e:
        logger.error("Siri summary failed: " + str(e))
        await update.message.reply_text("I'm sorry, I couldn't access your calendar right now.")
        return

    if not events:
        await update.message.reply_text("You have no activities scheduled for today, " + NAME + ".")
        return

    completed_tasks = [e for e in events if "✅" in e.get("summary", "")]
    missed_tasks    = [e for e in events if "❌" in e.get("summary", "")]
    pending_tasks   = [e for e in events if "✅" not in e.get("summary", "") and "❌" not in e.get("summary", "")]
    
    summary_lines = [f"Hi {NAME}, here is your progress for today:"]
    
    # Achievements
    if completed_tasks:
        summary_lines.append("\n✅ What you've achieved:")
        for e in completed_tasks:
            title = e.get("summary", "Untitled").replace("✅ ", "").replace("🤖 ", "").strip()
            summary_lines.append(f"- {title}")

    # Pending
    if pending_tasks:
        summary_lines.append("\n⏳ Tasks pending to complete:")
        for e in pending_tasks:
            title = e.get("summary", "Untitled").replace("🤖 ", "").strip()
            summary_lines.append(f"- {title}")
    
    # Missed
    if missed_tasks:
        summary_lines.append("\n❌ Tasks missed:")
        for e in missed_tasks:
            title = e.get("summary", "Untitled").replace("❌ ", "").replace("🤖 ", "").strip()
            summary_lines.append(f"- {title}")

    if not pending_tasks and not completed_tasks and not missed_tasks:
        summary_lines.append("\nNo tasks found for today.")
    elif not pending_tasks and completed_tasks:
        summary_lines.append("\nAmazing work! You've finished everything for today!")

    await update.message.reply_text("\n".join(summary_lines))


# ── /addhabit ─────────────────────────────────────────────────────────────────
def _split_habit_lines(raw_text: str) -> list[str]:
    """
    Split a single or multi-line /addhabit message into individual habit rule strings.
    Handles pasting multiple lines with or without repeated '/addhabit' prefixes.
    """
    lines = []
    for line in (raw_text or "").splitlines():
        cleaned = re.sub(r"^/addhabit(?:@\w+)?\s*", "", line.strip(), flags=re.IGNORECASE).strip()
        if cleaned:
            lines.append(cleaned)
    return lines


async def cmd_addhabit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    habit_lines = _split_habit_lines(update.message.text or "")
    if not habit_lines:
        await update.message.reply_text(
            "Usage: /addhabit <habit rule>\n"
            "(You can also paste multiple lines at once!)\n\n"
            "Examples:\n"
            "/addhabit Gym - 4 times a week\n"
            "Read book 3 times a week\n"
            "VoiceTube oral English practicing 30 mins 4 times a week\n\n"
            "Re-run /addhabit with the same name to update its target or duration!"
        )
        return

    saved_list = []
    for raw in habit_lines:
        saved = add_habit(raw, update_if_exists=True)
        if saved:
            saved_list.append(saved)

    if not saved_list:
        await update.message.reply_text("Couldn't save those habit rules, " + NAME + ".")
        return

    if len(saved_list) == 1:
        saved = saved_list[0]
        win_note = f" • {saved['preferred_window']}" if saved.get("preferred_window", "any") != "any" else ""
        kw_note  = ", ".join(saved.get("keywords", [])[:4])
        await update.message.reply_text(
            f"🎯 Habit rule saved, {NAME}!\n\n"
            f"Habit: {saved['name']}\n"
            f"Target: {saved['weekly_target']}x / week • {saved['duration_mins']} mins{win_note}\n"
            f"Calendar keywords: {kw_note}\n\n"
            f"I'll track your weekly progress automatically (counting only ✅ completed events) "
            f"and prompt you in the morning if you need to slot it in!\n\n"
            f"Want a monthly reward? /setreward {saved['name']} | your reward"
        )
    else:
        lines = [f"🎯 Saved {len(saved_list)} habit rules, {NAME}!\n"]
        for s in saved_list:
            win_note = f" • {s['preferred_window']}" if s.get("preferred_window", "any") != "any" else ""
            lines.append(f"• {s['name']} — {s['weekly_target']}x/wk • {s['duration_mins']}m{win_note}")
        lines.append("\nRun /habitplan or /dashboard anytime to see your progress!")
        await update.message.reply_text("\n".join(lines))


# ── /setreward ────────────────────────────────────────────────────────────────
async def cmd_setreward(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args or "|" not in " ".join(context.args):
        await update.message.reply_text(
            "Usage: /setreward <habit name> | <your reward>\n\n"
            "Example:\n/setreward Exercise | Buy new running shoes"
        )
        return
    full   = " ".join(context.args)
    parts  = full.split("|", 1)
    name   = parts[0].strip()
    reward = parts[1].strip()
    if set_reward(name, reward):
        await update.message.reply_text(
            "Perfect motivation, " + NAME + "!\n\n"
            "Habit: " + name + "\n"
            "Reward: " + reward + "\n\n"
            "Complete every day this month and you'll earn it! 🎁"
        )
    else:
        await update.message.reply_text("Couldn't find habit '" + name + "'. Use /habits to check.")


# ── /removehabit ──────────────────────────────────────────────────────────────
async def cmd_removehabit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    habits = list_habits()
    if not habits:
        await update.message.reply_text(f"No habits to remove, {NAME}!")
        return

    if context.args:
        query_name = " ".join(context.args).strip()
        if remove_habit(query_name):
            await update.message.reply_text("🗑️ Done, " + NAME + ". Habit '" + query_name + "' removed.")
            return
        # Fallback: case-insensitive partial match if unambiguous
        q_lower = query_name.lower()
        matches = [h for h in habits if q_lower in h["name"].lower()]
        if len(matches) == 1:
            remove_habit(matches[0]["name"])
            await update.message.reply_text("🗑️ Done, " + NAME + ". Habit '" + matches[0]["name"] + "' removed.")
            return

    # Show tap-to-delete inline buttons
    context.user_data["remove_habits"] = [h["name"] for h in habits]
    keyboard = []
    for i, h in enumerate(habits):
        label = f"🗑️ {h['name']} ({h.get('weekly_target', 7)}x/wk)"
        if len(label) > 58:
            label = label[:55] + "..."
        keyboard.append([InlineKeyboardButton(label, callback_data=f"rmhab_{i}")])
    keyboard.append([InlineKeyboardButton("Cancel", callback_data="rmhab_cancel")])

    await update.message.reply_text(
        f"Tap a habit to remove it, {NAME}:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


# ── /habits ───────────────────────────────────────────────────────────────────
async def cmd_habits(update: Update, context: ContextTypes.DEFAULT_TYPE):
    habits = list_habits()
    if not habits:
        await update.message.reply_text("No habits yet, " + NAME + "! Use /addhabit <name>")
        return

    tz    = pytz.timezone(get_timezone())
    today = datetime.now(tz).strftime("%Y-%m-%d")
    lines = []
    for h in habits:
        s          = get_streak(h["name"], get_timezone())
        emoji      = streak_emoji(s["current"])
        done       = h.get("log", {}).get(today)
        check      = "✅" if done else ("⬜" if done is False else "❓")
        reward_tag = " 🎁" if h.get("reward") else ""
        rule_tag   = f" [{h.get('weekly_target', 7)}x/wk, {h.get('duration_mins', 60)}m]"
        lines.append(check + " " + h["name"] + rule_tag + reward_tag + " - " + emoji + " " + str(s["current"]) + "d streak (best: " + str(s["best"]) + "d)")

    await update.message.reply_text(
        "Here are your habits, " + NAME + ":\n\n" + "\n".join(lines) + "\n\n"
        "🎁 = has a monthly reward\nUse /habitplan to check weekly targets & schedule free slots"
    )


# ── /habitcheck ───────────────────────────────────────────────────────────────
async def cmd_habitcheck(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tz    = pytz.timezone(get_timezone())
    today = datetime.now(tz).strftime("%Y-%m-%d")
    await send_habit_checkin(context.application, update.effective_chat.id, today)


async def send_habit_checkin(app, chat_id: int, date: str):
    habits = get_habits_for_date(date)
    if not habits:
        await app.bot.send_message(chat_id, "No habits set up yet! Use /addhabit <name>")
        return

    keyboard = []
    for i, h in enumerate(habits):
        icon  = "✅" if h["done"] else "⬜"
        s     = get_streak(h["name"], get_timezone())
        label = icon + " " + h["name"] + " (" + streak_emoji(s["current"]) + " " + str(s["current"]) + "d)"
        keyboard.append([InlineKeyboardButton(label, callback_data="habit_" + str(i) + "_" + date)])
    keyboard.append([InlineKeyboardButton("Save Habits", callback_data="habits_save_" + date)])

    done_count = sum(1 for h in habits if h["done"] is True)
    await app.bot.send_message(
        chat_id,
        "Habit Check-In - " + date + "\n\n"
        "How did you do today, " + NAME + "?\n" +
        str(done_count) + "/" + str(len(habits)) + " habits completed",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


# ── /weeklyhabits ─────────────────────────────────────────────────────────────
async def cmd_weeklyhabits(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_weekly_habit_summary(context.application, update.effective_chat.id)


async def send_weekly_habit_summary(app, chat_id: int):
    summary = get_weekly_summary(get_timezone())
    habits  = summary["habits"]
    dates   = summary["dates"]

    if not habits:
        await app.bot.send_message(chat_id, "No habits tracked yet! Use /addhabit to start.")
        return

    day_labels = [datetime.strptime(d, "%Y-%m-%d").strftime("%a") for d in dates]
    rows = [NAME + "'s Weekly Habit Summary\n"]
    for name, data in habits.items():
        dots = ["🟢" if d is True else ("🔴" if d is False else "⚪") for d in data["days"]]
        target_str = f"{data.get('done_count', 0)}/{data.get('weekly_target', 7)}"
        rows.append(streak_emoji(data["streak"]) + " " + name + (" 🎁" if data.get("reward") else ""))
        rows.append(" ".join(dots) + f"  {target_str} ({int(data['rate'])}%) - " + str(data["streak"]) + "d streak")
        rows.append("")

    rows.append("  ".join(day_labels))
    rows.append("\n🟢 Done  🔴 Missed  ⚪ Not logged")
    await app.bot.send_message(chat_id, "\n".join(rows))


# ── /monthlyhabits ────────────────────────────────────────────────────────────
async def cmd_monthlyhabits(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_monthly_habit_summary(context.application, update.effective_chat.id)


async def send_monthly_habit_summary(app, chat_id: int):
    habits = list_habits()
    if not habits:
        await app.bot.send_message(chat_id, "No habits yet! Use /addhabit to start.")
        return

    tz         = pytz.timezone(get_timezone())
    month_name = datetime.now(tz).strftime("%B %Y")
    rows       = [NAME + "'s Monthly Progress - " + month_name + "\n"]

    for h in habits:
        progress = get_monthly_progress(h["name"], timezone=get_timezone())
        done     = progress["days_done"]
        elapsed  = progress["days_elapsed"]
        rate     = progress["completion_rate"]
        reward   = progress.get("reward")
        streak   = get_streak(h["name"], get_timezone())["current"]
        filled   = int(rate / 10)
        bar      = "█" * filled + "░" * (10 - filled)

        rows.append(streak_emoji(streak) + " " + h["name"])
        rows.append("[" + bar + "] " + str(done) + "/" + str(elapsed) + " days (" + str(int(rate)) + "%)")

        if reward:
            if progress["reward_earned"]:
                rows.append("🎁 Reward EARNED: " + reward + " - Go enjoy it, " + NAME + "!")
            else:
                rows.append("🎁 Reward: " + reward + " (" + str(progress["days_in_month"] - done) + " days left!)")
        rows.append("")

    await app.bot.send_message(chat_id, "\n".join(rows))


async def send_month_end_rewards(app, chat_id: int):
    earned = check_month_complete(get_timezone())
    if not earned:
        return
    rows = ["Congratulations, " + NAME + "! Full month of habits complete!\n"]
    for p in earned:
        rows.append("🏆 " + p["name"])
        rows.append("Reward earned: " + p["reward"] + " - Go enjoy it!\n")
    await app.bot.send_message(chat_id, "\n".join(rows))


# ── Button callbacks ──────────────────────────────────────────────────────────
async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    tz    = pytz.timezone(get_timezone())
    today = datetime.now(tz).strftime("%Y-%m-%d")

    if query.data.startswith("toggle_"):
        idx    = int(query.data.split("_")[1])
        events = context.user_data.get("review_events", [])
        if not events or idx >= len(events):
            await query.edit_message_text("Session expired. Please use /review again.")
            return

        event   = events[idx]
        summary = event.get("summary", "")
        is_done = summary.startswith("✅")
        
        # Toggle on Google Calendar
        try:
            mark_task_complete(event["id"], not is_done)
            # Update local list
            if not is_done:
                event["summary"] = "✅ " + summary.replace("🤖 ", "").replace("📝 ", "").replace("❌ ", "")
            else:
                event["summary"] = "🤖 " + summary.replace("✅ ", "")
        except Exception as e:
            logger.error("Failed to toggle calendar event: " + str(e))
            await query.message.reply_text("Failed to update Google Calendar.")
            return

        keyboard = []
        for i, e in enumerate(events):
            s    = e.get("summary", "Untitled")
            icon = "✅" if s.startswith("✅") else "⬜"
            keyboard.append([InlineKeyboardButton(icon + " " + s, callback_data="toggle_" + str(i))])
        keyboard.append([InlineKeyboardButton("Save & Close", callback_data="save_done")])

        done_count = sum(1 for e in events if e.get("summary", "").startswith("✅"))
        await query.edit_message_text(
            "Calendar Check-In - " + today + "\n"
            "Completed " + str(done_count) + "/" + str(len(events)) + " activities, " + NAME + ".\n"
            "Tap to mark done:",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )

    elif query.data == "save_done":
        events      = context.user_data.get("review_events", [])
        if not events:
            await query.edit_message_text("Review complete.")
            return

        completed_tasks = [e for e in events if e.get("summary", "").startswith("✅")]
        pending_tasks   = [e for e in events if not e.get("summary", "").startswith("✅")]
        
        done_count  = len(completed_tasks)
        total_count = len(events)

        if done_count == total_count:
            msg = "Amazing work, " + NAME + "! You completed ALL " + str(total_count) + " activities! 🎉\n"
            for e in completed_tasks:
                title = e.get("summary", "Untitled").replace("✅ ", "").replace("🤖 ", "").replace("❌ ", "").strip()
                msg += f"\n- {title}"
        else:
            msg = f"Day Summary - {today}\n\nCompleted: {done_count}/{total_count}"
            
            if completed_tasks:
                msg += "\n\n✅ What you've achieved:"
                for e in completed_tasks:
                    title = e.get("summary", "Untitled").replace("✅ ", "").replace("🤖 ", "").replace("❌ ", "").strip()
                    msg += f"\n- {title}"
            
            # Check if any pending tasks are in the future
            now = datetime.now(tz)
            future_count = 0
            if pending_tasks:
                msg += "\n\n⏳ Remaining tasks:"
                for e in pending_tasks:
                    title = e.get("summary", "Untitled").replace("🤖 ", "").strip()
                    msg += f"\n- {title}"
                    
                    # Check if it's in the future
                    start = e.get("start", {})
                    if "dateTime" in start:
                        start_dt = datetime.fromisoformat(start["dateTime"].replace("Z", "+00:00")).astimezone(tz)
                        if start_dt > now:
                            future_count += 1
                    
                    # Mark as incomplete on Google Calendar (only if not in the future)
                    # Actually, if the user is reviewing, they might want to mark them ❌ even if future.
                    # But for now, let's just mark them ❌ as requested by the current logic,
                    # but change the closing message.
                    try:
                        mark_task_incomplete(e["id"])
                    except Exception as ex:
                        logger.error(f"Failed to mark task {e['id']} as incomplete: {ex}")
            
            if future_count > 0:
                msg += f"\n\nYou still have {future_count} tasks scheduled for later today. Keep going, {NAME}!"
            else:
                msg += f"\n\nGood effort, {NAME}. Tomorrow is a new chance!"
        
        context.user_data["review_events"] = []
        if pending_tasks:
            context.user_data["rollover_events"] = pending_tasks
            rollover_markup = InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        f"➡️ Move {len(pending_tasks)} unfinished to tomorrow",
                        callback_data="rollover_tomorrow",
                    )
                ],
                [InlineKeyboardButton("Done", callback_data="rollover_skip")],
            ])
            await query.edit_message_text(msg, reply_markup=rollover_markup)
        else:
            context.user_data["rollover_events"] = []
            await query.edit_message_text(msg)

    elif query.data == "rollover_tomorrow":
        pending = context.user_data.get("rollover_events", [])
        context.user_data["rollover_events"] = []
        if not pending:
            await query.edit_message_reply_markup(reply_markup=None)
            return
        try:
            moved = rollover_events_to_tomorrow(pending, get_timezone())
            if moved:
                lines = [f"➡️ Rolled over {len(moved)} task(s) to tomorrow ({moved[0]['date']}):\n"]
                for m in moved:
                    t_str = _format_time_slot(m.get("start_time"), m.get("end_time"))
                    lines.append(f"• {t_str} — {m['title']}")
                await query.edit_message_reply_markup(reply_markup=None)
                await query.message.reply_text("\n".join(lines))
            else:
                await query.edit_message_reply_markup(reply_markup=None)
                await query.message.reply_text("Those tasks are already on tomorrow's calendar!")
        except Exception as e:
            logger.error("Task rollover failed: %s", e)
            await query.message.reply_text(f"Couldn't move tasks to tomorrow.\nError: {e}")

    elif query.data == "rollover_skip":
        context.user_data["rollover_events"] = []
        await query.edit_message_reply_markup(reply_markup=None)

    elif query.data.startswith("rmhab_"):
        if query.data == "rmhab_cancel":
            context.user_data["remove_habits"] = []
            await query.edit_message_text("Habit removal cancelled.")
            return
        idx = int(query.data.replace("rmhab_", ""))
        names = context.user_data.get("remove_habits", [])
        if not names or idx >= len(names):
            await query.edit_message_text("Session expired. Run /removehabit again.")
            return
        target_name = names[idx]
        remove_habit(target_name)
        context.user_data["remove_habits"] = []
        await query.edit_message_text(f"🗑️ Removed habit: {target_name}")

    elif query.data.startswith("delete_"):
        if query.data == "delete_cancel":
            context.user_data["delete_events"] = []
            await query.edit_message_text("Deletion cancelled.")
            return

        idx    = int(query.data.split("_")[1])
        events = context.user_data.get("delete_events", [])
        if not events or idx >= len(events):
            await query.edit_message_text("Session expired. Please use /delete again.")
            return

        event   = events[idx]
        summary = event.get("summary", "Untitled")
        
        try:
            delete_event(event["id"])
            await query.edit_message_text("🗑️ Deleted from Google Calendar: " + summary)
        except Exception as e:
            logger.error("Failed to delete calendar event: " + str(e))
            await query.message.reply_text("Failed to delete from Google Calendar.")
        
        context.user_data["delete_events"] = []

    elif query.data.startswith("habit_"):
        parts  = query.data.split("_")
        idx    = int(parts[1])
        date   = parts[2]
        habits = get_habits_for_date(date)
        mark_habit(habits[idx]["name"], not (habits[idx]["done"] is True), date)

        habits   = get_habits_for_date(date)
        keyboard = []
        for i, h in enumerate(habits):
            icon  = "✅" if h["done"] else "⬜"
            s     = get_streak(h["name"], get_timezone())
            label = icon + " " + h["name"] + " (" + streak_emoji(s["current"]) + " " + str(s["current"]) + "d)"
            keyboard.append([InlineKeyboardButton(label, callback_data="habit_" + str(i) + "_" + date)])
        keyboard.append([InlineKeyboardButton("Save Habits", callback_data="habits_save_" + date)])

        done_count = sum(1 for h in habits if h["done"] is True)
        await query.edit_message_text(
            "Habit Check-In - " + date + "\n\n"
            "How did you do today, " + NAME + "?\n" +
            str(done_count) + "/" + str(len(habits)) + " habits completed",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )

    elif query.data.startswith("habits_save_"):
        date   = query.data.replace("habits_save_", "")
        habits = get_habits_for_date(date)
        lines  = []
        for h in habits:
            s    = get_streak(h["name"], get_timezone())
            icon = "✅" if h["done"] is True else "❌"
            reward_note = ""
            if h.get("reward") and h["done"] is True:
                p = get_monthly_progress(h["name"], timezone=get_timezone())
                reward_note = " - Reward earned! 🎁" if p.get("reward_earned") else " - " + str(p["days_in_month"] - p["days_done"]) + " days left!"
            lines.append(icon + " " + h["name"] + " - " + streak_emoji(s["current"]) + " " + str(s["current"]) + "d" + reward_note)

        msg = "Habits saved - " + date + "\n\n" + "\n".join(lines)
        msg += "\n\nPerfect habit day, " + NAME + "! 🔥" if all(h["done"] is True for h in habits) else "\n\nEvery day counts, " + NAME + ". See you tomorrow!"
        await query.edit_message_text(msg)

    # ── Weekly plan confirmation callbacks ────────────────────────────────────
    elif query.data.startswith("wk_approve_"):
        proposal_id = int(query.data.replace("wk_approve_", ""))
        proposal = db.get_weekly_proposal(proposal_id)
        if not proposal or proposal["status"] != "pending":
            await query.edit_message_text("This weekly plan has already been processed or expired.")
            return

        selected_count = sum(1 for item in proposal["items"] if item.get("selected", True))
        if selected_count == 0:
            db.update_weekly_proposal_status(proposal_id, "cancelled")
            await query.edit_message_text("No items were selected — nothing added to Google Calendar.")
            return

        await query.edit_message_text(f"Adding {selected_count} events to Google Calendar...")
        try:
            created = commit_weekly_proposal(proposal_id, get_timezone())
            await query.edit_message_text(
                f"✅ All set, {NAME}! Added {len(created)} events for the week of {proposal['week_start']}.\n\n"
                "Your mornings are ready — just send a message anytime if you want to add extras!"
            )
        except Exception as e:
            logger.error("Failed to commit weekly proposal: %s", e)
            await query.edit_message_text(f"Failed to add weekly events to Google Calendar.\nError: {e}")

    elif query.data.startswith("wk_cancel_"):
        proposal_id = int(query.data.replace("wk_cancel_", ""))
        db.update_weekly_proposal_status(proposal_id, "cancelled")
        await query.edit_message_text("Skipped next week's predicted schedule. Run /planweek anytime if you change your mind!")

    elif query.data.startswith("wk_overview_"):
        proposal_id = int(query.data.replace("wk_overview_", ""))
        proposal = db.get_weekly_proposal(proposal_id)
        if not proposal or proposal["status"] != "pending":
            await query.edit_message_text("This weekly plan is no longer active.")
            return
        text, markup = _build_weekly_overview_message(proposal_id, proposal["week_start"], proposal["items"])
        await query.edit_message_text(text, reply_markup=markup)

    elif query.data.startswith("wk_day_"):
        parts = query.data.split("_")
        proposal_id = int(parts[2])
        day_idx     = int(parts[3])
        proposal = db.get_weekly_proposal(proposal_id)
        if not proposal or proposal["status"] != "pending":
            await query.edit_message_text("This weekly plan is no longer active.")
            return
        text, markup = _build_weekly_day_message(proposal_id, proposal["items"], day_idx)
        await query.edit_message_text(text, reply_markup=markup)

    elif query.data.startswith("wk_toggle_"):
        parts = query.data.split("_")
        proposal_id = int(parts[2])
        day_idx     = int(parts[3])
        item_idx    = int(parts[4])
        proposal = db.get_weekly_proposal(proposal_id)
        if not proposal or proposal["status"] != "pending":
            await query.edit_message_text("This weekly plan is no longer active.")
            return
        items = proposal["items"]
        if 0 <= item_idx < len(items):
            items[item_idx]["selected"] = not items[item_idx].get("selected", True)
            db.update_weekly_proposal_items(proposal_id, items)
        text, markup = _build_weekly_day_message(proposal_id, items, day_idx)
        await query.edit_message_text(text, reply_markup=markup)

    # ── Gmail event callbacks ─────────────────────────────────────────────────
    elif query.data.startswith("mail_undo_"):
        event_id = query.data.replace("mail_undo_", "")
        try:
            undo_auto_added_event(event_id)
            await query.edit_message_text("↩️ Undone — removed that email event from Google Calendar.")
        except Exception as e:
            logger.error("Failed to undo email event: %s", e)
            await query.edit_message_text(f"Couldn't delete event from Google Calendar.\nError: {e}")

    elif query.data.startswith("mail_add_"):
        proposal_id = int(query.data.replace("mail_add_", ""))
        try:
            added = approve_email_proposal(proposal_id, get_timezone())
            if not added:
                await query.edit_message_text("This email event was already handled.")
                return
            time_str = _format_time_slot(added.get("start_time"), added.get("end_time"))
            await query.edit_message_text(
                f"✅ Added to Google Calendar:\n"
                f"📧 {added['title']}\n"
                f"📅 {added['date']} ({time_str})"
            )
        except Exception as e:
            logger.error("Failed to approve email proposal: %s", e)
            await query.edit_message_text(f"Failed to add email event to Google Calendar.\nError: {e}")

    elif query.data.startswith("mail_ignore_"):
        proposal_id = int(query.data.replace("mail_ignore_", ""))
        ignore_email_proposal(proposal_id)
        await query.edit_message_text("❌ Ignored — email event will not be added.")

    # ── Weekly habit target & unmarked past-event callbacks ───────────────────
    elif query.data.startswith("hpast_done_"):
        event_id = query.data.replace("hpast_done_", "")
        try:
            mark_task_complete(event_id, True)
            await query.edit_message_text("✅ Marked as completed on Google Calendar! Your weekly count is updated.")
        except Exception as e:
            logger.error("Failed to mark past habit event done: %s", e)
            await query.edit_message_text(f"Couldn't update Google Calendar.\nError: {e}")

    elif query.data.startswith("hpast_miss_"):
        event_id = query.data.replace("hpast_miss_", "")
        try:
            mark_task_incomplete(event_id)
            await query.edit_message_text("❌ Marked as missed on Google Calendar. Use /habitplan to reschedule if needed!")
        except Exception as e:
            logger.error("Failed to mark past habit event missed: %s", e)
            await query.edit_message_text(f"Couldn't update Google Calendar.\nError: {e}")

    elif query.data.startswith("hplan_add_"):
        parts = query.data.split("_")
        suggestion_id = int(parts[2])
        item_idx      = int(parts[3])
        try:
            added = schedule_habit_suggestion_item(suggestion_id, item_idx, get_timezone())
            if not added:
                await query.edit_message_text("This suggestion is no longer active.")
                return
            bundle = db.get_habit_suggestion(suggestion_id)
            text, markup = _build_habit_suggestion_card(suggestion_id, bundle["items"])
            await query.edit_message_text(text, reply_markup=markup)
        except Exception as e:
            logger.error("Failed to schedule habit suggestion: %s", e)
            await query.edit_message_text(f"Failed to add habit to Google Calendar.\nError: {e}")

    elif query.data.startswith("hplan_all_"):
        suggestion_id = int(query.data.replace("hplan_all_", ""))
        bundle = db.get_habit_suggestion(suggestion_id)
        if not bundle or bundle["status"] != "pending":
            await query.edit_message_text("This suggestion is no longer active.")
            return
        added_names = []
        try:
            for idx, item in enumerate(bundle["items"]):
                if not item.get("added"):
                    res = schedule_habit_suggestion_item(suggestion_id, idx, get_timezone())
                    if res:
                        t_str = _format_time_slot(res.get("start_time"), res.get("end_time"))
                        added_names.append(f"• {res['habit_name']} ({t_str})")
            await query.edit_message_text(
                f"✅ Added {len(added_names)} habit(s) to today's Google Calendar:\n\n"
                + "\n".join(added_names)
                + "\n\nLet's hit those weekly targets! 💪"
            )
        except Exception as e:
            logger.error("Failed to schedule all habits: %s", e)
            await query.edit_message_text(f"Failed to add habits to Google Calendar.\nError: {e}")

    elif query.data.startswith("hplan_skip_"):
        suggestion_id = int(query.data.replace("hplan_skip_", ""))
        db.update_habit_suggestion_status(suggestion_id, "skipped")
        await query.edit_message_text("⏭️ Skipped for today — run /habitplan anytime if you want to slot them in later.")


# ── Morning Digest ────────────────────────────────────────────────────────────

async def send_morning_digest(app, chat_id: int):
    """Send today's pre-planned schedule at 8:30 AM instead of starting from a blank slate."""
    tz = pytz.timezone(get_timezone())
    today_label = datetime.now(tz).strftime("%A, %d %b")

    try:
        events = get_todays_tasks(get_timezone())
    except Exception as e:
        logger.error("Morning digest calendar fetch failed: %s", e)
        events = []

    if events:
        lines = [f"Good morning, {NAME}! Here's your schedule for {today_label} ({len(events)} events):\n"]
        for ev in events:
            title = strip_status_icons(ev.get("summary", "Untitled"))
            start = ev.get("start", {})
            end   = ev.get("end", {})
            if "dateTime" in start:
                s_dt = datetime.fromisoformat(start["dateTime"].replace("Z", "+00:00")).astimezone(tz)
                e_dt = datetime.fromisoformat(end["dateTime"].replace("Z", "+00:00")).astimezone(tz) if "dateTime" in end else None
                t_label = s_dt.strftime("%H:%M") + (f"-{e_dt.strftime('%H:%M')}" if e_dt else "")
                lines.append(f"• {t_label} — {title}")
            else:
                lines.append(f"• All day — {title}")
        lines.append("\nReply only if you want to add more tasks today! 💪")
        await app.bot.send_message(chat_id, "\n".join(lines))
    else:
        await app.bot.send_message(
            chat_id,
            "Good morning, " + NAME + "! What do you want to achieve today?\n\n"
            "Send me your tasks, one per line.\n"
            "Tip: Use /planweek to auto-predict your weekly routine so you don't have to type it every day!",
        )
    app.bot_data["waiting_for_tasks"] = True

    # Also check weekly habit targets & flag unmarked past events
    await send_habit_target_check(app, chat_id, silent_if_no_habits=True)


# ── Weekly Habit Target Check & Free-Slot Scheduling (/habitplan) ─────────────

def _build_habit_suggestion_card(suggestion_id: int, items: list[dict]):
    remaining = [i for i in items if not i.get("added")]
    lines = ["🎯 Add missing weekly habits to today's calendar?\n"]
    keyboard = []
    for idx, item in enumerate(items):
        t_str = _format_time_slot(item.get("start_time"), item.get("end_time"))
        if item.get("added"):
            lines.append(f"✅ {item['habit_name']} ({t_str}) — Added!")
        else:
            urg = "🔴 " if item.get("urgent") else ""
            lines.append(f"• {urg}{item['habit_name']} ({item['duration_mins']}m) → {t_str}")
            keyboard.append([
                InlineKeyboardButton(
                    f"➕ {item['habit_name']} @ {t_str}"[:60],
                    callback_data=f"hplan_add_{suggestion_id}_{idx}",
                )
            ])

    if not remaining:
        return "\n".join(lines) + "\n\nAll suggested habits added to today's calendar! 💪", None

    if len(remaining) > 1:
        keyboard.append([
            InlineKeyboardButton(f"✅ Add All ({len(remaining)})", callback_data=f"hplan_all_{suggestion_id}"),
            InlineKeyboardButton("⏭️ Not Today", callback_data=f"hplan_skip_{suggestion_id}"),
        ])
    else:
        keyboard.append([
            InlineKeyboardButton("⏭️ Not Today", callback_data=f"hplan_skip_{suggestion_id}")
        ])
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


async def cmd_habitplan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Checking your weekly habit targets against Google Calendar...")
    await send_habit_target_check(context.application, update.effective_chat.id, silent_if_no_habits=False)


async def send_habit_target_check(app, chat_id: int, silent_if_no_habits: bool = True):
    if not list_habits():
        if not silent_if_no_habits:
            await app.bot.send_message(
                chat_id,
                f"No habit rules set up yet, {NAME}!\n\n"
                "Try:\n"
                "/addhabit Gym - 4 times a week\n"
                "/addhabit Read book 3 times a week\n"
                "/addhabit VoiceTube oral English 30 mins 4 times a week",
            )
        return

    try:
        report = build_daily_habit_plan(get_timezone())
    except Exception as e:
        logger.error("Weekly habit target check failed: %s", e)
        if not silent_if_no_habits:
            await app.bot.send_message(chat_id, f"Couldn't check Google Calendar for weekly habits.\nError: {e}")
        return

    # 1. Pace overview message
    days_left = report["days_left"]
    lines = [f"🎯 Weekly Habit Targets ({days_left} day{'s' if days_left != 1 else ''} left this week):\n"]
    for h in report["habits"]:
        done   = h["completed"]
        target = h["weekly_target"]
        sched  = h["scheduled"]
        rem    = h["remaining_needed"]
        unconf = len(h["unconfirmed_past"])

        if done >= target:
            icon = "✅"
            detail = "Target met! 🎉"
        elif h["urgent"]:
            icon = "🔴"
            detail = f"{rem} still needed (schedule today!)"
        elif rem > 0:
            icon = "🟡"
            detail = f"{rem} still unscheduled" + (f", {sched} scheduled" if sched else "")
        else:
            icon = "📅"
            detail = f"{sched} scheduled ahead — on track"

        unconf_note = f" ⚠️ {unconf} unmarked past" if unconf else ""
        lines.append(f"{icon} {h['name']}: {done}/{target} done — {detail}{unconf_note}")

    await app.bot.send_message(chat_id, "\n".join(lines))

    # 2. Flag any past unmarked (🤖) events so completion counts stay accurate
    for item in report.get("unconfirmed_past", []):
        msg = (
            f"⚠️ Unmarked Past Event ({item['date']})\n\n"
            f"Event: {item['summary']}\n"
            f"Matched habit: {item['habit_name']}\n\n"
            f"It's still unmarked (not ✅), so it isn't counted toward your weekly target yet. Did you complete it?"
        )
        markup = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Yes, mark done", callback_data=f"hpast_done_{item['event_id']}"),
                InlineKeyboardButton("❌ No, mark missed", callback_data=f"hpast_miss_{item['event_id']}"),
            ]
        ])
        await app.bot.send_message(chat_id, msg, reply_markup=markup)

    # 3. Offer one-tap free-slot scheduling for habits behind target today
    suggestions = report.get("suggestions") or []
    suggestion_id = report.get("suggestion_id")
    if suggestions and suggestion_id:
        text, markup = _build_habit_suggestion_card(suggestion_id, suggestions)
        await app.bot.send_message(chat_id, text, reply_markup=markup)


# ── Weekly Routine Prediction (/planweek) ─────────────────────────────────────

def _format_time_slot(start_time: str | None, end_time: str | None) -> str:
    if start_time and end_time:
        return f"{start_time}-{end_time}"
    if start_time:
        return start_time
    return "All day"


def _build_weekly_overview_message(proposal_id: int, week_start: str, items: list[dict], used_ai: bool | None = None):
    selected_count = sum(1 for item in items if item.get("selected", True))
    by_day = {}
    for item in items:
        by_day.setdefault((item["date"], item["day"]), []).append(item)

    header = f"📅 Next Week's Predicted Schedule (Week of {week_start})\n"
    if used_ai is True:
        header += "✨ Powered by Gemini + your 3-week calendar history\n"
    elif used_ai is False:
        header += "📊 Based on your 3-week calendar history & saved routines\n"

    lines = [header]
    for (date_str, day_name) in sorted(by_day.keys()):
        lines.append(f"{day_name} ({date_str}):")
        for item in by_day[(date_str, day_name)]:
            mark = "✅" if item.get("selected", True) else "⬜"
            t = _format_time_slot(item.get("start_time"), item.get("end_time"))
            reason = f" [{item['reason']}]" if item.get("reason") else ""
            lines.append(f"  {mark} {t} — {item['title']}{reason}")
        lines.append("")

    text = "\n".join(lines).strip()
    if len(text) > 3900:
        text = text[:3850] + "\n...\n(Use 'Review Day-by-Day' to view all items)"

    keyboard = [
        [InlineKeyboardButton(f"✅ Approve All ({selected_count} events)", callback_data=f"wk_approve_{proposal_id}")],
        [InlineKeyboardButton("✏️ Review Day-by-Day", callback_data=f"wk_day_{proposal_id}_0")],
        [InlineKeyboardButton("❌ Skip This Week", callback_data=f"wk_cancel_{proposal_id}")],
    ]
    return text, InlineKeyboardMarkup(keyboard)


def _build_weekly_day_message(proposal_id: int, items: list[dict], day_idx: int):
    # Collect unique (date, day) buckets in chronological order
    days = sorted({(item["date"], item["day"]) for item in items})
    if not days:
        return "No items in this proposal.", InlineKeyboardMarkup([])

    day_idx = max(0, min(day_idx, len(days) - 1))
    date_str, day_name = days[day_idx]

    keyboard = []
    for i, item in enumerate(items):
        if item["date"] != date_str:
            continue
        mark = "✅" if item.get("selected", True) else "⬜"
        t = _format_time_slot(item.get("start_time"), item.get("end_time"))
        label = f"{mark} {t} {item['title']}"[:60]
        keyboard.append([InlineKeyboardButton(label, callback_data=f"wk_toggle_{proposal_id}_{day_idx}_{i}")])

    nav_row = []
    if day_idx > 0:
        nav_row.append(InlineKeyboardButton("⬅️ Prev Day", callback_data=f"wk_day_{proposal_id}_{day_idx - 1}"))
    nav_row.append(InlineKeyboardButton("📋 Overview", callback_data=f"wk_overview_{proposal_id}"))
    if day_idx < len(days) - 1:
        nav_row.append(InlineKeyboardButton("Next Day ➡️", callback_data=f"wk_day_{proposal_id}_{day_idx + 1}"))
    keyboard.append(nav_row)

    selected_count = sum(1 for item in items if item.get("selected", True))
    keyboard.append([
        InlineKeyboardButton(f"💾 Confirm Selected ({selected_count})", callback_data=f"wk_approve_{proposal_id}")
    ])

    text = (
        f"✏️ Review Day {day_idx + 1}/{len(days)} — {day_name} ({date_str})\n\n"
        "Tap any event to toggle keep (✅) or skip (⬜):"
    )
    return text, InlineKeyboardMarkup(keyboard)


async def cmd_planweek(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Analyzing your past 3 weeks of calendar history & routines...")
    await send_weekly_plan_proposal(context.application, update.effective_chat.id)


async def send_weekly_plan_proposal(app, chat_id: int):
    try:
        result = generate_weekly_proposal(get_timezone())
    except Exception as e:
        logger.error("Weekly plan generation failed: %s", e)
        if "REAUTH_NEEDED" in str(e):
            await app.bot.send_message(
                chat_id,
                "🚨 **Google Auth Refresh Needed**\n\n"
                "Please run the bot locally once to re-authenticate with Calendar + Gmail scopes, "
                "then update `GOOGLE_TOKEN_B64` on Railway.",
                parse_mode="Markdown",
            )
        else:
            await app.bot.send_message(chat_id, f"Couldn't generate next week's plan right now.\nError: {e}")
        return

    items = result["items"]
    if not items:
        await app.bot.send_message(
            chat_id,
            f"Hi {NAME}! I didn't find enough recurring calendar events or saved routines yet to predict next week.\n\n"
            "You can add anchor routines anytime with:\n"
            "/addroutine weekday 9am-11am - Deep work",
        )
        return

    text, markup = _build_weekly_overview_message(
        result["proposal_id"], result["week_start"], items, used_ai=result["used_ai"]
    )
    await app.bot.send_message(chat_id, text, reply_markup=markup)


# ── Gmail Event Scanner (/checkmail) ──────────────────────────────────────────

async def cmd_checkmail(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Scanning your recent Gmail messages for events...")
    await run_email_scan_and_notify(context.application, update.effective_chat.id, silent_if_empty=False)


async def run_email_scan_and_notify(app, chat_id: int, silent_if_empty: bool = True):
    try:
        report = scan_recent_emails(get_timezone())
    except Exception as e:
        logger.error("Gmail scan failed: %s", e)
        if "REAUTH_NEEDED" in str(e):
            await app.bot.send_message(
                chat_id,
                "🚨 **Gmail Access Needs One-Time Authorization**\n\n"
                "1️⃣ Enable **Gmail API** in your Google Cloud Console project.\n"
                "2️⃣ Run the bot locally on your Mac once to approve the `gmail.readonly` scope.\n"
                "3️⃣ Update `GOOGLE_TOKEN_B64` on Railway.",
                parse_mode="Markdown",
            )
        elif not silent_if_empty:
            await app.bot.send_message(chat_id, f"Couldn't scan Gmail right now.\nError: {e}")
        return

    auto_added    = report["auto_added"]
    needs_confirm = report["needs_confirm"]

    for ev in auto_added:
        t_str = _format_time_slot(ev.get("start_time"), ev.get("end_time"))
        loc   = f"\n📍 {ev['location']}" if ev.get("location") else ""
        warn  = f"\n⚠️ Overlaps with: {', '.join(ev['conflicts'])}" if ev.get("conflicts") else ""
        msg = (
            f"📧 Auto-Added Event from Email\n\n"
            f"Title: {ev['title']}\n"
            f"When: {ev['date']} ({t_str}){loc}\n"
            f"From: {ev['sender']}\n"
            f"Subject: {ev['subject']}{warn}"
        )
        markup = InlineKeyboardMarkup([
            [InlineKeyboardButton("↩️ Undo (Remove from Calendar)", callback_data=f"mail_undo_{ev['event_id']}")]
        ])
        await app.bot.send_message(chat_id, msg, reply_markup=markup)

    for prop in needs_confirm:
        t_str = _format_time_slot(prop.get("start_time"), prop.get("end_time"))
        loc   = f"\n📍 {prop['location']}" if prop.get("location") else ""
        warn  = f"\n⚠️ Overlaps with: {', '.join(prop['conflicts'])}" if prop.get("conflicts") else ""
        conf  = int(round(prop.get("confidence", 0) * 100))
        msg = (
            f"📧 Possible Event Found in Email ({conf}% confidence)\n\n"
            f"Title: {prop['title']}\n"
            f"When: {prop['date']} ({t_str}){loc}\n"
            f"From: {prop['sender']}\n"
            f"Subject: {prop['subject']}{warn}"
        )
        markup = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Add to Calendar", callback_data=f"mail_add_{prop['proposal_id']}"),
                InlineKeyboardButton("❌ Ignore", callback_data=f"mail_ignore_{prop['proposal_id']}"),
            ]
        ])
        await app.bot.send_message(chat_id, msg, reply_markup=markup)

    if not auto_added and not needs_confirm and not silent_if_empty:
        await app.bot.send_message(
            chat_id,
            f"Checked {report['scanned']} new email(s) — no new calendar events found!",
        )


# ── Gmail Inbox Summary (/mailsummary + 8am/7pm schedule) ─────────────────────

def _parse_summary_hours(args: list[str] | None, default_hours: int = 24) -> int:
    """Parse optional range arg like '12h', '2d', '3' (days) into hours (1..168)."""
    if not args:
        return default_hours
    raw = args[0].strip().lower()
    if raw.endswith("h") and raw[:-1].isdigit():
        return max(1, min(168, int(raw[:-1])))
    if raw.endswith("d") and raw[:-1].isdigit():
        return max(1, min(168, int(raw[:-1]) * 24))
    if raw.isdigit():
        return max(1, min(168, int(raw) * 24))
    return default_hours


def _format_hours_label(hours: int) -> str:
    if hours % 24 == 0:
        days = hours // 24
        return "last 24h" if days == 1 else f"last {days}d"
    return f"last {hours}h"


def _format_email_digest_message(digest: dict, label: str | None = None) -> str:
    range_str = _format_hours_label(digest["hours"])
    prefix = f"{label} " if label else ""
    header = f"📬 {prefix}Gmail Summary ({range_str})\n"

    groups = digest["groups"]
    needs_action = groups.get("needs_action", [])
    fyi          = groups.get("fyi", [])
    receipts     = groups.get("receipts_notifications", [])
    filtered     = digest.get("filtered", 0)

    if digest["used_ai"]:
        if not (needs_action or fyi or receipts):
            note = f" ({filtered} marketing/scam filtered out)" if filtered else ""
            return f"{header}\nInbox is clean — no important emails{note}! ✨"

        lines = [header]
        if needs_action:
            lines.append("🔴 Needs Action")
            for item in needs_action:
                lines.append(f"• {item['sender']}: {item['summary']}")
            lines.append("")
        if fyi:
            lines.append("📌 FYI / Updates")
            for item in fyi:
                lines.append(f"• {item['sender']}: {item['summary']}")
            lines.append("")
        if receipts:
            lines.append("🧾 Receipts & Notifications")
            for item in receipts:
                lines.append(f"• {item['sender']}: {item['summary']}")
            lines.append("")
        if filtered:
            lines.append(f"🛡️ Filtered out {filtered} marketing/scam email(s).")
        text = "\n".join(lines).strip()
    else:
        raw = digest.get("raw_emails", [])
        if not raw:
            note = f" ({filtered} marketing/scam filtered out)" if filtered else ""
            return f"{header}\nInbox is clean — no important emails{note}! ✨"

        lines = [header + "(Plain list fallback — AI summary unavailable)\n"]
        for e in raw[:25]:
            sender = e["sender"].split("<")[0].strip().strip('"') or e["sender"]
            lines.append(f"• {sender} — {e['subject']}")
        if filtered:
            lines.append(f"\n🛡️ Filtered out {filtered} marketing/scam email(s).")
        text = "\n".join(lines).strip()

    if len(text) > 3950:
        text = text[:3920] + "\n..."
    return text


def _get_public_base_url() -> str | None:
    """Return this bot's public HTTPS URL (Railway auto-sets RAILWAY_PUBLIC_DOMAIN)."""
    explicit = (os.environ.get("PUBLIC_URL") or "").strip().rstrip("/")
    if explicit:
        return explicit if explicit.startswith("http") else f"https://{explicit}"
    domain = (os.environ.get("RAILWAY_PUBLIC_DOMAIN") or "").strip().rstrip("/")
    if domain:
        return f"https://{domain}"
    return None


def _make_gmail_button_url(
    thread_id: str | None = None,
    rfc822_id: str | None = None,
    fallback_url: str = "https://mail.google.com/mail/u/0/#inbox",
) -> str:
    """
    Build a Railway /open_gmail redirect URL so iPhone jumps into the Gmail app
    (googlegmail://), falling back to mail.google.com on desktop or local dev.
    """
    base = _get_public_base_url()
    if not base:
        return fallback_url
    params = {}
    if rfc822_id:
        params["msgid"] = rfc822_id
    if thread_id:
        params["thread"] = thread_id
    return f"{base}/open_gmail" + (f"?{urlencode(params)}" if params else "")


def _build_email_digest_markup(digest: dict) -> InlineKeyboardMarkup:
    """Build direct Gmail deep-link buttons for Needs Action emails + Open Gmail Inbox."""
    keyboard = []
    needs_action = digest.get("groups", {}).get("needs_action", [])
    for item in needs_action[:6]:
        fallback = item.get("gmail_url")
        if not fallback:
            continue
        url = _make_gmail_button_url(
            thread_id=item.get("thread_id"),
            rfc822_id=item.get("rfc822_id"),
            fallback_url=fallback,
        )
        label = f"📧 {item['sender']}: {item['summary']}"
        if len(label) > 48:
            label = label[:45] + "..."
        keyboard.append([InlineKeyboardButton(label, url=url)])

    inbox_url = _make_gmail_button_url(fallback_url="https://mail.google.com/mail/u/0/#inbox")
    keyboard.append([InlineKeyboardButton("📬 Open Gmail App", url=inbox_url)])
    return InlineKeyboardMarkup(keyboard)


async def cmd_mailsummary(update: Update, context: ContextTypes.DEFAULT_TYPE):
    hours = _parse_summary_hours(context.args, default_hours=24)
    await update.message.reply_text(f"Summarizing your Gmail ({_format_hours_label(hours)})...")
    await send_email_summary(context.application, update.effective_chat.id, hours=hours, label=None, silent_if_empty=False)


# ── Gmail Q&A (/askmail) ──────────────────────────────────────────────────────

async def cmd_askmail(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text(
            "Usage: /askmail <your question>\n\n"
            "Examples:\n"
            "/askmail What is my Cathay booking reference?\n"
            "/askmail What did Joyful World say about registration fee?\n"
            "/askmail When is my next dentist appointment?"
        )
        return

    question = " ".join(context.args).strip()
    await update.message.reply_text(f"Searching your Gmail for: \"{question}\"...")

    try:
        result = search_and_answer_gmail(question, timezone=get_timezone())
    except Exception as e:
        logger.error("Gmail Q&A failed: %s", e)
        if "REAUTH_NEEDED" in str(e):
            await update.message.reply_text(
                "🚨 **Gmail Access Needs Re-Authorization**\n\n"
                "Please re-authenticate locally once and update `GOOGLE_TOKEN_B64` on Railway.",
                parse_mode="Markdown",
            )
        else:
            await update.message.reply_text(f"Couldn't search Gmail right now.\nError: {e}")
        return

    msg = f"🔎 Gmail Answer\n\n{result['answer']}"
    keyboard = []
    for src in result.get("sources", [])[:3]:
        sender_short = src["sender"].split("<")[0].strip().strip('"') or src["sender"]
        url = _make_gmail_button_url(
            thread_id=src.get("thread_id"),
            rfc822_id=src.get("rfc822_id"),
            fallback_url=src.get("gmail_url", "https://mail.google.com/mail/u/0/#inbox"),
        )
        label = f"📧 {sender_short}: {src['subject']}"
        if len(label) > 48:
            label = label[:45] + "..."
        keyboard.append([InlineKeyboardButton(label, url=url)])

    if keyboard:
        await update.message.reply_text(msg, reply_markup=InlineKeyboardMarkup(keyboard))
    else:
        await update.message.reply_text(msg)


async def send_email_summary(
    app,
    chat_id: int,
    hours: int = 24,
    label: str | None = None,
    silent_if_empty: bool = False,
):
    try:
        digest = build_email_digest(hours=hours, timezone=get_timezone())
    except Exception as e:
        logger.error("Gmail summary failed: %s", e)
        if "REAUTH_NEEDED" in str(e):
            await app.bot.send_message(
                chat_id,
                "🚨 **Gmail Access Needs One-Time Authorization**\n\n"
                "Please re-authenticate locally once to approve `gmail.readonly` and update `GOOGLE_TOKEN_B64` on Railway.",
                parse_mode="Markdown",
            )
        elif not silent_if_empty:
            await app.bot.send_message(chat_id, f"Couldn't fetch your Gmail summary right now.\nError: {e}")
        return

    if silent_if_empty and digest["total_fetched"] == 0:
        return

    msg = _format_email_digest_message(digest, label=label)
    markup = _build_email_digest_markup(digest)
    await app.bot.send_message(chat_id, msg, reply_markup=markup)

    for prop in digest.get("event_proposals", []):
        t_str = _format_time_slot(prop.get("start_time"), prop.get("end_time"))
        loc   = f"\n📍 {prop['location']}" if prop.get("location") else ""
        warn  = f"\n⚠️ Overlaps with: {', '.join(prop['conflicts'])}" if prop.get("conflicts") else ""
        card  = (
            f"📅 Upcoming Event Found in Your Emails\n\n"
            f"Title: {prop['title']}\n"
            f"When: {prop['date']} ({t_str}){loc}\n"
            f"From: {prop['sender']}\n"
            f"Subject: {prop['subject']}{warn}\n\n"
            f"Add this to your Google Calendar?"
        )
        markup = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Add to Calendar", callback_data=f"mail_add_{prop['proposal_id']}"),
                InlineKeyboardButton("❌ Ignore", callback_data=f"mail_ignore_{prop['proposal_id']}"),
            ]
        ])
        await app.bot.send_message(chat_id, card, reply_markup=markup)


# ── Explicit Routines (/routines, /addroutine, /removeroutine) ────────────────

VALID_ROUTINE_DAYS = {
    "daily", "weekday", "weekdays", "weekend", "weekends",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "mon", "tue", "wed", "thu", "fri", "sat", "sun",
}


async def cmd_routines(update: Update, context: ContextTypes.DEFAULT_TYPE):
    routines = db.list_routines()
    if not routines:
        await update.message.reply_text(
            f"No saved anchor routines yet, {NAME}.\n\n"
            "Add one with:\n"
            "/addroutine weekday 9am-11am - Deep work\n"
            "/addroutine monday 7pm - Gym\n"
            "/addroutine daily 8am - Morning review"
        )
        return

    lines = [f"Your saved weekly routines, {NAME}:\n"]
    for r in routines:
        t = _format_time_slot(r.get("start_time"), r.get("end_time"))
        lines.append(f"#{r['id']} • {r['day_of_week'].capitalize()} ({t}) — {r['title']}")
    lines.append("\nRemove with: /removeroutine <id>")
    await update.message.reply_text("\n".join(lines))


async def cmd_addroutine(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args or len(context.args) < 2:
        await update.message.reply_text(
            "Usage: /addroutine <day> [time] - <title>\n\n"
            "Examples:\n"
            "/addroutine weekday 9am-11am - Deep work\n"
            "/addroutine monday 7pm - Gym\n"
            "/addroutine daily 8:30am - Plan day\n\n"
            "Days: daily, weekday, weekend, monday..sunday"
        )
        return

    day_rule = context.args[0].lower()
    if day_rule not in VALID_ROUTINE_DAYS:
        await update.message.reply_text(
            f"Unrecognized day '{day_rule}'. Use: daily, weekday, weekend, or monday..sunday."
        )
        return

    rest = " ".join(context.args[1:])
    tz = pytz.timezone(get_timezone())
    base_date = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)

    start_hm, end_hm = None, None
    start_dt, end_dt, title = parse_time_range(rest, base_date, tz)
    if start_dt and end_dt:
        start_hm = start_dt.strftime("%H:%M")
        end_hm   = end_dt.strftime("%H:%M")
    else:
        start_dt, title = parse_single_time(rest, base_date, tz)
        if start_dt:
            start_hm = start_dt.strftime("%H:%M")
            end_hm   = None

    title = title.strip(" -–—")
    if not title:
        await update.message.reply_text("Please include a routine title, e.g. `/addroutine weekday 9am-11am - Deep work`")
        return

    rid = db.add_routine(day_rule, title, start_hm, end_hm)
    t_str = _format_time_slot(start_hm, end_hm)
    await update.message.reply_text(
        f"✅ Routine #{rid} saved!\n"
        f"{day_rule.capitalize()} ({t_str}) — {title}\n\n"
        "It will automatically be included in your /planweek drafts."
    )


async def cmd_removeroutine(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Usage: /removeroutine <id>\nUse /routines to see IDs.")
        return
    rid = int(context.args[0])
    if db.remove_routine(rid):
        await update.message.reply_text(f"🗑️ Routine #{rid} removed.")
    else:
        await update.message.reply_text(f"Couldn't find routine #{rid}. Use /routines to check.")


# ── /dashboard (Telegram Mini App) ───────────────────────────────────────────
async def cmd_dashboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    base = _get_public_base_url()
    if not base:
        await update.message.reply_text(
            "The Weekly Dashboard Mini App needs a public HTTPS URL (`RAILWAY_PUBLIC_DOMAIN` or `PUBLIC_URL`). "
            "Deploy on Railway with a public domain to open it right inside Telegram!"
        )
        return
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Open Weekly Dashboard", web_app=WebAppInfo(url=f"{base}/app"))]
    ])
    await update.message.reply_text(
        f"Here is your weekly progress & habit dashboard, {NAME}:",
        reply_markup=markup,
    )


# ── Flask Web Server for Siri ───────────────────────────────────────────────
server = Flask(__name__)
from webapp import webapp_bp
server.register_blueprint(webapp_bp)

@server.route("/")
def health_check():
    return "Bot is running!"


@server.route("/open_gmail")
def open_gmail_redirect():
    """
    HTTPS redirect shim for Telegram inline buttons -> iOS Gmail app (googlegmail://),
    with automatic web fallback for desktop browsers.
    """
    msgid  = (request.args.get("msgid") or "").strip().strip("<>")
    thread = (request.args.get("thread") or "").strip()

    if msgid:
        ios_url = "googlegmail:///search?q=" + quote("rfc822msgid:" + msgid, safe="")
    else:
        ios_url = "googlegmail://"

    if thread:
        web_url = "https://mail.google.com/mail/u/0/#all/" + quote(thread, safe="")
    else:
        web_url = "https://mail.google.com/mail/u/0/#inbox"

    ios_js  = json.dumps(ios_url)
    web_js  = json.dumps(web_url)
    ios_esc = html_lib.escape(ios_url, quote=True)
    web_esc = html_lib.escape(web_url, quote=True)

    return f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Opening Gmail...</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, sans-serif; text-align: center; padding: 48px 20px; background: #f8f9fa; color: #202124; }}
    .btn {{ display: inline-block; margin: 12px 8px; padding: 14px 24px; border-radius: 10px; text-decoration: none; font-weight: 600; font-size: 16px; }}
    .primary {{ background: #1a73e8; color: #fff; }}
    .secondary {{ background: #e8eaed; color: #202124; }}
  </style>
</head>
<body>
  <h2>Opening Gmail...</h2>
  <p>If Gmail didn't open automatically, tap below:</p>
  <a class="btn primary" href="{ios_esc}">Open in Gmail App</a>
  <br>
  <a class="btn secondary" href="{web_esc}">Open in Browser</a>
  <script>
    var iosUrl = {ios_js};
    var webUrl = {web_js};
    var isMobile = /iPhone|iPad|iPod|Android/i.test(navigator.userAgent);
    if (isMobile) {{
      window.location.href = iosUrl;
    }} else {{
      window.location.replace(webUrl);
    }}
  </script>
</body>
</html>"""

@server.route("/siri_summary")
def siri_summary_endpoint():
    """Returns a professional summary of achieved vs pending tasks for Siri."""
    try:
        events = get_todays_tasks(get_timezone())
    except Exception as e:
        return f"I'm sorry Leon, I couldn't reach your calendar right now."

    if not events:
        return f"Hi {NAME}, you have a clear schedule today! Enjoy your time."

    completed_tasks = [e for e in events if "✅" in e.get("summary", "")]
    pending_tasks   = [e for e in events if "✅" not in e.get("summary", "") and "❌" not in e.get("summary", "")]
    missed_tasks    = [e for e in events if "❌" in e.get("summary", "")]
    
    total = len(events)
    done  = len(completed_tasks)
    
    summary = f"Hi {NAME}! You've already crushed {done} out of {total} tasks today. "
    
    if completed_tasks:
        achieved_titles = [e.get("summary", "Untitled").replace("✅ ", "").replace("🤖 ", "").strip() for e in completed_tasks]
        summary += "You have achieved: " + ", ".join(achieved_titles) + ". "

    if pending_tasks:
        summary += f"You still have {len(pending_tasks)} things to do: "
        pending_titles = [e.get("summary", "Untitled").replace("🤖 ", "").strip() for e in pending_tasks]
        summary += ", ".join(pending_titles) + ". "
    
    if missed_tasks:
        summary += f"You missed {len(missed_tasks)} tasks: "
        missed_titles = [e.get("summary", "Untitled").replace("❌ ", "").replace("🤖 ", "").strip() for e in missed_tasks]
        summary += ", ".join(missed_titles) + ". "
    
    if not pending_tasks and total > 0:
        summary += "Everything else is complete! Amazing work!"

    return summary

def run_flask():
    port = int(os.environ.get("PORT", 8080))
    server.run(host="0.0.0.0", port=port)


# ── Main ──────────────────────────────────────────────────────────────────────
BOT_COMMANDS = [
    BotCommand("dashboard",     "Open Weekly Progress & Habit Mini App"),
    BotCommand("plan",          "Add today's tasks to Google Calendar"),
    BotCommand("planweek",      "Predict & confirm next week's schedule"),
    BotCommand("review",        "Evening task check-in"),
    BotCommand("delete",        "Delete a calendar event"),
    BotCommand("mailsummary",   "Summarize recent Gmail (e.g. /mailsummary 3d)"),
    BotCommand("askmail",       "Ask a question across your Gmail"),
    BotCommand("checkmail",     "Scan Gmail for calendar events now"),
    BotCommand("routines",      "View saved weekly routines"),
    BotCommand("addroutine",    "Add a recurring routine anchor"),
    BotCommand("removeroutine", "Remove a saved routine by ID"),
    BotCommand("habits",        "View habits, targets & streaks"),
    BotCommand("habitplan",     "Check weekly habit targets & schedule slots"),
    BotCommand("habitcheck",    "Log today's habits"),
    BotCommand("addhabit",      "Add a habit rule (e.g. Gym - 4 times a week)"),
    BotCommand("setreward",     "Set a monthly reward for a habit"),
    BotCommand("removehabit",   "Remove a habit"),
    BotCommand("weeklyhabits",  "Weekly habit summary"),
    BotCommand("monthlyhabits", "Monthly habit progress & rewards"),
    BotCommand("timezone",      "Show current timezone"),
    BotCommand("settimezone",   "Switch timezone (hk, japan, us, etc.)"),
    BotCommand("start",         "Show help & command list"),
]


async def _register_commands(app: Application):
    await app.bot.set_my_commands(BOT_COMMANDS)
    logger.info("Registered %d Telegram slash commands.", len(BOT_COMMANDS))


def main():
    app = Application.builder().token(TELEGRAM_TOKEN).post_init(_register_commands).build()

    app.add_handler(CommandHandler("start",         start))
    app.add_handler(CommandHandler("dashboard",     cmd_dashboard))
    app.add_handler(CommandHandler("plan",          plan))
    app.add_handler(CommandHandler("planweek",      cmd_planweek))
    app.add_handler(CommandHandler("checkmail",     cmd_checkmail))
    app.add_handler(CommandHandler("mailsummary",   cmd_mailsummary))
    app.add_handler(CommandHandler("askmail",       cmd_askmail))
    app.add_handler(CommandHandler("routines",      cmd_routines))
    app.add_handler(CommandHandler("addroutine",    cmd_addroutine))
    app.add_handler(CommandHandler("removeroutine", cmd_removeroutine))
    app.add_handler(CommandHandler("review",        review))
    app.add_handler(CommandHandler("delete",        cmd_delete))
    app.add_handler(CommandHandler("siri_delete",   cmd_siri_delete))
    app.add_handler(CommandHandler("siri_summary",  cmd_siri_summary))
    app.add_handler(CommandHandler("timezone",      cmd_timezone))
    app.add_handler(CommandHandler("settimezone",   cmd_settimezone))
    app.add_handler(CommandHandler("addhabit",      cmd_addhabit))
    app.add_handler(CommandHandler("setreward",     cmd_setreward))
    app.add_handler(CommandHandler("removehabit",   cmd_removehabit))
    app.add_handler(CommandHandler("habits",        cmd_habits))
    app.add_handler(CommandHandler("habitplan",     cmd_habitplan))
    app.add_handler(CommandHandler("habitcheck",    cmd_habitcheck))
    app.add_handler(CommandHandler("weeklyhabits",  cmd_weeklyhabits))
    app.add_handler(CommandHandler("monthlyhabits", cmd_monthlyhabits))
    app.add_handler(CallbackQueryHandler(button_callback))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, receive_voice))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, receive_tasks))

    setup_scheduler(app, YOUR_CHAT_ID, get_timezone())

    logger.info("Bot is running for " + NAME + " (" + TIMEZONE + ")...")
    
    # Start Flask in a background thread for Siri Voice API
    threading.Thread(target=run_flask, daemon=True).start()
    
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
