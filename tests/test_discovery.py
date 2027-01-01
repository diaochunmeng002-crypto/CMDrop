from __future__ import annotations

import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path

from cmd_drop.__main__ import _parse_args
from cmd_drop.discovery import DiscoveryService, _order_lan_addresses, local_ipv4_addresses
from cmd_drop.local_registry import LocalInstanceRegistry, _process_is_running
from cmd_drop.transfer import NodeIdentity, send_file, start_receiver, start_receiver_auto


class LocalPeerDiscoveryTests(unittest.TestCase):
    def test_private_lan_address_precedes_proxy_tunnel_address(self) -> None:
        ordered = _order_lan_addresses(
            ["26.26.26.1", "192.168.1.162", "127.0.0.1", "169.254.10.20"]
        )
        self.assertEqual(ordered, ["192.168.1.162"])

    def test_detected_primary_address_is_real_wifi_lan(self) -> None:
        addresses = local_ipv4_addresses()
        if any(address.startswith("192.168.") for address in addresses):
            self.assertTrue(addresses[0].startswith("192.168."))

    def test_peer_port_cli_argument_is_available_to_gui_startup(self) -> None:
        args = _parse_args(["--port", "50888", "--peer-port", "50890", "--peer-port", "50891"])
        self.assertEqual(args.port, 50888)
        self.assertEqual(args.peer_ports, [50890, 50891])

    def test_default_arguments_enable_automatic_ports(self) -> None:
        args = _parse_args([])
        self.assertIsNone(args.port)
        self.assertIsNone(args.discovery_port)
        self.assertEqual(args.peer_ports, [])

    def test_explicit_duplicate_http_port_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cmdropp-exclusive-") as temp:
            root = Path(temp)
            first = start_receiver(
                NodeIdentity(uuid.uuid4().hex, "first"),
                root / "first",
                host="127.0.0.1",
                port=0,
            )
            port = first.server_address[1]
            try:
                with self.assertRaises(OSError):
                    start_receiver(
                        NodeIdentity(uuid.uuid4().hex, "second"),
                        root / "second",
                        host="127.0.0.1",
                        port=port,
                    )
            finally:
                first.server_close()

    def test_default_startups_auto_select_ports_and_discover_without_peer_flags(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cmdropp-auto-pair-") as temp:
            root = Path(temp)
            registry_dir = root / "instances"
            a = NodeIdentity(node_id=uuid.uuid4().hex, name="Auto A")
            b = NodeIdentity(node_id=uuid.uuid4().hex, name="Auto B")
            server_a = start_receiver_auto(a, root / "downloads-a", host="127.0.0.1")
            server_b = start_receiver_auto(b, root / "downloads-b", host="127.0.0.1")
            port_a = server_a.server_address[1]
            port_b = server_b.server_address[1]
            self.assertNotEqual(port_a, port_b)
            registry_a = LocalInstanceRegistry(a.node_id, port_a, a.name, registry_dir)
            registry_b = LocalInstanceRegistry(b.node_id, port_b, b.name, registry_dir)
            registry_a.register()
            registry_b.register()
            thread_a = threading.Thread(target=server_a.serve_forever, daemon=True)
            thread_b = threading.Thread(target=server_b.serve_forever, daemon=True)
            thread_a.start()
            thread_b.start()
            discovery_a = DiscoveryService(
                a,
                http_port=port_a,
                discovery_port=0,
                local_peer_provider=registry_a.peer_ports,
                poll_interval=0.05,
                peer_ttl=1.0,
            )
            discovery_b = DiscoveryService(
                b,
                http_port=port_b,
                discovery_port=0,
                local_peer_provider=registry_b.peer_ports,
                poll_interval=0.05,
                peer_ttl=1.0,
            )
            discovery_a.start()
            discovery_b.start()
            try:
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if discovery_a.snapshot() and discovery_b.snapshot():
                        break
                    time.sleep(0.05)
                seen_by_a = discovery_a.snapshot()[0]
                seen_by_b = discovery_b.snapshot()[0]
                self.assertEqual(seen_by_a.node_id, b.node_id)
                self.assertEqual(seen_by_a.host, "127.0.0.1")
                self.assertEqual(seen_by_a.port, port_b)
                self.assertEqual(seen_by_b.node_id, a.node_id)
                self.assertEqual(seen_by_b.host, "127.0.0.1")
                self.assertEqual(seen_by_b.port, port_a)
            finally:
                discovery_a.stop()
                discovery_b.stop()
                registry_a.unregister()
                registry_b.unregister()
                server_a.shutdown()
                server_b.shutdown()
                server_a.server_close()
                server_b.server_close()
                thread_a.join(timeout=2)
                thread_b.join(timeout=2)

    def test_registry_removes_dead_instance_entry(self) -> None:
        self.assertFalse(_process_is_running(999_999_999))
        with tempfile.TemporaryDirectory(prefix="cmdropp-registry-") as temp:
            directory = Path(temp)
            stale = directory / "stale.json"
            stale.write_text(
                '{"node_id":"stale","name":"stale","http_port":50889,"pid":999999999}',
                encoding="utf-8",
            )
            registry = LocalInstanceRegistry(
                uuid.uuid4().hex, 50888, "current", directory=directory
            )
            self.assertEqual(registry.peer_ports(), [])
            self.assertFalse(stale.exists())

    def test_two_instances_discover_each_other_and_transfer_over_loopback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cmdropp-local-pair-") as temp:
            root = Path(temp)
            a = NodeIdentity(node_id=uuid.uuid4().hex, name="A")
            b = NodeIdentity(node_id=uuid.uuid4().hex, name="B")
            server_a = start_receiver(a, root / "downloads-a", host="127.0.0.1", port=0)
            server_b = start_receiver(b, root / "downloads-b", host="127.0.0.1", port=0)
            thread_a = threading.Thread(target=server_a.serve_forever, daemon=True)
            thread_b = threading.Thread(target=server_b.serve_forever, daemon=True)
            thread_a.start()
            thread_b.start()
            port_a = server_a.server_address[1]
            port_b = server_b.server_address[1]
            discovery_a = DiscoveryService(
                a,
                http_port=port_a,
                discovery_port=0,
                local_peer_ports=[port_b],
                poll_interval=0.05,
                peer_ttl=1.0,
            )
            discovery_b = DiscoveryService(
                b,
                http_port=port_b,
                discovery_port=0,
                local_peer_ports=[port_a],
                poll_interval=0.05,
                peer_ttl=1.0,
            )
            discovery_a.start()
            discovery_b.start()
            try:
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if discovery_a.snapshot() and discovery_b.snapshot():
                        break
                    time.sleep(0.05)

                peer_seen_by_a = discovery_a.snapshot()[0]
                peer_seen_by_b = discovery_b.snapshot()[0]
                self.assertEqual(peer_seen_by_a.node_id, b.node_id)
                self.assertEqual(peer_seen_by_b.node_id, a.node_id)

                source = root / "same-machine.txt"
                source.write_text("CMDrop local pair", encoding="utf-8")
                result = send_file(
                    peer_seen_by_a.host, peer_seen_by_a.port, source, timeout=3
                )
                self.assertTrue(result.ok)
                self.assertEqual(
                    (root / "downloads-b" / source.name).read_text(encoding="utf-8"),
                    "CMDrop local pair",
                )
            finally:
                discovery_a.stop()
                discovery_b.stop()
                server_a.shutdown()
                server_b.shutdown()
                server_a.server_close()
                server_b.server_close()
                thread_a.join(timeout=2)
                thread_b.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
