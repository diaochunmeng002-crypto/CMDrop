from __future__ import annotations

import argparse
import queue
import socket
import sys
import threading
import uuid
from pathlib import Path

from . import __version__
from .constants import DEFAULT_DISCOVERY_PORT, DEFAULT_HTTP_PORT


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="CMDrop", description="局域网文件闪传 PoC")
    parser.add_argument("--name", default=socket.gethostname(), help="局域网内显示的本机名称")
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help=f"HTTP 接收端口；默认从 {DEFAULT_HTTP_PORT} 起自动选择空闲端口",
    )
    parser.add_argument(
        "--discovery-port",
        type=int,
        default=None,
        help=f"UDP 发现端口；默认从 {DEFAULT_DISCOVERY_PORT} 起自动选择，0 表示关闭 UDP",
    )
    parser.add_argument(
        "--peer-port",
        action="append",
        dest="peer_ports",
        type=int,
        default=[],
        metavar="PORT",
        help="探测本机另一个 CMDrop 的 HTTP 端口；可重复指定（同机测试用）",
    )
    parser.add_argument("--downloads-dir", type=Path, help="覆盖接收文件的保存目录（调试用）")
    parser.add_argument("--self-test", action="store_true", help="运行无界面的回环自检后退出")
    parser.add_argument("--version", action="version", version=f"CMDrop {__version__}")
    return parser.parse_args(argv)


def _run_gui(args: argparse.Namespace) -> int:
    import tkinter as tk
    from tkinter import messagebox

    from .app import CMDropApp, create_root
    from .discovery import DiscoveryService
    from .local_registry import LocalInstanceRegistry
    from .paths import ensure_downloads_directory
    from .transfer import NodeIdentity, start_receiver_auto

    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass

    downloads = args.downloads_dir or ensure_downloads_directory()
    identity = NodeIdentity(node_id=uuid.uuid4().hex, name=args.name)
    events: queue.Queue = queue.Queue()
    try:
        receiver = start_receiver_auto(
            identity,
            downloads,
            port=args.port,
            on_received=lambda result: events.put(("received", result)),
        )
    except OSError as exc:
        root = tk.Tk()
        root.withdraw()
        requested = (
            str(args.port)
            if args.port is not None
            else f"{DEFAULT_HTTP_PORT} 起的自动端口范围"
        )
        messagebox.showerror(
            "CMDrop 无法启动",
            f"HTTP 接收端口无法监听：{requested}。\n\n{exc}\n\n请排除端口占用，或使用 --port 指定其他端口。",
        )
        root.destroy()
        return 1

    actual_port = receiver.server_address[1]
    receiver_thread = threading.Thread(
        target=receiver.serve_forever, name="cmdrop-http", daemon=True
    )
    receiver_thread.start()
    registry = LocalInstanceRegistry(identity.node_id, actual_port, identity.name)
    registry.register()
    discovery = DiscoveryService(
        identity,
        http_port=actual_port,
        discovery_port=args.discovery_port,
        local_peer_ports=args.peer_ports,
        local_peer_provider=registry.peer_ports,
        on_change=lambda peers: events.put(("peers", peers)),
    )
    root = create_root()

    def close() -> None:
        discovery.stop()
        registry.unregister()
        receiver.shutdown()
        receiver.server_close()
        receiver_thread.join(timeout=1.5)

    CMDropApp(
        root,
        identity=identity,
        downloads_dir=downloads,
        http_port=actual_port,
        discovery=discovery,
        events=events,
        on_close=close,
    )
    discovery.start()
    root.mainloop()
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.self_test:
        from .selftest import run_self_test

        return run_self_test()
    return _run_gui(args)


if __name__ == "__main__":
    raise SystemExit(main())

