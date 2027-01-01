from __future__ import annotations

import tempfile
import threading
import uuid
from pathlib import Path

from .transfer import NodeIdentity, probe_node, send_file, start_receiver


def run_self_test() -> int:
    """Exercise discovery metadata, upload, collision handling and byte integrity."""
    identity = NodeIdentity(node_id=uuid.uuid4().hex, name="CMDrop self-test")
    with tempfile.TemporaryDirectory(prefix="cmdropp-selftest-") as temp:
        root = Path(temp)
        downloads = root / "Downloads"
        site = start_receiver(identity, downloads, host="127.0.0.1", port=0)
        port = site.server_address[1]
        thread = threading.Thread(target=site.serve_forever, daemon=True)
        thread.start()
        try:
            peer = probe_node("127.0.0.1", port, timeout=2)
            if peer is None or peer.node_id != identity.node_id:
                raise AssertionError("HTTP hello probe did not return this node")

            source = root / "测试文件.bin"
            content = bytes(range(256)) * 4096 + b"CMDrop"
            source.write_bytes(content)
            first = send_file("127.0.0.1", port, source, timeout=5)
            if not first.ok or first.saved_as != source.name:
                raise AssertionError(f"first upload failed: {first}")
            if (downloads / source.name).read_bytes() != content:
                raise AssertionError("saved bytes differ from uploaded bytes")

            second = send_file("127.0.0.1", port, source, timeout=5)
            if not second.ok or second.saved_as != "测试文件 (1).bin":
                raise AssertionError(f"collision-safe upload failed: {second}")
        finally:
            site.shutdown()
            site.server_close()
            thread.join(timeout=2)
    return 0

