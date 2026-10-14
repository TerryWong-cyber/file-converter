"""Plain-text subtitle conversion with integer millisecond timelines."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from pathlib import Path

from bs4 import BeautifulSoup

from .converters import MIB, ConversionError, FileInfo

FORMATS = {"srt", "vtt", "ass"}
NOTES = "保留字幕起止时间、文本、换行及原顺序（含重叠）；输出纯文本，丢弃样式、定位、特效、说话人标签和 VTT 区域设置。ASS 注释和绘图事件不导出。"


@dataclass
class Cue:
    start: int
    end: int
    text: str


def timestamp(value: str, ass: bool = False) -> int:
    pattern = r"(\d+):(\d{2}):(\d{2})\.(\d{2})" if ass else r"(?:(\d+):)?(\d{2}):(\d{2})[,.](\d{3})"
    match = re.fullmatch(pattern, value.strip())
    if not match:
        raise ConversionError("字幕时间格式无效")
    hours, minutes, seconds, fraction = match.groups()
    if int(minutes) > 59 or int(seconds) > 59:
        raise ConversionError("字幕分钟和秒必须小于 60")
    return ((int(hours or 0) * 60 + int(minutes)) * 60 + int(seconds)) * 1000 + int(fraction) * (
        10 if ass else 1
    )


def read(source: Path, fmt: str) -> list[Cue]:
    if source.stat().st_size > 10 * MIB:
        raise ConversionError("字幕最多支持 10 MB")
    try:
        text = source.read_text(encoding="utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeError as exc:
        raise ConversionError("字幕须为 UTF-8 编码") from exc
    if "\x00" in text:
        raise ConversionError("字幕包含无效字符")
    cues = []
    if fmt == "ass":
        section, columns = "", []
        for line in text.splitlines():
            if line.strip().startswith("["):
                section = line.strip().lower()
            elif section == "[events]" and line.lower().startswith("format:"):
                columns = [field.strip().lower() for field in line.split(":", 1)[1].split(",")]
                if not {"start", "end", "text"} <= set(columns) or columns[-1] != "text":
                    raise ConversionError("ASS Events 格式须含 Start、End 且 Text 为最后一列")
            elif section == "[events]" and line.lower().startswith("dialogue:"):
                values = line.split(":", 1)[1].split(",", len(columns) - 1)
                if not columns or len(values) != len(columns):
                    raise ConversionError("ASS Dialogue 列数无效")
                event = dict(zip(columns, values, strict=True))
                payload = event["text"]
                if re.search(r"\\p[1-9]\d*", payload):
                    continue
                payload = (
                    re.sub(r"\{[^}]*\}", "", payload)
                    .replace(r"\N", "\n")
                    .replace(r"\n", "\n")
                    .replace(r"\h", "\u00a0")
                )
                cues.append(
                    Cue(timestamp(event["start"], True), timestamp(event["end"], True), payload.strip())
                )
    else:
        if fmt == "vtt":
            if not re.match(r"^WEBVTT(?:[ \t].*)?(?:\n|$)", text):
                raise ConversionError("VTT 必须含 WEBVTT 文件头")
            text = text.split("\n", 1)[1] if "\n" in text else ""
        for block in re.split(r"\n[ \t]*\n", text.strip()):
            lines = block.splitlines()
            if not lines or (fmt == "vtt" and re.match(r"^(?:NOTE(?:\s|$)|STYLE$|REGION$)", lines[0])):
                continue
            index = next((i for i, line in enumerate(lines) if "-->" in line), None)
            if index is None:
                if fmt == "vtt" and not cues and all(":" in line for line in lines):
                    continue  # Header metadata, e.g. X-TIMESTAMP-MAP.
                raise ConversionError("字幕缺少有效时间轴")
            if index > 1 or index == len(lines) - 1:
                raise ConversionError("字幕条目结构无效")
            times = re.fullmatch(r"\s*(\S+)\s+-->\s+(\S+)(?:[ \t]+.*)?", lines[index])
            if not times:
                raise ConversionError("字幕时间轴无效")
            payload = "\n".join(lines[index + 1 :])
            payload = BeautifulSoup(payload, "html.parser").get_text()
            cues.append(Cue(timestamp(times[1]), timestamp(times[2]), payload))
    if not cues or len(cues) > 100_000:
        raise ConversionError("字幕须包含 1–100000 个文本条目")
    if any(cue.start >= cue.end for cue in cues):
        raise ConversionError("字幕结束时间须晚于起始时间")
    return cues


def inspect(source: Path, fmt: str) -> FileInfo:
    cues = read(source, fmt)
    return FileInfo(
        "other", fmt, [target for target in ("srt", "vtt") if target != fmt], [NOTES], cue_count=len(cues)
    )


def convert(source: Path, output: Path, fmt: str, target: str) -> None:
    def timecode(ms):
        hours, rest = divmod(ms, 3_600_000)
        minutes, rest = divmod(rest, 60_000)
        seconds, fraction = divmod(rest, 1000)
        return f"{hours:02}:{minutes:02}:{seconds:02}{',' if target == 'srt' else '.'}{fraction:03}"

    cues = read(source, fmt)
    blocks = []
    for index, cue in enumerate(cues, 1):
        # Escaping angle brackets protects literal text against being treated as cue markup.
        payload = html.escape(cue.text, quote=False)
        blocks.append(f"{index}\n{timecode(cue.start)} --> {timecode(cue.end)}\n{payload}\n")
    output.write_text(("WEBVTT\n\n" if target == "vtt" else "") + "\n".join(blocks), encoding="utf-8")
