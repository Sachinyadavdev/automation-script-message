import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

from referral_sender.config import AppConfig
from referral_sender.web import create_server


class TestCentralizedDashboard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = AppConfig(
            host="127.0.0.1",
            port=0,
            db_path=str(Path(self.tmp.name) / "dash.db"),
            daily_limit=15,
            connection_daily_limit=10,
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

    def _get(self, path: str):
        req = Request(f"{self.base}{path}", method="GET")
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_dashboard_aggregates_all_modules_and_deduplicates(self):
        url_shared = "https://www.linkedin.com/in/shared-lead/"
        url_only_net = "https://www.linkedin.com/in/net-only/"

        # Outreach + sent + flagged
        _, cid = self.ctx.db.upsert_contact(
            {"profile_url": url_shared, "full_name": "Shared Lead", "company": "Acme Corp"}
        )
        self.ctx.db.record_send_outcome(cid, status="sent", mode="assisted", rendered_message="Hi!")
        self.ctx.db.set_flag_by_url(url_shared, True, "Priority")

        # Network duplicate of url_shared (flagged too -> must count ONCE!) + net-only contact with email
        self.ctx.insights_db.upsert_person(
            {
                "profile_url": url_shared,
                "relation_type": "connection",
                "full_name": "Shared Lead",
                "company": "Acme Corp",
                "email": "shared@acme.example",
                "contact_info_loaded": 1,
            }
        )
        self.ctx.insights_db.set_flag_by_url(url_shared, True, "Priority")
        self.ctx.insights_db.upsert_person(
            {
                "profile_url": url_only_net,
                "relation_type": "connection",
                "full_name": "Net Only",
                "company": "Acme Corp",
            }
        )
        self.ctx.insights_db.save_snapshot(
            {"full_name": "Me", "followers_count": 5000, "connections_count": 1200}
        )

        # Connection invite accepted & ready for referral
        _, rq_id = self.ctx.db.upsert_connection_request({"profile_url": "https://www.linkedin.com/in/new-acc/", "full_name": "New Acc"})
        self.ctx.db.record_connection_outcome(rq_id, status="accepted")

        # Template & resume stats
        tpl = self.ctx.db.save_template("Recruiter A", "Hi {first_name}", make_active=True, category="recruiter")
        self.ctx.db.update_template(tpl["id"], {"sent_count": 4, "success_count": 2})
        res = self.ctx.db.create_resume({"name": "Full Stack v3", "role_type": "Full Stack", "sent_count": 5, "success_count": 2})

        # Recruiter replied
        rec = self.ctx.db.create_recruiter(
            {"full_name": "Priya HR", "company": "Acme Corp", "template_id": tpl["id"], "resume_id": res["id"]}
        )
        self.ctx.db.record_recruiter_send(rec["id"], template_id=tpl["id"], resume_id=res["id"], rendered_message="Hi Priya")
        self.ctx.db.record_recruiter_success(rec["id"], new_status="replied")

        status, dash = self._get("/api/dashboard?days=14")
        self.assertEqual(status, 200)

        k = dash["kpis"]
        self.assertEqual(k["outreach_sent"], 1)
        self.assertEqual(k["connections_total"], 1200)
        self.assertEqual(k["followers_total"], 5000)
        self.assertEqual(k["unique_flagged"], 1)  # deduplicated across DBs!
        self.assertEqual(k["ready_for_referral"], 1)
        self.assertEqual(k["best_template"]["name"], "Recruiter A")
        self.assertEqual(k["best_resume"]["name"], "Full Stack v3")
        self.assertEqual(k["recruiter_response_rate"], 100.0)

        h = dash["sync_health"]
        self.assertEqual(h["in_both"], 1)
        self.assertEqual(h["only_in_network"], 1)
        self.assertEqual(h["only_in_outreach"], 0)

        self.assertEqual(len(dash["daily_series"]), 14)
        self.assertEqual(dash["daily_series"][-1]["referrals_sent"], 1)
        self.assertEqual(dash["daily_series"][-1]["recruiter_sent"], 1)

        self.assertEqual(dash["flag_breakdown"][0], {"reason": "Priority", "count": 1})
        self.assertEqual(dash["top_companies"][0]["company"], "Acme Corp")
        self.assertEqual(dash["top_companies"][0]["contacts"], 2)
        self.assertEqual(dash["top_companies"][0]["referrals_sent"], 1)
        self.assertTrue(any("accepted connection" in it["title"].lower() for it in dash["insights"]))


if __name__ == "__main__":
    unittest.main()
