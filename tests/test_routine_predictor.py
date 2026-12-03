import os
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch
import pytz

from tests._stubs import ensure_google_stubs
ensure_google_stubs()

import db
import routine_predictor as rp


class TestRoutinePredictor(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        db.set_db_path(self.tmp.name)
        db.init_db()

    def tearDown(self):
        db.set_db_path(None)
        if os.path.exists(self.tmp.name):
            os.unlink(self.tmp.name)

    def test_get_target_week_dates_from_sunday(self):
        tz = pytz.timezone("Asia/Tokyo")
        # 2026-12-06 is a Sunday
        ref = tz.localize(datetime(2026, 12, 6, 20, 30))
        dates = rp.get_target_week_dates("Asia/Tokyo", ref)
        self.assertEqual(len(dates), 7)
        self.assertEqual(dates[0], {"day": "Monday", "date": "2026-12-07"})
        self.assertEqual(dates[-1], {"day": "Sunday", "date": "2026-12-13"})

    def test_mine_recurring_patterns_and_unfinished(self):
        # 3 Mondays with Deep work (2 completed, 1 missed) + 1 one-off event
        events = [
            {
                "summary": "✅ Deep work",
                "start": {"dateTime": "2026-11-16T09:00:00+09:00"},
                "end": {"dateTime": "2026-11-16T11:00:00+09:00"},
            },
            {
                "summary": "✅ Deep work",
                "start": {"dateTime": "2026-11-23T09:00:00+09:00"},
                "end": {"dateTime": "2026-11-23T11:00:00+09:00"},
            },
            {
                "summary": "❌ Deep work",
                "start": {"dateTime": "2026-11-30T09:00:00+09:00"},
                "end": {"dateTime": "2026-11-30T11:00:00+09:00"},
            },
            {
                "summary": "🤖 One-off dentist",
                "start": {"dateTime": "2026-11-25T15:00:00+09:00"},
                "end": {"dateTime": "2026-11-25T16:00:00+09:00"},
            },
        ]
        patterns = rp.mine_recurring_patterns(events, "Asia/Tokyo")
        self.assertEqual(len(patterns), 1)
        self.assertEqual(patterns[0]["day"], "Monday")
        self.assertEqual(patterns[0]["title"], "Deep work")
        self.assertEqual(patterns[0]["occurrences"], 3)
        self.assertEqual(patterns[0]["start_time"], "09:00")
        self.assertEqual(patterns[0]["completion_rate"], 67)

        tz = pytz.timezone("Asia/Tokyo")
        ref = tz.localize(datetime(2026, 12, 3, 20, 0))
        unfinished = rp.extract_unfinished_tasks(events, "Asia/Tokyo", days_back=7, reference_dt=ref)
        self.assertEqual(len(unfinished), 1)
        self.assertEqual(unfinished[0]["title"], "Deep work")

    def test_deterministic_fallback_deduplicates_existing(self):
        db.add_routine("monday", "Team standup", "10:00", "10:30")
        target_dates = [
            {"day": "Monday", "date": "2026-12-07"},
            {"day": "Tuesday", "date": "2026-12-08"},
        ]
        existing_next_week = [
            {"date": "2026-12-07", "day": "Monday", "title": "Team standup", "start_time": "10:00", "end_time": "10:30"}
        ]
        patterns = [
            {"day": "Tuesday", "title": "Gym", "start_time": "19:00", "end_time": "20:00", "occurrences": 4, "completion_rate": 100}
        ]
        result = rp._deterministic_fallback(patterns, existing_next_week, db.list_routines(), target_dates)
        # Monday standup already exists, so only Tuesday Gym should be proposed
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["title"], "Gym")
        self.assertEqual(result[0]["date"], "2026-12-08")

    @patch("routine_predictor.create_structured_event", return_value=("evt_1", "https://cal/1"))
    def test_commit_weekly_proposal_only_selected(self, mock_create):
        items = [
            {"date": "2026-12-07", "day": "Monday", "title": "Keep me", "start_time": "09:00", "end_time": "10:00", "reason": "Routine", "selected": True},
            {"date": "2026-12-07", "day": "Monday", "title": "Skip me", "start_time": "14:00", "end_time": "15:00", "reason": "Routine", "selected": False},
        ]
        pid = db.save_weekly_proposal("2026-12-07", items)
        created = rp.commit_weekly_proposal(pid, "Asia/Tokyo")
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0]["title"], "Keep me")
        mock_create.assert_called_once()


if __name__ == "__main__":
    unittest.main()
