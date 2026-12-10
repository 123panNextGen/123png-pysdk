# 更新日志

本项目的所有重要变更记录在此。

## [0.2.0] - 2026-12-09

### 新增

- 可配置幂等重试（`GET`/`HEAD`/`OPTIONS`/`PUT`/`DELETE` 的 429/5xx；尊重 `Retry-After`）。
- 公开分享流式下载到文件 `download_share_to`（同步/异步）。
- `PeerNode` 缓存节点：X25519 身份、缓存扫描、注册/心跳、分片 AES-256-GCM 服务。
- `Client.p2p_download` / `p2p_download_share` 与异步版本：manifest 校验、多 peer 并发、断点续传、服务器 Range 回退。
- P2P 控制 API：`register_peer`、`update_peer`、`list_peers`、`delete_peer`、`get_p2p_manifest`、`get_share_p2p_manifest`。
- `PeerNode(max_cache_bytes=...)` LRU 缓存淘汰，以及 `python -m png123.peer` 常驻节点 CLI。
- 登录会话管理：`list_sessions`、`revoke_session`、`revoke_other_sessions`；`LoginSession` 模型。
- 分享密码保护：`create_share(password=...)`，下载/P2P manifest 通过 `X-Share-Password` 校验；`Share.password_protected`。
- 可选 NAT 映射：`PeerNode(enable_nat=True)` / `--nat` 通过 UPnP IGD 或 NAT-PMP 映射单个 TCP 端口，定期续租并在停止时删除；失败回退手动 endpoint。
- 文件 P2P 下载在票据临近过期/401 时自动刷新 manifest 与票据；分享保持整包回退以避免重复计数。
- 安全：Ed25519 票据验证、X25519+HKDF 解包内容密钥、每片 SHA-256、私网 SSRF 默认拒绝、缓存 0700/0600。
- 可选依赖 `cryptography`（`[p2p]` extra）；`P2PError` / `P2PIntegrityError`。

### 修复

- 流式响应（下载/分享）出错时先读取错误 body，正确解析 `APIError.code`/`message`/`request_id`，避免 `ResponseNotRead`。
- 增加 `trust_env` 开关，便于代理环境下使用本地服务。

## [0.1.0] - 2026-12-09

### 新增

- 初始同步 `png123.Client` 与异步 `png123.AsyncClient`。
- 类型化模型：文件、分页、分享、账户、API Key、管理员用户、分片上传会话。
- 支持 Bearer token 与 `X-API-Key`；登录/注册后自动保存 token。
- 流式上传/下载、Range 与条件下载。
- 可恢复分片上传，支持进度回调与 `upload_id` 恢复。
- 结构化 `APIError` / `NotModifiedError`。
- 测试、Ruff/ty 配置、uv 锁文件与 GitHub Actions CI。
