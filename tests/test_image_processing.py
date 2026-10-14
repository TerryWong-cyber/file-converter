import io
import time

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import config
from app.main import create_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    with TestClient(create_app()) as api:
        yield api


def picture(client, fmt="PNG", size=(80, 40), exif=None):
    image = Image.new("RGBA", size, (0, 0, 0, 0))
    for x in range(size[0] // 2):
        for y in range(size[1]):
            image.putpixel((x, y), (255, 0, 0, 255))
    buffer = io.BytesIO()
    if fmt == "JPEG":
        image = image.convert("RGB")
    image.save(buffer, fmt, **({"exif": exif} if exif else {}))
    data = buffer.getvalue()
    res = client.post("/api/files", files={"file": ("sample." + fmt.lower(), data)})
    assert res.status_code == 201, res.text
    return res.json(), data


def finish(client, item, options):
    res = client.post(f"/api/files/{item['id']}/image-process", json=options)
    assert res.status_code == 202, res.text
    for _ in range(150):
        job = client.get(f"/api/jobs/{res.json()['id']}").json()
        if job["status"] in {"completed", "failed"}:
            break
        time.sleep(0.05)
    assert job["status"] == "completed", job
    response = client.get(job["download_url"])
    assert response.status_code == 200
    return job, Image.open(io.BytesIO(response.content))


def test_same_format_composition_and_source_unchanged(client):
    item, original = picture(client)
    assert item["image_edit"]["width"] == 80
    assert item["image_edit"]["height"] == 40
    job, output = finish(client, item, {"target": "png", "crop": {"x": 20, "y": 0, "width": 40, "height": 20}, "rotate": 90, "flip_vertical": True, "width": 10})
    assert job["kind"] == "image_process"
    assert job["filename"] == "sample_processed.png"
    assert output.size == (10, 20)
    assert output.getpixel((5, 16)) == (255, 0, 0, 255)
    assert output.getpixel((5, 3))[3] == 0
    assert client.app.state.uploads[item["id"]].path.read_bytes() == original


def test_orientation_preview_and_removed_metadata(client):
    exif = Image.Exif()
    exif[274] = 6
    exif[315] = "camera owner"
    item, _ = picture(client, "JPEG", exif=exif)
    assert (item["image_edit"]["width"], item["image_edit"]["height"]) == (40, 80)
    res = client.get(f"/api/files/{item['id']}/image-preview")
    assert res.status_code == 200
    assert Image.open(io.BytesIO(res.content)).size == (40, 80)
    _, out = finish(client, item, {"target": "jpg"})
    assert out.size == (40, 80)
    assert not out.getexif()


def test_contain_stretch_and_white_background(client):
    item, _ = picture(client)
    _, out = finish(client, item, {"target": "png", "width": 20, "height": 20})
    assert out.size == (20, 10)
    _, out = finish(client, item, {"target": "png", "width": 160})
    assert out.size == (80, 40)
    _, out = finish(client, item, {"target": "jpg", "width": 20, "height": 20, "resize_mode": "stretch"})
    assert out.size == (20, 20)
    assert min(out.getpixel((18, 10))) > 240
    _, out = finish(client, item, {"target": "webp", "width": 160, "allow_upscale": True})
    assert out.size == (160, 80)


@pytest.mark.parametrize("options", [
    {"crop": {"x": 79, "y": 0, "width": 2, "height": 1}},
    {"crop": {"x": -1, "y": 0, "width": 2, "height": 1}},
    {"crop": {"x": 0, "y": 0, "width": 0, "height": 1}},
    {"width": 20000, "height": 20000, "resize_mode": "stretch", "allow_upscale": True},
    {"width": 160, "height": 80, "resize_mode": "stretch"},
    {"width": 20, "resize_mode": "stretch"},
    {"width": 1.5}, {"width": True}, {"quality": 0}, {"rotate": 45}, {"target": "svg"}, {"unexpected": 1},
])
def test_invalid_parameters_do_not_queue(client, options):
    item, _ = picture(client)
    res = client.post(f"/api/files/{item['id']}/image-process", json={"target": "png", **options})
    assert res.status_code == 422, res.text
    assert not client.app.state.jobs
    assert not client.app.state.uploads[item["id"]].active


def test_multiframe_and_nonimage_rejected(client):
    stream = io.BytesIO()
    Image.new("RGB", (10, 10), "red").save(stream, "GIF", save_all=True, append_images=[Image.new("RGB", (10, 10), "blue")])
    for name, data in [("animated.gif", stream.getvalue()), ("text.txt", b"hello")]:
        item = client.post("/api/files", files={"file": (name, data)}).json()
        assert item["image_edit"] is None
        assert client.post(f"/api/files/{item['id']}/image-process", json={"target": "png"}).status_code == 422
        assert client.get(f"/api/files/{item['id']}/image-preview").status_code == 422


def test_quality_affects_real_encoded_size(client):
    image = Image.effect_noise((256, 256), 80).convert("RGB")
    stream = io.BytesIO()
    image.save(stream, "PNG")
    item = client.post("/api/files", files={"file": ("noise.png", stream.getvalue())}).json()
    low, _ = finish(client, item, {"target": "jpg", "quality": 25})
    high, _ = finish(client, item, {"target": "jpg", "quality": 95})
    assert low["size"] < high["size"]
