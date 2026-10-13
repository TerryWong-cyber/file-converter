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
| 图片 | JPG/JPEG、PNG、WebP、GIF、BMP、TIFF、ICO、HEIC/HEIF、AVIF | JPG、PNG、WebP、GIF、BMP、TIFF、AVIF、多尺寸 ICO、单页 PDF | 25 MB / 4000 万像素 |
| SVG | SVG 矢量图片 | PNG、矢量 PDF | 10 MB / 渲染最多 4000 万像素 |
| 基础文档 | UTF-8 TXT、Markdown、HTML、DOCX | TXT、Markdown、HTML、DOCX、PDF，按输入过滤 | 50 MB；TXT/MD/HTML 额外限制 10 MB |
| PDF | 未加密 PDF（含扫描件） | PNG/JPG/WebP；有文字层时可转 TXT | 50 MB / 1000 页；图片单次最多 100 页 |
| Office 增强 | DOC/DOCX/ODT/RTF、XLS/XLSX/ODS、PPT/PPTX/ODP | 同类 Office 格式、PDF；表格另支持 CSV | 50 MB，需 LibreOffice |
| 视频 | MP4、MOV、MKV、AVI、WebM | MP4、MOV、MKV、WebM；有音轨时可提取音频 | 500 MB |
| 音频 | MP3、WAV、FLAC、AAC、M4A、OGG | MP3、WAV、FLAC、AAC、M4A、OGG | 100 MB |
| 压缩包 | ZIP、TAR、TAR.GZ/TGZ、TAR.BZ2、TAR.XZ | ZIP、TAR、TAR.GZ、TAR.BZ2、TAR.XZ | 200 MB |

上传 API 返回的 `targets` 才是当前文件可用的目标。前端不构造任意转换矩阵；缺少引擎或编码器时移除相关目标，排除源格式。

- 图片按实际内容识别。转 JPG/BMP/PDF 使用白底；多帧图片只转换首帧；不保留 EXIF 等原始元数据。
- HEIC/HEIF 由 pillow-heif 解码，可转 JPG/PNG/WebP 等格式；不提供 HEIC/HEIF 输出。HDR 输入转换为 8 位图片。AVIF 支持读写，实际可用格式跟随 Pillow 构建能力。
- ICO 输出为一个文件，包含 16、24、32、48、64、128、256 像素七个版本。保持原图比例并透明补边；小图会放大，大图会缩小。
- SVG 按 96 DPI 渲染 PNG，PDF 保留矢量路径。仅支持静态内联矢量内容；禁止 XML 实体、外部 CSS、外部/本地/嵌入资源引用，不执行脚本。支持 `viewBox` 定义尺寸。
- SVG 引擎需要系统 Cairo（Docker 已包含 `libcairo2`）。macOS 使用 `brew install cairo`；`.env.example` 已配置 Homebrew 动态库搜索路径，沿用上面的 `--env-file .env` 启动命令即可。该搜索路径变量在 Linux/Docker 中不使用。缺少 Cairo 时能力列表隐藏 SVG，并在上传时提示安装。
- Markdown、HTML、DOCX 之间支持六个方向的结构转换：保留标题层级、嵌套列表、表格、链接、内嵌位图和粗体/斜体等基础文字样式；不保证复杂页面排版、CSS、浮动对象和页眉页脚一致。转换不依赖 LibreOffice。
- DOCX 内嵌位图转为 base64 图片嵌入 HTML/Markdown，输出仍是单文件；HTML/Markdown 中的 base64 位图可写入 DOCX。外链和相对路径图片在 HTML/Markdown 中保留引用，转 DOCX 时保留可点击的图片说明，不自动读取网址或本地路径。仅上传文本文件无法取得相邻的图片文件。
- 合并单元格表格转 DOCX 保留合并关系；转 Markdown 时保留为内联 HTML 表格，普通表格使用 Markdown 表格语法。DOCX 使用原生 Word 列表编号、标题样式和表格。
- HTML 输出清除脚本、事件属性、危险链接、表单及外部样式。内嵌图片最多 100 张、单张 10 MB、合计 25 MB / 1 亿像素；表格最多 100 列、1000 行及 10000 个单元格，DOCX 列表最多 9 层。
- Markdown/HTML → PDF 在 LibreOffice 可用时沿用结构化 DOCX 排版，保留标题、列表、表格、链接与内嵌位图；缺少引擎时使用文字 PDF。TXT 输出和文字 PDF 仅在段落边界换行，行内粗体、链接、代码及源文本软换行不会拆成新段落；显式换行和代码块保留。TXT 和文字 PDF 保留顶部 YAML 元数据的原始行。TXT → HTML 保留并转义原文。中文文本 PDF 使用 ReportLab CID 字体，其他语言需要适配字体。
- PDF 转 TXT 仅提取文字层，无 OCR，不做 PDF → Word 排版重建。扫描件支持转图片；加密 PDF 不支持。
- LibreOffice 可用时，Office 格式互转及 Office → PDF 使用完整格式转换引擎；DOCX → Markdown/HTML 使用上述结构转换。复杂字体和排版仍可能变化。表格转 CSV 仅保留当前工作表。分别限定文档、表格、演示文稿的目标。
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
# macOS Homebrew Cairo 若无法被 Python 自动找到：
# DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib uv run pytest -q
uv run ruff check app tests main.py
cd /Users/elias/self-project/file-converter-web
npm run build
```

真实样本测试覆盖图片、文档、音频、视频、压缩包的生成与重新解析、内容保留、源哈希不变、危险路径和链接、大小限制、无效转换、空文件、删除及过期。无 FFmpeg 时音视频测试明确跳过。Office 引擎必须在安装 LibreOffice 的环境中另外联调。

实现参考：[FastAPI 上传](https://fastapi.tiangolo.com/tutorial/request-files/)、[Pillow 格式](https://pillow.readthedocs.io/en/stable/handbook/image-file-formats.html)、[FFmpeg 协议限制](https://ffmpeg.org/ffmpeg-protocols.html)。

## PDF ↔ 图片增强

- PDF 转 PNG/JPG/WebP：留空导出全部页，或填写 `1,3,5-8`；重复页码去重，按文档页序导出。清晰度 72–300 DPI，默认 150 DPI；JPG/WebP 质量 50–100，默认 90。单页返回图片，多页返回包含 `page_0001.png` 等文件的 ZIP。
- 原始页面旋转、文字、矢量和扫描图像由 PDFium 渲染为真实图片，不依赖 OCR。文字提取仍是独立的 TXT 目标。
- 多图合成 PDF：最多 10 张位图，前端勾选并上移/下移调整顺序，每张图片占一页。原图比例模式按 150 DPI 生成页面尺寸；A4 模式根据图片比例自动横竖向、居中留白、不裁切。尊重 EXIF 方向，透明区域填白，多帧输入只使用首帧。SVG 请先单独转 PNG。
- PDF 图片导出最多 100 页、单页 2500 万像素、总计 1 亿像素；多图合成总计最多 1 亿像素，输出最多 512 MB。超过预算会拒绝，不自动降清晰度或丢页。
- 渲染和合成在独立子进程运行，使用现有并发、临时目录和命令超时配置。任务期间所有合成源图片都锁定；删除合成结果可保留所有上传源。删除任一源文件会使相关合成结果失效。

PDF 导出沿用 `POST /api/files/{id}/convert`，例如：

```json
{"target":"png","pages":"1,3-5","dpi":150,"quality":90}
```

合成使用 `POST /api/images/merge`，`file_ids` 顺序就是 PDF 页序：

```json
{"file_ids":["第二张图片ID","第一张图片ID"],"layout":"a4","dpi":150}
```

均返回 202，通过现有任务状态和下载接口获取结果。任务返回新增 `file_ids`、`kind`、`pages`、`result_count`。`DELETE /api/jobs/{id}` 仅删除该任务与结果，不删除上传源；运行中返回 409。能力接口包含 `pdf_images` 选项和上传 PDF 的 `page_count`。

渲染参考：[PDFium / pypdfium2 API](https://pypdfium2.readthedocs.io/en/stable/python_api.html)。
