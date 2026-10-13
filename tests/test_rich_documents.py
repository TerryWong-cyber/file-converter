import base64
import io
import zipfile

import pytest
from bs4 import BeautifulSoup
from docx import Document
from fastapi.testclient import TestClient
from PIL import Image

from app import config
from app.converters import ConversionError, FileInfo, office_info
from app.converters import convert as convert_file
from app.main import create_app
from app.rich_documents import Images, clean_html
from tests.test_conversion import convert, upload


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    with TestClient(create_app()) as api:
        yield api


def embedded_png():
    stream = io.BytesIO()
    Image.new("RGB", (64, 32), (20, 180, 60)).save(stream, "PNG")
    return stream.getvalue()


def html_sample():
    image = base64.b64encode(embedded_png()).decode()
    return f"""<!doctype html><html><body>
<h1>Project report 项目报告</h1><h2>Results</h2>
<p><strong>Bold</strong> <em>Italic</em> <a href="https://example.com/report">Reference</a></p>
<ol><li>First<ul><li>Nested bullet</li></ul></li><li>Second</li></ol>
<table><tr><th>Item</th><th>Value</th></tr><tr><td>Widget</td><td>42</td></tr></table>
<p><img src="data:image/png;base64,{image}" alt="Green chart"/></p>
</body></html>"""


def markdown_sample():
    image = base64.b64encode(embedded_png()).decode()
    return f"""# Project report 项目报告

## Results

**Bold** *Italic* [Reference](https://example.com/report)

1. First
    - Nested bullet
2. Second

| Item | Value |
| --- | --- |
| Widget | 42 |

![Green chart](data:image/png;base64,{image})
"""


@pytest.mark.parametrize("source_format", ["md", "html"])
def test_md_html_docx_round_trip_preserves_semantics(client, source_format):
    source = markdown_sample() if source_format == "md" else html_sample()
    item = upload(client, "report." + source_format, source.encode())
    assert {"md", "html", "docx"} - {source_format} <= set(item["targets"])
    other_format = "html" if source_format == "md" else "md"
    text, _ = convert(client, item, other_format)
    assert b"Reference" in text and b"data:image/png;base64," in text
    if other_format == "md":
        assert b"# Project report" in text and b"| Widget | 42 |" in text
    docx, _ = convert(client, item, "docx")
    document = Document(io.BytesIO(docx))
    assert document.paragraphs[0].style.name == "Heading 1"
    assert document.paragraphs[1].style.name == "Heading 2"
    assert len(document.tables) == 1 and document.tables[0].cell(1, 0).text == "Widget"
    assert document.tables[0].cell(1, 1).text == "42"
    assert len(document.inline_shapes) == 1
    assert document.inline_shapes[0]._inline.docPr.get("descr") == "Green chart"
    assert any(r.bold and r.text == "Bold" for p in document.paragraphs for r in p.runs)
    assert any(r.italic and r.text == "Italic" for p in document.paragraphs for r in p.runs)
    back = upload(client, "roundtrip.docx", docx)
    output, _ = convert(client, back, "html")
    soup = BeautifulSoup(output, "html.parser")
    assert soup.h1.text == "Project report 项目报告"
    assert soup.h2.text == "Results"
    assert soup.find("a", href="https://example.com/report").text == "Reference"
    assert soup.find("ol").find("ul").li.text == "Nested bullet"
    assert [str(li.contents[0]).strip() for li in soup.ol.find_all("li", recursive=False)] == [
        "First",
        "Second",
    ]
    assert len(soup.find_all("table")) == 1 and "Widget" in soup.table.text
    assert soup.img["src"].startswith("data:image/png;base64,")
    decoded = base64.b64decode(soup.img["src"].split(",")[1])
    with Image.open(io.BytesIO(decoded)) as image:
        assert image.size == (64, 32) and image.getpixel((10, 10))[:3] == (20, 180, 60)
    md, _ = convert(client, back, "md")
    assert b"# Project report" in md and b"[Reference](https://example.com/report)" in md
    assert b"data:image/png;base64," in md and b"Widget" in md


@pytest.mark.parametrize("engine", [None, "must-not-run-for-rich-conversion"])
def test_native_docx_exports_with_or_without_office(tmp_path, engine):
    # Independently construct a Word document; exports must not depend on LibreOffice.
    doc = Document()
    doc.add_heading("Native heading", level=2)
    doc.add_paragraph("Bullet one", style="List Bullet")
    doc.add_paragraph("Bullet two", style="List Bullet")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text, table.cell(0, 1).text = "Name", "Count"
    table.cell(1, 0).text, table.cell(1, 1).text = "Alpha", "3"
    doc.add_picture(io.BytesIO(embedded_png()))
    source = tmp_path / "native.docx"
    doc.save(source)
    info = office_info("docx", {"libreoffice": engine})
    assert {"md", "html"} <= set(info.targets)
    for target in ("md", "html"):
        output = tmp_path / ("result." + target)
        convert_file(source, output, info, target, {"libreoffice": engine})
        text = output.read_text()
        assert "Native heading" in text and "Bullet one" in text and "Alpha" in text
        assert "data:image/png;base64," in text
        if target == "md":
            assert "## Native heading" in text and "- Bullet one" in text
        else:
            soup = BeautifulSoup(text, "html.parser")
            assert soup.h2 and soup.ul and soup.table and soup.img


def test_html_sanitizes_active_content_and_keeps_safe_links(client):
    source = """<h1>Safe</h1><script>secret()</script><iframe src="file:///etc/passwd">hidden</iframe>
<p onclick="evil()" style="background:url(file:///etc/passwd)">
<a href="javascript:alert(1)">Bad link</a><a href="https://example.com">Good link</a></p>"""
    item = upload(client, "unsafe.html", source.encode())
    md, _ = convert(client, item, "md")
    assert b"secret" not in md and b"javascript:" not in md and b"hidden" not in md
    docx, _ = convert(client, item, "docx")
    back = upload(client, "safe.docx", docx)
    result, _ = convert(client, back, "html")
    assert b"onclick" not in result and b"javascript:" not in result
    assert b"Good link" in result and b"https://example.com" in result


def test_external_images_are_references_without_reads(client, monkeypatch):
    import urllib.request

    def forbidden(*args, **kwargs):
        raise AssertionError("Resource fetching is forbidden")

    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    source = '<p>Image</p><img src="https://example.com/photo.png" alt="Remote photo"/><img src="local.png" alt="Local photo"/>'
    item = upload(client, "external.html", source.encode())
    md, _ = convert(client, item, "md")
    assert b"![Remote photo](https://example.com/photo.png)" in md
    assert b"![Local photo](local.png)" in md
    data, _ = convert(client, item, "docx")
    document = Document(io.BytesIO(data))
    assert not document.inline_shapes
    targets = {r.target_ref for r in document.part.rels.values() if r.is_external}
    assert {"https://example.com/photo.png", "local.png"} <= targets
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert b"Remote photo" in archive.read("word/document.xml")


def test_merged_table_is_preserved_as_html_in_markdown(client):
    source = '<table><tr><th colspan="2">Merged</th></tr><tr><td>A</td><td>B</td></tr></table>'
    item = upload(client, "merged.html", source.encode())
    md, _ = convert(client, item, "md")
    assert b'colspan="2"' in md
    docx, _ = convert(client, item, "docx")
    doc = Document(io.BytesIO(docx))
    assert doc.tables[0].cell(0, 0)._tc is doc.tables[0].cell(0, 1)._tc
    assert doc.tables[0].cell(1, 1).text == "B"


@pytest.mark.parametrize(
    "source",
    [
        '<p><img src="data:image/svg+xml;base64,PHN2Zz4="/></p>',
        '<p><img src="data:image/png;base64,not-base64"/></p>',
        '<p><img src="data:image/png;base64,YWJj"/></p>',
    ],
)
def test_invalid_embedded_images_fail_clearly(tmp_path, source):
    path = tmp_path / "source.html"
    path.write_text(source)
    info = FileInfo("document", "html", ["docx"], [])
    with pytest.raises(ConversionError):
        convert_file(path, tmp_path / "result.docx", info, "docx", {"libreoffice": None})


def test_limits_and_dangerous_urls():
    with pytest.raises(ConversionError):
        clean_html("<div>" * 102 + "text" + "</div>" * 102, Images())
    soup = BeautifulSoup(
        clean_html('<p><a href="file:///etc/passwd">X</a><img src="file:///etc/passwd"/></p>', Images()),
        "html.parser",
    )
    assert not soup.a.get("href") and not soup.img.get("src")


def test_internal_link_bookmark_and_merged_table_roundtrip(client):
    source = '<h1 id="results">Results</h1><p><a href="#results">Jump</a></p><table><tr><td rowspan="2">Shared</td><td>A</td></tr><tr><td>B</td></tr></table>'
    item = upload(client, "anchors.html", source.encode())
    docx, _ = convert(client, item, "docx")
    back = upload(client, "anchors.docx", docx)
    result, _ = convert(client, back, "html")
    soup = BeautifulSoup(result, "html.parser")
    href = soup.find("a", string="Jump")["href"]
    assert href.startswith("#") and soup.find(id=href[1:]) is not None
    assert soup.find("td", rowspan="2").text == "Shared"
    md, _ = convert(client, back, "md")
    assert b'rowspan="2"' in md
    assert ('id="' + href[1:] + '"').encode() in md


def test_markdown_table_escapes_literal_pipes(client):
    item = upload(client, "pipes.html", b"<table><tr><th>Name</th></tr><tr><td>A|B</td></tr></table>")
    md, _ = convert(client, item, "md")
    assert b"A\\|B" in md
    back = upload(client, "pipes.md", md)
    result, _ = convert(client, back, "html")
    soup = BeautifulSoup(result, "html.parser")
    assert len(soup.find_all("td")) == 1 and soup.td.text == "A|B"


def test_html_with_svg_icon_is_still_a_document(client):
    item = upload(
        client,
        "page.html",
        b'<html><body><svg width="20" height="20"></svg><h1>Page title</h1></body></html>',
    )
    assert item["format"] == "html" and item["category"] == "document"
    result, _ = convert(client, item, "md")
    assert b"# Page title" in result


def test_sparse_table_grid_budget(tmp_path):
    source = tmp_path / "sparse.html"
    source.write_text(
        '<table><tr><td colspan="100">Wide</td></tr>' + "<tr><td>Narrow</td></tr>" * 100 + "</table>"
    )
    info = FileInfo("document", "html", ["docx"], [])
    with pytest.raises(ConversionError, match="10000"):
        convert_file(source, tmp_path / "sparse.docx", info, "docx", {"libreoffice": None})
