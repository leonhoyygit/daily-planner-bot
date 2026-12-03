import os
import tempfile
import unittest

import db


class TestDB(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        db.set_db_path(self.tmp.name)
        db.init_db()

    def tearDown(self):
        db.set_db_path(None)
        if os.path.exists(self.tmp.name):
            os.unlink(self.tmp.name)

    def test_settings_roundtrip(self):
        self.assertIsNone(db.get_setting("timezone"))
        db.set_setting("timezone", "Asia/Hong_Kong")
        self.assertEqual(db.get_setting("timezone"), "Asia/Hong_Kong")
        db.set_setting("timezone", "Asia/Tokyo")
        self.assertEqual(db.get_setting("timezone"), "Asia/Tokyo")

    def test_routines_crud(self):
        rid = db.add_routine("weekday", "Deep work", "09:00", "11:00")
        routines = db.list_routines()
        self.assertEqual(len(routines), 1)
        self.assertEqual(routines[0]["id"], rid)
        self.assertEqual(routines[0]["title"], "Deep work")
        self.assertTrue(db.remove_routine(rid))
        self.assertEqual(db.list_routines(), [])

    def test_email_deduplication_and_proposals(self):
        self.assertFalse(db.is_email_processed("msg_123"))
        db.mark_email_processed("msg_123", "auto_added", calendar_event_id="evt_99", subject="Flight")
        self.assertTrue(db.is_email_processed("msg_123"))

        pid = db.save_email_proposal("msg_456", {"title": "Lunch", "date": "2026-12-10"})
        prop = db.get_email_proposal(pid)
        self.assertEqual(prop["status"], "pending")
        self.assertEqual(prop["event"]["title"], "Lunch")
        db.update_email_proposal_status(pid, "approved")
        self.assertEqual(db.get_email_proposal(pid)["status"], "approved")

    def test_weekly_proposal_persistence(self):
        items = [{"date": "2026-12-07", "day": "Monday", "title": "Standup", "selected": True}]
        pid = db.save_weekly_proposal("2026-12-07", items)
        prop = db.get_weekly_proposal(pid)
        self.assertEqual(prop["week_start"], "2026-12-07")
        self.assertEqual(len(prop["items"]), 1)

        items[0]["selected"] = False
        db.update_weekly_proposal_items(pid, items)
        self.assertFalse(db.get_weekly_proposal(pid)["items"][0]["selected"])

        db.update_weekly_proposal_status(pid, "approved")
        self.assertEqual(db.get_weekly_proposal(pid)["status"], "approved")


if __name__ == "__main__":
    unittest.main()
