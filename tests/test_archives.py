import bz2
import gzip
import io
import lzma
import zipfile

import py7zr
import pytest
from fastapi.testclient import TestClient

from app import config
from app.main import create_app
from tests.test_conversion import convert, upload, zip_bytes


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    with TestClient(create_app()) as api:
        yield api


def test_zip_7z_roundtrip_preserves_contents_and_empty_directory(client, tmp_path):
    files = {"目录/你好.txt": "完整内容".encode(), "data.bin": bytes(range(256)), "empty/": b""}
    source = zip_bytes(files)
    item = upload(client, "bundle.zip", source)
    seven, job = convert(client, item, "7z")
    assert job["filename"] == "bundle_converted.7z"
    other = upload(client, "renamed.zip", seven)
    assert other["format"] == "7z"
    zipped, _ = convert(client, other, "zip")
    with zipfile.ZipFile(io.BytesIO(zipped)) as archive:
        assert set(archive.namelist()) == set(files)
        for name, content in files.items():
            assert archive.read(name) == content
    assert client.app.state.uploads[item["id"]].path.read_bytes() == source


@pytest.mark.parametrize(
    "fmt,compress,decompress",
    [
        ("gz", gzip.compress, gzip.decompress),
        ("bz2", bz2.compress, bz2.decompress),
        ("xz", lzma.compress, lzma.decompress),
    ],
)
def test_standalone_compress_and_decompress(client, fmt, compress, decompress):
    content = bytes(range(256)) * 500
    item = upload(client, "payload.bin", content)
    compressed, job = convert(client, item, fmt)
    assert job["filename"] == "payload.bin." + fmt
    assert decompress(compressed) == content
    other = upload(client, "payload.bin." + fmt, compressed)
    assert other["format"] == fmt and other["targets"] == ["original"]
    restored, job = convert(client, other, "original")
    assert restored == content
    assert job["filename"] == "payload.bin"
    renamed = upload(client, "wrong.zip", compress(content))
    assert renamed["format"] == fmt


def test_known_file_can_be_compressed(client):
    item = upload(client, "notes.txt", b"hello\nworld")
    compressed, _ = convert(client, item, "gz")
    assert gzip.decompress(compressed) == b"hello\nworld"


@pytest.mark.parametrize(
    "fmt,compress", [("gz", gzip.compress), ("bz2", bz2.compress), ("xz", lzma.compress)]
)
def test_empty_stream_and_corrupt_stream(client, fmt, compress):
    item = upload(client, "empty.bin." + fmt, compress(b""))
    result, _ = convert(client, item, "original")
    assert result == b""
    corrupt = compress(b"data" * 100)[:-5]
    response = client.post("/api/files", files={"file": ("broken." + fmt, corrupt)})
    assert response.status_code == 422


@pytest.mark.parametrize("name", ["../escape.txt", "/root.txt", "C:/bad", "folder/../bad"])
def test_seven_unsafe_paths(client, tmp_path, name, monkeypatch):
    path = tmp_path / "bad.7z"
    with monkeypatch.context() as patch:
        patch.setattr("py7zr.py7zr.check_archive_path", lambda value: True)
        with py7zr.SevenZipFile(path, "w") as archive:
            archive.writestr(b"bad", name)
    assert client.post("/api/files", files={"file": ("bad.7z", path.read_bytes())}).status_code == 422


def test_encrypted_seven_rejected(client, tmp_path):
    path = tmp_path / "encrypted.7z"
    with py7zr.SevenZipFile(path, "w", password="secret", header_encryption=True) as archive:
        archive.writestr(b"hidden", "secret.txt")
    assert client.post("/api/files", files={"file": ("encrypted.7z", path.read_bytes())}).status_code == 422


def test_seven_symlink_rejected(client, tmp_path):
    link = tmp_path / "link"
    link.symlink_to("/etc/passwd")
    path = tmp_path / "link.7z"
    with py7zr.SevenZipFile(path, "w", dereference=False) as archive:
        archive.write(link, "link")
    assert client.post("/api/files", files={"file": ("link.7z", path.read_bytes())}).status_code == 422


def test_archive_capabilities(client):
    caps = client.get("/api/capabilities").json()
    formats = next(c["formats"] for c in caps["categories"] if c["id"] == "archive")
    assert {"zip", "7z", "gz", "bz2", "xz"} <= set(formats)
    assert caps["archive_options"]["decompress_target"] == "original"


@pytest.mark.parametrize("fixture", ["rar3-subdirs.rar", "rar5-solid.rar"])
@pytest.mark.parametrize("target", ["zip", "7z"])
def test_rar_real_repacking(client, fixture, target):
    from pathlib import Path

    import rarfile

    from app.converters import capabilities

    if not capabilities()["rar"]:
        pytest.skip("RAR decoder unavailable")
    path = Path(__file__).parent / "fixtures" / "archives" / fixture
    with rarfile.RarFile(path) as archive:
        expected = {
            member.filename: b"" if member.is_dir() else archive.read(member) for member in archive.infolist()
        }
    item = upload(client, "renamed.zip", path.read_bytes())
    assert item["format"] == "rar"
    result, _ = convert(client, item, target)
    if target == "7z":
        other = upload(client, "result.7z", result)
        result, _ = convert(client, other, "zip")
    with zipfile.ZipFile(io.BytesIO(result)) as archive:
        assert {name: archive.read(name) for name in archive.namelist()} == expected


def test_encrypted_rar_rejected(client):
    from pathlib import Path

    path = Path(__file__).parent / "fixtures" / "archives" / "rar3-comment-psw.rar"
    response = client.post("/api/files", files={"file": (path.name, path.read_bytes())})
    assert response.status_code == 422


def test_missing_rar_engine(tmp_path):
    from pathlib import Path

    from app.converters import ConversionError, inspect_file

    path = Path(__file__).parent / "fixtures" / "archives" / "rar3-subdirs.rar"
    with pytest.raises(ConversionError, match="引擎未安装"):
        inspect_file(path, path.name, {"rar": False})


def test_bounded_decompression_and_corrupt_header(tmp_path, monkeypatch):
    from app import archives
    from app.converters import ConversionError

    path = tmp_path / "bomb.gz"
    path.write_bytes(gzip.compress(b"x" * 2000))
    monkeypatch.setattr(archives, "MAX_EXPANDED", 1000)
    with pytest.raises(ConversionError, match="512 MB"):
        archives.inspect_special(path, "gz")
    path = tmp_path / "big.7z"
    with py7zr.SevenZipFile(path, "w") as archive:
        archive.writestr(b"x" * 2000, "big.txt")
    with pytest.raises(ConversionError, match="过大"):
        archives.inspect_special(path, "7z")


def test_duplicate_paths_zip_to_seven_fails(client):
    item = upload(client, "conflict.zip", zip_bytes({"file": b"a", "file/child": b"b"}))
    response = client.post(f"/api/files/{item['id']}/convert", json={"target": "7z"})
    assert response.status_code == 202
    import time

    for _ in range(100):
        job = client.get(f"/api/jobs/{response.json()['id']}").json()
        if job["status"] == "failed":
            break
        time.sleep(0.05)
    assert job["status"] == "failed"
    assert "路径冲突" in job["error"]
