"""Single-file, semantic Markdown/HTML/DOCX conversion without resource fetching."""

from __future__ import annotations

import base64
import binascii
import hashlib
import html
import io
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

import mammoth
import markdown
from bs4 import BeautifulSoup, NavigableString, Tag
from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor
from markdownify import MarkdownConverter
from PIL import Image, ImageOps

from .converters import ConversionError

NOTES = (
    "Markdown / HTML / DOCX 互转保留标题、列表、表格、链接、内嵌图片及基础文字样式；"
    "复杂页面排版和 CSS 不保证一致。外链或相对路径图片不自动读取，转 DOCX 时保留图片说明和引用。"
)
TAGS = {
    "p",
    "div",
    "section",
    "article",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "ul",
    "ol",
    "li",
    "table",
    "thead",
    "tbody",
    "tfoot",
    "tr",
    "th",
    "td",
    "a",
    "img",
    "strong",
    "b",
    "em",
    "i",
    "u",
    "s",
    "del",
    "code",
    "pre",
    "blockquote",
    "br",
    "hr",
    "span",
    "sup",
    "sub",
    "caption",
}
DROP = {"script", "style", "iframe", "object", "embed", "svg", "math", "form", "input", "button", "head"}


def safe_url(value: str, image: bool = False) -> str:
    if any(ord(c) < 32 or ord(c) == 127 for c in value) or "\\" in value:
        return ""
    value = value.strip()
    try:
        scheme = urlsplit(value).scheme.lower()
    except ValueError:
        return ""
    if scheme in ({"http", "https"} if image else {"http", "https", "mailto"}) or not scheme:
        return value
    return ""


class Images:
    def __init__(self):
        self.count = 0
        self.total = 0
        self.pixels = 0

    def data_uri(self, data: bytes) -> str:
        self.count += 1
        self.total += len(data)
        if self.count > 100 or len(data) > 10 * 1024**2 or self.total > 25 * 1024**2:
            raise ConversionError("文档内嵌图片最多 100 张，单张 10 MB，合计 25 MB")
        try:
            with Image.open(io.BytesIO(data)) as image:
                self.pixels += image.width * image.height
                if self.pixels > 100_000_000:
                    raise ConversionError("文档内嵌图片合计最多 1 亿像素")
                image.seek(0)
                frame = ImageOps.exif_transpose(image).convert("RGBA")
                stream = io.BytesIO()
                frame.save(stream, "PNG")
                encoded = stream.getvalue()
                if len(encoded) > 10 * 1024**2:
                    raise ConversionError("解码后的内嵌图片超过 10 MB")
        except ConversionError:
            raise
        except (OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
            raise ConversionError("文档内嵌图片损坏、不支持或像素过大") from exc
        return "data:image/png;base64," + base64.b64encode(encoded).decode("ascii")


def clean_html(content: str, images: Images) -> str:
    soup = BeautifulSoup(content, "html.parser")
    if len(soup.find_all()) > 100_000 or len(soup.get_text()) > 2_000_000:
        raise ConversionError("文档内容过大")
    for node in soup.find_all():
        if len(list(node.parents)) > 100:
            raise ConversionError("文档嵌套层级过深")
    for node in list(soup.find_all(DROP)):
        node.decompose()
    for node in list(soup.find_all()):
        if node.name not in TAGS:
            node.unwrap()
            continue
        original = dict(node.attrs)
        node.attrs = {}
        for key in ("title", "alt", "id"):
            if isinstance(original.get(key), str):
                node[key] = original[key]
        for key in ("start", "colspan", "rowspan", "width", "height"):
            value = str(original.get(key, ""))
            if value.isdigit() and 0 < int(value) <= 10000:
                node[key] = value
        if node.name == "a":
            url = safe_url(str(original.get("href", "")))
            if url:
                node["href"] = url
        if node.name == "img":
            src = str(original.get("src", ""))
            if src.startswith("data:"):
                if not re.match(
                    r"^data:image/(?:png|jpeg|jpg|gif|webp|bmp|tiff|avif);base64,", src, re.IGNORECASE
                ):
                    raise ConversionError("仅支持 base64 编码的内嵌位图")
                try:
                    if len(src) > 14 * 1024**2:
                        raise ConversionError("内嵌图片过大")
                    data = base64.b64decode(src.split(",", 1)[1], validate=True)
                except ConversionError:
                    raise
                except (ValueError, binascii.Error) as exc:
                    raise ConversionError("内嵌图片编码无效") from exc
                node["src"] = images.data_uri(data)
            else:
                node["src"] = safe_url(src, image=True)
    # Comments and doctypes are not document content.
    from bs4 import Comment, Doctype

    for node in soup.find_all(string=lambda value: isinstance(value, (Comment, Doctype))):
        node.extract()
    return str(soup)


def document_html(source: Path, fmt: str, preserve_front_matter: bool = False) -> str:
    images = Images()
    if fmt == "docx":

        def embedded_image(image):
            with image.open() as stream:
                data = stream.read(10 * 1024**2 + 1)
            return {"src": images.data_uri(data)}

        with source.open("rb") as stream:
            result = mammoth.convert_to_html(
                stream, convert_image=mammoth.images.img_element(embedded_image), external_file_access=False
            )
        content = result.value
        # Revalidation below also checks decoded images; use a fresh budget for canonical output.
        images = Images()
    else:
        content = source.read_text(encoding="utf-8-sig")
        if fmt == "md":
            # YAML front matter is metadata, not two rules around one giant paragraph.
            front = re.match(r"\A---\r?\n(.*?)\r?\n(?:---|\.\.\.)[ \t]*(?:\r?\n|$)", content, re.DOTALL)
            prefix = ""
            if front and preserve_front_matter:
                prefix = "<pre><code>" + html.escape(front.group(0).rstrip()) + "</code></pre>\n"
                content = content[front.end() :]
            content = prefix + markdown.markdown(content, extensions=["extra", "sane_lists"])
    return clean_html(content, images)


def text_blocks(content: str) -> list[str]:
    """Separate block elements while keeping inline boundaries and soft wraps intact."""
    soup = BeautifulSoup(content, "html.parser")
    blocks = []

    def inline(node):
        if isinstance(node, NavigableString):
            return re.sub(r"\s+", " ", str(node))
        if node.name == "br":
            return "\n"
        if node.name == "img":
            return node.get("alt", "")
        return re.sub(r" *\n *", "\n", "".join(inline(child) for child in node.children))

    def walk(nodes):
        pending = ""
        for node in nodes:
            name = getattr(node, "name", None)
            if name in {
                "p",
                "div",
                "section",
                "article",
                "blockquote",
                "ul",
                "ol",
                "li",
                "table",
                "pre",
                "hr",
            } or (name and re.fullmatch(r"h[1-6]", name)):
                if pending.strip():
                    blocks.append(pending.strip())
                pending = ""
                if name == "pre":
                    blocks.append(node.get_text())
                elif name == "table":
                    rows = [row for row in node.find_all("tr") if row.find_parent("table") is node]
                    blocks.append(
                        "\n".join(
                            "\t".join(
                                inline(cell).strip() for cell in row.find_all(["td", "th"], recursive=False)
                            )
                            for row in rows
                        )
                    )
                elif name in {"ul", "ol"}:
                    start = len(blocks)
                    walk(node.children)
                    items = blocks[start:]
                    del blocks[start:]
                    if items:
                        blocks.append("\n".join(items))
                elif name in {"p", "li"} or re.fullmatch(r"h[1-6]", name):
                    nested = node.find_all(["ul", "ol", "p", "table"], recursive=False)
                    if nested:
                        walk(node.children)
                    else:
                        blocks.append(inline(node).strip())
                elif name != "hr":
                    walk(node.children)
            else:
                pending += inline(node)
        if pending.strip():
            blocks.append(pending.strip())

    walk(soup.children)
    return blocks


def element(tag_name: str, **attrs):
    node = OxmlElement(tag_name)
    for key, value in attrs.items():
        node.set(qn("w:" + key), str(value))
    return node


class DocxWriter:
    def __init__(self):
        self.doc = Document()
        self.doc.styles["Normal"].font.size = Pt(11)
        east_asian_font = "Hiragino Sans GB" if sys.platform == "darwin" else "Noto Sans CJK SC"
        for name in ["Normal"] + [f"Heading {level}" for level in range(1, 7)]:
            fonts = self.doc.styles[name].element.get_or_add_rPr().get_or_add_rFonts()
            fonts.set(qn("w:eastAsia"), east_asian_font)
            fonts.attrib.pop(qn("w:eastAsiaTheme"), None)
        self.list_stack: list[str] = []
        self.bookmark_id = 0

    def bookmark(self, paragraph, name):
        identifier = self.bookmark_id
        self.bookmark_id += 1
        paragraph._p.append(element("w:bookmarkStart", id=identifier, name=self.anchor(name)))
        return identifier

    @staticmethod
    def anchor(name):
        return "ref_" + hashlib.sha256(name.encode()).hexdigest()[:24]

    def numbering(self, kind: str, start: int) -> int:
        root = self.doc.part.numbering_part.element
        abstract_id = (
            max([int(n.get(qn("w:abstractNumId"))) for n in root.findall(qn("w:abstractNum"))] + [-1]) + 1
        )
        num_id = max([int(n.get(qn("w:numId"))) for n in root.findall(qn("w:num"))] + [0]) + 1
        abstract = element("w:abstractNum", abstractNumId=abstract_id)
        abstract.append(element("w:multiLevelType", val="multilevel"))
        for depth in range(9):
            list_kind = (self.list_stack + [kind])[min(depth, len(self.list_stack))]
            level = element("w:lvl", ilvl=depth)
            level.append(element("w:start", val=start if depth == len(self.list_stack) else 1))
            level.append(element("w:numFmt", val="decimal" if list_kind == "ol" else "bullet"))
            level.append(element("w:lvlText", val=f"%{depth + 1}." if list_kind == "ol" else "•"))
            level.append(element("w:suff", val="space"))
            props = element("w:pPr")
            props.append(element("w:ind", left=360 * (depth + 1), hanging=180))
            level.append(props)
            abstract.append(level)
        root.append(abstract)
        num = element("w:num", numId=num_id)
        num.append(element("w:abstractNumId", val=abstract_id))
        root.append(num)
        return num_id

    def inline(self, paragraph, node, style=None, parent=None):
        style = dict(style or {})
        if isinstance(node, NavigableString):
            text = str(node)
            if not style.get("pre"):
                text = re.sub(r"\s+", " ", text)
            run = paragraph.add_run(text)
            run.bold, run.italic, run.underline = (
                style.get("bold"),
                style.get("italic"),
                style.get("underline"),
            )
            run.font.strike = style.get("strike")
            run.font.superscript, run.font.subscript = style.get("sup"), style.get("sub")
            if style.get("code"):
                run.font.name = "Courier New"
            if style.get("link"):
                run.font.color.rgb = RGBColor.from_string("0563C1")
                run.underline = True
            if parent is not None:
                parent.append(run._r)
            return
        if not isinstance(node, Tag):
            return
        formats = {
            "strong": "bold",
            "b": "bold",
            "em": "italic",
            "i": "italic",
            "u": "underline",
            "s": "strike",
            "del": "strike",
            "sup": "sup",
            "sub": "sub",
            "code": "code",
        }
        if node.name in formats:
            style[formats[node.name]] = True
        if node.name == "a" and node.get("href"):
            link = element("w:hyperlink")
            href = node["href"]
            if href.startswith("#"):
                link.set(qn("w:anchor"), self.anchor(href[1:]))
            else:
                link.set(qn("r:id"), paragraph.part.relate_to(href, RT.HYPERLINK, is_external=True))
            paragraph._p.append(link)
            style["link"] = True
            for child in node.children:
                self.inline(paragraph, child, style, link)
            return
        if node.name == "br":
            run = paragraph.add_run()
            run.add_break()
            if parent is not None:
                parent.append(run._r)
            return
        if node.name == "img":
            src = node.get("src", "")
            if src.startswith("data:"):
                data = base64.b64decode(src.split(",", 1)[1])
                with Image.open(io.BytesIO(data)) as picture:
                    cell_width = getattr(paragraph._parent, "width", None)
                    available_width = max(cell_width / 914400 - 0.2, 0.2) if cell_width else 6.0
                    width = min(float(node.get("width", picture.width)) / 96, available_width)
                    height = width * picture.height / picture.width
                    if height > 8:
                        width *= 8 / height
                shape = paragraph.add_run().add_picture(io.BytesIO(data), width=Inches(width))
                shape._inline.docPr.set("descr", node.get("alt", ""))
                if parent is not None:
                    parent.append(shape._inline.getparent())
            else:
                label = "[图片：" + node.get("alt", "未嵌入") + "]"
                link = BeautifulSoup("<a></a>", "html.parser").a
                if src:
                    link["href"] = src
                link.string = label
                self.inline(paragraph, link, style)
            return
        if node.name in {"p", "div"} and paragraph.text:
            paragraph.add_run().add_break()
        bookmark_id = self.bookmark(paragraph, node["id"]) if node.get("id") else None
        for child in node.children:
            self.inline(paragraph, child, style, parent)
        if bookmark_id is not None:
            paragraph._p.append(element("w:bookmarkEnd", id=bookmark_id))

    def blocks(self, container, nodes):
        pending = None
        for node in nodes:
            if isinstance(node, NavigableString) and not str(node).strip():
                continue
            name = getattr(node, "name", None)
            if name in {"div", "section", "article"}:
                pending = None
                self.blocks(container, node.children)
            elif name in {"ul", "ol"}:
                pending = None
                if len(self.list_stack) >= 9:
                    raise ConversionError("DOCX 列表最多支持 9 层")
                number = self.numbering(name, int(node.get("start", 1)))
                self.list_stack.append(name)
                for item in node.find_all("li", recursive=False):
                    paragraph = container.add_paragraph()
                    props = paragraph._p.get_or_add_pPr()
                    numbering = element("w:numPr")
                    numbering.append(element("w:ilvl", val=len(self.list_stack) - 1))
                    numbering.append(element("w:numId", val=number))
                    props.append(numbering)
                    nested = []
                    for child in item.children:
                        if getattr(child, "name", None) in {"ul", "ol", "table"}:
                            nested.append(child)
                        else:
                            self.inline(paragraph, child)
                    self.blocks(container, nested)
                self.list_stack.pop()
            elif name == "table":
                pending = None
                self.table(container, node)
            elif name in {"p", "blockquote", "pre", "caption"} or (name and re.fullmatch(r"h[1-6]", name)):
                pending = None
                style = f"Heading {name[1]}" if name.startswith("h") and len(name) == 2 else None
                paragraph = container.add_paragraph(style=style)
                bookmark_id = self.bookmark(paragraph, node["id"]) if node.get("id") else None
                if name == "blockquote":
                    paragraph.paragraph_format.left_indent = Inches(0.3)
                for child in node.children:
                    self.inline(paragraph, child, {"pre": name == "pre", "code": name == "pre"})
                if bookmark_id is not None:
                    paragraph._p.append(element("w:bookmarkEnd", id=bookmark_id))
            elif name == "hr":
                pending = None
                container.add_paragraph("────────")
            else:
                if pending is None:
                    pending = container.add_paragraph()
                self.inline(pending, node)

    def table(self, container, node):
        rows = [r for r in node.find_all("tr") if r.find_parent("table") is node]
        if not rows:
            return
        # Expand spans into a bounded grid, then merge the matching Word cells.
        placements, occupied = [], set()
        for row_index, row in enumerate(rows):
            column = 0
            for cell in row.find_all(["td", "th"], recursive=False):
                while (row_index, column) in occupied:
                    column += 1
                across, down = int(cell.get("colspan", 1)), int(cell.get("rowspan", 1))
                if across > 100 or down > 100 or column + across > 100 or row_index + down > 1000:
                    raise ConversionError("表格尺寸或合并范围过大")
                area = {
                    (r, c) for r in range(row_index, row_index + down) for c in range(column, column + across)
                }
                if occupied.intersection(area):
                    raise ConversionError("表格合并区域重叠")
                occupied.update(area)
                if len(occupied) > 10000:
                    raise ConversionError("表格最多支持 10000 个单元格")
                placements.append((row_index, column, down, across, cell))
                column += across
        if not occupied:
            return
        row_count = max(r for r, c in occupied) + 1
        column_count = max(c for r, c in occupied) + 1
        if row_count * column_count > 10000:
            raise ConversionError("表格展开后最多支持 10000 个单元格")
        table = container.add_table(rows=row_count, cols=column_count)
        table.style = "Table Grid"
        for row, col, down, across, source in placements:
            cell = table.cell(row, col)
            if down > 1 or across > 1:
                cell = cell.merge(table.cell(row + down - 1, col + across - 1))
            self.blocks(cell, source.children)
            if len(cell.paragraphs) > 1 and not cell.paragraphs[0].text:
                empty = cell.paragraphs[0]._p
                empty.getparent().remove(empty)
            if source.name == "th":
                for paragraph in cell.paragraphs:
                    for run in paragraph.runs:
                        run.bold = True


class StructuredMarkdown(MarkdownConverter):
    def convert_td(self, el, text, parent_tags):
        return super().convert_td(el, text.replace("|", r"\|"), parent_tags)

    convert_th = convert_td

    def convert_a(self, el, text, parent_tags):
        anchor = '<a id="' + html.escape(el["id"], quote=True) + '"></a>' if el.get("id") else ""
        return anchor + super().convert_a(el, text, parent_tags)

    def convert_table(self, el, text, parent_tags):
        # Markdown pipe tables cannot represent merged cells or nested tables.
        if el.find("table") or el.find(attrs={"rowspan": True}) or el.find(attrs={"colspan": True}):
            return "\n\n" + str(el) + "\n\n"
        return super().convert_table(el, text, parent_tags)


def convert_document(source: Path, output: Path, fmt: str, target: str) -> None:
    content = document_html(source, fmt)
    if target == "html":
        output.write_text(
            '<!doctype html><html lang="zh"><head><meta charset="utf-8"><title>转换文档</title></head><body>'
            + content
            + "</body></html>",
            encoding="utf-8",
        )
    elif target == "md":
        soup = BeautifulSoup(content, "html.parser")
        for node in list(soup.find_all(id=True)):
            if node.name != "a":
                anchor = soup.new_tag("a", id=node["id"])
                node.insert_before(anchor)
                del node["id"]
        output.write_text(
            StructuredMarkdown(
                heading_style="ATX",
                bullets="-",
                table_infer_header=True,
                keep_inline_images_in=["td", "th", "a", "h1", "h2", "h3", "h4", "h5", "h6"],
            ).convert(str(soup))
            + "\n",
            encoding="utf-8",
        )
    elif target == "docx":
        writer = DocxWriter()
        writer.blocks(writer.doc, BeautifulSoup(content, "html.parser").children)
        writer.doc.save(output)
