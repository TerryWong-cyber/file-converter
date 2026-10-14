import io
import sys
import zipfile

import py7zr
import pytest
import rarfile
from fastapi.testclient import TestClient

from app import config
from app.converters import ConversionError, rar_encoder_path
from app.main import create_app
from tests.test_conversion import convert, upload, zip_bytes


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    with TestClient(create_app()) as api:
        yield api


@pytest.fixture
def encoder():
    path = rar_encoder_path()
    if not path:
        pytest.skip("Official RAR encoder is not configured")
    return path


def test_disabled_targets_and_capability(tmp_path, monkeypatch):
    import app.converters as module

    monkeypatch.setattr(module, "rar_encoder_path", lambda: None)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    with TestClient(create_app()) as client:
        caps = client.get("/api/capabilities").json()
        assert caps["archive_options"]["rar_output"] is False
        assert caps["archive_options"]["rar_output_sources"] == []
        assert caps["engines"]["rar_output"] is False
        item = upload(client, "source.zip", zip_bytes({"hello.txt": b"hello"}))
        assert "rar" not in item["targets"]
        assert client.post(f"/api/files/{item['id']}/convert", json={"target": "rar"}).status_code == 422


@pytest.mark.parametrize("banner", ["UNRAR 7.23", "7-Zip 24.09", "RAR 4.20", "RAR 7.23"])
def test_encoder_probe_validates_banner_and_explicit_path(tmp_path, monkeypatch, banner):
    path = tmp_path / "encoder with spaces"
    path.write_text(f"#!{sys.executable}\nprint({banner!r})\n")
    path.chmod(0o700)
    monkeypatch.setenv("CONVERTER_RAR", str(path))
    assert rar_encoder_path() == (str(path.resolve()) if banner == "RAR 7.23" else None)


def test_bad_configuration_does_not_fall_back(monkeypatch):
    monkeypatch.setenv("CONVERTER_RAR", "/does/not/exist/rar")
    assert rar_encoder_path() is None


def test_probe_timeout_hides_encoder(monkeypatch):
    import app.converters as module

    monkeypatch.setenv("CONVERTER_RAR", sys.executable)

    def timeout(*args, **kwargs):
        raise ConversionError("timeout")

    monkeypatch.setattr(module, "command", timeout)
    assert rar_encoder_path() is None


@pytest.mark.parametrize("source_format", ["zip", "7z"])
def test_real_rar_roundtrip(client, tmp_path, encoder, source_format):
    files = {
        "目录/你好.txt": "完整内容".encode(),
        "nested/data.bin": bytes(range(256)),
        "empty/": b"",
        ".hidden": b"hidden",
        "-switch": b"literal option",
        "@list": b"literal list",
        "filename with spaces.txt": b"spaces",
    }
    if source_format == "zip":
        data = zip_bytes(files)
    else:
        path = tmp_path / "source.7z"
        with py7zr.SevenZipFile(path, "w") as archive:
            for name, payload in files.items():
                if name.endswith("/"):
                    directory = tmp_path / "empty-source"
                    directory.mkdir(exist_ok=True)
                    archive.write(directory, arcname=name.rstrip("/"))
                else:
                    archive.writestr(payload, name)
        data = path.read_bytes()
    item = upload(client, "source." + source_format, data)
    assert "rar" in item["targets"]
    rar, job = convert(client, item, "rar")
    assert rar.startswith(b"Rar!\x1a\x07\x01\x00")
    assert job["filename"] == "source_converted.rar"
    path = tmp_path / "converted.rar"
    path.write_bytes(rar)
    with rarfile.RarFile(path) as archive:
        actual = {m.filename: b"" if m.is_dir() else archive.read(m) for m in archive.infolist()}
        assert not archive.needs_password()
        for name, payload in files.items():
            assert actual[name] == payload
    assert client.app.state.uploads[item["id"]].path.read_bytes() == data
    # Only the result and worker contract files survive, extracted payloads are gone.
    work = client.app.state.jobs[job["id"]].result.parent
    assert not any(p.is_dir() for p in work.iterdir())
    other = upload(client, "result.rar", rar)
    back, _ = convert(client, other, "zip")
    with zipfile.ZipFile(io.BytesIO(back)) as archive:
        for name, payload in files.items():
            assert archive.read(name) == payload


def test_enabled_metadata_and_source_scope(client, encoder):
    caps = client.get("/api/capabilities").json()
    assert caps["engines"]["rar_output"]
    assert caps["archive_options"]["rar_output_sources"] == ["zip", "7z"]
    item = upload(client, "notes.txt", b"hello")
    assert "rar" not in item["targets"]


def test_encoder_failure_leaves_no_working_payload(tmp_path, monkeypatch):
    from app.archives import repack

    source = tmp_path / "source.zip"
    source.write_bytes(zip_bytes({"file.txt": b"payload"}))
    path = tmp_path / "failed-encoder"
    path.write_text(f"#!{sys.executable}\nraise SystemExit(2)\n")
    path.chmod(0o700)
    with pytest.raises(ConversionError):
        repack(source, tmp_path / "result.rar", "zip", "rar", str(path))
    assert not any(p.is_dir() for p in tmp_path.iterdir())


def test_rar_limits_ignore_profiles_and_use_safe_arguments(tmp_path, monkeypatch):
    import app.archives as module

    source = tmp_path / "source.zip"
    source.write_bytes(zip_bytes({"-danger": b"hello", "@input": b"safe"}))
    calls = []

    def stop(args, **kwargs):
        calls.append((args, kwargs))
        assert (kwargs["cwd"] / "-danger").read_bytes() == b"hello"
        assert (kwargs["cwd"] / "@input").read_bytes() == b"safe"
        raise ConversionError("stop before executing")

    monkeypatch.setattr(module, "command", stop)
    with pytest.raises(ConversionError):
        module.repack(source, tmp_path / "result.rar", "zip", "rar", "/configured/rar")
    args, kwargs = calls[0]
    assert all(s in args for s in ("-cfg-", "-m3", "-md32m", "-mt2", "-s-", "--"))
    assert args[-1] == "*"
    assert "-danger" not in args and "@input" not in args
    assert kwargs["output_limit"] == tmp_path / "result.rar"
    assert not any(p.is_dir() for p in tmp_path.iterdir())


def test_worker_timeout_kills_descendants(tmp_path):
    import os
    import time

    from app.converters import command

    if not hasattr(os, "killpg"):
        pytest.skip("Process-group cleanup is tested on POSIX deployments")
    marker = tmp_path / "orphan-wrote-output"
    pid_file = tmp_path / "child-started"
    child = f"import time,pathlib; time.sleep(1.5); pathlib.Path({str(marker)!r}).write_text('alive')"
    parent = (
        "import subprocess,sys,time,pathlib; "
        f"process=subprocess.Popen([sys.executable,'-c',{child!r}]); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(process.pid)); time.sleep(20)"
    )
    with pytest.raises(ConversionError, match="超时"):
        command([sys.executable, "-c", parent], timeout=0.5, kill_group=True)
    assert pid_file.exists()
    time.sleep(1.6)
    assert not marker.exists()
