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

    def test_is_marketing_or_bulk_filters_scam_and_promo(self):
        # Promotions label -> blocked
        self.assertTrue(es.is_marketing_or_bulk({}, ["INBOX", "CATEGORY_PROMOTIONS"], "Hello"))
        # Bulk precedence -> blocked
        self.assertTrue(es.is_marketing_or_bulk({"precedence": "bulk"}, ["INBOX"], "Update"))
        # List-Unsubscribe + promo subject -> blocked
        self.assertTrue(es.is_marketing_or_bulk({"list-unsubscribe": "<mailto:u@x>"}, ["INBOX"], "50% off Flash Sale!"))
        # Obvious scam -> blocked even without headers
        self.assertTrue(es.is_marketing_or_bulk({}, ["INBOX"], "Urgent: Claim your prize now!"))
        self.assertTrue(es.is_marketing_or_bulk({}, ["INBOX"], "Please verify your bank password immediately"))
        # Legitimate receipt with List-Unsubscribe -> kept
        self.assertFalse(es.is_marketing_or_bulk({"list-unsubscribe": "<mailto:u@x>"}, ["INBOX"], "Your Uber receipt for Tuesday"))
        # Personal email -> kept
        self.assertFalse(es.is_marketing_or_bulk({}, ["INBOX"], "Contract review for Q4"))

    @patch("email_scanner.ai_client.is_ai_configured", return_value=True)
    @patch("email_scanner.ai_client.summarize_emails")
    @patch("email_scanner.fetch_emails_for_summary")
    def test_build_email_digest_grouped_and_fallback(self, mock_fetch, mock_summarize, mock_ai_cfg):
        mock_fetch.return_value = {
            "emails": [
                {"id": "msg_boss", "thread_id": "thr_boss", "sender": "Boss <boss@co.com>", "subject": "Approve budget", "date": "Thu", "body": "Please sign off by 5pm."},
                {"id": "msg_uber", "thread_id": "thr_uber", "sender": "Uber", "subject": "Trip receipt", "date": "Thu", "body": "Total HK$85"},
            ],
            "filtered": 3,
        }
        mock_summarize.return_value = {
            "needs_action": [{"message_id": "msg_boss", "sender": "Boss", "summary": "Approve budget by 5pm"}],
            "fyi": [],
            "receipts_notifications": [{"message_id": "msg_uber", "sender": "Uber", "summary": "Trip receipt HK$85"}],
            "dropped_spam_or_marketing": 1,
        }

        digest = es.build_email_digest(hours=12, timezone="Asia/Hong_Kong")
        self.assertTrue(digest["used_ai"])
        self.assertEqual(digest["filtered"], 4)  # 3 local + 1 AI-dropped
        self.assertEqual(len(digest["groups"]["needs_action"]), 1)
        self.assertEqual(
            digest["groups"]["needs_action"][0]["gmail_url"],
            "https://mail.google.com/mail/u/0/#all/thr_boss",
        )
        self.assertEqual(len(digest["groups"]["receipts_notifications"]), 1)

        # Fallback when Gemini raises an exception
        mock_summarize.side_effect = RuntimeError("quota exceeded")
        fallback = es.build_email_digest(hours=12, timezone="Asia/Hong_Kong")
        self.assertFalse(fallback["used_ai"])
        self.assertEqual(len(fallback["raw_emails"]), 2)
        self.assertEqual(fallback["filtered"], 3)

    @patch("email_scanner.find_conflicts", return_value=[])
    @patch("email_scanner.has_similar_event", return_value=False)
    @patch("email_scanner.ai_client.is_ai_configured", return_value=True)
    @patch("email_scanner.ai_client.summarize_emails")
    @patch("email_scanner.fetch_emails_for_summary")
    def test_build_email_digest_creates_upcoming_event_proposals(
        self, mock_fetch, mock_summarize, mock_ai_cfg, mock_similar, mock_conflicts
    ):
        mock_fetch.return_value = {
            "emails": [
                {"id": "ev_msg_1", "sender": "Dr. Chan", "subject": "Dentist", "date": "Fri", "body": "See you 2099-05-10 at 15:00"},
                {"id": "ev_msg_old", "sender": "Old", "subject": "Past", "date": "Fri", "body": "Met on 2020-01-01"},
            ],
            "filtered": 0,
        }
        mock_summarize.return_value = {
            "needs_action": [],
            "fyi": [{"sender": "Dr. Chan", "summary": "Dentist appointment on 2099-05-10 15:00"}],
            "receipts_notifications": [],
            "upcoming_events": [
                {
                    "message_id": "ev_msg_1",
                    "title": "Dentist Appointment",
                    "date": "2099-05-10",
                    "start_time": "15:00",
                    "end_time": "16:00",
                    "location": "Central",
                    "sender": "Dr. Chan",
                    "subject": "Dentist",
                },
                {
                    "message_id": "ev_msg_old",
                    "title": "Old Meeting",
                    "date": "2020-01-01",
                    "start_time": "10:00",
                    "end_time": "11:00",
                    "location": None,
                    "sender": "Old",
                    "subject": "Past",
                },
            ],
            "dropped_spam_or_marketing": 0,
        }

        digest = es.build_email_digest(hours=12, timezone="Asia/Hong_Kong")
        self.assertEqual(len(digest["event_proposals"]), 1)
        prop = digest["event_proposals"][0]
        self.assertEqual(prop["title"], "Dentist Appointment")
        self.assertEqual(prop["date"], "2099-05-10")
        self.assertIsNotNone(db.get_email_proposal(prop["proposal_id"]))

        # Re-running should not ask again for ev_msg_1 since it is now marked pending
        digest2 = es.build_email_digest(hours=12, timezone="Asia/Hong_Kong")
        self.assertEqual(len(digest2["event_proposals"]), 0)

        # An email previously marked 'filtered_out' by an earlier auto-scan MUST still ask in summary!
        db.mark_email_processed("ev_msg_fee", "filtered_out", subject="Registration Fee")
        mock_fetch.return_value = {
            "emails": [
                {"id": "ev_msg_fee", "thread_id": "thr_fee", "sender": "Joyful World", "subject": "Registration Fee", "date": "Tue", "body": "Pay $970 by 2099-12-12"},
            ],
            "filtered": 0,
        }
        mock_summarize.return_value = {
            "needs_action": [{"message_id": "ev_msg_fee", "sender": "Joyful World", "summary": "Pay $970 registration fee by 2099-12-12"}],
            "fyi": [],
            "receipts_notifications": [],
            "upcoming_events": [
                {
                    "message_id": "ev_msg_fee",
                    "title": "Pay $970 Joyful World registration fee",
                    "date": "2099-12-12",
                    "start_time": None,
                    "end_time": None,
                    "location": None,
                    "sender": "Joyful World",
                    "subject": "Registration Fee",
                }
            ],
            "dropped_spam_or_marketing": 0,
        }
        digest3 = es.build_email_digest(hours=12, timezone="Asia/Hong_Kong")
        self.assertEqual(len(digest3["event_proposals"]), 1)
        self.assertEqual(digest3["event_proposals"][0]["title"], "Pay $970 Joyful World registration fee")

    @patch("email_scanner.ai_client.is_ai_configured", return_value=True)
    @patch("email_scanner.ai_client.answer_email_question")
    @patch("email_scanner.get_gmail_service")
    def test_search_and_answer_gmail(self, mock_gmail, mock_answer, mock_ai_cfg):
        self.assertEqual(
            es.build_gmail_search_query("What is my Cathay booking reference?"),
            "Cathay booking reference",
        )

        svc = MagicMock()
        svc.users().messages().list().execute.return_value = {"messages": [{"id": "m_cx"}]}
        svc.users().messages().get.return_value.execute.return_value = {
            "id": "m_cx",
            "threadId": "thr_cx",
            "payload": {
                "headers": [
                    {"name": "Subject", "value": "Cathay Pacific eTicket"},
                    {"name": "From", "value": "Cathay Pacific <noreply@cathay.com>"},
                    {"name": "Date", "value": "Tue, 8 Dec 2026 10:00:00 +0800"},
                    {"name": "Message-ID", "value": "<cx123@cathay.com>"},
                ],
                "mimeType": "text/plain",
                "body": {"data": _b64("Booking reference: ABC123. Flight CX504.")},
            },
        }
        mock_gmail.return_value = svc
        mock_answer.return_value = {
            "answer": "Your Cathay Pacific booking reference is ABC123 (Flight CX504).",
            "source_message_ids": ["m_cx"],
        }

        res = es.search_and_answer_gmail("What is my Cathay booking reference?", "Asia/Hong_Kong")
        self.assertIn("ABC123", res["answer"])
        self.assertEqual(len(res["sources"]), 1)
        self.assertEqual(res["sources"][0]["rfc822_id"], "cx123@cathay.com")
        self.assertEqual(res["sources"][0]["thread_id"], "thr_cx")


if __name__ == "__main__":
    unittest.main()
