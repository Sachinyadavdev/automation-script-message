import base64
import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

from referral_sender.config import AppConfig, load_config, save_config
from referral_sender.database import Database
from referral_sender.runner import OutreachRunner
from referral_sender.senders.base import SendResult
from referral_sender.senders.playwright_sender import PlaywrightSender
from referral_sender.web import create_server


class _RecordingSender:
    mode = "playwright"

    def __init__(self):
        self.attachment_path = None
        self.attachment_name = None
        self.calls: list[tuple[dict, str, Path | None]] = []

    def start(self):
        return None

    def send(self, contact, message):
        self.calls.append((contact, message, self.attachment_path))
        return SendResult(status="sent", details="ok")

    def close(self):
        return None


class _FakeInput:
    def __init__(self, accept: str):
        self._accept = accept

    def get_attribute(self, name: str):
        return self._accept if name == "accept" else ""


class _FakeInputList:
    def __init__(self, items):
        self._items = items

    def count(self):
        return len(self._items)

    def nth(self, idx):
        return self._items[idx]


class _FakeContainer:
    def __init__(self, inputs):
        self._inputs = inputs

    def locator(self, selector: str):
        if selector == "input[type='file']":
            return _FakeInputList(self._inputs)
        return _FakeInputList([])


class TestResumeAttachment(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "att.db"
        self.resumes_dir = self.db_path.parent / "resumes"
        self.resumes_dir.mkdir(parents=True, exist_ok=True)
        self.pdf_file = self.resumes_dir / "abc123_sachin.pdf"
        self.pdf_file.write_bytes(b"%PDF-1.4 sample")
        self.db = Database(self.db_path)
        self.db.save_template("Default", "Hi {first_name} at {company}!", make_active=True)
        self.db.upsert_contact(
            {
                "profile_url": "https://www.linkedin.com/in/alice-resume/",
                "first_name": "Alice",
                "full_name": "Alice Dev",
                "company": "Acme",
            }
        )

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_config_roundtrip_and_validation(self):
        cfg_path = Path(self.tmp.name) / "config.json"
        cfg = AppConfig(
            send_resume_with_message=True,
            default_resume_id=3,
            resume_attach_mode="both",
        )
        save_config(cfg, cfg_path)
        loaded = load_config(cfg_path)
        self.assertTrue(loaded.send_resume_with_message)
        self.assertEqual(loaded.default_resume_id, 3)
        self.assertEqual(loaded.resume_attach_mode, "both")

        with self.assertRaises(ValueError):
            AppConfig(resume_attach_mode="invalid")

    def test_runner_attach_link_and_both_modes(self):
        resume = self.db.create_resume(
            {
                "name": "Full Stack v3",
                "file_path": "abc123_sachin.pdf",
                "file_name": "sachin.pdf",
                "external_url": "https://drive.google.com/file/d/123",
                "is_default": True,
            }
        )

        # 1) Attach mode sets attachment_path and increments sent_count
        cfg_attach = AppConfig(
            mode="playwright",
            send_resume_with_message=True,
            default_resume_id=resume["id"],
            resume_attach_mode="attach",
            min_delay_seconds=0,
            max_delay_seconds=0,
        )
        sender = _RecordingSender()
        summary = OutreachRunner(self.db, cfg_attach, sender=sender, sleep_fn=lambda _: None).run()
        self.assertEqual(summary.sent, 1)
        self.assertEqual(sender.calls[0][2], self.pdf_file.resolve())
        self.assertEqual(sender.attachment_name, "sachin.pdf")
        self.assertNotIn("drive.google.com", sender.calls[0][1])
        self.assertEqual(self.db.get_resume(resume["id"])["sent_count"], 1)

        # 2) Reset contact & test link mode
        self.db.reset_statuses("sent")
        cfg_link = AppConfig(
            mode="playwright",
            send_resume_with_message=True,
            default_resume_id=resume["id"],
            resume_attach_mode="link",
            min_delay_seconds=0,
            max_delay_seconds=0,
        )
        sender2 = _RecordingSender()
        OutreachRunner(self.db, cfg_link, sender=sender2, sleep_fn=lambda _: None).run()
        self.assertIsNone(sender2.calls[0][2])
        self.assertIn("Resume: https://drive.google.com/file/d/123", sender2.calls[0][1])
        self.assertEqual(self.db.get_resume(resume["id"])["sent_count"], 2)

        # 3) Fail fast when attach mode selected for a resume with no uploaded file
        no_file_res = self.db.create_resume({"name": "Link Only", "external_url": "https://example.com/cv"})
        self.db.reset_statuses("sent")
        cfg_missing = AppConfig(
            mode="playwright",
            send_resume_with_message=True,
            default_resume_id=no_file_res["id"],
            resume_attach_mode="attach",
            min_delay_seconds=0,
            max_delay_seconds=0,
        )
        sender3 = _RecordingSender()
        summary3 = OutreachRunner(self.db, cfg_missing, sender=sender3, sleep_fn=lambda _: None).run()
        self.assertEqual(summary3.sent, 0)
        self.assertIn("no uploaded file", summary3.stopped_reason.lower())

    def test_playwright_selects_document_input_over_image_input(self):
        pw_sender = PlaywrightSender(self.tmp.name, self.tmp.name)
        img_inp = _FakeInput("image/png,image/jpeg")
        doc_inp = _FakeInput("application/pdf,.doc,.docx")
        container = _FakeContainer([img_inp, doc_inp])
        picked = pw_sender._find_document_file_input(container)
        self.assertIs(picked, doc_inp)

    def test_clean_filename_payload_and_thread_selectors_and_send_wait(self):
        from referral_sender.senders.playwright_sender import (
            THREAD_CONTAINER_SELECTOR,
            THREAD_HEADER_NAME_SELECTORS,
        )

        # Full-page compose pill selectors must match LinkedIn's "New message" view
        self.assertIn(".artdeco-pill__text", THREAD_HEADER_NAME_SELECTORS)
        self.assertIn("div.scaffold-layout__detail", THREAD_CONTAINER_SELECTOR)

        # Clean original filename payload (no hex UUID prefix sent to recruiters)
        pw_sender = PlaywrightSender(
            self.tmp.name,
            self.tmp.name,
            attachment_path=self.pdf_file,
            attachment_name="Sachin_Yadav_Resume.pdf",
        )
        payload = pw_sender._build_file_payload(self.pdf_file)
        self.assertEqual(payload["name"], "Sachin_Yadav_Resume.pdf")
        self.assertEqual(payload["mimeType"], "application/pdf")
        self.assertEqual(payload["buffer"], b"%PDF-1.4 sample")

        # _wait_for_send_enabled must poll until async upload enables Send
        class _FakeSendBtn:
            def __init__(self):
                self.checks = 0

            def is_disabled(self):
                self.checks += 1
                return self.checks < 3

        class _FakePage:
            pass

        pw_sender._page = _FakePage()
        btn = _FakeSendBtn()
        self.assertTrue(pw_sender._wait_for_send_enabled(None, btn, "Hello", timeout_s=3.0))
        self.assertEqual(btn.checks, 3)


class TestResumeSettingsAPI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg_path = Path(self.tmp.name) / "config.json"
        cfg = AppConfig(
            host="127.0.0.1",
            port=0,
            db_path=str(Path(self.tmp.name) / "api.db"),
        )
        self.server, self.ctx = create_server(cfg, config_path=self.cfg_path)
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

    def test_settings_default_resume_preview_and_delete_cleanup(self):
        self.ctx.db.save_template("T", "Hi {first_name} — {resume_name}", make_active=True)
        _, cid = self.ctx.db.upsert_contact(
            {"profile_url": "https://www.linkedin.com/in/bob-api/", "first_name": "Bob", "full_name": "Bob API"}
        )
        _, r_res = self._req(
            "POST",
            "/api/resumes",
            {
                "name": "Backend v4",
                "file_name": "backend_v4.pdf",
                "content_b64": base64.b64encode(b"%PDF-1.4").decode("ascii"),
                "external_url": "https://example.com/backend-v4.pdf",
            },
        )
        rid = r_res["resume"]["id"]

        _, cfg_res = self._req(
            "PUT",
            "/api/config",
            {
                "send_resume_with_message": True,
                "default_resume_id": rid,
                "resume_attach_mode": "both",
            },
        )
        self.assertEqual(cfg_res["config"]["default_resume_id"], rid)

        _, prev = self._req("POST", f"/api/contacts/{cid}/preview", {})
        self.assertIn("Backend v4", prev["message"])
        self.assertIn("Resume: https://example.com/backend-v4.pdf", prev["message"])
        self.assertEqual(prev["resume_name"], "Backend v4")
        self.assertEqual(prev["resume_file_url"], f"/api/resumes/{rid}/file")

        # Deleting the configured default resume clears config.default_resume_id
        self._req("DELETE", f"/api/resumes/{rid}")
        self.assertIsNone(self.ctx.config.default_resume_id)

    def test_resume_name_placeholder_resolves_even_when_sending_disabled(self):
        self.ctx.db.save_template("T", "Hi {first_name} — {resume_name}", make_active=True)
        _, cid = self.ctx.db.upsert_contact(
            {"profile_url": "https://www.linkedin.com/in/hon-pat-lee/", "first_name": "Hon", "full_name": "Hon Pat Lee"}
        )
        self.ctx.db.create_resume({"name": "My Uploaded CV", "is_default": True})
        self.assertFalse(self.ctx.config.send_resume_with_message)

        _, prev = self._req("POST", f"/api/contacts/{cid}/preview", {})
        self.assertEqual(prev["missing_keys"], [])
        self.assertIn("My Uploaded CV", prev["message"])
        self.assertTrue(prev["valid"])


if __name__ == "__main__":
    unittest.main()
