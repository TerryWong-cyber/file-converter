"""Small, bounded FFmpeg processing operations; no timeline or model dependency."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .converters import MAX_EXPANDED, ConversionError, command

RESOLUTIONS = {"original": None, "1080p": 1920, "720p": 1280, "480p": 854}
AUDIO_COPY = {
    "aac": "m4a",
    "mp3": "mp3",
    "flac": "flac",
    "opus": "ogg",
    "vorbis": "ogg",
    "pcm_s16le": "wav",
    "pcm_s24le": "wav",
    "pcm_s32le": "wav",
    "pcm_f32le": "wav",
}


class VideoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["video", "audio"] = "video"
    target: Literal["mp4", "mov", "mkv", "webm", "avi", "mp3", "m4a", "wav", "flac", "ogg", "original"] = (
        "mp4"
    )
    encoding: Literal["encode", "copy"] = "encode"
    preset: Literal["quality", "balanced", "small"] = "balanced"
    resolution: Literal["original", "1080p", "720p", "480p"] = "720p"
    mute: bool = Field(default=False, strict=True)
    start: float = Field(default=0, ge=0, le=86400, allow_inf_nan=False, strict=True)
    end: float | None = Field(default=None, gt=0, le=86400, allow_inf_nan=False, strict=True)


def probe_metadata(probe: str, caps: dict, fmt: str) -> dict | None:
    lines = probe.splitlines()
    video = next(
        (line for line in lines if "Stream " in line and "Video:" in line and "attached pic" not in line),
        None,
    )
    if not video:
        return None
    size = re.search(r"\b([1-9][0-9]{0,5})x([1-9][0-9]{0,5})\b", video)
    duration_match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", probe)
    duration = (
        sum(float(v) * factor for v, factor in zip(duration_match.groups(), (3600, 60, 1)))
        if duration_match
        else None
    )
    audio_line = next((line for line in lines if "Stream " in line and "Audio:" in line), "")
    codec_match = re.search(r"Audio:\s*([^ ,(]+)", audio_line)
    codec = codec_match[1] if codec_match else None
    width, height = (int(size[1]), int(size[2])) if size else (None, None)
    sar_match = re.search(r"\bSAR (\d+):(\d+)", video)
    sar = int(sar_match[1]) / int(sar_match[2]) if sar_match and int(sar_match[2]) else 1
    sar = sar or 1
    return {
        "duration": duration,
        "width": width,
        "height": height,
        "sample_aspect_ratio": sar,
        "has_audio": bool(audio_line),
        "audio_codec": codec,
        "video_targets": caps.get("video", []),
        "audio_targets": [t for t in ("mp3", "m4a", "wav", "flac", "ogg") if t in caps.get("audio", [])]
        if audio_line
        else [],
        "audio_copy_target": AUDIO_COPY.get(codec),
        "copy_video_target": fmt,
    }


def validate(options: VideoRequest, meta: dict, caps: dict, fmt: str) -> str:
    duration = meta.get("duration")
    if options.end is not None and options.end <= options.start:
        raise ConversionError("结束时间必须晚于开始时间")
    if duration is not None:
        if options.start >= duration:
            raise ConversionError("开始时间必须早于视频结束")
        if options.end is not None and options.end > duration + 0.05:
            raise ConversionError("结束时间超出视频时长")
    explicit = options.model_fields_set
    if options.mode == "audio":
        if not meta["has_audio"]:
            raise ConversionError("此视频没有音轨，无法提取音频")
        if options.mute or ("resolution" in explicit and options.resolution != "original"):
            raise ConversionError("提取音频不支持静音或画面尺寸参数")
        if options.target == "original":
            if not meta.get("audio_copy_target"):
                raise ConversionError("此音轨暂不支持原始提取，请选择 MP3 / M4A 等格式")
            if options.encoding != "copy":
                raise ConversionError("原始音频提取必须使用快速复制模式")
            return meta["audio_copy_target"]
        if options.encoding == "copy":
            raise ConversionError("指定音频格式需要重新编码，保留原音频请选 original")
        if options.target not in meta["audio_targets"]:
            raise ConversionError("当前环境不支持此音频输出格式")
    else:
        if options.target == "original":
            raise ConversionError("视频输出请选择具体格式")
        if options.encoding == "copy":
            if options.target != fmt:
                raise ConversionError("快速处理只支持保留原视频容器")
            if options.resolution != "original" or ("preset" in explicit):
                raise ConversionError("快速处理不支持压缩档位或分辨率设置")
            if not options.mute and options.start == 0 and options.end is None:
                raise ConversionError("请选择静音或截取片段，或使用压缩模式")
        elif options.target not in caps.get("video", []):
            raise ConversionError("当前环境不支持此视频编码格式")
        else:
            width, height = meta.get("width"), meta.get("height")
            if width and height and (width * height > 33_177_600 or max(width, height) > 8192):
                raise ConversionError("视频画面超过 8K 处理范围，请先降低源文件分辨率")
            if (
                width
                and options.resolution == "original"
                and width * meta.get("sample_aspect_ratio", 1) > 8192
            ):
                raise ConversionError("原始显示尺寸过大，请选择较低分辨率")
    return options.target


def run(spec: dict, work: Path) -> dict:
    options = VideoRequest.model_validate(spec["options"])
    caps, meta = spec["caps"], spec["metadata"]
    target = validate(options, meta, caps, spec["format"])
    output = work / ("processed." + target)
    ffmpeg = caps.get("ffmpeg")
    if not ffmpeg:
        raise ConversionError("视频处理引擎不可用，请安装 FFmpeg")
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
    # Accurate seeking during transcode; copy mode intentionally follows keyframe boundaries.
    if options.start:
        args += ["-ss", str(options.start)]
    args += ["-i", spec["source"]]
    if options.end is not None:
        args += ["-t", str(options.end - options.start)]
    args += ["-map_metadata", "-1", "-map_chapters", "-1"]
    if options.mode == "audio":
        args += ["-map", "0:a:0", "-vn"]
        if options.encoding == "copy":
            args += ["-c:a", "copy"]
        else:
            codec = {
                "mp3": "libmp3lame",
                "m4a": "aac",
                "wav": "pcm_s16le",
                "flac": "flac",
                "ogg": "libvorbis",
            }[target]
            args += ["-c:a", codec]
            if target in {"mp3", "m4a"}:
                args += ["-b:a", {"quality": "192k", "balanced": "128k", "small": "96k"}[options.preset]]
            elif target == "ogg":
                args += ["-q:a", {"quality": "6", "balanced": "4", "small": "2"}[options.preset]]
    else:
        # Uppercase V excludes attached cover art; do not accidentally process a poster as a movie.
        args += ["-map", "0:V:0"]
        args += ["-an"] if options.mute else ["-map", "0:a:0?"]
        if options.encoding == "copy":
            args += ["-c", "copy", "-avoid_negative_ts", "make_zero"]
        else:
            # Bound the display dimensions in one pass, avoiding a huge intermediate bitmap for SAR.
            display_width = "iw*if(gt(sar,0),sar,1)"
            edge = RESOLUTIONS[options.resolution]
            factor = f"min(1,{edge}/max({display_width},ih))" if edge else "1"
            scale = f"scale=w='max(2,trunc(({display_width})*({factor})/2)*2)':h='max(2,trunc(ih*({factor})/2)*2)',setsar=1"
            args += ["-vf", scale, "-filter_threads", "1", "-pix_fmt", "yuv420p"]
            if target == "webm":
                args += [
                    "-c:v",
                    "libvpx-vp9",
                    "-deadline",
                    "realtime",
                    "-cpu-used",
                    "5",
                    "-b:v",
                    "0",
                    "-crf",
                    {"quality": "28", "balanced": "34", "small": "40"}[options.preset],
                    "-c:a",
                    "libopus",
                ]
            else:
                args += [
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    {"quality": "22", "balanced": "28", "small": "34"}[options.preset],
                    "-c:a",
                    "aac",
                ]
            if not options.mute:
                args += ["-b:a", {"quality": "192k", "balanced": "128k", "small": "96k"}[options.preset]]
    if target in {"mp4", "mov", "m4a"}:
        args += ["-movflags", "+faststart"]
    command(args + ["-threads", "2", str(output)], output_limit=output)
    if not output.exists() or not output.stat().st_size or output.stat().st_size > MAX_EXPANDED:
        raise ConversionError("处理结果为空或超过 512 MB 限制")
    # A successful mux can still contain zero media frames when seeking beyond a damaged tail.
    result = command(
        [ffmpeg, "-hide_banner", "-protocol_whitelist", "file,pipe", "-i", str(output)],
        timeout=20,
        allow_failure=True,
    )
    output_probe = result.stderr.decode(errors="replace")
    if not re.search(r"Stream .*" + ("Audio:" if options.mode == "audio" else "Video:"), output_probe):
        raise ConversionError("所选片段没有可输出的内容，请调整截取时间")
    return {"output": output.name, "result_count": 1}
