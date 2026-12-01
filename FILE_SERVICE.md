# 文件服务接入

所有已接收上传、URL 导入副本与转换结果均统一通过 File Service 持久化。成功响应返回稳定 UUID `file_id` 与 `files[]`；`file_url` 为短期签名链接，过期后须凭 `file_id` 重新换取。业务任务 ID 与 `file_id` 各自独立。

## 服务端配置

```dotenv
FILE_SERVICE_BASE_URL=https://game.toolup.cn
FILE_SERVICE_TOKEN=
FILE_SERVICE_STORAGE_NAMESPACE=default
FILE_SERVICE_TIMEOUT_SECONDS=120
```

- **`FILE_SERVICE_BASE_URL`**：仅填写协议与主机根地址，不带 `/api` 或 `/file`。
- **`FILE_SERVICE_TOKEN`**：填写文件服务认可的服务身份凭据（仅在文件服务明确允许匿名访问时留空）。多应用共用同一 Token 将共享权限边界；**严禁向浏览器或前端暴露服务 Token**。
- **`FILE_SERVICE_STORAGE_NAMESPACE`**：文件服务允许的存储标签（并非 bucket 或权限隔离机制），使用默认值时须确保文件服务已配置 `default`。

## 行为与边界

- **强依赖无降级**：未配置或文件服务异常时直接返回错误，不降级为本地下载。
- **URL 导入**：所有 HTTP(S) 链接均须通过大小、超时、重定向及公网地址校验，下载后上传为独立副本并生成新的 `file_id`（源链接本身不作为文件身份）。
- **上传与恢复**：上传不自动重试；若上传已成功但签名链接签发失败，可依据错误响应中携带的 `file_id` 恢复。
- **删除与权限**：清理本机临时工作文件不会删除文件服务中的对象；经业务下载接口读取时每次均重新校验访问权限，已过期或撤销的文件无法绕过。
- 修改配置后须重启或重建对应服务生效。
