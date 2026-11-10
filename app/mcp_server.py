"""MCP transport adapter; all operations reuse the application's REST handlers."""

import asyncio
import base64
import binascii
import json
import secrets
import time
from typing import Annotated, Any, Literal

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.responses import JSONResponse

from . import config
from .tracking import tracking
from .service_identity import user_headers
from .image_processing import ImageRequest
from .requests import ConvertRequest, MergeRequest, PackRequest
from .video_processing import VideoRequest

UPLOAD_LIMIT = 2 * config.MIB
RESULT_LIMIT = config.MIB
FileID = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]


class MCPAccessMiddleware:
    """Optional shared bearer token for the MCP endpoint only (not OAuth)."""

    def __init__(self, app, token: str):
        self.app = app
        self.token = token

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and self.token:
            supplied = dict(scope.get("headers", [])).get(b"authorization", b"")
            expected = ("Bearer " + self.token).encode()
            if not secrets.compare_digest(supplied, expected):
                return await JSONResponse(
                    {"detail": "MCP requires a valid bearer token"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )(scope, receive, send)
        await self.app(scope, receive, send)


def create_mcp_server(api) -> FastMCP:
    mcp = FastMCP(
        "File Converter",
        instructions=(
            "Query get_capabilities, then import_file_from_url for public/signed HTTP(S) files, "
            "or upload_file or use a file_id from POST /api/files. "
            "Select targets returned by the upload. Submit an operation, wait_job/get_job, "
            "then get_result. Jobs are asynchronous; queued does not mean completed. "
            "Uploads/results expire and do not survive restart. PDF pages are 1-based. "
            "No local path imports. Private URL hosts require server allowlist configuration. "
            "Results include files[] with reusable file_url links and expires_at. "
            "Large files can use URL import or HTTP multipart upload."
        ),
        stateless_http=True,
        json_response=True,
        streamable_http_path="/",
        max_request_body_size=3 * config.MIB,
        transport_security=TransportSecuritySettings(
            allowed_hosts=config.MCP_ALLOWED_HOSTS,
            allowed_origins=config.MCP_ALLOWED_ORIGINS,
        ),
    )
    read = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    write = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
    delete = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)

    async def request(method: str, path: str, **kwargs) -> httpx.Response:
        # In-process ASGI calls share queue, locks, expiry and validation with the web API.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api), base_url="http://converter.internal"
        ) as client:
            try:
                incoming = mcp.get_context().request_context.request
                headers = dict(incoming.headers) if incoming is not None else {}
            except ValueError:
                headers = {}
            with tracking.incoming(headers):
                response = await client.request(method, path, headers=user_headers({**tracking.propagation_headers(), **({"Authorization": headers["authorization"]} if headers.get("authorization") else {})}), **kwargs)
        if response.is_error:
            body = response.json()
            raise ToolError(
                json.dumps(
                    {
                        "status": response.status_code,
                        "detail": body.get("detail", "Request failed"),
                        **({"file_id": body["file_id"]} if body.get("file_id") else {}),
                    }
                )
            )
        return response

    def job_info(job: dict) -> dict[str, Any]:
        if (job.get("download_url") or "").startswith("/"):
            job["download_url"] = config.PUBLIC_BASE_URL + job["download_url"]
        return job

    @mcp.tool(annotations=read)
    async def get_capabilities() -> dict[str, Any]:
        """List current engines, input formats, options and limits. Check before choosing operations."""
        result = (await request("GET", "/api/capabilities")).json()
        result["mcp"] = {
            "upload_max_bytes": UPLOAD_LIMIT,
            "inline_result_max_bytes": RESULT_LIMIT,
            "url_import_tool": "import_file_from_url",
            "url_import_timeout_seconds": config.URL_IMPORT_TIMEOUT_SECONDS,
            "output_files": "files[]: file_url, filename, mime_type, size_bytes, expires_at",
            "http_upload_url": config.PUBLIC_BASE_URL + "/api/files",
        }
        return result

    @mcp.tool(
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            openWorldHint=True,
        )
    )
    async def import_file_from_url(
        file_url: Annotated[str, Field(min_length=1, max_length=16384)],
        filename: Annotated[str | None, Field(min_length=1, max_length=180)] = None,
        purpose: Literal["auto", "convert", "compress"] = "auto",
    ) -> dict[str, Any]:
        """Download a public/signed HTTP(S) file URL; return id, targets and metadata.

        Existing file size, format and storage limits apply. Private hosts require explicit
        server configuration. No source Authorization headers are forwarded.
        """
        return (
            await request(
                "POST",
                "/api/files/import-url",
                json={
                    "file_url": file_url,
                    "filename": filename,
                    "purpose": purpose,
                },
            )
        ).json()

    @mcp.tool(annotations=write)
    async def upload_file(
        filename: Annotated[str, Field(min_length=1, max_length=180)],
        content_base64: Annotated[str, Field(max_length=4 * ((UPLOAD_LIMIT + 2) // 3))],
        purpose: Literal["auto", "convert", "compress"] = "auto",
    ) -> dict[str, Any]:
        """Upload strict Base64 bytes (max 2 MiB); returns file_id as id, targets and metadata.

        For larger files use HTTP multipart POST /api/files?purpose=auto, field file.
        auto inspects convertible files and preserves arbitrary files for compression.
        Never supply a data URI or server filesystem path.
        """
        try:
            data = base64.b64decode(content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ToolError("content_base64 must be valid Base64 without a data URI prefix") from exc
        if len(data) > UPLOAD_LIMIT:
            raise ToolError("MCP uploads are limited to 2 MiB; use HTTP multipart upload")
        return (
            await request("POST", "/api/files", params={"purpose": purpose}, files={"file": (filename, data)})
        ).json()

    @mcp.tool(annotations=read)
    async def get_file(file_id: FileID) -> dict[str, Any]:
        """Inspect an existing upload, its supported targets and processing metadata."""
        return (await request("GET", f"/api/files/{file_id}")).json()

    @mcp.tool(annotations=write)
    async def convert_file(file_id: FileID, options: ConvertRequest) -> dict[str, Any]:
        """Submit conversion. options requires target from get_file's targets.

        PDF images: pages (1-based ranges e.g. '1,3-5'), dpi, quality.
        Tables: sheets, formula_mode, bundle. Video animation: start,duration,fps,width.
        Other conversions accept target only. Poll returned job id before downloading.
        """
        return job_info(
            (
                await request(
                    "POST", f"/api/files/{file_id}/convert", json=options.model_dump(exclude_unset=True)
                )
            ).json()
        )

    @mcp.tool(annotations=write)
    async def process_image(file_id: FileID, options: ImageRequest) -> dict[str, Any]:
        """Crop, rotate, flip, resize or compress a single-frame bitmap; creates a separate result."""
        return job_info(
            (
                await request(
                    "POST", f"/api/files/{file_id}/image-process", json=options.model_dump(exclude_unset=True)
                )
            ).json()
        )

    @mcp.tool(annotations=write)
    async def process_video(file_id: FileID, options: VideoRequest) -> dict[str, Any]:
        """Compress/resize/mute/trim video or extract audio. Check get_file.video_edit first.

        Times are seconds. Copy mode preserves encoding; use resolution='original'.
        For original audio extraction use mode='audio',target='original',encoding='copy'.
        """
        return job_info(
            (
                await request(
                    "POST", f"/api/files/{file_id}/video-process", json=options.model_dump(exclude_unset=True)
                )
            ).json()
        )

    @mcp.tool(annotations=write)
    async def pack_archive(options: PackRequest) -> dict[str, Any]:
        """Pack up to 10 uploaded files by ordered file_ids into zip/7z/tar/compressed tar."""
        return job_info((await request("POST", "/api/archives/pack", json=options.model_dump())).json())

    @mcp.tool(annotations=write)
    async def merge_images(options: MergeRequest) -> dict[str, Any]:
        """Merge uploaded bitmap file_ids into one PDF in list order; layout original or a4."""
        return job_info((await request("POST", "/api/images/merge", json=options.model_dump())).json())

    @mcp.tool(annotations=read)
    async def get_job(job_id: FileID) -> dict[str, Any]:
        """Query queued/converting/completed/failed status, errors, result metadata and download URL."""
        return job_info((await request("GET", f"/api/jobs/{job_id}")).json())

    @mcp.tool(annotations=read)
    async def wait_job(
        job_id: FileID,
        timeout_seconds: Annotated[int, Field(ge=0, le=30, strict=True)] = 10,
    ) -> dict[str, Any]:
        """Wait up to 30 seconds for a terminal state. Timeout returns current status; call again if needed."""
        deadline = time.monotonic() + timeout_seconds
        while True:
            job = await get_job(job_id)
            remaining = deadline - time.monotonic()
            if job["status"] in {"completed", "failed"} or remaining <= 0:
                return job
            await asyncio.sleep(min(0.25, remaining))

    @mcp.tool(annotations=read)
    async def get_result(job_id: FileID, inline: bool = False) -> dict[str, Any]:
        """Get completed result's download URL. inline=true includes Base64 only up to 1 MiB.

        Large outputs must be downloaded over HTTP; metadata is returned with inline_error.
        Failed/unfinished jobs raise a tool error. Result bytes are application/octet-stream.
        """
        job = await get_job(job_id)
        if job["status"] != "completed":
            raise ToolError(f"Result unavailable: {job['status']}. {job.get('error') or 'Poll wait_job.'}")
        if inline:
            if job["size"] > RESULT_LIMIT:
                job["inline_error"] = "Result exceeds 1 MiB; use download_url"
            else:
                response = await request("GET", f"/api/jobs/{job_id}/download")
                job["content_base64"] = base64.b64encode(response.content).decode("ascii")
                job["mime_type"] = response.headers["content-type"]
        return job

    @mcp.tool(annotations=delete)
    async def delete_file(file_id: FileID) -> dict[str, Any]:
        """Delete an upload and ALL dependent jobs/results. Running files cannot be deleted."""
        await request("DELETE", f"/api/files/{file_id}")
        return {"deleted": True, "file_id": file_id}

    @mcp.tool(annotations=delete)
    async def delete_job(job_id: FileID) -> dict[str, Any]:
        """Delete a finished/failed job and its result; preserve original uploads."""
        await request("DELETE", f"/api/jobs/{job_id}")
        return {"deleted": True, "job_id": job_id}

    return mcp
