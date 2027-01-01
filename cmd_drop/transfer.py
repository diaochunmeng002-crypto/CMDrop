from __future__ import annotations

import http.client
import json
import os
import re
import socket
import threading
import uuid
from dataclasses import asdict, dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import quote, unquote, urlsplit

from . import __version__
from .constants import (
    APP_MAGIC,
    CHUNK_SIZE,
    DEFAULT_HTTP_PORT,
    HELLO_PATH,
    PROTOCOL_VERSION,
    TRANSFER_PATH,
)
from .folders import FolderArchiveError, build_folder_archive, extract_folder_archive


@dataclass(frozen=True)
class NodeIdentity:
    node_id: str
    name: str
    version: str = __version__


@dataclass(frozen=True)
class Peer:
    node_id: str
    name: str
    host: str
    port: int
    version: str = ""
    last_seen: float = 0.0


@dataclass(frozen=True)
class TransferResult:
    ok: bool
    saved_as: str
    size: int
    message: str
    kind: str = "file"
    item_count: int = 1


ProgressCallback = Callable[[int, int], None]
FolderPhaseCallback = Callable[[str, int, int], None]
ReceivedCallback = Callable[[TransferResult], None]

_INVALID_FILENAME_CHARS = re.compile(r'[\x00-\x1f<>:"/\\|?*]')
_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def sanitize_filename(raw_name: str) -> str:
    """Turn an untrusted sender filename into one safe Windows basename."""
    name = raw_name.replace("\\", "/").split("/")[-1]
    name = _INVALID_FILENAME_CHARS.sub("_", name).strip(" .")
    if not name:
        return "received-file"
    stem, suffix = os.path.splitext(name)
    if stem.upper() in _WINDOWS_RESERVED_NAMES:
        name = f"_{stem}{suffix}"
    return name[:240]


def _available_destination(directory: Path, filename: str) -> Path:
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    stem, suffix = os.path.splitext(filename)
    index = 1
    while True:
        candidate = directory / f"{stem} ({index}){suffix}"
        if not candidate.exists():
            return candidate
        index += 1


def _json_bytes(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


class ReceiverState:
    def __init__(
        self,
        identity: NodeIdentity,
        downloads_dir: Path,
        on_received: ReceivedCallback | None = None,
    ) -> None:
        self.identity = identity
        self.downloads_dir = downloads_dir
        self.on_received = on_received
        self._save_lock = threading.Lock()


class CMDropHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, address: tuple[str, int], state: ReceiverState) -> None:
        self.state = state
        super().__init__(address, CMDropRequestHandler)

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class CMDropRequestHandler(BaseHTTPRequestHandler):
    server: CMDropHTTPServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        # Polling hello endpoints are intentionally quiet.
        return

    def _send_json(self, status: HTTPStatus | int, payload: dict) -> None:
        body = _json_bytes(payload)
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if urlsplit(self.path).path != HELLO_PATH:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        identity = self.server.state.identity
        self._send_json(
            HTTPStatus.OK,
            {
                "ok": True,
                "app": APP_MAGIC,
                "protocol": PROTOCOL_VERSION,
                "node_id": identity.node_id,
                "name": identity.name,
                "version": identity.version,
                "http_port": self.server.server_address[1],
            },
        )

    def do_PUT(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if urlsplit(self.path).path != TRANSFER_PATH:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return

        try:
            size = int(self.headers.get("Content-Length", ""))
            if size < 0:
                raise ValueError("negative size")
        except ValueError:
            self.close_connection = True
            self._send_json(
                HTTPStatus.LENGTH_REQUIRED,
                {"ok": False, "error": "a valid Content-Length is required"},
            )
            return

        encoded_name = self.headers.get("X-CMDrop-Filename", "")
        try:
            requested_name = unquote(encoded_name)
        except Exception:
            requested_name = ""
        filename = sanitize_filename(requested_name)
        kind = self.headers.get("X-CMDrop-Kind", "file").strip().lower()
        if kind not in {"file", "folder"}:
            kind = "file"

        directory = self.server.state.downloads_dir
        directory.mkdir(parents=True, exist_ok=True)
        suffix = ".zip" if kind == "folder" else ""
        temp_path = directory / f".cmdroppart-{uuid.uuid4().hex}{suffix}"
        remaining = size
        item_count = 1
        result_size = size
        try:
            with temp_path.open("wb") as output:
                while remaining:
                    chunk = self.rfile.read(min(CHUNK_SIZE, remaining))
                    if not chunk:
                        raise ConnectionError("sender closed the connection early")
                    output.write(chunk)
                    remaining -= len(chunk)
                output.flush()
                os.fsync(output.fileno())

            with self.server.state._save_lock:
                if kind == "folder":
                    extracted = extract_folder_archive(temp_path, directory, filename)
                    destination = extracted.path
                    result_size = extracted.total_size
                    item_count = extracted.file_count
                else:
                    destination = _available_destination(directory, filename)
                    os.replace(temp_path, destination)
        except Exception as exc:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            self.close_connection = True
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": f"receive failed: {exc}"},
            )
            return

        result = TransferResult(
            ok=True,
            saved_as=destination.name,
            size=result_size,
            message="folder extracted" if kind == "folder" else "transfer complete",
            kind=kind,
            item_count=item_count,
        )
        if kind == "folder":
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
        callback = self.server.state.on_received
        if callback is not None:
            try:
                callback(result)
            except Exception:
                pass
        self._send_json(HTTPStatus.CREATED, {"ok": True, **asdict(result)})


def start_receiver(
    identity: NodeIdentity,
    downloads_dir: Path,
    host: str = "0.0.0.0",
    port: int = DEFAULT_HTTP_PORT,
    on_received: ReceivedCallback | None = None,
) -> CMDropHTTPServer:
    downloads_dir.mkdir(parents=True, exist_ok=True)
    state = ReceiverState(identity, downloads_dir, on_received)
    return CMDropHTTPServer((host, port), state)


def start_receiver_auto(
    identity: NodeIdentity,
    downloads_dir: Path,
    host: str = "0.0.0.0",
    port: int | None = None,
    on_received: ReceivedCallback | None = None,
    candidate_count: int = 64,
) -> CMDropHTTPServer:
    """Bind an explicit port strictly, or choose the next free default port."""
    if port is not None:
        return start_receiver(identity, downloads_dir, host, port, on_received)

    last_error: OSError | None = None
    for candidate in range(DEFAULT_HTTP_PORT, DEFAULT_HTTP_PORT + candidate_count):
        try:
            return start_receiver(identity, downloads_dir, host, candidate, on_received)
        except OSError as exc:
            last_error = exc
    raise OSError(
        f"no free CMDrop HTTP port in {DEFAULT_HTTP_PORT}-{DEFAULT_HTTP_PORT + candidate_count - 1}"
    ) from last_error


def _read_json_response(response: http.client.HTTPResponse) -> dict:
    body = response.read()
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("peer returned an invalid response") from exc
    if not isinstance(payload, dict):
        raise ValueError("peer returned an unexpected response")
    return payload


def probe_node(host: str, port: int, timeout: float = 0.8) -> Peer | None:
    """Return the peer only when its CMDrop HTTP receiver is actually reachable."""
    connection = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        connection.request(
            "GET",
            HELLO_PATH,
            headers={"Accept": "application/json", "Connection": "close"},
        )
        response = connection.getresponse()
        if response.status != HTTPStatus.OK:
            return None
        payload = _read_json_response(response)
        if (
            payload.get("app") != APP_MAGIC
            or payload.get("protocol") != PROTOCOL_VERSION
            or not payload.get("node_id")
        ):
            return None
        return Peer(
            node_id=str(payload["node_id"]),
            name=str(payload.get("name") or host),
            host=host,
            port=int(payload.get("http_port") or port),
            version=str(payload.get("version") or ""),
        )
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        connection.close()


def _upload_stream(
    host: str,
    port: int,
    source_path: Path,
    filename: str,
    kind: str,
    on_progress: ProgressCallback | None = None,
    timeout: float = 20.0,
    result_size: int | None = None,
) -> TransferResult:
    """Upload a file or folder archive with one streaming HTTP PUT."""
    try:
        upload_size = source_path.stat().st_size
        source = source_path.open("rb")
    except OSError as exc:
        return TransferResult(
            False, "", 0, f"cannot open file: {exc}", kind, 0 if kind == "folder" else 1
        )

    encoded_name = quote(filename, safe="")
    connection = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        with source:
            connection.putrequest("PUT", TRANSFER_PATH)
            content_type = "application/zip" if kind == "folder" else "application/octet-stream"
            connection.putheader("Content-Type", content_type)
            connection.putheader("Content-Length", str(upload_size))
            connection.putheader("X-CMDrop-Filename", encoded_name)
            connection.putheader("X-CMDrop-Kind", kind)
            connection.putheader("Connection", "close")
            connection.endheaders()

            sent = 0
            if on_progress is not None:
                on_progress(0, upload_size)
            while True:
                chunk = source.read(CHUNK_SIZE)
                if not chunk:
                    break
                connection.send(chunk)
                sent += len(chunk)
                if on_progress is not None:
                    on_progress(sent, upload_size)

            response = connection.getresponse()
            payload = _read_json_response(response)
            if response.status == HTTPStatus.CREATED and payload.get("ok") is True:
                returned_size = payload.get("size")
                if returned_size is None:
                    returned_size = result_size if result_size is not None else upload_size
                return TransferResult(
                    True,
                    str(payload.get("saved_as") or filename),
                    int(returned_size),
                    str(payload.get("message") or "transfer complete"),
                    str(payload.get("kind") or kind),
                    int(payload.get("item_count") or (0 if kind == "folder" else 1)),
                )
            return TransferResult(
                False,
                "",
                0,
                str(payload.get("error") or f"receiver returned HTTP {response.status}"),
                kind,
                0 if kind == "folder" else 1,
            )
    except (OSError, ValueError, http.client.HTTPException) as exc:
        return TransferResult(
            False, "", 0, f"transfer failed: {exc}", kind, 0 if kind == "folder" else 1
        )
    finally:
        connection.close()


def send_file(
    host: str,
    port: int,
    file_path: Path,
    on_progress: ProgressCallback | None = None,
    timeout: float = 20.0,
) -> TransferResult:
    """Upload one file with a streaming HTTP PUT and return the receiver's result."""
    return _upload_stream(
        host,
        port,
        file_path,
        file_path.name,
        "file",
        on_progress=on_progress,
        timeout=timeout,
    )


def send_folder(
    host: str,
    port: int,
    folder_path: Path,
    on_progress: FolderPhaseCallback | None = None,
    timeout: float = 600.0,
) -> TransferResult:
    """Package a folder, upload its archive, and wait for verified extraction."""

    def report(phase: str, sent: int, total: int) -> None:
        if on_progress is not None:
            on_progress(phase, sent, total)

    try:
        archive = build_folder_archive(
            folder_path,
            on_progress=lambda sent, total: report("packing", sent, total),
        )
    except FolderArchiveError as exc:
        return TransferResult(False, "", 0, str(exc), "folder", 0)

    try:
        return _upload_stream(
            host,
            port,
            archive.path,
            archive.folder_name,
            "folder",
            on_progress=lambda sent, total: report("uploading", sent, total),
            timeout=timeout,
            result_size=archive.total_size,
        )
    finally:
        archive.cleanup()

