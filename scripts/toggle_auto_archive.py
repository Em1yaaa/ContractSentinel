"""开关自动归档：`--on` 开、`--off` 关（默认关）。写进设置文件，重启组件后生效。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from sentinel import config  # noqa: E402


def main() -> int:
    want = "--on" in sys.argv
    settings = config.Settings.load()
    before = bool(settings.sync.archive_contracts)
    settings.sync.archive_contracts = want
    path = settings.save(config.SETTINGS_PATH)
    print(f"打开即自动归档：{before} → {want}（已写入 {path.name}）")
    print("面板上那个勾也要同步刷新——重启组件即可；或直接在面板里点一下。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
