# 万能转换器（File Converter）

基于 FastAPI 的文件格式转换与媒体处理服务（配套同级 Vue 3 前端 `file-converter-web`），单进程同时提供 REST API（`/api/*`）与 MCP 接口（`/mcp/`）。所有文件均执行真实解码、重新编码或重新打包（不通过改后缀伪装）；临时处理目录按 TTL 自动清理，已接收上传与转换结果统一经 File Service 持久化并保留稳定 `file_id`。

```text
file-converter-web / 外部 REST / MCP Agent
        │ HTTP / Multipart / Streamable HTTP
        ▼
File Converter (:8000 / Compose :8040)
        ├─ REST: /api/files、/api/jobs、/api/archives/pack、/api/images/merge ...
        ├─ MCP:  /mcp/（14 个结构化工具，与 REST 共享队列、锁与文件池）
        └─ 引擎: Pillow/PDFium/CairoSVG · openpyxl/DOCX/EPUB · FFmpeg · LibreOffice · File Service (+ 可选 Task Service)
```

## 快速开始

### 1. 本地运行

需要 Python 3.11+、`uv` 与 Node.js 20.19+ / 22.12+：

```bash
# 后端（默认监听 127.0.0.1:8000，文档 /docs）
uv sync --dev
cp .env.example .env          # 填写 FILE_SERVICE_BASE_URL / FILE_SERVICE_TOKEN 等配置
uv run uvicorn main:app --env-file .env --host 127.0.0.1 --port 8000
```

另开终端启动同级前端 `file-converter-web`（默认 `http://127.0.0.1:5173`，Vite `/api` 代理到 `8000`）：

```bash
npm ci && npm run dev
```

> 本地开发可加 `--reload`，但重载会清空内存任务状态。**生产与测试均须单进程运行，禁止使用 `uvicorn --workers`**。

### 2. Docker Compose（完整引擎环境）

镜像内置 FFmpeg、LibreOffice（Writer/Calc/Impress）、`libcairo2`、`unar` 与 Noto CJK 字体，以非 root 用户（UID/GID `1000`）+ `tmpfs` 运行，限制 CPU/内存/进程数：

```bash
cp .env.example .env          # 按需修改 CONVERTER_BIND_ADDRESS / CONVERTER_PORT / FILE_SERVICE_* 等
docker compose up -d --build
curl -fsS http://127.0.0.1:8040/api/health
```

- 容器内固定监听 `8000`，默认映射宿主机 `${CONVERTER_BIND_ADDRESS:-0.0.0.0}:${CONVERTER_PORT:-8040}:8000`（`.env.example` 默认仅绑定 `127.0.0.1:8040`）。
- Compose 通过 `env_file` 读取 `.env`（可用 `CONVERTER_ENV_FILE` 指定其他文件），自动注入 `host.docker.internal:host-gateway` 与 `init: true`，并固定 `CONVERTER_DATA_DIR=/app/data`。修改 `.env` 后执行 `docker compose up -d --force-recreate`。

## 支持范围与转换规则

上传接口返回的 `targets` 为当前文件实际可用目标（缺少引擎或编码器时自动隐藏，前端不猜测矩阵）。

| 类别 | 输入 | 输出 | 默认单文件上限 |
| --- | --- | --- | --- |
| 图片 | JPG/PNG/WebP/GIF/BMP/TIFF/ICO/HEIC/HEIF/AVIF | JPG/PNG/WebP/GIF/BMP/TIFF/AVIF/多尺寸 ICO/PDF；GIF → MP4 | 25 MB / 4000 万像素 |
| SVG | 静态内联 SVG | PNG（96 DPI）、矢量 PDF | 10 MB / 4000 万像素 |
| 基础文档 | UTF-8 TXT、Markdown、HTML、DOCX | TXT/Markdown/HTML/DOCX/PDF（按输入过滤） | 50 MB（TXT/MD/HTML 10 MB） |
| PDF | 未加密 PDF（含扫描件） | PNG/JPG/WebP；有文字层可转 TXT | 50 MB / 1000 页（导图 ≤ 100 页） |
| 数据表格 | UTF-8 CSV/TSV、表格 JSON、XLSX | CSV/TSV/JSON/XLSX（XLSX 支持拆表，无需 LibreOffice） | 50 MB（CSV/TSV/JSON 10 MB） |
| Office 增强 | DOC/DOCX/ODT/RTF、XLS/XLSX/ODS、PPT/PPTX/ODP | 同类 Office、PDF（表格另支持 CSV，需 LibreOffice） | 50 MB |
| 视频 | MP4、MOV、MKV、AVI、WebM | MP4/MOV/MKV/WebM、GIF/动态 WebP 片段；有音轨可提音频 | 500 MB |
| 音频 | MP3、WAV、FLAC、AAC、M4A、OGG | MP3/WAV/FLAC/AAC/M4A/OGG | 100 MB |
| 压缩包 | ZIP、7Z、RAR、TAR / TAR.GZ / BZ2 / XZ | ZIP ↔ 7Z、RAR → ZIP/7Z、ZIP ↔ TAR 系列（可选 RAR 输出） | 200 MB |
| 电子书 / 字幕 | EPUB 2/3；Markdown/HTML/DOCX；UTF-8 SRT/VTT/ASS | EPUB ↔ MD/HTML/DOCX、EPUB → PDF；SRT ↔ VTT、ASS → SRT/VTT | EPUB 50 MB / 字幕 10 MB |
| 单文件压缩流 | 任意文件；独立 GZ/BZ2/XZ | 逐文件压缩 GZ/BZ2/XZ；解压恢复原字节（`original`） | 200 MB（已识别文件按原类别） |

### 关键转换要点

- **图片、SVG 与动图**：
  - 按实际文件头识别；转 JPG/BMP/PDF 透明区填白，不保留 EXIF；HEIC/HEIF 仅支持解码（HDR 转 8 位），AVIF 跟随 Pillow 能力；ICO 输出单文件 7 尺寸（16–256px 透明补边）。
  - SVG 需系统 Cairo（macOS 装 `brew install cairo`，`.env.example` 已设 `DYLD_FALLBACK_LIBRARY_PATH`）；禁用外部资源、XML 实体与脚本。
  - GIF ↔ 动态 WebP 保留多帧、透明度与帧时长（上限 1000 帧 / 1 亿像素）；GIF → MP4 输出单轮无声 H.264；多帧 TIFF → PDF 按帧每页输出；视频 → GIF/WebP 默认截取前 5 秒、12 FPS、宽 ≤ 480。
- **PDF ↔ 图片与多图合成**：
  - PDF 导图由 PDFium 真实渲染（不依赖 OCR），支持 `pages`（如 `1,3,5-8`，留空全导）、`dpi`（72–300，默认 150）、`quality`（50–100，默认 90）；多页打包 ZIP，上限 100 页 / 单页 2500 万像素 / 总计 1 亿像素。
  - 多图合 PDF（`POST /api/images/merge`）最多 10 张位图（总计 ≤ 1 亿像素），支持 `original`（150 DPI 原比例）与 `a4`（自动横竖向居中不裁切）；PDF → TXT 仅提取文字层，不支持加密 PDF。
- **文档、Office、EPUB 与字幕**：
  - Markdown/HTML/DOCX 互转不依赖 LibreOffice，保留标题、列表（≤ 9 层）、表格（≤ 100 列 / 1000 行 / 1 万格）、链接与内嵌位图（≤ 100 张 / 单张 10 MB / 合计 25 MB），清除 HTML 脚本与危险链接；MD/HTML → PDF 在 LibreOffice 可用时走结构化排版，否则走文字 PDF。
  - EPUB 2/3（≤ 500 章节、拒绝 DRM）按 spine 顺序导出并重写锚点，MD/HTML/DOCX → EPUB 按 H1/H2 分章；EPUB → PDF 由 ReportLab 排版。字幕（≤ 10 万条）保留毫秒时间戳与多行文本，输出纯文本（剥离样式、定位与特效）。
- **表格转换规则（CSV / TSV / JSON / XLSX）**：
  - 原生读写不依赖 LibreOffice；CSV/TSV 读取 UTF-8（含 BOM）、输出 UTF-8 BOM 并按文本导入避免前导零与编号被改写；支持三种 JSON 结构：对象数组 `[{"列":"值"}]`、单表 `{"columns":[...],"rows":[...]}` 与多表 `{"sheets":[{"name":"...","columns":[...],"rows":[...]}]}`（拒绝嵌套对象/NaN/空数组）。
  - 选项支持 `sheets`（指定表名与顺序）、`bundle: "workbook"`（多表合为单 JSON，默认多表打 ZIP）与 `formula_mode`（`values` 读缓存值 / `formulas` 导公式文本）；上限 50 表 / 每表 10 万行 × 256 列 / 合计 100 万格。
- **压缩包、打包与可选 RAR 输出**：
  - 7Z（`py7zr`）与 RAR 解码（`unar`/`unrar`/`7z`）及 TAR 系列均流式校验，拒绝路径穿越、符号链接、加密与分卷，展开上限 512 MB / 2000 条。
  - 独立压缩工作区支持多文件原样打包（`POST /api/archives/pack`，最多 10 文件 / 单文件 200 MB / 合计 512 MB，目标 ZIP/7Z/TAR 系列）与单文件压缩流（`gz`/`bz2`/`xz` 与解压 `original`）；统一上传默认 `purpose=auto` 一次上传后可在格式转换与打包间自由切换。
  - **可选 RAR 输出（ZIP/7Z → RAR）**：由部署方自行提供已授权的官方 RAR ≥ 5 工具；设置 `CONVERTER_RAR=/path/to/rar`（Docker 场景另将工具目录只读挂载入容器）后重启，`/api/health` 中 `engines.rar_output` 为 `true` 即生效。
- **基础图片处理（`POST /api/files/{id}/image-process`）**：
  - 支持单帧可解码位图（输出 JPG/PNG/WebP/AVIF），按 EXIF 纠偏后依次执行裁剪 → 顺时针 90/180/270° 旋转 → 翻转 → 缩放（`contain`/`stretch`，默认不放大，尺寸 1–20000，总像素 ≤ 4000 万）→ 编码（`quality` 1–100，默认 85，PNG 为无损优化）。
- **基础视频处理（`POST /api/files/{id}/video-process`）**：
  - `mode=video` 支持重编码（`encoding=encode`，三档 `quality`/`balanced`/`small`，分辨率 `original`/`1080p`/`720p`/`480p`，静音、精确截取）或流拷贝快速静音/截取（`encoding=copy`，受关键帧限制）；`mode=audio` 支持转码或原始无损提取首个音轨（`target=original` + `encoding=copy`）。

## 对外接口

### REST 接口总览

所有转换与处理接口均为异步提交（返回 `202` 与任务 ID），通过统一任务轮询与下载接口获取产物；错误响应为 `{"detail": "..."}`。

| 接口 | 说明 |
| --- | --- |
| `GET /api/health` / `GET /api/capabilities` | 服务与引擎状态 / 支持格式、分类限额与处理选项 |
| `POST /api/files?purpose=auto\|convert\|compress` | Multipart（`file`）上传并识别内容，返回 `id`、`targets`、`files[]` 与处理能力 |
| `POST /api/files/import-url` | 从公开或白名单 HTTP(S) URL 导入文件，返回上传元数据 |
| `GET /api/files/{id}` / `DELETE /api/files/{id}` | 查询文件信息 / 删除源及关联任务（运行中返回 `409`） |
| `POST /api/files/{id}/convert` | 提交格式转换、PDF 导图、表格导出、视频转 GIF/WebP 或压缩流解压 |
| `GET /api/files/{id}/image-preview` | 返回纠偏后的单帧图片 PNG 预览（最大边 1200px，无缓存） |
| `POST /api/files/{id}/image-process` | 提交图片裁剪、旋转、翻转、缩放与质量压缩 |
| `POST /api/files/{id}/video-process` | 提交视频压缩、调分辨率、静音、截取或音频提取 |
| `POST /api/images/merge` | 多图按序合成 PDF（`file_ids`、可选 `layout: original\|a4`、`dpi`） |
| `POST /api/archives/pack` | 多文件原样打包（`file_ids`、`target`） |
| `GET /api/jobs/{id}` / `DELETE /api/jobs/{id}` | 查询状态、耗时与 `files[]` / 仅删除任务及结果（保留源文件） |
| `GET /api/jobs/{id}/download` | 经 File Service 校验权限后下载结果副本 |

**常用请求体示例**：

```json
// PDF 导图（POST /api/files/{id}/convert）
{"target":"png","pages":"1,3-5","dpi":150,"quality":90}

// 表格按表导出（POST /api/files/{id}/convert）
{"target":"csv","sheets":["销售"],"formula_mode":"values"}

// 视频片段转 WebP（POST /api/files/{id}/convert，start/duration/fps/width 仅限视频转 GIF/WebP）
{"target":"webp","start":2.5,"duration":4,"fps":12,"width":480}

// 图片处理（POST /api/files/{id}/image-process）
{"target":"webp","quality":85,"crop":{"x":20,"y":10,"width":600,"height":400},"rotate":90,"width":300,"resize_mode":"contain","allow_upscale":false}

// 视频压缩静音截取（POST /api/files/{id}/video-process；快速静音改 encoding=copy 且省去 preset）
{"mode":"video","target":"mp4","encoding":"encode","preset":"balanced","resolution":"720p","mute":true,"start":2.5,"end":12}

// 多图合 PDF / 多文件打包（POST /api/images/merge 或 /api/archives/pack）
{"file_ids":["id1","id2"],"layout":"a4","dpi":150}
{"file_ids":["id1","id2"],"target":"zip"}
```

### MCP 接入（`/mcp/`）

同进程挂载 Streamable HTTP 端点 `http://127.0.0.1:8000/mcp/`（Compose 默认 `8040`），暴露 **14 个工具**（覆盖上传/URL 导入、转换、图片与视频处理、打包、合 PDF、任务等待与结果获取），与 REST 共享文件与任务队列。完整工具清单、安全配置与 Python Agent 示例见 [MCP 接入说明](MCP.md)。

## 配置、生命周期与外部集成

环境变量优先于 `.env`，修改后需重启或重建容器。完整模板见 [.env.example](.env.example)。

| 分组 | 关键变量与默认值 |
| --- | --- |
| **Compose 端口** | `CONVERTER_BIND_ADDRESS`（`.env.example` 为 `127.0.0.1`，Compose 未设时 `0.0.0.0`）、`CONVERTER_PORT`（`8040`）、`CONVERTER_ENV_FILE`（`.env`） |
| **存储与并发** | `CONVERTER_DATA_DIR`（`./data`，容器固定 `/app/data`）、`CONVERTER_TTL_SECONDS`（`3600`）、`CONVERTER_WORKERS`（`2`）、`CONVERTER_MAX_FILES`（`50`）、`CONVERTER_DISK_LIMIT_MB`（`2048`）、`CONVERTER_TIMEOUT_SECONDS`（`300`）、`CONVERTER_CORS_ORIGINS` |
| **分类限额（MB）** | `CONVERTER_IMAGE_LIMIT_MB`（`25`）、`CONVERTER_DOCUMENT_LIMIT_MB`（`50`）、`CONVERTER_VIDEO_LIMIT_MB`（`500`）、`CONVERTER_AUDIO_LIMIT_MB`（`100`）、`CONVERTER_ARCHIVE_LIMIT_MB`（`200`）、`CONVERTER_OTHER_LIMIT_MB`（`50`） |
| **MCP 与 URL 导入** | `CONVERTER_MCP_TOKEN`、`CONVERTER_PUBLIC_BASE_URL`、`CONVERTER_MCP_ALLOWED_HOSTS`、`CONVERTER_MCP_ALLOWED_ORIGINS`、`CONVERTER_URL_IMPORT_ALLOWED_HOSTS`、`CONVERTER_URL_IMPORT_TIMEOUT_SECONDS`（`120`） |
| **可选外部引擎** | `CONVERTER_FFMPEG`、`CONVERTER_RAR`、`DYLD_FALLBACK_LIBRARY_PATH`（仅 macOS Cairo） |
| **File Service** | `FILE_SERVICE_BASE_URL`、`FILE_SERVICE_TOKEN`、`FILE_SERVICE_STORAGE_NAMESPACE`（`default`）、`FILE_SERVICE_TIMEOUT_SECONDS`（`120`） |
| **任务跟踪与委派** | `TASK_SERVICE_BASE_URL`、`TASK_SERVICE_TOKEN`、`TASK_SERVICE_OWNER_ID`、`TASK_SERVICE_DATABASE_URL`、`TASK_SERVICE_CONTEXT_TOKEN`、`INTERNAL_SERVICE_TOKEN` |

### 生命周期与边界

- **本地临时会话**：临时文件存放在 `CONVERTER_DATA_DIR/sessions/<随机ID>/`，默认 60 分钟过期（每次转换结束重置，每 30 秒后台清理），每运行任务预留 512 MB 且单输出上限 512 MB；并发默认 2、队列上限 16、单文件不可并行且最多 10 次任务。重启会清空内存任务与旧临时目录。
- **安全边界**：REST `/api/*` 依赖随机 ID 访问，未内置用户登录或租户隔离（`CONVERTER_MCP_TOKEN` 仅保护 `/mcp/`）；公网部署务必在网关层统一鉴权、限流并调高上传体积与读超时，对不可信 Office 文档做好容器隔离。
- **File Service 接入**：已接收上传、URL 导入副本与转换结果均持久化至 File Service，详见 [文件服务接入](FILE_SERVICE.md)。
- **跨工具任务管理（可选）**：在 `.env` 配置 `TASK_SERVICE_BASE_URL`、`TASK_SERVICE_TOKEN` 与 `TASK_SERVICE_DATABASE_URL`（Docker 中填容器可达地址，勿用容器自身 `127.0.0.1`）即可接入同级 `task-service`，未配置时独立运行。网页与 MCP 在共用执行边界统一登记不重复建单，状态存入 PostgreSQL `task_mgmt` schema（仅维护 `producer_*` 表，由 `task-service` 迁移），内部 `/internal/task-tracking/*` 无需对外暴露；详见同级 `task-service/README.md` 与 `task-service/docs/postgresql.md`。

## 验证与项目结构

```bash
uv run pytest -q
# macOS Homebrew Cairo 无法自动定位时：
# DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib uv run pytest -q
uv run ruff check app tests examples main.py
```

```text
file-converter/
├── main.py / compose.yaml / Dockerfile  # ASGI 入口、完整引擎镜像与 Compose 配置
├── app/
│   ├── main.py / config.py / requests.py # FastAPI 路由、任务队列、配置与 Pydantic 校验
│   ├── mcp_server.py                     # /mcp/ 14 个工具适配器与 Bearer 鉴权中间件
│   ├── converters.py / rich_documents.py # 通用格式探测、文档/Office 转换与引擎管理
│   ├── pdf_images.py / tabular.py        # PDF↔图片/多图合 PDF、原生表格转换
│   ├── image_processing.py / video_processing.py / animated_media.py # 图片、视频与动图处理
│   ├── archives.py / ebooks.py / subtitles.py / other_worker.py      # 压缩包、EPUB 与字幕
│   ├── file_service_client.py / url_files.py # File Service 客户端与安全 URL 导入
│   └── tracking.py / service_identity.py # 可选 Task Service 上报与内部委派身份
└── examples/mcp_client.py               # 官方 MCP Python SDK 完整调用示例
```
