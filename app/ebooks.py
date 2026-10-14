"""EPUB 2/3 semantic book import and EPUB 3 export; no resource fetching."""

from __future__ import annotations

import base64
import html
import io
import posixpath
import re
import uuid
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup
from defusedxml import ElementTree as ET

from .converters import ConversionError, FileInfo, safe_name, validate_zip
from .rich_documents import Images, clean_html, convert_document, document_html

NOTES = "保留阅读顺序、目录链接、章节标题、位图封面和内嵌图片；不保留复杂 CSS、固定版式、脚本、音视频或 DRM。外部图片不读取。转 EPUB 时按 H1（无 H1 则 H2）分章，首章前的第一张内嵌图片作为封面。PDF 使用基础书籍排版并含目录与书签。"
MAX_CHAPTERS = 500


@dataclass
class Book:
    title: str
    chapters: list[tuple[str, str, str]]  # anchor, title, HTML
    toc: list[tuple[str, str]]  # title, anchor
    cover: str | None = None
    language: str = "zh"


def local(base: str, reference: str) -> str:
    url = urlsplit(reference)
    if url.scheme or url.netloc or reference.startswith("/") or "\\" in reference:
        raise ConversionError("EPUB 资源须位于压缩包内部")
    path = posixpath.normpath(posixpath.join(posixpath.dirname(base), unquote(url.path)))
    safe_name(path)
    return path


def read(source: Path) -> Book:
    validate_zip(source)
    with zipfile.ZipFile(source) as archive:
        names = archive.namelist()
        if len(set(names)) != len(names):
            raise ConversionError("EPUB 包含重复路径")
        if archive.read("mimetype").strip() != b"application/epub+zip":
            raise ConversionError("文件不是 EPUB")
        if "META-INF/encryption.xml" in names:
            raise ConversionError("暂不支持带加密或字体混淆的 EPUB")

        def xml(path):
            data = archive.read(path)
            if len(data) > 10 * 1024**2:
                raise ConversionError("EPUB 单个文档最多 10 MB")
            return ET.fromstring(data)

        container = xml("META-INF/container.xml")
        roots = container.findall(".//{*}rootfile")
        if not roots:
            raise ConversionError("EPUB 缺少根文档")
        opf = roots[0].get("full-path", "")
        safe_name(opf)
        package = xml(opf)
        title = package.findtext(".//{*}title") or "电子书"
        language = package.findtext(".//{*}language") or "zh"
        manifest = {}
        for item in package.findall(".//{*}manifest/{*}item"):
            key = item.get("id")
            if not key or key in manifest:
                raise ConversionError("EPUB 清单 ID 缺失或重复")
            manifest[key] = (
                local(opf, item.get("href", "")),
                item.get("media-type", ""),
                item.get("properties", "").split(),
            )
        spine = package.find("{*}spine")
        if spine is None:
            raise ConversionError("EPUB 缺少书脊")
        paths = []
        for item in spine.findall("{*}itemref"):
            if item.get("linear", "yes") == "no":
                continue
            entry = manifest.get(item.get("idref"))
            if not entry or entry[1] not in {"application/xhtml+xml", "text/html"}:
                raise ConversionError("EPUB 章节须为 XHTML/HTML")
            if "nav" not in entry[2]:
                paths.append(entry[0])
        if not 1 <= len(paths) <= MAX_CHAPTERS + 1 or len(set(paths)) != len(paths):
            raise ConversionError("EPUB 须包含 1–500 个不重复的文本章节")
        soups, anchors = {}, {}
        for index, path in enumerate(paths):
            xml(path)  # Enforce safe XML and per-document size before HTML parsing.
            soup = BeautifulSoup(archive.read(path), "html.parser")
            soups[path] = soup
            anchors[(path, "")] = f"chapter-{index + 1}"
            for node in soup.find_all(id=True):
                key = str(node["id"])
                if (path, key) in anchors:
                    raise ConversionError("EPUB 章节包含重复锚点")
                anchors[(path, key)] = f"chapter-{index + 1}-id-{len(anchors)}"
        toc = []
        nav = next((entry[0] for entry in manifest.values() if "nav" in entry[2]), None)
        if nav:
            xml(nav)
            navigation = BeautifulSoup(archive.read(nav), "html.parser")
            section = next(
                (
                    node
                    for node in navigation.find_all("nav")
                    if "toc" in str(node.get("epub:type", "")).split()
                ),
                None,
            )
            for node in section.find_all("a", href=True) if section else []:
                ref = urlsplit(node["href"])
                anchor = anchors.get((local(nav, node["href"]), unquote(ref.fragment)))
                if anchor:
                    toc.append((node.get_text(" ", strip=True), anchor))
        else:
            ncx = manifest.get(spine.get("toc"))
            if ncx:
                root = xml(ncx[0])
                for point in root.findall(".//{*}navPoint"):
                    content = point.find("{*}content")
                    if content is not None:
                        ref = content.get("src", "")
                        anchor = anchors.get((local(ncx[0], ref), unquote(urlsplit(ref).fragment)))
                        if anchor:
                            toc.append((point.findtext("{*}navLabel/{*}text") or "章节", anchor))
        images = Images()
        cover_id = next((key for key, entry in manifest.items() if "cover-image" in entry[2]), None)
        if not cover_id:
            cover_id = next(
                (
                    node.get("content")
                    for node in package.findall(".//{*}meta")
                    if node.get("name") == "cover"
                ),
                None,
            )
        cover = images.data_uri(archive.read(manifest[cover_id][0])) if cover_id in manifest else None
        chapters = []
        for path, soup in soups.items():
            anchor = anchors[(path, "")]
            # Cover-only spine pages are represented separately, not as a duplicate chapter.
            cover_node = soup.find("img", src=True)
            if (
                cover
                and cover_node
                and not (soup.body or soup).get_text(strip=True)
                and local(path, cover_node["src"]) == manifest[cover_id][0]
            ):
                continue
            heading = soup.find(re.compile(r"^h[1-6]$"))
            label = next((label for label, link in toc if link == anchor), None) or (
                heading.get_text(" ", strip=True) if heading else Path(path).stem
            )
            body = soup.body or soup
            for node in body.find_all(id=True):
                node["id"] = anchors[(path, str(node["id"]))]
            for node in body.find_all("img", src=True):
                src = str(node["src"])
                if not src.startswith("data:"):
                    node["src"] = images.data_uri(archive.read(local(path, src)))
            for node in body.find_all("a", href=True):
                ref = urlsplit(node["href"])
                if not ref.scheme and not ref.netloc:
                    dest = path if not ref.path else local(path, node["href"])
                    link = anchors.get((dest, unquote(ref.fragment)))
                    node["href"] = "#" + link if link else ""
            content = clean_html(str(body), Images())
            if not heading:
                content = "<h1>" + html.escape(label) + "</h1>" + content
            chapters.append((anchor, label, content))
        return Book(
            title, chapters, toc or [(label, anchor) for anchor, label, _ in chapters], cover, language
        )


def inspect(source: Path) -> FileInfo:
    book = read(source)
    return FileInfo(
        "other",
        "epub",
        ["md", "html", "docx", "pdf"],
        [NOTES],
        chapter_count=len(book.chapters),
        has_cover=bool(book.cover),
    )


def from_document(source: Path, fmt: str) -> Book:
    soup = BeautifulSoup(document_html(source, fmt), "html.parser")
    title = source.stem
    headings = soup.find_all("h1") or soup.find_all("h2")
    if headings:
        title = headings[0].get_text(" ", strip=True)
    # Generated export keeps an explicit cover marker; ordinary inputs use the first image before a chapter.
    first_image = soup.find("img")
    first_heading = headings[0] if headings else None
    cover = None
    if first_image and str(first_image.get("src", "")).startswith("data:"):
        before = first_heading is None or first_image in list(first_heading.previous_elements)
        if before or first_image.get("id") == "book-cover":
            cover = first_image["src"]
            first_image.decompose()
    # Preserve explicit chapter containers in our HTML export.
    sections = soup.find_all("section", id=re.compile(r"^chapter-"), recursive=False)
    if sections:
        chapters = []
        for index, section in enumerate(sections, 1):
            heading = section.find(re.compile(r"^h[1-6]$"))
            label = heading.get_text(" ", strip=True) if heading else f"章节 {index}"
            chapters.append((section["id"], label, section.decode_contents()))
        return Book(title, chapters, [(label, anchor) for anchor, label, _ in chapters], cover)
    # Existing exported TOC links are regenerated, rather than becoming an extra chapter.
    old_toc = soup.find(id="book-toc")
    if old_toc:
        old_toc.decompose()
    for heading in list(soup.find_all(re.compile(r"^h[1-6]$"))):
        if heading.get_text(strip=True) == "目录":
            sibling = heading.find_next_sibling()
            if sibling and sibling.name in {"ul", "ol"} and sibling.find("a", href=re.compile(r"^#")):
                sibling.decompose()
                heading.decompose()
    # Generic HTML may wrap its body in divs/sections; split on top-level headings after unwrapping.
    for wrapper in list(soup.find_all(["div", "section", "article"])):
        wrapper.unwrap()
    chunks, current = [], []
    level = headings[0].name if headings else "h1"
    for node in list(soup.children):
        if getattr(node, "name", None) == level and current:
            chunks.append(current)
            current = []
        current.append(str(node))
    if current:
        chunks.append(current)
    chapters = []
    for nodes in chunks:
        content = "".join(nodes)
        part = BeautifulSoup(content, "html.parser")
        if not part.get_text(strip=True) and not part.find("img"):
            continue
        heading = part.find(re.compile(r"^h[1-6]$"))
        label = heading.get_text(" ", strip=True) if heading else "前言"
        if not heading:
            content = "<h1>" + html.escape(label) + "</h1>" + content
        chapters.append((f"chapter-{len(chapters) + 1}", label, content))
    if not 1 <= len(chapters) <= MAX_CHAPTERS:
        raise ConversionError("文档须包含 1–500 个章节")
    return Book(title, chapters, [(label, anchor) for anchor, label, _ in chapters], cover)


def combined(book: Book) -> str:
    cover = f'<p><img id="book-cover" src="{book.cover}" alt="封面"/></p>' if book.cover else ""
    toc = (
        '<div id="book-toc"><h2>目录</h2><ul>'
        + "".join(
            f'<li><a href="#{html.escape(anchor, quote=True)}">{html.escape(label)}</a></li>'
            for label, anchor in book.toc
        )
        + "</ul></div>"
    )
    return (
        cover
        + toc
        + "".join(f'<section id="{anchor}">{content}</section>' for anchor, _, content in book.chapters)
    )


def write(book: Book, output: Path) -> None:
    identifier = "urn:uuid:" + str(uuid.uuid4())
    manifest, spine, resources = [], [], []
    destinations = {
        anchor: f"chapter-{i}.xhtml#{anchor}" for i, (anchor, _, _) in enumerate(book.chapters, 1)
    }
    for i, (_, _, content) in enumerate(book.chapters, 1):
        for node in BeautifulSoup(content, "html.parser").find_all(id=True):
            destinations[node["id"]] = f"chapter-{i}.xhtml#{node['id']}"

    def xhtml(body, title):
        # Serialize as XML, ensuring <br> and <img> are self-closing and entities are legal.
        soup = BeautifulSoup(body, "html.parser")
        fragment = soup.decode(formatter="minimal")
        return f'<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="{html.escape(book.language, quote=True)}"><head><title>{html.escape(title)}</title></head><body>{fragment}</body></html>'

    if book.cover:
        data = base64.b64decode(book.cover.split(",", 1)[1], validate=True)
        resources.append(("cover.png", data))
        resources.append(("cover.xhtml", xhtml('<img src="cover.png" alt="封面"/>', "封面")))
        manifest += [
            '<item id="cover-image" href="cover.png" media-type="image/png" properties="cover-image"/>',
            '<item id="cover-page" href="cover.xhtml" media-type="application/xhtml+xml"/>',
        ]
        spine.append('<itemref idref="cover-page"/>')
    for i, (anchor, label, content) in enumerate(book.chapters, 1):
        soup = BeautifulSoup(content, "html.parser")
        for node in soup.find_all(id=anchor):
            del node["id"]
        for image in soup.find_all("img"):
            src = str(image.get("src", ""))
            if src.startswith("data:"):
                name = f"image-{i}-{len(resources)}.png"
                resources.append((name, base64.b64decode(src.split(",", 1)[1], validate=True)))
                manifest.append(
                    f'<item id="resource-{len(resources)}" href="{name}" media-type="image/png"/>'
                )
                image["src"] = name
            else:
                image.replace_with(soup.new_string(image.get("alt", "") + " [外部图片未嵌入]"))
        for link in soup.find_all("a", href=True):
            if link["href"].startswith("#"):
                link["href"] = destinations.get(link["href"][1:], link["href"])
        resources.append((f"chapter-{i}.xhtml", xhtml(f'<section id="{anchor}">{soup}</section>', label)))
        manifest.append(
            f'<item id="chapter-{i}" href="chapter-{i}.xhtml" media-type="application/xhtml+xml"/>'
        )
        spine.append(f'<itemref idref="chapter-{i}"/>')
    nav = (
        '<nav epub:type="toc"><h1>目录</h1><ol>'
        + "".join(
            f'<li><a href="{html.escape(destinations.get(anchor, ""), quote=True)}">{html.escape(label)}</a></li>'
            for label, anchor in book.toc
        )
        + "</ol></nav>"
    )
    resources.append(("nav.xhtml", xhtml(nav, "目录")))
    manifest.append('<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>')
    modified = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    opf = f'<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="book-id"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="book-id">{identifier}</dc:identifier><dc:title>{html.escape(book.title)}</dc:title><dc:language>{html.escape(book.language)}</dc:language><meta property="dcterms:modified">{modified}</meta></metadata><manifest>{"".join(manifest)}</manifest><spine>{"".join(spine)}</spine></package>'
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        archive.writestr(
            "META-INF/container.xml",
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0"><rootfiles><rootfile full-path="EPUB/book.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        archive.writestr("EPUB/book.opf", opf)
        for name, content in resources:
            archive.writestr("EPUB/" + name, content)


def pdf(book: Book, output: Path) -> None:
    from PIL import Image as PillowImage
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.platypus import Image, PageBreak, Paragraph, SimpleDocTemplate, Spacer
    from reportlab.platypus.tableofcontents import TableOfContents

    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    styles = getSampleStyleSheet()
    for style in styles.byName.values():
        style.fontName, style.wordWrap = "STSong-Light", "CJK"
    styles["Normal"].leading = 17

    class BookPDF(SimpleDocTemplate):
        def afterFlowable(self, flowable):
            if getattr(flowable, "book_anchor", None):
                anchor = flowable.book_anchor
                self.canv.bookmarkPage(anchor)
                self.canv.addOutlineEntry(flowable.getPlainText(), anchor, 0)
                self.notify("TOCEntry", (0, flowable.getPlainText(), self.page, anchor))

    story = []

    def image(uri):
        data = io.BytesIO(base64.b64decode(uri.split(",", 1)[1], validate=True))
        with PillowImage.open(data) as picture:
            width, height = picture.size
        ratio = min(480 / width, 640 / height, 1)
        return Image(data, width=width * ratio, height=height * ratio)

    story.append(Paragraph(html.escape(book.title), styles["Title"]))
    if book.cover:
        story.extend([image(book.cover), PageBreak()])
    toc = TableOfContents()
    toc.levelStyles = [styles["Normal"]]
    story.extend([Paragraph("目录", styles["Heading1"]), toc, PageBreak()])
    for index, (anchor, label, content) in enumerate(book.chapters):
        if index:
            story.append(PageBreak())
        heading = Paragraph(html.escape(label), styles["Heading1"])
        heading.book_anchor = anchor
        story.append(heading)
        soup = BeautifulSoup(content, "html.parser")
        first = soup.find(re.compile(r"^h[1-6]$"))
        if first and first.get_text(" ", strip=True) == label:
            first.decompose()
        for node in soup.find_all(["p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "pre", "tr", "img"]):
            if node.name == "img":
                if str(node.get("src", "")).startswith("data:"):
                    story.extend([image(node["src"]), Spacer(1, 8)])
            else:
                text = node.get_text("\n" if node.name in {"p", "pre"} else " ", strip=True)
                if text:
                    style = styles["Heading2"] if node.name.startswith("h") else styles["Normal"]
                    story.extend([Paragraph(html.escape(text).replace("\n", "<br/>"), style), Spacer(1, 6)])
    BookPDF(
        str(output), title=book.title, leftMargin=48, rightMargin=48, topMargin=48, bottomMargin=48
    ).multiBuild(story)


def convert(source: Path, output: Path, fmt: str, target: str) -> None:
    book = read(source) if fmt == "epub" else from_document(source, fmt)
    if target == "epub":
        write(book, output)
    elif target == "pdf":
        pdf(book, output)
    else:
        intermediate = output.parent / "book-intermediate.html"
        intermediate.write_text(combined(book), encoding="utf-8")
        try:
            convert_document(intermediate, output, "html", target)
        finally:
            intermediate.unlink(missing_ok=True)
