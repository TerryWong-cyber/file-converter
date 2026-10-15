import base64
import io
import threading
import time
import zipfile

import httpx
import pytest
from fastapi.testclient import TestClient
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from PIL import Image

from app import config
from app.converters import ConversionError, capabilities, command
from app.main import create_app
from app.mcp_server import RESULT_LIMIT, UPLOAD_LIMIT

HEADERS = {"Accept": "application/json, text/event-stream"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "MCP_TOKEN", "")
    monkeypatch.setattr(config, "MCP_ALLOWED_HOSTS", [*config.MCP_ALLOWED_HOSTS, "testserver"])
    monkeypatch.setattr(config, "PUBLIC_BASE_URL", "http://testserver")
    with TestClient(create_app()) as api:
        yield api


def rpc(client, method, params=None, headers=None):
    return client.post("/mcp/", headers=HEADERS | (headers or {}), json={
        "jsonrpc": "2.0", "id": 1, "method": method, "params": params or {},
    })


def call(client, name, arguments=None, error=False):
    response = rpc(client, "tools/call", {"name": name, "arguments": arguments or {}})
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result.get("isError", False) == error, result
    return result if error else result["structuredContent"]


def upload(client, name="notes.txt", content=b"Hello agent", purpose="auto"):
    return call(client, "upload_file", {
        "filename": name, "content_base64": base64.b64encode(content).decode(), "purpose": purpose,
    })


def finish(client, job):
    job = call(client, "wait_job", {"job_id": job["id"], "timeout_seconds": 30})
    assert job["status"] == "completed", job
    return call(client, "get_result", {"job_id": job["id"], "inline": True})


def test_handshake_discovery_and_schemas(client):
    response = rpc(client, "initialize", {
        "protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    })
    assert response.status_code == 200
    assert response.json()["result"]["serverInfo"]["name"] == "File Converter"
    tools = rpc(client, "tools/list").json()["result"]["tools"]
    assert len(tools) == 14
    by_name = {tool["name"]: tool for tool in tools}
    schema = by_name["convert_file"]["inputSchema"]
    assert schema["$defs"]["ConvertRequest"]["required"] == ["target"]
    assert by_name["delete_file"]["annotations"]["destructiveHint"] is True
    assert by_name["get_job"]["annotations"]["readOnlyHint"] is True
    caps = call(client, "get_capabilities")
    assert caps["mcp"]["upload_max_bytes"] == UPLOAD_LIMIT
    assert "categories" in caps


def test_conversion_shared_state_result_and_deletion(client):
    item = upload(client)
    assert call(client, "get_file", {"file_id": item["id"]}) == item
    assert client.get(f"/api/files/{item['id']}").json() == item
    job = call(client, "convert_file", {"file_id": item["id"], "options": {"target": "html"}})
    result = finish(client, job)
    data = base64.b64decode(result["content_base64"])
    assert b"Hello agent" in data
    assert result["download_url"] == f"http://testserver/api/jobs/{job['id']}/download"
    assert client.get(result["download_url"]).content == data
    call(client, "delete_job", {"job_id": job["id"]})
    assert client.get(f"/api/jobs/{job['id']}").status_code == 404
    assert client.get(f"/api/files/{item['id']}").status_code == 200
    call(client, "delete_file", {"file_id": item["id"]})
    call(client, "get_file", {"file_id": item["id"]}, error=True)


def test_pack_process_and_merge(client):
    first = upload(client, "unknown.bin", b"arbitrary", "compress")
    second = upload(client, "empty.bin", b"", "compress")
    result = finish(client, call(client, "pack_archive", {"options": {
        "file_ids": [first["id"], second["id"]], "target": "zip",
    }}))
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(result["content_base64"]))) as archive:
        assert archive.read("unknown.bin") == b"arbitrary"
        assert archive.read("empty.bin") == b""
    stream = io.BytesIO()
    Image.new("RGB", (40, 20), "red").save(stream, "PNG")
    picture = upload(client, "image.png", stream.getvalue())
    result = finish(client, call(client, "process_image", {"file_id": picture["id"], "options": {
        "target": "png", "width": 10,
    }}))
    with Image.open(io.BytesIO(base64.b64decode(result["content_base64"]))) as image:
        assert image.size == (10, 5)
    result = finish(client, call(client, "merge_images", {"options": {"file_ids": [picture["id"]]}}))
    assert base64.b64decode(result["content_base64"]).startswith(b"%PDF-")


def test_validation_limits_and_expiry(client):
    call(client, "upload_file", {"filename": "a.txt", "content_base64": "bad!"}, error=True)
    call(client, "upload_file", {
        "filename": "a.bin", "content_base64": base64.b64encode(b"x" * (UPLOAD_LIMIT + 1)).decode(),
    }, error=True)
    call(client, "get_file", {"file_id": "../api/health"}, error=True)
    item = upload(client)
    call(client, "convert_file", {"file_id": item["id"], "options": {"target": "unknown"}}, error=True)
    call(client, "convert_file", {
        "file_id": item["id"], "options": {"target": "html", "dpi": 150},
    }, error=True)  # An explicitly supplied default must still be rejected for text conversion.
    client.app.state.uploads[item["id"]].expires = time.time() - 1
    call(client, "get_file", {"file_id": item["id"]}, error=True)
    assert item["id"] not in client.app.state.uploads


def test_large_result_returns_url_without_loading_bytes(client):
    stream = io.BytesIO()
    Image.new("RGB", (700, 700), "red").save(stream, "PNG")
    item = upload(client, "large.png", stream.getvalue())
    job = call(client, "convert_file", {"file_id": item["id"], "options": {"target": "bmp"}})
    call(client, "wait_job", {"job_id": job["id"], "timeout_seconds": 30})
    result = call(client, "get_result", {"job_id": job["id"], "inline": True})
    assert result["size"] > RESULT_LIMIT
    assert "inline_error" in result and "content_base64" not in result
    assert client.get(result["download_url"]).content.startswith(b"BM")


def test_running_locks_timeout_and_failed_job(client, monkeypatch):
    released = threading.Event()

    def fail(*args):
        if not released.wait(5):
            raise RuntimeError("Test worker wasn't released")
        raise ConversionError("Controlled conversion failure")

    monkeypatch.setattr("app.main.convert", fail)
    item = upload(client)
    job = call(client, "convert_file", {"file_id": item["id"], "options": {"target": "html"}})
    try:
        current = call(client, "wait_job", {"job_id": job["id"], "timeout_seconds": 0})
        assert current["status"] in {"queued", "converting"}
        call(client, "get_result", {"job_id": job["id"]}, error=True)
        call(client, "delete_file", {"file_id": item["id"]}, error=True)
        call(client, "delete_job", {"job_id": job["id"]}, error=True)
        call(client, "convert_file", {"file_id": item["id"], "options": {"target": "html"}}, error=True)
    finally:
        released.set()
    failed = call(client, "wait_job", {"job_id": job["id"]})
    assert failed["status"] == "failed" and failed["error"] == "Controlled conversion failure"
    call(client, "get_result", {"job_id": job["id"]}, error=True)
    call(client, "delete_file", {"file_id": item["id"]})


def test_video_copy_and_audio_extraction_preserve_omitted_defaults(client, tmp_path):
    caps = capabilities()
    if not caps.get("ffmpeg") or "mp4" not in caps["video"] or "m4a" not in caps["audio"]:
        pytest.skip("FFmpeg H.264/AAC encoders required")
    source = tmp_path / "source.mp4"
    command([
        caps["ffmpeg"], "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
        "testsrc2=size=128x72:rate=10", "-f", "lavfi", "-i", "sine=frequency=440",
        "-t", "0.5", "-c:v", "libx264", "-threads", "1", "-c:a", "aac", str(source),
    ])
    item = upload(client, "source.mp4", source.read_bytes())
    # If the adapter materializes omitted preset/resolution defaults, both calls fail validation.
    result = finish(client, call(client, "process_video", {"file_id": item["id"], "options": {
        "mode": "video", "target": "mp4", "encoding": "copy", "resolution": "original", "mute": True,
    }}))
    assert result["kind"] == "video_process" and result["size"] > 0
    result = finish(client, call(client, "process_video", {"file_id": item["id"], "options": {
        "mode": "audio", "target": "original", "encoding": "copy",
    }}))
    assert result["kind"] == "audio_extract" and result["filename"].endswith(".m4a")


def test_token_and_host_protection(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "MCP_TOKEN", "test-secret")
    monkeypatch.setattr(config, "MCP_ALLOWED_HOSTS", [*config.MCP_ALLOWED_HOSTS, "testserver"])
    with TestClient(create_app()) as client:
        assert rpc(client, "tools/list").status_code == 401
        assert rpc(client, "tools/list", headers={"Authorization": "Bearer wrong"}).status_code == 401
        auth = {"Authorization": "Bearer test-secret"}
        assert rpc(client, "tools/list", headers=auth).status_code == 200
        assert rpc(client, "tools/list", headers=auth | {"Host": "evil.example"}).status_code == 421
        assert rpc(client, "tools/list", headers=auth | {"Origin": "https://evil.example"}).status_code == 403
        assert client.get("/api/health").status_code == 200


def test_official_sdk_end_to_end(client):
    async def run():
        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app)) as http,
            streamable_http_client("http://testserver/mcp/", http_client=http) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            assert len((await session.list_tools()).tools) == 14
            result = await session.call_tool("upload_file", {
                "filename": "sdk.txt", "content_base64": base64.b64encode(b"SDK hello").decode(),
            })
            assert not result.isError
            file_id = result.structuredContent["id"]
            result = await session.call_tool("convert_file", {
                "file_id": file_id, "options": {"target": "html"},
            })
            assert not result.isError, result
            job_id = result.structuredContent["id"]
            result = await session.call_tool("wait_job", {"job_id": job_id})
            assert result.structuredContent["status"] == "completed"
            result = await session.call_tool("get_result", {"job_id": job_id, "inline": True})
            assert b"SDK hello" in base64.b64decode(result.structuredContent["content_base64"])
    client.portal.call(run)
