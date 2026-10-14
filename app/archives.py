"""Validated archive repacking and bounded standalone compression streams."""

from __future__ import annotations

import bz2
import gzip
import json
import lzma
import shutil
import stat
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

import py7zr
import rarfile

from .converters import MAX_EXPANDED, MAX_MEMBERS, ConversionError, command, safe_name, validate_zip

STREAMS = {"gz": gzip.open, "bz2": bz2.open, "xz": lzma.open}
NOTES = "重新打包全部文件；不支持加密、分卷、链接或特殊文件；展开限制 512 MB / 2000 个条目。"


def copy_bounded(src, dst, budget: list[int]) -> None:
    while chunk := src.read(1024 * 1024):
        budget[0] += len(chunk)
        if budget[0] > MAX_EXPANDED:
            raise ConversionError("解压后超过 512 MB 限制")
        dst.write(chunk)


def validate_entries(entries: list[tuple[str, int, bool]]) -> None:
    if len(entries) > MAX_MEMBERS or sum(size for _, size, _ in entries) > MAX_EXPANDED:
        raise ConversionError("压缩包解压后过大或条目过多")
    names = {}
    for name, size, directory in entries:
        safe_name(name)
        key = str(Path(name.replace("\\", "/"))).rstrip("/")
        if key in names or key == "." or size < 0:
            raise ConversionError("压缩包包含重复或无效路径")
        names[key] = directory
    for name in names:
        if any(str(parent) in names and not names[str(parent)] for parent in Path(name).parents):
            raise ConversionError("压缩包文件和目录路径冲突")


def seven_entries(archive) -> list[tuple[str, int, bool]]:
    if archive.needs_password():
        raise ConversionError("暂不支持加密压缩包")
    entries = []
    for member in archive.files:
        if member.is_symlink or member.is_junction or not (member.is_file or member.is_directory):
            raise ConversionError("压缩包包含链接或特殊文件")
        entries.append((member.filename, member.uncompressed or 0, member.is_directory))
    validate_entries(entries)
    return entries


def rar_entries(archive) -> list[tuple[str, int, bool]]:
    if archive.needs_password():
        raise ConversionError("暂不支持加密压缩包")
    if len(archive.volumelist()) != 1:
        raise ConversionError("暂不支持分卷 RAR")
    entries = []
    for member in archive.infolist():
        if (
            member.is_symlink()
            or getattr(member, "file_redir", None)
            or (
                member.host_os == rarfile.RAR_OS_UNIX
                and stat.S_IFMT(member.mode) not in {0, stat.S_IFREG, stat.S_IFDIR}
            )
        ):
            raise ConversionError("压缩包包含链接或特殊文件")
        if member.flags & (rarfile.RAR_FILE_SPLIT_BEFORE | rarfile.RAR_FILE_SPLIT_AFTER):
            raise ConversionError("暂不支持分卷 RAR")
        entries.append((member.filename, member.file_size, member.is_dir()))
    validate_entries(entries)
    return entries


def inspect_special(source: Path, fmt: str) -> None:
    if fmt == "7z":
        with py7zr.SevenZipFile(source, max_extract_size=MAX_EXPANDED) as archive:
            seven_entries(archive)
    elif fmt == "rar":
        with rarfile.RarFile(source, errors="strict") as archive:
            rar_entries(archive)
    else:
        # Validate the complete stream and checksum without retaining decoded bytes.
        with STREAMS[fmt](source, "rb") as reader, tempfile.TemporaryFile() as sink:
            copy_bounded(reader, sink, [0])


class BoundedWriter(py7zr.Py7zIO):
    def __init__(self, path: Path, budget: list[int]):
        self.stream = path.open("w+b")
        self.budget = budget

    def write(self, data):
        self.budget[0] += len(data)
        if self.budget[0] > MAX_EXPANDED:
            raise ConversionError("解压后超过 512 MB 限制")
        return self.stream.write(data)

    def read(self, size=None):
        return self.stream.read(size)

    def seek(self, offset, whence=0):
        return self.stream.seek(offset, whence)

    def flush(self):
        self.stream.flush()

    def size(self):
        return self.stream.seek(0, 2)

    def close(self):
        self.stream.close()


class Factory(py7zr.WriterFactory):
    def __init__(self, paths: dict[str, Path]):
        self.paths = paths
        self.budget = [0]
        self.writers = []

    def create(self, filename):
        if filename not in self.paths:
            raise ConversionError("压缩包包含未声明的路径")
        writer = BoundedWriter(self.paths[filename], self.budget)
        self.writers.append(writer)
        return writer

    def close(self):
        for writer in self.writers:
            writer.close()


def write_rar(
    entries: list[tuple[str, int, bool]],
    paths: dict[str, Path],
    folder: Path,
    output: Path,
    encoder: str | None,
) -> None:
    if not encoder:
        raise ConversionError("RAR 输出引擎不可用，请配置官方 rar 工具并重启服务")
    if not entries:
        raise ConversionError("RAR 输出至少需要一个文件或目录")
    stage = folder / "rar-input"
    stage.mkdir()
    for name, _, directory in entries:
        destination = stage / name.replace("\\", "/").rstrip("/")
        destination.parent.mkdir(parents=True, exist_ok=True)
        if directory:
            if destination.exists() and not destination.is_dir():
                raise ConversionError("RAR 文件和目录名称冲突")
            destination.mkdir(exist_ok=True)
        else:
            if destination.exists():
                raise ConversionError("RAR 文件名称在当前文件系统中冲突")
            shutil.move(paths[name], destination)
    # Constant file mask, never interpret member names as CLI options or list files.
    # Disable personal profiles, solid compression and unbounded dictionary/thread defaults.
    command(
        [
            encoder,
            "a",
            "-cfg-",
            "-m3",
            "-md32m",
            "-mt2",
            "-s-",
            "-r",
            "-ep1",
            "-idq",
            "-y",
            "--",
            str(output.resolve()),
            "*",
        ],
        cwd=stage,
        output_limit=output,
    )
    if not output.exists() or not output.stat().st_size:
        raise ConversionError("RAR 引擎未生成有效结果")
    with rarfile.RarFile(output, errors="strict") as archive:
        generated = rar_entries(archive)
    expected_files = {name.replace("\\", "/"): size for name, size, directory in entries if not directory}
    generated_files = {name: size for name, size, directory in generated if not directory}
    expected_dirs = {name.replace("\\", "/").rstrip("/") for name, _, directory in entries if directory}
    generated_dirs = {name.rstrip("/") for name, _, directory in generated if directory}
    if expected_files != generated_files or not expected_dirs <= generated_dirs:
        raise ConversionError("RAR 输出的文件清单与源文件不一致")
    command([encoder, "t", "-cfg-", "-mt2", "-idq", "-y", "--", str(output.resolve())], cwd=stage)


def repack(source: Path, output: Path, fmt: str, target: str, encoder: str | None = None) -> None:
    # Decode to generated paths, never to a member-supplied filesystem path.
    with tempfile.TemporaryDirectory(dir=output.parent) as temporary:
        folder = Path(temporary)
        if fmt == "7z":
            with py7zr.SevenZipFile(source, max_extract_size=MAX_EXPANDED) as archive:
                entries = seven_entries(archive)
                paths = {
                    name: folder / str(i) for i, (name, _, directory) in enumerate(entries) if not directory
                }
                factory = Factory(paths)
                try:
                    archive.extractall(factory=factory)
                finally:
                    factory.close()
        elif fmt == "rar":
            with rarfile.RarFile(source, errors="strict") as archive:
                entries = rar_entries(archive)
                paths = {
                    name: folder / str(i) for i, (name, _, directory) in enumerate(entries) if not directory
                }
                budget = [0]
                for name, _, directory in entries:
                    if not directory:
                        with archive.open(name) as reader, paths[name].open("wb") as writer:
                            copy_bounded(reader, writer, budget)
        else:
            validate_zip(source)
            with zipfile.ZipFile(source) as archive:
                entries = [
                    (member.filename, member.file_size, member.is_dir()) for member in archive.infolist()
                ]
                validate_entries(entries)
                paths = {
                    name: folder / str(i) for i, (name, _, directory) in enumerate(entries) if not directory
                }
                budget = [0]
                for name, _, directory in entries:
                    if not directory:
                        with archive.open(name) as reader, paths[name].open("wb") as writer:
                            copy_bounded(reader, writer, budget)
        if target == "rar":
            write_rar(entries, paths, folder, output, encoder)
        elif target == "7z":
            with py7zr.SevenZipFile(output, "w") as archive:
                for name, _, directory in entries:
                    if directory:
                        empty = folder / "empty-directory"
                        empty.mkdir(exist_ok=True)
                        archive.write(empty, arcname=name.rstrip("/"))
                    else:
                        archive.write(paths[name], arcname=name)
        else:
            with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
                for name, _, directory in entries:
                    if directory:
                        archive.writestr(name.rstrip("/") + "/", b"")
                    else:
                        archive.write(paths[name], arcname=name)


def pack_files(spec: dict, work: Path) -> dict:
    target = spec["target"]
    if target not in {"zip", "7z", "tar", "tar.gz", "tar.bz2", "tar.xz"}:
        raise ConversionError("不支持此打包格式")
    sources = spec["sources"]
    if not 1 <= len(sources) <= 10:
        raise ConversionError("一次最多打包 10 个文件")
    if sum(Path(item["path"]).stat().st_size for item in sources) > MAX_EXPANDED:
        raise ConversionError("待打包文件总大小不能超过 512 MB")
    entries, used = [], set()
    for item in sources:
        path, name = Path(item["path"]), item["name"]
        safe_name(name)
        if Path(name).name != name or not path.is_file() or path.is_symlink():
            raise ConversionError("无效打包文件")
        candidate, number = name, 2
        while candidate.casefold() in used:
            candidate = f"{Path(name).stem} ({number}){Path(name).suffix}"
            number += 1
        used.add(candidate.casefold())
        entries.append((path, candidate))
    output = work / ("result." + target)
    if target == "zip":
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
            for path, name in entries:
                archive.write(path, arcname=name)
    elif target == "7z":
        with py7zr.SevenZipFile(output, "w") as archive:
            for path, name in entries:
                archive.write(path, arcname=name)
    else:
        mode = {"tar": "w", "tar.gz": "w:gz", "tar.bz2": "w:bz2", "tar.xz": "w:xz"}[target]
        with tarfile.open(output, mode) as archive:
            for path, name in entries:
                archive.add(path, arcname=name, recursive=False)
    if output.stat().st_size > MAX_EXPANDED:
        raise ConversionError("打包结果超过 512 MB 限制")
    return {"output": output.name, "result_count": len(entries), "pages": []}


def run(spec: dict, work: Path) -> dict:
    if spec.get("pack"):
        return pack_files(spec, work)
    source, fmt, target = Path(spec["source"]), spec["format"], spec["target"]
    output = work / ("result.bin" if target == "original" else "result." + target)
    if target == "original":
        with STREAMS[fmt](source, "rb") as reader, output.open("wb") as writer:
            copy_bounded(reader, writer, [0])
    elif target in STREAMS:
        with source.open("rb") as reader, STREAMS[target](output, "wb") as writer:
            copy_bounded(reader, writer, [0])
    else:
        repack(source, output, fmt, target, spec.get("rar_encoder"))
    if output.stat().st_size > MAX_EXPANDED:
        raise ConversionError("转换结果超过 512 MB 限制")
    return {"output": output.name, "pages": [], "result_count": 1}


def isolated_inspect(source: Path, fmt: str) -> None:
    with tempfile.TemporaryDirectory(dir=source.parent) as folder:
        work = Path(folder)
        spec = work / "spec.json"
        spec.write_text(json.dumps({"source": str(source), "format": fmt, "inspect": True}))
        result = command(
            [sys.executable, "-m", "app.archives", str(spec)], allow_failure=True, kill_group=True
        )
        if result.returncode:
            error = work / "error.json"
            raise ConversionError(
                json.loads(error.read_text())["error"] if error.exists() else "无法读取压缩文件"
            )


def main():
    spec_path = Path(sys.argv[1])
    try:
        spec = json.loads(spec_path.read_text())
        if spec.get("inspect"):
            inspect_special(Path(spec["source"]), spec["format"])
        else:
            result = run(spec, spec_path.parent)
            (spec_path.parent / "result.json").write_text(json.dumps(result))
    except Exception as exc:
        message = (
            str(exc)
            if isinstance(exc, ConversionError)
            else "无法读取压缩文件；文件可能损坏、加密、分卷或编码不受支持"
        )
        (spec_path.parent / "error.json").write_text(json.dumps({"error": message}))
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
