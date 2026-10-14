import time

import pytest
from fastapi.testclient import TestClient

from app import config
from app.converters import capabilities, command
from app.main import create_app
from app.video_processing import VideoRequest, probe_metadata, validate


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    caps = capabilities()
    if not caps.get("ffmpeg") or "mp4" not in caps["video"] or "m4a" not in caps["audio"]:
        pytest.skip("FFmpeg H.264/AAC encoders required")
    folder = tmp_path_factory.mktemp("video")
    for silent in (False, True):
        path = folder / ("silent.mp4" if silent else "source.mp4")
        args = [
            caps["ffmpeg"],
            "-nostdin",
            "-y",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=960x540:rate=25",
        ]
        if not silent:
            args += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100"]
        args += [
            "-t",
            "2",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "0",
            "-g",
            "25",
            "-pix_fmt",
            "yuv420p",
            "-threads",
            "2",
        ]
        if not silent:
            args += ["-c:a", "aac", "-b:a", "128k"]
        command(args + [str(path)])
    return folder, caps


@pytest.fixture
def client(tmp_path, monkeypatch, media):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    with TestClient(create_app()) as api:
        yield api


def upload(client, media, silent=False):
    data = (media[0] / ("silent.mp4" if silent else "source.mp4")).read_bytes()
    res = client.post("/api/files", files={"file": ("示例.mp4", data)})
    assert res.status_code == 201, res.text
    return res.json(), data


def finish(client, item, options):
    res = client.post(f"/api/files/{item['id']}/video-process", json=options)
    assert res.status_code == 202, res.text
    for _ in range(200):
        job = client.get(f"/api/jobs/{res.json()['id']}").json()
        if job["status"] in {"completed", "failed"}:
            break
        time.sleep(0.05)
    assert job["status"] == "completed", job
    response = client.get(job["download_url"])
    assert response.status_code == 200
    assert response.content == client.app.state.jobs[job["id"]].result.read_bytes()
    return job, client.app.state.jobs[job["id"]].result


def probe(path, caps):
    result = command([caps["ffmpeg"], "-hide_banner", "-i", str(path)], allow_failure=True)
    return result.stderr.decode(errors="replace")


def audio_packets(path, caps):
    return command(
        [
            caps["ffmpeg"],
            "-loglevel",
            "error",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-c:a",
            "copy",
            "-f",
            "adts",
            "-",
        ]
    ).stdout


def frame_hashes(path, caps):
    result = command(
        [caps["ffmpeg"], "-loglevel", "error", "-i", str(path), "-map", "0:V:0", "-an", "-f", "framemd5", "-"]
    )
    return [
        line.split(",")[-1].strip()
        for line in result.stdout.decode().splitlines()
        if line and not line.startswith("#")
    ]


def test_compress_resize_trim_mute_and_immutable_source(client, media):
    item, original = upload(client, media)
    meta = item["video_edit"]
    assert meta["has_audio"] and meta["audio_copy_target"] == "m4a"
    assert (meta["width"], meta["height"]) == (960, 540)
    job, output = finish(
        client,
        item,
        {"target": "mp4", "preset": "small", "resolution": "480p", "start": 0.6, "end": 1.4, "mute": True},
    )
    output_meta = probe_metadata(probe(output, media[1]), media[1], "mp4")
    assert (output_meta["width"], output_meta["height"]) == (854, 480)
    assert not output_meta["has_audio"]
    assert abs(output_meta["duration"] - 0.8) < 0.12
    assert job["size"] < item["size"]
    assert job["kind"] == "video_process" and job["filename"] == "示例_processed.mp4"
    assert client.app.state.uploads[item["id"]].path.read_bytes() == original


def test_fast_mute_preserves_decoded_frames(client, media):
    item, _ = upload(client, media)
    _, output = finish(
        client, item, {"target": "mp4", "encoding": "copy", "resolution": "original", "mute": True}
    )
    assert "Audio:" not in probe(output, media[1])
    assert frame_hashes(output, media[1]) == frame_hashes(media[0] / "source.mp4", media[1])


def test_original_audio_preserves_packets(client, media):
    item, _ = upload(client, media)
    job, output = finish(client, item, {"mode": "audio", "target": "original", "encoding": "copy"})
    assert job["target"] == "m4a" and job["filename"] == "示例_audio.m4a"
    assert job["kind"] == "audio_extract"
    assert "Video:" not in probe(output, media[1])
    assert audio_packets(output, media[1]) == audio_packets(media[0] / "source.mp4", media[1])


@pytest.mark.parametrize("target", ["mp3", "m4a", "wav", "flac", "ogg"])
def test_audio_formats_and_clipping(client, media, target):
    if target not in media[1]["audio"]:
        pytest.skip("audio encoder unavailable")
    item, _ = upload(client, media)
    _, output = finish(client, item, {"mode": "audio", "target": target, "start": 0.5, "end": 1.5})
    text = probe(output, media[1])
    assert "Audio:" in text and "Video:" not in text
    assert "Duration: 00:00:01." in text or "Duration: 00:00:00.99" in text


def test_fast_trim_and_no_upscale(client, media):
    item, _ = upload(client, media)
    _, output = finish(
        client, item, {"target": "mp4", "encoding": "copy", "resolution": "original", "start": 1, "end": 2}
    )
    meta = probe_metadata(probe(output, media[1]), media[1], "mp4")
    assert 0.9 <= meta["duration"] <= 1.2
    _, output = finish(client, item, {"target": "mp4", "resolution": "1080p"})
    meta = probe_metadata(probe(output, media[1]), media[1], "mp4")
    assert (meta["width"], meta["height"]) == (960, 540)


def test_video_without_audio(client, media):
    item, _ = upload(client, media, silent=True)
    assert not item["video_edit"]["has_audio"] and not item["video_edit"]["audio_targets"]
    assert (
        client.post(
            f"/api/files/{item['id']}/video-process", json={"mode": "audio", "target": "mp3"}
        ).status_code
        == 422
    )
    _, output = finish(client, item, {"target": "mp4", "resolution": "original"})
    assert "Audio:" not in probe(output, media[1])


@pytest.mark.parametrize(
    "options",
    [
        {"end": 0.5, "start": 1},
        {"start": 2},
        {"end": 3},
        {"start": -1},
        {"start": True},
        {"end": 0},
        {"resolution": "4k"},
        {"target": "avi"},
        {"target": "mp3"},
        {"preset": "invalid"},
        {"encoding": "copy"},
        {"encoding": "copy", "resolution": "original", "mute": True, "preset": "small"},
        {"encoding": "copy", "resolution": "original", "target": "webm", "mute": True},
        {"mode": "audio", "target": "original"},
        {"mode": "audio", "target": "mp3", "encoding": "copy"},
        {"mode": "audio", "target": "mp3", "mute": True},
        {"mode": "audio", "target": "mp3", "resolution": "480p"},
        {"unexpected": "-vf malicious"},
    ],
)
def test_invalid_requests_never_queue(client, media, options):
    item, _ = upload(client, media)
    response = client.post(f"/api/files/{item['id']}/video-process", json={"target": "mp4", **options})
    assert response.status_code == 422, response.text
    assert not client.app.state.jobs
    assert not client.app.state.uploads[item["id"]].active


def test_nonvideo_and_busy_file(client, media):
    text = client.post("/api/files", files={"file": ("a.txt", b"hello")}).json()
    assert text["video_edit"] is None
    assert client.post(f"/api/files/{text['id']}/video-process", json={}).status_code == 422
    item, _ = upload(client, media)
    client.app.state.uploads[item["id"]].active = True
    assert client.post(f"/api/files/{item['id']}/video-process", json={}).status_code == 409
    client.app.state.uploads[item["id"]].active = False


def test_cover_art_unknown_duration_and_missing_encoder():
    caps = {"video": ["mp4"], "audio": ["m4a"]}
    text = """Duration: N/A
    Stream #0:0: Video: mjpeg, 600x600 (attached pic)
    Stream #0:1: Video: h264, 1920x1080 [SAR 1:1 DAR 16:9]
    Stream #0:2: Audio: aac (LC), 44100 Hz"""
    meta = probe_metadata(text, caps, "mp4")
    assert meta["width"] == 1920 and meta["duration"] is None
    assert (
        validate(
            VideoRequest(mode="audio", target="original", encoding="copy"),
            meta,
            {"video": [], "audio": []},
            "mp4",
        )
        == "m4a"
    )
    from app.converters import ConversionError

    with pytest.raises(ConversionError):
        validate(VideoRequest(), meta, {"video": [], "audio": []}, "mp4")


def test_quality_presets_and_webm(client, media):
    item, _ = upload(client, media)
    high, _ = finish(client, item, {"target": "mp4", "resolution": "original", "preset": "quality"})
    low, _ = finish(client, item, {"target": "mp4", "resolution": "original", "preset": "small"})
    assert low["size"] < high["size"]
    if "webm" in media[1]["video"]:
        _, output = finish(client, item, {"target": "webm", "start": 0.2, "end": 0.8})
        meta = probe_metadata(probe(output, media[1]), media[1], "webm")
        assert meta["has_audio"] and meta["width"] == 960
        assert abs(meta["duration"] - 0.6) < 0.15


def test_portrait_and_non_square_pixels(client, media, tmp_path):
    source = tmp_path / "portrait.mp4"
    command(
        [
            media[1]["ffmpeg"],
            "-y",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=540x960:rate=10",
            "-t",
            "0.5",
            "-vf",
            "setsar=2",
            "-c:v",
            "libx264",
            "-threads",
            "2",
            str(source),
        ]
    )
    item = client.post("/api/files", files={"file": ("portrait.mp4", source.read_bytes())}).json()
    assert item["video_edit"]["sample_aspect_ratio"] == 2
    _, output = finish(client, item, {"target": "mp4", "resolution": "480p"})
    meta = probe_metadata(probe(output, media[1]), media[1], "mp4")
    assert meta["width"] == 854 and meta["height"] == 758 and meta["sample_aspect_ratio"] == 1


def test_silent_portrait_keeps_proportions(client, media, tmp_path):
    source = tmp_path / "portrait.mp4"
    command(
        [
            media[1]["ffmpeg"],
            "-y",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=540x960:rate=10",
            "-t",
            "0.5",
            "-c:v",
            "libx264",
            "-threads",
            "2",
            str(source),
        ]
    )
    item = client.post("/api/files", files={"file": ("portrait.mp4", source.read_bytes())}).json()
    _, output = finish(client, item, {"target": "mp4", "resolution": "480p"})
    meta = probe_metadata(probe(output, media[1]), media[1], "mp4")
    assert meta["width"] == 480 and meta["height"] == 854
