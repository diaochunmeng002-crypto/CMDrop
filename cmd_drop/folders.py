from __future__ import annotations

import os
import re
import shutil
import stat
import tempfile
import time
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .constants import CHUNK_SIZE

FolderProgressCallback = Callable[[int, int], None]


class FolderArchiveError(Exception):
    """Raised when a folder cannot be safely packaged or extracted."""


@dataclass(frozen=True)
class FolderArchive:
    path: Path
    folder_name: str
    total_size: int
    file_count: int
    directory_count: int

    @property
    def archive_size(self) -> int:
        return self.path.stat().st_size

    def cleanup(self) -> None:
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass


@dataclass(frozen=True)
class ExtractedFolder:
    path: Path
    total_size: int
    file_count: int


_ALREADY_COMPRESSED_SUFFIXES = {
    ".7z",
    ".avi",
    ".docx",
    ".gif",
    ".gz",
    ".heic",
    ".jpeg",
    ".jpg",
    ".m4a",
    ".mkv",
    ".mov",
    ".mp3",
    ".mp4",
    ".png",
    ".pptx",
    ".rar",
    ".webm",
    ".webp",
    ".xlsx",
    ".zip",
}
_INVALID_SEGMENT_CHARS = re.compile(r'[\x00-\x1f<>:"/\\|?*]')
_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _is_link_or_junction(entry: os.DirEntry[str]) -> bool:
    try:
        if entry.is_symlink():
            return True
        if hasattr(os.path, "isjunction") and os.path.isjunction(entry.path):
            return True
        attributes = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
        return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
    except OSError as exc:
        raise FolderArchiveError(f"cannot inspect {entry.path}: {exc}") from exc


def _scan_folder(
    root: Path,
) -> tuple[list[tuple[Path, str, int]], list[str]]:
    files: list[tuple[Path, str, int]] = []
    directories: list[str] = []

    def visit(directory: Path, relative: Path) -> None:
        try:
            entries = sorted(os.scandir(directory), key=lambda item: item.name.casefold())
        except OSError as exc:
            raise FolderArchiveError(f"cannot read folder {directory}: {exc}") from exc
        for entry in entries:
            if _is_link_or_junction(entry):
                continue
            child_relative = relative / entry.name
            try:
                if entry.is_dir(follow_symlinks=False):
                    directories.append(child_relative.as_posix())
                    visit(Path(entry.path), child_relative)
                elif entry.is_file(follow_symlinks=False):
                    size = entry.stat(follow_symlinks=False).st_size
                    files.append((Path(entry.path), child_relative.as_posix(), size))
            except OSError as exc:
                raise FolderArchiveError(f"cannot read {entry.path}: {exc}") from exc

    visit(root, Path())
    return files, directories


def build_folder_archive(
    folder: Path,
    on_progress: FolderProgressCallback | None = None,
) -> FolderArchive:
    """Create a temporary ZIP whose entries are relative to the selected folder."""
    if folder.is_symlink() or (
        hasattr(os.path, "isjunction") and os.path.isjunction(folder)
    ):
        raise FolderArchiveError("symbolic links and junctions cannot be packaged")
    folder = folder.resolve()
    if not folder.is_dir():
        raise FolderArchiveError(f"not a folder: {folder}")
    folder_name = folder.name or "folder"
    files, directories = _scan_folder(folder)
    total_size = sum(size for _, _, size in files)

    descriptor, archive_name = tempfile.mkstemp(prefix="cmdropp-folder-", suffix=".zip")
    os.close(descriptor)
    archive_path = Path(archive_name)
    copied = 0
    try:
        with zipfile.ZipFile(
            archive_path,
            mode="w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=1,
            allowZip64=True,
        ) as archive:
            now = time.localtime()[:6]
            for relative in directories:
                info = zipfile.ZipInfo(f"{relative}/", date_time=now)
                info.external_attr = (0o40775 & 0xFFFF) << 16 | 0x10
                archive.writestr(info, b"")
            if on_progress is not None:
                on_progress(0, total_size)
            for path, relative, _ in files:
                info = zipfile.ZipInfo.from_file(
                    path, arcname=relative, strict_timestamps=False
                )
                if path.suffix.casefold() in _ALREADY_COMPRESSED_SUFFIXES:
                    info.compress_type = zipfile.ZIP_STORED
                else:
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info._compresslevel = 1
                with path.open("rb") as source, archive.open(info, "w") as output:
                    while True:
                        chunk = source.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        output.write(chunk)
                        copied += len(chunk)
                        if on_progress is not None:
                            on_progress(copied, total_size)
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
        try:
            archive_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise FolderArchiveError(f"cannot package folder: {exc}") from exc

    return FolderArchive(
        path=archive_path,
        folder_name=folder_name,
        total_size=total_size,
        file_count=len(files),
        directory_count=len(directories),
    )


def _valid_segment(segment: str) -> bool:
    if not segment or segment in {".", ".."} or _INVALID_SEGMENT_CHARS.search(segment):
        return False
    if segment.endswith((" ", ".")):
        return False
    return segment.split(".", 1)[0].upper() not in _WINDOWS_RESERVED_NAMES


def _normalise_member_parts(member_name: str) -> tuple[str, ...]:
    normalised = member_name.replace("\\", "/")
    if normalised.startswith("/") or re.match(r"^[A-Za-z]:", normalised):
        raise FolderArchiveError(f"unsafe archive path: {member_name}")
    parts = tuple(part for part in normalised.rstrip("/").split("/") if part)
    if not parts or any(not _valid_segment(part) for part in parts):
        raise FolderArchiveError(f"unsafe archive path: {member_name}")
    return parts


def _available_directory(parent: Path, name: str) -> Path:
    candidate = parent / name
    if not candidate.exists():
        return candidate
    index = 1
    while True:
        candidate = parent / f"{name} ({index})"
        if not candidate.exists():
            return candidate
        index += 1


def extract_folder_archive(
    archive_path: Path,
    downloads_dir: Path,
    folder_name: str,
    on_progress: FolderProgressCallback | None = None,
) -> ExtractedFolder:
    """Validate and extract into hidden staging, then publish the folder atomically."""
    downloads_dir.mkdir(parents=True, exist_ok=True)
    staging = downloads_dir / f".cmdroppart-folder-{uuid.uuid4().hex}"
    staging.mkdir()
    file_members: list[tuple[zipfile.ZipInfo, tuple[str, ...]]] = []
    directory_members: list[tuple[str, ...]] = []
    file_paths: set[tuple[str, ...]] = set()
    directory_paths: set[tuple[str, ...]] = set()
    try:
        with zipfile.ZipFile(archive_path, "r") as archive:
            for info in archive.infolist():
                parts = _normalise_member_parts(info.filename)
                folded = tuple(part.casefold() for part in parts)
                if info.flag_bits & 0x1:
                    raise FolderArchiveError("encrypted folders are not supported")
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise FolderArchiveError(f"symbolic links are not allowed: {info.filename}")
                target = staging.joinpath(*parts).resolve(strict=False)
                if os.path.commonpath((staging.resolve(), target)) != str(staging.resolve()):
                    raise FolderArchiveError(f"archive path escapes destination: {info.filename}")
                if info.is_dir():
                    if folded in file_paths:
                        raise FolderArchiveError(f"file conflicts with folder: {info.filename}")
                    if folded not in directory_paths:
                        directory_members.append(parts)
                    for depth in range(1, len(folded) + 1):
                        directory_paths.add(folded[:depth])
                else:
                    if folded in file_paths or folded in directory_paths:
                        raise FolderArchiveError(f"duplicate archive path: {info.filename}")
                    for depth in range(1, len(folded)):
                        if folded[:depth] in file_paths:
                            raise FolderArchiveError(
                                f"file conflicts with folder: {info.filename}"
                            )
                        directory_paths.add(folded[:depth])
                    file_paths.add(folded)
                    file_members.append((info, parts))

            total_size = sum(info.file_size for info, _ in file_members)
            if total_size > shutil.disk_usage(downloads_dir).free:
                raise FolderArchiveError("not enough free disk space to extract folder")

            for parts in sorted(directory_members, key=len):
                staging.joinpath(*parts).mkdir(parents=True, exist_ok=True)

            extracted = 0
            if on_progress is not None:
                on_progress(0, total_size)
            for info, parts in file_members:
                target = staging.joinpath(*parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info, "r") as source, target.open("wb") as output:
                    while True:
                        chunk = source.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        output.write(chunk)
                        extracted += len(chunk)
                        if on_progress is not None:
                            on_progress(extracted, total_size)

        destination = _available_directory(downloads_dir, folder_name)
        os.replace(staging, destination)
        return ExtractedFolder(destination, total_size, len(file_members))
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
        shutil.rmtree(staging, ignore_errors=True)
        if isinstance(exc, FolderArchiveError):
            raise
        raise FolderArchiveError(f"cannot extract folder: {exc}") from exc
    except FolderArchiveError:
        shutil.rmtree(staging, ignore_errors=True)
        raise
