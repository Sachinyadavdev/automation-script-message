import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

from referral_sender.config import AppConfig
from referral_sender.database import Database
from referral_sender.network_insights import NetworkInsightsDB
from referral_sender.sync_service import sync_databases, sync_single_profile
from referral_sender.templating import resolve_message_for_contact
from referral_sender.web import create_server


def _contact_by_url(db: Database, url: str) -> dict | None:
    row = db._conn.execute("SELECT * FROM contacts WHERE profile_url = ?", (url,)).fetchone()
    return dict(row) if row else None


class TestForwardMigration(unittest.TestCase):
    def test_legacy_tables_migrate_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            ref_path = Path(tmp) / "legacy_ref.db"
            net_path = Path(tmp) / "legacy_net.db"

            # Create legacy referrals schema without flag/follow columns
            conn = sqlite3.connect(ref_path)
            conn.executescript(
                """
                CREATE TABLE contacts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile_url TEXT NOT NULL UNIQUE,
                    first_name TEXT NOT NULL DEFAULT '',
                    last_name TEXT NOT NULL DEFAULT '',
                    full_name TEXT NOT NULL DEFAULT '',
                    company TEXT NOT NULL DEFAULT '',
                    position TEXT NOT NULL DEFAULT '',
                    target_role TEXT NOT NULL DEFAULT '',
                    job_link TEXT NOT NULL DEFAULT '',
                    email TEXT NOT NULL DEFAULT '',
                    connected_on TEXT NOT NULL DEFAULT '',
                    custom_note TEXT NOT NULL DEFAULT '',
                    custom_message TEXT NOT NULL DEFAULT '',
                    extra_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'pending',
                    message_source TEXT NOT NULL DEFAULT 'template',
                    rendered_message TEXT NOT NULL DEFAULT '',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    sent_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE connection_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile_url TEXT NOT NULL UNIQUE,
                    first_name TEXT NOT NULL DEFAULT '',
                    last_name TEXT NOT NULL DEFAULT '',
                    full_name TEXT NOT NULL DEFAULT '',
                    company TEXT NOT NULL DEFAULT '',
                    position TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '',
                    source_url TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    sent_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                INSERT INTO contacts (profile_url, first_name, full_name, status, created_at, updated_at)
                VALUES ('https://www.linkedin.com/in/legacy-one/', 'Legacy', 'Legacy One', 'sent', '2026-01-01', '2026-01-01');
                INSERT INTO connection_requests (profile_url, first_name, full_name, status, created_at, updated_at)
                VALUES ('https://www.linkedin.com/in/legacy-req/', 'Req', 'Legacy Req', 'sent', '2026-01-01', '2026-01-01');
                """
            )
            conn.commit()
            conn.close()

            # Create legacy network_people schema without flag/follow columns
            nconn = sqlite3.connect(net_path)
            nconn.executescript(
                """
                CREATE TABLE network_people (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile_url TEXT NOT NULL,
                    relation_type TEXT NOT NULL DEFAULT 'connection',
                    full_name TEXT NOT NULL DEFAULT '',
                    first_name TEXT NOT NULL DEFAULT '',
                    last_name TEXT NOT NULL DEFAULT '',
                    designation TEXT NOT NULL DEFAULT '',
                    company TEXT NOT NULL DEFAULT '',
                    location TEXT NOT NULL DEFAULT '',
                    connected_on TEXT NOT NULL DEFAULT '',
                    email TEXT NOT NULL DEFAULT '',
                    phone TEXT NOT NULL DEFAULT '',
                    website TEXT NOT NULL DEFAULT '',
                    address TEXT NOT NULL DEFAULT '',
                    birthday TEXT NOT NULL DEFAULT '',
                    twitter TEXT NOT NULL DEFAULT '',
                    other_info_json TEXT NOT NULL DEFAULT '{}',
                    contact_info_loaded INTEGER NOT NULL DEFAULT 0,
                    contact_info_error TEXT NOT NULL DEFAULT '',
                    last_synced_at TEXT NOT NULL,
                    UNIQUE(profile_url, relation_type)
                );
                INSERT INTO network_people (profile_url, relation_type, full_name, email, last_synced_at)
                VALUES ('https://www.linkedin.com/in/legacy-one/', 'connection', 'Legacy One', 'legacy@example.com', '2026-01-01');
                """
            )
            nconn.commit()
            nconn.close()

            db = Database(ref_path)
            ndb = NetworkInsightsDB(net_path)
            try:
                ct = _contact_by_url(db, "https://www.linkedin.com/in/legacy-one/")
                assert ct is not None
                self.assertEqual(ct["status"], "sent")
                self.assertEqual(ct["is_flagged"], 0)
                self.assertEqual(ct["flag_reason"], "")
                self.assertEqual(ct["follow_status"], "none")
                self.assertIsNone(ct["followed_at"])

                rq = db.list_connection_requests()[0]
                self.assertEqual(rq["is_flagged"], 0)
                self.assertEqual(rq["follow_status"], "none")

                np = ndb.list_people()[0]
                self.assertEqual(np["email"], "legacy@example.com")
                self.assertEqual(np["is_flagged"], 0)
                self.assertEqual(np["follow_status"], "none")
            finally:
                db.close()
                ndb.close()


class TestSyncService(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "referrals.db")
        self.ndb = NetworkInsightsDB(Path(self.tmp.name) / "network_insights.db")

    def tearDown(self):
        self.db.close()
        self.ndb.close()
        self.tmp.cleanup()

    def test_bidirectional_sync_preserves_data_and_merges_extra_json(self):
        url_a = "https://www.linkedin.com/in/alice-dev/"
        url_b = "https://www.linkedin.com/in/bob-recruiter/"
        url_c = "https://www.linkedin.com/in/charlie-only-net/"

        # Alice is sent in outreach with a custom company we must NOT overwrite
        _, cid_a = self.db.upsert_contact(
            {
                "profile_url": url_a,
                "first_name": "Alice",
                "full_name": "Alice Dev",
                "company": "Alice Real Corp",
                "status": "sent",
            }
        )
        self.db.record_send_outcome(cid_a, status="sent", mode="assisted", rendered_message="Hi Alice!")

        # Alice in network has richer contact info, blank company, and is duplicated as follower with flag+follow
        self.ndb.upsert_person(
            {
                "profile_url": url_a,
                "relation_type": "connection",
                "full_name": "Alice Dev",
                "designation": "Staff Engineer",
                "company": "",
                "location": "Bengaluru, India",
                "email": "alice@example.com",
                "phone": "+91 9876543210",
                "website": "https://alice.dev",
            }
        )
        self.ndb.upsert_person(
            {
                "profile_url": url_a,
                "relation_type": "follower",
                "full_name": "Alice Dev",
                "twitter": "@alicedev",
            }
        )
        self.ndb.set_flag_by_url(url_a, True, "Priority")
        self.ndb.set_follow_by_url(url_a, "followed", "2026-12-24T10:00:00+00:00")

        # Bob is a sent connection request who is now a connection in network_people
        _, rid_b = self.db.upsert_connection_request(
            {"profile_url": url_b, "full_name": "", "status": "pending"}
        )
        self.db.record_connection_outcome(rid_b, status="sent", details="Invited")
        self.ndb.upsert_person(
            {
                "profile_url": url_b,
                "relation_type": "connection",
                "full_name": "Bob Recruiter",
                "designation": "Technical Recruiter",
                "company": "HireFast",
            }
        )

        # Charlie is only in network_people
        self.ndb.upsert_person(
            {
                "profile_url": url_c,
                "relation_type": "connection",
                "full_name": "Charlie New",
                "designation": "EM",
                "company": "NewCo",
                "location": "Pune, India",
            }
        )

        summary = sync_databases(
            self.db,
            self.ndb,
            include_new_to_outreach=False,
            include_outreach_to_network=True,
        )

        self.assertGreaterEqual(summary["outreach_updated"], 1)
        self.assertGreaterEqual(summary["network_updated"], 1)
        self.assertEqual(summary["accepted_detected"], 1)
        self.assertEqual(summary["outreach_added"], 0)

        alice_ct = self.db.get_contact(cid_a)
        assert alice_ct is not None
        self.assertEqual(alice_ct["status"], "sent")  # never overwritten
        self.assertEqual(alice_ct["company"], "Alice Real Corp")  # never overwritten by blank
        self.assertEqual(alice_ct["position"], "Staff Engineer")
        self.assertEqual(alice_ct["email"], "alice@example.com")
        self.assertEqual(alice_ct["is_flagged"], 1)
        self.assertEqual(alice_ct["flag_reason"], "Priority")
        self.assertEqual(alice_ct["follow_status"], "followed")
        extra = json.loads(alice_ct["extra_json"])
        self.assertEqual(extra["location"], "Bengaluru, India")
        self.assertEqual(extra["phone"], "+91 9876543210")
        self.assertEqual(extra["website"], "https://alice.dev")
        self.assertEqual(extra["twitter"], "@alicedev")

        # Verify extra_json fields resolve as template placeholders
        rendered = resolve_message_for_contact(
            alice_ct, "Hi {first_name} in {location} ({phone})!", prefer_custom_message=False
        )
        self.assertEqual(rendered.text, "Hi Alice in Bengaluru, India (+91 9876543210)!")
        self.assertTrue(rendered.is_valid)

        # Verify outreach company propagated back to network_people
        alice_net = [p for p in self.ndb.list_people(relation="connection") if p["profile_url"] == url_a][0]
        self.assertEqual(alice_net["company"], "Alice Real Corp")

        # Verify Bob marked accepted and enriched
        bob_rq = self.db.get_connection_request(rid_b)
        assert bob_rq is not None
        self.assertEqual(bob_rq["status"], "accepted")
        self.assertEqual(bob_rq["full_name"], "Bob Recruiter")
        self.assertEqual(bob_rq["company"], "HireFast")

        # Charlie wasn't added since include_new_to_outreach=False
        self.assertIsNone(_contact_by_url(self.db, url_c))

        # Re-run with include_new_to_outreach=True -> both Bob (connection) and Charlie (connection) get added
        summary2 = sync_databases(self.db, self.ndb, include_new_to_outreach=True)
        self.assertEqual(summary2["outreach_added"], 2)
        charlie_ct = _contact_by_url(self.db, url_c)
        assert charlie_ct is not None
        self.assertEqual(json.loads(charlie_ct["extra_json"])["location"], "Pune, India")

    def test_sync_single_profile_scopes_to_url(self):
        u1 = "https://www.linkedin.com/in/one-target/"
        u2 = "https://www.linkedin.com/in/two-other/"
        self.db.upsert_contact({"profile_url": u1, "full_name": "One"})
        self.db.upsert_contact({"profile_url": u2, "full_name": "Two"})
        self.ndb.upsert_person({"profile_url": u1, "email": "one@example.com", "location": "Delhi"})
        self.ndb.upsert_person({"profile_url": u2, "email": "two@example.com", "location": "Mumbai"})

        sync_single_profile(self.db, self.ndb, u1)
        c1 = _contact_by_url(self.db, u1)
        c2 = _contact_by_url(self.db, u2)
        assert c1 is not None and c2 is not None
        self.assertEqual(c1["email"], "one@example.com")
        self.assertEqual(c2["email"], "")


class TestSyncFlagFollowAPI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = AppConfig(
            host="127.0.0.1",
            port=0,
            db_path=str(Path(self.tmp.name) / "api.db"),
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

    def test_flag_filter_and_sync_endpoints(self):
        url_1 = "https://www.linkedin.com/in/flag-target/"
        url_2 = "https://www.linkedin.com/in/normal-person/"
        url_3 = "https://www.linkedin.com/in/accepted-from-net/"

        self.ctx.db.upsert_contact({"profile_url": url_1, "full_name": "Flag Target", "company": "Acme"})
        self.ctx.db.upsert_contact({"profile_url": url_2, "full_name": "Normal Person"})
        _, rid_1 = self.ctx.db.upsert_connection_request({"profile_url": url_1, "full_name": "Flag Target"})
        self.ctx.db.record_connection_outcome(rid_1, status="sent", details="Invited")
        # url_3 is ONLY in connection_requests (sent) and network_people (connection), not in contacts
        _, rid_3 = self.ctx.db.upsert_connection_request({"profile_url": url_3, "full_name": ""})
        self.ctx.db.record_connection_outcome(rid_3, status="sent", details="Invited")
        self.ctx.insights_db.upsert_person(
            {
                "profile_url": url_1,
                "relation_type": "connection",
                "full_name": "Flag Target",
                "email": "flag@acme.com",
                "location": "Hyderabad, India",
            }
        )
        self.ctx.insights_db.upsert_person(
            {"profile_url": url_2, "relation_type": "connection", "full_name": "Normal Person"}
        )
        self.ctx.insights_db.upsert_person(
            {
                "profile_url": url_3,
                "relation_type": "connection",
                "full_name": "Accepted Net",
                "company": "NetCo",
            }
        )

        # Flag url_1 -> synced across all three tables
        status, res = self._req(
            "POST",
            "/api/profile/flag",
            {"profile_url": url_1, "is_flagged": True, "flag_reason": "Hiring Manager"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(res["is_flagged"], 1)
        self.assertEqual(res["updated_records"], 3)

        # Filter flagged across all 3 endpoints
        _, c_flagged = self._req("GET", "/api/contacts?status=flagged")
        self.assertEqual(c_flagged["total"], 1)
        self.assertEqual(c_flagged["contacts"][0]["flag_reason"], "Hiring Manager")
        _, c_flagged_param = self._req("GET", "/api/contacts?flagged_only=1")
        self.assertEqual(c_flagged_param["total"], 1)

        _, rq_flagged = self._req("GET", "/api/connections?status=flagged")
        self.assertEqual(rq_flagged["total"], 1)
        self.assertEqual(rq_flagged["requests"][0]["profile_url"], url_1)

        _, ni_flagged = self._req("GET", "/api/insights/people?flagged_only=1")
        self.assertEqual(ni_flagged["total"], 1)
        self.assertEqual(ni_flagged["people"][0]["profile_url"], url_1)

        # Global sync updates contact email/location, detects url_1 & url_3 accepted, preserves flag
        _, sync_res = self._req("POST", "/api/sync", {"include_new_to_outreach": False})
        self.assertEqual(sync_res["summary"]["accepted_detected"], 2)
        rq1 = self.ctx.db.get_connection_request(rid_1)
        assert rq1 is not None
        self.assertEqual(rq1["status"], "accepted")
        rq3 = self.ctx.db.get_connection_request(rid_3)
        assert rq3 is not None
        self.assertEqual(rq3["status"], "accepted")
        self.assertEqual(rq3["full_name"], "Accepted Net")
        ct = _contact_by_url(self.ctx.db, url_1)
        assert ct is not None
        self.assertEqual(ct["email"], "flag@acme.com")
        self.assertEqual(json.loads(ct["extra_json"])["location"], "Hyderabad, India")

        # Simulate follow callback wired in web.py (takes url, status)
        assert self.ctx.insights._on_follow_updated is not None
        self.ctx.insights._on_follow_updated(url_1, "followed")
        _, rq_followed = self._req("GET", "/api/connections?status=followed")
        self.assertEqual(rq_followed["total"], 1)

        # Remove flag -> clears across all 3 tables
        _, unflag = self._req("POST", "/api/profile/flag", {"profile_url": url_1, "is_flagged": False})
        self.assertEqual(unflag["is_flagged"], 0)
        _, ni_flagged2 = self._req("GET", "/api/insights/people?flagged_only=1")
        self.assertEqual(ni_flagged2["total"], 0)

        # Verify on_profile_updated hook triggers single-profile sync
        self.ctx.insights_db.upsert_person({"profile_url": url_2, "phone": "+1 555-0100"})
        assert self.ctx.insights._on_profile_updated is not None
        self.ctx.insights._on_profile_updated(url_2)
        c2 = _contact_by_url(self.ctx.db, url_2)
        assert c2 is not None
        self.assertEqual(json.loads(c2["extra_json"])["phone"], "+1 555-0100")

    def test_custom_flags_crud_and_persistence(self):
        url_1 = "https://www.linkedin.com/in/custom-flag-person/"
        self.ctx.db.upsert_contact({"profile_url": url_1, "full_name": "Custom Flag Person"})
        self.ctx.insights_db.upsert_person({"profile_url": url_1, "full_name": "Custom Flag Person"})

        # Defaults returned, custom flags initially empty
        status, initial = self._req("GET", "/api/flags")
        self.assertEqual(status, 200)
        self.assertIn("Priority", initial["defaults"])
        self.assertEqual(initial["flags"], [])

        # Add a custom flag
        status, created = self._req("POST", "/api/flags", {"name": "  Referred   Lead  "})
        self.assertEqual(status, 200)
        self.assertEqual(created["status"], "created")
        self.assertEqual(created["flag"]["name"], "Referred Lead")
        fid = created["flag"]["id"]
        self.assertEqual(len(created["flags"]), 1)

        # Case-insensitive dedupe for custom and default flags
        _, dup_custom = self._req("POST", "/api/flags", {"name": "referred lead"})
        self.assertEqual(dup_custom["status"], "exists")
        self.assertEqual(len(dup_custom["flags"]), 1)
        _, dup_default = self._req("POST", "/api/flags", {"name": "priority"})
        self.assertEqual(dup_default["status"], "exists")

        # Apply the custom flag to a profile across both DBs
        self._req(
            "POST",
            "/api/profile/flag",
            {"profile_url": url_1, "is_flagged": True, "flag_reason": "Referred Lead"},
        )
        ct = _contact_by_url(self.ctx.db, url_1)
        assert ct is not None
        self.assertEqual(ct["flag_reason"], "Referred Lead")

        # Delete custom flag preset -> preset removed, profile keeps its flag_reason
        status, deleted = self._req("DELETE", f"/api/flags/{fid}")
        self.assertEqual(status, 200)
        self.assertTrue(deleted["deleted"])
        self.assertEqual(deleted["flags"], [])
        ct_after = _contact_by_url(self.ctx.db, url_1)
        assert ct_after is not None
        self.assertEqual(ct_after["flag_reason"], "Referred Lead")


if __name__ == "__main__":
    unittest.main()
