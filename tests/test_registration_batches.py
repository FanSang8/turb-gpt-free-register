import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import db


class RegistrationBatchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.patch = patch.multiple(
            db,
            _SQLITE_PATH=self.root / "turb.sqlite3",
            _SQLITE_READY=False,
            _SQLITE_READY_PATH=None,
            _DATA_DIR=self.root,
            _LOG_DIR=self.root / "logs",
            _LEGACY_SQLITE=self.root / "missing.db",
            _LEGACY_OUTLOOK_JSON=self.root / "missing.json",
            _LEGACY_ACCOUNTS_JSON=self.root / "missing.json",
            _LEGACY_JOBS_JSON=self.root / "missing.json",
            _OUTLOOK_JSON=self.root / "missing.json",
            _GENERIC_API_EMAIL_JSON=self.root / "missing.json",
            _ACCOUNTS_JSON=self.root / "missing.json",
            _JOBS_JSON=self.root / "missing.json",
        )
        self.patch.start()
        self.addCleanup(self.patch.stop)
        db._ensure_sqlite()

    def test_batch_summary_and_children_are_grouped(self):
        batch, children = db.create_registration_batch(4, "remail", 2)
        self.assertEqual(batch["job_type"], "registration_batch")
        self.assertEqual([row["batch_id"] for row in children], [batch["id"]] * 4)

        db.update_job(children[0]["id"], status="running")
        db.update_job(children[1]["id"], status="success")
        summary = db.get_registration_batch(batch["id"])
        self.assertEqual(summary["total"], 4)
        self.assertEqual(summary["queued"], 2)
        self.assertEqual(summary["running"], 1)
        self.assertEqual(summary["success"], 1)
        self.assertEqual(summary["progress"], 25.0)
        self.assertEqual(summary["status"], "running")

        page = db.list_registration_batch_children_page(batch["id"], limit=2)
        self.assertEqual(page["total"], 4)
        self.assertEqual(len(page["items"]), 2)

    def test_active_batch_blocks_until_all_children_are_terminal(self):
        batch, children = db.create_registration_batch(2, "remail", 1)
        self.assertEqual(db.get_active_registration_batch()["id"], batch["id"])
        for child in children:
            db.update_job(child["id"], status="cancelled")
        self.assertIsNone(db.get_active_registration_batch())
        self.assertEqual(db.get_registration_batch(batch["id"])["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
