import io
import zipfile

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import config
from app.main import create_app
from tests.test_conversion import convert, png, zip_bytes
from tests.test_pack_archives import finish


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    with TestClient(create_app()) as api:
        yield api


def auto_upload(client, name, content):
    response = client.post("/api/files?purpose=auto", files={"file": (name, content)})
    assert response.status_code == 201, response.text
    return response.json()


def test_same_upload_supports_pack_then_real_conversion(client):
    source = png()
    item = auto_upload(client, "image.png", source)
    assert item["category"] == "image" and "webp" in item["targets"]
    _, bundle = finish(client, client.post("/api/archives/pack", json={"file_ids": [item["id"]]}))
    with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
        assert archive.read("image.png") == source
    result, _ = convert(client, item, "webp")
    with Image.open(io.BytesIO(result)) as image:
        assert image.format == "WEBP"
    assert client.app.state.uploads[item["id"]].path.read_bytes() == source


def test_same_archive_upload_supports_repack_and_raw_pack(client):
    source = zip_bytes({"notes.txt": b"hello"})
    item = auto_upload(client, "bundle.zip", source)
    assert item["category"] == "archive" and "tar.gz" in item["targets"]
    converted, _ = convert(client, item, "tar.gz")
    assert converted.startswith(b"\x1f\x8b")
    _, bundle = finish(client, client.post("/api/archives/pack", json={"file_ids": [item["id"]]}))
    with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
        assert archive.read("bundle.zip") == source


@pytest.mark.parametrize("name,content", [("broken.png", b"not an image"), ("empty.txt", b"")])
def test_unconvertible_upload_remains_packable_without_fake_conversion(client, name, content):
    item = auto_upload(client, name, content)
    assert item["inspection_error"]
    assert item["targets"] == ["gz", "bz2", "xz"]
    assert client.post(f"/api/files/{item['id']}/convert", json={"target": "webp"}).status_code == 422
    _, bundle = finish(client, client.post("/api/archives/pack", json={"file_ids": [item["id"]]}))
    with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
        assert archive.read(name) == content


def test_auto_can_fall_back_to_pack_when_conversion_size_limit_exceeded(client, monkeypatch):
    monkeypatch.setitem(config.LIMITS, "image", 1)
    item = auto_upload(client, "picture.png", png())
    assert "大小限制" in item["inspection_error"]
    assert item["targets"] == ["gz", "bz2", "xz"]
    finish(client, client.post("/api/archives/pack", json={"file_ids": [item["id"]]}))


def test_pack_rechecks_individual_size_for_shared_upload(client, monkeypatch):
    item = auto_upload(client, "picture.png", png())
    monkeypatch.setitem(config.LIMITS, "archive", 1)
    response = client.post("/api/archives/pack", json={"file_ids": [item["id"]]})
    assert response.status_code == 413
    assert not client.app.state.uploads[item["id"]].active


def test_auto_stream_keeps_decompression_and_raw_compression_available(client):
    import gzip
    import lzma

    source = gzip.compress(b"original contents")
    item = auto_upload(client, "notes.txt.gz", source)
    assert {"original", "gz", "bz2", "xz"} <= set(item["targets"])
    compressed, _ = convert(client, item, "xz")
    assert lzma.decompress(compressed) == source
    restored, _ = convert(client, item, "original")
    assert restored == b"original contents"
