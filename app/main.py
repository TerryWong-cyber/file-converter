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
from typing import Annotated

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import config
from .converters import (
    ARCHIVES,
    IMAGE_FORMATS,
    OFFICE,
    ConversionError,
    FileInfo,
    capabilities,
    convert,
    extension,
    inspect_file,
)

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


@dataclass
class Job:
    id: str
    file_id: str
    target: str
    status: str = "queued"
    error: str | None = None
    result: Path | None = None
    filename: str | None = None
    size: int | None = None
    created: float = field(default_factory=time.time)
    expires: float | None = None


class ConvertRequest(BaseModel):
    target: str = Field(min_length=1, max_length=12)


def public_file(item: Upload) -> dict:
    return {
        "id": item.id,
        "name": item.name,
        "size": item.size,
        **asdict(item.info),
        "max_size": config.LIMITS[item.info.category],
        "expires_at": item.expires,
    }


def public_job(item: Job) -> dict:
    return {
        "id": item.id,
        "file_id": item.file_id,
        "target": item.target,
        "status": item.status,
        "error": item.error,
        "filename": item.filename,
        "size": item.size,
        "expires_at": item.expires,
        "download_url": f"/api/jobs/{item.id}/download" if item.status == "completed" else None,
    }


def create_app() -> FastAPI:
    uploads: dict[str, Upload] = {}
    jobs: dict[str, Job] = {}
    tasks: set[asyncio.Task] = set()
    pending_uploads = 0
    reserved_bytes = 0
    caps: dict = {}
    sessions = config.DATA_DIR / "sessions"
    semaphore = asyncio.Semaphore(config.WORKERS)

    def remove(item: Upload) -> None:
        shutil.rmtree(item.path.parent, ignore_errors=True)
        uploads.pop(item.id, None)
        for key in [key for key, job in jobs.items() if job.file_id == item.id]:
            jobs.pop(key, None)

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
        yield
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
    api.state.uploads = uploads
    api.state.jobs = jobs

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
                    "formats": list(IMAGE_FORMATS.values()),
                },
                {
                    "id": "document",
                    "label": "文档",
                    "max_size": config.LIMITS["document"],
                    "formats": ["txt", "md", "html", "pdf", "docx"]
                    + (sorted(OFFICE - {"docx"}) if caps.get("libreoffice") else []),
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
                    "id": "archive",
                    "label": "压缩包",
                    "max_size": config.LIMITS["archive"],
                    "formats": sorted(ARCHIVES),
                },
            ],
            "engines": {"ffmpeg": bool(caps.get("ffmpeg")), "libreoffice": bool(caps.get("libreoffice"))},
            "ttl_seconds": config.TTL,
            "max_batch": 10,
            "notes": [
                "文本类文档限制 10 MB；图片限制 4000 万像素。",
                "压缩包展开限制 512 MB / 2000 个条目。",
                "不支持加密文件、OCR 或跨类别的任意转换。",
            ],
        }

    def get_upload(file_id: str) -> Upload:
        item = uploads.get(file_id)
        if not item or (item.expires <= time.time() and not item.active):
            if item:
                remove(item)
            raise HTTPException(404, "文件不存在或已过期，请重新上传")
        return item

    @api.post("/api/files", status_code=201)
    async def upload(file: Annotated[UploadFile, File()]):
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
            if not size:
                raise HTTPException(422, "请上传非空文件")
            info = await run_in_threadpool(inspect_file, source, name, caps)
            if size > config.LIMITS[info.category]:
                raise HTTPException(
                    413, f"此类别文件最多支持 {config.LIMITS[info.category] // config.MIB} MB"
                )
            if not info.targets:
                raise HTTPException(422, "当前环境没有可用的转换目标")
            item = Upload(file_id, name, size, source, info, time.time() + config.TTL)
            uploads[file_id] = item
            return public_file(item)
        except (HTTPException, ConversionError):
            shutil.rmtree(folder, ignore_errors=True)
            raise
        except Exception as exc:
            shutil.rmtree(folder, ignore_errors=True)
            logger.info("File inspection failed: %s", type(exc).__name__)
            raise HTTPException(422, "无法读取文件，请检查文件内容、编码或完整性") from exc
        finally:
            pending_uploads -= 1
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

    async def run_job(job: Job, item: Upload):
        nonlocal reserved_bytes
        reserved = False
        work = item.path.parent / job.id
        work.mkdir()
        output = work / ("result." + job.target)
        try:
            async with semaphore:
                job.status = "converting"
                if disk_usage() + reserved_bytes + 512 * config.MIB > config.DISK_LIMIT:
                    raise ConversionError("临时存储不足以容纳转换副本，请删除部分文件后重试")
                reserved_bytes += 512 * config.MIB
                reserved = True
                await run_in_threadpool(convert, item.path, output, item.info, job.target, caps)
                job.result = output
                stem = Path(item.name).stem
                for suffix in ("tar.gz", "tar.bz2", "tar.xz"):
                    if item.name.lower().endswith("." + suffix):
                        stem = item.name[: -(len(suffix) + 1)]
                        break
                job.filename = stem + "_converted." + job.target
                job.size = output.stat().st_size
                job.status = "completed"
        except Exception as exc:
            logger.exception("Conversion failed for job %s", job.id)
            job.error = (
                str(exc) if isinstance(exc, ConversionError) else "转换失败，请检查文件或尝试其他目标格式"
            )
            job.status = "failed"
            shutil.rmtree(work, ignore_errors=True)
        finally:
            if reserved:
                reserved_bytes -= 512 * config.MIB
            item.active = False
            item.expires = time.time() + config.TTL
            job.expires = item.expires

    @api.post("/api/files/{file_id}/convert", status_code=202)
    async def start(file_id: str, body: ConvertRequest):
        item = get_upload(file_id)
        if body.target not in item.info.targets:
            raise HTTPException(422, "不支持此转换目标，请选择上传结果中提供的格式")
        if item.active:
            raise HTTPException(409, "此文件已有正在运行的转换任务")
        if sum(j.status in {"queued", "converting"} for j in jobs.values()) >= 16:
            raise HTTPException(429, "转换队列已满，请稍后重试")
        if sum(j.file_id == item.id for j in jobs.values()) >= 10:
            raise HTTPException(429, "此文件已生成 10 个转换任务，请删除文件后重新上传")
        item.active = True
        job = Job(uuid.uuid4().hex, file_id, body.target)
        jobs[job.id] = job
        task = asyncio.create_task(run_job(job, item))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return public_job(job)

    def get_job(job_id: str) -> Job:
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(404, "任务不存在或已过期")
        get_upload(job.file_id)
        return job

    @api.get("/api/jobs/{job_id}")
    async def status(job_id: str):
        return public_job(get_job(job_id))

    @api.get("/api/jobs/{job_id}/download")
    async def download(job_id: str):
        job = get_job(job_id)
        if job.status != "completed" or not job.result or not job.result.is_file():
            raise HTTPException(409, "转换尚未完成，没有可下载的文件")
        return FileResponse(
            job.result,
            filename=job.filename,
            media_type="application/octet-stream",
            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"},
        )

    @api.delete("/api/files/{file_id}", status_code=204)
    async def delete(file_id: str):
        item = get_upload(file_id)
        if item.active:
            raise HTTPException(409, "转换过程中无法删除，请在任务完成后重试")
        remove(item)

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
