import tempfile
import unittest
from pathlib import Path

from referral_sender.database import Database
from referral_sender.importer import import_bytes


LINKEDIN_EXPORT_CSV = """Notes:
"When exporting your connection data, you may notice that some of the email addresses are missing."

First Name,Last Name,URL,Email Address,Company,Position,Connected On,Referral Team
Priya,Sharma,https://www.linkedin.com/in/priya-sharma/,priya@example.com,Acme,SWE,01 Jan 2025,Payments
Priya,Sharma,https://www.linkedin.com/in/priya-sharma?trk=dup,priya@example.com,Acme,SWE,01 Jan 2025,Payments
Bad,Row,https://notlinkedin.com/bad,,Nope,PM,02 Jan 2025,
"""


class TestImporter(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_imports_linkedin_export_with_notes_preamble(self):
        summary = import_bytes(self.db, "Connections.csv", LINKEDIN_EXPORT_CSV.encode("utf-8"))
        self.assertEqual(summary.inserted, 1)
        self.assertEqual(summary.skipped_duplicate_in_file, 1)
        self.assertEqual(summary.skipped_invalid, 1)

        contacts = self.db.list_contacts()
        self.assertEqual(len(contacts), 1)
        self.assertEqual(contacts[0]["full_name"], "Priya Sharma")
        self.assertIn("referral_team", contacts[0]["extra_json"])

    def test_does_not_overwrite_sent_contacts(self):
        import_bytes(self.db, "Connections.csv", LINKEDIN_EXPORT_CSV.encode("utf-8"))
        cid = self.db.list_contacts()[0]["id"]
        self.db.record_send_outcome(cid, status="sent", mode="assisted", rendered_message="Sent msg")

        summary = import_bytes(self.db, "Connections.csv", LINKEDIN_EXPORT_CSV.encode("utf-8"))
        self.assertEqual(summary.skipped_sent, 1)
        self.assertEqual(self.db.get_contact(cid)["status"], "sent")


if __name__ == "__main__":
    unittest.main()
