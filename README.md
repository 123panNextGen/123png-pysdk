# 123png Python SDK

面向 [123png-server](https://github.com/123panNextGen/123png-server) HTTP API 的类型化同步/异步 Python 客户端。

- 同步 `png123.Client` 与异步 `png123.AsyncClient`
- 支持 API Key 与登录会话；登录/注册后自动保存 token
- 流式上传、Range/流式下载、分享链接、回收站与批量操作
- 可恢复的分片上传，自动跳过已上传分片
- 可选 P2P 直连下载：`PeerNode` 缓存节点、分片校验、AES-GCM 加密、断点续传与服务器回退
- 类型化数据模型与结构化 `APIError`
- 支持 Python 3.11+，使用 `uv` 管理依赖，`ruff` 格式化/检查，`ty` 类型检查，`pytest` 测试

## 安装

```bash
uv add 123png-pysdk

# P2P 支持需要 cryptography 可选依赖
uv add "123png-pysdk[p2p]"
```

在本仓库开发：

```bash
uv sync
uv add --editable .
```

## 快速开始

```python
from png123 import Client

with Client("http://127.0.0.1:8080", token="pnk_...") as client:
    me = client.whoami()
    print(me.username, me.scopes)

    with open("report.pdf", "rb") as fh:
        file = client.upload_file("report.pdf", fh, content_type="application/pdf")
    print(file.id, file.hash)

    with client.open_file(file.id) as chunks:
        with open("copy.pdf", "wb") as out:
            for chunk in chunks:
                out.write(chunk)
```

异步版本：

```python
import asyncio

from png123 import AsyncClient


async def main() -> None:
    async with AsyncClient("http://127.0.0.1:8080", token="pnk_...") as client:
        page = await client.list_files(limit=20)
        for file in page.items:
            data = await client.download_file(file.id, byte_range="bytes=0-1023")
            print(file.name, len(data or b""))


asyncio.run(main())
```

## 认证

```python
# 会话登录：客户端自动保存返回的 ses_ token。
client = Client("http://127.0.0.1:8080")
result = client.login("alice", "password123")
print(result.user.username, result.session.expires_at)

# 默认使用 Authorization: Bearer <API Key>
client = Client(base, token="pnk_...", auth_style="bearer")

# 也可以使用 X-API-Key
client = Client(base, token="pnk_...", auth_style="header")

# 幂等请求自动重试 2 次（GET/HEAD/PUT/DELETE 的 429/5xx）
client = Client(base, token="pnk_...", max_retries=2, retry_backoff=0.25)
```

`auto_auth=True`（默认）时，`login()`/`register()` 会自动更新
`client.token`。调用 `client.set_token(None)` 或 `client.logout()` 可清除。

会话管理：

```python
for session in client.list_sessions():
    print(session.id, session.user_agent, session.current)

client.revoke_session(session_id)
client.revoke_other_sessions()  # 保留当前会话，撤销其他设备
```

## 上传

```python
# 支持 bytes、路径或可读二进制文件对象；非 bytes 会流式分块发送。
file = client.upload_file("hello.txt", b"hello", content_type="text/plain")
file = client.upload_file("photo.jpg", "photo.jpg")

# 幂等重试：相同 file_id + 相同内容会返回已有文件。
file = client.upload_file(
    "hello.txt",
    b"hello",
    file_id="0c8fb930-4492-48da-be02-2cce2e43fa79",
)

# 秒传：为调用者已拥有的内容创建新的文件记录。
probe = client.probe_blob(file.hash)
if probe is not None and probe.exists:
    copy = client.instant_upload(file.hash, "copy.txt", size=probe.size)
```

`upload_file` 通过 `X-File-Name` 传文件名；未指定 `content_type` 时使用
`mimetypes` 猜测，默认 `application/octet-stream`。

## 下载与 Range

```python
data = client.download_file(file.id)  # bytes | None（304 时返回 None）
data = client.download_file(file.id, byte_range="bytes=0-99")
client.download_file_to(file.id, "out.bin", byte_range="bytes=100-199")

with client.open_file(file.id, if_none_match=file.etag) as chunks:
    for chunk in chunks:
        ...

info = client.head_file(file.id)
print(info.content_length, info.etag)
```

`open_file` 在 `304 Not Modified` 时抛出 `NotModifiedError`；
`download_file` 则返回 `None`。公开分享下载使用 `open_share`、
`download_share`、`download_share_to`、`head_share`，不需要凭证。

## P2P 直连下载

P2P 默认关闭，服务端需设置 `P2P_ENABLED=true` 与 `P2P_SIGNING_KEY`。
客户端安装 `[p2p]` 额外依赖后，先启动一个缓存节点，再从其他设备下载：

```python
from png123 import Client
from png123.p2p import PeerNode

base = "http://127.0.0.1:8080"
token = "pnk_..."

# 本机作为 peer：缓存目录含明文文件，请使用 0700 权限/全盘加密。
with PeerNode(
    base,
    token,
    cache_dir="./png123-cache",
    name="laptop",
    listen_host="127.0.0.1",  # 局域网可监听 0.0.0.0 并配置端口映射
    public_endpoint=None,  # 公网可达 URL，例如 https://peer.example:9443
) as peer:
    peer.cache_file("report.pdf")  # 自动计算 SHA-256 并声明缓存

with Client(base, token=token) as client:
    result = client.p2p_download(
        file.id,
        "copy.pdf",
        allow_private_peers=True,  # 本地/局域网测试；公网默认拒绝私网地址
        max_parallel=4,
        fallback=True,  # peer 不可用时按分片回退服务器
    )
    print(result.bytes_from_peers, result.bytes_from_server)
```

公开分享：

```python
result = client.p2p_download_share(
    share.token,
    "shared.pdf",
    allow_private_peers=True,
    password="s3cret-pass",  # 仅密码保护的分享需要
)
```

- 服务器只返回同一用户 peer；公共分享 P2P 需服务端 `P2P_SHARE_ENABLED=true`（默认关闭，避免暴露 peer 地址）。
- 每片都按服务器 manifest 的 SHA-256 校验，最终校验整文件哈希；P2P 数据使用 AES-256-GCM。
- 支持断点续传：临时文件为 `<destination>.p2p-part`，状态为 `<destination>.p2p.json`。
- 文件下载在票据临近过期或 peer 返回 401 时自动重新获取 manifest/票据；分享下载不重复消耗额度，失败时整包回退。
- 可选 NAT 映射：`PeerNode(enable_nat=True)` / `python -m png123.peer --nat` 会尝试 UPnP IGD 或 NAT-PMP，自动映射一个 TCP 端口并定期续租；需显式开启，仅支持路由器实现，失败时回退手动 `public_endpoint`/服务器。
- `PeerNode(max_cache_bytes=10 << 30)` 可启用 LRU 缓存上限；上传分片会刷新最近使用时间。
- 常驻缓存节点可直接运行：

```bash
python -m png123.peer \
  --base-url https://storage.example \
  --token "$PNG123_TOKEN" \
  --cache-dir ./cache \
  --listen 0.0.0.0:9443 \
  --nat \
  --max-cache-bytes 10737418240 \
  --seed report.pdf
```

无法使用 UPnP/NAT-PMP 时改用 `--public-endpoint http://<公网地址>:9443` 并手动配置端口映射。

> `--nat` 会在路由器上开放一个 TCP 端口；仅应在可信网络/设备上开启。peer 数据仍受票据和 AES-GCM 保护，但端口会暴露给互联网。

- 异步客户端：`await client.p2p_download(...)`，内部在线程中执行磁盘与 peer HTTP 操作。

## 分片 / 断点续传

```python
file = client.upload_multipart(
    "backup.tar.zst",
    "backup.tar.zst",
    part_size=16 << 20,
    progress=lambda done, total: print(f"{done}/{total}"),
)

# 恢复中断的会话：只补传缺失分片。
file = client.upload_multipart(
    "backup.tar.zst",
    "backup.tar.zst",
    upload_id=session_id,
)
```

需要更细粒度控制时使用 `create_upload`、`get_upload`、`upload_part`、
`complete_upload`、`abort_upload`。分片数据必须是 bytes；除最后一片外，
每片必须恰好等于会话的 `part_size`。便捷方法要求源可 seek。

## 分页与批量操作

```python
page = client.list_files(state="active", limit=100)
for file in page.items:
    print(file.name)

if page.next_cursor:
    next_page = client.list_files(cursor=page.next_cursor)

for file in client.iter_files(limit=100):  # 自动跟随 next_cursor
    ...

result = client.batch_delete([file.id], purge=False)
print(result.deleted, result.errors)

file = client.restore_file(file.id)
```

## 分享、API Key 与管理员

```python
share = client.create_share(file.id, expires_in_seconds=3600, max_downloads=10)
print(share.token)  # 只返回一次，请安全保存
print(client.download_share(share.token))
client.revoke_share(share.id)

# 可选密码保护；密码只通过 X-Share-Password 请求头传输
protected = client.create_share(file.id, password="s3cret-pass")
print(protected.share.password_protected)
print(client.download_share(protected.token, password="s3cret-pass"))

created = client.create_api_key(
    "ci",
    scopes=["read"],
    expires_in_seconds=30 * 86400,
)
print(created.token)  # 只返回一次

rotated = client.rotate_api_key(
    created.key.id,
    expires_in_seconds=30 * 86400,
)
client.revoke_api_key(rotated.key.id)

for user in client.list_users():
    print(user.username)
client.update_user(user_id, status="disabled")
```

管理员接口需要具有 `admin` 作用域的凭证。

## 错误处理

所有 HTTP 错误都会抛出 `png123.APIError`：

```python
from png123 import APIError

try:
    client.get_file("missing")
except APIError as exc:
    print(exc.status_code, exc.code, exc.message, exc.request_id)
    if exc.is_not_found:
        ...
```

P2P 失败抛出 `P2PError`，校验失败抛出其子类 `P2PIntegrityError`。
网络/超时错误沿用 `httpx` 异常（如 `httpx.TimeoutException`、
`httpx.TransportError`）。可选 `max_retries` 仅重试幂等方法
（`GET`/`HEAD`/`OPTIONS`/`PUT`/`DELETE`）的 `429`/`5xx` 响应，
不会重试 `POST`；默认关闭，建议读取密集场景设为 2。

## API 覆盖

完整方法到接口映射见 [docs/api.md](docs/api.md)，更多示例见
[docs/quickstart.md](docs/quickstart.md)。

## 开发

```bash
uv sync --all-groups
uv run ruff format --check .
uv run ruff check .
uv run ty check src tests
uv run pytest
```

构建：

```bash
uv build
```

CI 在 Python 3.11 与 3.14 上运行相同检查，见
`.github/workflows/ci.yml`。

## 许可证

MIT，见 [LICENSE](LICENSE)。
