from __future__ import annotations

import os
import sys
from pathlib import Path


def downloads_directory() -> Path:
    """Return the user's Downloads known folder, with a portable fallback."""
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            from uuid import UUID

            class GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", wintypes.DWORD),
                    ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD),
                    ("Data4", ctypes.c_ubyte * 8),
                ]

            downloads_id = UUID("374de290-123f-4565-9164-39c4925e467b")
            raw = downloads_id.bytes_le
            guid = GUID.from_buffer_copy(raw)
            path_ptr = ctypes.c_wchar_p()
            result = ctypes.windll.shell32.SHGetKnownFolderPath(
                ctypes.byref(guid), 0, None, ctypes.byref(path_ptr)
            )
            if result == 0 and path_ptr.value:
                path = Path(path_ptr.value)
                pointer_value = ctypes.cast(path_ptr, ctypes.c_void_p).value
                ctypes.windll.ole32.CoTaskMemFree(ctypes.c_void_p(pointer_value))
                return path
        except Exception:
            pass
    return Path(os.environ.get("USERPROFILE") or Path.home()) / "Downloads"


def ensure_downloads_directory() -> Path:
    directory = downloads_directory()
    directory.mkdir(parents=True, exist_ok=True)
    return directory

