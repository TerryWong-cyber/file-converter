"""Bounded multi-frame image and video-clip conversion."""

from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageOps
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from .converters import MAX_EXPANDED, ConversionError, command

MAX_FRAMES = 1000
MAX_TOTAL_PIXELS = 100_000_000
DEFAULT_CLIP = {"start": 0.0, "duration": 5.0, "fps": 12, "width": 480}


def frames(image: Image.Image):
    count = getattr(image, "n_frames", 1)
    if count > MAX_FRAMES:
        raise ConversionError("多帧图片最多支持 1000 帧")
    total = 0
    for index in range(count):
        image.seek(index)
        total += image.width * image.height
        if image.width * image.height > Image.MAX_IMAGE_PIXELS or total > MAX_TOTAL_PIXELS:
            raise ConversionError("多帧图片累计超过 1 亿像素，请减少帧数或尺寸")
        yield image


def white_frame(image: Image.Image) -> Image.Image:
    rgba = ImageOps.exif_transpose(image).convert("RGBA")
    rgb = Image.new("RGB", rgba.size, "white")
    rgb.paste(rgba, mask=rgba.getchannel("A"))
    rgba.close()
    return rgb


def animation(source: Path, output: Path, target: str) -> None:
    decoded, durations = [], []
    try:
        with Image.open(source) as image:
            loop = image.info.get("loop")
            for frame in frames(image):
                # Seeking decodes GIF disposal and WebP composition before copying.
                frame.load()
                durations.append(max(10, int(frame.info.get("duration", 100))))
                decoded.append(frame.convert("RGBA"))
                decoded[-1].info.pop("loop", None)
        options = {"save_all": True, "append_images": decoded[1:], "duration": durations}
        if target == "webp":
            # GIF loop counts repeats; WebP loop counts total plays (0 means infinite).
            options.update(lossless=True, loop=0 if loop == 0 else (loop + 1 if loop is not None else 1))
        else:
            options.update(disposal=2, optimize=False)
            if loop != 1:
                options["loop"] = 0 if loop == 0 else max(0, (loop or 1) - 1)
        decoded[0].save(output, format=target.upper(), **options)
    finally:
        for frame in decoded:
            frame.close()


def tiff_pdf(source: Path, output: Path) -> int:
    document = canvas.Canvas(str(output), pageCompression=1)
    count = 0
    with Image.open(source) as image:
        for frame in frames(image):
            with white_frame(frame) as rgb:
                # Match existing image-to-PDF default: one pixel = one point.
                width, height = rgb.size
                document.setPageSize((width, height))
                document.drawImage(ImageReader(rgb), 0, 0, width=width, height=height)
                document.showPage()
                count += 1
    document.save()
    return count


def media(source: Path, output: Path, fmt: str, target: str, caps: dict, options: dict | None = None):
    ffmpeg = caps.get("ffmpeg")
    if not ffmpeg:
        raise ConversionError("音视频引擎未安装，请先安装 FFmpeg")
    args = [
        ffmpeg,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-protocol_whitelist",
        "file,pipe",
        "-threads",
        "2",
    ]
    if fmt == "gif":
        args += ["-ignore_loop", "1"]
    else:
        clip = DEFAULT_CLIP | (options or {})
        args += ["-ss", str(clip["start"])]
    args += ["-i", str(source), "-an", "-map", "0:v:0", "-filter_complex_threads", "1"]
    if target == "mp4":
        args += [
            "-vf",
            "pad=ceil(iw/2)*2:ceil(ih/2)*2:color=white,format=yuv420p",
            "-c:v",
            "libx264",
            "-movflags",
            "+faststart",
        ]
    else:
        scale = f"fps={clip['fps']},scale=w='min(iw,{clip['width']})':h=-1:flags=lanczos,setsar=1"
        args += ["-t", str(clip["duration"]), "-frames:v", str(max(1, math.ceil(clip["duration"] * clip["fps"])))]
        if target == "gif":
            args += [
                "-filter_complex",
                f"[0:v:0]{scale},split[a][b];[a]palettegen[p];[b][p]paletteuse",
                "-loop",
                "0",
            ]
            # The complex graph owns its output; remove the explicit input mapping.
            index = args.index("-map")
            del args[index : index + 2]
        else:
            args += ["-vf", scale, "-c:v", "libwebp_anim", "-lossless", "0", "-quality", "80", "-loop", "0"]
    command(args + ["-threads", "2", str(output)], output_limit=output)
    if not output.exists() or output.stat().st_size == 0:
        raise ConversionError("所选片段没有视频帧，请检查起始时间")
    if target in {"gif", "webp"}:
        try:
            with Image.open(output) as image:
                image.load()
        except (OSError, Image.UnidentifiedImageError) as exc:
            raise ConversionError("所选片段没有视频帧，请检查起始时间") from exc


def run(spec: dict, work: Path) -> dict:
    source, target = Path(spec["source"]), spec["target"]
    output = work / ("result." + target)
    count = 1
    if spec["format"] == "tiff" and target == "pdf":
        count = tiff_pdf(source, output)
    elif spec["format"] in {"gif", "webp"} and target in {"gif", "webp"}:
        animation(source, output, target)
    else:
        media(source, output, spec["format"], target, spec["caps"], spec.get("options"))
    if output.stat().st_size > MAX_EXPANDED:
        raise ConversionError("转换结果超过 512 MB 限制")
    return {
        "output": output.name,
        "pages": list(range(1, count + 1)) if target == "pdf" else [],
        "result_count": 1,
    }
