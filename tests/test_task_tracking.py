import time

import pytest
from test_mcp import call
from test_mcp import client as client


def test_rest_and_mcp_share_one_tracked_job(client, tracking_database, monkeypatch):
    from app import main
    from app.task_tracking import Tracker

    monkeypatch.setenv("TASK_SERVICE_BASE_URL", "http://manager.invalid")
    monkeypatch.setenv("TASK_SERVICE_TOKEN", "producer")
    tracker = Tracker("file-conversion")
    monkeypatch.setattr(main, "tracking", tracker)
    source = client.post("/api/files", files={"file": ("hello.txt", b"hello", "text/plain")}).json()
    job = call(client, "convert_file", {"file_id": source["id"], "options": {"target": "html"}})
    for _ in range(100):
        snapshot = tracker.get(job["id"])
        if snapshot and snapshot["status"] == "succeeded":
            break
        time.sleep(0.02)
    assert snapshot["status"] == "succeeded"
    native = client.get(f"/api/jobs/{job['id']}").json()
    assert snapshot["result"]["files"][0]["file_id"] == native["files"][0]["file_id"]
    assert "file_url" not in snapshot["result"]["files"][0]
    with tracker.engine.connect() as connection:
        assert connection.scalar(sa.text("SELECT COUNT(*) FROM task_mgmt.producer_snapshots")) == 1


import os

import sqlalchemy as sa


@pytest.fixture
def tracking_database(monkeypatch):
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to migrated disposable PostgreSQL")
    monkeypatch.setenv("TASK_SERVICE_DATABASE_URL", url)
    monkeypatch.setenv("TASK_SERVICE_ENV_FILE", "/nonexistent/task-service-test.env")
    # The test runner migrates task_mgmt before running consumer suites.
    engine = sa.create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "TRUNCATE task_mgmt.events, task_mgmt.tasks, task_mgmt.event_cursors, "
                "task_mgmt.producer_outbox, task_mgmt.producer_snapshots, task_mgmt.producer_instances"
            )
        )
    engine.dispose()
    return url
