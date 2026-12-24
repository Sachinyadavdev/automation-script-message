import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

from referral_sender.config import AppConfig
from referral_sender.network_insights import (
    NetworkInsightsDB,
    _extract_company_from_designation,
    _extract_headline_from_lines,
    _extract_location_from_lines,
    _parse_person_card,
    _unwrap_linkedin_redirect,
    parse_contact_info_text,
    parse_human_count,
)
from referral_sender.web import create_server


class TestNetworkInsights(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = NetworkInsightsDB(Path(self.tmp.name) / "network_insights.db")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_parse_human_count(self):
        self.assertEqual(parse_human_count("5,168 Connections"), 5168)
        self.assertEqual(parse_human_count("12.4K followers"), 12400)
        self.assertEqual(parse_human_count("500+ connections"), 500)
        self.assertEqual(parse_human_count("1.5M followers"), 1500000)

    def test_parse_contact_info_text(self):
        sample = """Contact Info
Email
priya.sharma@example.com
Phone
+91 98765 43210
Website
https://priyasharma.dev
Birthday
12 May
Connected
01 Jan 2025
"""
        parsed = parse_contact_info_text(sample)
        self.assertEqual(parsed["email"], "priya.sharma@example.com")
        self.assertEqual(parsed["phone"], "+91 98765 43210")
        self.assertEqual(parsed["website"], "https://priyasharma.dev")
        self.assertEqual(parsed["birthday"], "12 May")
        self.assertEqual(parsed["connected_on"], "01 Jan 2025")

        # Post engagement counts across newlines MUST NOT be mistaken for a phone number
        bogus = parse_contact_info_text("Reactions\n901\n31\n30\ncomments")
        self.assertEqual(bogus["phone"], "")

    def test_parse_person_card_and_profile_lines(self):
        card = _parse_person_card(
            ["Status is online", "Status is reachable", "", "View Priya Sharma's profile"],
            "Status is online\nPriya Sharma\nSenior Software Engineer at Acme\nConnected December 24, 2026\nMessage",
        )
        self.assertEqual(card["full_name"], "Priya Sharma")
        self.assertEqual(card["designation"], "Senior Software Engineer at Acme")
        self.assertEqual(card["connected_on"], "December 24, 2026")

        top_lines = [
            "Sachin Yadav",
            "He/Him",
            "Full Stack Developer | React, Node, Python",
            "Bengaluru, Karnataka, India · Contact info",
            "5,254 followers",
            "500+ connections",
        ]
        self.assertEqual(
            _extract_headline_from_lines(top_lines, "Sachin Yadav"),
            "Full Stack Developer | React, Node, Python",
        )
        self.assertEqual(
            _extract_location_from_lines(top_lines),
            "Bengaluru, Karnataka, India",
        )
        self.assertEqual(_extract_company_from_designation("Founder at Elarix Technology"), "Elarix Technology")
        self.assertEqual(_extract_company_from_designation("Senior Manager @ Snapdeal | Product"), "Snapdeal")
        self.assertEqual(_extract_company_from_designation("Head - Demand Generation @Cloudconnect"), "Cloudconnect")
        self.assertEqual(
            _unwrap_linkedin_redirect("https://www.linkedin.com/redir/redirect?url=https%3A%2F%2Fexample.com"),
            "https://example.com",
        )

    def test_db_isolation_import_filter_and_export(self):
        csv_text = (
            "First Name,Last Name,URL,Email Address,Company,Position,Phone\n"
            "Priya,Sharma,https://www.linkedin.com/in/priya-ni/,priya@example.com,Acme,SWE,+91 99999 11111\n"
            "Arjun,Mehta,https://www.linkedin.com/in/arjun-ni/,,Beta,PM,\n"
        )
        res = self.db.import_bytes("Connections.csv", csv_text.encode("utf-8"), relation_type="connection")
        self.assertEqual(res["inserted"], 2)

        self.db.upsert_person({
            "profile_url": "https://www.linkedin.com/in/foll-one/",
            "relation_type": "follower",
            "full_name": "Riya Verma",
            "designation": "Designer",
        })

        stats = self.db.get_stats()
        self.assertEqual(stats["loaded_connections"], 2)
        self.assertEqual(stats["loaded_followers"], 1)
        self.assertEqual(stats["with_email"], 1)
        self.assertEqual(stats["with_phone"], 1)

        with_email = self.db.list_people(has_email=True)
        self.assertEqual(len(with_email), 1)
        self.assertEqual(with_email[0]["email"], "priya@example.com")

        exported = self.db.export_csv_bytes(relation="connection").decode("utf-8-sig")
        self.assertIn("priya@example.com", exported)
        self.assertNotIn("Riya Verma", exported)


class TestNetworkInsightsAPI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = AppConfig(
            host="127.0.0.1",
            port=0,
            db_path=str(Path(self.tmp.name) / "referrals.db"),
        )
        self.server, self.ctx = create_server(cfg, config_path=Path(self.tmp.name) / "config.json")
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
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

    def test_insights_api_isolated_from_referrals(self):
        status, imp = self._req(
            "POST",
            "/api/insights/import",
            {
                "filename": "connections.csv",
                "relation_type": "connection",
                "content_text": (
                    "Full Name,URL,Designation,Email,Phone\n"
                    "Neha Kapoor,https://www.linkedin.com/in/neha-k/,Staff Engineer,neha@example.com,+91 98111 22222\n"
                ),
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(imp["summary"]["inserted"], 1)

        # Referral outreach table MUST remain untouched (0 contacts)!
        self.assertEqual(self.ctx.db.get_stats()["total"], 0)

        status, people = self._req("GET", "/api/insights/people?has_email=1&has_phone=1")
        self.assertEqual(status, 200)
        self.assertEqual(people["total"], 1)
        pid = people["people"][0]["id"]

        with urlopen(f"{self.base}/api/insights/export?relation=all", timeout=5) as resp:
            csv_text = resp.read().decode("utf-8-sig")
            self.assertIn("neha@example.com", csv_text)

        status, deleted = self._req("DELETE", f"/api/insights/people/{pid}")
        self.assertEqual(status, 200)
        self.assertTrue(deleted["deleted"])


if __name__ == "__main__":
    unittest.main()
