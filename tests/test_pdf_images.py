import hashlib
import io
import time
import zipfile
from contextlib import closing

import pypdfium2 as pdfium
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject, NumberObject

from app import config
from app.main import create_app
from app.pdf_images import parse_pages


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    with TestClient(create_app()) as api:
        yield api


def pdf_bytes(count=3, width=144, height=72, rotation=0):
    writer = PdfWriter()
    for index in range(count):
        page = writer.add_blank_page(width=width, height=height)
        page[NameObject("/Rotate")] = NumberObject(rotation)
        stream = DecodedStreamObject()
        color = ["1 0 0", "0 1 0", "0 0 1"][index % 3]
        stream.set_data(f"{color} rg 0 0 {width} {height} re f".encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def upload(client, filename, content):
    response = client.post("/api/files", files={"file": (filename, content)})
    assert response.status_code == 201, response.text
    return response.json()


def finish(client, response):
    assert response.status_code == 202, response.text
    job = response.json()
    for _ in range(150):
        job = client.get(f"/api/jobs/{job['id']}").json()
        if job["status"] in {"completed", "failed"}:
            break
        time.sleep(0.05)
    assert job["status"] == "completed", job
    result = client.get(job["download_url"])
    assert result.status_code == 200
    return job, result.content


@pytest.mark.parametrize("target", ["png", "jpg", "webp"])
def test_render_page_selection_dimensions_colors_and_copy(client, target):
    data = pdf_bytes()
    item = upload(client, "彩色.pdf", data)
    assert item["page_count"] == 3
    job, result = finish(
        client,
        client.post(f"/api/files/{item['id']}/convert", json={"target": target, "pages": "2", "dpi": 144}),
    )
    assert job["filename"] == f"彩色_pages.{target}"
    assert job["pages"] == [2]
    assert job["result_count"] == 1
    with Image.open(io.BytesIO(result)) as image:
        assert image.size == (288, 144)
        r, g, b = image.convert("RGB").getpixel((100, 50))
        assert g > 240 and r < 10 and b < 10
    assert (
        hashlib.sha256(client.app.state.uploads[item["id"]].path.read_bytes()).digest()
        == hashlib.sha256(data).digest()
    )


def test_multi_page_zip_sorted_unique_and_rotated(client):
    item = upload(client, "pages.pdf", pdf_bytes(rotation=90))
    job, result = finish(
        client,
        client.post(
            f"/api/files/{item['id']}/convert", json={"target": "png", "pages": "3,1-1,3", "dpi": 72}
        ),
    )
    assert job["filename"] == "pages_pages.zip"
    assert job["pages"] == [1, 3] and job["result_count"] == 2
    with zipfile.ZipFile(io.BytesIO(result)) as archive:
        assert archive.namelist() == ["page_0001.png", "page_0003.png"]
        with Image.open(io.BytesIO(archive.read("page_0003.png"))) as image:
            assert image.size == (72, 144)
            assert image.getpixel((30, 30)) == (0, 0, 255)


@pytest.mark.parametrize("pages", ["0", "4", "3-1", "1-4", "1,,2", "one", "../1", "-1"])
def test_bad_page_ranges_rejected_before_job(client, pages):
    item = upload(client, "pages.pdf", pdf_bytes())
    response = client.post(f"/api/files/{item['id']}/convert", json={"target": "png", "pages": pages})
    assert response.status_code == 422
    assert not client.app.state.jobs
    assert not client.app.state.uploads[item["id"]].active


@pytest.mark.parametrize(
    "options", [{"dpi": 71}, {"dpi": 301}, {"dpi": True}, {"quality": 101}, {"unsupported": "value"}]
)
def test_invalid_options_rejected(client, options):
    item = upload(client, "pages.pdf", pdf_bytes())
    response = client.post(f"/api/files/{item['id']}/convert", json={"target": "png", **options})
    assert response.status_code == 422


def test_render_budgets_preflight(client):
    for data in [
        pdf_bytes(width=10000, height=10000),
        pdf_bytes(count=101),
        pdf_bytes(count=20, width=595, height=842),
    ]:
        item = upload(client, "large.pdf", data)
        assert (
            client.post(f"/api/files/{item['id']}/convert", json={"target": "png", "dpi": 300}).status_code
            == 422
        )
    assert not client.app.state.jobs


def image_bytes(color, size, transparent=False):
    out = io.BytesIO()
    Image.new("RGBA" if transparent else "RGB", size, color).save(out, "PNG")
    return out.getvalue()


@pytest.mark.parametrize("layout", ["original", "a4"])
def test_merge_order_aspect_ratio_white_background_and_source_copy(client, layout):
    red = upload(client, "red.png", image_bytes("red", (100, 40)))
    blue = upload(client, "blue.png", image_bytes("blue", (40, 100)))
    transparent = upload(client, "transparent.png", image_bytes((0, 0, 0, 0), (40, 40), True))
    ids = [blue["id"], red["id"], transparent["id"]]
    originals = {key: client.app.state.uploads[key].path.read_bytes() for key in ids}
    job, result = finish(
        client, client.post("/api/images/merge", json={"file_ids": ids, "layout": layout, "dpi": 150})
    )
    assert job["file_ids"] == ids and job["kind"] == "images_to_pdf"
    assert job["filename"] == "images_merged.pdf"
    assert job["source_files"] == [
        {"name": "blue.png", "format": "png"},
        {"name": "red.png", "format": "png"},
        {"name": "transparent.png", "format": "png"},
    ]
    assert job["created_at"] <= job["started_at"] <= job["finished_at"]
    assert job["duration_seconds"] >= 0
    reader = PdfReader(io.BytesIO(result))
    assert len(reader.pages) == 3
    if layout == "original":
        assert float(reader.pages[0].mediabox.width) == pytest.approx(19.2)
        assert float(reader.pages[0].mediabox.height) == pytest.approx(48)
    else:
        assert float(reader.pages[0].mediabox.height) > float(reader.pages[0].mediabox.width)
        assert float(reader.pages[1].mediabox.width) > float(reader.pages[1].mediabox.height)
    with pdfium.PdfDocument(result) as document:
        for index, expected in enumerate([(0, 0, 255), (255, 0, 0), (255, 255, 255)]):
            with (
                closing(document[index]) as page,
                closing(page.render(scale=2)) as bitmap,
                bitmap.to_pil() as image,
            ):
                assert image.convert("RGB").getpixel((image.width // 2, image.height // 2)) == expected
    for key in ids:
        assert client.app.state.uploads[key].path.read_bytes() == originals[key]
        assert not client.app.state.uploads[key].active
    # Removing only the result preserves all uploaded sources.
    assert client.delete(f"/api/jobs/{job['id']}").status_code == 204
    assert client.get(job["download_url"]).status_code == 404
    assert all(key in client.app.state.uploads for key in ids)


def test_merge_validation_and_dependent_result_cleanup(client):
    image = upload(client, "one.png", image_bytes("red", (20, 20)))
    text = upload(client, "one.txt", b"text")
    for body in [
        {"file_ids": []},
        {"file_ids": [image["id"], image["id"]]},
        {"file_ids": [text["id"]]},
        {"file_ids": [image["id"]], "layout": "invalid"},
    ]:
        assert client.post("/api/images/merge", json=body).status_code == 422
    assert client.post("/api/images/merge", json={"file_ids": ["missing"]}).status_code == 404
    two = upload(client, "two.png", image_bytes("blue", (20, 20)))
    job, _ = finish(client, client.post("/api/images/merge", json={"file_ids": [image["id"], two["id"]]}))
    result_path = client.app.state.jobs[job["id"]].result
    assert client.delete(f"/api/files/{two['id']}").status_code == 204
    assert client.get(job["download_url"]).status_code == 404
    assert not result_path.exists()
    assert image["id"] in client.app.state.uploads


def test_range_limit():
    assert parse_pages(" 1, 2-3,2，5 ", 5) == [1, 2, 3, 5]
    with pytest.raises(ValueError):
        parse_pages("", 101)


def test_empty_pdf_has_no_targets(client):
    response = client.post("/api/files", files={"file": ("empty.pdf", pdf_bytes(count=0))})
    assert response.status_code == 422
    assert not client.app.state.uploads


def test_merge_locks_every_source_until_completion(client, monkeypatch):
    import threading

    import app.main as service

    started, release = threading.Event(), threading.Event()
    worker = service.run_worker

    def blocking_worker(*args):
        started.set()
        assert release.wait(5)
        return worker(*args)

    monkeypatch.setattr(service, "run_worker", blocking_worker)
    one = upload(client, "one.png", image_bytes("red", (20, 20)))
    two = upload(client, "two.png", image_bytes("blue", (20, 20)))
    body = {"file_ids": [one["id"], two["id"]]}
    response = client.post("/api/images/merge", json=body)
    job = response.json()
    try:
        assert started.wait(5)
        for item in (one, two):
            assert client.delete(f"/api/files/{item['id']}").status_code == 409
            assert client.post(f"/api/files/{item['id']}/convert", json={"target": "jpg"}).status_code == 409
        assert client.post("/api/images/merge", json=body).status_code == 409
        assert client.delete(f"/api/jobs/{job['id']}").status_code == 409
    finally:
        release.set()
    _, result = finish(client, response)
    assert len(PdfReader(io.BytesIO(result)).pages) == 2
    assert not any(item.active for item in client.app.state.uploads.values())
