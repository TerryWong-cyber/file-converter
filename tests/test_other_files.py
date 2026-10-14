import base64
import io
import zipfile

import pytest
from docx import Document
from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfReader

from app import config
from app.ebooks import from_document, read, write
from app.main import create_app
from app.subtitles import read as read_subtitles
from tests.test_conversion import convert, upload


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    with TestClient(create_app()) as api:
        yield api


def book_source(tmp_path):
    image = io.BytesIO()
    Image.new("RGB", (120, 160), "blue").save(image, "PNG")
    uri = "data:image/png;base64," + base64.b64encode(image.getvalue()).decode()
    path = tmp_path / "Book.html"
    path.write_text(
        f'<p><img src="{uri}" alt="封面"/></p><h1>第一章</h1><p>第一章正文 Hello Book</p><h1>第二章</h1><p>第二章正文</p>',
        encoding="utf-8",
    )
    return path


def epub(tmp_path):
    path = tmp_path / "book.epub"
    write(from_document(book_source(tmp_path), "html"), path)
    return path


def test_epub_package_cover_toc_chapters(client, tmp_path):
    item = upload(client, "book.html", book_source(tmp_path).read_bytes())
    data, _ = convert(client, item, "epub")
    path = tmp_path / "generated.epub"
    path.write_bytes(data)
    book = read(path)
    assert book.cover
    assert [label for _, label, _ in book.chapters] == ["第一章", "第二章"]
    assert [label for label, _ in book.toc] == ["第一章", "第二章"]
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.infolist()[0].filename == "mimetype"
        assert archive.infolist()[0].compress_type == zipfile.ZIP_STORED
        assert b"cover-image" in archive.read("EPUB/book.opf")
    other = upload(client, "wrong.zip", data)
    assert other["category"] == "other"
    assert other["format"] == "epub" and other["chapter_count"] == 2 and other["has_cover"]
    for target in ("md", "html", "docx", "pdf"):
        result, _ = convert(client, other, target)
        if target == "docx":
            doc = Document(io.BytesIO(result))
            assert len(doc.inline_shapes) == 1
            text = "\n".join(p.text for p in doc.paragraphs)
            assert "目录" in text and "第二章正文" in text
        elif target == "pdf":
            reader = PdfReader(io.BytesIO(result))
            text = "\n".join(p.extract_text() for p in reader.pages)
            assert "Hello Book" in text and "第二章正文" in text and "目录" in text
            assert len(reader.pages) >= 4 and reader.outline
            assert reader.pages[0].images
        else:
            text = result.decode()
            assert "data:image/png;base64," in text
            assert "第一章正文" in text and "#chapter-" in text
        if target != "pdf":
            back = upload(client, "back." + target, result)
            returned, _ = convert(client, back, "epub")
            path.write_bytes(returned)
            again = read(path)
            assert len(again.chapters) == 2
            assert again.cover


def test_markdown_chapters_to_epub(client, tmp_path):
    item = upload(client, "notes.md", b"# Chapter A\n\nAlpha\n\n# Chapter B\n\nBeta")
    data, _ = convert(client, item, "epub")
    path = tmp_path / "notes.epub"
    path.write_bytes(data)
    assert [label for _, label, _ in read(path).chapters] == ["Chapter A", "Chapter B"]


def test_epub_rejects_drm_missing_spine_and_unsafe_refs(client, tmp_path):
    source = epub(tmp_path)
    for mode in ("drm", "missing", "outside"):
        stream = io.BytesIO()
        with zipfile.ZipFile(source) as src, zipfile.ZipFile(stream, "w") as dst:
            for name in src.namelist():
                data = src.read(name)
                if mode == "missing" and name.endswith("book.opf"):
                    data = data.replace(b"<spine>", b"<removed>").replace(b"</spine>", b"</removed>")
                if mode == "outside" and name == "EPUB/chapter-1.xhtml":
                    data = data.replace(b"</body>", b'<img src="../../outside.png"/></body>')
                dst.writestr(name, data)
            if mode == "drm":
                dst.writestr("META-INF/encryption.xml", "<encryption/>")
        response = client.post("/api/files", files={"file": ("bad.epub", stream.getvalue())})
        assert response.status_code == 422, response.text


def test_srt_vtt_roundtrip_preserves_timing_and_overlap(client, tmp_path):
    text = "1\n00:00:01,123 --> 00:00:03,456\n<b>第一行</b>\n第二行 &amp; literal &lt;tag&gt;\n\n2\n00:00:02,000 --> 00:00:04,000\nOverlap\n"
    source = upload(client, "subtitle.srt", text.encode())
    assert source["category"] == "other" and source["cue_count"] == 2
    data, _ = convert(client, source, "vtt")
    assert data.startswith(b"WEBVTT\n\n")
    other = upload(client, "wrong.txt", data)
    back, _ = convert(client, other, "srt")
    path = tmp_path / "back.srt"
    path.write_bytes(back)
    cues = read_subtitles(path, "srt")
    assert [(c.start, c.end) for c in cues] == [(1123, 3456), (2000, 4000)]
    assert cues[0].text == "第一行\n第二行 & literal <tag>"
    assert "丢弃样式" in source["warnings"][0]


@pytest.mark.parametrize("target", ["srt", "vtt"])
def test_ass_conversion_preserves_commas_and_multiline(client, tmp_path, target):
    text = r"""[Script Info]
Title: Example
[V4+ Styles]
Format: Name, Fontname
Style: Default,Arial
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.23,0:00:03.45,Default,,0,0,0,,{\pos(100,20)\b1}Hello, world\N你好
Comment: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,comment
Dialogue: 0,0:00:02.00,0:00:03.00,Default,,0,0,0,,{\p1}m 0 0 l 10 10
"""
    item = upload(client, "style.ass", text.encode())
    assert item["cue_count"] == 1
    data, _ = convert(client, item, target)
    path = tmp_path / ("result." + target)
    path.write_bytes(data)
    cues = read_subtitles(path, target)
    assert (cues[0].start, cues[0].end, cues[0].text) == (1230, 3450, "Hello, world\n你好")


def test_vtt_metadata_styles_and_cue_settings(client, tmp_path):
    text = "WEBVTT\n\nSTYLE\n::cue { color:red }\n\nNOTE comment\nnot a cue\n\nid\n01:02.345 --> 01:04.567 align:start position:20%\n<v Alice><i>Hello</i></v>\n"
    item = upload(client, "caption.vtt", text.encode())
    result, _ = convert(client, item, "srt")
    path = tmp_path / "caption.srt"
    path.write_bytes(result)
    cue = read_subtitles(path, "srt")[0]
    assert (cue.start, cue.end, cue.text) == (62345, 64567, "Hello")


@pytest.mark.parametrize(
    "name,text",
    [
        ("bad.epub", "not EPUB"),
        ("bad.srt", "no timestamps"),
        ("bad.vtt", "missing WEBVTT"),
        ("bad.ass", "[Events]\nDialogue: broken"),
        ("bad.srt", "1\n00:00:03,000 --> 00:00:01,000\nbad"),
    ],
)
def test_invalid_other_formats_rejected(client, name, text):
    assert client.post("/api/files", files={"file": (name, text.encode())}).status_code == 422


def test_other_category_and_parameters(client):
    caps = client.get("/api/capabilities").json()
    other = next(c for c in caps["categories"] if c["id"] == "other")
    assert other["formats"] == ["epub", "srt", "vtt", "ass"]
    item = upload(client, "caption.srt", b"1\n00:00:01,000 --> 00:00:02,000\nhello")
    assert (
        client.post(f"/api/files/{item['id']}/convert", json={"target": "vtt", "start": 0}).status_code == 422
    )


def test_epub2_ncx_spine_order_cover_and_relative_image(client, tmp_path):
    stream = io.BytesIO()
    image = io.BytesIO()
    Image.new("RGB", (40, 60), "red").save(image, "PNG")
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr(
            "META-INF/container.xml",
            '<container><rootfiles><rootfile full-path="OEBPS/content.opf"/></rootfiles></container>',
        )
        archive.writestr(
            "OEBPS/content.opf",
            '<package version="2.0"><metadata><title>EPUB2 Book</title><meta name="cover" content="cover"/></metadata><manifest><item id="a" href="text/a.xhtml" media-type="application/xhtml+xml"/><item id="b" href="text/b.xhtml" media-type="application/xhtml+xml"/><item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/><item id="cover" href="images/cover.png" media-type="image/png"/></manifest><spine toc="ncx"><itemref idref="b"/><itemref idref="a"/></spine></package>',
        )
        archive.writestr(
            "OEBPS/toc.ncx",
            '<ncx><navMap><navPoint><navLabel><text>Chapter B</text></navLabel><content src="text/b.xhtml#title"/></navPoint><navPoint><navLabel><text>Chapter A</text></navLabel><content src="text/a.xhtml#title"/></navPoint></navMap></ncx>',
        )
        archive.writestr(
            "OEBPS/text/a.xhtml",
            '<html><body><h1 id="title">Chapter A</h1><p>Alpha</p><img src="../images/cover.png"/></body></html>',
        )
        archive.writestr(
            "OEBPS/text/b.xhtml",
            '<html><body><h1 id="title">Chapter B</h1><p>Beta</p><a href="a.xhtml#title">Next</a></body></html>',
        )
        archive.writestr("OEBPS/images/cover.png", image.getvalue())
    item = upload(client, "legacy.epub", stream.getvalue())
    assert item["chapter_count"] == 2 and item["has_cover"]
    data, _ = convert(client, item, "html")
    text = data.decode()
    assert text.index("Beta") < text.index("Alpha")
    assert "data:image/png;base64," in text and 'href="#chapter-2-id-' in text


def test_epub_xml_entity_and_missing_mimetype_rejected(client, tmp_path):
    original = epub(tmp_path)
    for mode in ("xml", "mime"):
        output = io.BytesIO()
        with zipfile.ZipFile(original) as source, zipfile.ZipFile(output, "w") as archive:
            for name in source.namelist():
                if name == "mimetype" and mode == "mime":
                    continue
                data = source.read(name)
                if name == "META-INF/container.xml" and mode == "xml":
                    data = b'<!DOCTYPE container [<!ENTITY x SYSTEM "file:///etc/passwd">]><container>&x;</container>'
                archive.writestr(name, data)
        assert (
            client.post("/api/files", files={"file": ("unsafe.epub", output.getvalue())}).status_code == 422
        )


def test_cover_does_not_count_towards_chapter_limit(tmp_path, monkeypatch):
    from app import ebooks

    monkeypatch.setattr(ebooks, "MAX_CHAPTERS", 2)
    source = epub(tmp_path)
    assert len(ebooks.read(source).chapters) == 2
