import hashlib
import io
import tarfile
import time
import wave
import zipfile

import pytest
from docx import Document
from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfReader

from app import config
from app.converters import capabilities, command, ffmpeg_path
from app.main import create_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    with TestClient(create_app()) as api:
        yield api


def upload(client, name, data):
    response = client.post("/api/files", files={"file": (name, data)})
    assert response.status_code == 201, response.text
    return response.json()


def convert(client, item, target):
    response = client.post(f"/api/files/{item['id']}/convert", json={"target": target})
    assert response.status_code == 202, response.text
    job = response.json()
    for _ in range(200):
        job = client.get(f"/api/jobs/{job['id']}").json()
        if job["status"] in {"completed", "failed"}:
            break
        time.sleep(0.05)
    assert job["status"] == "completed", job
    result = client.get(job["download_url"])
    assert result.status_code == 200
    assert "attachment" in result.headers["content-disposition"]
    return result.content, job


def png():
    stream = io.BytesIO()
    Image.new("RGBA", (21, 17), (0, 0, 0, 0)).save(stream, "PNG")
    return stream.getvalue()


def test_image_is_decoded_not_renamed_and_source_unchanged(client):
    source = png()
    item = upload(client, "misleading.jpg", source)
    assert item["format"] == "png"
    assert "png" not in item["targets"]
    for target in ["jpg", "webp", "bmp", "gif", "tiff"]:
        data, _ = convert(client, item, target)
        with Image.open(io.BytesIO(data)) as picture:
            assert picture.size == (21, 17)
            if target == "jpg":
                assert picture.getpixel((0, 0)) == (255, 255, 255)
    pdf, _ = convert(client, item, "pdf")
    assert len(PdfReader(io.BytesIO(pdf)).pages) == 1
    source_path = client.app.state.uploads[item["id"]].path
    assert hashlib.sha256(source_path.read_bytes()).digest() == hashlib.sha256(source).digest()


def test_text_docx_html_pdf(client):
    text = "Hello converter\n你好，格式转换。\n<script>alert(1)</script>"
    item = upload(client, "notes.txt", text.encode())
    docx_data, _ = convert(client, item, "docx")
    doc = Document(io.BytesIO(docx_data))
    assert "你好，格式转换。" in "\n".join(p.text for p in doc.paragraphs)
    html_data, _ = convert(client, item, "html")
    assert b"&lt;script&gt;" in html_data
    pdf_data, _ = convert(client, item, "pdf")
    assert pdf_data.startswith(b"%PDF-")
    assert "Hello converter" in PdfReader(io.BytesIO(pdf_data)).pages[0].extract_text()
    doc_item = upload(client, "notes.docx", docx_data)
    txt_data, _ = convert(client, doc_item, "txt")
    assert "你好，格式转换。" in txt_data.decode()
    pdf_item = upload(client, "notes.pdf", pdf_data)
    assert pdf_item["targets"] == ["txt", "png", "jpg", "webp", "gz", "bz2", "xz"]
    pdf_text, _ = convert(client, pdf_item, "txt")
    assert b"Hello converter" in pdf_text


def test_markdown_html_strip_scripts(client):
    item = upload(client, "notes.md", b"# Heading\n\n**Bold**\n<script>secret()</script>")
    result, _ = convert(client, item, "txt")
    assert b"Heading" in result and b"**" not in result and b"secret()" not in result


def zip_bytes(entries):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for name, value in entries.items():
            archive.writestr(name, value)
    return data.getvalue()


def test_archive_repacking_preserves_members(client):
    payload = {"folder/hello.txt": "你好".encode(), "empty/": b"", "data.bin": bytes(range(256))}
    item = upload(client, "archive.zip", zip_bytes(payload))
    for target in ("tar", "tar.gz", "tar.bz2", "tar.xz"):
        result, _ = convert(client, item, target)
        with tarfile.open(fileobj=io.BytesIO(result)) as archive:
            assert archive.extractfile("folder/hello.txt").read() == payload["folder/hello.txt"]
            assert archive.extractfile("data.bin").read() == payload["data.bin"]
            assert archive.getmember("empty").isdir()
        new_item = upload(client, "converted." + target, result)
        back, _ = convert(client, new_item, "zip")
        with zipfile.ZipFile(io.BytesIO(back)) as archive:
            assert archive.read("data.bin") == payload["data.bin"]


@pytest.mark.parametrize("name", ["../escape.txt", "/absolute.txt", "C:\\evil.txt"])
def test_unsafe_archives_rejected(client, name):
    response = client.post("/api/files", files={"file": ("attack.zip", zip_bytes({name: b"bad"}))})
    assert response.status_code == 422
    assert not client.app.state.uploads


def test_tar_symlink_rejected(client):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        link = tarfile.TarInfo("link")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        archive.addfile(link)
    response = client.post("/api/files", files={"file": ("links.tar", stream.getvalue())})
    assert response.status_code == 422


def test_limits_invalid_targets_empty_and_binary(client, monkeypatch):
    monkeypatch.setitem(config.LIMITS, "image", 20)
    response = client.post("/api/files", files={"file": ("too-big.png", png())})
    assert response.status_code == 413
    for name, data in [
        ("empty.txt", b""),
        ("fake.png", b"not an image"),
        ("binary.txt", b"abc\x00bad"),
        ("fake.html", b"plain text"),
    ]:
        assert client.post("/api/files", files={"file": (name, data)}).status_code == 422
    item = upload(client, "valid.txt", b"hello")
    assert client.post(f"/api/files/{item['id']}/convert", json={"target": "mp4"}).status_code == 422
    assert client.post(f"/api/files/{item['id']}/convert", json={"target": "../../png"}).status_code == 422


def test_delete_expiry_download_and_health(client):
    assert client.get("/api/health").json()["status"] == "ok"
    assert len(client.get("/api/capabilities").json()["categories"]) == 6
    item = upload(client, "valid.txt", b"hello")
    _, job = convert(client, item, "html")
    assert client.delete(f"/api/files/{item['id']}").status_code == 204
    assert client.get(job["download_url"]).status_code == 404
    expired = upload(client, "expire.txt", b"hello")
    client.app.state.uploads[expired["id"]].expires = 0
    assert client.post(f"/api/files/{expired['id']}/convert", json={"target": "html"}).status_code == 404


def test_audio_real_reencoding(client, tmp_path):
    if not ffmpeg_path():
        pytest.skip("FFmpeg unavailable")
    stream = io.BytesIO()
    with wave.open(stream, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\x00\x00" * 16000)
    item = upload(client, "sample.wav", stream.getvalue())
    assert item["category"] == "audio"
    for target in capabilities()["audio"]:
        if target == "wav":
            continue
        data, _ = convert(client, item, target)
        assert data and data != stream.getvalue()
        other = upload(client, "result." + target, data)
        assert other["category"] == "audio"


def test_video_reencoding_and_audio_extraction(client, tmp_path):
    ffmpeg = ffmpeg_path()
    if not ffmpeg or "mp4" not in capabilities()["video"]:
        pytest.skip("H264 encoder unavailable")
    source = tmp_path / "sample.mp4"
    command(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=64x48:d=0.5",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=0.5",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            "-shortest",
            str(source),
        ]
    )
    item = upload(client, "video.mp4", source.read_bytes())
    assert item["category"] == "video"
    for target in item["targets"]:
        data, job = convert(client, item, target)
        new_item = upload(client, "result." + target, data)
        assert new_item["category"] == (
            "archive"
            if target in {"gz", "bz2", "xz"}
            else "image"
            if target in {"gif", "webp"}
            else "video"
            if target in capabilities()["video"]
            else "audio"
        )
        assert client.delete(f"/api/jobs/{job['id']}").status_code == 204


def test_media_container_detection_ignores_wrong_suffix(client):
    if not ffmpeg_path():
        pytest.skip("FFmpeg unavailable")
    stream = io.BytesIO()
    with wave.open(stream, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\x00\x00" * 1600)
    item = upload(client, "renamed.mp4", stream.getvalue())
    assert item["category"] == "audio"
    assert item["format"] == "wav"
    assert "wav" not in item["targets"]


def test_download_alias_filename_keeps_stem(client):
    stream = io.BytesIO()
    Image.new("RGB", (10, 10)).save(stream, "JPEG")
    item = upload(client, "my-photo.jpeg", stream.getvalue())
    _, job = convert(client, item, "png")
    assert job["filename"] == "my-photo_converted.png"


def test_multipart_body_limit_rejects_before_spooling(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    for category in config.LIMITS:
        monkeypatch.setitem(config.LIMITS, category, 64)
    with TestClient(create_app()) as client:
        response = client.post("/api/files", files={"file": ("large.txt", b"x" * (config.MIB + 1000))})
        assert response.status_code == 413
        assert not client.app.state.uploads


def test_active_file_cannot_be_reconverted_or_deleted(client, monkeypatch):
    import threading

    import app.main as service

    started, release = threading.Event(), threading.Event()
    original = service.convert

    def blocking_convert(*args):
        started.set()
        assert release.wait(5)
        return original(*args)

    monkeypatch.setattr(service, "convert", blocking_convert)
    item = upload(client, "working.txt", b"hello")
    job = client.post(f"/api/files/{item['id']}/convert", json={"target": "html"}).json()
    try:
        assert started.wait(5)
        assert client.delete(f"/api/files/{item['id']}").status_code == 409
        assert client.post(f"/api/files/{item['id']}/convert", json={"target": "pdf"}).status_code == 409
        assert client.get(f"/api/jobs/{job['id']}/download").status_code == 409
    finally:
        release.set()
    for _ in range(100):
        status = client.get(f"/api/jobs/{job['id']}").json()["status"]
        if status == "completed":
            break
        time.sleep(0.02)
    assert status == "completed"
    assert client.delete(f"/api/files/{item['id']}").status_code == 204


def test_office_engine_when_installed(client):
    if not capabilities()["libreoffice"]:
        pytest.skip("LibreOffice unavailable; rich Office integration not verified in this environment")
    stream = io.BytesIO()
    document = Document()
    document.add_heading("Office Conversion", 0)
    document.add_paragraph("Hello rich document")
    document.save(stream)
    item = upload(client, "rich.docx", stream.getvalue())
    assert "odt" in item["targets"]
    pdf, _ = convert(client, item, "pdf")
    assert "Hello rich document" in PdfReader(io.BytesIO(pdf)).pages[0].extract_text()
    odt, _ = convert(client, item, "odt")
    with zipfile.ZipFile(io.BytesIO(odt)) as archive:
        assert archive.read("mimetype") == b"application/vnd.oasis.opendocument.text"


def test_spreadsheet_engine_when_installed(client):
    if not capabilities()["libreoffice"]:
        pytest.skip("LibreOffice unavailable")
    from openpyxl import Workbook, load_workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Product", "Quantity"])
    sheet.append(["Widget", 3])
    stream = io.BytesIO()
    workbook.save(stream)
    item = upload(client, "table.xlsx", stream.getvalue())
    assert item["category"] == "document"
    assert "csv" in item["targets"] and "docx" not in item["targets"]
    csv_data, _ = convert(client, item, "csv")
    assert "Widget,3" in csv_data.decode("utf-8-sig")
    ods, _ = convert(client, item, "ods")
    with zipfile.ZipFile(io.BytesIO(ods)) as archive:
        assert b"spreadsheet" in archive.read("mimetype")
    pdf, _ = convert(client, item, "pdf")
    assert "Widget" in PdfReader(io.BytesIO(pdf)).pages[0].extract_text()
    # Round-trip through a different Office format, preserving cell values.
    other = upload(client, "table.ods", ods)
    xlsx, _ = convert(client, other, "xlsx")
    assert load_workbook(io.BytesIO(xlsx)).active["B2"].value == 3


def test_presentation_engine_when_installed(client):
    if not capabilities()["libreoffice"]:
        pytest.skip("LibreOffice unavailable")
    from pptx import Presentation

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    slide.shapes.title.text = "Real presentation conversion"
    slide.placeholders[1].text = "Keep this content"
    stream = io.BytesIO()
    deck.save(stream)
    item = upload(client, "slides.pptx", stream.getvalue())
    assert "odp" in item["targets"] and "xlsx" not in item["targets"]
    pdf, _ = convert(client, item, "pdf")
    assert "Keep this content" in PdfReader(io.BytesIO(pdf)).pages[0].extract_text()
    odp, _ = convert(client, item, "odp")
    with zipfile.ZipFile(io.BytesIO(odp)) as archive:
        assert b"presentation" in archive.read("mimetype")


def test_job_reports_detected_source_and_server_timing(client):
    item = upload(client, "source-misnamed.jpg", png())
    before = time.time()
    _, job = convert(client, item, "webp")
    after = time.time()
    assert job["source_files"] == [{"name": "source-misnamed.jpg", "format": "png"}]
    assert before <= job["created_at"] <= job["started_at"] <= job["finished_at"] <= after
    assert 0 <= job["duration_seconds"] <= after - before
    # Re-reading the result must retain its original completion time and provenance.
    stored = client.get(f"/api/jobs/{job['id']}").json()
    assert stored["finished_at"] == job["finished_at"]
    assert stored["duration_seconds"] == job["duration_seconds"]
    assert stored["source_files"] == job["source_files"]
