import asyncio
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("TELEGRAM_TOKEN", "123:test")
os.environ.setdefault("YOUR_CHAT_ID", "999")

from tests._stubs import ensure_google_stubs
ensure_google_stubs()

import bot
import google_calendar as gc


class TestNLSchedule(unittest.TestCase):
    def test_nl_command_detection(self):
        # Conversational edits & queries -> True (routed to Gemini)
        self.assertTrue(bot._looks_like_nl_command("Move Playtime with Andrea to 8pm"))
        self.assertTrue(bot._looks_like_nl_command("Cancel tomorrow's dentist"))
        self.assertTrue(bot._looks_like_nl_command("What's on my schedule Friday?"))
        self.assertTrue(bot._looks_like_nl_command("Am I free tomorrow at 3pm"))
        self.assertTrue(bot._looks_like_nl_command("Check my email for Joyful World"))

        # Classic task lines -> False (stays on instant 0-token regex parser)
        self.assertFalse(bot._looks_like_nl_command("9am-11am - Deep work"))
        self.assertFalse(bot._looks_like_nl_command("Buy groceries"))
        self.assertFalse(bot._looks_like_nl_command("9am - Standup\n2pm - Review"))

    @patch("google_calendar.get_calendar_service")
    def test_reschedule_event_preserves_duration(self, mock_svc):
        svc = MagicMock()
        svc.events().get().execute.return_value = {
            "id": "ev_andrea",
            "summary": "🤖 Playtime with Andrea",
            "start": {"dateTime": "2026-12-08T19:00:00+08:00"},
            "end":   {"dateTime": "2026-12-08T21:00:00+08:00"},
        }
        svc.events().update.side_effect = lambda calendarId, eventId, body: MagicMock(
            execute=MagicMock(return_value=body)
        )
        mock_svc.return_value = svc

        updated = gc.reschedule_event(
            event_id="ev_andrea",
            new_date="2026-12-08",
            new_start_time="20:00",
            new_end_time=None,
            timezone="Asia/Hong_Kong",
        )
        self.assertEqual(updated["start_time"], "20:00")
        self.assertEqual(updated["end_time"], "22:00")  # preserved 2h duration!
        self.assertEqual(updated["title"], "Playtime with Andrea")

    @patch("bot.delete_event")
    @patch("bot.create_structured_event", return_value=("new_1", "https://cal/new1"))
    @patch("bot.reschedule_event", return_value={
        "event_id": "ev_andrea", "title": "Playtime with Andrea",
        "date": "2026-12-08", "start_time": "20:00", "end_time": "22:00",
    })
    @patch("bot.ai_client.parse_schedule_command")
    @patch("bot.ai_client.is_ai_configured", return_value=True)
    @patch("bot.get_upcoming_events_summary", return_value=[])
    def test_execute_voice_multi_action(
        self, mock_upcoming, mock_ai_cfg, mock_parse, mock_resched, mock_create, mock_delete
    ):
        mock_parse.return_value = {
            "transcript": "Move Playtime with Andrea to 8pm, add gym tomorrow 7pm, and cancel dentist",
            "actions": [
                {"type": "reschedule", "event_id": "ev_andrea", "date": "2026-12-08", "start_time": "20:00"},
                {"type": "add", "title": "Gym", "date": "2026-12-09", "start_time": "19:00", "end_time": "20:00"},
                {"type": "delete", "event_id": "ev_dentist", "title": "Dentist"},
            ],
            "reply": "All updated!",
        }

        update = MagicMock()
        update.message.reply_text = AsyncMock()

        asyncio.run(bot._execute_nl_command(update, audio_bytes=b"fake-ogg-bytes", audio_mime="audio/ogg"))

        mock_resched.assert_called_once()
        mock_create.assert_called_once()
        mock_delete.assert_called_once_with("ev_dentist")

        sent_text = update.message.reply_text.call_args[0][0]
        self.assertIn("🎙️ Heard:", sent_text)
        self.assertIn("🔄 Moved: Playtime with Andrea", sent_text)
        self.assertIn("➕ Added: Gym", sent_text)
        self.assertIn("🗑️ Cancelled: Dentist", sent_text)


if __name__ == "__main__":
    unittest.main()
