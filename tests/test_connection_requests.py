import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

from referral_sender.config import AppConfig
from referral_sender.database import Database
from referral_sender.senders.playwright_connector import (
    MAX_CONNECTION_NOTE_LENGTH,
    ConnectResult,
    ConnectionRequestRunner,
    DiscoveryRunner,
    _clean_scraped_name,
    _invite_label_matches_contact,
    format_connection_note,
    validate_discovery_url,
)
from referral_sender.web import create_server


class FakeConnector:
    def __init__(self, results):
        self._results = list(results)
        self.calls = []

    def start(self):
        pass

    def send_request(self, req, note=""):
        self.calls.append((req["profile_url"], note))
        return self._results.pop(0)

    def close(self):
        pass


class TestConnectionRequests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "conn.db")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_invite_label_verification(self):
        target = {"first_name": "Priya", "full_name": "Priya Sharma"}
        self.assertTrue(_invite_label_matches_contact("Invite Priya Sharma to connect", target))
        self.assertTrue(_invite_label_matches_contact("", target))
        self.assertFalse(_invite_label_matches_contact("Invite Rohan Verma to connect", target))

    def test_format_connection_note_respects_300_char_limit(self):
        req = {"first_name": "Priya", "company": "Acme"}
        note = format_connection_note(req, "Hi {first_name} at {company}! " + ("x" * 320))
        self.assertTrue(note.startswith("Hi Priya at Acme!"))
        self.assertEqual(len(note), MAX_CONNECTION_NOTE_LENGTH)

    def test_runner_enforces_daily_limit_and_persists_detected_name(self):
        self.db.upsert_connection_request({"profile_url": "https://www.linkedin.com/in/alice-example/"})
        self.db.upsert_connection_request({"profile_url": "https://www.linkedin.com/in/bob-example/"})

        cfg = AppConfig(
            connection_daily_limit=1,
            connection_send_note=True,
            connection_note_template="Hi, would love to connect!",
            min_delay_seconds=0,
            max_delay_seconds=0,
            db_path=str(self.db.db_path),
        )
        fake = FakeConnector([
            ConnectResult(status="sent", details="Sent", detected_name="Alice Walker"),
            ConnectResult(status="sent", details="Should not run"),
        ])
        summary = ConnectionRequestRunner(self.db, cfg, connector=fake, sleep_fn=lambda _: None).run()
        self.assertEqual(summary.sent, 1)
        self.assertIn("Daily connection request limit reached", summary.stopped_reason)
        self.assertEqual(self.db.count_connections_sent_today(), 1)

        items = self.db.list_connection_requests(status="sent")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["full_name"], "Alice Walker")
        self.assertEqual(items[0]["note"], "Hi, would love to connect!")

    def test_does_not_overwrite_sent_or_already_connected(self):
        _, rid = self.db.upsert_connection_request({"profile_url": "https://www.linkedin.com/in/alice-example/"})
        self.db.record_connection_outcome(rid, status="already_connected", details="1st degree")
        outcome, _ = self.db.upsert_connection_request({"profile_url": "https://www.linkedin.com/in/alice-example/"})
        self.assertEqual(outcome, "skipped_sent")

    def test_discovery_url_validation_and_name_cleaning(self):
        self.assertEqual(
            validate_discovery_url("https://www.linkedin.com/mynetwork/grow/"),
            "https://www.linkedin.com/mynetwork/grow/",
        )
        with self.assertRaises(ValueError):
            validate_discovery_url("https://example.com/search")

        self.assertEqual(_clean_scraped_name("View Priya Sharma's profile"), "Priya Sharma")
        self.assertEqual(_clean_scraped_name("Arjun Mehta • 2nd\nBackend Engineer"), "Arjun Mehta")
        self.assertEqual(_clean_scraped_name("Connect"), "")
        self.assertEqual(_clean_scraped_name("500+ connections"), "")

    def test_discovery_runner_skips_existing_contacts(self):
        self.db.upsert_contact({
            "profile_url": "https://www.linkedin.com/in/already-friend/",
            "first_name": "Already",
            "last_name": "Friend",
        })

        class FakeScraper:
            def start(self):
                pass

            def scrape_profiles(self, *args, **kwargs):
                return [
                    {
                        "profile_url": "https://www.linkedin.com/in/already-friend/",
                        "full_name": "Already Friend",
                        "first_name": "Already",
                        "last_name": "Friend",
                    },
                    {
                        "profile_url": "https://www.linkedin.com/in/new-lead/",
                        "full_name": "New Lead",
                        "first_name": "New",
                        "last_name": "Lead",
                    },
                ]

            def close(self):
                pass

        cfg = AppConfig(db_path=str(self.db.db_path))
        summary = DiscoveryRunner(self.db, cfg, connector=FakeScraper()).run(
            source_url="https://www.linkedin.com/mynetwork/grow/",
            send_after_scrape=False,
        )
        self.assertEqual(summary["discovered"], 2)
        self.assertEqual(summary["already_connected_local"], 1)
        self.assertEqual(summary["inserted"], 1)
        self.assertEqual(self.db.count_connection_requests(), 1)

    def test_separate_analytics_and_referral_sync(self):
        _, rid = self.db.upsert_connection_request({
            "profile_url": "https://www.linkedin.com/in/new-accept/",
            "first_name": "Neha",
            "last_name": "Kapoor",
            "company": "FinTechX",
        })
        self.db.record_connection_outcome(rid, status="sent", details="Invite sent")
        self.db.update_connection_request(rid, {"status": "accepted"})

        queued = self.db.queue_connection_for_referral(rid)
        self.assertEqual(queued["request"]["referral_status"], "queued")
        cid = queued["contact_id"]

        # Simulate sending the referral DM from the Outreach Queue
        self.db.record_send_outcome(cid, status="sent", mode="playwright", rendered_message="Hi Neha!")

        analytics = self.db.get_connection_analytics(daily_limit=15, days=7)
        self.assertEqual(analytics["total_invited"], 1)
        self.assertEqual(analytics["accepted"], 1)
        self.assertEqual(analytics["referral_sent"], 1)
        self.assertEqual(analytics["acceptance_rate"], 100.0)
        self.assertEqual(analytics["referral_rate"], 100.0)
        self.assertEqual(len(analytics["daily_series"]), 7)
        self.assertEqual(analytics["daily_series"][-1]["invites_sent"], 1)
        self.assertEqual(analytics["daily_series"][-1]["referrals_sent"], 1)


class TestConnectionRequestsAPI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = AppConfig(
            host="127.0.0.1",
            port=0,
            db_path=str(Path(self.tmp.name) / "web_conn.db"),
        )
        self.server, self.ctx = create_server(cfg, config_path=Path(self.tmp.name) / "config.json")
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.ctx.db.close()
        self.ctx.insights_db.close()
        self.tmp.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = Request(
            f"{self.base}{path}",
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_bulk_add_list_patch_and_export(self):
        status, res = self._req(
            "POST",
            "/api/connections",
            {
                "urls_text": (
                    "https://www.linkedin.com/in/target-one/\n"
                    "https://www.linkedin.com/in/target-two\n"
                    "https://not-linkedin.example/bad"
                ),
                "note": "Hi! Would love to connect.",
            },
        )
        self.assertEqual(status, 201)
        self.assertEqual(res["summary"]["inserted"], 2)
        self.assertEqual(res["summary"]["skipped_invalid"], 1)

        status, listed = self._req("GET", "/api/connections?page=1&page_size=10")
        self.assertEqual(status, 200)
        self.assertEqual(listed["total"], 2)

        rid = listed["requests"][0]["id"]
        status, patched = self._req("PATCH", f"/api/connections/{rid}", {"status": "sent"})
        self.assertEqual(status, 200)
        self.assertEqual(patched["request"]["status"], "sent")
        self.assertEqual(patched["stats"]["sent_today"], 1)

        with urlopen(f"{self.base}/api/connections/export", timeout=5) as resp:
            csv_text = resp.read().decode("utf-8-sig")
            self.assertIn("target-one", csv_text)
            self.assertIn("sent", csv_text)


if __name__ == "__main__":
    unittest.main()
