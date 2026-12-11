from __future__ import annotations

import json
import queue
import shutil
import time
from pathlib import Path
from unittest.mock import patch

from intranet.config import ConfigStore
from intranet.pairing import PairingManager
from intranet.service import IntranetService
from validation.connection_recovery import make_config, pair


def main() -> None:
    root = (Path(__file__).resolve().parent.parent / ".validation-data" / "pairing-robustness").resolve()
    shutil.rmtree(root, ignore_errors=True)
    service = None
    try:
        store_a, store_b, store_c = (ConfigStore(root / f"{device}-data") for device in ("A", "B", "C"))
        config_a = make_config(root, "A", 47921, 47931, 47922)
        config_b = make_config(root, "B", 47922, 47932, 47921)
        config_c = make_config(root, "C", 47923, 47933, 47921)
        pair(store_a, config_a, store_b, config_b)
        service = IntranetService(store_a, config_a)
        service.start()
        deadline = time.monotonic() + 5
        while service.server is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert service.server is not None
        host_done: queue.Queue = queue.Queue()
        join_done: queue.Queue = queue.Queue()
        with patch("intranet.security.secrets.randbelow", lambda maximum: 123456):
            PairingManager(store_a, config_a).offer(lambda code, port: None, lambda text: host_done.put(text))
            PairingManager(store_c, config_c).join("127.0.0.1:47921", "123456", lambda text: join_done.put(text))
            join_error = join_done.get(timeout=10)
            host_error = host_done.get(timeout=3)
        assert "端口" in host_error and "占用" in host_error, host_error
        assert "等待配对" in join_error, join_error
        service.stop()
        service = None
        store_d, store_e = (ConfigStore(root / f"{device}-data") for device in ("D", "E"))
        config_d = make_config(root, "D", 47924, 47934, 47925)
        config_e = make_config(root, "E", 47925, 47935, 47924)
        codes: queue.Queue = queue.Queue()
        done: queue.Queue = queue.Queue()
        PairingManager(store_d, config_d).offer(lambda code, port: codes.put(code), lambda text: done.put(text))
        code = codes.get(timeout=5)
        wrong_code = "000000" if code != "000000" else "000001"
        PairingManager(store_e, config_e).join("127.0.0.1:47924", wrong_code, lambda text: done.put(text))
        wrong_code_error = done.get(timeout=5)
        assert "配对认证失败" in wrong_code_error, wrong_code_error
        print(json.dumps({"occupied_port_error": host_error, "join_error": join_error, "wrong_code_error": wrong_code_error}, ensure_ascii=False, indent=2))
    finally:
        if service:
            service.stop()
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
