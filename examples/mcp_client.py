"""Real agent-side HTTP upload + MCP conversion + streamed result download."""

import argparse
import asyncio
import os
import time
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def convert(source: Path, target: str, output: Path, base_url: str):
    token = os.getenv("CONVERTER_MCP_TOKEN", "")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(headers=headers, timeout=60, follow_redirects=True) as http:
        with source.open("rb") as file:
            response = await http.post(
                base_url + "/api/files", params={"purpose": "auto"}, files={"file": (source.name, file)}
            )
        response.raise_for_status()
        file_id = response.json()["id"]
        async with (
            httpx.AsyncClient(headers=headers, timeout=60, follow_redirects=True) as mcp_http,
            streamable_http_client(base_url + "/mcp/", http_client=mcp_http) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            await session.initialize()

            async def call(name: str, arguments: dict) -> dict:
                result = await session.call_tool(name, arguments)
                if result.isError:
                    raise RuntimeError(str(result.content))
                return result.structuredContent

            job = await call("convert_file", {"file_id": file_id, "options": {"target": target}})
            deadline = time.monotonic() + 600
            while job["status"] in {"queued", "converting"}:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"Job {job['id']} still running; poll get_job later")
                job = await call("wait_job", {"job_id": job["id"], "timeout_seconds": 30})
            result = await call("get_result", {"job_id": job["id"]})
            # Use the known server base, also works when the server's advertised URL is not configured.
            async with http.stream("GET", base_url + f"/api/jobs/{job['id']}/download") as download:
                download.raise_for_status()
                with output.open("wb") as file:
                    async for chunk in download.aiter_bytes():
                        file.write(chunk)
            print(f"Saved {result['filename']} to {output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target")
    parser.add_argument("output", type=Path)
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    asyncio.run(convert(args.source, args.target, args.output, args.url.rstrip("/")))
