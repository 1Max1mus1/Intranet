from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
import winreg
from pathlib import Path


def run(command: list[str]) -> None:
    subprocess.run(command, check=True, timeout=120)


def autostart_value():
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as key:
        try:
            return winreg.QueryValueEx(key, "Intranet")
        except FileNotFoundError:
            return None


def restore_autostart(value) -> None:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE) as key:
        if value is None:
            try:
                winreg.DeleteValue(key, "Intranet")
            except FileNotFoundError:
                pass
        else:
            winreg.SetValueEx(key, "Intranet", 0, value[1], value[0])


def main() -> None:
    project = Path(__file__).resolve().parent.parent
    setup = project / "dist" / "installer" / "IntranetSetup.exe"
    install = Path(os.environ["LOCALAPPDATA"]) / "Programs" / "Intranet"
    executable = install / "Intranet.exe"
    uninstaller = install / "unins000.exe"
    data = project / ".validation-data" / "installer-smoke-data"
    if not setup.is_file():
        raise FileNotFoundError(setup)
    if executable.exists():
        raise RuntimeError("已有安装包实例，跳过可能覆盖现有安装的测试")
    original_autostart = autostart_value()
    process = None
    shutil.rmtree(data, ignore_errors=True)
    try:
        run([str(setup), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"])
        if not executable.is_file():
            raise FileNotFoundError(executable)
        environment = os.environ.copy()
        environment["INTRANET_DATA_DIR"] = str(data)
        process = subprocess.Popen([str(executable)], cwd=project, env=environment)
        time.sleep(5)
        if process.poll() is not None:
            raise RuntimeError(f"打包程序提前退出：{process.returncode}")
        result = {"installer": True, "packaged_launch": True, "autostart_restored": False}
    finally:
        if process and process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
        if uninstaller.exists():
            run([str(uninstaller), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"])
        restore_autostart(original_autostart)
        shutil.rmtree(data, ignore_errors=True)
    result["autostart_restored"] = autostart_value() == original_autostart
    if not result["autostart_restored"]:
        raise AssertionError("自启动注册表未恢复")
    result["bytes"] = setup.stat().st_size
    result["sha256"] = hashlib.sha256(setup.read_bytes()).hexdigest()
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
