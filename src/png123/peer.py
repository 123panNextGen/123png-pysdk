"""Run a 123png P2P cache node from the command line.

Example::

    python -m png123.peer --base-url https://storage.example \
        --token "$PNG123_TOKEN" --cache-dir ./cache --listen 0.0.0.0:9443 \
        --public-endpoint http://192.0.2.10:9443 --seed report.pdf
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
from pathlib import Path

from .p2p import PeerNode


def _parse_listen(value: str) -> tuple[str, int]:
    if ":" not in value:
        raise argparse.ArgumentTypeError("listen must be host:port")
    host, raw_port = value.rsplit(":", 1)
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("listen port must be an integer") from exc
    if not host or port < 0 or port > 65535:
        raise argparse.ArgumentTypeError("listen must be host:port with port 0-65535")
    return host, port


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m png123.peer",
        description="Serve locally cached 123png content to other authorized clients.",
    )
    parser.add_argument("--base-url", required=True, help="123png-server base URL")
    parser.add_argument(
        "--token",
        default=os.environ.get("PNG123_TOKEN"),
        help="API key or session token (default: PNG123_TOKEN)",
    )
    parser.add_argument("--cache-dir", required=True, help="plaintext cache directory")
    parser.add_argument("--name", default="peer", help="advertisement name")
    parser.add_argument(
        "--listen", type=_parse_listen, default=("127.0.0.1", 0), help="host:port to bind"
    )
    parser.add_argument(
        "--public-endpoint",
        default=None,
        help="externally reachable peer base URL (required behind NAT/port mapping)",
    )
    parser.add_argument("--heartbeat", type=float, default=60.0, help="heartbeat seconds")
    parser.add_argument(
        "--max-cache-bytes",
        type=int,
        default=None,
        help="evict least-recently-used blobs above this size (default: unlimited)",
    )
    parser.add_argument(
        "--nat",
        action="store_true",
        help="try UPnP/NAT-PMP TCP port mapping (requires non-loopback --listen)",
    )
    parser.add_argument(
        "--nat-lease",
        type=int,
        default=3600,
        help="NAT mapping lease seconds (default: 3600)",
    )
    parser.add_argument("--seed", action="append", default=[], help="file to cache before start")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.token:
        parser.error("--token or PNG123_TOKEN is required")
    if args.max_cache_bytes is not None and args.max_cache_bytes < 0:
        parser.error("--max-cache-bytes must not be negative")
    host, port = args.listen
    node = PeerNode(
        args.base_url,
        args.token,
        cache_dir=Path(args.cache_dir),
        name=args.name,
        listen_host=host,
        listen_port=port,
        public_endpoint=args.public_endpoint,
        heartbeat_interval=args.heartbeat,
        max_cache_bytes=args.max_cache_bytes,
        enable_nat=args.nat,
        nat_lease_seconds=args.nat_lease,
    )
    try:
        for seed in args.seed:
            digest = node.cache_file(seed)
            print(f"seeded {seed} {digest}", flush=True)
        node.start()
        print(
            f"peer_id={node.peer_id} endpoint={node.endpoint} "
            f"cached={len(node.cached_hashes)} bytes={node.cached_bytes}",
            flush=True,
        )
        stop = threading.Event()

        def handle_signal(_signum: int, _frame: object) -> None:
            stop.set()

        signal.signal(signal.SIGINT, handle_signal)
        signal.signal(signal.SIGTERM, handle_signal)
        stop.wait()
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        node.stop()


if __name__ == "__main__":
    sys.exit(main())
