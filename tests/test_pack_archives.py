import io
import tarfile
import time
import zipfile

import py7zr
import pytest
from fastapi.testclient import TestClient

from app import config
from app.main import create_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "sessions-data")
    with TestClient(create_app()) as api:
        yield api


def upload_raw(client, name, content):
    response = client.post("/api/files?purpose=compress", files={"file": (name, content)})
    assert response.status_code == 201, response.text
    return response.json()


def finish(client, response):
    assert response.status_code == 202, response.text
    for _ in range(200):
        job = client.get(f"/api/jobs/{response.json()['id']}").json()
        if job["status"] in {"failed", "completed"}:
            break
        time.sleep(0.05)
    assert job["status"] == "completed", job
    result = client.get(job["download_url"])
    assert result.status_code == 200
    return job, result.content


@pytest.mark.parametrize("target", ["zip", "7z", "tar", "tar.gz", "tar.bz2", "tar.xz"])
def test_pack_roundtrip_raw_bytes_duplicates_empty_and_sources(client, tmp_path, target):
    # Deliberately not an image: compression must not decode or validate its content.
    files = [("你好.png", b"not an image"), ("你好.png", bytes(range(256))), ("empty.bin", b"")]
    items = [upload_raw(client, name, content) for name, content in files]
    ids = [item["id"] for item in items]
    job, data = finish(client, client.post("/api/archives/pack", json={"file_ids": ids, "target": target}))
    assert job["kind"] == "pack_archive" and job["file_ids"] == ids
    assert job["filename"] == "files_compressed." + target
    assert job["source_files"] == [{"name": name, "format": name.split(".")[-1]} for name, _ in files]
    assert job["finished_at"] >= job["started_at"] and job["duration_seconds"] >= 0
    expected = {"你好.png": files[0][1], "你好 (2).png": files[1][1], "empty.bin": b""}
    if target == "zip":
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            actual = {name: archive.read(name) for name in archive.namelist()}
    elif target == "7z":
        path = tmp_path / "result.7z"
        path.write_bytes(data)
        folder = tmp_path / "decoded"
        with py7zr.SevenZipFile(path) as archive:
            archive.extractall(folder)
        actual = {path.name: path.read_bytes() for path in folder.iterdir()}
    else:
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            actual = {member.name: archive.extractfile(member).read() for member in archive.getmembers()}
    assert actual == expected
    for item, (_, original) in zip(items, files):
        assert client.app.state.uploads[item["id"]].path.read_bytes() == original
        assert not client.app.state.uploads[item["id"]].active
    assert client.delete(f"/api/jobs/{job['id']}").status_code == 204
    assert all(key in client.app.state.uploads for key in ids)


def test_pack_validation_locks_and_failure_release(client, monkeypatch):
    one = upload_raw(client, "one.bin", b"one")
    two = upload_raw(client, "two.bin", b"two")
    ids = [one["id"], two["id"]]
    for body in [
        {"file_ids": []}, {"file_ids": ids, "target": "gz"},
        {"file_ids": [one["id"], one["id"]]}, {"file_ids": ids, "extra": True},
        {"file_ids": [one["id"]] * 11},
    ]:
        assert client.post("/api/archives/pack", json=body).status_code == 422
    assert client.post("/api/archives/pack", json={"file_ids": ["missing"]}).status_code == 404
    original_worker = __import__("app.main", fromlist=["run_worker"]).run_worker

    def slow_worker(*args):
        time.sleep(0.2)
        return original_worker(*args)

    monkeypatch.setattr("app.main.run_worker", slow_worker)
    response = client.post("/api/archives/pack", json={"file_ids": ids})
    assert response.status_code == 202
    assert client.delete(f"/api/files/{two['id']}").status_code == 409
    assert client.post("/api/archives/pack", json={"file_ids": ids}).status_code == 409
    finish(client, response)
    # Bound combined bytes before starting or locking any source.
    monkeypatch.setattr(config, "MIB", 0.001)
    assert client.post("/api/archives/pack", json={"file_ids": ids}).status_code == 413
    assert all(not client.app.state.uploads[key].active for key in ids)


def test_pack_worker_failure_releases_all_sources(client, monkeypatch):
    ids = [upload_raw(client, name, b"bytes")["id"] for name in ["a.bin", "b.bin"]]

    def fail(*args):
        raise ValueError("internal worker failure")

    monkeypatch.setattr("app.main.run_worker", fail)
    response = client.post("/api/archives/pack", json={"file_ids": ids})
    for _ in range(100):
        job = client.get(f"/api/jobs/{response.json()['id']}").json()
        if job["status"] == "failed":
            break
        time.sleep(0.01)
    assert job["status"] == "failed" and job["download_url"] is None
    assert all(not client.app.state.uploads[key].active for key in ids)
