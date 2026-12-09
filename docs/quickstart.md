# 快速开始

## 安装与配置

```bash
uv add 123png-pysdk
```

只需要服务地址和凭证：

```python
from png123 import Client

client = Client(
    "https://storage.example.com",
    token="pnk_...",  # API Key 或 ses_ 会话 token
    timeout=60.0,
    auth_style="bearer",  # 可选 "header" 使用 X-API-Key
)
```

推荐使用 `with Client(...) as client:`，或手动调用 `client.close()` 释放连接。
异步客户端使用 `async with AsyncClient(...)` / `await client.aclose()`。

## 账户流程

```python
with Client(base) as client:
    registered = client.register("alice", "correct-horse-battery")
    print(registered.user.id)
    print(registered.session.token)  # 已自动写入 client.token

    me = client.get_me()
    print(me.username, me.email, me.status)
```

服务端可能关闭了自助注册。此时使用运维创建的账户调用
`/api/v1/auth/login`，或直接 `client.set_token(api_key)` 跳过登录。

## 上传、查询与下载

```python
with Client(base, token=token) as client:
    file = client.upload_file("notes.txt", b"hello\n", content_type="text/plain")
    print(file.id, file.etag, file.deduplicated)

    info = client.get_file(file.id)
    print(info.size, info.created_at)

    # 条件请求：服务端返回 304 时得到 None。
    data = client.download_file(file.id, if_none_match=file.etag)
    if data is None:
        print("内容未变化")
    else:
        print(data)
```

大文件下载建议使用上下文管理器，避免整体读入内存：

```python
with client.open_file(file.id, chunk_size=4 << 20) as chunks:
    with open("download.bin", "wb") as out:
        for chunk in chunks:
            out.write(chunk)
```

## 分片上传与恢复

```python
from pathlib import Path

path = Path("large.iso")
session = client.create_upload(path.name, path.stat().st_size, part_size=16 << 20)
print(session.id, session.parts_total, session.part_size)

# 如果进程在这里退出，会话在 TTL 内仍可恢复。
resumed = client.get_upload(session.id)
missing = {p for p in range(1, resumed.parts_total + 1)} - {p.part_number for p in resumed.parts}

with path.open("rb") as fh:
    for number in sorted(missing):
        fh.seek((number - 1) * resumed.part_size)
        data = fh.read(resumed.part_size)
        client.upload_part(resumed.id, number, data)

file = client.complete_upload(resumed.id)
print(file.id)
```

`upload_multipart` 封装了上述流程，支持 `upload_id` 恢复和可选的进度回调。

## 异步

```python
import asyncio

from png123 import AsyncClient


async def main() -> None:
    async with AsyncClient(base, token=token) as client:
        page = await client.list_files(limit=50)
        async for file in client.iter_files(limit=50):
            print(file.name)

        data = await client.download_file(page.items[0].id)
        print(len(data or b""))


asyncio.run(main())
```

## 错误处理

```python
import httpx

from png123 import APIError

try:
    client.download_file(file_id)
except APIError as exc:
    if exc.status_code == 404:
        ...
    elif exc.status_code == 410:  # 分享过期或次数耗尽
        ...
except httpx.TimeoutException:
    ...
```

服务端稳定错误码在 `exc.code`；反馈问题时请附带 `exc.request_id`。

可配置幂等重试：

```python
client = Client(
    base,
    token=token,
    max_retries=2,
    retry_backoff=0.25,
    # 默认 {429, 500, 502, 503, 504}，会尊重 Retry-After
)
```

只重试 `GET`/`HEAD`/`OPTIONS`/`PUT`/`DELETE`，不会自动重试 `POST`。
`PUT` 的请求体必须是 bytes 才会重试，避免重复消费流式 body。


## P2P 下载

```bash
uv add "123png-pysdk[p2p]"
```

```python
from png123 import Client
from png123.p2p import PeerNode

with PeerNode(
    base,
    token,
    cache_dir="./cache",
    name="my-laptop",
    listen_host="0.0.0.0",
    public_endpoint="https://peer.example:9443",  # 或局域网 http URL
) as peer:
    peer.cache_file("already-downloaded.bin")  # 自动计算 SHA-256

with Client(base, token=token) as client:
    result = client.p2p_download(
        file_id,
        "downloaded.bin",
        allow_private_peers=True,  # 本地/局域网显式允许；公网默认拦截私网
        fallback=True,
    )
    print(result.bytes_from_peers, result.chunks_from_server)
```

常驻缓存节点：

```bash
python -m png123.peer --base-url "$BASE" --token "$TOKEN" \
  --cache-dir ./cache --listen 0.0.0.0:9443 \
  --nat --max-cache-bytes 10737418240
```

`--nat` 会尝试 UPnP/NAT-PMP 开放一个 TCP 端口，仅应在可信网络开启；失败时使用 `--public-endpoint` 手动映射。P2P 的 manifest 和票据由服务端签发；客户端必须保留 manifest 校验。没有 peer、
票据过期或校验失败时自动回退服务器 Range 下载。`PeerNode` 缓存目录是明文
（0700/0600），需要静态加密时请使用全盘加密。
