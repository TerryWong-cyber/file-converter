# MCP 服务与 Agent 调用

原有 FastAPI 服务同时提供 **Streamable HTTP MCP**，地址为 `http://127.0.0.1:8000/mcp/`。使用官方 Python SDK 的 FastMCP（依赖锁定在 1.x），采用无会话 HTTP + JSON 响应。REST API 和网页继续使用原接口；MCP 与 REST 共用同一组上传文件、任务、并发锁、大小限制和过期清理。

## 启动与连接

```bash
uv sync --locked
uv run uvicorn main:app --host 127.0.0.1 --port 8000 --env-file .env
```

也可使用 `docker compose up --build -d`。无需额外启动 MCP 进程；必须单进程运行，不能添加 `--workers`。客户端选择 Streamable HTTP transport，URL 填 `http://127.0.0.1:8000/mcp/`，不是旧式 SSE `/sse`。`/mcp` 会重定向到 `/mcp/`。

若配置 `CONVERTER_MCP_TOKEN`，客户端请求须带 `Authorization: Bearer <token>`。默认不设置 token，适合受信任的本机使用。这是可选的共享 token 校验，不提供 OAuth 登录发现。**该 token 仅保护 `/mcp/`；现有 `/api/*` 上传、查询、下载仍使用随机 ID，未新增身份验证或租户隔离。** 公网部署需在网关对整个服务统一鉴权，不能只依靠 MCP token。

反向代理或内网部署时设置：

```dotenv
CONVERTER_PUBLIC_BASE_URL=https://converter.example.com
CONVERTER_MCP_ALLOWED_HOSTS=127.0.0.1:*,localhost:*,converter.example.com
CONVERTER_MCP_ALLOWED_ORIGINS=http://localhost:*,https://agent.example.com
```

`PUBLIC_BASE_URL` 必须是 agent 可访问的服务地址（容器内部 localhost 通常不适用），用于返回完整上传/下载 URL。代理若使用非默认端口，把对应 `hostname:port` 加入 allowed hosts；Host/Origin 检查保持启用。无浏览器 Origin 的服务端 agent 不需要 Origin 配置。浏览器客户端还须在网关配置适当 CORS 及允许 Authorization、MCP-Protocol-Version 等头；当前网页 CORS 面向原 REST 前端，未提供跨域浏览器 MCP 连接配置。

## 工具

| 工具 | 参数与行为 |
| --- | --- |
| `get_capabilities` | 无参数；当前格式、引擎、限额，以及 MCP 上传/内联大小上限 |
| `import_file_from_url` | `file_url`, 可选 `filename`, `purpose`；下载公开/签名 HTTP(S) 文件并返回上传 ID |
| `upload_file` | `filename`, `content_base64`, `purpose`（默认 `auto`）；返回 `id`、`targets` 与元数据 |
| `get_file` | `file_id`；查询文件格式、目标、图片/视频处理能力 |
| `convert_file` | `file_id`, `options`；`options.target` 必填，其余按转换类型提供 |
| `process_image` | `file_id`, `options`；裁剪、旋转、翻转、缩放、压缩 |
| `process_video` | `file_id`, `options`；压缩、分辨率、静音、截取、提取音频 |
| `pack_archive` | `options: {file_ids, target}`；最多 10 个文件，默认 ZIP |
| `merge_images` | `options: {file_ids, layout, dpi}`；按列表顺序合成 PDF |
| `get_job` | `job_id`；查询任务、错误、文件名、大小及完成后的下载 URL |
| `wait_job` | `job_id`, `timeout_seconds`（默认 10，0–30）；限时等待，超时返回当前状态 |
| `get_result` | `job_id`, `inline`（默认 false）；获取下载信息，可内联小结果 |
| `delete_job` | `job_id`；删除已结束任务及结果，保留源文件 |
| `delete_file` | `file_id`；删除源文件以及所有依赖它的任务和结果 |

所有输入 ID 为上传/任务返回的 32 位十六进制字符串。工具公开 JSON Schema，操作选项复用 REST 的 Pydantic 模型，约束和默认值一致。删除工具标记 `destructiveHint`，查询工具标记 `readOnlyHint`；无效 ID、参数、目标、文件过期、运行中删除等通过 MCP `isError` 返回。任务本身失败时 `get_job`/`wait_job` 返回 `status: failed` 和 `error`；`get_result` 对未完成或失败任务报工具错误。

### 完整调用流程

1. `get_capabilities`，确认当前引擎与格式能力。
2. 使用 `import_file_from_url` 导入 URL 或上传文件，读取响应 `id`（后续的 `file_id`）以及 `targets`。
3. `convert_file({"file_id":"...","options":{"target":"html"}})`，获取任务 `id`。
4. `wait_job({"job_id":"...","timeout_seconds":30})`，若仍 queued/converting 则继续等待。
5. `get_result({"job_id":"..."})`，用 HTTP GET 下载 `files[].file_url`（兼容保留 `download_url`）。
6. 需要直接获得小结果时用 `get_result({"job_id":"...","inline":true})`，解码 `content_base64`。

MCP Base64 上传限制为 **2 MiB 原始字节**，不接受 data URI 前缀。较大文件由 agent 运行环境通过 `POST /api/files?purpose=auto` 的 multipart 字段 `file` 上传，再把返回 ID 交给 MCP 工具。该限制独立于 REST 分类上传限额；MCP 请求体限制为 3 MiB。压缩用途可上传任意文件或空文件，`purpose=convert` 严格识别可转换输入。

内联输出限制为 **1 MiB**；超过时返回 `download_url` 与 `inline_error`，不读取大结果到 MCP 响应。大视频、压缩包等用 HTTP 流式下载。服务不接受服务器文件路径；公开/签名远程 URL 使用 `import_file_from_url` 导入。保留原始文件，处理产生独立结果。

转换参数使用原有 API 语义，PDF 页码从 **1** 开始。例如：

```json
{"file_id":"...","options":{"target":"png","pages":"1,3-5","dpi":150}}
```

普通文本转换只传 `target`；不要附带仅适用于 PDF/表格/动画的默认参数。视频快速静音示例：

```json
{"file_id":"...","options":{"mode":"video","target":"mp4","encoding":"copy","resolution":"original","mute":true}}
```

## 可运行 Python Agent 示例

仓库提供 [examples/mcp_client.py](examples/mcp_client.py)，包含官方 SDK 握手、HTTP multipart 上传、工具调用、等待和流式下载：

```bash
uv run python examples/mcp_client.py /path/to/notes.txt html /tmp/notes.html
# 有 token 时通过环境变量提供，不把 token 写入命令行参数。
# CONVERTER_MCP_TOKEN 应与服务器设置一致。
```

示例在 10 分钟后停止等待并报出任务 ID；服务端任务继续运行，可以后续查询。示例保留源文件和结果供重用，沿用 TTL 自动清理，可通过删除工具提前释放。

## 生命周期与验证

文件和任务仍是内存状态，默认有效期 60 分钟，重启后不能恢复；stateless MCP 指协议连接不保存会话，不代表任务有持久化能力。MCP/REST 上传互通，需要连接同一个服务进程。当前未增加取消或恢复运行中任务能力。

```bash
uv run pytest tests/test_mcp.py -q
uv run ruff check app tests examples main.py
```

测试覆盖协议初始化、14 个工具发现与 Schema、官方 SDK 完整转换、共享 REST 状态、Base64/ID/参数校验、打包、图片处理、图片合成 PDF、视频快速静音与原始音频提取、运行中锁定、限时等待、失败任务、结果限额、过期、删除、token 和 Host/Origin 校验。

协议实现参考：[官方 MCP Python SDK v1.x](https://github.com/modelcontextprotocol/python-sdk/tree/v1.x)。


## URL 文件输入与输出

```json
{"name":"import_file_from_url","arguments":{"file_url":"https://files.example.com/notes.txt?signature=..."}}
```

REST 对应 `POST /api/files/import-url`，JSON 字段相同。URL 下载后复用原上传函数，
`purpose` 默认 `auto`，返回 `id`、`targets` 和文件元数据；后续继续用 ID 调用转换、
图片/视频处理或打包，不重复下载源文件。`filename` 可选，用于没有扩展名的云存储下载地址。

默认仅允许公网 HTTP(S)，不接受 URL 用户名/密码或 fragment，不转发任何源站访问密钥；
云文件请由上游生成签名直链。每次重定向重新验证主机和 DNS 地址，最多跟随 3 次；
连接固定到已验证 IP，HTTPS 保留原主机证书检查，签名 query 原样保留。不使用环境代理。
配置内网源站或 PDF 服务（精确主机名/IP，无端口和通配符）：

```dotenv
CONVERTER_URL_IMPORT_ALLOWED_HOSTS=files.internal,192.168.3.67
CONVERTER_URL_IMPORT_TIMEOUT_SECONDS=120
CONVERTER_PUBLIC_BASE_URL=http://192.168.3.67:8000
```

远程下载遵循全局大小上限，再经过类别限额、磁盘限额、格式与内容校验；并发数为 WORKERS。
未完整下载、超限、超时或格式错误不会注册上传。上游需要返回原始文件内容，不是分享网页。
HTTP 压缩传输表示被拒绝，文件本身可以是合法压缩包。

完成任务统一返回 `files[]`：`file_url`、`filename`、`mime_type`、`size_bytes`、
ISO UTC `expires_at`。未完成时 `files=[]`，现有 `download_url` 与其他字段保持兼容。
目前一个任务返回一个下载文件；多页/多表结果仍遵循现有 ZIP/工作簿打包规则。
结果 URL 使用已有随机 ID 与任务 TTL，任何持有链接的人都可读取，删除或重启也会失效。
MCP token 仍只保护 MCP，REST 导入和随机 ID 下载需按部署要求加网关控制。
输出可直接交给其他服务的 URL 导入工具；这一步不自动上传 OSS/S3，也不产生永久云文件引用。
