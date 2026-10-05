"""发真实鼠标滚轮（SendInput），验证"上下滑动"时标注是否还准。

用法：
  .venv\\Scripts\\python.exe scripts\\scroll_wheel.py --x 900 --y 1200 --notches -5   # 负数=向下滚
  .venv\\Scripts\\python.exe scripts\\scroll_wheel.py --x 900 --y 1200 --notches 5    # 正数=向上滚
"""

from __future__ import annotations

import argparse
import ctypes
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

user32 = ctypes.WinDLL("user32", use_last_error=True)

from sentinel.dpi import DisplayManager  # noqa: E402

DisplayManager(None)                     # 不感知 DPI 的话坐标会被缩放

MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
WHEEL_DELTA = 120
KEYEVENTF_KEYUP = 0x0002
VK_SHIFT = 0x10


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long), ("mouseData", ctypes.c_ulong),
                ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


class INPUT(ctypes.Structure):
    class _I(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT)]
    _anonymous_ = ("u",)
    _fields_ = [("type", ctypes.c_ulong), ("u", _I)]


def wheel(notches: int, horizontal: bool = False, shift: bool = False) -> None:
    if shift:
        user32.keybd_event(VK_SHIFT, 0, 0, 0)
    flags = MOUSEEVENTF_HWHEEL if horizontal else MOUSEEVENTF_WHEEL
    inp = INPUT(type=0)
    inp.mi = MOUSEINPUT(0, 0, ctypes.c_ulong((notches * WHEEL_DELTA) & 0xFFFFFFFF),
                        flags, 0, None)
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
    if shift:
        user32.keybd_event(VK_SHIFT, 0, KEYEVENTF_KEYUP, 0)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--x", type=int, default=900)
    parser.add_argument("--y", type=int, default=1200)
    parser.add_argument("--notches", type=int, default=-3, help="负数向下/向右、正数向上/向左")
    parser.add_argument("--steps", type=int, default=3, help="分几步发（模拟连续滑动）")
    parser.add_argument("--gap", type=float, default=0.12)
    parser.add_argument("--horizontal", action="store_true", help="左右滚动（HWHEEL）")
    parser.add_argument("--shift", action="store_true", help="按住 Shift 滚（WPS 里=左右滚动）")
    args = parser.parse_args()

    user32.SetCursorPos(args.x, args.y)
    time.sleep(0.2)
    per = args.notches / max(1, args.steps)
    for _ in range(args.steps):
        wheel(int(round(per)), horizontal=args.horizontal, shift=args.shift)
        time.sleep(args.gap)
    axis = "左右" if (args.horizontal or args.shift) else "上下"
    print(f"已在 ({args.x},{args.y}) {axis}滚动 {args.notches} 格（分 {args.steps} 次）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
