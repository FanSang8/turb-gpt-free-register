import json
import sqlite3

import pytest

pytest.importorskip("fcntl")
from deployment.server_rollout import active_jobs


def test_active_jobs_ignores_registration_batch_parent(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    database = app / "turb.sqlite3"
    with sqlite3.connect(database) as conn:
        conn.execute(
            "CREATE TABLE registration_jobs "
            "(id INTEGER, status TEXT, payload TEXT)"
        )
        conn.executemany(
            "INSERT INTO registration_jobs VALUES (?, ?, ?)",
            [
                (414, "pending", json.dumps({"job_type": "registration_batch"})),
                (415, "failed", json.dumps({"job_type": "registration"})),
                (416, "running", json.dumps({"job_type": "registration"})),
            ],
        )
        conn.commit()

    assert active_jobs(tmp_path) == 1
