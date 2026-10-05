"""把鼠标移到指定屏幕物理坐标（QA/演示用：验证"悬停才显示卡片"）。

用法：
  .venv\\Scripts\\python.exe scripts\\move_cursor.py --x 800 --y 1000
  .venv\\Scripts\\python.exe scripts\\move_cursor.py --to-hit storage/qa/last_hits.json --index 0
"""

from __future__ import annotations

import argparse
import ctypes
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from sentinel.dpi import enable_per_monitor_v2  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--x", type=int, default=None)
    parser.add_argument("--y", type=int, default=None)
    parser.add_argument("--to-hit", default="", help="从 last_hits.json 里取第 N 个命中的框中心")
    parser.add_argument("--index", type=int, default=0)
    args = parser.parse_args()

    awareness = enable_per_monitor_v2()
    x, y = args.x, args.y
    if args.to_hit:
        path = Path(args.to_hit)
        if not path.is_absolute():
            path = ROOT / path
        data = json.loads(path.read_text(encoding="utf-8"))
        hits = data.get("hits", [])
        if not hits:
            print("[fatal] last_hits.json 里没有命中")
            return 2
        rect = hits[min(args.index, len(hits) - 1)]["rect"]
        x = (rect[0] + rect[2]) // 2
        y = (rect[1] + rect[3]) // 2
        print(f"命中 #{args.index}：{hits[args.index]['risk_name']} 框={rect} → 中心 ({x},{y})")
    if x is None or y is None:
        print("[fatal] 需要 --x/--y 或 --to-hit")
        return 2

    if not ctypes.windll.user32.SetCursorPos(int(x), int(y)):
        print("[fatal] SetCursorPos 失败")
        return 3
    print(f"鼠标已移动到 ({x},{y})（DPI 感知方式：{awareness}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
