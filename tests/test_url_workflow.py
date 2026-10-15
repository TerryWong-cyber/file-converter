import io

from test_mcp import call, finish
from test_mcp import client as converter_client

from app import main
from app.url_files import RemoteFile

client = converter_client


def test_url_import_conversion_and_uniform_files(client, monkeypatch):
    streams = []

    async def fetch(url, filename, **kwargs):
        assert url == "https://cloud.example/notes.txt?signature=source"
        stream = io.BytesIO(b"URL conversion hello")
        streams.append(stream)
        return RemoteFile(stream, filename or "notes.txt", "text/plain", 20)

    monkeypatch.setattr(main, "fetch_file", fetch)
    item = call(
        client, "import_file_from_url", {"file_url": "https://cloud.example/notes.txt?signature=source"}
    )
    assert streams[0].closed
    assert "html" in item["targets"]
    job = call(client, "convert_file", {"file_id": item["id"], "options": {"target": "html"}})
    result = finish(client, job)
    artifact = result["files"][0]
    assert artifact["file_url"] == result["download_url"]
    assert artifact["mime_type"] == "text/html"
    assert artifact["filename"] == result["filename"]
    assert artifact["size_bytes"] == result["size"]
    assert artifact["expires_at"]
    response = client.get(artifact["file_url"])
    assert response.status_code == 200
    assert b"URL conversion hello" in response.content


def test_rest_url_import_reuses_upload_format_validation(client, monkeypatch):
    streams = []

    async def fetch(*args, **kwargs):
        stream = io.BytesIO(b"not a PDF")
        streams.append(stream)
        return RemoteFile(stream, "fake.pdf", "application/pdf", 9)

    monkeypatch.setattr(main, "fetch_file", fetch)
    response = client.post(
        "/api/files/import-url",
        json={
            "file_url": "https://cloud.example/fake.pdf",
            "purpose": "convert",
        },
    )
    assert response.status_code == 422
    assert streams[0].closed
    assert not client.app.state.uploads
