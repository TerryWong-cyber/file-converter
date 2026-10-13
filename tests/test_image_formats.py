import hashlib
import io

import pytest
from fastapi.testclient import TestClient
from PIL import Image, features
from pypdf import PdfReader

from app import config
from app.main import create_app
from tests.test_conversion import convert, png, upload


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    with TestClient(create_app()) as api:
        yield api


@pytest.mark.parametrize("suffix", ["heic", "heif", "png"])
def test_heif_real_decoding(client, suffix):
    stream = io.BytesIO()
    Image.new("RGB", (48, 32), (220, 40, 20)).save(stream, "HEIF", quality=95)
    source = stream.getvalue()
    item = upload(client, "photo." + suffix, source)
    assert item["format"] == "heif"
    assert not {"heic", "heif", "svg"}.intersection(item["targets"])
    for target in ("jpg", "png", "webp"):
        result, _ = convert(client, item, target)
        with Image.open(io.BytesIO(result)) as image:
            assert image.size == (48, 32)
            r, g, b = image.convert("RGB").getpixel((20, 20))
            assert r > 190 and g < 70 and b < 60
    stored = client.app.state.uploads[item["id"]].path.read_bytes()
    assert hashlib.sha256(stored).digest() == hashlib.sha256(source).digest()


@pytest.mark.parametrize("source_format", ["PNG", "JPEG", "WEBP"])
def test_avif_both_directions(client, source_format):
    assert features.check("avif"), "AVIF support is required in the installed Pillow build"
    stream = io.BytesIO()
    Image.new("RGB", (32, 24), (20, 180, 60)).save(stream, source_format)
    item = upload(client, "photo." + source_format.lower(), stream.getvalue())
    result, _ = convert(client, item, "avif")
    other = upload(client, "misleading.png", result)
    assert other["format"] == "avif" and "avif" not in other["targets"]
    for target in ("png", "jpg", "webp"):
        data, _ = convert(client, other, target)
        with Image.open(io.BytesIO(data)) as image:
            assert image.size == (32, 24)
            assert image.convert("RGB").getpixel((10, 10))[1] > 150


def test_avif_alpha(client):
    item = upload(client, "transparent.png", png())
    data, _ = convert(client, item, "avif")
    with Image.open(io.BytesIO(data)) as image:
        assert image.convert("RGBA").getpixel((0, 0))[3] == 0


@pytest.mark.parametrize("dimensions", [(10, 5), (600, 300), (256, 256)])
def test_ico_contains_all_sizes_and_preserves_aspect(client, dimensions):
    stream = io.BytesIO()
    Image.new("RGBA", dimensions, (255, 0, 0, 255)).save(stream, "PNG")
    item = upload(client, "icon.png", stream.getvalue())
    data, job = convert(client, item, "ico")
    assert job["filename"] == "icon_converted.ico"
    with Image.open(io.BytesIO(data)) as image:
        sizes = {(s, s) for s in (16, 24, 32, 48, 64, 128, 256)}
        assert image.ico.sizes() == sizes
        for size in sizes:
            frame = image.ico.getimage(size).convert("RGBA")
            assert frame.getpixel((size[0] // 2, size[1] // 2)) == (255, 0, 0, 255)
            if dimensions[0] != dimensions[1]:
                assert frame.getpixel((0, 0))[3] == 0


def test_svg_real_png_and_vector_pdf(client):
    source = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 80 40"><rect width="40" height="40" fill="red"/></svg>'
    item = upload(client, "drawing.txt", source)
    assert item["format"] == "svg" and item["targets"] == ["png", "pdf", "gz", "bz2", "xz"]
    assert client.post("/api/images/merge", json={"file_ids": [item["id"]]}).status_code == 422
    data, _ = convert(client, item, "png")
    with Image.open(io.BytesIO(data)) as image:
        assert image.size == (80, 40)
        assert image.convert("RGBA").getpixel((10, 10)) == (255, 0, 0, 255)
        assert image.convert("RGBA").getpixel((60, 10))[3] == 0
    pdf, _ = convert(client, item, "pdf")
    page = PdfReader(io.BytesIO(pdf)).pages[0]
    assert float(page.mediabox.width) == 60
    assert float(page.mediabox.height) == 30
    assert not page.images  # Vector paths remain vector paths.


@pytest.mark.parametrize(
    "body",
    [
        '<image href="file:///etc/passwd"/>',
        '<image href="https://example.com/private.png"/>',
        '<image href="data:image/png;base64,abcd"/>',
        '<style>@import url("https://example.com/style.css");</style>',
    ],
)
def test_svg_resource_access_is_rejected(client, body):
    data = f'<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20">{body}</svg>'.encode()
    response = client.post("/api/files", files={"file": ("unsafe.svg", data)})
    assert response.status_code == 422, response.text
    assert not client.app.state.uploads


@pytest.mark.parametrize(
    "data",
    [
        b'<svg width="100000" height="100000"/>',
        b'<svg width="0" height="0"/>',
        b"<svg><broken>",
        b'<!DOCTYPE svg [<!ENTITY x SYSTEM "file:///etc/passwd">]><svg width="20" height="20">&x;</svg>',
    ],
)
def test_invalid_svg_rejected(client, data):
    assert client.post("/api/files", files={"file": ("bad.svg", data)}).status_code == 422


def test_image_capabilities(client):
    caps = client.get("/api/capabilities").json()
    formats = next(c["formats"] for c in caps["categories"] if c["id"] == "image")
    assert {"heic", "heif", "avif", "svg", "ico"} <= set(formats)
    assert caps["ico_sizes"] == [16, 24, 32, 48, 64, 128, 256]
