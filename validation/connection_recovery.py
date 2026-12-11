from __future__ import annotations

import json
import queue
import shutil
import time
from pathlib import Path

from intranet.config import AppConfig, ConfigStore, network_id
from intranet.pairing import PairingManager
from intranet.service import IntranetService


def make_config(root: Path, device: str, tcp_port: int, discovery_port: int, peer_port: int) -> AppConfig:
    return AppConfig(
        device_id=device,
        device_name=device,
        folder=str(root / device),
        tcp_port=tcp_port,
        discovery_port=discovery_port,
        static_peers=[f"127.0.0.1:{peer_port}"],
        trusted_networks=[network_id()],
        setup_complete=True,
    )


def pair(host_store: ConfigStore, host_config: AppConfig, join_store: ConfigStore, join_config: AppConfig) -> None:
    codes: queue.Queue = queue.Queue()
    done: queue.Queue = queue.Queue()
    PairingManager(host_store, host_config).offer(lambda code, port: codes.put(code), lambda text: done.put(text))
    code = codes.get(timeout=10)
    PairingManager(join_store, join_config).join(
        f"127.0.0.1:{host_config.tcp_port}", code, lambda text: done.put(text)
    )
    outcomes = [done.get(timeout=15), done.get(timeout=15)]
    assert all(text == "配对成功" or text.startswith("已与") for text in outcomes), outcomes


def wait_for(path: Path, timeout: float = 6) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not path.exists():
        time.sleep(0.1)
    if not path.exists():
        raise AssertionError("更换设备并恢复后，新设备 C 无法同步到旧设备 A")


def wait_connection(service: IntranetService) -> dict:
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        try:
            event = service.events.get(timeout=0.1)
        except queue.Empty:
            continue
        if event["type"] == "connection":
            assert event["connected"], event
            return event
    raise AssertionError("连接检查未返回结果")


def main() -> None:
    root = (Path(__file__).resolve().parent.parent / ".validation-data" / "connection-recovery").resolve()
    shutil.rmtree(root, ignore_errors=True)
    services: list[IntranetService] = []
    try:
        store_a, store_b, store_c = (ConfigStore(root / f"{device}-data") for device in ("A", "B", "C"))
        config_a = make_config(root, "A", 47901, 47911, 47902)
        config_b = make_config(root, "B", 47902, 47912, 47901)
        config_c = make_config(root, "C", 47903, 47913, 47901)
        pair(store_a, config_a, store_b, config_b)
        a = IntranetService(store_a, config_a)
        b = IntranetService(store_b, config_b)
        services.extend((a, b))
        a.start()
        b.start()
        b.stop()
        services.remove(b)
        a.toggle_pause()
        deadline = time.monotonic() + 5
        while a.server is not None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert a.server is None
        pair(store_a, config_a, store_c, config_c)
        a.toggle_pause()
        c = IntranetService(store_c, config_c)
        services.append(c)
        c.start()
        (root / "C" / "from-new-device.txt").write_text("new peer", encoding="utf-8")
        wait_for(root / "A" / "from-new-device.txt")
        c.check_connection()
        connection = wait_connection(c)
        print(json.dumps({"replacement_peer_sync": True, "connection_check": connection["connected"]}, ensure_ascii=False, indent=2))
    finally:
        for service in services:
            service.stop()
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
