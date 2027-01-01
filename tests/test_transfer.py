from __future__ import annotations

import tempfile
import threading
import unittest
import uuid
from pathlib import Path

from cmd_drop.transfer import (
    NodeIdentity,
    probe_node,
    sanitize_filename,
    send_file,
    start_receiver,
)


class TransferTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="cmdropp-test-")
        self.root = Path(self.temp.name)
        self.downloads = self.root / "Downloads"
        self.received: list[object] = []
        identity = NodeIdentity(node_id=uuid.uuid4().hex, name="Receiver")
        self.server = start_receiver(
            identity,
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

    def test_http_probe_identifies_running_node(self) -> None:
        peer = probe_node("127.0.0.1", self.port)
        self.assertIsNotNone(peer)
        assert peer is not None
        self.assertEqual(peer.name, "Receiver")
        self.assertEqual(peer.port, self.port)

    def test_upload_preserves_binary_content_and_reports_success(self) -> None:
        source = self.root / "照片 01.jpg"
        content = bytes(range(256)) * 1000 + b"end"
        source.write_bytes(content)
        progress: list[tuple[int, int]] = []

        result = send_file(
            "127.0.0.1",
            self.port,
            source,
            on_progress=lambda sent, total: progress.append((sent, total)),
        )

        self.assertTrue(result.ok)
        self.assertEqual(result.saved_as, source.name)
        self.assertEqual(result.size, len(content))
        self.assertEqual((self.downloads / source.name).read_bytes(), content)
        self.assertEqual(progress[0], (0, len(content)))
        self.assertEqual(progress[-1], (len(content), len(content)))
        self.assertEqual(len(self.received), 1)

    def test_existing_name_gets_unique_suffix(self) -> None:
        source = self.root / "report.txt"
        source.write_text("new", encoding="utf-8")
        (self.downloads / source.name).write_text("old", encoding="utf-8")

        result = send_file("127.0.0.1", self.port, source)

        self.assertTrue(result.ok)
        self.assertEqual(result.saved_as, "report (1).txt")
        self.assertEqual((self.downloads / source.name).read_text(encoding="utf-8"), "old")
        self.assertEqual(
            (self.downloads / result.saved_as).read_text(encoding="utf-8"), "new"
        )

    def test_zero_byte_file_is_valid(self) -> None:
        source = self.root / "empty.dat"
        source.write_bytes(b"")
        result = send_file("127.0.0.1", self.port, source)
        self.assertTrue(result.ok)
        self.assertEqual((self.downloads / "empty.dat").stat().st_size, 0)

    def test_unreachable_receiver_returns_failure(self) -> None:
        source = self.root / "note.txt"
        source.write_text("hello", encoding="utf-8")
        result = send_file("127.0.0.1", 1, source, timeout=0.3)
        self.assertFalse(result.ok)
        self.assertIn("failed", result.message)

    def test_filename_cannot_escape_downloads_directory(self) -> None:
        self.assertEqual(sanitize_filename("../../Windows/system.ini"), "system.ini")
        self.assertEqual(sanitize_filename(r"C:\Temp\evil?.txt"), "evil_.txt")
        self.assertEqual(sanitize_filename(".."), "received-file")
        self.assertEqual(sanitize_filename("CON.txt"), "_CON.txt")


if __name__ == "__main__":
    unittest.main()

