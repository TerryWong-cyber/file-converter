# MCP 接入与 Agent 调用

`file-converter` 在同进程同端口挂载 **Streamable HTTP MCP**（路径 `/mcp/`，基于官方 MCP Python SDK 1.x，无会话 HTTP + JSON 响应），与 REST `/api/*` 共用文件池、任务队列、并发锁、大小上限与过期清理。

## 连接与鉴权

- **端点地址**：本地为 `http://127.0.0.1:8000/mcp/`，Docker Compose 默认 `http://127.0.0.1:8040/mcp/`（请保留末尾斜杠避免 `/mcp` 重定向；不是旧版 SSE `/sse`）。服务须单进程运行，禁止 `--workers`。
- **可选共享鉴权**：设置 `CONVERTER_MCP_TOKEN` 后，客户端须带 `Authorization: Bearer <token>`（不提供 OAuth）。**该 Token 仅保护 `/mcp/`，不保护 `/api/*`**；公网部署须在网关层对整个服务统一鉴权。
- **反向代理配置**：

```dotenv
CONVERTER_PUBLIC_BASE_URL=https://converter.example.com
CONVERTER_MCP_ALLOWED_HOSTS=127.0.0.1:*,localhost:*,converter.example.com
CONVERTER_MCP_ALLOWED_ORIGINS=http://localhost:*,https://agent.example.com
```

> `CONVERTER_PUBLIC_BASE_URL` 须为 Agent 可达的外部地址（非默认端口时在 `CONVERTER_MCP_ALLOWED_HOSTS` 包含 `hostname:port`）。无 `Origin` 头的服务端 Agent 无需配置 Allowed Origins；浏览器跨域调用 MCP 需另在网关处理 CORS 与 `MCP-Protocol-Version` 等请求头。

## 工具清单（14 个）

输入 ID 均为 32 位十六进制字符串；参数复用 REST Pydantic 校验，删除类标记 `destructiveHint`、查询类标记 `readOnlyHint`。

| 工具 | 参数与行为 |
| --- | --- |
| `get_capabilities` | 无参数；返回支持格式、引擎状态、分类限额及 MCP 上传/内联上限 |
| `import_file_from_url` | `file_url`、可选 `filename`、`purpose`（默认 `auto`）；导入公开/白名单 URL 并返回 `id` 与 `targets` |
| `upload_file` | `filename`、`content_base64`、`purpose`（默认 `auto`）；Base64 上传小文件（原始 ≤ 2 MiB，不带 data URI 前缀） |
| `get_file` | `file_id`；查询文件格式、可用目标及图片/视频编辑能力 |
| `convert_file` | `file_id`、`options`（`options.target` 必填，其余按转换类型传入，PDF 页码从 1 开始） |
| `process_image` | `file_id`、`options`；裁剪、旋转、翻转、缩放、质量压缩 |
| `process_video` | `file_id`、`options`；压缩、分辨率、静音、截取、提取音频 |
| `pack_archive` | `options: {file_ids, target}`；最多 10 文件合包（默认 ZIP） |
| `merge_images` | `options: {file_ids, layout, dpi}`；按序多图合 PDF |
| `get_job` | `job_id`；查询任务状态、耗时、错误及完成后下载信息 |
| `wait_job` | `job_id`、`timeout_seconds`（默认 10，范围 0–30）；限时等待，超时返回当前状态 |
| `get_result` | `job_id`、`inline`（默认 `false`）；返回 `files[]` / `download_url`，≤ 1 MiB 可内联 `content_base64` |
| `delete_job` | `job_id`；删除已结束任务与结果，保留源文件 |
| `delete_file` | `file_id`；删除源文件及所有依赖它的任务与结果 |

## 调用流程与大小边界

1. `get_capabilities` 确认引擎与格式能力。
2. 通过 `import_file_from_url`、`upload_file` 或 REST `POST /api/files?purpose=auto` 获取 `id` 与 `targets`。
3. 调用 `convert_file` / `process_image` / `process_video` / `pack_archive` / `merge_images` 获取任务 `id`。
4. 轮询 `wait_job` 至 `completed`（失败时返回 `status: failed` 与 `error`）。
5. 调用 `get_result`，通过 HTTP GET 下载 `files[].file_url`（小结果可设 `inline=true`）。

**限制与约定**：

- **MCP 载荷上限**：Base64 上传上限 **2 MiB**（MCP 请求体上限 3 MiB），大文件请改用 `import_file_from_url` 或 REST multipart 上传后再把 `file_id` 传给 MCP；内联返回上限 **1 MiB**，超限返回 `download_url` 与 `inline_error`。
- **禁止本地路径**：服务不接受服务器本地路径。
- **参数严格匹配**：仅传当前转换类型支持的参数（如 PDF 导图 `{"target":"png","pages":"1,3-5","dpi":150}`；视频快速静音 `{"mode":"video","target":"mp4","encoding":"copy","resolution":"original","mute":true}`），勿为普通转换附带无关默认项。
- **内存状态**：任务与上传映射存内存（默认 TTL 60 分钟），重启后清空；stateless MCP 仅表示无连接会话，不代表任务跨重启持久化。

## URL 文件输入与输出

REST 对应 `POST /api/files/import-url`，与 MCP `import_file_from_url` 字段一致（`file_url`、可选 `filename`、`purpose`）：

```json
{"name":"import_file_from_url","arguments":{"file_url":"https://files.example.com/notes.txt?signature=..."}}
```

- **安全校验**：默认仅允许公网 HTTP(S)，逐跳校验重定向（最多 3 次）并固定解析 IP（HTTPS 保留证书主机名校验）；拒绝凭据、`#fragment`、压缩 HTTP 传输与环境代理，保留签名查询参数。并发数受 `CONVERTER_WORKERS` 控制。
- **内网白名单**：需导入内网源站时，在 `.env` 配置精确主机/IP（不含端口或通配符）：

  ```dotenv
  CONVERTER_URL_IMPORT_ALLOWED_HOSTS=files.internal
  CONVERTER_URL_IMPORT_TIMEOUT_SECONDS=120
  ```

- **统一产物输出**：完成任务在 `files[]` 中返回 File Service 的稳定 `file_id`、短期签名 `file_url`、`filename`、`mime_type`、`size_bytes` 与 `expires_at`（同时兼容保留 `download_url`），可直接交给其他处理服务。

## Python Agent 示例与验证

仓库提供完整客户端示例 [examples/mcp_client.py](examples/mcp_client.py)（含 SDK 握手、multipart 上传、工具调用、轮询与流式下载）：

```bash
# 如启用鉴权，通过环境变量 CONVERTER_MCP_TOKEN 传入（勿写在命令行）
uv run python examples/mcp_client.py /path/to/notes.txt html /tmp/notes.html
```

测试命令：

```bash
uv run pytest tests/test_mcp.py -q
uv run ruff check app tests examples main.py
```
