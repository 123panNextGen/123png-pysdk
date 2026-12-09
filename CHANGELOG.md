# 更新日志

本项目的所有重要变更记录在此。

## [0.1.0] - 2026-12-09

### 新增

- 初始同步 `png123.Client` 与异步 `png123.AsyncClient`。
- 类型化模型：文件、分页、分享、账户、API Key、管理员用户、分片上传会话。
- 支持 Bearer token 与 `X-API-Key`；登录/注册后自动保存 token。
- 流式上传/下载、Range 与条件下载。
- 可恢复分片上传，支持进度回调与 `upload_id` 恢复。
- 结构化 `APIError` / `NotModifiedError`。
- 测试、Ruff/ty 配置、uv 锁文件与 GitHub Actions CI。
