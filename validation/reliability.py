from __future__ import annotations

import json
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path

from intranet.config import AppConfig, ConfigStore
from intranet.engine import SyncEngine
from intranet.pairing import PairingManager
from intranet.security import certificate_expiry, create_identity, fingerprint


def main() -> None:
    root = (Path(__file__).resolve().parent.parent / ".validation-data" / "reliability").resolve()
    shutil.rmtree(root, ignore_errors=True)
    try:
        store = ConfigStore(root / "config-data")
        config = AppConfig(folder=str(root / "sync"))
        store.save(config)
        store.path.write_text("{broken", encoding="utf-8")
        damaged_config = store.path.read_bytes()
        try:
            store.load()
            raise AssertionError("损坏配置被静默接受")
        except ValueError:
            pass
        assert store.path.read_bytes() == damaged_config

        engine = SyncEngine(root / "sync", "reliability", root / "engine-data")
        (root / "sync" / "file.txt").write_text("content", encoding="utf-8")
        engine.scan()
        state_mtime = engine.state_path.stat().st_mtime_ns
        time.sleep(0.02)
        engine.scan()
        assert engine.state_path.stat().st_mtime_ns == state_mtime
        engine.state_path.write_text("{broken", encoding="utf-8")
        damaged_state = engine.state_path.read_bytes()
        try:
            engine.scan()
            raise AssertionError("损坏同步元数据被静默接受")
        except ValueError:
            pass
        assert engine.state_path.read_bytes() == damaged_state

        identity_store = ConfigStore(root / "identity-data")
        identity_store.ensure_identity(config)
        certificate_path = identity_store.identity_dir / "device-cert.pem"
        old_fingerprint = fingerprint(certificate_path.read_bytes())
        manager = PairingManager(identity_store, config, renew=True)
        assert fingerprint(certificate_path.read_bytes()) == old_fingerprint
        manager._commit_identity()
        assert fingerprint(certificate_path.read_bytes()) != old_fingerprint
        remaining = certificate_expiry(certificate_path) - datetime.now(timezone.utc)
        assert remaining.days >= 3649
        print(json.dumps({"config_fail_safe": True, "state_fail_safe": True, "unchanged_scan_skips_write": True, "certificate_renewal": True}, indent=2))
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
