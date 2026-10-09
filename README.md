# 万能转换器

FastAPI 后端 + 同级 Vue 3 / TypeScript 前端。文件会被真实解码、重新编码或重新打包，不通过改后缀伪装转换。无云文件存储；源文件和每次转换结果独立保存，下载始终得到新副本。

## 启动

需要 Python 3.11+、uv、Node.js 20.19+ 或 22.12+。

```bash
cd /Users/elias/self-project/file-converter
uv sync --dev
cp .env.example .env
uv run uvicorn main:app --env-file .env --host 127.0.0.1 --port 8000
```

另一个终端启动前端：

```bash
cd /Users/elias/self-project/file-converter-web
npm ci
npm run dev
```

打开 http://127.0.0.1:5173 。开发模式下 Vite `/api` 代理到 8000 端口。Swagger 文档：http://127.0.0.1:8000/docs 。后端可添加 `--reload` 便于开发，但重载会使临时任务失效。

## 支持范围

| 类别 | 输入 | 输出 | 默认单文件限额 |
| --- | --- | --- | --- |
| 图片 | JPG/JPEG、PNG、WebP、GIF、BMP、TIFF、ICO | JPG、PNG、WebP、GIF、BMP、TIFF、单页 PDF | 25 MB / 4000 万像素 |
| 基础文档 | UTF-8 TXT、Markdown、HTML、DOCX | TXT、HTML、DOCX、PDF，按输入过滤 | 50 MB；TXT/MD/HTML 额外限制 10 MB |
| PDF | 未加密、有文字层的 PDF | TXT | 50 MB / 1000 页 |
| Office 增强 | DOC/DOCX/ODT/RTF、XLS/XLSX/ODS、PPT/PPTX/ODP | 同类 Office 格式、PDF；表格另支持 CSV | 50 MB，需 LibreOffice |
| 视频 | MP4、MOV、MKV、AVI、WebM | MP4、MOV、MKV、WebM；有音轨时可提取音频 | 500 MB |
| 音频 | MP3、WAV、FLAC、AAC、M4A、OGG | MP3、WAV、FLAC、AAC、M4A、OGG | 100 MB |
| 压缩包 | ZIP、TAR、TAR.GZ/TGZ、TAR.BZ2、TAR.XZ | ZIP、TAR、TAR.GZ、TAR.BZ2、TAR.XZ | 200 MB |

上传 API 返回的 `targets` 才是当前文件可用的目标。前端不构造任意转换矩阵；缺少引擎或编码器时移除相关目标，排除源格式。

- 图片按实际内容识别。转 JPG/BMP/PDF 使用白底；多帧图片只转换首帧；不保留 EXIF 等原始元数据。
- 内置文档转换提取段落和表格文字，再生成文本、HTML、DOCX、PDF，**不保留图片和复杂排版**。HTML 中的脚本不会执行，输出 HTML 转义全部文本。中文 PDF 使用 ReportLab CID 字体，其他语言需要适配字体。
- PDF 仅提取文字层，无 OCR，不做 PDF → Word 排版重建；加密文件和无文字扫描件不支持。
- LibreOffice 可用时，Office 文件走完整格式转换引擎；复杂字体和排版仍可能变化。表格转 CSV 仅保留当前工作表。分别限定文档、表格、演示文稿的目标。
- FFmpeg 真正重新编码；视频只保留首个视频轨和可选首个音频轨，视频转音频只保留首个音轨，不保留字幕等附属流。识别实际容器，不信任浏览器 MIME。
- 压缩包流式重新打包，不向任意路径解压。拒绝路径穿越、符号链接、特殊文件和加密条目，展开限制 512 MB / 2000 个条目。不支持 RAR、7Z、独立 GZ（非 TAR.GZ），不会执行包内文件。
- 音视频优先使用系统 FFmpeg，否则使用 `imageio-ffmpeg` 随包提供的二进制。完整 Office 能力需安装 LibreOffice。

## Docker 完整引擎环境

镜像包含 FFmpeg、LibreOffice Writer/Calc/Impress 和 CJK 字体：

```bash
cd /Users/elias/self-project/file-converter
docker compose up --build -d
curl http://127.0.0.1:8000/api/health
```

前端照常启动。容器仅映射本机 8000 端口，数据存于 tmpfs，容器停止即丢失；以非 root 用户运行并限制 CPU、内存和进程数。不要同时启动两个后端占用同一端口。

## 配置与生命周期

见 `.env.example`。分别用 `CONVERTER_IMAGE_LIMIT_MB`、`CONVERTER_DOCUMENT_LIMIT_MB`、`CONVERTER_VIDEO_LIMIT_MB`、`CONVERTER_AUDIO_LIMIT_MB`、`CONVERTER_ARCHIVE_LIMIT_MB` 配置分类上限。总请求限制跟随最大分类上限，并额外预留 1 MB multipart 开销。

- 默认保存到 `./data/sessions/<随机ID>/`。源文件和每次输出目录独立；下载名为 `<原名>_converted.<目标格式>`。
- 默认有效期 60 分钟，上传及每次转换完成或失败后重新计时。每 30 秒清理过期文件；不清理正在转换的源文件。手动删除会移除其源、结果和任务记录。
- 任务状态为 `queued → converting → completed / failed`。默认同时执行 2 个转换，队列及运行任务合计最多 16 个；同一文件不能并行转换，每个文件最多提交 10 个任务。
- 默认最多 50 个源文件、2 GB 临时存储。每个在运行的转换预留 512 MB 结果空间，结果最大 512 MB。压缩包展开限制独立于上传限额。
- FFmpeg / LibreOffice 默认命令超时 300 秒。内置图片、文档、压缩包在线程中运行，受文件、像素、页数、文字量和展开限额约束，没有硬进程超时或中途取消能力。
- 元数据在内存中，**必须单进程运行，不使用 `uvicorn --workers`**。重启后旧任务不可恢复，启动时清除旧临时目录。不提供云持久化、断点续传、跨设备同步。
- 此版本面向本机或受信任内网。随机 ID 是访问凭据，尚未实现鉴权和租户隔离；公网部署需接入鉴权、入口限流和隔离转换工作进程，尤其是 Office 不可信文档。
- 默认 CORS 仅允许本机前端；部署时配置 `CONVERTER_CORS_ORIGINS` 和前端 `VITE_API_BASE_URL`。网关还需允许对应的上传大小和超时。

## API

| 接口 | 行为 |
| --- | --- |
| `GET /api/health` | 健康与引擎可用状态 |
| `GET /api/capabilities` | 输入格式、分类限额和当前引擎状态 |
| `POST /api/files` | multipart 字段 `file`，返回文件 ID、类别、目标与转换须知 |
| `POST /api/files/{id}/convert` | JSON `{ "target": "webp" }`，返回 202 与任务 ID |
| `GET /api/jobs/{id}` | 查询状态，完成时返回下载地址、文件名与大小 |
| `GET /api/jobs/{id}/download` | 附件方式下载新副本，禁用缓存和 MIME 嗅探 |
| `DELETE /api/files/{id}` | 删除源及所有结果，转换中返回 409 |

上传 → 选择返回的目标 → 提交任务 → 轮询到终态 → 下载。202 只表示已接受。错误为 JSON `detail`，不暴露内部路径或引擎命令。

## 验证

```bash
cd /Users/elias/self-project/file-converter
uv run pytest -q
uv run ruff check app tests main.py
cd /Users/elias/self-project/file-converter-web
npm run build
```

真实样本测试覆盖图片、文档、音频、视频、压缩包的生成与重新解析、内容保留、源哈希不变、危险路径和链接、大小限制、无效转换、空文件、删除及过期。无 FFmpeg 时音视频测试明确跳过。Office 引擎必须在安装 LibreOffice 的环境中另外联调。

实现参考：[FastAPI 上传](https://fastapi.tiangolo.com/tutorial/request-files/)、[Pillow 格式](https://pillow.readthedocs.io/en/stable/handbook/image-file-formats.html)、[FFmpeg 协议限制](https://ffmpeg.org/ffmpeg-protocols.html)。
