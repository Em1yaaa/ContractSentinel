"""在指定位置发一次真实鼠标点击（走 SendInput，会被低级鼠标钩子看到）。

用法：
  .venv\\Scripts\\python.exe scripts\\click_at.py --x 800 --y 500 --right
  .venv\\Scripts\\python.exe scripts\\click_at.py --to-hit storage/qa/last_hits.json --index 0 --left
"""

from __future__ import annotations

import argparse
import ctypes
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

user32 = ctypes.WinDLL("user32", use_last_error=True)

from sentinel.dpi import DisplayManager  # noqa: E402  （导入即声明 Per-Monitor DPI 感知）

DisplayManager(None)                     # 不感知 DPI 的话 SetCursorPos 会被系统按 1.5 倍缩放

MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long), ("mouseData", ctypes.c_ulong),
                ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


class INPUT(ctypes.Structure):
    class _I(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT)]
    _anonymous_ = ("u",)
    _fields_ = [("type", ctypes.c_ulong), ("u", _I)]


def send(flags: int) -> None:
    inp = INPUT(type=0)
    inp.mi = MOUSEINPUT(0, 0, 0, flags, 0, None)
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def _freshest_hits(path: Path) -> list[dict]:
    """取"最新的一份框位置"。

    `last_hits.json` 只在**重新分析**时写；窗口移动/滚动后框会实时跟随，
    最新位置写在 `last_follow.json` 里。测试如果只读前者，就会点到旧位置上去。
    """
    follow = path.with_name("last_follow.json")
    best = path
    try:
        if follow.exists() and follow.stat().st_mtime > path.stat().st_mtime:
            best = follow
    except OSError:
        pass
    return json.loads(best.read_text(encoding="utf-8")).get("hits", [])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--x", type=int, default=None)
    parser.add_argument("--y", type=int, default=None)
    parser.add_argument("--to-hit", default="")
    parser.add_argument("--index", type=int, default=0)
    parser.add_argument("--right", action="store_true")
    parser.add_argument("--left", action="store_true")
    parser.add_argument("--move", action="store_true", help="只把鼠标移过去（用于验证悬停气泡）")
    args = parser.parse_args()

    x, y = args.x, args.y
    if args.to_hit:
        path = Path(args.to_hit)
        if not path.is_absolute():
            path = ROOT / path
        hits = _freshest_hits(path)
        if not hits:
            print("[fatal] last_hits.json 里没有命中")
            return 2
        idx = min(args.index, len(hits) - 1)
        rect = hits[idx]["rect"]
        x = (rect[0] + rect[2]) // 2
        y = (rect[1] + rect[3]) // 2
        print(f"命中 #{idx}：{hits[idx]['risk_name']} 框={rect} → 点击 ({x},{y})")
    if x is None or y is None:
        print("[fatal] 需要 --x/--y 或 --to-hit")
        return 2

    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.15)
    if args.move:
        print(f"已移动鼠标到 ({x},{y})")
        return 0
    if args.right:
        send(MOUSEEVENTF_RIGHTDOWN)
        time.sleep(0.03)
        send(MOUSEEVENTF_RIGHTUP)
        print(f"已右键 ({x},{y})")
    elif args.left:
        send(MOUSEEVENTF_LEFTDOWN)
        time.sleep(0.03)
        send(MOUSEEVENTF_LEFTUP)
        print(f"已左键 ({x},{y})")
    else:
        print("[fatal] 需要 --left 或 --right")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
