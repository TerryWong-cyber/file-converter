import time
from unittest.mock import AsyncMock

from test_mcp import client as client  # noqa: PLC0414 - shared pytest fixture

from app.file_service_client import FileServiceClient, FileServiceError

ARTIFACT = {
    "file_id": "00000000-0000-0000-0000-000000000010",
    "file_url": "https://files.example/content?token=short",
    "filename": "result.html",
    "mime_type": "text/html",
    "size_bytes": 10,
    "expires_at": "2099-01-01T00:00:00Z",
}


def test_input_and_result_published_and_links_renewed(client, file_service):
    import base64

    from test_mcp import call

    source = client.post("/api/files", files={"file": ("hello.txt", b"hello", "text/plain")}).json()
    job = client.post(f"/api/files/{source['id']}/convert", json={"target": "html"}).json()
    for _ in range(100):
        result = client.get(f"/api/jobs/{job['id']}").json()
        if result["status"] in {"completed", "failed"}:
            break
        time.sleep(0.02)
    assert result["status"] == "completed"
    output_id = result["files"][0]["file_id"]
    assert source["file_service_id"] != output_id and len(file_service.calls) == 2
    inline = call(client, "get_result", {"job_id": job["id"], "inline": True})
    assert base64.b64decode(inline["content_base64"]) == file_service.contents[output_id]
    assert client.get(result["download_url"]).content == file_service.contents[output_id]
    file_service.revoked.add(output_id)
    assert client.get(result["download_url"]).status_code == 404


def test_upload_failure_cannot_return_local_success(client, monkeypatch):
    monkeypatch.setattr(
        FileServiceClient,
        "publish",
        AsyncMock(side_effect=FileServiceError(422, "unknown_storage_namespace")),
    )
    result = client.post("/api/files", files={"file": ("hello.txt", b"hello", "text/plain")})
    assert result.status_code == 422
    assert client.app.state.uploads == {}
