import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

from referral_sender.config import AppConfig
from referral_sender.web import create_server


class TestWebAPI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = AppConfig(
            host="127.0.0.1",
            port=0,  # ephemeral port
            db_path=str(Path(self.tmp.name) / "web.db"),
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

    def test_full_api_workflow(self):
        status, state = self._req("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(state["stats"]["total"], 0)

        status, sample = self._req("POST", "/api/import-sample", {})
        self.assertEqual(status, 200)
        self.assertEqual(sample["summary"]["inserted"], 3)

        status, contacts_res = self._req("GET", "/api/contacts?page=1&page_size=2")
        self.assertEqual(status, 200)
        self.assertEqual(len(contacts_res["contacts"]), 2)
        self.assertEqual(contacts_res["total"], 3)
        self.assertEqual(contacts_res["total_pages"], 2)
        self.assertTrue(all(c["preview_valid"] for c in contacts_res["contacts"]))

        cid = contacts_res["contacts"][0]["id"]
        status, patched = self._req("PATCH", f"/api/contacts/{cid}", {"status": "sent"})
        self.assertEqual(status, 200)
        self.assertEqual(patched["contact"]["status"], "sent")
        self.assertEqual(patched["stats"]["sent_today"], 1)

        with urlopen(f"{self.base}/api/export", timeout=5) as resp:
            csv_text = resp.read().decode("utf-8-sig")
            self.assertIn("Priya Sharma", csv_text)

        with urlopen(f"{self.base}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            self.assertIn("Referral Outreach", html)


if __name__ == "__main__":
    unittest.main()
