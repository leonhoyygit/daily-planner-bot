import base64
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from tests._stubs import ensure_google_stubs
ensure_google_stubs()

import db
import email_scanner as es


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("utf-8")


class TestEmailScanner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        db.set_db_path(self.tmp.name)
        db.init_db()

    def tearDown(self):
        db.set_db_path(None)
        if os.path.exists(self.tmp.name):
            os.unlink(self.tmp.name)

    def test_prefilter(self):
        self.assertTrue(es.looks_like_event_email("Flight Confirmation CX504", "Departs 9:05am"))
        self.assertTrue(es.looks_like_event_email("Quick lunch", "Let's meet on Dec 10 at 12:30pm"))
        self.assertTrue(es.looks_like_event_email("Random subject", "No keywords", has_ics=True))
        self.assertFalse(es.looks_like_event_email("Weekly Digest", "Here are 5 articles you might like."))

    def test_extract_email_content_html_and_ics(self):
        payload = {
            "mimeType": "multipart/mixed",
            "parts": [
                {"mimeType": "text/html", "body": {"data": _b64("<p>Hello <b>Leon</b><br>Meeting at 3pm</p>")}},
                {"mimeType": "text/calendar", "filename": "invite.ics", "body": {"data": _b64("BEGIN:VCALENDAR")}},
            ],
        }
        text, has_ics = es.extract_email_content(payload)
        self.assertTrue(has_ics)
        self.assertIn("Meeting at 3pm", text)
        self.assertNotIn("<b>", text)

    @patch("email_scanner.ai_client.is_ai_configured", return_value=True)
    @patch("email_scanner.ai_client.extract_event_from_email")
    @patch("email_scanner.create_structured_event", return_value=("cal_evt_1", "https://cal/1"))
    @patch("email_scanner.has_similar_event", return_value=False)
    @patch("email_scanner.find_conflicts", return_value=[])
    @patch("email_scanner.get_gmail_service")
    def test_scan_routes_by_confidence(
        self, mock_gmail, mock_conflicts, mock_similar, mock_create, mock_extract, mock_ai_cfg
    ):
        # 3 emails: 1 newsletter (pre-filtered), 1 high-confidence flight, 1 medium-confidence dinner
        messages = [{"id": "m1"}, {"id": "m2"}, {"id": "m3"}]
        msg_payloads = {
            "m1": {
                "payload": {
                    "headers": [
                        {"name": "Subject", "value": "Weekly Newsletter"},
                        {"name": "From", "value": "news@example.com"},
                        {"name": "Date", "value": "Thu, 3 Dec 2026 08:00:00 +0800"},
                    ],
                    "mimeType": "text/plain",
                    "body": {"data": _b64("Read our top stories of the week.")},
                }
            },
            "m2": {
                "payload": {
                    "headers": [
                        {"name": "Subject", "value": "Flight Confirmation CX504"},
                        {"name": "From", "value": "bookings@cathay.com"},
                        {"name": "Date", "value": "Thu, 3 Dec 2026 08:05:00 +0800"},
                    ],
                    "mimeType": "text/plain",
                    "body": {"data": _b64("Your flight CX504 departs 2026-12-11 at 09:05.")},
                }
            },
            "m3": {
                "payload": {
                    "headers": [
                        {"name": "Subject", "value": "Dinner next Friday?"},
                        {"name": "From", "value": "alex@example.com"},
                        {"name": "Date", "value": "Thu, 3 Dec 2026 08:10:00 +0800"},
                    ],
                    "mimeType": "text/plain",
                    "body": {"data": _b64("Want to grab dinner on Dec 11 at 7:00pm?")},
                }
            },
        }

        svc = MagicMock()
        svc.users().messages().list().execute.return_value = {"messages": messages}
        svc.users().messages().get.side_effect = lambda userId, id, format: MagicMock(
            execute=MagicMock(return_value=msg_payloads[id])
        )
        mock_gmail.return_value = svc

        mock_extract.side_effect = [
            {
                "has_event": True,
                "confidence": 0.95,
                "title": "Flight CX504",
                "date": "2026-12-11",
                "start_time": "09:05",
                "end_time": "14:15",
                "location": "HKG",
                "notes": "Terminal 1",
            },
            {
                "has_event": True,
                "confidence": 0.70,
                "title": "Dinner with Alex",
                "date": "2026-12-11",
                "start_time": "19:00",
                "end_time": "20:30",
                "location": None,
                "notes": None,
            },
        ]

        report = es.scan_recent_emails("Asia/Hong_Kong")
        self.assertEqual(report["scanned"], 3)
        self.assertEqual(report["skipped_prefilter"], 1)
        self.assertEqual(len(report["auto_added"]), 1)
        self.assertEqual(report["auto_added"][0]["title"], "Flight CX504")
        self.assertEqual(len(report["needs_confirm"]), 1)
        self.assertEqual(report["needs_confirm"][0]["title"], "Dinner with Alex")

        # Gemini should have been called only twice (m1 skipped by pre-filter!)
        self.assertEqual(mock_extract.call_count, 2)
        mock_create.assert_called_once()

        # Re-running should skip all 3 since they are now marked processed
        report2 = es.scan_recent_emails("Asia/Hong_Kong")
        self.assertEqual(report2["scanned"], 0)


if __name__ == "__main__":
    unittest.main()
