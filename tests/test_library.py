import base64
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from referral_sender.config import AppConfig
from referral_sender.database import Database
from referral_sender.web import create_server


class TestTemplateMigration(unittest.TestCase):
    def test_legacy_templates_table_migrates(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE templates (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    body TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                INSERT INTO templates (name, body, is_active, created_at, updated_at)
                VALUES ('Original', 'Hi {first_name}', 1, '2026-01-01', '2026-01-01');
                """
            )
            conn.commit()
            conn.close()

            db = Database(db_path)
            try:
                tpl = db.get_active_template()
                assert tpl is not None
                self.assertEqual(tpl["name"], "Original")
                self.assertEqual(tpl["category"], "referral")
                self.assertEqual(tpl["sent_count"], 0)
                self.assertEqual(tpl["success_count"], 0)
                self.assertEqual(tpl["success_rate"], 0.0)
            finally:
                db.close()


class TestLibraryAPI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = AppConfig(
            host="127.0.0.1",
            port=0,
            db_path=str(Path(self.tmp.name) / "lib.db"),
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

    def test_templates_library_and_success_rates(self):
        # Seed active referral template
        _, active_res = self._req(
            "PUT",
            "/api/template",
            {"name": "Main Referral", "body": "Hi {first_name}, referral?", "category": "referral"},
        )
        self.assertEqual(active_res["template"]["is_active"], 1)

        # Save a recruiter template WITHOUT hijacking active queue template
        _, rec_tpl_res = self._req(
            "POST",
            "/api/templates",
            {
                "name": "Recruiter Cold Intro",
                "body": "Hi {first_name}, applying at {company}.",
                "category": "recruiter",
                "subject": "Role at {company}",
                "make_active": False,
            },
        )
        rec_tpl_id = rec_tpl_res["template"]["id"]
        self.assertEqual(rec_tpl_res["template"]["is_active"], 0)

        _, filtered = self._req("GET", "/api/templates?category=recruiter")
        self.assertEqual(len(filtered["templates"]), 1)
        self.assertEqual(filtered["active"]["name"], "Main Referral")

        # Mark 2 sent, 1 success -> 50.0%
        self._req("POST", f"/api/templates/{rec_tpl_id}/mark", {"outcome": "sent"})
        self._req("POST", f"/api/templates/{rec_tpl_id}/mark", {"outcome": "sent"})
        _, succ = self._req("POST", f"/api/templates/{rec_tpl_id}/mark", {"outcome": "success"})
        self.assertEqual(succ["template"]["sent_count"], 2)
        self.assertEqual(succ["template"]["success_count"], 1)
        self.assertEqual(succ["template"]["success_rate"], 50.0)

        # Edit stats manually
        _, patched = self._req("PATCH", f"/api/templates/{rec_tpl_id}", {"sent_count": 10, "success_count": 4})
        self.assertEqual(patched["template"]["success_rate"], 40.0)

        # Delete
        _, deleted = self._req("DELETE", f"/api/templates/{rec_tpl_id}")
        self.assertTrue(deleted["deleted"])

    def test_resumes_upload_validation_and_success_rates(self):
        # Reject unsupported extension
        with self.assertRaises(HTTPError) as ctx_err:
            self._req(
                "POST",
                "/api/resumes",
                {
                    "name": "Bad File",
                    "file_name": "malware.exe",
                    "content_b64": base64.b64encode(b"bad").decode("ascii"),
                },
            )
        self.assertEqual(ctx_err.exception.code, 400)
        ctx_err.exception.close()

        # Reject javascript: link
        with self.assertRaises(HTTPError) as ctx_err2:
            self._req(
                "POST",
                "/api/resumes",
                {"name": "Bad URL", "external_url": "javascript:alert(1)"},
            )
        self.assertEqual(ctx_err2.exception.code, 400)
        ctx_err2.exception.close()

        # Valid PDF upload
        pdf_bytes = b"%PDF-1.4 fake resume content"
        _, res = self._req(
            "POST",
            "/api/resumes",
            {
                "name": "Full Stack v3",
                "role_type": "Full Stack",
                "version": "v3",
                "file_name": "sachin_fullstack.pdf",
                "content_b64": base64.b64encode(pdf_bytes).decode("ascii"),
                "is_default": True,
            },
        )
        rid = res["resume"]["id"]
        stored_path = self.ctx.db.db_path.parent / "resumes" / res["resume"]["file_path"]
        self.assertTrue(stored_path.is_file())

        # Serve file safely
        with urlopen(f"{self.base}/api/resumes/{rid}/file", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.read(), pdf_bytes)

        # Track success rate
        self._req("POST", f"/api/resumes/{rid}/mark", {"outcome": "sent"})
        _, marked = self._req("POST", f"/api/resumes/{rid}/mark", {"outcome": "success"})
        self.assertEqual(marked["resume"]["success_rate"], 100.0)

        # Deleting resume cleans up file from disk
        self._req("DELETE", f"/api/resumes/{rid}")
        self.assertFalse(stored_path.exists())

    def test_recruiters_send_and_success_attribution_no_double_count(self):
        _, tpl_res = self._req(
            "POST",
            "/api/templates",
            {"name": "HR Pitch", "body": "Hi {first_name} at {company}", "category": "recruiter"},
        )
        tid = tpl_res["template"]["id"]
        _, resume_res = self._req("POST", "/api/resumes", {"name": "Backend v2", "role_type": "Backend"})
        res_id = resume_res["resume"]["id"]

        _, rec_res = self._req(
            "POST",
            "/api/recruiters",
            {
                "full_name": "Ananya Verma",
                "role_title": "Technical Recruiter",
                "company": "Acme Cloud",
                "email": "ananya@acme.example",
                "phone": "+91 90000 00000",
                "linkedin_url": "linkedin.com/in/ananya-verma",
                "location": "Bengaluru",
            },
        )
        rec_id = rec_res["recruiter"]["id"]
        self.assertEqual(rec_res["recruiter"]["linkedin_url"], "https://www.linkedin.com/in/ananya-verma/")

        # Send draft via Quick Send (skip clipboard in test)
        _, sent_res = self._req(
            "POST",
            f"/api/recruiters/{rec_id}/send",
            {
                "template_id": tid,
                "resume_id": res_id,
                "rendered_message": "Hi Ananya at Acme Cloud",
                "copy": False,
            },
        )
        self.assertEqual(sent_res["recruiter"]["status"], "contacted")
        self.assertEqual(sent_res["recruiter"]["template_id"], tid)
        self.assertEqual(sent_res["recruiter"]["resume_id"], res_id)
        t_after = next(t for t in sent_res["templates"] if t["id"] == tid)
        r_after = next(r for r in sent_res["resumes"] if r["id"] == res_id)
        self.assertEqual(t_after["sent_count"], 1)
        self.assertEqual(r_after["sent_count"], 1)

        # Mark success twice -> only counted ONCE on template and resume
        _, s1 = self._req("POST", f"/api/recruiters/{rec_id}/mark-success", {"status": "replied"})
        _, s2 = self._req("POST", f"/api/recruiters/{rec_id}/mark-success", {"status": "interviewing"})
        self.assertEqual(s2["recruiter"]["status"], "interviewing")
        t_final = next(t for t in s2["templates"] if t["id"] == tid)
        r_final = next(r for r in s2["resumes"] if r["id"] == res_id)
        self.assertEqual(t_final["success_count"], 1)
        self.assertEqual(t_final["success_rate"], 100.0)
        self.assertEqual(r_final["success_count"], 1)
        self.assertEqual(s1["stats"]["replied"], 1)
        self.assertEqual(s2["stats"]["interviewing"], 1)

        # Search & CSV export
        _, found = self._req("GET", "/api/recruiters?search=Acme")
        self.assertEqual(len(found["recruiters"]), 1)
        with urlopen(f"{self.base}/api/recruiters/export", timeout=5) as resp:
            csv_text = resp.read().decode("utf-8-sig")
            self.assertIn("Ananya Verma", csv_text)
            self.assertIn("HR Pitch", csv_text)
            self.assertIn("Backend v2", csv_text)


if __name__ == "__main__":
    unittest.main()
