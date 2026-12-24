import tempfile
import unittest
from pathlib import Path

from referral_sender.config import AppConfig
from referral_sender.database import Database
from referral_sender.runner import OutreachRunner
from referral_sender.senders.base import SendResult


class FakeSender:
    mode = "playwright"

    def __init__(self):
        self.sent_messages = []

    def start(self):
        pass

    def send(self, contact, message):
        self.sent_messages.append((contact["full_name"], message))
        return SendResult(status="sent", details="Fake sent")

    def close(self):
        pass


class TestDatabaseAndRunner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")
        self.db.save_template("Draft", "Hi {first_name}, referral at {company}?", make_active=True)

        self.db.upsert_contact({
            "profile_url": "https://www.linkedin.com/in/one/",
            "first_name": "One",
            "company": "Alpha",
        })
        self.db.upsert_contact({
            "profile_url": "https://www.linkedin.com/in/two/",
            "first_name": "Two",
            "company": "Beta",
        })
        self.db.upsert_contact({
            "profile_url": "https://www.linkedin.com/in/three/",
            "first_name": "Three",
            "company": "",  # missing company should be blocked!
        })

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_dry_run_flags_missing_fields_without_sending(self):
        cfg = AppConfig(mode="dry_run", db_path=str(self.db.db_path))
        summary = OutreachRunner(self.db, cfg).run()
        self.assertEqual(summary.previewed, 2)
        self.assertEqual(summary.failed, 1)
        self.assertEqual(self.db.get_stats()["sent"], 0)

    def test_daily_limit_and_delays_enforced(self):
        cfg = AppConfig(
            mode="playwright",
            daily_limit=1,
            min_delay_seconds=5,
            max_delay_seconds=5,
            db_path=str(self.db.db_path),
        )
        fake = FakeSender()
        summary = OutreachRunner(self.db, cfg, sender=fake, sleep_fn=lambda _: None).run()
        self.assertEqual(summary.sent, 1)
        self.assertIn("Daily limit reached", summary.stopped_reason)
        self.assertEqual(len(fake.sent_messages), 1)
        self.assertEqual(self.db.count_sent_today(), 1)


if __name__ == "__main__":
    unittest.main()
