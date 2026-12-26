import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

from referral_sender.config import AppConfig
from referral_sender.database import Database
from referral_sender.easy_apply import (
    EasyApplyStore,
    build_linkedin_jobs_search_url,
    normalize_linkedin_job_url,
    parse_custom_answers,
    resolve_question_answer,
    should_skip_job,
)
from referral_sender.web import create_server


class TestEasyApplyHelpers(unittest.TestCase):
    def test_url_normalization_and_search_builder(self):
        self.assertEqual(
            normalize_linkedin_job_url("https://www.linkedin.com/jobs/view/software-engineer-at-acme-4012345678/"),
            ("https://www.linkedin.com/jobs/view/4012345678/", "4012345678"),
        )
        self.assertEqual(
            normalize_linkedin_job_url("https://www.linkedin.com/jobs/search/?currentJobId=4098765432&keywords=python"),
            ("https://www.linkedin.com/jobs/view/4098765432/", "4098765432"),
        )
        self.assertEqual(
            normalize_linkedin_job_url("4011122233"),
            ("https://www.linkedin.com/jobs/view/4011122233/", "4011122233"),
        )
        with self.assertRaises(ValueError):
            normalize_linkedin_job_url("https://indeed.com/viewjob?jk=12345678")
        with self.assertRaises(ValueError):
            normalize_linkedin_job_url("https://www.linkedin.com/in/someone/")

        search_url = build_linkedin_jobs_search_url("Python Developer", "India", remote_only=True, date_posted="24h")
        self.assertIn("f_AL=true", search_url)
        self.assertIn("f_WT=2", search_url)
        self.assertIn("f_TPR=r86400", search_url)
        self.assertIn("keywords=Python+Developer", search_url)

    def test_question_resolution_and_filters(self):
        rules = parse_custom_answers("python = 4\nreact: 3\nrelocate = Yes")
        settings = {
            "phone": "+91 98765 43210",
            "email": "me@example.com",
            "city": "Bengaluru",
            "years_experience": "4",
            "current_ctc": "12 LPA",
            "expected_ctc": "18 LPA",
            "notice_period": "Immediate",
            "work_authorized": "Yes",
            "needs_sponsorship": "No",
            "custom_answers_json": json.dumps(rules),
            "blacklist_companies": "Spam Agency, BadCorp",
            "exclude_title_keywords": "intern, unpaid",
            "required_keywords": "engineer, developer",
        }
        # Custom rule beats generic years_experience
        self.assertEqual(resolve_question_answer("How many years of experience do you have with React?", settings), "3")
        self.assertEqual(resolve_question_answer("Years of Python experience", settings), "4")
        self.assertEqual(resolve_question_answer("Total years of work experience", settings), "4")
        self.assertEqual(resolve_question_answer("Mobile phone number", settings), "+91 98765 43210")
        self.assertEqual(resolve_question_answer("What is your expected CTC?", settings), "18 LPA")
        self.assertEqual(resolve_question_answer("Are you legally authorized to work in India?", settings), "Yes")
        self.assertEqual(resolve_question_answer("Will you now or in the future require visa sponsorship?", settings), "No")
        # Unknown screening question must NOT be guessed
        self.assertIsNone(resolve_question_answer("Describe your proudest leadership moment", settings))

        self.assertIn("Blacklisted", should_skip_job("Python Developer", "BadCorp Inc", settings))
        self.assertIn("Excluded", should_skip_job("Software Intern", "GoodCorp", settings))
        self.assertIn("missing required", should_skip_job("Product Manager", "GoodCorp", settings))
        self.assertEqual(should_skip_job("Full Stack Engineer", "GoodCorp", settings), "")

    def test_store_dedupe_preserves_applied_and_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "ea.db")
            try:
                store = EasyApplyStore(db)
                outcome, jid = store.upsert_job({"job_url": "https://www.linkedin.com/jobs/view/4012345678/", "title": "SWE"})
                self.assertEqual(outcome, "inserted")
                store.record_job_outcome(jid, status="applied", resume_name="AI Engineer")
                self.assertEqual(store.count_applied_today(), 1)

                # Re-scraping the same job must NOT reset applied status
                outcome2, _ = store.upsert_job({"job_url": "https://www.linkedin.com/jobs/view/4012345678/", "title": "SWE Updated"})
                self.assertEqual(outcome2, "skipped_applied")
                self.assertEqual(store.get_job(jid)["status"], "applied")

                # Reset retryable only affects failed/needs_input/skipped
                _, j2 = store.upsert_job({"job_url": "https://www.linkedin.com/jobs/view/4099999999/", "title": "Backend"})
                store.record_job_outcome(j2, status="needs_input", details="Missing answer")
                self.assertEqual(store.reset_statuses("all_retryable"), 1)
                self.assertEqual(store.get_job(j2)["status"], "discovered")
                self.assertEqual(store.get_job(jid)["status"], "applied")
            finally:
                db.close()


class TestEasyApplyAPI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = AppConfig(host="127.0.0.1", port=0, db_path=str(Path(self.tmp.name) / "ea_api.db"))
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
        req = Request(f"{self.base}{path}", data=data, method=method, headers={"Content-Type": "application/json"})
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_settings_add_list_patch_export_and_resume_cleanup(self):
        res = self.ctx.db.create_resume({"name": "Full Stack CV"})
        status, saved = self._req(
            "PUT",
            "/api/jobs/settings",
            {
                "keywords": "AI Engineer",
                "location": "Remote",
                "remote_only": True,
                "default_resume_id": res["id"],
                "custom_answers": "mcp = 1\npython = 4",
                "daily_limit": 20,
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(saved["settings"]["keywords"], "AI Engineer")
        self.assertEqual(len(saved["settings"]["custom_answers"]), 2)

        _, added = self._req(
            "POST",
            "/api/jobs/add",
            {
                "urls_text": "https://www.linkedin.com/jobs/view/4123456789/\nnot-a-job-url",
                "title": "AI Engineer",
                "company": "Acme AI",
            },
        )
        self.assertEqual(added["summary"]["inserted"], 1)
        self.assertEqual(added["summary"]["skipped_invalid"], 1)

        _, listing = self._req("GET", "/api/jobs?status=discovered")
        self.assertEqual(listing["total"], 1)
        jid = listing["jobs"][0]["id"]

        _, patched = self._req("PATCH", f"/api/jobs/{jid}", {"status": "applied", "resume_name": "Full Stack CV"})
        self.assertEqual(patched["job"]["status"], "applied")
        self.assertEqual(patched["stats"]["applied_today"], 1)

        with urlopen(f"{self.base}/api/jobs/export", timeout=5) as resp:
            csv_text = resp.read().decode("utf-8-sig")
            self.assertIn("Acme AI", csv_text)

        # Deleting the selected resume clears easy_apply_settings.default_resume_id
        self._req("DELETE", f"/api/resumes/{res['id']}")
        _, state = self._req("GET", "/api/jobs/state")
        self.assertIsNone(state["settings"]["default_resume_id"])

        _, deleted = self._req("DELETE", f"/api/jobs/{jid}")
        self.assertTrue(deleted["deleted"])


if __name__ == "__main__":
    unittest.main()
