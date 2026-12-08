import os
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch
import pytz

from tests._stubs import ensure_google_stubs
ensure_google_stubs()

import db
import google_calendar as gc
import habit_tracker as ht


class TestHabitTracker(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        db.set_db_path(self.tmp.name)
        ht._MIGRATED = True  # skip legacy habits.json migration in tests
        db.init_db()

    def tearDown(self):
        db.set_db_path(None)
        if os.path.exists(self.tmp.name):
            os.unlink(self.tmp.name)

    def test_parse_habit_rules(self):
        r1 = ht.parse_habit_rule("Gym - 4 times a week")
        self.assertEqual(r1["name"], "Gym")
        self.assertEqual(r1["weekly_target"], 4)
        self.assertEqual(r1["duration_mins"], 60)

        r2 = ht.parse_habit_rule("Read book 3 times a week")
        self.assertEqual(r2["name"], "Read book")
        self.assertEqual(r2["weekly_target"], 3)

        r3 = ht.parse_habit_rule("VoiceTube oral English practicing 30 mins 4 times a week")
        self.assertEqual(r3["weekly_target"], 4)
        self.assertEqual(r3["duration_mins"], 30)
        self.assertIn("voicetube", r3["keywords"])

        r4 = ht.parse_habit_rule("Gym | 4x/week | 45m | evening")
        self.assertEqual(r4["name"], "Gym")
        self.assertEqual(r4["weekly_target"], 4)
        self.assertEqual(r4["duration_mins"], 45)
        self.assertEqual(r4["preferred_window"], "evening")

    def test_keyword_matching(self):
        gym = ht.add_habit("Gym - 4 times a week")
        vt  = ht.add_habit("VoiceTube oral English practicing 30 mins 4 times a week")

        self.assertTrue(ht.event_matches_habit("🤖 Gym - Chest Muscle", gym))
        self.assertTrue(ht.event_matches_habit("✅ Morning gym leg day", gym))
        self.assertFalse(ht.event_matches_habit("🤖 Team standup", gym))

        self.assertTrue(ht.event_matches_habit("🤖 VoiceTube 30m", vt))
        self.assertTrue(ht.event_matches_habit("✅ Oral English practice", vt))
        self.assertFalse(ht.event_matches_habit("🤖 Dentist appointment", vt))

    def test_strict_completion_and_unmarked_past_event_flagging(self):
        ht.add_habit("Gym - 4 times a week")
        ht.add_habit("Read book 3 times a week")

        tz = pytz.timezone("Asia/Hong_Kong")
        # Thursday 2026-12-03 08:30 (Mon=Nov 30, Tue=Dec 1, Wed=Dec 2, Thu=Dec 3, Fri=Dec 4, Sat=Dec 5, Sun=Dec 6)
        ref = tz.localize(datetime(2026, 12, 3, 8, 30))

        week_events = [
            # Mon: Gym completed (✅) -> counts!
            {
                "id": "e1",
                "summary": "✅ Gym - Chest Muscle",
                "start": {"dateTime": "2026-11-30T19:00:00+08:00"},
                "end": {"dateTime": "2026-11-30T20:00:00+08:00"},
            },
            # Wed (yesterday): Gym STILL unmarked (🤖) -> must NOT count as completed; MUST be flagged!
            {
                "id": "e2",
                "summary": "🤖 Gym - Back & Biceps",
                "start": {"dateTime": "2026-12-02T19:00:00+08:00"},
                "end": {"dateTime": "2026-12-02T20:00:00+08:00"},
            },
            # Sat (future): Gym scheduled (🤖) -> counts as scheduled_upcoming (1)
            {
                "id": "e3",
                "summary": "🤖 Gym - Legs",
                "start": {"dateTime": "2026-12-05T10:00:00+08:00"},
                "end": {"dateTime": "2026-12-05T11:00:00+08:00"},
            },
            # Tue: Read book missed (❌) -> does not count and is NOT flagged as unmarked
            {
                "id": "e4",
                "summary": "❌ Read book",
                "start": {"dateTime": "2026-12-01T21:00:00+08:00"},
                "end": {"dateTime": "2026-12-01T21:30:00+08:00"},
            },
        ]

        report = ht.evaluate_weekly_habit_targets(week_events, "Asia/Hong_Kong", reference_dt=ref)
        by_name = {h["name"]: h for h in report["habits"]}

        gym_status = by_name["Gym"]
        self.assertEqual(gym_status["completed"], 1)         # Only Mon ✅
        self.assertEqual(gym_status["scheduled"], 1)         # Sat 🤖
        self.assertEqual(gym_status["remaining_needed"], 2)  # 4 - 1 - 1 = 2
        self.assertEqual(len(gym_status["unconfirmed_past"]), 1)
        self.assertEqual(gym_status["unconfirmed_past"][0]["event_id"], "e2")

        # Only e2 (yesterday's unmarked Gym) should be in unconfirmed_past
        self.assertEqual(len(report["unconfirmed_past"]), 1)
        self.assertEqual(report["unconfirmed_past"][0]["clean_title"], "Gym - Back & Biceps")

        # Both Gym and Read book need scheduling today
        names_needed = {h["name"] for h in report["needs_scheduling_today"]}
        self.assertEqual(names_needed, {"Gym", "Read book"})

    def test_find_free_slots_respects_busy_events_and_window(self):
        # Future date so "now" cutoff doesn't clip morning slots
        existing = [
            {"start": {"dateTime": "2099-05-10T09:00:00+08:00"}, "end": {"dateTime": "2099-05-10T12:00:00+08:00"}},
            {"start": {"dateTime": "2099-05-10T18:00:00+08:00"}, "end": {"dateTime": "2099-05-10T19:00:00+08:00"}},
        ]
        slots = gc.find_free_slots(
            date_str="2099-05-10",
            duration_mins=60,
            timezone="Asia/Hong_Kong",
            preferred_window="evening",
            existing_events=existing,
        )
        self.assertTrue(len(slots) > 0)
        # Evening 18:00-19:00 is busy, so first evening slot should be 19:00-20:00
        self.assertEqual(slots[0], ("19:00", "20:00"))

    @patch("habit_tracker.create_structured_event", return_value=("evt_hab_1", "https://cal/hab1"))
    def test_schedule_habit_suggestion_item(self, mock_create):
        sid = db.save_habit_suggestion("2026-12-04", [
            {
                "habit_name": "Gym",
                "date": "2026-12-04",
                "start_time": "19:00",
                "end_time": "20:00",
                "duration_mins": 60,
                "remaining_needed": 2,
                "urgent": False,
                "added": False,
            }
        ])
        res = ht.schedule_habit_suggestion_item(sid, 0, "Asia/Hong_Kong")
        self.assertTrue(res["added"])
        self.assertEqual(res["event_id"], "evt_hab_1")
        mock_create.assert_called_once()
        self.assertEqual(db.get_habit_suggestion(sid)["status"], "completed")

    @patch("google_calendar.create_structured_event", return_value=("evt_roll_1", "https://cal/r1"))
    @patch("google_calendar.get_events_in_range", return_value=[])
    def test_rollover_events_to_tomorrow(self, mock_range, mock_create):
        unfinished = [
            {
                "id": "old1",
                "summary": "❌ Review Q4 report",
                "start": {"dateTime": "2026-12-08T14:00:00+08:00"},
                "end": {"dateTime": "2026-12-08T15:30:00+08:00"},
            },
            {
                "id": "old2",
                "summary": "🤖 Buy milk",
                "start": {"date": "2026-12-08"},
                "end": {"date": "2026-12-09"},
            },
        ]
        moved = gc.rollover_events_to_tomorrow(unfinished, "Asia/Hong_Kong")
        self.assertEqual(len(moved), 2)
        self.assertEqual(moved[0]["title"], "Review Q4 report")
        self.assertIsNotNone(moved[0]["start_time"])
        self.assertEqual(moved[1]["title"], "Buy milk")
        self.assertIsNone(moved[1]["start_time"])
        self.assertEqual(mock_create.call_count, 2)

    def test_get_weekly_streak_counts_consecutive_target_weeks(self):
        gym = ht.add_habit("Gym - 3 times a week")
        tz = pytz.timezone("Asia/Hong_Kong")
        # Wed Dec 9 2026 (Current week: Mon Dec 7 - Sun Dec 13)
        # Last week: Mon Nov 30 - Sun Dec 6 (3 ✅ sessions -> HIT)
        # 2 weeks ago: Mon Nov 23 - Sun Nov 29 (3 ✅ sessions -> HIT)
        # Current week: only 1 ✅ session so far (mid-week -> streak stays 2w!)
        ref = tz.localize(datetime(2026, 12, 9, 10, 0))
        history = [
            {"summary": "✅ Gym Chest", "start": {"dateTime": "2026-11-23T19:00:00+08:00"}},
            {"summary": "✅ Gym Back",  "start": {"dateTime": "2026-11-25T19:00:00+08:00"}},
            {"summary": "✅ Gym Legs",  "start": {"dateTime": "2026-11-27T19:00:00+08:00"}},
            {"summary": "✅ Gym Chest", "start": {"dateTime": "2026-11-30T19:00:00+08:00"}},
            {"summary": "✅ Gym Back",  "start": {"dateTime": "2026-12-02T19:00:00+08:00"}},
            {"summary": "✅ Gym Legs",  "start": {"dateTime": "2026-12-05T19:00:00+08:00"}},
            {"summary": "✅ Gym Chest", "start": {"dateTime": "2026-12-07T19:00:00+08:00"}},
        ]
        ws = ht.get_weekly_streak(gym, history_events=history, timezone="Asia/Hong_Kong", reference_dt=ref)
        self.assertEqual(ws["current_weeks"], 2)
        self.assertEqual(ws["best_weeks"], 2)
        self.assertEqual(ws["emoji"], "🔥")


if __name__ == "__main__":
    unittest.main()
