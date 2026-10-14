"""PDF/image conversion contract and isolated worker entry point."""

from __future__ import annotations

import json
import math
import re
import sys
import zipfile
from contextlib import closing
from pathlib import Path

from PIL import Image, ImageOps
from pypdf import PdfReader
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from .converters import MAX_EXPANDED, ConversionError, command

TARGETS = ("png", "jpg", "webp")
MAX_PAGES = 100
MAX_PAGE_PIXELS = 25_000_000
MAX_TOTAL_PIXELS = 100_000_000
MAX_IMAGES = 10


def parse_pages(value: str, count: int) -> list[int]:
    if not value.strip():
        if count > MAX_PAGES:
            raise ConversionError(f"一次最多导出 {MAX_PAGES} 页，请指定页码")
        return list(range(1, count + 1))
    pages: set[int] = set()
    for token in value.replace("，", ",").split(","):
        match = re.fullmatch(r"\s*([0-9]+)\s*(?:-\s*([0-9]+)\s*)?", token)
        if not match:
            raise ConversionError("页码格式无效，请使用 1,3,5-8")
        first, last = int(match[1]), int(match[2] or match[1])
        if first < 1 or last < first or last > count:
            raise ConversionError(f"页码必须位于 1–{count}，且范围起点不能大于终点")
        if last - first + 1 > MAX_PAGES:
            raise ConversionError(f"一次最多导出 {MAX_PAGES} 页")
        pages.update(range(first, last + 1))
        if len(pages) > MAX_PAGES:
            raise ConversionError(f"一次最多导出 {MAX_PAGES} 页")
    return sorted(pages)


def pixel_count(width: float, height: float, dpi: int) -> int:
    if not all(math.isfinite(v) and v > 0 for v in (width, height)):
        raise ConversionError("PDF 页面尺寸无效")
    pixels = math.ceil(width * dpi / 72) * math.ceil(height * dpi / 72)
    if pixels > MAX_PAGE_PIXELS:
        raise ConversionError("单页渲染超过 2500 万像素，请降低清晰度")
    return pixels


def validate_export(source: Path, pages: str, dpi: int) -> list[int]:
    reader = PdfReader(source)
    chosen = parse_pages(pages, len(reader.pages))
    total = 0
    for number in chosen:
        page = reader.pages[number - 1]
        unit = float(page.get("/UserUnit", 1))
        total += pixel_count(float(page.mediabox.width) * unit, float(page.mediabox.height) * unit, dpi)
    if total > MAX_TOTAL_PIXELS:
        raise ConversionError("本次渲染超过 1 亿像素，请减少页数或降低清晰度")
    return chosen


def run_worker(work: Path, specification: dict) -> dict:
    spec = work / "spec.json"
    spec.write_text(json.dumps(specification), encoding="utf-8")
    module = "app.archives" if specification["mode"] == "archive" else "app.pdf_images"
    result = command(
        [sys.executable, "-m", module, str(spec)],
        allow_failure=True,
        kill_group=specification["mode"] in {"archive", "video_process"},
    )
    if result.returncode:
        error = work / "error.json"
        if error.exists():
            raise ConversionError(json.loads(error.read_text(encoding="utf-8"))["error"])
        raise ConversionError(
            "压缩包处理失败，请检查文件或转换引擎"
            if specification["mode"] == "archive"
            else "视频处理失败，请检查片段时间或视频编码"
            if specification["mode"] == "video_process"
            else "PDF 图片处理失败，请检查文件完整性或降低清晰度"
        )
    return json.loads((work / "result.json").read_text(encoding="utf-8"))


def render_pdf(spec: dict, work: Path) -> dict:
    import pypdfium2 as pdfium

    selected = spec["pages"]
    target = spec["target"]
    total_bytes = total_pixels = 0
    files = []
    with pdfium.PdfDocument(spec["source"]) as document:
        # Preflight before allocating any bitmap, using the renderer's effective dimensions.
        for number in selected:
            with closing(document[number - 1]) as page:
                total_pixels += pixel_count(*page.get_size(), spec["dpi"])
        if total_pixels > MAX_TOTAL_PIXELS:
            raise ConversionError("本次渲染超过 1 亿像素，请减少页数或降低清晰度")
        for number in selected:
            filename = f"page_{number:04d}.{target}"
            path = work / filename
            with (
                closing(document[number - 1]) as page,
                closing(page.render(scale=spec["dpi"] / 72, fill_color=(255, 255, 255, 255))) as bitmap,
                bitmap.to_pil() as raw_image,
                raw_image.convert("RGB") as image,
            ):
                options = {"quality": spec["quality"]} if target != "png" else {}
                image.save(path, format={"png": "PNG", "jpg": "JPEG", "webp": "WEBP"}[target], **options)
            total_bytes += path.stat().st_size
            if total_bytes > MAX_EXPANDED:
                raise ConversionError("转换结果超过 512 MB 限制")
            files.append(path)
    if len(files) == 1:
        output = files[0]
    else:
        output = work / "pages.zip"
        # The image payloads are already compressed, avoid doubling conversion work.
        with zipfile.ZipFile(output, "w", zipfile.ZIP_STORED) as archive:
            for path in files:
                archive.write(path, arcname=path.name)
        for path in files:
            path.unlink()
    if output.stat().st_size > MAX_EXPANDED:
        raise ConversionError("转换结果超过 512 MB 限制")
    return {"output": output.name, "pages": selected, "result_count": len(selected)}


def merge_images(spec: dict, work: Path) -> dict:
    output = work / "merged.pdf"
    document = canvas.Canvas(str(output), pageCompression=1)
    total_pixels = 0
    for source in spec["sources"]:
        with Image.open(source) as image:
            image.seek(0)
            total_pixels += image.width * image.height
            if total_pixels > MAX_TOTAL_PIXELS:
                raise ConversionError("合成图片总像素超过 1 亿，请减少图片数量")
            rgba = ImageOps.exif_transpose(image).convert("RGBA")
            rgb = Image.new("RGB", rgba.size, "white")
            rgb.paste(rgba, mask=rgba.getchannel("A"))
            width, height = rgb.size
            if spec["layout"] == "a4":
                pw, ph = landscape(A4) if width > height else A4
                margin = 18
                ratio = min((pw - 2 * margin) / width, (ph - 2 * margin) / height)
                dw, dh = width * ratio, height * ratio
                x, y = (pw - dw) / 2, (ph - dh) / 2
            else:
                pw, ph = width * 72 / spec["dpi"], height * 72 / spec["dpi"]
                x = y = 0
                dw, dh = pw, ph
            document.setPageSize((pw, ph))
            document.drawImage(ImageReader(rgb), x, y, width=dw, height=dh)
            document.showPage()
            rgba.close()
            rgb.close()
    document.save()
    if output.stat().st_size > MAX_EXPANDED:
        raise ConversionError("转换结果超过 512 MB 限制")
    return {"output": output.name, "pages": list(range(1, len(spec["sources"]) + 1)), "result_count": 1}


def main() -> None:
    spec_path = Path(sys.argv[1])
    work = spec_path.parent
    try:
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        if spec["mode"] == "video_process":
            from .video_processing import run

            result = run(spec, work)
        elif spec["mode"] == "image_process":
            from .image_processing import run

            result = run(spec, work)
        elif spec["mode"] == "media":
            from .animated_media import run

            result = run(spec, work)
        else:
            result = render_pdf(spec, work) if spec["mode"] == "export" else merge_images(spec, work)
        (work / "result.json").write_text(json.dumps(result), encoding="utf-8")
    except Exception as exc:
        message = str(exc) if isinstance(exc, ConversionError) else "无法处理文件，请检查文件完整性"
        (work / "error.json").write_text(json.dumps({"error": message}), encoding="utf-8")
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
