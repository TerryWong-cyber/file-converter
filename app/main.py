from __future__ import annotations

import asyncio
import logging
import re
import shutil
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from .service_identity import delegated_user_id
from . import config
from .tracking import tracking
from .animated_media import DEFAULT_CLIP, MAX_FRAMES, MAX_TOTAL_PIXELS
from .converters import (
    ARCHIVES,
    ICO_SIZES,
    OFFICE,
    ConversionError,
    FileInfo,
    capabilities,
    convert,
    extension,
    image_inputs,
    inspect_file,
)
from .file_service_client import FileServiceClient, FileServiceError
from .image_processing import ImageRequest, dimensions, metadata
from .mcp_server import MCPAccessMiddleware, create_mcp_server
from .pdf_images import MAX_IMAGES, MAX_PAGES, TARGETS, run_worker, validate_export
from .requests import ConvertRequest, MergeRequest, PackRequest, URLImportRequest
from .tabular import FORMATS as TABLE_FORMATS
from .tabular import MAX_CELLS, MAX_COLUMNS, MAX_ROWS, MAX_SHEETS, choose_sheets, convert_table
from .url_files import fetch_file
from .video_processing import RESOLUTIONS, VideoRequest
from .video_processing import validate as validate_video

logger = logging.getLogger(__name__)


@dataclass
class Upload:
    id: str
    name: str
    size: int
    path: Path
    info: FileInfo
    expires: float
    active: bool = False
    inspection_error: str | None = None
    image_edit: dict | None = None
    artifact: dict | None = None
    access_scope: str | None = field(default_factory=delegated_user_id, repr=False)


@dataclass
class Job:
    id: str
    file_id: str
    target: str
    file_ids: list[str] = field(default_factory=list)
    kind: str = "convert"
    pages: list[int] = field(default_factory=list)
    result_count: int = 1
    status: str = "queued"
    error: str | None = None
    result: Path | None = None
    filename: str | None = None
    size: int | None = None
    created: float = field(default_factory=time.time)
    expires: float | None = None
    started_at: float | None = None
    finished_at: float | None = None
    duration_seconds: float | None = None
    source_files: list[dict[str, str]] = field(default_factory=list)
    artifact: dict | None = None
    access_scope: str | None = field(default_factory=delegated_user_id, repr=False)


def public_file(item: Upload) -> dict:
    return {
        "id": item.id,
        "file_service_id": item.artifact["file_id"] if item.artifact else None,
        "files": [item.artifact] if item.artifact else [],
        "inspection_error": item.inspection_error,
        "image_edit": item.image_edit,
        "name": item.name,
        "size": item.size,
        **asdict(item.info),
        "max_size": config.LIMITS[item.info.category],
        "expires_at": item.expires,
    }


def public_job(item: Job) -> dict:
    files = [item.artifact] if item.status == "completed" and item.artifact else []
    return {
        "files": files,
        "id": item.id,
        "file_id": item.file_id,
        "file_ids": item.file_ids or [item.file_id],
        "kind": item.kind,
        "source_files": item.source_files,
        "created_at": item.created,
        "started_at": item.started_at,
        "finished_at": item.finished_at,
        "duration_seconds": item.duration_seconds,
        "pages": item.pages,
        "result_count": item.result_count,
        "target": item.target,
        "status": item.status,
        "error": item.error,
        "filename": item.filename,
        "size": item.size,
        "expires_at": item.expires,
        "download_url": f"/api/jobs/{item.id}/download" if item.status == "completed" else None,
    }


def create_app() -> FastAPI:
    remote_files = FileServiceClient()
    uploads: dict[str, Upload] = {}
    jobs: dict[str, Job] = {}
    tasks: set[asyncio.Task] = set()
    pending_uploads = 0
    reserved_bytes = 0
    caps: dict = {}
    sessions = config.DATA_DIR / "sessions"
    semaphore = asyncio.Semaphore(config.WORKERS)

    def remove(item: Upload) -> None:
        related = [job for job in jobs.values() if item.id in (job.file_ids or [job.file_id])]
        for job in related:
            if job.result:
                shutil.rmtree(job.result.parent, ignore_errors=True)
            jobs.pop(job.id, None)
        shutil.rmtree(item.path.parent, ignore_errors=True)
        uploads.pop(item.id, None)

    async def cleanup() -> None:
        while True:
            await asyncio.sleep(30)
            for item in list(uploads.values()):
                if not item.active and item.expires <= time.time():
                    remove(item)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        sessions.mkdir(parents=True, exist_ok=True)
        # In-memory jobs are deliberately single-process. Old sessions cannot be resumed.
        for path in sessions.iterdir():
            if path.is_dir() and re.fullmatch(r"[a-f0-9]{32}", path.name):
                shutil.rmtree(path, ignore_errors=True)
        caps.update(await run_in_threadpool(capabilities))
        cleaner = asyncio.create_task(cleanup())
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            cleaner.cancel()
            await asyncio.gather(cleaner, return_exceptions=True)
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    api = FastAPI(title="File Converter", version="0.1.0", lifespan=lifespan)
    api.add_middleware(BodyLimitMiddleware)
    api.add_middleware(
        CORSMiddleware,
        allow_origins=config.ORIGINS,
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Content-Type"],
    )
    tracking.install(api)
    api.state.uploads = uploads
    api.state.jobs = jobs

    @api.exception_handler(FileServiceError)
    async def file_service_error(request, exc):
        return JSONResponse(
            status_code=exc.status,
            content={"detail": exc.code, **({"file_id": exc.file_id} if hasattr(exc, "file_id") else {})},
        )

    @api.exception_handler(ConversionError)
    async def conversion_error(request, exc):
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    @api.get("/api/health")
    async def health():
        return {
            "status": "ok",
            "engines": {
                "image": True,
                "document_text": True,
                "ffmpeg": bool(caps.get("ffmpeg")),
                "rar_output": bool(caps.get("rar_encoder")),
                "libreoffice": bool(caps.get("libreoffice")),
            },
        }

    @api.get("/api/capabilities")
    async def available():
        return {
            "categories": [
                {
                    "id": "image",
                    "label": "图片",
                    "max_size": config.LIMITS["image"],
                    "formats": image_inputs(),
                },
                {
                    "id": "document",
                    "label": "文档",
                    "max_size": config.LIMITS["document"],
                    "formats": ["txt", "md", "html", "pdf", "docx", *TABLE_FORMATS]
                    + (sorted(OFFICE - {"docx", "xlsx"}) if caps.get("libreoffice") else []),
                },
                {
                    "id": "video",
                    "label": "视频",
                    "max_size": config.LIMITS["video"],
                    "formats": ["mp4", "mov", "mkv", "avi", "webm"] if caps.get("ffmpeg") else [],
                },
                {
                    "id": "audio",
                    "label": "音频",
                    "max_size": config.LIMITS["audio"],
                    "formats": ["mp3", "wav", "flac", "aac", "m4a", "ogg"] if caps.get("ffmpeg") else [],
                },
                {
                    "id": "other",
                    "label": "其他文件",
                    "max_size": config.LIMITS["other"],
                    "formats": ["epub", "srt", "vtt", "ass"],
                },
                {
                    "id": "archive",
                    "label": "压缩包",
                    "max_size": config.LIMITS["archive"],
                    "formats": sorted(
                        ARCHIVES | {"gz", "bz2", "xz"} | ({"rar"} if caps.get("rar") else set())
                    ),
                },
            ],
            "engines": {
                "ffmpeg": bool(caps.get("ffmpeg")),
                "libreoffice": bool(caps.get("libreoffice")),
                "rar_output": bool(caps.get("rar_encoder")),
            },
            "ttl_seconds": config.TTL,
            "max_batch": 10,
            "other_files": {
                "ebooks": ["epub"],
                "subtitles": ["srt", "vtt", "ass"],
                "max_chapters": 500,
                "max_cues": 100000,
                "subtitle_max_size": 10 * config.MIB,
            },
            "archive_options": {
                "stream_targets": ["gz", "bz2", "xz"],
                "pack_targets": sorted(ARCHIVES),
                "max_pack_files": 10,
                "max_pack_size": 512 * config.MIB,
                "decompress_target": "original",
                "rar": caps.get("rar", False),
                "rar_output": bool(caps.get("rar_encoder")),
                "rar_output_sources": ["zip", "7z"] if caps.get("rar_encoder") else [],
                "max_expanded": 512 * config.MIB,
                "max_members": 2000,
                "arbitrary_files": True,
            },
            "ico_sizes": list(ICO_SIZES),
            "tables": {
                "formats": list(TABLE_FORMATS),
                "max_sheets": MAX_SHEETS,
                "max_rows": MAX_ROWS,
                "max_columns": MAX_COLUMNS,
                "max_cells": MAX_CELLS,
            },
            "animated_media": {
                "video_targets": caps.get("animation", []),
                "gif_to_mp4": caps.get("gif_mp4", False),
                "defaults": DEFAULT_CLIP,
                "max_duration": 30,
                "max_fps": 30,
                "max_width": 1280,
                "max_frames": MAX_FRAMES,
                "max_total_pixels": MAX_TOTAL_PIXELS,
            },
            "video_processing": {
                "video_targets": caps.get("video", []),
                "resolutions": list(RESOLUTIONS),
                "presets": ["quality", "balanced", "small"],
                "default_resolution": "720p",
                "default_preset": "balanced",
                "max_time": 86400,
            },
            "pdf_images": {
                "targets": list(TARGETS),
                "dpi_min": 72,
                "dpi_max": 300,
                "default_dpi": 150,
                "max_pages": MAX_PAGES,
                "max_images": MAX_IMAGES,
                "layouts": ["original", "a4"],
            },
            "notes": [
                "文本类文档限制 10 MB；图片限制 4000 万像素。",
                "压缩包展开限制 512 MB / 2000 个条目。",
                "不支持加密文件、OCR 或跨类别的任意转换。",
            ],
        }

    def get_upload(file_id: str) -> Upload:
        item = uploads.get(file_id)
        if item is not None and item.access_scope != delegated_user_id():
            raise HTTPException(404, "file not found")
        if not item or (item.expires <= time.time() and not item.active):
            if item:
                remove(item)
            raise HTTPException(404, "文件不存在或已过期，请重新上传")
        return item

    @api.get("/api/files/{file_id}")
    async def file_info(file_id: str):
        return public_file(get_upload(file_id))

    @api.post("/api/files", status_code=201)
    async def upload(
        file: Annotated[UploadFile, File()], purpose: Literal["convert", "compress", "auto"] = "convert"
    ):
        nonlocal pending_uploads
        if len(uploads) + pending_uploads >= config.MAX_FILES:
            raise HTTPException(429, "临时文件已达上限，请删除部分文件后重试")
        pending_uploads += 1
        file_id = uuid.uuid4().hex
        folder = sessions / file_id
        folder.mkdir()
        name = (file.filename or "file").replace("\\", "/").split("/")[-1]
        name = re.sub(r"[\x00-\x1f\x7f]", "", name)[:180] or "file"
        ext = extension(name)
        safe_ext = ext if re.fullmatch(r"[a-z0-9.]{1,12}", ext) else "bin"
        source = folder / ("source." + safe_ext)
        size = 0
        try:
            with source.open("wb") as out:
                while chunk := await file.read(config.MIB):
                    size += len(chunk)
                    if size > max(config.LIMITS.values()):
                        raise HTTPException(413, "文件超过全局 500 MB 大小限制")
                    if disk_usage() + reserved_bytes + len(chunk) > config.DISK_LIMIT:
                        raise HTTPException(507, "本地临时存储空间不足，请删除文件后重试")
                    out.write(chunk)
            if not size and purpose == "convert":
                raise HTTPException(422, "请上传非空文件")
            inspection_error = None
            raw_info = FileInfo(
                "archive", ext or "file", ["gz", "bz2", "xz"], ["原样打包文件，不解析文件内容。"]
            )
            if purpose == "compress":
                info = raw_info
            else:
                try:
                    if not size:
                        raise ConversionError("空文件仅支持原样压缩")
                    info = await run_in_threadpool(inspect_file, source, name, caps)
                    if purpose == "auto" and size > config.LIMITS[info.category]:
                        raise ConversionError("文件超过此类别的转换大小限制，仅支持原样压缩")
                except Exception as exc:
                    if purpose != "auto":
                        raise
                    inspection_error = (
                        str(exc) if isinstance(exc, ConversionError) else "无法识别可转换的内容"
                    )
                    info = raw_info
            if size > config.LIMITS[info.category]:
                raise HTTPException(
                    413, f"此类别文件最多支持 {config.LIMITS[info.category] // config.MIB} MB"
                )
            if purpose == "auto" and size <= config.LIMITS["archive"]:
                info.targets.extend(target for target in ("gz", "bz2", "xz") if target not in info.targets)
            if not info.targets:
                raise HTTPException(422, "当前环境没有可用的转换目标")
            item = Upload(
                file_id,
                name,
                size,
                source,
                info,
                time.time() + config.TTL,
                inspection_error=inspection_error,
            )
            item.image_edit = await run_in_threadpool(metadata, source, info.category, info.format)
            item.artifact = await remote_files.publish(
                source, name, metadata={"source": "file-converter", "kind": "original"}
            )
            uploads[file_id] = item
            return public_file(item)
        except (HTTPException, ConversionError, FileServiceError):
            shutil.rmtree(folder, ignore_errors=True)
            raise
        except Exception as exc:
            shutil.rmtree(folder, ignore_errors=True)
            logger.info("File inspection failed: %s", type(exc).__name__)
            raise HTTPException(422, "无法读取文件，请检查文件内容、编码或完整性") from exc
        finally:
            pending_uploads -= 1
            await file.close()

    url_import_slots = asyncio.Semaphore(config.WORKERS)

    @api.post("/api/files/import-url", status_code=201)
    async def import_file_from_url(request: URLImportRequest):
        async with url_import_slots:
            remote = await fetch_file(
                request.file_url,
                request.filename,
                max_bytes=max(config.LIMITS.values()),
                timeout_seconds=config.URL_IMPORT_TIMEOUT_SECONDS,
                allowed_hosts=config.URL_IMPORT_ALLOWED_HOSTS,
            )
            file = UploadFile(file=remote.file, filename=remote.filename, size=remote.size)
            try:
                return await upload(file, request.purpose)
            finally:
                await file.close()

    def disk_usage() -> int:
        total = 0
        for path in sessions.rglob("*"):
            try:
                if path.is_file():
                    total += path.stat().st_size
            except FileNotFoundError:
                pass
        return total

    async def run_job(job: Job, item: Upload, worker_spec: dict | None = None):
        await asyncio.to_thread(tracking.start, job.id, "文件处理 · " + job.target, queued=True)
        try:
            with tracking.scope(job.id):
                await _run_job(job, item, worker_spec)
        except BaseException:
            await asyncio.to_thread(tracking.fail, job.id)
            raise
        if job.status == "completed":
            await asyncio.to_thread(tracking.finish, job.id, public_job(job))
        else:
            await asyncio.to_thread(tracking.fail, job.id)

    async def _run_job(job: Job, item: Upload, worker_spec: dict | None = None):
        nonlocal reserved_bytes
        reserved = False
        started_clock: float | None = None
        reservation = (
            1024
            if worker_spec
            and worker_spec["mode"] == "archive"
            and not worker_spec.get("pack")
            and job.target not in {"gz", "bz2", "xz", "original"}
            else 512
        ) * config.MIB
        work = item.path.parent / job.id
        work.mkdir()
        output = work / ("result." + job.target)
        try:
            async with semaphore:
                job.started_at = time.time()
                started_clock = time.monotonic()
                job.status = "converting"
                await asyncio.to_thread(tracking.write, job.id, "running")
                if disk_usage() + reserved_bytes + reservation > config.DISK_LIMIT:
                    raise ConversionError("临时存储不足以容纳转换副本，请删除部分文件后重试")
                reserved_bytes += reservation
                reserved = True
                if worker_spec:
                    if worker_spec["mode"] == "table":
                        result = await run_in_threadpool(
                            convert_table,
                            item.path,
                            output,
                            item.info.format,
                            job.target,
                            worker_spec["sheets"],
                            worker_spec["formula_mode"],
                            worker_spec["bundle"],
                        )
                    else:
                        result = await run_in_threadpool(run_worker, work, worker_spec)
                    output = work / result["output"]
                    job.pages = result.get("pages", [])
                    job.result_count = result["result_count"]
                else:
                    generated = await run_in_threadpool(
                        convert, item.path, output, item.info, job.target, caps
                    )
                    if generated is not None:
                        output = generated
                job.result = output
                stem = Path(item.name).stem
                for suffix in ("tar.gz", "tar.bz2", "tar.xz"):
                    if item.name.lower().endswith("." + suffix):
                        stem = item.name[: -(len(suffix) + 1)]
                        break
                job.filename = (
                    "images_merged.pdf"
                    if job.kind == "images_to_pdf"
                    else stem
                    + (
                        "_pages" + output.suffix
                        if worker_spec and worker_spec["mode"] == "export"
                        else "_converted" + (output.suffix if worker_spec else "." + job.target)
                    )
                )
                if job.kind == "pack_archive":
                    job.filename = "files_compressed." + job.target
                elif job.kind == "image_process":
                    job.filename = stem + "_processed." + job.target
                elif job.kind in {"video_process", "audio_extract"}:
                    job.filename = (
                        stem + ("_audio." if job.kind == "audio_extract" else "_processed.") + job.target
                    )
                elif job.target == "original":
                    suffix = "." + item.info.format
                    job.filename = (
                        item.name[: -len(suffix)]
                        if item.name.lower().endswith(suffix)
                        else stem + "_decompressed.bin"
                    )
                    job.filename = job.filename or "decompressed.bin"
                elif job.target in {"gz", "bz2", "xz"}:
                    job.filename = item.name + "." + job.target
                job.size = output.stat().st_size
                job.artifact = await remote_files.publish(
                    output, job.filename, metadata={"source": "file-converter", "kind": "result"}
                )
                job.status = "completed"
        except Exception as exc:
            logger.exception("Conversion failed for job %s", job.id)
            job.error = (
                str(exc) if isinstance(exc, ConversionError) else "转换失败，请检查文件或尝试其他目标格式"
            )
            if isinstance(exc, FileServiceError):
                job.error = "File Service: " + exc.code
                if hasattr(exc, "file_id"):
                    job.error += (
                        "; uploaded file_id=" + exc.file_id + "; resolve this ID instead of re-uploading"
                    )
            job.status = "failed"
            shutil.rmtree(work, ignore_errors=True)
        finally:
            job.finished_at = time.time()
            if started_clock is not None:
                job.duration_seconds = max(0, time.monotonic() - started_clock)
            if reserved:
                reserved_bytes -= reservation
            expires = time.time() + config.TTL
            for file_id in job.file_ids or [item.id]:
                source = uploads.get(file_id)
                if source:
                    source.active = False
                    source.expires = expires
            job.expires = expires

    @api.post("/api/files/{file_id}/convert", status_code=202)
    async def start(file_id: str, body: ConvertRequest):
        item = get_upload(file_id)
        if body.target not in item.info.targets:
            raise HTTPException(422, "不支持此转换目标，请选择上传结果中提供的格式")
        spec = None
        fields = body.model_fields_set - {"target"}
        if item.info.category == "video" and body.target in {"gif", "webp"}:
            if fields - {"start", "duration", "fps", "width"}:
                raise HTTPException(422, "视频转动画仅支持 start、duration、fps、width 参数")
            spec = {
                "mode": "media",
                "source": str(item.path),
                "format": item.info.format,
                "target": body.target,
                "caps": caps,
                "options": body.model_dump(include={"start", "duration", "fps", "width"}),
            }
        elif item.info.format in TABLE_FORMATS and body.target in TABLE_FORMATS:
            if fields - {"sheets", "formula_mode", "bundle"}:
                raise HTTPException(422, "表格转换仅支持 sheets、formula_mode、bundle 参数")
            try:
                chosen = choose_sheets(item.info.sheets or [], body.sheets)
            except ConversionError as exc:
                raise HTTPException(422, str(exc)) from exc
            if body.bundle == "workbook" and body.target != "json":
                raise HTTPException(422, "workbook 打包方式仅适用于 JSON 输出")
            spec = {
                "mode": "table",
                "sheets": chosen,
                "formula_mode": body.formula_mode,
                "bundle": body.bundle,
            }
        elif item.info.format == "pdf" and body.target in TARGETS:
            if fields - {"pages", "dpi", "quality"}:
                raise HTTPException(422, "PDF 转图片仅支持 pages、dpi、quality 参数")
            chosen = await run_in_threadpool(validate_export, item.path, body.pages, body.dpi)
            spec = {
                "mode": "export",
                "source": str(item.path),
                "pages": chosen,
                "dpi": body.dpi,
                "quality": body.quality,
                "target": body.target,
            }
        elif fields:
            raise HTTPException(422, "这些参数仅适用于表格转换、PDF 转图片或视频转动画")
        elif (item.info.format in {"gif", "webp"} and body.target in {"gif", "webp", "mp4"}) or (
            item.info.format == "tiff" and body.target == "pdf"
        ):
            spec = {
                "mode": "media",
                "source": str(item.path),
                "format": item.info.format,
                "target": body.target,
                "caps": caps,
            }
        if spec is None and (
            body.target in {"gz", "bz2", "xz", "original", "7z", "rar"} or item.info.format in {"7z", "rar"}
        ):
            spec = {
                "mode": "archive",
                "source": str(item.path),
                "format": item.info.format,
                "target": body.target,
                "rar_encoder": caps.get("rar_encoder"),
            }
        item = get_upload(file_id)
        if item.active:
            raise HTTPException(409, "此文件已有正在运行的转换任务")
        if sum(j.status in {"queued", "converting"} for j in jobs.values()) >= 16:
            raise HTTPException(429, "转换队列已满，请稍后重试")
        if sum(item.id in (j.file_ids or [j.file_id]) for j in jobs.values()) >= 10:
            raise HTTPException(429, "此文件已生成 10 个转换任务，请删除文件后重新上传")
        item.active = True
        job = Job(
            uuid.uuid4().hex,
            file_id,
            body.target,
            source_files=[{"name": item.name, "format": item.info.format}],
        )
        jobs[job.id] = job
        task = asyncio.create_task(run_job(job, item, spec))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return public_job(job)

    @api.post("/api/files/{file_id}/video-process", status_code=202)
    async def process_video(file_id: str, body: VideoRequest):
        item = get_upload(file_id)
        meta = item.info.video_edit
        if item.info.category != "video" or not meta or not caps.get("ffmpeg"):
            raise HTTPException(422, "仅支持当前引擎可读取的视频文件")
        target = validate_video(body, meta, caps, item.info.format)
        if item.active:
            raise HTTPException(409, "此文件已有正在运行的任务")
        if sum(j.status in {"queued", "converting"} for j in jobs.values()) >= 16:
            raise HTTPException(429, "处理队列已满，请稍后重试")
        if sum(item.id in (j.file_ids or [j.file_id]) for j in jobs.values()) >= 10:
            raise HTTPException(429, "此文件已达 10 个任务上限，请删除旧结果或重新上传")
        item.active = True
        job = Job(
            uuid.uuid4().hex,
            file_id,
            target,
            kind="audio_extract" if body.mode == "audio" else "video_process",
            source_files=[{"name": item.name, "format": item.info.format}],
        )
        jobs[job.id] = job
        spec = {
            "mode": "video_process",
            "source": str(item.path),
            "format": item.info.format,
            "metadata": meta,
            "caps": caps,
            "options": body.model_dump(exclude_unset=True),
        }
        task = asyncio.create_task(run_job(job, item, spec))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return public_job(job)

    @api.get("/api/files/{file_id}/image-preview")
    async def image_preview(file_id: str):
        item = get_upload(file_id)
        if not item.image_edit:
            raise HTTPException(422, "仅支持单帧位图预览")
        if item.active:
            raise HTTPException(409, "此文件已有正在运行的任务")
        item.active = True
        work = item.path.parent / uuid.uuid4().hex
        work.mkdir()
        try:
            async with semaphore:
                result = await run_in_threadpool(
                    run_worker,
                    work,
                    {
                        "mode": "image_process",
                        "preview": True,
                        "source": str(item.path),
                    },
                )
                return Response(
                    (work / result["output"]).read_bytes(),
                    media_type="image/png",
                    headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
                )
        finally:
            shutil.rmtree(work, ignore_errors=True)
            item.active = False
            item.expires = time.time() + config.TTL

    @api.post("/api/files/{file_id}/image-process", status_code=202)
    async def process_image(file_id: str, body: ImageRequest):
        item = get_upload(file_id)
        if not item.image_edit or body.target not in item.image_edit["targets"]:
            raise HTTPException(422, "仅支持单帧位图和当前可用的图片输出格式")
        dimensions((item.image_edit["width"], item.image_edit["height"]), body)
        if item.active:
            raise HTTPException(409, "此文件已有正在运行的任务")
        if sum(j.status in {"queued", "converting"} for j in jobs.values()) >= 16:
            raise HTTPException(429, "处理队列已满，请稍后重试")
        if sum(item.id in (j.file_ids or [j.file_id]) for j in jobs.values()) >= 10:
            raise HTTPException(429, "此文件已达 10 个任务上限，请删除旧结果或重新上传")
        item.active = True
        job = Job(
            uuid.uuid4().hex,
            file_id,
            body.target,
            kind="image_process",
            source_files=[{"name": item.name, "format": item.info.format}],
        )
        jobs[job.id] = job
        spec = {"mode": "image_process", "source": str(item.path), "options": body.model_dump()}
        task = asyncio.create_task(run_job(job, item, spec))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return public_job(job)

    @api.post("/api/archives/pack", status_code=202)
    async def pack(body: PackRequest):
        if len(set(body.file_ids)) != len(body.file_ids):
            raise HTTPException(422, "打包列表不能包含重复文件")
        sources = [get_upload(file_id) for file_id in body.file_ids]
        if any(source.size > config.LIMITS["archive"] for source in sources):
            raise HTTPException(413, "所选文件超过压缩单文件大小限制")
        if sum(source.size for source in sources) > 512 * config.MIB:
            raise HTTPException(413, "待打包文件总大小不能超过 512 MB")
        if any(source.active for source in sources):
            raise HTTPException(409, "选中的文件已有运行中的任务")
        if sum(j.status in {"queued", "converting"} for j in jobs.values()) >= 16:
            raise HTTPException(429, "转换队列已满，请稍后重试")
        if any(
            sum(source.id in (j.file_ids or [j.file_id]) for j in jobs.values()) >= 10 for source in sources
        ):
            raise HTTPException(429, "选中的文件已达任务上限，请重新上传")
        for source in sources:
            source.active = True
        job = Job(
            uuid.uuid4().hex,
            sources[0].id,
            body.target,
            file_ids=body.file_ids,
            kind="pack_archive",
            source_files=[{"name": source.name, "format": source.info.format} for source in sources],
        )
        jobs[job.id] = job
        spec = {
            "mode": "archive",
            "pack": True,
            "target": body.target,
            "sources": [{"path": str(source.path), "name": source.name} for source in sources],
        }
        task = asyncio.create_task(run_job(job, sources[0], spec))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return public_job(job)

    @api.post("/api/images/merge", status_code=202)
    async def merge(body: MergeRequest):
        if len(set(body.file_ids)) != len(body.file_ids):
            raise HTTPException(422, "合成列表不能包含重复图片")
        sources = [get_upload(file_id) for file_id in body.file_ids]
        if any(source.info.category != "image" for source in sources):
            raise HTTPException(422, "仅能合成已识别的图片文件")
        if any(source.info.format == "svg" for source in sources):
            raise HTTPException(422, "SVG 请先转为 PNG，再参与图片合成")
        if any(source.active for source in sources):
            raise HTTPException(409, "选中的图片已有运行中的任务")
        if sum(j.status in {"queued", "converting"} for j in jobs.values()) >= 16:
            raise HTTPException(429, "转换队列已满，请稍后重试")
        if any(
            sum(source.id in (j.file_ids or [j.file_id]) for j in jobs.values()) >= 10 for source in sources
        ):
            raise HTTPException(429, "选中的图片已达任务上限，请重新上传")
        for source in sources:
            source.active = True
        job = Job(
            uuid.uuid4().hex,
            sources[0].id,
            "pdf",
            file_ids=body.file_ids,
            kind="images_to_pdf",
            source_files=[{"name": source.name, "format": source.info.format} for source in sources],
        )
        jobs[job.id] = job
        spec = {
            "mode": "merge",
            "sources": [str(source.path) for source in sources],
            "layout": body.layout,
            "dpi": body.dpi,
        }
        task = asyncio.create_task(run_job(job, sources[0], spec))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return public_job(job)

    def get_job(job_id: str) -> Job:
        job = jobs.get(job_id)
        if job is not None and job.access_scope != delegated_user_id():
            raise HTTPException(404, "job not found")
        if not job:
            raise HTTPException(404, "任务不存在或已过期")
        for file_id in job.file_ids or [job.file_id]:
            get_upload(file_id)
        return job

    @api.get("/api/jobs/{job_id}")
    async def status(job_id: str):
        job = get_job(job_id)
        if job.artifact:
            import httpx

            async with httpx.AsyncClient() as client:
                job.artifact = await remote_files.resolve(client, job.artifact["file_id"])
        return public_job(job)

    @api.get("/api/jobs/{job_id}/download")
    async def download(job_id: str):
        job = get_job(job_id)
        if job.status != "completed":
            raise HTTPException(409, "转换尚未完成，没有可下载的文件")
        if not job.artifact:
            raise HTTPException(404, "result file not found")
        return await remote_files.content_response(job.artifact["file_id"], download=True)

    @api.delete("/api/jobs/{job_id}", status_code=204)
    async def delete_result(job_id: str):
        job = get_job(job_id)
        if job.status in {"queued", "converting"}:
            raise HTTPException(409, "任务运行中无法删除结果")
        work = uploads[job.file_id].path.parent / job.id
        shutil.rmtree(work, ignore_errors=True)
        jobs.pop(job.id, None)

    @api.delete("/api/files/{file_id}", status_code=204)
    async def delete(file_id: str):
        item = get_upload(file_id)
        if item.active:
            raise HTTPException(409, "转换过程中无法删除，请在任务完成后重试")
        remove(item)

    mcp = create_mcp_server(api)
    api.state.mcp = mcp
    api.mount("/mcp", MCPAccessMiddleware(mcp.streamable_http_app(), config.MCP_TOKEN))
    return api


class BodyLimitMiddleware:
    """Bound actual multipart bytes before Starlette spools an oversized request."""

    def __init__(self, app):
        self.app = app
        self.limit = max(config.LIMITS.values()) + config.MIB

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers", []))
        try:
            declared = int(headers.get(b"content-length", b"0"))
        except ValueError:
            declared = 0
        if declared > self.limit:
            return await JSONResponse({"detail": "请求超过 500 MB 上传限制"}, status_code=413)(
                scope, receive, send
            )
        consumed = 0

        async def limited_receive():
            nonlocal consumed
            message = await receive()
            consumed += len(message.get("body", b""))
            if consumed > self.limit:
                raise HTTPException(413, "请求超过 500 MB 上传限制")
            return message

        await self.app(scope, limited_receive, send)


app = create_app()
