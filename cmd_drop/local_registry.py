from __future__ import annotations

import ctypes
import json
import os
import sys
import tempfile
import uuid
from pathlib import Path


def default_registry_directory() -> Path:
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    return Path(base) / "CMDrop" / "instances"


def _process_is_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.GetExitCodeProcess.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        kernel32.GetExitCodeProcess.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(0x1000, 0, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_uint32()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class LocalInstanceRegistry:
    """Per-user registry used only to find other CMDrop processes on this PC."""

    def __init__(
        self,
        node_id: str,
        http_port: int,
        name: str,
        directory: Path | None = None,
    ) -> None:
        self.node_id = node_id
        self.http_port = http_port
        self.name = name
        self.directory = directory or default_registry_directory()
        self.path = self.directory / f"{node_id}.json"

    def register(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        temporary = self.directory / f".{self.node_id}-{uuid.uuid4().hex}.tmp"
        payload = {
            "node_id": self.node_id,
            "name": self.name,
            "http_port": self.http_port,
            "pid": os.getpid(),
        }
        temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, self.path)

    def unregister(self) -> None:
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass

    def peer_ports(self) -> list[int]:
        ports: set[int] = set()
        try:
            files = list(self.directory.glob("*.json"))
        except OSError:
            return []
        for path in files:
            if path == self.path:
                continue
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                if payload.get("node_id") == self.node_id:
                    continue
                pid = int(payload.get("pid", 0))
                if not _process_is_running(pid):
                    path.unlink(missing_ok=True)
                    continue
                port = int(payload["http_port"])
                if 1 <= port <= 65535:
                    ports.add(port)
            except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
                continue
        return sorted(ports)
