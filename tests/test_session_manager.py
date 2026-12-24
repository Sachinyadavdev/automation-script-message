import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

from referral_sender.config import AppConfig
from referral_sender.session_manager import (
    clear_session_profile,
    read_session_profile,
    save_session_profile,
)
from referral_sender.web import create_server


class TestSessionManager(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.profile_dir = Path(self.tmp.name) / "browser_profile"
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        (self.profile_dir / "Cookies").write_text("dummy", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_read_and_logout_clears_profile_dir(self):
        saved = save_session_profile(
            self.profile_dir,
            {
                "logged_in": True,
                "full_name": "Sachin Yadav",
                "headline": "Full Stack Developer",
                "profile_url": "https://www.linkedin.com/in/sachin-yaduvansh/",
            },
        )
        self.assertTrue(saved["logged_in"])
        loaded = read_session_profile(self.profile_dir)
        self.assertEqual(loaded["full_name"], "Sachin Yadav")
        self.assertTrue(loaded["has_saved_profile"])

        cleared = clear_session_profile(self.profile_dir)
        self.assertFalse(cleared["logged_in"])
        self.assertFalse(self.profile_dir.exists())


class TestSessionAPI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.profile_dir = Path(self.tmp.name) / "browser_profile"
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        (self.profile_dir / "Default").mkdir()
        (self.profile_dir / "Default" / "Preferences").write_text("{}", encoding="utf-8")
        save_session_profile(
            self.profile_dir,
            {
                "logged_in": True,
                "full_name": "Test User",
                "profile_url": "https://www.linkedin.com/in/test-user/",
            },
        )
        cfg = AppConfig(
            host="127.0.0.1",
            port=0,
            db_path=str(Path(self.tmp.name) / "referrals.db"),
            profile_dir=str(self.profile_dir),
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

    def test_get_session_and_logout(self):
        status, res = self._req("GET", "/api/session")
        self.assertEqual(status, 200)
        self.assertTrue(res["session"]["logged_in"])
        self.assertEqual(res["session"]["full_name"], "Test User")

        status, out = self._req("POST", "/api/session/logout", {})
        self.assertEqual(status, 200)
        self.assertFalse(out["session"]["logged_in"])
        self.assertFalse(self.profile_dir.exists())


if __name__ == "__main__":
    unittest.main()
