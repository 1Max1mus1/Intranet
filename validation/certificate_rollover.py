from __future__ import annotations

import json
import queue
import shutil
from pathlib import Path

from intranet.config import ConfigStore
from intranet.pairing import PairingManager
from intranet.security import fingerprint
from intranet.service import IntranetService
from validation.connection_recovery import make_config, pair, wait_connection


def certificate_pair(store_a: ConfigStore, store_b: ConfigStore) -> bool:
    own_a = store_a.identity_dir / "device-cert.pem"
    own_b = store_b.identity_dir / "device-cert.pem"
    return fingerprint(own_a.read_bytes()) == fingerprint(store_b.peer_certificate.read_bytes()) and fingerprint(own_b.read_bytes()) == fingerprint(store_a.peer_certificate.read_bytes())


def renew_pair(store_a: ConfigStore, config_a, store_b: ConfigStore, config_b) -> None:
    codes: queue.Queue = queue.Queue()
    done: queue.Queue = queue.Queue()
    PairingManager(store_a, config_a, renew=True).offer(lambda code, port: codes.put(code), lambda text: done.put(text))
    code = codes.get(timeout=5)
    PairingManager(store_b, config_b, renew=True).join("127.0.0.1:47961", code, lambda text: done.put(text))
    outcomes = [done.get(timeout=10), done.get(timeout=10)]
    assert all(text == "配对成功" or text.startswith("已与") for text in outcomes), outcomes


def main() -> None:
    root = (Path(__file__).resolve().parent.parent / ".validation-data" / "certificate-rollover").resolve()
    shutil.rmtree(root, ignore_errors=True)
    services = []
    try:
        store_a, store_b = (ConfigStore(root / f"{device}-data") for device in ("A", "B"))
        config_a = make_config(root, "A", 47961, 47971, 47962)
        config_b = make_config(root, "B", 47962, 47972, 47961)
        pair(store_a, config_a, store_b, config_b)
        assert certificate_pair(store_a, store_b)
        original_a = (store_a.identity_dir / "device-cert.pem").read_bytes()
        PairingManager(store_a, config_a, renew=True)
        assert (store_a.identity_dir / "device-cert.pem").read_bytes() == original_a, "未完成配对就替换正式证书"
        assert certificate_pair(store_a, store_b), "取消换证后原配对证书不再匹配"
        renew_pair(store_a, config_a, store_b, config_b)
        assert certificate_pair(store_a, store_b), "成功换证后两端证书不匹配"
        a = IntranetService(store_a, config_a)
        b = IntranetService(store_b, config_b)
        services.extend((a, b))
        a.start()
        b.start()
        b.check_connection()
        assert wait_connection(b)["connected"]
        print(json.dumps({"cancel_preserves_identity": True, "renewed_pair_tls": True}, indent=2))
    except AssertionError:
        raise
    finally:
        for service in services:
            service.stop()
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
