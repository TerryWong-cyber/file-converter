import io
import time

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfReader

from app import config
from app.converters import capabilities, command
from tests.test_conversion import convert, upload


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    with TestClient(__import__("app.main", fromlist=["create_app"]).create_app()) as api:
        yield api


def animated(fmt="GIF", loop=2):
    stream = io.BytesIO()
    frames = [Image.new("RGBA", (65, 49), color) for color in ("red", "green", "blue")]
    frames[0].save(stream, fmt, save_all=True, append_images=frames[1:], duration=[100, 200, 300], loop=loop)
    return stream.getvalue()


@pytest.mark.parametrize("loop", [0, 2])
def test_animation_roundtrip(client, loop):
    source = animated(loop=loop)
    item = upload(client, "wrong.png", source)
    assert item["frame_count"] == 3
    webp, _ = convert(client, item, "webp")
    other = upload(client, "animation.webp", webp)
    gif, _ = convert(client, other, "gif")
    for data, expected_loop in ((webp, 0 if loop == 0 else loop + 1), (gif, loop)):
        with Image.open(io.BytesIO(data)) as image:
            assert image.n_frames == 3
            assert image.info["loop"] == expected_loop
            durations = []
            for index in range(3):
                image.seek(index)
                image.load()
                durations.append(image.info["duration"])
            assert durations == [100, 200, 300]
            assert image.convert("RGB").getpixel((20, 20)) == (0, 0, 255)
    assert client.app.state.uploads[item["id"]].path.read_bytes() == source


def test_tiff_pdf_all_frames_and_dimensions(client):
    stream = io.BytesIO()
    frames = [Image.new("RGB", size, color) for size, color in (((80, 40), "red"), ((40, 80), "blue"))]
    frames[0].save(stream, "TIFF", save_all=True, append_images=frames[1:])
    item = upload(client, "scan.tif", stream.getvalue())
    assert item["page_count"] == 2
    pdf, job = convert(client, item, "pdf")
    reader = PdfReader(io.BytesIO(pdf))
    assert job["pages"] == [1, 2]
    assert job["filename"] == "scan_converted.pdf"
    assert [(float(p.mediabox.width), float(p.mediabox.height)) for p in reader.pages] == [(80, 40), (40, 80)]
    import pypdfium2 as pdfium

    with pdfium.PdfDocument(pdf) as document:
        for index, color in enumerate(((255, 0, 0), (0, 0, 255))):
            page = document[index]
            bitmap = page.render(scale=1)
            picture = bitmap.to_pil()
            assert picture.convert("RGB").getpixel((20, 20)) == color
            picture.close()
            bitmap.close()
            page.close()


def test_gif_mp4_single_cycle_odd_size(client, tmp_path):
    caps = capabilities()
    if not caps["gif_mp4"]:
        pytest.skip("H264 unavailable")
    item = upload(client, "animation.gif", animated(loop=0))
    data, _ = convert(client, item, "mp4")
    other = upload(client, "animation.mp4", data)
    assert other["category"] == "video"
    path = tmp_path / "result.mp4"
    path.write_bytes(data)
    result = command([caps["ffmpeg"], "-i", str(path)], allow_failure=True).stderr.decode()
    assert "66x50" in result
    assert "Duration: 00:00:00.60" in result
    assert "Audio:" not in result


def video(tmp_path):
    caps = capabilities()
    if not caps["gif_mp4"]:
        pytest.skip("H264 unavailable")
    path = tmp_path / "clip.mp4"
    command(
        [
            caps["ffmpeg"],
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x90:rate=10:duration=2",
            "-c:v",
            "libx264",
            str(path),
        ]
    )
    return path.read_bytes()


def clip_job(client, item, **options):
    response = client.post(f"/api/files/{item['id']}/convert", json=options)
    assert response.status_code == 202, response.text
    for _ in range(200):
        job = client.get(f"/api/jobs/{response.json()['id']}").json()
        if job["status"] in {"completed", "failed"}:
            return job
        time.sleep(0.05)
    pytest.fail("Job did not finish")


@pytest.mark.parametrize("target", ["gif", "webp"])
def test_video_clip(client, tmp_path, target):
    if target not in capabilities()["animation"]:
        pytest.skip(f"{target} encoder unavailable")
    item = upload(client, "clip.mp4", video(tmp_path))
    assert target in item["targets"]
    job = clip_job(client, item, target=target, start=0.5, duration=1, fps=10, width=80)
    assert job["status"] == "completed", job
    with Image.open(io.BytesIO(client.get(job["download_url"]).content)) as image:
        assert image.size == (80, 45)
        assert image.n_frames == 10
        assert image.info["loop"] == 0
        durations = []
        for index in range(image.n_frames):
            image.seek(index)
            image.load()
            durations.append(image.info["duration"])
        assert sum(durations) == 1000
    failed = clip_job(client, item, target=target, start=10, duration=1)
    assert failed["status"] == "failed"
    assert client.get(f"/api/jobs/{failed['id']}/download").status_code == 409


@pytest.mark.parametrize(
    "options",
    [
        {"duration": 31},
        {"start": -1},
        {"fps": 31},
        {"width": 0},
        {"fps": 1.5},
        {"pages": "1"},
        {"quality": 80},
    ],
)
def test_invalid_clip_options(client, tmp_path, options):
    item = upload(client, "clip.mp4", video(tmp_path))
    response = client.post(f"/api/files/{item['id']}/convert", json={"target": "gif", **options})
    assert response.status_code == 422
    assert not client.app.state.jobs


def test_image_rejects_clip_options(client):
    item = upload(client, "animation.gif", animated())
    assert (
        client.post(f"/api/files/{item['id']}/convert", json={"target": "webp", "start": 1}).status_code
        == 422
    )


def test_multiframe_budget(client, monkeypatch):
    import app.animated_media as module

    monkeypatch.setattr(module, "MAX_TOTAL_PIXELS", 4000)
    response = client.post("/api/files", files={"file": ("too-big.gif", animated())})
    assert response.status_code == 422
    assert not client.app.state.uploads


def test_transparency_disposal_and_one_play(client):
    frames = []
    for x, color in ((0, "red"), (15, "blue")):
        frame = Image.new("RGBA", (30, 20))
        frame.paste(color, (x, 0, x + 15, 20))
        frames.append(frame)
    stream = io.BytesIO()
    frames[0].save(stream, "GIF", save_all=True, append_images=frames[1:], duration=[100, 200], disposal=2)
    source = upload(client, "transparent.gif", stream.getvalue())
    webp, _ = convert(client, source, "webp")
    other = upload(client, "transparent.webp", webp)
    gif, _ = convert(client, other, "gif")
    for data in (webp, gif):
        with Image.open(io.BytesIO(data)) as image:
            image.seek(1)
            rgba = image.convert("RGBA")
            assert rgba.getpixel((5, 5))[3] == 0
            assert rgba.getpixel((20, 5)) == (0, 0, 255, 255)
    with Image.open(io.BytesIO(webp)) as image:
        assert image.info["loop"] == 1
    with Image.open(io.BytesIO(gif)) as image:
        assert "loop" not in image.info
