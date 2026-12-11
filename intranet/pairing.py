from __future__ import annotations

import hashlib
import hmac
import os
import shutil
import socket
import threading
import time
from collections.abc import Callable

from .config import AppConfig, ConfigStore
from .security import create_identity
from .network import receive_json, send_json


def pair_auth(code: str, *parts: str) -> str:
    digest = hmac.new(code.encode("ascii"), digestmod=hashlib.sha256)
    for part in parts:
        payload = part.encode("utf-8")
        digest.update(len(payload).to_bytes(4, "big"))
        digest.update(payload)
    return digest.hexdigest()


def parse_peer(value: str) -> tuple[str, int]:
    host, separator, port = value.rpartition(":")
    if not separator or not host:
        raise ValueError("对端地址应为 IP:端口")
    port_number = int(port)
    if not 1 <= port_number <= 65535:
        raise ValueError("端口无效")
    return host.strip("[]"), port_number


class PairingManager:
    def __init__(self, store: ConfigStore, config: AppConfig, renew: bool = False):
        self.store = store
        self.config = config
        self.renewed = renew and (store.identity_dir / "device-cert.pem").exists()
        self.next_identity = store.identity_dir / "next"
        self.original_peer = store.peer_certificate.read_bytes() if store.peer_certificate.exists() else None
        self.original_static_peers = list(config.static_peers)
        self.original_peer_address = config.peer_address
        if self.renewed:
            self.original_key = (store.identity_dir / "device-key.pem").read_bytes()
            self.original_certificate = (store.identity_dir / "device-cert.pem").read_bytes()
            shutil.rmtree(self.next_identity, ignore_errors=True)
            self.key, self.certificate = create_identity(self.next_identity, config.device_name or config.device_id)
        else:
            self.key, self.certificate = store.ensure_identity(config)

    def _commit_identity(self) -> None:
        if not self.renewed:
            return
        try:
            os.replace(self.key, self.store.identity_dir / "device-key.pem")
            os.replace(self.certificate, self.store.identity_dir / "device-cert.pem")
        except OSError:
            (self.store.identity_dir / "device-key.pem").write_bytes(self.original_key)
            (self.store.identity_dir / "device-cert.pem").write_bytes(self.original_certificate)
            raise
        shutil.rmtree(self.next_identity, ignore_errors=True)

    def _rollback_pair(self) -> None:
        if self.renewed:
            (self.store.identity_dir / "device-key.pem").write_bytes(self.original_key)
            (self.store.identity_dir / "device-cert.pem").write_bytes(self.original_certificate)
        if self.original_peer is None:
            self.store.peer_certificate.unlink(missing_ok=True)
        else:
            self.store.peer_certificate.write_bytes(self.original_peer)
        self.config.static_peers = self.original_static_peers
        self.config.peer_address = self.original_peer_address
        self.store.save(self.config)

    def offer(self, on_code: Callable[[str, int], None], on_done: Callable[[str], None]) -> None:
        threading.Thread(target=self._offer, args=(on_code, on_done), daemon=True).start()

    def _offer(self, on_code, on_done) -> None:
        registry = self.store.registry
        code = registry.issue_code(ttl_seconds=300)
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("0.0.0.0", self.config.tcp_port))
            listener.listen(1)
            listener.settimeout(300)
            port = listener.getsockname()[1]
            on_code(code, port)
            connection, address = listener.accept()
            connection.settimeout(10)
            with connection:
                try:
                    message = receive_json(connection)
                    nonce = str(message["nonce"])
                    peer_certificate = str(message["certificate"]).encode("utf-8")
                    expected = pair_auth(code, "client", nonce, peer_certificate.decode("utf-8"))
                    if message.get("type") != "pair" or not hmac.compare_digest(expected, message.get("auth", "")):
                        raise PermissionError("配对认证失败")
                    peer_port = int(message.get("port", self.config.tcp_port))
                    if not 1 <= peer_port <= 65535:
                        raise ValueError("对端端口无效")
                    certificate = self.certificate.read_bytes()
                    response_auth = pair_auth(code, "server", nonce, peer_certificate.decode("utf-8"), certificate.decode("utf-8"))
                    send_json(connection, {"type": "paired", "certificate": certificate.decode("utf-8"), "auth": response_auth})
                    commit = receive_json(connection)
                    commit_auth = pair_auth(code, "commit", nonce, peer_certificate.decode("utf-8"), certificate.decode("utf-8"))
                    if commit.get("type") != "pair_commit" or not hmac.compare_digest(commit.get("auth", ""), commit_auth):
                        raise PermissionError("配对提交认证失败")
                    registry.pair(code, peer_certificate)
                    self.store.peer_certificate.write_bytes(peer_certificate)
                    self.config.static_peers = [f"{address[0]}:{peer_port}"]
                    self.config.peer_address = f"{address[0]}:{peer_port}"
                    self.store.save(self.config)
                    self._commit_identity()
                    send_json(connection, {"type": "pair_result", "status": "ok"})
                except Exception as exc:
                    try:
                        send_json(connection, {"type": "pair_error", "message": str(exc)})
                    except (OSError, ValueError):
                        pass
                    raise
            outcome = f"已与 {address[0]} 配对"
        except OSError as exc:
            self._rollback_pair()
            if getattr(exc, "winerror", None) == 10048:
                outcome = "配对失败：配对端口被占用，请先断开同步后重试"
            else:
                outcome = f"配对失败：{exc}"
        except Exception as exc:
            self._rollback_pair()
            outcome = f"配对失败：{exc}"
        finally:
            listener.close()
        on_done(outcome)

    def join(self, peer: str, code: str, on_done: Callable[[str], None]) -> None:
        threading.Thread(target=self._join, args=(peer, code, on_done), daemon=True).start()

    def _join(self, peer: str, code: str, on_done) -> None:
        try:
            host, port = parse_peer(peer)
            nonce = hashlib.sha256(f"{time.time_ns()}:{self.config.device_id}".encode()).hexdigest()
            certificate = self.certificate.read_bytes()
            with socket.create_connection((host, port), timeout=10) as connection:
                auth = pair_auth(code, "client", nonce, certificate.decode("utf-8"))
                send_json(connection, {"type": "pair", "nonce": nonce, "certificate": certificate.decode("utf-8"), "port": self.config.tcp_port, "auth": auth})
                try:
                    response = receive_json(connection)
                except (ConnectionError, ValueError) as exc:
                    raise ConnectionError("对端未返回有效配对响应") from exc
                if response.get("type") == "pair_error":
                    raise PermissionError(str(response.get("message", "对端拒绝配对")))
                peer_certificate = str(response["certificate"]).encode("utf-8")
                expected = pair_auth(code, "server", nonce, certificate.decode("utf-8"), peer_certificate.decode("utf-8"))
                if response.get("type") != "paired" or not hmac.compare_digest(expected, response.get("auth", "")):
                    raise PermissionError("对端配对认证失败")
                self.store.registry.register(peer_certificate)
                self.store.peer_certificate.write_bytes(peer_certificate)
                self.config.static_peers = [f"{host}:{port}"]
                self.config.peer_address = f"{host}:{port}"
                self.store.save(self.config)
                self._commit_identity()
                commit_auth = pair_auth(code, "commit", nonce, certificate.decode("utf-8"), peer_certificate.decode("utf-8"))
                send_json(connection, {"type": "pair_commit", "auth": commit_auth})
                try:
                    final = receive_json(connection)
                except (ConnectionError, ValueError) as exc:
                    raise ConnectionError("对端未确认配对提交") from exc
                if final.get("type") == "pair_error":
                    raise PermissionError(str(final.get("message", "对端提交配对失败")))
                if final.get("type") != "pair_result" or final.get("status") != "ok":
                    raise ValueError("配对提交失败")
            outcome = "配对成功"
        except (ConnectionResetError, ConnectionError):
            self._rollback_pair()
            outcome = "配对失败：对端关闭了连接，请确认对方正在等待配对，并在两端重新生成配对码后重试"
        except Exception as exc:
            self._rollback_pair()
            outcome = f"配对失败：{exc}"
        on_done(outcome)
