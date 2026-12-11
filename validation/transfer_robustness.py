from __future__ import annotations

import ctypes
import json
import os
import shutil
import tempfile
import time
from pathlib import Path

from intranet.engine import SyncEngine


def hold_destination(path: Path):
    if os.name != "nt":
        return None
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateFileW(str(path), 0x80000000, 0x1, None, 3, 0x80, None)
    if handle == -1:
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


def release(handle) -> None:
    if handle is not None:
        ctypes.windll.kernel32.CloseHandle(handle)


def main() -> None:
    root = Path(tempfile.mkdtemp(prefix="intranet-lock-", dir=Path(__file__).resolve().parent.parent / ".validation-data"))
    try:
        source = root / "source"
        target = root / "target"
        source.mkdir()
        target.mkdir()
        (source / "DP-Windows.zip").write_bytes(b"old" * 1000)
        a = SyncEngine(source, "A", root / "meta-A")
        b = SyncEngine(target, "B", root / "meta-B")
        b.sync_from(a)
        (source / "DP-Windows.zip").write_bytes(b"new" * 2000)
        a.scan()
        handle = hold_destination(target / "DP-Windows.zip")
        try:
            try:
                b.sync_from(a)
            except PermissionError as exc:
                assert "占用" in str(exc), str(exc)
            else:
                raise AssertionError("锁定目标文件时同步没有报错")
            assert b.history.entries() == [], "失败重试不应提前写入历史"
            assert not list(target.glob("*冲突*")), "失败重试不应提前创建冲突副本"
            assert list(target.glob(".intranet-spike-*.part")), "失败后应保留断点文件"
        finally:
            release(handle)
        stats = b.sync_from(a)
        assert (target / "DP-Windows.zip").read_bytes() == b"new" * 2000
        assert stats.resumed_bytes > 0
        assert len(b.history.entries()) == 1, "成功覆盖后应只保留一份历史"
        assert not list(target.glob("*冲突*")), "普通覆盖不应创建冲突副本"
        assert not list(target.glob(".intranet-spike-old-*")), "临时备份没有清理"
        # 删除被占用文件：失败时不能提前写历史，解锁后只能留一份历史
        source2 = root / "source2"
        target2 = root / "target2"
        source2.mkdir()
        target2.mkdir()
        (source2 / "locked-delete.txt").write_text("delete me", encoding="utf-8")
        a2 = SyncEngine(source2, "A", root / "meta-A2")
        b2 = SyncEngine(target2, "B", root / "meta-B2")
        b2.sync_from(a2)
        (source2 / "locked-delete.txt").unlink()
        a2.scan()
        handle = hold_destination(target2 / "locked-delete.txt")
        try:
            try:
                b2.sync_from(a2)
            except PermissionError:
                pass
            else:
                raise AssertionError("锁定文件删除时同步没有报错")
            assert b2.history.entries() == [], "删除失败不应提前写历史"
            assert (target2 / "locked-delete.txt").exists()
        finally:
            release(handle)
        b2.sync_from(a2)
        assert not (target2 / "locked-delete.txt").exists()
        assert len(b2.history.entries()) == 1, "删除成功后应只留一份历史"
        # 大文件稳定窗口：写入中的文件不应进入 manifest
        settle_root = root / "settle"
        settle_sync = settle_root / "sync"
        settle_sync.mkdir(parents=True)
        (settle_sync / "large.bin").write_bytes(b"a" * 2048)
        settle_engine = SyncEngine(settle_sync, "settle", settle_root / "meta", settle_seconds=0.5, settle_min_bytes=1024)
        assert settle_engine.manifest() == [], "首次扫描应隐藏未稳定文件"
        time.sleep(0.6)
        assert [item["path"] for item in settle_engine.manifest()] == ["large.bin"]
        (settle_sync / "large.bin").write_bytes(b"b" * 4096)
        assert settle_engine.manifest() == [], "修改后的文件应重新等待稳定"
        time.sleep(0.6)
        assert settle_engine.manifest()[0]["size"] == 4096
        print(json.dumps({"status": "pass", "resumed_bytes": stats.resumed_bytes, "history_entries": len(b.history.entries()), "delete_history_entries": len(b2.history.entries()), "settle": "pass"}, ensure_ascii=False))
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
