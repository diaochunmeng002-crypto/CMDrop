from __future__ import annotations

import ipaddress
import json
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable, Iterable

from .constants import (
    APP_MAGIC,
    DEFAULT_DISCOVERY_PORT,
    DEFAULT_HTTP_PORT,
    PROTOCOL_VERSION,
)
from .transfer import NodeIdentity, Peer, probe_node

PeersCallback = Callable[[list[Peer]], None]
LocalPeerProvider = Callable[[], Iterable[int]]

_HOME_LAN = ipaddress.ip_network("192.168.0.0/16")
_OFFICE_LAN = ipaddress.ip_network("172.16.0.0/12")
_PRIVATE_LAN = ipaddress.ip_network("10.0.0.0/8")


def _order_lan_addresses(addresses: Iterable[str]) -> list[str]:
    """Prefer normal private LANs over VPN/proxy tunnels and unusable addresses."""
    ranked: list[tuple[int, int, str]] = []
    for index, address in enumerate(dict.fromkeys(addresses)):
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:
            continue
        if not isinstance(parsed, ipaddress.IPv4Address):
            continue
        if (
            parsed.is_loopback
            or parsed.is_link_local
            or parsed.is_unspecified
            or parsed.is_multicast
        ):
            continue
        if parsed in _HOME_LAN:
            priority = 0
        elif parsed in _OFFICE_LAN:
            priority = 1
        elif parsed in _PRIVATE_LAN:
            priority = 2
        else:
            priority = 3
        ranked.append((priority, index, address))
    ranked.sort()
    private_lan = [address for priority, _, address in ranked if priority < 3]
    if private_lan:
        return private_lan
    return [address for _, _, address in ranked]


def local_ipv4_addresses() -> list[str]:
    """Best-effort ordered IPv4 addresses, preferring a real private LAN."""
    addresses: list[str] = []

    for target in ("8.8.8.8", "1.1.1.1"):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect((target, 80))
            address = sock.getsockname()[0]
            if address not in addresses:
                addresses.append(address)
        except OSError:
            pass
        finally:
            sock.close()

    try:
        for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            address = item[4][0]
            if address not in addresses:
                addresses.append(address)
    except OSError:
        pass

    return _order_lan_addresses(addresses)


def scan_targets(local_address: str, own_ports: set[int] | None = None) -> Iterable[tuple[str, int]]:
    """Generate the usual /24 LAN probe set for the active Wi-Fi/Ethernet route."""
    port = own_ports or {DEFAULT_HTTP_PORT}
    network = ipaddress.ip_network(f"{local_address}/24", strict=False)
    for address in network.hosts():
        if str(address) == local_address:
            continue
        for item in port:
            yield str(address), item


class DiscoveryService:
    """Find peers by broadcast hints and by outbound HTTP probes."""

    def __init__(
        self,
        identity: NodeIdentity,
        http_port: int = DEFAULT_HTTP_PORT,
        discovery_port: int | None = DEFAULT_DISCOVERY_PORT,
        local_peer_ports: Iterable[int] = (),
        local_peer_provider: LocalPeerProvider | None = None,
        on_change: PeersCallback | None = None,
        poll_interval: float = 1.5,
        scan_interval: float = 12.0,
        peer_ttl: float = 6.0,
    ) -> None:
        self.identity = identity
        self.http_port = http_port
        self.discovery_port = discovery_port
        self.local_peer_ports = tuple(sorted(set(local_peer_ports)))
        self.local_peer_provider = local_peer_provider
        self.on_change = on_change
        self.poll_interval = poll_interval
        self.scan_interval = scan_interval
        self.peer_ttl = peer_ttl

        self._stop = threading.Event()
        self._wake = threading.Event()
        self._scan_wake = threading.Event()
        self._lock = threading.Lock()
        self._online: dict[str, Peer] = {}
        self._hints: dict[str, tuple[str, int, float]] = {}
        self._threads: list[threading.Thread] = []
        self._udp_socket: socket.socket | None = None
        self._local_addresses = local_ipv4_addresses()

    @property
    def local_addresses(self) -> list[str]:
        return list(self._local_addresses)

    def start(self) -> None:
        self._threads = [
            threading.Thread(target=self._poll_loop, name="cmdrop-poll", daemon=True)
        ]
        if self.discovery_port != 0:
            self._open_udp_listener()
            self._threads.append(
                threading.Thread(target=self._scan_loop, name="cmdrop-scan", daemon=True)
            )
            if self._udp_socket is not None:
                self._threads.extend(
                    [
                        threading.Thread(target=self._udp_loop, name="cmdrop-udp", daemon=True),
                        threading.Thread(
                            target=self._beacon_loop, name="cmdrop-beacon", daemon=True
                        ),
                    ]
                )
        for thread in self._threads:
            thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self._scan_wake.set()
        sock = self._udp_socket
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        for thread in self._threads:
            thread.join(timeout=1.0)

    def refresh_now(self) -> None:
        self._wake.set()
        self._scan_wake.set()

    def snapshot(self) -> list[Peer]:
        with self._lock:
            return sorted(self._online.values(), key=lambda peer: (peer.name.casefold(), peer.host))

    def _open_udp_listener(self) -> None:
        if self.discovery_port is None:
            candidates = range(DEFAULT_DISCOVERY_PORT, DEFAULT_DISCOVERY_PORT + 64)
        else:
            candidates = (self.discovery_port,)
        self._udp_socket = None
        for candidate in candidates:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                else:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(("0.0.0.0", candidate))
                sock.settimeout(0.4)
                self.discovery_port = candidate
                self._udp_socket = sock
                return
            except OSError:
                sock.close()
        # Active HTTP discovery still works on networks that block UDP.

    def _message(self, kind: str) -> bytes:
        return json.dumps(
            {
                "app": APP_MAGIC,
                "protocol": PROTOCOL_VERSION,
                "type": kind,
                "node_id": self.identity.node_id,
                "name": self.identity.name,
                "http_port": self.http_port,
            },
            ensure_ascii=False,
        ).encode("utf-8")

    def _broadcast_targets(self) -> Iterable[str]:
        targets = {"255.255.255.255"}
        for address in self._local_addresses:
            try:
                network = ipaddress.ip_network(f"{address}/24", strict=False)
                targets.add(str(network.broadcast_address))
            except ValueError:
                pass
        return targets

    def _beacon_loop(self) -> None:
        try:
            self._broadcast_message("query")
        except OSError:
            pass
        while not self._stop.wait(2.5):
            try:
                self._broadcast_message("announce")
            except OSError:
                continue

    def _broadcast_message(self, kind: str) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            message = self._message(kind)
            for target in self._broadcast_targets():
                try:
                    sock.sendto(message, (target, self.discovery_port))
                except OSError:
                    pass
        finally:
            sock.close()

    def _udp_loop(self) -> None:
        sock = self._udp_socket
        if sock is None:
            return
        while not self._stop.is_set():
            try:
                data, address = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                message = json.loads(data.decode("utf-8"))
                if (
                    message.get("app") != APP_MAGIC
                    or message.get("protocol") != PROTOCOL_VERSION
                    or message.get("node_id") == self.identity.node_id
                ):
                    continue
                port = int(message.get("http_port") or self.http_port)
                node_id = str(message["node_id"])
                with self._lock:
                    self._hints[node_id] = (address[0], port, time.monotonic())
                if message.get("type") == "query":
                    sock.sendto(self._message("announce"), address)
                self._wake.set()
            except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError, OSError):
                continue

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(self.poll_interval)
            self._wake.clear()
            if self._stop.is_set():
                break
            now = time.monotonic()
            dynamic_ports: Iterable[int] = ()
            if self.local_peer_provider is not None:
                try:
                    dynamic_ports = self.local_peer_provider()
                except Exception:
                    dynamic_ports = ()
            with self._lock:
                candidates: dict[tuple[str, int], str] = {
                    (peer.host, peer.port): peer.node_id for peer in self._online.values()
                }
                for port in (*self.local_peer_ports, *dynamic_ports):
                    candidates[("127.0.0.1", port)] = f"local:{port}"
                for node_id, (host, port, heard_at) in list(self._hints.items()):
                    if now - heard_at > 15.0:
                        del self._hints[node_id]
                    else:
                        candidates[(host, port)] = node_id

            results: list[tuple[str, Peer]] = []
            if candidates:
                with ThreadPoolExecutor(max_workers=min(16, len(candidates))) as pool:
                    futures = {
                        pool.submit(probe_node, host, port, 0.7): node_id
                        for (host, port), node_id in candidates.items()
                    }
                    for future in as_completed(futures):
                        peer = future.result()
                        if peer is not None:
                            results.append((futures[future], peer))
            self._apply_probe_results(results)

    def _scan_loop(self) -> None:
        if self._stop.wait(0.3):
            return
        while not self._stop.is_set():
            primary = self._local_addresses[0] if self._local_addresses else ""
            if primary:
                targets = list(scan_targets(primary, {self.http_port}))
                found: list[Peer] = []
                with ThreadPoolExecutor(max_workers=32) as pool:
                    for peer in pool.map(lambda item: probe_node(item[0], item[1], 0.4), targets):
                        if peer is not None:
                            found.append(peer)
                self._apply_probe_results([(peer.node_id, peer) for peer in found])
            self._scan_wake.wait(self.scan_interval)
            self._scan_wake.clear()

    def _apply_probe_results(self, results: list[tuple[str, Peer]]) -> None:
        now = time.monotonic()
        visible_changed = False
        with self._lock:
            for hinted_id, peer in results:
                if peer.node_id == self.identity.node_id:
                    continue
                previous = self._online.get(peer.node_id)
                updated = Peer(
                    node_id=peer.node_id,
                    name=peer.name,
                    host=peer.host,
                    port=peer.port,
                    version=peer.version,
                    last_seen=now,
                )
                if previous is None or (
                    previous.name,
                    previous.host,
                    previous.port,
                    previous.version,
                ) != (updated.name, updated.host, updated.port, updated.version):
                    visible_changed = True
                self._online[peer.node_id] = updated
                self._hints.pop(peer.node_id, None)
                self._hints.pop(hinted_id, None)

            for node_id, peer in list(self._online.items()):
                if now - peer.last_seen > self.peer_ttl:
                    del self._online[node_id]
                    visible_changed = True
            snapshot = sorted(
                self._online.values(), key=lambda item: (item.name.casefold(), item.host)
            )
        if visible_changed and self.on_change is not None:
            try:
                self.on_change(snapshot)
            except Exception:
                pass

