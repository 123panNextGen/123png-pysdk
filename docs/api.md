# API 参考

所有方法同时存在于 `png123.Client`（同步）与 `png123.AsyncClient`（异步）。
异步方法需要 `await`；返回异步迭代器的方法已单独标注。

## 系统

| SDK 方法 | HTTP 接口 | 说明 |
| --- | --- | --- |
| `health()` | `GET /healthz` | 返回 `Health` |
| `ready()` | `GET /readyz` | 503 时返回 `False` |
| `metrics()` | `GET /metrics` | Prometheus 文本 |
| `whoami()` | `GET /api/v1/whoami` | 返回 `Whoami` |

## 账户

| SDK 方法 | HTTP 接口 |
| --- | --- |
| `register(username, password, email=None)` | `POST /api/v1/auth/register` |
| `login(login, password)` | `POST /api/v1/auth/login` |
| `logout()` | `POST /api/v1/auth/logout` |
| `get_me()` | `GET /api/v1/me` |
| `list_api_keys()` | `GET /api/v1/me/api-keys` |
| `create_api_key(name, scopes=None, expires_in_seconds=None)` | `POST /api/v1/me/api-keys` |
| `rotate_api_key(key_id, expires_in_seconds=None)` | `POST /api/v1/me/api-keys/{id}/rotate` |
| `revoke_api_key(key_id)` | `DELETE /api/v1/me/api-keys/{id}` |
| `list_users(limit=100)` | `GET /api/v1/admin/users` |
| `update_user(user_id, status=None, is_admin=None)` | `PATCH /api/v1/admin/users/{id}` |
| `list_sessions(limit=100)` | `GET /api/v1/me/sessions` |
| `revoke_session(session_id)` | `DELETE /api/v1/me/sessions/{id}` |
| `revoke_other_sessions()` | `DELETE /api/v1/me/sessions` |

`register`/`login` 默认会更新 `client.token`。轮换 Key 时省略
`expires_in_seconds` 表示沿用旧 Key 的到期策略；显式 `0` 表示永不过期。

## 文件

| SDK 方法 | HTTP 接口 |
| --- | --- |
| `upload_file(name, source, content_type=None, file_id=None)` | `POST /api/v1/files` |
| `get_file(file_id)` | `GET /api/v1/files/{id}` |
| `list_files(state="active", limit=100, cursor=None)` | `GET /api/v1/files` |
| `iter_files(state="active", limit=100)` | 自动跟随 `next_cursor` |
| `delete_file(file_id, purge=False)` | `DELETE /api/v1/files/{id}` |
| `restore_file(file_id)` | `POST /api/v1/files/{id}/restore` |
| `batch_delete(ids, purge=False)` | `POST /api/v1/files/batch-delete` |
| `batch_restore(ids)` | `POST /api/v1/files/batch-restore` |
| `instant_upload(hash, name, content_type=None, size=None, file_id=None)` | `POST /api/v1/files/instant` |
| `probe_blob(hash)` | `GET /api/v1/blobs/{hash}` |
| `has_blob(hash)` | `HEAD /api/v1/blobs/{hash}` |
| `open_file(file_id, ...)` | `GET /api/v1/files/{id}/content` |
| `download_file(file_id, ...)` | 基于 `open_file` 的缓冲下载 |
| `download_file_to(file_id, destination, ...)` | 流式写入本地文件 |
| `head_file(file_id, ...)` | `HEAD /api/v1/files/{id}/content` |

密码保护的分享必须通过 `X-Share-Password` 请求头传密码；SDK 的 `password` 参数负责设置该头，不会把密码放进 URL。`Share.password_protected` 表示是否启用密码。

`upload_file` 的 `source` 支持 `bytes`、路径或可读二进制文件对象。下载支持
`byte_range`、`if_none_match`、`if_range`；`download_file` 在 304 时返回
`None`，`open_file` 抛出 `NotModifiedError`。

## 分享

| SDK 方法 | HTTP 接口 |
| --- | --- |
| `create_share(file_id, expires_in_seconds=None, max_downloads=0, password=None)` | `POST /api/v1/files/{id}/shares` |
| `list_shares(file_id=None, limit=100)` | `GET /api/v1/shares` |
| `revoke_share(share_id)` | `DELETE /api/v1/shares/{id}` |
| `open_share(token, ..., password=None)` | `GET /api/v1/shares/{token}/content`（公开） |
| `download_share(token, ..., password=None)` | 缓冲式公开下载 |
| `download_share_to(token, destination, ..., password=None)` | 流式写入本地文件 |
| `head_share(token, ..., password=None)` | `HEAD /api/v1/shares/{token}/content`（公开） |
| `get_share_p2p_manifest(token, password=None)` | `GET /api/v1/shares/{token}/p2p`（公开） |
| `p2p_download_share(token, destination, ..., password=None)` | 分享 P2P 下载 |

## P2P

需要服务端 `P2P_ENABLED=true`；P2P 额外依赖 `cryptography`（`pip install "123png-pysdk[p2p]"`）。

| SDK 方法 | HTTP 接口 / 说明 |
| --- | --- |
| `register_peer(name, endpoint, public_key, cached_hashes)` | `POST /api/v1/p2p/peers` |
| `update_peer(peer_id, name, endpoint, public_key, cached_hashes)` | `PUT /api/v1/p2p/peers/{id}` |
| `list_peers(limit=100)` | `GET /api/v1/p2p/peers` |
| `delete_peer(peer_id)` | `DELETE /api/v1/p2p/peers/{id}` |
| `get_p2p_manifest(file_id)` | `GET /api/v1/files/{id}/p2p` |
| `get_share_p2p_manifest(token, password=None)` | `GET /api/v1/shares/{token}/p2p` |
| `p2p_download(file_id, destination, ...)` | 直连 peer + 服务器回退 |
| `p2p_download_share(token, destination, ..., password=None)` | 分享 P2P + 服务器回退 |

`PeerNode(cache_dir=..., max_cache_bytes=...)` 会在超限时按 mtime 淘汰最久未使用的缓存（至少保留当前写入文件）。`PeerNode(enable_nat=True)` 会尝试 UPnP/NAT-PMP 自动映射 TCP 端口；需要非回环 `listen_host`，失败时启动报错，建议同时配置 `public_endpoint` 或端口映射。`python -m png123.peer` 提供常驻节点 CLI。

文件下载会在票据过期（peer 401）时自动刷新 manifest 和票据；分享下载不做票据刷新，失败时整包回退以保持下载计数语义。`P2PTicketError` 表示 peer 拒绝了票据。

`p2p_download` 返回 `P2PDownloadResult`（`bytes_from_peers`、
`bytes_from_server`、`chunks_from_*`、`peers_used`、`resumed_chunks`）。
默认 `allow_private_peers=False`，会拒绝回环/私网/链路本地/保留地址；
本地/局域网测试需显式设为 `True`。`PeerNode` 位于 `png123.p2p`，不在
包顶层导入，以避免未安装 `cryptography` 时影响普通客户端。

## 分片上传

| SDK 方法 | HTTP 接口 |
| --- | --- |
| `create_upload(name, size, content_type=None, expected_hash=None, part_size=None)` | `POST /api/v1/uploads` |
| `list_uploads(limit=100)` | `GET /api/v1/uploads` |
| `get_upload(upload_id)` | `GET /api/v1/uploads/{id}` |
| `upload_part(upload_id, part_number, data)` | `PUT /api/v1/uploads/{id}/parts/{part}` |
| `complete_upload(upload_id, expected_hash=None)` | `POST /api/v1/uploads/{id}/complete` |
| `abort_upload(upload_id)` | `DELETE /api/v1/uploads/{id}` |
| `upload_multipart(name, source, ..., upload_id=None, progress=None)` | 高层可恢复流程 |

`parts_total = ceil(size / part_size)`。除最后一片外，每片必须恰好为
`part_size` 字节。重复上传同一片会替换旧片。`upload_multipart` 会跳过会话中
已存在的分片，并支持 `progress(uploaded_bytes, total_bytes)` 回调。

## 数据模型

`File`、`Page[T]`、`UploadSession`、`UploadPart`、`Share`、
`ShareCreateResult`、`User`、`Session`、`AuthResult`、`APIKey`、
`APIKeyCreateResult`、`Whoami`、`Health`、`LoginSession`、`BlobProbe`、
`BatchDeleteResult`、`BatchRestoreResult`、`ContentInfo`、`P2PManifest`、
`P2PPeer`、`P2PPeerRegistration`、`P2PPeerRoute`、`P2PDownloadResult`。
