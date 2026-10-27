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
| 图片 | JPG/JPEG、PNG、WebP、GIF、BMP、TIFF、ICO、HEIC/HEIF、AVIF | JPG、PNG、WebP、GIF、BMP、TIFF、AVIF、多尺寸 ICO、PDF；GIF 可转 MP4 | 25 MB / 4000 万像素 |
| SVG | SVG 矢量图片 | PNG、矢量 PDF | 10 MB / 渲染最多 4000 万像素 |
| 基础文档 | UTF-8 TXT、Markdown、HTML、DOCX | TXT、Markdown、HTML、DOCX、PDF，按输入过滤 | 50 MB；TXT/MD/HTML 额外限制 10 MB |
| PDF | 未加密 PDF（含扫描件） | PNG/JPG/WebP；有文字层时可转 TXT | 50 MB / 1000 页；图片单次最多 100 页 |
| 数据表格 | UTF-8 CSV/TSV、表格 JSON、XLSX | CSV/TSV/JSON/XLSX；XLSX 可拆为独立 XLSX | 50 MB；CSV/TSV/JSON 限制 10 MB，不需 LibreOffice |
| Office 增强 | DOC/DOCX/ODT/RTF、XLS/XLSX/ODS、PPT/PPTX/ODP | 同类 Office 格式、PDF；表格另支持 CSV | 50 MB，需 LibreOffice |
| 视频 | MP4、MOV、MKV、AVI、WebM | MP4、MOV、MKV、WebM、GIF/动态 WebP 片段；有音轨时可提取音频 | 500 MB |
| 音频 | MP3、WAV、FLAC、AAC、M4A、OGG | MP3、WAV、FLAC、AAC、M4A、OGG | 100 MB |
| 压缩包 | ZIP、7Z、RAR、TAR、TAR.GZ/TGZ、TAR.BZ2、TAR.XZ | ZIP ↔ 7Z；RAR → ZIP/7Z；原有 ZIP/TAR 互转 | 200 MB |
| 电子书（其他文件） | EPUB 2/3；Markdown/HTML/DOCX | EPUB ↔ Markdown/HTML/DOCX；EPUB → PDF | EPUB 50 MB / 500 个文本章节 |
| 字幕（其他文件） | UTF-8 SRT、VTT、ASS | SRT ↔ VTT；ASS → SRT/VTT | 10 MB / 100000 条 |
| 单文件压缩 | 任意文件；独立 GZ/BZ2/XZ 压缩流 | GZ/BZ2/XZ 压缩；解压恢复原文件字节 | 未识别文件 200 MB；已识别文件沿用所属类别限额 |

上传 API 返回的 `targets` 才是当前文件可用的目标。前端不构造任意转换矩阵；缺少引擎或编码器时移除相关目标，通常排除源格式；XLSX 支持同格式拆表导出。

- 图片按实际内容识别。转 JPG/BMP/PDF 使用白底；GIF ↔ WebP 保留动画与帧时长，TIFF 转 PDF 每帧一页，其他图片目标只转换首帧；不保留 EXIF 等原始元数据。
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
- LibreOffice 可用时，Office 格式互转及 Office → PDF 使用完整格式转换引擎；DOCX → Markdown/HTML 使用上述结构转换。复杂字体和排版仍可能变化。XLS/ODS 转 CSV 由 LibreOffice 导出当前工作表；XLSX 使用原生表格转换，可选单表或全部工作表。分别限定文档、表格、演示文稿的目标。
- FFmpeg 真正重新编码；视频只保留首个视频轨和可选首个音频轨，视频转音频只保留首个音轨，不保留字幕等附属流。识别实际容器，不信任浏览器 MIME。
- 压缩包流式重新打包，不向任意路径解压。拒绝路径穿越、符号链接、特殊文件和加密条目，展开限制 512 MB / 2000 个条目。不支持 RAR、7Z、独立 GZ（非 TAR.GZ），不会执行包内文件。
- 音视频优先使用系统 FFmpeg，否则使用 `imageio-ffmpeg` 随包提供的二进制。完整 Office 能力需安装 LibreOffice。

## 表格转换规则

CSV/TSV ↔ XLSX、CSV/TSV ↔ JSON、JSON ↔ XLSX 使用 openpyxl 和标准库，不依赖 LibreOffice。CSV/TSV 读取 UTF-8（可带 BOM），输出 UTF-8 BOM；使用标准引号规则，保留单元格内的换行、引号和分隔符。导入的所有 CSV/TSV 单元格按文本保存，避免前导零、日期和编号被自动改写。

JSON 只接受以下结构，不猜测任意嵌套数据：

```json
[{"编号": "001", "金额": 3}, {"编号": "002", "备注": "中文"}]
```

对象数组按字段首次出现顺序建立列，缺失字段为 null；空数组不接受，空表使用明确的 columns/rows：

```json
{"columns": ["编号", "金额"], "rows": [["001", 3], ["002", null]]}
```

多工作表使用以下格式（每表可含零条数据行）：

```json
{"sheets": [{"name": "销售", "columns": ["编号", "金额"], "rows": [["001", 3]]}, {"name": "成本", "columns": ["项目"], "rows": []}]}
```

- JSON 单元格只接受字符串、数字、布尔值和 null；拒绝嵌套对象/数组、重复字段、NaN/Infinity、不齐整的行。JSON 导出使用 columns/rows；首行作为列名，必须非空且唯一。
- 多表导出 CSV/TSV/JSON 默认 ZIP，每表一个文件；选择单表时直接下载文件。JSON 多表转 XLSX 合入一个工作簿；XLSX → XLSX 将工作表拆为独立工作簿，多表打包 ZIP。
- JSON 输出也可设置 `bundle: "workbook"`，合为一个包含 sheets 的 JSON。可用 `sheets: ["销售", "成本"]` 选择工作表及导出顺序，不传则导出全部。
- `formula_mode` 默认为 `values`，读取 XLSX 中已保存的公式缓存结果；无缓存时任务失败并提示重算保存，或使用 `formulas` 导出公式文本。服务不计算公式；写入 XLSX 的公式文本始终为普通字符串。
- 转换保留单元格数据，不保留样式、图表、合并关系、宏或分页。日期/时间转为 ISO 文本；JSON 大于 15 位的整数写入 XLSX 时转文本以保持精度；CSV/TSV 不保留 JSON 类型，null 输出为空单元格。
- 最多 50 张工作表，每表 100000 行（含列名）、256 列，全部合计 100 万单元格；单元格文本最多 32767 字符。工作表名称遵循 Excel 命名规则；转换结果及 ZIP 内文件合计最多 512 MB。

请求示例：`POST /api/files/{id}/convert`，内容为 `{"target":"csv","sheets":["销售"],"formula_mode":"values"}`。上传响应的 `sheets` 提供可选工作表名称；多表 ZIP 任务的 `result_count` 为导出文件数，下载文件名使用实际扩展名。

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

服务同时支持 **MCP Streamable HTTP**，连接地址为 `http://127.0.0.1:8000/mcp/`，可作为 agent 的工具服务使用。14 个工具覆盖上传、转换、图片/视频处理、打包、合成 PDF、任务查询/等待、结果获取和删除；与网页共用现有任务流程。启动方式不变，更新依赖后重启服务即可。详见 [MCP 接入说明及 Python Agent 示例](MCP.md)。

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


## 动画、视频片段与多帧 TIFF

- GIF ↔ 动态 WebP 使用全部帧，保留帧时长、透明度与循环语义。WebP 半透明转 GIF 时受 GIF 单色透明限制；GIF 帧时长以 10 ms 为单位。缺失或为零的帧时长规范为至少 10 ms（缺失默认 100 ms）。
- GIF → MP4 播放一轮，不重复源文件循环设置；输出 H.264、无音轨，奇数尺寸补到偶数，MP4 不支持透明度。
- 视频 → GIF/WebP 默认截取前 5 秒、12 FPS、最大宽度 480，保持比例且不放大。输出循环播放、不含音频。可在前端选择目标后设置片段参数；片段超出视频尾部时输出实际可用帧，起始位置没有帧时任务失败。
- 多帧 TIFF → PDF 按帧顺序每帧一页，各页保留自身尺寸与方向，透明区域填白。页面尺寸沿用普通图片转 PDF 的规则（1 像素 = 1 PDF 点）。多图合成接口仍每个文件取首帧。
- GIF/WebP/TIFF 输入限制 1000 帧、累计 1 亿像素；转换在独立进程中执行并沿用超时与 512 MB 输出限制。FFmpeg 输出目标按实际编码器能力提供。

视频片段请求仍使用 `POST /api/files/{id}/convert`：

```json
{ "target": "webp", "start": 2.5, "duration": 4, "fps": 12, "width": 480 }
```

`start` 为起始秒数（0–86400），`duration` 为时长秒数（0.1–30），`fps` 为整数帧率（1–30），`width` 为整数最大宽度（16–1280）。这些参数仅接受视频转 GIF/WebP；其他转换传入时返回 422。GIF 转 WebP/MP4、WebP 转 GIF、TIFF 转 PDF 只需传 `target`。上传返回 `frame_count`，TIFF 同时返回 `page_count`；能力接口新增 `animated_media` 默认值及限制。

实现参考：[Pillow 多帧格式说明](https://pillow.readthedocs.io/en/stable/handbook/image-file-formats.html)、[FFmpeg 滤镜文档](https://ffmpeg.org/ffmpeg-filters.html)。


## 7Z、RAR 与独立压缩流

- ZIP ↔ 7Z、RAR → ZIP/7Z 保留文件内容、目录结构、中文文件名与空目录。RAR 输出为可选引擎，见下文；不支持加密、分卷、符号链接、硬链接或特殊文件。
- 7Z 使用 `py7zr`；RAR 使用 `rarfile` 和系统解码器（推荐 `unar`/`unrar`，或支持 RAR 的 `7z`/`7zz`）。Docker 安装 `unar`；macOS 可执行 `brew install unar`。缺少解码器时隐藏 RAR 输入能力并给出明确错误。
- 任意文件可压缩为独立 GZ/BZ2/XZ，压缩整个原文件，下载名为 `原文件名.gz` 等；不添加 TAR 层。前端选择「压缩包」分类时文件选择器允许任意文件。已识别文件也提供单文件压缩目标；无专用转换器的文件仅提供三个压缩目标。
- 独立 GZ/BZ2/XZ 上传后选择「原文件（解压）」，恢复完整字节，下载名移除最后一个压缩后缀。文件名与实际内容不符时使用 `_decompressed.bin`，不信任流内部的原始文件名。支持空文件压缩流。
- 仍将真正的 TAR.GZ/TAR.BZ2/TAR.XZ 识别为目录打包格式，沿用原有互转。独立流仅解压，不自动打开或转换里面的文件。
- 展开最多 512 MB / 2000 条；新增 7Z/RAR 及独立流的识别和转换在带超时的独立进程中执行。7Z/RAR 重打包使用生成的临时路径，检查目录冲突，并预留最多 1 GB 工作空间；完成或失败后清理中间文件。

继续使用 `POST /api/files/{id}/convert`：

```json
{ "target": "7z" }
```

单文件压缩的目标为 `gz` / `bz2` / `xz`；独立流解压的目标为 `original`。这些操作只接受 `target`，额外转换参数返回 422。`/api/capabilities` 新增 `archive_options`，返回独立压缩目标、解压目标、RAR 引擎状态和展开限制。

实现参考：[py7zr API](https://py7zr.readthedocs.io/en/latest/api.html)、[rarfile API](https://rarfile.readthedocs.io/api.html)。


## EPUB 与字幕（其他文件）

前端新增「其他文件」标签，提供 EPUB/SRT/VTT/ASS 上传入口。EPUB 展示章节数和封面状态；字幕转换前直接显示样式损失提示。Markdown/HTML/DOCX 保持在「文档」标签，上传后可选择 EPUB 目标。

- EPUB 2/3 按 OPF spine 阅读顺序导出，识别 EPUB 3 nav 或 EPUB 2 NCX 目录、cover-image 或旧版 cover 元数据。内嵌位图转 data URI，在单个 Markdown/HTML/DOCX 中保留封面与图片；内部章节链接重写为唯一锚点。导出的 HTML/Markdown/DOCX 含章节标题和可点击目录。
- Markdown/HTML/DOCX → EPUB 按 H1（没有 H1 则按 H2）分章，无标题时生成单章。首章之前的第一张内嵌位图作为封面；生成 EPUB 3 ZIP 包、书脊、导航目录、章节 XHTML 和图片资源。相对或外部图片不会从文件系统或网络读取，文档转 EPUB 时保留图片说明。
- EPUB → PDF 使用 ReportLab 基础排版，不需要 LibreOffice；含位图封面、章节分页、目录页码链接和章节书签。复杂 CSS、固定版式、交互、字体、音视频和高级表格排版不保证保留。带 encryption.xml 的 DRM/字体混淆 EPUB 明确拒绝。
- EPUB 最多 500 个文本章节，单个 XML/XHTML 最多 10 MB，展开大小沿用 512 MB / 2000 条限制；位图限制沿用文档内嵌图片的 100 张 / 单张 10 MB / 合计 25 MB / 1 亿像素限制。电子书和字幕的识别、转换运行在带超时的独立进程中。
- 字幕保留整数毫秒起止时间、原始顺序、重叠区间和多行文本。ASS 的厘秒精度转换为毫秒；ASS 文本中的逗号保留，\N/\n 转为换行，\h 转为空格。输出重编号和 UTF-8 文本。
- 字幕输出为纯文本：剥离 SRT/VTT 文字样式及 ASS override 标记；丢弃定位、特效、VTT cue settings、说话人标签、STYLE/REGION/NOTE 和 ASS Comment/绘图事件。时间格式无效、结束不晚于开始、无文本条目或非 UTF-8 输入明确拒绝。

沿用 `POST /api/files/{id}/convert`，仅需传 `target`，例如 `{ "target": "epub" }`、`{ "target": "pdf" }` 或 `{ "target": "vtt" }`。不接受片段、页码等额外参数。上传结果新增 `chapter_count`、`has_cover`、`cue_count`，能力接口新增 `other_files`。

格式参考：[W3C EPUB 3.3](https://www.w3.org/TR/epub-33/)、[W3C WebVTT](https://www.w3.org/TR/webvtt1/)。

完成记录包含原文件名称和实际识别格式，支持「用原文件转换」并保留已有结果。任务接口返回 `source_files`、`created_at`、`started_at`、`finished_at` 与 `duration_seconds`；耗时从实际开始转换计起，不包含排队等待。前端以浏览器本地时区展示完成时间，旧后端未提供时间字段时不展示时间。升级后需重启后端；当前内存任务不会跨重启保留。


## 可选 RAR 输出引擎

ZIP / 7Z → RAR 使用部署方自行提供的官方 `rar` 命令行工具（RAR 5 或更新版本）。默认镜像不打包或下载官方工具及授权文件。未安装、路径不可执行、版本不符或探测失败时，前端不显示 RAR 目标，API 也拒绝该目标；已有 RAR → ZIP/7Z 的解码能力保持独立。

1. 在部署环境安装适配操作系统和 CPU 架构的官方 RAR 工具，并确认其授权适用于实际使用场景。
2. 设置 `CONVERTER_RAR=/absolute/path/to/rar`，或将工具放在服务进程的 PATH 中。显式配置无效时不会回退到其他程序。
3. 重启 API。`GET /api/health` 和 `/api/capabilities` 的 `engines.rar_output` 应为 `true`；`archive_options.rar_output_sources` 返回 `["zip", "7z"]`。已上传文件请重新上传以更新其可用目标。
4. 上传 ZIP/7Z，在现有格式下拉框选择 RAR，沿用 `{ "target": "rar" }` 的转换请求。

任务使用普通压缩等级 `-m3`、32 MB 字典 `-md32m`、2 线程 `-mt2`、非实心压缩 `-s-`，忽略个人配置与 `RARINISWITCHES`。源条目先经过大小、路径、链接和目录冲突校验，再移入独立的受控目录；成员名不会作为命令行参数或列表文件解释。转换后检查文件清单并调用 `rar t` 校验 CRC。沿用 512 MB 输出、超时、队列限制，并为解包与输出预留 1 GB 工作空间；POSIX 部署的任务超时或退出时清理整个子进程组，包括官方 RAR 进程。空 ZIP/7Z 没有任何条目时拒绝 RAR 输出；含空目录的压缩包支持转换。高级选项、密码、分卷和自解压文件不对网页用户开放。

Docker 可按需使用 [compose.rar.example.yaml](compose.rar.example.yaml) 覆盖文件：

```bash
# .env 中设置 CONVERTER_RAR_BUNDLE 为主机上官方 Linux RAR 包目录的绝对路径。
# 目录中包含 rar 可执行文件和由部署方管理的授权文件；确保 converter 用户可读取/执行。
docker compose --env-file .env -f compose.yaml -f compose.rar.example.yaml up -d --build
```

这会将整个目录只读挂载到 `/opt/rar`，而不将工具或密钥复制进镜像/仓库。请使用与容器匹配的 Linux 二进制，不能挂载 macOS 版本代替。公开网页服务的客户端授权和镜像分发范围须向供应商确认；试用许可不能作为长期部署授权。[官方下载](https://www.rarlab.com/download.htm)、[官方许可](https://www.rarlab.com/license.htm)。

## 独立压缩工作区

前端「压缩」标签包含「文件打包压缩」及「压缩包转换 / 解压」，普通格式转换菜单不再显示 GZ/BZ2/XZ。压缩上传保留原始字节，不解码文件内容，支持任意文件及空文件。

- 多文件合成一个包：ZIP、7Z、TAR、TAR.GZ、TAR.BZ2、TAR.XZ。
- 单文件压缩流：GZ、BZ2、XZ；多选时每个文件分别压缩，不合并为一个包。
- 一次最多 10 个文件，默认每个文件 200 MB、合计 512 MB；同名文件自动添加编号，所有原始内容保持不变。子目录上传不在本版本范围内。
- `POST /api/files?purpose=compress`：multipart 原样上传，适用压缩类别大小限额。
- `POST /api/archives/pack`：JSON `{"file_ids":["id1","id2"],"target":"zip"}`，返回 202；使用现有任务状态和下载接口。文件名为 `files_compressed.<格式>`，来源列表、完成时间和耗时沿用任务字段。
- 打包期间锁定全部输入，禁止重复提交或删除；完成或失败后释放。删除结果仅删除结果；删除源文件同时删除依赖它的打包结果。
- 更新功能需重启后端；原进程中的临时任务不跨重启保存。

### 先上传，再选操作

上传框不再按当前标签过滤文件，所有待处理文件和完成记录在各功能间共享。上传使用 `POST /api/files?purpose=auto`，一次识别后可直接切换格式转换、原样打包、压缩包转换/解压，不需要重新上传；界面仅显示当前操作可用的目标，保留已选格式，并提示不适用文件可使用的其他操作。运行中的任务和已完成结果不受切换影响。

自动上传识别失败、空文件或超过对应类别转换限额的文件，在满足压缩限额时仍保留为原样压缩输入，返回 `inspection_error` 说明原因，不提供伪造的格式转换目标。原 `purpose=convert` 的严格识别及 `purpose=compress` 原样上传接口保持兼容。切换到打包时会再次检查压缩的单文件和总大小限制。

## 基础图片处理

上传单帧位图后，点击「编辑图片」：支持拖动裁剪框或填写裁剪坐标、自由/1:1/4:3/16:9/9:16 比例、顺时针 90°/180°/270° 旋转、水平/垂直翻转、保持比例缩放或拉伸、图片质量压缩。支持同格式输出，生成独立的 `_processed` 文件，原文件保持不变。完成记录展示实际大小变化；结果可能比源文件更大。

- 第一版支持单帧 JPG/PNG/WebP/BMP/TIFF/ICO/HEIC/HEIF/AVIF/GIF 等可解码位图；多帧图片与 SVG 不显示处理入口。输出 JPG/PNG/WebP/AVIF，按当前 Pillow 编码能力提供。
- 先根据 EXIF 校正方向，裁剪坐标以校正后的原图像素为准。随后执行裁剪 → 顺时针旋转 → 水平/垂直翻转 → 缩放 → 编码。界面预览采用最大 1200 像素缩略图，最终处理使用原图；预览展示构图，不模拟压缩画质。
- 保持比例时，宽高为目标上限，任意一项可留空；全部留空保留尺寸。默认不放大，拉伸模式必须填写宽高，放大需显式允许。宽高参数为 1–20000，输出不超过 4000 万像素。
- JPG/WebP/AVIF 质量 1–100，默认 85。PNG 使用无损编码优化，不接受有损质量语义；缩小尺寸或换格式可进一步减小体积。JPG 透明区域填白，其他输出保留透明度；输出不携带原始 EXIF 等元数据。
- 图片处理和预览在独立子进程执行，沿用任务并发、文件锁、超时和 512 MB 输出限制。预览为 PNG，无缓存；文件过期或删除后不可预览。

`POST /api/files/{id}/image-process` 返回 202，使用现有任务轮询、下载和结果删除接口。上传响应新增 `image_edit`（可处理图片的原始宽高和可用输出格式，不适用时为 null）。`GET /api/files/{id}/image-preview` 返回校正方向后的 PNG 缩略图。

```json
{
  "target": "webp",
  "quality": 85,
  "crop": {"x": 20, "y": 10, "width": 600, "height": 400},
  "rotate": 90,
  "flip_horizontal": false,
  "flip_vertical": false,
  "width": 300,
  "resize_mode": "contain",
  "allow_upscale": false
}
```

## 基础视频处理

上传视频后，按「格式下拉框 → 转换 → 编辑视频」选择操作。编辑面板包含原视频播放器，支持压缩、调整分辨率、静音、截取片段、提取音频；可把当前播放位置填为截取开始/结束时间。不支持浏览器预览的容器或编码仍可提交处理。

- **压缩与调整画面**：重新编码为 MP4/MOV/MKV（H.264）或 WebM（VP9），目标跟随 FFmpeg 编码器能力。提供画质优先、均衡、体积优先三档，默认均衡与 720p；视频保留首个真正的视频轨和可选首个音轨，排除封面图、字幕、章节及其他附属流。
- **分辨率**：保持原始分辨率或选择 1080p/720p/480p，最长边分别最多 1920/1280/854 像素，保持显示比例、不放大，输出使用偶数尺寸和方形像素。竖屏同样按最长边限制。原始视频重新编码限制 8192 单边 / 33177600 像素；异常超大显示比例要求选择较低输出分辨率。
- **快速静音或截取**：复制原始编码并保留原容器，避免重新编码。至少选择静音或截取片段；不提供压缩档位或调整尺寸。静音只移除声音；视频截取受关键帧限制，实际边界可能有偏差。需要准确截取时选择重新编码的处理方式。
- **提取音频**：支持当前可用的 MP3/M4A/WAV/FLAC/OGG，只有首个音轨。AAC/MP3/FLAC/Opus/Vorbis/常见 PCM 音轨可选择原始提取，分别输出 M4A/MP3/FLAC/OGG/WAV，避免二次编码；原始提取的截取边界按音频包对齐。无音轨时不提供音频提取入口。
- **截取时间**：开始/结束使用原视频的秒数，0–86400，可使用小数。结束留空表示到结尾；已知时长时拒绝超范围或倒置区间。重新编码会按视频帧/音频采样边界截取；上传时的时长来自 FFmpeg 探测，显示精度可能因容器而异。
- 原文件保持不变，生成独立的 `_processed` 视频或 `_audio` 音频。完成记录显示操作类型、文件大小和视频大小变化；有损重编码和改变分辨率可能降低画质，输出不保证更小。转 WAV 可能显著增大体积，转 FLAC 不会恢复已有的有损细节。
- 使用现有队列、并发、300 秒默认超时和 512 MB 输出限制；超时清理整个视频工作进程组。默认限制解码/编码为 2 线程、滤镜为 1 线程，无新增模型、云服务或持久化依赖。复杂剪辑、转场、视频裁剪/旋转及 AI 增强暂不开放。

上传响应新增 `video_edit`，返回时长、原始尺寸、是否有音轨及各类输出能力；非视频为 null。`POST /api/files/{id}/video-process` 返回 202，使用现有任务轮询、下载、删除接口。任务类型为 `video_process` 或 `audio_extract`；`GET /api/capabilities` 返回 `video_processing` 的档位、分辨率及默认值。

压缩、静音并精确截取：

```json
{"mode":"video","target":"mp4","encoding":"encode","preset":"balanced","resolution":"720p","mute":true,"start":2.5,"end":12}
```

快速静音（保留原 MP4 容器，不传压缩档位）：

```json
{"mode":"video","target":"mp4","encoding":"copy","resolution":"original","mute":true}
```

原始音频提取（输出扩展名由音轨决定）：

```json
{"mode":"audio","target":"original","encoding":"copy"}
```


URL 文件导入可使用 MCP `import_file_from_url` 或 REST `POST /api/files/import-url`。
处理结果新增统一 `files[]` 元数据，可将 `file_url` 直接交给其他处理服务。
内网源站允许列表、有效期与完整调用示例见 [MCP 接入说明](MCP.md#url-文件输入与输出)。


## File Service integration

所有文件持久化与下载均经过 file-service，配置见 [文件服务接入](FILE_SERVICE.md)。

## 跨工具任务管理

可选接入同级 `task-service`。设置 `TASK_SERVICE_BASE_URL`、本服务专用 `TASK_SERVICE_TOKEN` 和`TASK_SERVICE_DATABASE_URL`，或使用任务服务生成的 `.env.task-service`；进程环境优先。未配置时保持独立运行。

Docker Compose 从项目 `.env`（或启动 Compose 的环境）读取 `TASK_SERVICE_*` 并注入容器；生成的 `.env.task-service` 不会自动挂载，应将所需值合并到项目 `.env`。数据库和任务服务地址必须从容器可达，不能直接填写容器自身的 `127.0.0.1`。修改配置后重新创建容器。

业务任务在共用执行边界登记，因此网页和 MCP 不会分别重复登记。状态与待发送快照保存在 PostgreSQL，后台报送并支持中央轮询校准。内部 `/internal/task-tracking/*` 使用本服务专用凭据，供任务服务读取，不需要开放到公共代理。

接入方式、凭据生成、owner 边界和恢复语义见同级 `task-service/README.md`。开启接入后创建的新任务会统一登记。

任务跟踪存储统一使用 PostgreSQL 的 task_mgmt schema；启动前由 task-service 执行 Alembic 迁移。工具只维护 producer_* 表，中央任务状态仍通过 HTTP 上报；多实例使用领取锁和实例租约。表结构、配置和启动步骤见同级 task-service/docs/postgresql.md。
