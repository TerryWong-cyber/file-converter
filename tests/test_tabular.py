import csv
import io
import json
import time
import zipfile

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from app import config
from app.converters import ConversionError, inspect_file
from app.main import create_app
from app.tabular import convert_table, read_tables


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    with TestClient(create_app()) as api:
        yield api


def upload(client, name, data):
    response = client.post("/api/files", files={"file": (name, data)})
    assert response.status_code == 201, response.text
    return response.json()


def finish(client, item, target, **options):
    response = client.post(f"/api/files/{item['id']}/convert", json={"target": target, **options})
    assert response.status_code == 202, response.text
    job = response.json()
    for _ in range(200):
        job = client.get(f"/api/jobs/{job['id']}").json()
        if job["status"] in {"completed", "failed"}:
            break
        time.sleep(0.02)
    assert job["status"] == "completed", job
    return job, client.get(job["download_url"]).content


def workbook(formula=False):
    book = Workbook()
    sheet = book.active
    sheet.title = "销售"
    sheet.append(["编号", "金额"])
    sheet.append(["001", "=1+2" if formula else 3])
    other = book.create_sheet("成本")
    other.append(["名称", "金额"])
    other.append(["苹果", 2])
    stream = io.BytesIO()
    book.save(stream)
    return stream.getvalue()


@pytest.mark.parametrize("fmt,delimiter", [("csv", ","), ("tsv", "\t")])
def test_delimited_to_xlsx_preserves_text_and_quotes(client, fmt, delimiter):
    stream = io.StringIO(newline="")
    csv.writer(stream, delimiter=delimiter).writerows(
        [
            ["编号", "备注", "公式"],
            ["000123", '中文,制表\t引号"\n第二行', "=1+2"],
        ]
    )
    item = upload(client, f"数据.{fmt}", stream.getvalue().encode("utf-8-sig"))
    assert item["sheets"] == ["Sheet1"]
    _, data = finish(client, item, "xlsx")
    book = load_workbook(io.BytesIO(data))
    assert book.active["A2"].value == "000123"
    assert book.active["B2"].value == '中文,制表\t引号"\n第二行'
    assert book.active["C2"].value == "=1+2"
    assert book.active["C2"].data_type == "s"
    book.close()
    original = client.app.state.uploads[item["id"]].path.read_bytes()
    assert original == stream.getvalue().encode("utf-8-sig")


@pytest.mark.parametrize("target", ["csv", "tsv", "json", "xlsx"])
def test_all_sheets_zip_and_selection(client, target):
    item = upload(client, "账本.xlsx", workbook())
    assert item["sheets"] == ["销售", "成本"]
    job, data = finish(client, item, target)
    assert job["filename"] == "账本_converted.zip"
    assert job["result_count"] == 2
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.namelist() == [f"01_销售.{target}", f"02_成本.{target}"]
        first = archive.read(archive.namelist()[0])
        if target == "json":
            assert json.loads(first)["rows"] == [["001", 3]]
        elif target == "xlsx":
            book = load_workbook(io.BytesIO(first))
            assert book.sheetnames == ["销售"]
            book.close()
        else:
            assert list(
                csv.reader(io.StringIO(first.decode("utf-8-sig")), delimiter="\t" if target == "tsv" else ",")
            )[1] == ["001", "3"]
    job, data = finish(client, item, target, sheets=["成本"])
    assert job["filename"] == f"账本_converted.{target}"
    assert job["result_count"] == 1


def test_json_multi_sheet_roundtrip(client):
    payload = {
        "sheets": [
            {
                "name": "数据",
                "columns": ["编号", "数值", "启用", "空值"],
                "rows": [[1234567890123456789, 1.5, True, None]],
            },
            {"name": "空表", "columns": ["名称"], "rows": []},
        ]
    }
    item = upload(client, "多表.json", json.dumps(payload).encode())
    job, data = finish(client, item, "xlsx")
    assert job["result_count"] == 1
    book = load_workbook(io.BytesIO(data))
    assert book.sheetnames == ["数据", "空表"]
    assert book["数据"]["A2"].value == "1234567890123456789"
    assert book["数据"]["B2"].value == 1.5
    assert book["数据"]["C2"].value is True
    assert book["数据"]["D2"].value is None
    book.close()
    xlsx = upload(client, "多表.xlsx", data)
    job, output = finish(client, xlsx, "json", bundle="workbook")
    assert job["filename"].endswith(".json")
    exported = json.loads(output)
    assert exported["sheets"][0]["rows"] == [["1234567890123456789", 1.5, True, None]]
    assert exported["sheets"][1]["rows"] == []


def test_object_array_column_union_and_json_integer_type(tmp_path):
    source = tmp_path / "data.json"
    source.write_text('[{"id":1234567890123456789,"x":true},{"id":2,"name":"测试"}]')
    table = read_tables(source, "json")[0]
    assert table.rows == [["id", "x", "name"], [1234567890123456789, True, None], [2, None, "测试"]]
    output = tmp_path / "data.csv"
    convert_table(source, output, "json", "csv")
    assert "1234567890123456789" in output.read_text(encoding="utf-8-sig")


@pytest.mark.parametrize(
    "payload",
    [
        "[]",
        "[1,2]",
        '[{"x":{"nested":1}}]',
        '{"columns":["x","x"],"rows":[]}',
        '{"columns":[""],"rows":[]}',
        '{"columns":["x"],"rows":[[1,2]]}',
        '[{"x":NaN}]',
        '[{"x":1,"x":2}]',
        '{"extra":[],"columns":["x"],"rows":[]}',
        '{"sheets":[{"name":"../bad","columns":["x"],"rows":[]}]}',
        '{"sheets":[{"name":"A","columns":["x"],"rows":[]},{"name":"a","columns":["x"],"rows":[]}]}',
    ],
)
def test_invalid_json_rejected_at_upload(client, payload):
    response = client.post("/api/files", files={"file": ("bad.json", payload.encode())})
    assert response.status_code == 422, response.text


def test_formula_cache_and_text_mode(client):
    item = upload(client, "formula.xlsx", workbook(formula=True))
    response = client.post(f"/api/files/{item['id']}/convert", json={"target": "csv", "sheets": ["销售"]})
    job = response.json()
    for _ in range(100):
        job = client.get(f"/api/jobs/{job['id']}").json()
        if job["status"] == "failed":
            break
        time.sleep(0.02)
    assert job["status"] == "failed"
    assert "无缓存" in job["error"]
    _, data = finish(client, item, "xlsx", sheets=["销售"], formula_mode="formulas")
    book = load_workbook(io.BytesIO(data))
    assert book.active["B2"].value == "=1+2"
    assert book.active["B2"].data_type == "s"
    book.close()


@pytest.mark.parametrize(
    "options",
    [
        {"sheets": []},
        {"sheets": ["不存在"]},
        {"sheets": ["销售", "销售"]},
        {"bundle": "workbook"},
        {"formula_mode": "unknown"},
        {"dpi": 150},
    ],
)
def test_invalid_table_options(client, options):
    item = upload(client, "data.xlsx", workbook())
    response = client.post(f"/api/files/{item['id']}/convert", json={"target": "csv", **options})
    assert response.status_code == 422


def test_native_formats_without_libreoffice(tmp_path):
    path = tmp_path / "input.csv"
    path.write_text("id,value\n001,2\n")
    info = inspect_file(path, "input.csv", {"libreoffice": None, "ffmpeg": None})
    assert set(info.targets) == {"json", "tsv", "xlsx", "gz", "bz2", "xz"}
    output = tmp_path / "result.xlsx"
    convert_table(path, output, "csv", "xlsx")
    info = inspect_file(output, "result.xlsx", {"libreoffice": None, "ffmpeg": None})
    assert set(info.targets) == {"csv", "tsv", "json", "xlsx", "gz", "bz2", "xz"}


def test_bounds_before_rectangular_expansion(tmp_path, monkeypatch):
    from app import tabular

    monkeypatch.setattr(tabular, "MAX_COLUMNS", 2)
    path = tmp_path / "bad.json"
    path.write_text('[{"a":1},{"b":2},{"c":3}]')
    with pytest.raises(ConversionError, match="256 列"):
        read_tables(path, "json")


def test_cached_formula_values_and_iso_dates(client):
    from datetime import datetime

    book = Workbook()
    book.active.append(["result", "date"])
    book.active.append(["=1+2", datetime(2026, 10, 13, 14, 30)])  # noqa: DTZ001 -- Excel stores naive dates
    original = io.BytesIO()
    book.save(original)
    patched = io.BytesIO()
    with zipfile.ZipFile(original) as archive, zipfile.ZipFile(patched, "w") as result:
        for name in archive.namelist():
            content = archive.read(name)
            if name == "xl/worksheets/sheet1.xml":
                content = content.replace(b"<f>1+2</f><v></v>", b"<f>1+2</f><v>3</v>")
            result.writestr(name, content)
    item = upload(client, "cached.xlsx", patched.getvalue())
    _, data = finish(client, item, "json")
    assert json.loads(data)["rows"] == [[3, "2026-10-13T14:30:00"]]


def test_xlsx_detected_by_content_despite_extension(client):
    item = upload(client, "misleading.csv", workbook())
    assert item["format"] == "xlsx"
    _, data = finish(client, item, "json", sheets=["销售"])
    assert json.loads(data)["rows"] == [["001", 3]]


def test_bad_csv_and_invalid_export_headers(client):
    for text in ["a,b\n1\n", 'a,b\n"unfinished']:
        response = client.post("/api/files", files={"file": ("bad.csv", text.encode())})
        assert response.status_code == 422
    item = upload(client, "duplicate.csv", b"a,a\n1,2\n")
    response = client.post(f"/api/files/{item['id']}/convert", json={"target": "json"})
    job = response.json()
    for _ in range(100):
        job = client.get(f"/api/jobs/{job['id']}").json()
        if job["status"] == "failed":
            break
        time.sleep(0.02)
    assert job["status"] == "failed"
    assert "列名" in job["error"]


def test_native_csv_tsv_roundtrip(client):
    item = upload(client, "input.csv", b'id,note\n001,"a,b"\n')
    _, data = finish(client, item, "tsv")
    tsv = upload(client, "data.tsv", data)
    _, output = finish(client, tsv, "csv")
    assert list(csv.reader(io.StringIO(output.decode("utf-8-sig")))) == [["id", "note"], ["001", "a,b"]]
