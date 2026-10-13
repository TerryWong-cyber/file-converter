import io

import pytest
from docx import Document
from docx.oxml.ns import qn
from pypdf import PdfReader

from app.converters import FileInfo, capabilities, convert, document_text
from app.rich_documents import document_html, text_blocks


@pytest.mark.parametrize(
    "fmt,content",
    [
        ("md", "This has **bold** text and a [link](https://example.com)\nand `code`.\n\nNext paragraph."),
        (
            "html",
            '<p>This has <strong>bold</strong> text and a <a href="https://example.com">link</a>\nand <code>code</code>.</p><p>Next paragraph.</p>',
        ),
    ],
)
def test_inline_markup_and_soft_wraps_are_not_paragraph_breaks(tmp_path, fmt, content):
    source = tmp_path / ("source." + fmt)
    source.write_text(content)
    expected = "This has bold text and a link and code."
    assert document_text(source, fmt) == expected + "\n\nNext paragraph."
    info = FileInfo("document", fmt, ["docx", "pdf"], [])
    output = tmp_path / "result.docx"
    convert(source, output, info, "docx", {"libreoffice": None})
    doc = Document(output)
    assert [p.text for p in doc.paragraphs] == [expected, "Next paragraph."]
    assert not doc.element.findall(".//" + qn("w:br"))
    pdf = tmp_path / "fallback.pdf"
    convert(source, pdf, info, "pdf", {"libreoffice": None})
    text = PdfReader(pdf).pages[0].extract_text()
    assert expected in text


def test_explicit_linebreaks_and_code_lines_remain(tmp_path):
    source = tmp_path / "source.md"
    source.write_text("First line  \nSecond line\n\n```\nx = 1\ny = 2\n```\n")
    blocks = text_blocks(document_html(source, "md"))
    assert blocks[0] == "First line\nSecond line"
    assert blocks[1].splitlines() == ["x = 1", "y = 2"]
    output = tmp_path / "result.docx"
    convert(source, output, FileInfo("document", "md", ["docx"], []), "docx", {"libreoffice": None})
    doc = Document(output)
    assert [line.strip() for line in doc.paragraphs[0].text.splitlines()] == ["First line", "Second line"]
    assert doc.paragraphs[1].text.splitlines() == ["x = 1", "y = 2"]


def test_front_matter_and_prose_are_separate(tmp_path):
    source = tmp_path / "skill.md"
    metadata = "---\nname: sample\ndescription: >\n  Wrapped description\n  continues here.\n---"
    source.write_text(
        metadata + "\n\n# Title\n\nThis **sentence**\ncontinues with [a link](https://example.com).\n"
    )
    blocks = text_blocks(document_html(source, "md", preserve_front_matter=True))
    assert blocks == [metadata, "Title", "This sentence continues with a link."]
    assert document_text(source, "md") == "\n\n".join(blocks)


def test_pdf_uses_structured_layout_when_office_available(tmp_path):
    caps = capabilities()
    if not caps["libreoffice"]:
        pytest.skip("LibreOffice unavailable")
    source = tmp_path / "source.md"
    source.write_text(
        "# Heading\n\nThis has **bold** text and a [link](https://example.com)\nand `code`.\n\n| Name | Value |\n| --- | --- |\n| A | B |\n"
    )
    output = tmp_path / "result.pdf"
    convert(source, output, FileInfo("document", "md", ["pdf"], []), "pdf", caps)
    text = PdfReader(io.BytesIO(output.read_bytes())).pages[0].extract_text()
    assert "This has bold text and a link and code." in text
    assert "Heading" in text and "Name" in text and "Value" in text
    assert not (tmp_path / "structured.docx").exists()
