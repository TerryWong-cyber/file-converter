"""Single-frame bitmap operations in the existing isolated image worker."""

from pathlib import Path
from typing import Literal

from PIL import Image, ImageOps
from pydantic import BaseModel, ConfigDict, Field

from .converters import MAX_EXPANDED, ConversionError

MAX_PIXELS = 40_000_000


class Crop(BaseModel):
    model_config = ConfigDict(extra="forbid")
    x: int = Field(ge=0, strict=True)
    y: int = Field(ge=0, strict=True)
    width: int = Field(gt=0, strict=True)
    height: int = Field(gt=0, strict=True)


class ImageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: Literal["jpg", "png", "webp", "avif"] = "jpg"
    quality: int = Field(default=85, ge=1, le=100, strict=True)
    crop: Crop | None = None
    width: int | None = Field(default=None, ge=1, le=20000, strict=True)
    height: int | None = Field(default=None, ge=1, le=20000, strict=True)
    resize_mode: Literal["contain", "stretch"] = "contain"
    allow_upscale: bool = Field(default=False, strict=True)
    rotate: Literal[0, 90, 180, 270] = 0
    flip_horizontal: bool = Field(default=False, strict=True)
    flip_vertical: bool = Field(default=False, strict=True)


def metadata(path: Path, category: str, fmt: str) -> dict | None:
    if category != "image" or fmt == "svg":
        return None
    with Image.open(path) as image:
        if getattr(image, "n_frames", 1) != 1:
            return None
        width, height = image.size
        if image.getexif().get(274) in {5, 6, 7, 8}:
            width, height = height, width
    Image.init()
    targets = [
        name
        for name, encoder in [("jpg", "JPEG"), ("png", "PNG"), ("webp", "WEBP"), ("avif", "AVIF")]
        if encoder in Image.SAVE
    ]
    return {"width": width, "height": height, "targets": targets}


def dimensions(size: tuple[int, int], options: ImageRequest) -> tuple[int, int]:
    w, h = size
    if options.crop:
        crop = options.crop
        if crop.x + crop.width > w or crop.y + crop.height > h:
            raise ConversionError("裁剪区域超出图片边界")
        w, h = crop.width, crop.height
    if options.rotate in {90, 270}:
        w, h = h, w
    if options.width is not None or options.height is not None:
        if options.resize_mode == "stretch":
            if options.width is None or options.height is None:
                raise ConversionError("拉伸模式需要同时填写宽度和高度")
            nw, nh = options.width, options.height
            if not options.allow_upscale and (nw > w or nh > h):
                raise ConversionError("目标尺寸大于原图，请允许放大或减小尺寸")
        else:
            ratio = min(
                options.width / w if options.width else float("inf"),
                options.height / h if options.height else float("inf"),
            )
            if not options.allow_upscale:
                ratio = min(1, ratio)
            nw, nh = max(1, round(w * ratio)), max(1, round(h * ratio))
        w, h = nw, nh
    if w * h > MAX_PIXELS:
        raise ConversionError("输出超过 4000 万像素，请减小尺寸")
    return w, h


def run(spec: dict, work: Path) -> dict:
    options = ImageRequest.model_validate(spec.get("options", {}))
    with Image.open(spec["source"]) as raw:
        if getattr(raw, "n_frames", 1) != 1 or raw.width * raw.height > MAX_PIXELS:
            raise ConversionError("仅支持不超过 4000 万像素的单帧图片")
        image = ImageOps.exif_transpose(raw).convert("RGBA")
    image.info.clear()
    if spec.get("preview"):
        image.thumbnail((1200, 1200), Image.Resampling.LANCZOS)
        output = work / "preview.png"
        image.save(output, "PNG")
    else:
        final_size = dimensions(image.size, options)
        if options.crop:
            c = options.crop
            image = image.crop((c.x, c.y, c.x + c.width, c.y + c.height))
        if options.rotate:
            image = image.rotate(-options.rotate, expand=True)
        if options.flip_horizontal:
            image = ImageOps.mirror(image)
        if options.flip_vertical:
            image = ImageOps.flip(image)
        if image.size != final_size:
            image = image.resize(final_size, Image.Resampling.LANCZOS)
        if options.target == "jpg":
            background = Image.new("RGB", image.size, "white")
            background.paste(image, mask=image.getchannel("A"))
            image = background
        # Never carry camera/location metadata or orientation into transformed output.
        image.info.clear()
        output = work / ("processed." + options.target)
        kwargs = (
            {"optimize": True, "compress_level": 9}
            if options.target == "png"
            else {"quality": options.quality}
        )
        if options.target == "avif":
            kwargs["max_threads"] = 2
        image.save(
            output, {"jpg": "JPEG", "png": "PNG", "webp": "WEBP", "avif": "AVIF"}[options.target], **kwargs
        )
    if output.stat().st_size > MAX_EXPANDED:
        raise ConversionError("处理结果超过 512 MB 限制")
    return {"output": output.name, "result_count": 1}
