import hashlib
import hmac
import json
import os
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch
from urllib.parse import urlencode
import pytz

os.environ.setdefault("TELEGRAM_TOKEN", "123:test_secret_token")
os.environ.setdefault("YOUR_CHAT_ID", "999")

from tests._stubs import ensure_google_stubs
ensure_google_stubs()

import bot
import db
import habit_tracker as ht
import webapp


def _make_signed_init_data(bot_token: str, user_id: int) -> str:
    params = {
        "auth_date": "1733600000",
        "query_id":  "AAHdF6IQAAAAAN0XohDhrOrc",
        "user":      json.dumps({"id": user_id, "first_name": "Leon"}),
    }
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    params["hash"] = hmac.new(secret, dcs.encode("utf-8"), hashlib.sha256).hexdigest()
    return urlencode(params)


class TestWebApp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        db.set_db_path(self.tmp.name)
        ht._MIGRATED = True
        db.init_db()

    def tearDown(self):
        db.set_db_path(None)
        if os.path.exists(self.tmp.name):
            os.unlink(self.tmp.name)

    def test_verify_telegram_init_data(self):
        token = bot.TELEGRAM_TOKEN
        cid   = bot.YOUR_CHAT_ID

        valid = _make_signed_init_data(token, cid)
        ok, _ = webapp.verify_telegram_init_data(valid, token, cid)
        self.assertTrue(ok)

        # Wrong user ID rejected
        wrong_user = _make_signed_init_data(token, cid + 1)
        ok_u, _ = webapp.verify_telegram_init_data(wrong_user, token, cid)
        self.assertFalse(ok_u)

        # Tampered hash rejected
        ok_t, _ = webapp.verify_telegram_init_data(valid + "0", token, cid)
        self.assertFalse(ok_t)

    def test_compute_weekly_dashboard_data(self):
        ht.add_habit("Gym - 4 times a week")
        tz = pytz.timezone("Asia/Hong_Kong")
        # Wed 2026-12-09 (week: Mon Dec 7 -> Sun Dec 13)
        ref = tz.localize(datetime(2026, 12, 9, 10, 0))
        events = [
            {"id": "e1", "summary": "✅ Gym - Chest", "start": {"dateTime": "2026-12-07T19:00:00+08:00"}, "end": {"dateTime": "2026-12-07T20:00:00+08:00"}},
            {"id": "e2", "summary": "❌ Read book", "start": {"dateTime": "2026-12-08T21:00:00+08:00"}, "end": {"dateTime": "2026-12-08T21:30:00+08:00"}},
            {"id": "e3", "summary": "🤖 Unmarked Tue task", "start": {"dateTime": "2026-12-08T15:00:00+08:00"}, "end": {"dateTime": "2026-12-08T16:00:00+08:00"}},
            {"id": "e4", "summary": "🤖 Future Fri meeting", "start": {"dateTime": "2026-12-11T10:00:00+08:00"}, "end": {"dateTime": "2026-12-11T11:00:00+08:00"}},
        ]
        data = webapp.compute_weekly_dashboard_data(events, "Asia/Hong_Kong", week_offset=0, reference_dt=ref)
        self.assertEqual(data["summary"]["done"], 1)
        self.assertEqual(data["summary"]["missed"], 1)
        self.assertEqual(data["summary"]["unmarked"], 1)
        self.assertEqual(data["summary"]["upcoming"], 1)
        self.assertEqual(data["summary"]["completion_pct"], 50)
        self.assertEqual(len(data["unmarked_past"]), 1)
        self.assertEqual(len(data["habits"]), 1)
        self.assertEqual(data["habits"][0]["completed"], 1)

    @patch("webapp.get_events_in_range", return_value=[])
    def test_flask_routes_auth_and_render(self, mock_range):
        client = bot.server.test_client()

        # /app renders HTML dashboard
        r_html = client.get("/app")
        self.assertEqual(r_html.status_code, 200)
        self.assertIn(b"Weekly Habit Targets", r_html.data)

        # /api/weekly_stats without auth -> 401
        r_unauth = client.get("/api/weekly_stats")
        self.assertEqual(r_unauth.status_code, 401)

        # /api/weekly_stats with valid Telegram initData -> 200
        signed = _make_signed_init_data(bot.TELEGRAM_TOKEN, bot.YOUR_CHAT_ID)
        r_ok = client.get("/api/weekly_stats", headers={"X-Telegram-Init-Data": signed})
        self.assertEqual(r_ok.status_code, 200)
        self.assertIn("summary", r_ok.get_json())

        # POST + DELETE /api/habits round-trip
        r_add = client.post(
            "/api/habits",
            headers={"X-Telegram-Init-Data": signed},
            json={"rule": "Gym - 4 times a week"},
        )
        self.assertEqual(r_add.status_code, 200)
        r_del = client.delete(
            "/api/habits",
            headers={"X-Telegram-Init-Data": signed},
            json={"name": "Gym"},
        )
        self.assertEqual(r_del.status_code, 200)
        self.assertEqual(ht.list_habits(), [])

    def test_multiline_addhabit_splitting(self):
        raw = (
            "/addhabit Gym - 4 times a week\n"
            "/addhabit Read book 3 times a week\n"
            "/addhabit VoiceTube oral English practicing 30 mins 4 times a week"
        )
        lines = bot._split_habit_lines(raw)
        self.assertEqual(lines, [
            "Gym - 4 times a week",
            "Read book 3 times a week",
            "VoiceTube oral English practicing 30 mins 4 times a week",
        ])


if __name__ == "__main__":
    unittest.main()
