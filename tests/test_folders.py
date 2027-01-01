from __future__ import annotations

import tempfile
import threading
import unittest
import uuid
import zipfile
from pathlib import Path

from cmd_drop.folders import (
    FolderArchiveError,
    build_folder_archive,
    extract_folder_archive,
)
from cmd_drop.transfer import NodeIdentity, send_folder, start_receiver


class FolderTransferTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="cmdropp-folder-test-")
        self.root = Path(self.temp.name)
        self.downloads = self.root / "Downloads"
        self.received: list[object] = []
        self.server = start_receiver(
            NodeIdentity(uuid.uuid4().hex, "Receiver"),
            self.downloads,
            host="127.0.0.1",
            port=0,
            on_received=self.received.append,
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temp.cleanup()

    def _make_folder(self, name: str = "旅行照片") -> tuple[Path, int]:
        folder = self.root / name
        (folder / "第一天").mkdir(parents=True)
        (folder / "空目录").mkdir()
        (folder / "说明.txt").write_text("CMDrop folder", encoding="utf-8")
        binary = bytes(range(256)) * 128
        (folder / "第一天" / "照片.bin").write_bytes(binary)
        return folder, len("CMDrop folder".encode("utf-8")) + len(binary)

    def test_package_preserves_nested_files_and_empty_directory(self) -> None:
        folder, expected_size = self._make_folder()
        archive = build_folder_archive(folder)
        try:
            self.assertEqual(archive.folder_name, "旅行照片")
            self.assertEqual(archive.file_count, 2)
            self.assertEqual(archive.total_size, expected_size)
            with zipfile.ZipFile(archive.path) as package:
                names = set(package.namelist())
            self.assertIn("空目录/", names)
            self.assertIn("第一天/照片.bin", names)
            self.assertIn("说明.txt", names)
        finally:
            archive.cleanup()
        self.assertFalse(archive.path.exists())

    def test_send_folder_extracts_and_never_overwrites(self) -> None:
        folder, expected_size = self._make_folder()
        phases: list[str] = []

        first = send_folder(
            "127.0.0.1",
            self.port,
            folder,
            on_progress=lambda phase, _sent, _total: phases.append(phase),
            timeout=10,
        )

        self.assertTrue(first.ok, first.message)
        self.assertEqual(first.kind, "folder")
        self.assertEqual(first.saved_as, "旅行照片")
        self.assertEqual(first.item_count, 2)
        self.assertEqual(first.size, expected_size)
        self.assertIn("packing", phases)
        self.assertIn("uploading", phases)
        received_folder = self.downloads / first.saved_as
        self.assertEqual(
            (received_folder / "说明.txt").read_text(encoding="utf-8"),
            "CMDrop folder",
        )
        self.assertEqual(
            (received_folder / "第一天" / "照片.bin").read_bytes(),
            bytes(range(256)) * 128,
        )
        self.assertTrue((received_folder / "空目录").is_dir())
        self.assertEqual(len(self.received), 1)
        self.assertEqual(self.received[0].kind, "folder")
        self.assertFalse(
            any(item.name.startswith(".cmdroppart") for item in self.downloads.iterdir())
        )

        second = send_folder("127.0.0.1", self.port, folder, timeout=10)
        self.assertTrue(second.ok, second.message)
        self.assertEqual(second.saved_as, "旅行照片 (1)")

    def test_empty_folder_is_valid(self) -> None:
        folder = self.root / "Empty Folder"
        folder.mkdir()
        result = send_folder("127.0.0.1", self.port, folder, timeout=10)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.item_count, 0)
        self.assertEqual(result.size, 0)
        self.assertTrue((self.downloads / "Empty Folder").is_dir())

    def test_archive_path_traversal_is_rejected(self) -> None:
        archive_path = self.root / "malicious.zip"
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("../escape.txt", "blocked")
        with self.assertRaises(FolderArchiveError):
            extract_folder_archive(archive_path, self.downloads, "malicious")
        self.assertFalse((self.root / "escape.txt").exists())
        self.assertFalse(
            any(item.name.startswith(".cmdroppart") for item in self.downloads.iterdir())
        )


if __name__ == "__main__":
    unittest.main()
