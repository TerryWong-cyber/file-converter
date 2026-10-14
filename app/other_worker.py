"""Isolated ebook/subtitle inspection and conversion entry point."""

from __future__ import annotations

import json
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path

from .converters import MAX_EXPANDED, ConversionError, FileInfo, command


def inspect(source: Path, fmt: str) -> FileInfo:
    with tempfile.TemporaryDirectory(dir=source.parent) as folder:
        result = worker(Path(folder), {"source": str(source), "format": fmt, "inspect": True})
    return FileInfo(**result)


def worker(work: Path, spec: dict) -> dict:
    path = work / "spec.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    result = command([sys.executable, "-m", "app.other_worker", str(path)], allow_failure=True)
    if result.returncode:
        error = work / "error.json"
        raise ConversionError(
            json.loads(error.read_text())["error"] if error.exists() else "电子书或字幕处理失败"
        )
    return json.loads((work / "result.json").read_text())


def main():
    path = Path(sys.argv[1])
    try:
        spec = json.loads(path.read_text())
        source, fmt = Path(spec["source"]), spec["format"]
        if spec.get("inspect"):
            if fmt == "epub":
                from .ebooks import inspect

                result = asdict(inspect(source))
            else:
                from .subtitles import inspect

                result = asdict(inspect(source, fmt))
        else:
            target = spec["target"]
            output = path.parent / ("result." + target)
            if fmt == "epub" or target == "epub":
                from .ebooks import convert
            else:
                from .subtitles import convert
            convert(source, output, fmt, target)
            if output.stat().st_size > MAX_EXPANDED:
                raise ConversionError("转换结果超过 512 MB 限制")
            result = {"output": output.name, "result_count": 1, "pages": []}
        (path.parent / "result.json").write_text(json.dumps(result))
    except Exception as exc:
        error = (
            str(exc)
            if isinstance(exc, ConversionError)
            else "无法处理电子书或字幕，请检查结构、编码或文件完整性"
        )
        (path.parent / "error.json").write_text(json.dumps({"error": error}))
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
