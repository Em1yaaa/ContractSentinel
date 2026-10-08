"""Launch the GUI independently of a console and surface startup failures."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    log = ROOT / "logs" / "component-runtime.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    python = Path(sys.executable).with_name("pythonw.exe")
    command = [str(python), "-X", "utf8", str(ROOT / "scripts" / "demo_overlay.py"),
               "--log-file", str(log), *sys.argv[1:]]
    error_path = ROOT / "logs" / "startup-error.log"
    try:
        with error_path.open("w", encoding="utf-8") as error:
            process = subprocess.Popen(command, cwd=ROOT, stdout=subprocess.DEVNULL,
                                       stderr=error, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
        try:
            code = process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            return 0  # Child continues independently of this launcher/console.
        if code == 0:
            return 0
        message = f"组件启动失败（退出码 {code}）。\n请查看：\n{log}\n{error_path}"
    except Exception as exc:
        message = f"组件未能启动：{type(exc).__name__}\n请检查 .venv 环境及文件权限。"
    from PySide6.QtWidgets import QApplication, QMessageBox
    app = QApplication.instance() or QApplication([])
    QMessageBox.critical(None, "ContractSentinel 启动失败", message)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
