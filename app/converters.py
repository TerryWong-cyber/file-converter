from __future__ import annotations

import html
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import tarfile
import tempfile
import time
import warnings
import zipfile
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import imageio_ffmpeg
from docx import Document
from PIL import Image, ImageOps, features
from pillow_heif import register_heif_opener
from pypdf import PdfReader
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

from .config import MIB, TIMEOUT

Image.MAX_IMAGE_PIXELS = 40_000_000
register_heif_opener(thumbnails=False, decode_threads=2)
warnings.filterwarnings("error", category=Image.DecompressionBombWarning)
IMAGE_FORMATS = {
    "JPEG": "jpg",
    "PNG": "png",
    "WEBP": "webp",
    "GIF": "gif",
    "BMP": "bmp",
    "TIFF": "tiff",
    "ICO": "ico",
    "AVIF": "avif",
    "HEIF": "heif",
}
ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)


def image_inputs() -> list[str]:
    formats = [f for f in IMAGE_FORMATS.values() if f != "avif" or features.check("avif")] + ["heic"]
    try:
        import cairosvg  # noqa: F401
    except (ImportError, OSError):
        return formats
    return formats + ["svg"]


def image_targets(fmt: str) -> list[str]:
    return [f for f in image_inputs() if f not in {fmt, "heic", "heif", "svg"}] + ["pdf"]


def render_svg(source: Path, output: Path | None = None, target: str = "png") -> None:
    # The fetcher also covers CSS imports, fonts and nested image references.
    try:
        from cairosvg.parser import Tree
        from cairosvg.surface import PDFSurface, PNGSurface
    except (ImportError, OSError) as exc:
        raise ConversionError("SVG 引擎不可用，请安装 Cairo 并配置动态库搜索路径") from exc

    def deny_fetch(url, resource_type):
        raise ConversionError("SVG 不支持外部或嵌入资源，请将内容转换为内联矢量路径")

    class LimitedPNGSurface(PNGSurface):
        def _create_surface(self, width, height):
            if not all(math.isfinite(v) and v >= 1 for v in (width, height)) or (
                math.ceil(width) * math.ceil(height) > Image.MAX_IMAGE_PIXELS
            ):
                raise ConversionError("SVG 尺寸无效或超过 4000 万像素")
            return super()._create_surface(width, height)

    if source.stat().st_size > 10 * MIB:
        raise ConversionError("SVG 最多支持 10 MB")
    try:
        import tinycss2
        from defusedxml import ElementTree

        data = source.read_bytes()
        root = ElementTree.fromstring(data)
        for node in root.iter():
            for attribute, value in node.attrib.items():
                if attribute.split("}")[-1] == "href" and value.strip() and not value.strip().startswith("#"):
                    deny_fetch(value, "reference")
            if node.tag.split("}")[-1] == "style":
                for rule in tinycss2.parse_stylesheet(node.text or "", skip_comments=True):
                    if rule.type == "at-rule" and rule.lower_at_keyword == "import":
                        deny_fetch("", "css")
        tree = Tree(bytestring=data, url_fetcher=deny_fetch, unsafe=False)
        if tree.tag != "svg":
            raise ConversionError("文件内容不是 SVG")
        # Check and render with bounded raster dimensions, even for PDF output.
        surface = LimitedPNGSurface(tree, str(output) if output and target == "png" else None, 96)
        surface.finish()
        if output and target == "pdf":
            PDFSurface(tree, str(output), 96).finish()
    except ConversionError:
        raise
    except Exception as exc:
        raise ConversionError("无法读取 SVG，请检查尺寸、XML 内容及资源引用") from exc


ARCHIVES = {"zip", "7z", "tar", "tar.gz", "tar.bz2", "tar.xz"}
MEDIA_EXT = {"mp4", "mov", "mkv", "avi", "webm", "mp3", "wav", "flac", "aac", "m4a", "ogg"}
OFFICE = {"doc", "docx", "odt", "rtf", "xls", "xlsx", "ods", "ppt", "pptx", "odp"}
MAX_EXPANDED = 512 * MIB
MAX_MEMBERS = 2000


class ConversionError(ValueError):
    pass


@dataclass
class FileInfo:
    category: str
    format: str
    targets: list[str]
    warnings: list[str]
    page_count: int | None = None
    frame_count: int | None = None
    sheets: list[str] | None = None
    chapter_count: int | None = None
    has_cover: bool | None = None
    cue_count: int | None = None
    video_edit: dict | None = None


def command(
    args: list[str],
    timeout: int = TIMEOUT,
    allow_failure: bool = False,
    output_limit: Path | None = None,
    cwd: Path | None = None,
    kill_group: bool = False,
) -> subprocess.CompletedProcess:
    if output_limit is None and not kill_group:
        try:
            result = subprocess.run(args, capture_output=True, timeout=timeout, check=False, cwd=cwd)
        except subprocess.TimeoutExpired as exc:
            raise ConversionError("处理超时，请缩短文件或减小文件大小") from exc
    else:
        with (
            tempfile.TemporaryFile() as stdout,
            tempfile.TemporaryFile() as stderr,
            subprocess.Popen(
                args, stdout=stdout, stderr=stderr, cwd=cwd, start_new_session=kill_group
            ) as process,
        ):
            deadline = time.monotonic() + timeout
            try:
                while process.poll() is None:
                    if time.monotonic() > deadline:
                        raise ConversionError("处理超时，请缩短文件或减小文件大小")
                    if (
                        output_limit is not None
                        and output_limit.exists()
                        and output_limit.stat().st_size > MAX_EXPANDED
                    ):
                        raise ConversionError("转换结果超过 512 MB 限制")
                    time.sleep(0.05)
            finally:
                if kill_group and hasattr(os, "killpg"):
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                if process.poll() is None:
                    process.kill()
                    process.wait()
            stdout.seek(0)
            stderr.seek(0)
            result = subprocess.CompletedProcess(
                args, process.returncode, stdout.read(65536), stderr.read(65536)
            )
    if result.returncode and not allow_failure:
        raise ConversionError("转换引擎无法处理此文件，文件可能损坏或使用了不支持的编码")
    return result


def ffmpeg_path() -> str | None:
    try:
        return os.getenv("CONVERTER_FFMPEG") or shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe()
    except (RuntimeError, OSError):
        return None


def rar_encoder_path() -> str | None:
    candidate = os.getenv("CONVERTER_RAR") or shutil.which("rar")
    if not candidate:
        return None
    resolved = shutil.which(candidate)
    if not resolved:
        return None
    try:
        probe = command([resolved, "-cfg-", "-?"], timeout=10, allow_failure=True)
        banner = (probe.stdout + probe.stderr).decode(errors="replace")
        match = re.search(r"(?m)^RAR\s+(\d+)\.", banner)
        return (
            str(Path(resolved).resolve()) if probe.returncode == 0 and match and int(match[1]) >= 5 else None
        )
    except (OSError, ConversionError):
        return None


def capabilities() -> dict:
    ffmpeg = ffmpeg_path()
    encoders = ""
    if ffmpeg:
        try:
            encoders = command([ffmpeg, "-hide_banner", "-encoders"], timeout=10).stdout.decode(
                errors="replace"
            )
        except (OSError, ConversionError):
            ffmpeg = None
    audio = {
        "mp3": "libmp3lame",
        "wav": "pcm_s16le",
        "flac": "flac",
        "m4a": "aac",
        "aac": "aac",
        "ogg": "libvorbis",
    }
    video = {"mp4": "libx264", "mov": "libx264", "mkv": "libx264", "webm": "libvpx-vp9"}
    return {
        "rar_encoder": rar_encoder_path(),
        "rar": bool(
            shutil.which("unrar")
            or shutil.which("unar")
            or shutil.which("7z")
            or shutil.which("7zz")
            or shutil.which("bsdtar")
        ),
        "ffmpeg": ffmpeg,
        "gif_mp4": bool(re.search(r"\blibx264\b", encoders)),
        "animation": (["gif"] if re.search(r"\bgif\b", encoders) else [])
        + (["webp"] if re.search(r"\blibwebp_anim\b", encoders) else []),
        "libreoffice": shutil.which("libreoffice") or shutil.which("soffice"),
        "audio": [fmt for fmt, codec in audio.items() if re.search(r"\b" + codec + r"\b", encoders)],
        "video": [
            fmt
            for fmt, codec in video.items()
            if re.search(r"\b" + codec + r"\b", encoders)
            and re.search(r"\b" + ("libopus" if fmt == "webm" else "aac") + r"\b", encoders)
        ],
    }


def extension(name: str) -> str:
    lowered = name.lower()
    for suffix in ("tar.gz", "tar.bz2", "tar.xz"):
        if lowered.endswith("." + suffix):
            return suffix
    return {"jpeg": "jpg", "tif": "tiff", "tgz": "tar.gz", "htm": "html"}.get(
        Path(lowered).suffix[1:], Path(lowered).suffix[1:]
    )


def validate_zip(path: Path) -> None:
    with zipfile.ZipFile(path) as archive:
        items = archive.infolist()
        if len(items) > MAX_MEMBERS or sum(item.file_size for item in items) > MAX_EXPANDED:
            raise ConversionError("压缩包解压后过大或条目过多")
        for item in items:
            safe_name(item.filename)
            if item.flag_bits & 1:
                raise ConversionError("暂不支持加密压缩包")
            mode = item.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise ConversionError("暂不支持包含符号链接的压缩包")


def safe_name(name: str) -> None:
    normalized = name.replace("\\", "/")
    p = PurePosixPath(normalized)
    if not normalized or p.is_absolute() or ".." in p.parts or ":" in normalized or "\x00" in normalized:
        raise ConversionError("压缩包包含不安全的文件路径")


def inspect_file(path: Path, name: str, caps: dict) -> FileInfo:
    from .archives import NOTES, STREAMS, isolated_inspect

    with path.open("rb") as stream:
        head = stream.read(8)
    fmt = (
        "7z"
        if head.startswith(b"7z\xbc\xaf\x27\x1c")
        else "rar"
        if head.startswith(b"Rar!\x1a\x07")
        else "gz"
        if head.startswith(b"\x1f\x8b")
        else "bz2"
        if head.startswith(b"BZh")
        else "xz"
        if head.startswith(b"\xfd7zXZ\x00")
        else None
    )
    if fmt:
        if fmt == "rar" and not caps.get("rar"):
            raise ConversionError("RAR 解码引擎未安装，请安装 unar、unrar 或支持 RAR 的 7-Zip")
        isolated_inspect(path, fmt)
        if fmt in {"7z", "rar"}:
            return FileInfo(
                "archive",
                fmt,
                [target for target in ("zip", "7z") if target != fmt]
                + (["rar"] if fmt == "7z" and caps.get("rar_encoder") else [])
                + list(STREAMS),
                [NOTES, "GZ/BZ2/XZ 压缩整个源文件。"],
            )
        try:
            with tarfile.open(path):
                pass
        except tarfile.ReadError:
            return FileInfo(
                "archive", fmt, ["original"], ["单文件压缩流：解压恢复完整字节，不展开目录；最多 512 MB。"]
            )
    info = _inspect_file(path, "input." + fmt if fmt else name, caps)
    if info.category == "archive" and info.format == "zip" and caps.get("rar_encoder"):
        info.targets.append("rar")
    if info.format in {"md", "html", "docx"}:
        info.targets.append("epub")
        info.warnings.append("EPUB 按 H1（无 H1 则 H2）分章，首章前的首张内嵌位图作为封面；生成章节目录。")
    info.targets.extend(target for target in STREAMS if target not in info.targets)
    info.warnings.append("GZ/BZ2/XZ 压缩整个源文件；与 TAR 打包格式不同。")
    return info


def _inspect_file(path: Path, name: str, caps: dict) -> FileInfo:
    ext = extension(name)
    with path.open("rb") as stream:
        head = stream.read(1024)
    notes: list[str] = []
    if ext in {"srt", "vtt", "ass"} or head.lstrip(b"\xef\xbb\xbf").startswith(b"WEBVTT"):
        from .other_worker import inspect

        return inspect(path, "vtt" if head.lstrip(b"\xef\xbb\xbf").startswith(b"WEBVTT") else ext)
    svg_root = re.match(
        rb"^\s*(?:<\?xml[^>]*>\s*)?(?:<!--.*?-->\s*)*<(?:[A-Za-z_][\w.-]*:)?svg(?:\s|>)",
        head.lstrip(b"\xef\xbb\xbf"),
        re.DOTALL,
    )
    if ext == "svg" or svg_root:
        render_svg(path)
        return FileInfo("image", "svg", ["png", "pdf"], ["SVG 按静态内容渲染；不支持外部或嵌入资源。"])
    try:
        with Image.open(path) as picture:
            fmt = IMAGE_FORMATS.get(picture.format)
            if not fmt:
                raise ConversionError("暂不支持此图片格式")
            frame_count = getattr(picture, "n_frames", 1)
            animated = frame_count > 1
            if fmt in {"gif", "webp", "tiff"}:
                from .animated_media import frames

                for _ in frames(picture):
                    pass
                picture.seek(0)
            picture.verify()
        if animated:
            notes.append("GIF ↔ WebP 保留动画；TIFF 转 PDF 每帧一页；其他图片目标仅保留首帧。")
        notes.append("JPG / BMP 不支持透明度，透明区域将填充为白色。")
        targets = image_targets(fmt)
        if fmt == "gif" and caps.get("gif_mp4"):
            targets.append("mp4")
            notes.append("GIF 转 MP4 播放一轮，输出无音轨；MP4 不支持透明度。")
        return FileInfo(
            "image",
            fmt,
            targets,
            notes + ["ICO 包含 16–256 像素七种尺寸，保持比例并透明补边。"],
            page_count=frame_count if fmt == "tiff" else None,
            frame_count=frame_count,
        )
    except (Image.UnidentifiedImageError, OSError):
        pass
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ConversionError("图片像素过大，最多支持 4000 万像素") from exc
    if head.startswith(b"%PDF-"):
        reader = PdfReader(path)
        if reader.is_encrypted:
            raise ConversionError("暂不支持加密 PDF")
        if not reader.pages:
            raise ConversionError("PDF 不包含可转换的页面")
        if len(reader.pages) > 1000:
            raise ConversionError("PDF 最多支持 1000 页")
        return FileInfo(
            "document",
            "pdf",
            ["txt", "png", "jpg", "webp"],
            ["转图片保留页面外观；多页导出为 ZIP，单页直接下载图片。TXT 仅提取文字层，不包含 OCR。"],
            len(reader.pages),
        )
    if zipfile.is_zipfile(path):
        validate_zip(path)
        if ext == "epub":
            from .other_worker import inspect

            return inspect(path, "epub")
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
            office_fmt = (
                "docx"
                if "word/document.xml" in names
                else "xlsx"
                if "xl/workbook.xml" in names
                else "pptx"
                if "ppt/presentation.xml" in names
                else None
            )
            if "mimetype" in names:
                odf = z.read("mimetype")
                if odf.strip() == b"application/epub+zip":
                    from .other_worker import inspect

                    return inspect(path, "epub")
                office_fmt = {
                    b"application/vnd.oasis.opendocument.text": "odt",
                    b"application/vnd.oasis.opendocument.spreadsheet": "ods",
                    b"application/vnd.oasis.opendocument.presentation": "odp",
                }.get(odf, office_fmt)
        if office_fmt == "xlsx":
            from .tabular import inspect_table

            return inspect_table(path, "xlsx", caps)
        if office_fmt:
            return office_info(office_fmt, caps)
        return FileInfo(
            "archive", "zip", sorted(ARCHIVES - {"zip"}), ["重新打包全部文件；不支持加密压缩包和符号链接。"]
        )
    if head.startswith(b"\xd0\xcf\x11\xe0") and ext in {"doc", "xls", "ppt"}:
        return office_info(ext, caps)
    if head.startswith(b"{\\rtf"):
        return office_info("rtf", caps)
    try:
        with tarfile.open(path) as archive:
            total = 0
            for index, member in enumerate(archive):
                safe_name(member.name)
                total += member.size
                if index >= MAX_MEMBERS or total > MAX_EXPANDED:
                    raise ConversionError("压缩包解压后过大或条目过多")
                if not (member.isfile() or member.isdir()):
                    raise ConversionError("暂不支持含链接或特殊文件的压缩包")
        fmt = (
            "tar.gz"
            if head[:2] == b"\x1f\x8b"
            else "tar.bz2"
            if head[:3] == b"BZh"
            else "tar.xz"
            if head[:6] == b"\xfd7zXZ\x00"
            else "tar"
        )
        return FileInfo(
            "archive", fmt, sorted(ARCHIVES - {fmt, "7z"}), ["重新打包全部文件；不支持加密压缩包和符号链接。"]
        )
    except tarfile.ReadError:
        pass
    if ext in MEDIA_EXT:
        if not caps["ffmpeg"]:
            raise ConversionError("音视频引擎未安装，请先安装 FFmpeg")
        result = command(
            [caps["ffmpeg"], "-hide_banner", "-protocol_whitelist", "file,pipe", "-i", str(path)],
            timeout=20,
            allow_failure=True,
        )
        probe = result.stderr.decode(errors="replace")
        video = any(
            "Video:" in line and "attached pic" not in line
            for line in probe.splitlines()
            if "Stream " in line
        )
        audio = bool(re.search(r"Stream .*Audio:", probe))
        if not (video or audio) or "Input #" not in probe:
            raise ConversionError("无法识别音视频内容，请检查文件是否损坏")
        container_match = re.search(r"Input #0, ([^:]+), from", probe)
        container = container_match.group(1) if container_match else ""
        if "mov,mp4" in container:
            fmt = "mov" if head[8:12] == b"qt  " else "mp4" if video else "m4a"
        elif "matroska,webm" in container:
            fmt = "webm" if b"webm" in head else "mkv"
        else:
            fmt = next(
                (
                    candidate
                    for candidate in ("mp3", "wav", "flac", "aac", "ogg", "avi")
                    if candidate in container.split(",")
                ),
                None,
            )
        if not fmt:
            raise ConversionError("暂不支持此音视频容器格式")
        targets = (caps["video"] + caps.get("animation", []) if video else []) + (
            caps["audio"] if audio else []
        )
        notes = ["音视频将重新编码。视频转音频仅保留音轨，视频输出仅保留首个视频和音频轨。"]
        if video and caps.get("animation"):
            notes.append("转 GIF/WebP 默认截取前 5 秒，12 FPS，最大宽度 480；不含音频。")
        from .video_processing import probe_metadata

        return FileInfo(
            "video" if video else "audio", fmt, [f for f in targets if f != fmt], notes,
            video_edit=probe_metadata(probe, caps, fmt) if video else None,
        )
    if ext in {"csv", "tsv", "json"}:
        from .tabular import inspect_table

        return inspect_table(path, ext, caps)
    if ext in {"txt", "md", "html"}:
        if path.stat().st_size > 10 * MIB:
            raise ConversionError("文本类文档最多支持 10 MB")
        text = path.read_text(encoding="utf-8-sig")
        if "\x00" in text or any(ord(c) < 32 and c not in "\r\n\t" for c in text):
            raise ConversionError("文件不是有效的 UTF-8 文本")
        if ext == "html" and not re.search(
            r"<\s*(?:html|!doctype|head|body|p|div|h[1-6]|table|ul|ol|img|blockquote|pre|section|article)\b",
            text,
            re.IGNORECASE,
        ):
            raise ConversionError("文件内容不是 HTML")
        return FileInfo(
            "document",
            ext,
            [f for f in ("txt", "md", "html", "docx", "pdf") if f != ext],
            [
                document_notes(),
                "仅支持 UTF-8 文本；TXT 输出提取文字。PDF 在 LibreOffice 可用时保留结构，否则使用文字排版。",
            ],
        )
    if ext == "epub":
        raise ConversionError("文件不是有效 EPUB")
    if ext not in set(image_inputs()) | MEDIA_EXT | OFFICE | ARCHIVES | {"rar", "gz", "bz2", "xz", "pdf"}:
        return FileInfo("archive", "file", [], ["此文件仅支持 GZ/BZ2/XZ 单文件压缩。"])
    raise ConversionError("暂不支持此文件类型；请查看支持格式列表")


def office_info(fmt: str, caps: dict) -> FileInfo:
    if caps["libreoffice"]:
        group = (
            {"pdf", "docx", "odt", "rtf", "txt"}
            if fmt in {"doc", "docx", "odt", "rtf"}
            else {"pdf", "xlsx", "ods", "csv"}
            if fmt in {"xls", "xlsx", "ods"}
            else {"pdf", "pptx", "odp"}
        )
        return FileInfo(
            "document",
            fmt,
            sorted((group | ({"md", "html"} if fmt == "docx" else set())) - {fmt}),
            [document_notes()]
            if fmt == "docx"
            else ["Office 转换由 LibreOffice 完成，复杂字体或排版可能变化。表格转 CSV 仅保留当前工作表。"],
        )
    if fmt == "docx":
        return FileInfo(
            "document",
            fmt,
            ["txt", "md", "html", "pdf"],
            [document_notes(), "PDF 输出当前仅提取文字；安装 LibreOffice 可启用完整 Office 转换。"],
        )
    raise ConversionError("此 Office 文件需要 LibreOffice 引擎，请安装后重试")


def document_notes() -> str:
    from .rich_documents import NOTES

    return NOTES


def document_text(source: Path, fmt: str) -> str:
    if fmt == "pdf":
        text = "\n\n".join(page.extract_text() or "" for page in PdfReader(source).pages)
        if not text.strip():
            raise ConversionError("此 PDF 没有可提取的文字，扫描件需要 OCR（第一版暂不支持）")
        return text
    if fmt == "docx":
        doc = Document(source)
        parts = [p.text for p in doc.paragraphs]
        parts.extend("\t".join(c.text for c in row.cells) for table in doc.tables for row in table.rows)
        return "\n".join(parts)
    text = source.read_text(encoding="utf-8-sig")
    if fmt in {"html", "md"}:
        from .rich_documents import document_html, text_blocks

        text = "\n\n".join(text_blocks(document_html(source, fmt, preserve_front_matter=True)))
    return text


def convert(source: Path, output: Path, info: FileInfo, target: str, caps: dict) -> Path | None:
    if target not in info.targets:
        raise ConversionError("不支持此转换目标")
    if info.format in {"epub", "srt", "vtt", "ass"} and target not in {"gz", "bz2", "xz"} or target == "epub":
        from .other_worker import worker

        result = worker(output.parent, {"source": str(source), "format": info.format, "target": target})
        generated = output.parent / result["output"]
        if generated != output:
            generated.replace(output)
        return output
    if target in {"gz", "bz2", "xz", "original", "7z", "rar"} or info.format in {"7z", "rar"}:
        from .archives import run

        run(
            {
                "source": str(source),
                "format": info.format,
                "target": target,
                "rar_encoder": caps.get("rar_encoder"),
            },
            output.parent,
        )
        generated = output.parent / ("result.bin" if target == "original" else "result." + target)
        if generated != output:
            generated.replace(output)
        return output
    if (
        (info.format in {"gif", "webp"} and target in {"gif", "webp", "mp4"})
        or (info.format == "tiff" and target == "pdf")
        or (info.category == "video" and target in {"gif", "webp"})
    ):
        from .animated_media import run

        run({"source": str(source), "format": info.format, "target": target, "caps": caps}, output.parent)
        generated = output.parent / ("result." + target)
        if generated != output:
            generated.replace(output)
        return
    if info.format in {"csv", "tsv", "json", "xlsx"} and target in {"csv", "tsv", "json", "xlsx"}:
        from .tabular import convert_table

        result = convert_table(source, output, info.format, target)
        return output.parent / result["output"]
    if info.category == "image":
        if info.format == "svg":
            render_svg(source, output, target)
            return
        with Image.open(source) as image:
            image.seek(0)
            frame = ImageOps.exif_transpose(image).convert("RGBA")
            if target in {"jpg", "bmp", "pdf"}:
                bg = Image.new("RGB", frame.size, "white")
                bg.paste(frame, mask=frame.getchannel("A"))
                frame = bg
            if target == "gif":
                frame = frame.convert("P", palette=Image.Palette.ADAPTIVE)
            if target == "ico":
                fitted = ImageOps.contain(frame, (256, 256), Image.Resampling.LANCZOS)
                icon = Image.new("RGBA", (256, 256))
                icon.paste(fitted, ((256 - fitted.width) // 2, (256 - fitted.height) // 2))
                icon.save(output, format="ICO", sizes=[(size, size) for size in ICO_SIZES])
                return
            frame.save(
                output,
                format="PDF" if target == "pdf" else {v: k for k, v in IMAGE_FORMATS.items()}[target],
                **({"max_threads": 2} if target == "avif" else {}),
            )
    elif info.category in {"video", "audio"}:
        args = [
            caps["ffmpeg"],
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-protocol_whitelist",
            "file,pipe",
            "-i",
            str(source),
        ]
        if target in caps["audio"]:
            codecs = {
                "mp3": "libmp3lame",
                "wav": "pcm_s16le",
                "flac": "flac",
                "m4a": "aac",
                "aac": "aac",
                "ogg": "libvorbis",
            }
            args += ["-map", "0:a:0", "-vn", "-c:a", codecs[target]]
        else:
            args += [
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-vf",
                "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                "-c:v",
                "libvpx-vp9" if target == "webm" else "libx264",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "libopus" if target == "webm" else "aac",
            ]
            if target in {"mp4", "mov"}:
                args += ["-movflags", "+faststart"]
        command(args + ["-threads", "2", str(output)], output_limit=output)
    elif info.category == "archive":
        repackage(source, output, target)
    elif info.format in {"md", "html", "docx"} and target in {"md", "html", "docx"}:
        from .rich_documents import convert_document

        convert_document(source, output, info.format, target)
    elif info.format in {"md", "html"} and target == "pdf" and caps["libreoffice"]:
        from .rich_documents import convert_document

        structured = output.parent / "structured.docx"
        try:
            convert_document(source, structured, info.format, "docx")
            convert(structured, output, FileInfo("document", "docx", ["pdf"], []), "pdf", caps)
        finally:
            structured.unlink(missing_ok=True)
    elif info.format in OFFICE and caps["libreoffice"]:
        profile = output.parent / "office-profile"
        office_out = output.parent / "office-output"
        office_out.mkdir()
        command(
            [
                caps["libreoffice"],
                f"-env:UserInstallation={profile.as_uri()}",
                "--headless",
                "--convert-to",
                target,
                "--outdir",
                str(office_out),
                str(source),
            ]
        )
        generated = list(office_out.glob("*." + target))
        if len(generated) != 1 or not generated[0].stat().st_size:
            raise ConversionError("LibreOffice 未生成有效结果")
        shutil.move(generated[0], output)
        shutil.rmtree(profile, ignore_errors=True)
        shutil.rmtree(office_out, ignore_errors=True)
    else:
        text = document_text(source, info.format)
        if len(text) > 2_000_000:
            raise ConversionError("文档文字量过大，最多支持 200 万字符")
        if target == "txt":
            output.write_text(text, encoding="utf-8")
        elif target == "md":
            from markdownify import markdownify

            output.write_text(markdownify("<pre>" + html.escape(text) + "</pre>") + "\n", encoding="utf-8")
        elif target == "html":
            output.write_text(
                '<!doctype html><html lang="zh"><meta charset="utf-8"><title>转换文档</title><body><pre style="white-space:pre-wrap">'
                + html.escape(text)
                + "</pre></body></html>",
                encoding="utf-8",
            )
        elif target == "docx":
            doc = Document()
            for line in text.splitlines():
                doc.add_paragraph(line)
            doc.save(output)
        elif target == "pdf":
            pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
            style = getSampleStyleSheet()["Normal"]
            style.fontName, style.fontSize, style.leading, style.wordWrap = "STSong-Light", 11, 17, "CJK"
            story = []
            paragraphs = text.split("\n\n") if info.format in {"md", "html"} else text.splitlines()
            for paragraph in paragraphs:
                markup = html.escape(paragraph).replace("\n", "<br/>")
                story.extend([Paragraph(markup or "&#160;", style), Spacer(1, 4)])
            SimpleDocTemplate(str(output)).build(story or [Paragraph("&#160;", style)])
    if not output.exists():
        raise ConversionError("未生成转换结果")
    if output.stat().st_size > MAX_EXPANDED:
        output.unlink()
        raise ConversionError("转换结果超过 512 MB 限制")


def repackage(source: Path, output: Path, target: str) -> None:
    # Stream members without extracting paths to the filesystem.
    total = 0
    count = 0
    with (
        zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED)
        if target == "zip"
        else tarfile.open(
            output, {"tar": "w", "tar.gz": "w:gz", "tar.bz2": "w:bz2", "tar.xz": "w:xz"}[target]
        ) as dst,
        zipfile.ZipFile(source) if zipfile.is_zipfile(source) else tarfile.open(source) as src,
    ):
        members = src.infolist() if isinstance(src, zipfile.ZipFile) else src
        for member in members:
            is_zip = isinstance(src, zipfile.ZipFile)
            name = member.filename if is_zip else member.name
            safe_name(name)
            size = member.file_size if is_zip else member.size
            directory = member.is_dir() if is_zip else member.isdir()
            count += 1
            total += size
            if count > MAX_MEMBERS or total > MAX_EXPANDED:
                raise ConversionError("压缩包解压后超过安全限制")
            if not is_zip and not (member.isfile() or directory):
                raise ConversionError("压缩包包含特殊文件")
            if is_zip and stat.S_ISLNK(member.external_attr >> 16):
                raise ConversionError("压缩包包含符号链接")
            if directory:
                if isinstance(dst, zipfile.ZipFile):
                    dst.writestr(name.rstrip("/") + "/", b"")
                else:
                    item = tarfile.TarInfo(name)
                    item.type = tarfile.DIRTYPE
                    dst.addfile(item)
                continue
            stream = src.open(member) if is_zip else src.extractfile(member)
            with stream:
                if isinstance(dst, zipfile.ZipFile):
                    with dst.open(name, "w", force_zip64=True) as writer:
                        shutil.copyfileobj(stream, writer, length=MIB)
                else:
                    item = tarfile.TarInfo(name)
                    item.size = size
                    dst.addfile(item, stream)
