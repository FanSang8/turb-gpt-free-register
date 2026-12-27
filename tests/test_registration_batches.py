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

    def test_job_lists_preserve_push_status_without_extra_fields(self):
        from webui.app import create_app, _compact_job_for_list
        with patch.object(db, "recover_interrupted_registration_jobs", return_value=0):
            client = create_app(auth_code="test-auth").test_client()
        headers = {"X-Auth-Code": "test-auth", "Accept-Encoding": "identity"}
        batch, children = db.create_registration_batch(5, "test", 1)
        states = [
            {"status": "success", "ok": True, "message": "OK"},
            {"status": "failed", "ok": False, "message": "HTTP 503"},
            {"status": "skipped", "ok": False, "message": "授权失败，未推送"},
            {"status": "skipped", "ok": True, "message": "未配置"},
        ]
        for child, push in zip(children, states):
            db.update_job(child["id"], push=push)
        for url in ("/api/jobs?paged=1", f"/api/registration-batches/{batch['id']}/jobs"):
            with self.subTest(url=url):
                response = client.get(url, headers=headers)
                self.assertEqual(response.status_code, 200)
                rows = {j["id"]: j for j in response.get_json()["items"]}
                for child, push in zip(children, states):
                    self.assertEqual(rows[child["id"]].get("push"), push)
                self.assertNotIn("push", rows[children[-1]["id"]])
        compact = _compact_job_for_list({"push": {**states[0], "private": "not-for-display"}})
        self.assertEqual(compact["push"], states[0])

    def test_active_batch_blocks_until_all_children_are_terminal(self):
        batch, children = db.create_registration_batch(2, "remail", 1)
        self.assertEqual(db.get_active_registration_batch()["id"], batch["id"])
        for child in children:
            db.update_job(child["id"], status="cancelled")
        self.assertIsNone(db.get_active_registration_batch())
        self.assertEqual(db.get_registration_batch(batch["id"])["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
