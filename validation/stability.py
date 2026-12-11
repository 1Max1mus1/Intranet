from __future__ import annotations

import json
import queue
import shutil
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from intranet.config import ConfigStore, ipv4_summary, network_id
from intranet.service import IntranetService
from validation.connection_recovery import make_config, pair, wait_connection
from validation.product_smoke import wait_for, wait_text


def check_hidden_subprocesses() -> None:
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        if command[0] == "netsh":
            return SimpleNamespace(stdout="    SSID                   : TestNetwork\n")
        return SimpleNamespace(stdout=json.dumps({"InterfaceAlias": "WLAN", "IPv4": "192.0.2.1", "Prefix": 24, "Gateway": "192.0.2.254"}))

    with patch("intranet.config.subprocess.run", side_effect=fake_run):
        assert network_id() == "wifi:TestNetwork"
        assert ipv4_summary()["interfaces"][0]["IPv4"] == "192.0.2.1"
    for command, kwargs in calls:
        flags = kwargs.get("creationflags", 0)
        assert flags & subprocess.CREATE_NO_WINDOW, f"命令可能弹出控制台：{command}"
        startup = kwargs.get("startupinfo")
        assert startup and startup.dwFlags & subprocess.STARTF_USESHOWWINDOW


def check_transient_network() -> None:
    root = (Path(__file__).resolve().parent.parent / ".validation-data" / "stability").resolve()
    shutil.rmtree(root, ignore_errors=True)
    services = []
    try:
        store_a, store_b = (ConfigStore(root / f"{device}-data") for device in ("A", "B"))
        config_a = make_config(root, "A", 47941, 47951, 47942)
        config_b = make_config(root, "B", 47942, 47952, 47941)
        pair(store_a, config_a, store_b, config_b)
        a = IntranetService(store_a, config_a)
        b = IntranetService(store_b, config_b)
        services.extend((a, b))
        a.start()
        b.start()
        deadline = time.monotonic() + 5
        while (a.server is None or b.server is None) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert a.server is not None and b.server is not None
        trusted = config_a.trusted_networks[0]
        injected = threading.Event()

        def one_offline_reading():
            if threading.current_thread().ident == a.worker.ident and not injected.is_set():
                injected.set()
                return "offline"
            return trusted

        with patch("intranet.service.network_id", side_effect=one_offline_reading):
            deadline = time.monotonic() + 3
            while not injected.is_set() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert injected.is_set()
            time.sleep(0.5)
            assert a.server is not None, "单次网络探测失败导致连接被断开"
        for index in range(10):
            checker = a if index % 2 == 0 else b
            checker.check_connection()
            wait_connection(checker)
        for index in range(10):
            a.send_text(f"stable-A-{index}")
            assert wait_text(b) == f"stable-A-{index}"
            b.send_text(f"stable-B-{index}")
            assert wait_text(a) == f"stable-B-{index}"
        for index in range(5):
            (root / "A" / f"stress-A-{index}.txt").write_text(str(index), encoding="utf-8")
            wait_for(root / "B" / f"stress-A-{index}.txt")
            (root / "B" / f"stress-B-{index}.txt").write_text(str(index), encoding="utf-8")
            wait_for(root / "A" / f"stress-B-{index}.txt")
        return {"connection_checks": 10, "ordered_messages": 20, "bidirectional_files": 10}
    finally:
        for service in services:
            service.stop()
        shutil.rmtree(root, ignore_errors=True)


def main() -> None:
    results = {}
    failures = []
    for name, function in (("hidden_subprocesses", check_hidden_subprocesses), ("transient_network", check_transient_network)):
        try:
            value = function()
            results[name] = value if value is not None else True
        except Exception as exc:
            results[name] = str(exc)
            failures.append(name)
    print(json.dumps(results, ensure_ascii=False, indent=2))
    if failures:
        raise AssertionError(f"稳定性回归失败：{failures}")


if __name__ == "__main__":
    main()
