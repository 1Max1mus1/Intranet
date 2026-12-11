from __future__ import annotations

import json
import queue
import socket
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from .config import AppConfig, ConfigStore, broadcast_for, network_id, primary_interface
from .engine import SyncEngine
from .network import NodeServer, RemotePeer
from .pairing import parse_peer
from .security import fingerprint


@dataclass
class DiscoveredPeer:
    device: str
    host: str
    port: int
    last_seen: float


class DiscoveryService:
    def __init__(self, device: str, tls_port: int, certificate, registry, listen_port: int, broadcast_host: str):
        self.device = device
        self.tls_port = tls_port
        self.identity = fingerprint(certificate.read_bytes())
        self.registry = registry
        self.listen_port = listen_port
        self.broadcast_host = broadcast_host
        self.peers: dict[str, DiscoveredPeer] = {}
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.socket.bind(("0.0.0.0", listen_port))
        self.socket.settimeout(1)
        self.threads = [
            threading.Thread(target=self._receive_loop, daemon=True),
            threading.Thread(target=self._announce_loop, daemon=True),
        ]

    def start(self) -> None:
        for thread in self.threads:
            thread.start()

    def _receive_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                payload, address = self.socket.recvfrom(65535)
                message = json.loads(payload.decode("utf-8"))
                if (
                    message.get("type") != "intranet-validation-discovery"
                    or message.get("device") == self.device
                    or message.get("fingerprint") not in self.registry.allowed
                ):
                    continue
                peer = DiscoveredPeer(str(message["device"]), address[0], int(message["port"]), time.monotonic())
                with self.lock:
                    self.peers[peer.device] = peer
            except socket.timeout:
                continue
            except (OSError, ValueError, KeyError, UnicodeDecodeError):
                continue

    def _announce_loop(self) -> None:
        message = json.dumps(
            {"type": "intranet-validation-discovery", "device": self.device, "port": self.tls_port, "fingerprint": self.identity}
        ).encode("utf-8")
        while not self.stop_event.is_set():
            try:
                self.socket.sendto(message, (self.broadcast_host, self.listen_port))
            except OSError:
                pass
            self.stop_event.wait(1)

    def current_peers(self) -> list[DiscoveredPeer]:
        cutoff = time.monotonic() - 5
        with self.lock:
            self.peers = {key: peer for key, peer in self.peers.items() if peer.last_seen >= cutoff}
            return list(self.peers.values())

    def close(self) -> None:
        self.stop_event.set()
        self.socket.close()


class IntranetService:
    def __init__(self, store: ConfigStore, config: AppConfig):
        if not config.folder:
            raise ValueError("请选择同步文件夹")
        if not store.peer_certificate.exists():
            raise ValueError("请先完成设备配对")
        self.store = store
        self.config = config
        self.engine = SyncEngine(
            Path(config.folder),
            config.device_id,
            store.data_dir / "engine",
            excluded=tuple(config.exclusions),
            history_days=config.history_days,
            history_bytes=config.history_bytes,
            settle_seconds=2.0,
            settle_min_bytes=1024 * 1024,
        )
        self.key, self.certificate = store.ensure_identity(config)
        self.registry = store.registry
        self.events: queue.Queue[dict] = queue.Queue()
        self.stop_event = threading.Event()
        self.server: NodeServer | None = None
        self.discovery: DiscoveryService | None = None
        self.worker: threading.Thread | None = None
        self.running = False
        self.paused = False
        self.known: set[str] = set()
        self.last_attempt: dict[str, float] = {}
        self.last_scan = 0.0
        self.last_sync = ""
        self.last_cleanup = 0.0
        self.remote_lock = threading.Lock()
        self.active_remotes: set[RemotePeer] = set()
        self.text_queue: queue.Queue[str] = queue.Queue()
        self.text_worker: threading.Thread | None = None
        self.last_network_check = 0.0
        self.current_network = "offline"
        self.network_grace_until = 0.0
        self.retry_delays: dict[str, float] = {}

    def emit(self, kind: str, **values) -> None:
        self.events.put({"type": kind, "timestamp": time.time(), **values})

    def start(self) -> None:
        if self.running:
            return
        self.stop_event.clear()
        self.running = True
        self.worker = threading.Thread(target=self._loop, name="intranet-product", daemon=True)
        self.worker.start()
        self.text_worker = threading.Thread(target=self._text_loop, name="intranet-text", daemon=True)
        self.text_worker.start()
        self.emit("status", text="服务已启动")

    def _current_network(self) -> str:
        now = time.monotonic()
        if now - self.last_network_check >= 2:
            current = network_id()
            self.last_network_check = now
            if current == "offline" and self.current_network in self.config.trusted_networks and now < self.network_grace_until:
                current = self.current_network
            else:
                self.current_network = current
            if current in self.config.trusted_networks:
                self.network_grace_until = now + 5
        return self.current_network

    def _allowed(self) -> bool:
        allowed = self._current_network() in self.config.trusted_networks
        if not allowed:
            self.emit_throttled("network", f"当前网络未受信任：{self.current_network}")
        return allowed

    def emit_throttled(self, kind: str, text: str) -> None:
        now = time.monotonic()
        if now - getattr(self, "_last_notice", 0) > 15:
            self._last_notice = now
            self.emit(kind, text=text)

    def _broadcast(self) -> str:
        interface = primary_interface()
        if interface:
            try:
                return broadcast_for(interface["IPv4"], int(interface["Prefix"]))
            except (ValueError, KeyError, TypeError):
                pass
        return "255.255.255.255"

    def _start_io(self) -> None:
        if self.server:
            return
        self.registry = self.store.registry
        self.server = NodeServer(
            self.engine,
            self.key,
            self.certificate,
            self.store.peer_certificate,
            self.registry,
            port=self.config.tcp_port,
            on_text=lambda text: self.emit("text_received", text=text),
        )
        self.server.start()
        self.discovery = DiscoveryService(
            self.config.device_id,
            self.server.port,
            self.certificate,
            self.registry,
            self.config.discovery_port,
            self._broadcast(),
        )
        self.discovery.start()
        self.emit("status", text=f"TLS 服务已启动，端口 {self.server.port}")

    def _stop_io(self) -> None:
        if self.discovery:
            self.discovery.close()
            self.discovery = None
        if self.server:
            self.server.close()
            self.server = None
        self.known.clear()
        self.retry_delays.clear()

    def _peers(self) -> list[DiscoveredPeer]:
        result = []
        existing = set()
        if self.discovery:
            for peer in self.discovery.current_peers():
                endpoint = (peer.host, peer.port)
                if endpoint not in existing:
                    result.append(peer)
                    existing.add(endpoint)
        for value in self.config.static_peers:
            try:
                host, port = parse_peer(value)
            except ValueError:
                continue
            if (host, port) not in existing:
                result.append(DiscoveredPeer(f"static-{host}", host, port, time.monotonic()))
        return result

    def _connect(self, peer: DiscoveredPeer) -> RemotePeer:
        remote = RemotePeer(peer.host, peer.port, self.key, self.certificate, self.store.peer_certificate)
        with self.remote_lock:
            self.active_remotes.add(remote)
        if self.paused or self.stop_event.is_set():
            self._close_remote(remote)
            raise ConnectionError("同步已暂停或断开")
        return remote

    def _close_remote(self, remote: RemotePeer) -> None:
        try:
            remote.close()
        finally:
            with self.remote_lock:
                self.active_remotes.discard(remote)

    def _abort_transfers(self) -> None:
        with self.remote_lock:
            remotes = list(self.active_remotes)
        for remote in remotes:
            remote.close()

    def _sync(self, peer: DiscoveredPeer) -> bool:
        try:
            remote = self._connect(peer)
            try:
                stats = self.engine.sync_from(remote)
            finally:
                self._close_remote(remote)
            self.last_sync = time.strftime("%Y-%m-%d %H:%M:%S")
            if any(asdict(stats).values()):
                self.emit("sync", device=peer.device, stats=asdict(stats))
            return True
        except (OSError, ValueError, ConnectionError) as exc:
            self.emit_throttled("retry", f"{peer.device}：{exc}")
            return False

    def _loop(self) -> None:
        try:
            self.engine.scan()
            removed = self.engine.history.cleanup()
            if removed:
                self.emit("history_cleanup", text=f"已清理 {removed} 个历史文件", removed=removed)
        except (OSError, ValueError) as exc:
            self.emit("error", text=str(exc))
        self.last_cleanup = time.monotonic()
        while not self.stop_event.is_set():
            if time.monotonic() - self.last_cleanup > 86400:
                removed = self.engine.history.cleanup()
                self.last_cleanup = time.monotonic()
                if removed:
                    self.emit("history_cleanup", text=f"已清理 {removed} 个历史文件", removed=removed)
            if self.paused or not self._allowed():
                self._stop_io()
                if time.monotonic() - self.last_scan > 5:
                    try:
                        self.engine.scan()
                    except (OSError, ValueError) as exc:
                        self.emit_throttled("error", str(exc))
                    self.last_scan = time.monotonic()
                self.stop_event.wait(1)
                continue
            try:
                self._start_io()
                current = {peer.device for peer in self._peers()}
                for device in current - self.known:
                    self.emit("discovered", device=device)
                self.known = current
                for peer in self._peers():
                    now = time.monotonic()
                    delay = self.retry_delays.get(peer.device, 1)
                    if now - self.last_attempt.get(peer.device, 0) < delay:
                        continue
                    self.last_attempt[peer.device] = now
                    if self._sync(peer):
                        self.retry_delays.pop(peer.device, None)
                    else:
                        self.retry_delays[peer.device] = min(5, max(2, delay * 2))
            except (OSError, ValueError) as exc:
                self.emit_throttled("error", str(exc))
                self._stop_io()
            self.stop_event.wait(0.2)

    def check_connection(self) -> None:
        if not self.running:
            raise ValueError("请先重连")
        if self.paused or not self._allowed():
            raise ValueError("请先恢复同步并连接受信任网络")
        threading.Thread(target=self._check_connection, daemon=True).start()

    def _check_connection(self) -> None:
        peers = self._peers()
        if not peers:
            self.emit("connection", connected=False, text="尚未发现设备，请检查地址或网络")
            return
        last_error = ""
        for peer in peers:
            try:
                remote = self._connect(peer)
                try:
                    remote.ping()
                finally:
                    self._close_remote(remote)
                self.emit("connection", connected=True, device=peer.device, text=f"连接正常：{peer.device}")
                return
            except (OSError, ValueError, ConnectionError) as exc:
                last_error = str(exc)
        self.emit("connection", connected=False, text=f"连接失败：{last_error}")

    def send_text(self, text: str) -> None:
        if not text.strip():
            raise ValueError("请输入要传输的文字")
        if not self.running:
            raise ValueError("请先重连")
        if self.paused or not self._allowed():
            raise ValueError("请先恢复同步并连接受信任网络")
        self.text_queue.put(text)

    def _text_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                text = self.text_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            self._send_text(text)

    def _send_text(self, text: str) -> None:
        peers = self._peers()
        if not peers:
            self.emit("text_error", text="尚未发现可传输文字的设备")
            return
        last_error = ""
        for peer in peers:
            try:
                remote = self._connect(peer)
                try:
                    remote.send_text(text)
                finally:
                    self._close_remote(remote)
                self.emit("text_sent", text=text)
                return
            except (OSError, ValueError, ConnectionError) as exc:
                last_error = str(exc)
        self.emit("text_error", text=f"文字发送失败：{last_error}")

    def toggle_pause(self) -> None:
        self.paused = not self.paused
        if self.paused:
            self._stop_io()
            self._abort_transfers()
        self.emit("status", text="已暂停" if self.paused else "已恢复")

    def stop(self) -> None:
        if not self.running:
            return
        self.running = False
        self.stop_event.set()
        self._stop_io()
        self._abort_transfers()
        self.emit("status", text="服务已停止")

    def history_entries(self) -> list[dict]:
        return self.engine.history.entries()

    def restore(self, entry_id: str) -> Path:
        return self.engine.restore(entry_id)
