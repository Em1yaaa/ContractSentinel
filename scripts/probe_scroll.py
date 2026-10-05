"""自检：合成滚轮到底有没有让文档滚动？（不依赖组件，直接量内容位移）

用法：
  .venv\\Scripts\\python.exe scripts\\probe_scroll.py --x 900 --y 1200 --notches -4
  .venv\\Scripts\\python.exe scripts\\probe_scroll.py --x 900 --y 1200 --notches -4 --method post
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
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

from sentinel import capture, winapi  # noqa: E402
from sentinel.anchor import estimate_horizontal_shift, estimate_vertical_shift, frame_profile  # noqa: E402
from sentinel.dpi import DisplayManager  # noqa: E402

user32 = ctypes.WinDLL("user32", use_last_error=True)
DisplayManager(None)

WM_MOUSEWHEEL = 0x020A
WM_MOUSEHWHEEL = 0x020E
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
WHEEL_DELTA = 120


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long), ("mouseData", ctypes.c_ulong),
                ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


class INPUT(ctypes.Structure):
    class _I(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT)]
    _anonymous_ = ("u",)
    _fields_ = [("type", ctypes.c_ulong), ("u", _I)]


def sendinput_wheel(notches: int, horizontal: bool = False) -> None:
    flags = MOUSEEVENTF_HWHEEL if horizontal else MOUSEEVENTF_WHEEL
    inp = INPUT(type=0)
    inp.mi = MOUSEINPUT(0, 0, ctypes.c_ulong((notches * WHEEL_DELTA) & 0xFFFFFFFF), flags, 0, None)
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def post_wheel(x: int, y: int, notches: int, horizontal: bool = False) -> None:
    hwnd = winapi.window_from_point(x, y)
    msg = WM_MOUSEHWHEEL if horizontal else WM_MOUSEWHEEL
    wparam = ((notches * WHEEL_DELTA) & 0xFFFF) << 16
    lparam = ((y & 0xFFFF) << 16) | (x & 0xFFFF)
    user32.PostMessageW(wt.HWND(hwnd), msg, wt.WPARAM(wparam), wt.LPARAM(lparam))
    print(f"  PostMessage → hwnd={hwnd} class={winapi.class_name(hwnd)}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--x", type=int, default=900)
    parser.add_argument("--y", type=int, default=1200)
    parser.add_argument("--notches", type=int, default=-4)
    parser.add_argument("--method", choices=("sendinput", "post"), default="sendinput")
    parser.add_argument("--shift", action="store_true")
    args = parser.parse_args()

    target = next((w for w in winapi.enum_windows() if "wps" in w.process.lower()), None)
    if target is None:
        print("[fail] 找不到 WPS 窗口")
        return 2
    info = winapi.window_info(target.hwnd)
    y0, x0 = info.client_origin[1], info.client_origin[0]
    rect = (x0, y0, min(info.client_size[0], 1200), min(info.client_size[1], 800))
    print(f"采集区 {rect}（客户区 {info.client_origin} {info.client_size}）")

    user32.SetCursorPos(args.x, args.y)
    time.sleep(0.3)
    before = frame_profile(capture.capture_rect(*rect))
    user32.SetCursorPos(args.x, args.y)
    time.sleep(0.2)

    if args.method == "post":
        post_wheel(args.x, args.y, args.notches, horizontal=args.shift)
    else:
        sendinput_wheel(args.notches, horizontal=args.shift)
    time.sleep(1.2)
    after = frame_profile(capture.capture_rect(*rect))

    dy, sy = estimate_vertical_shift(before, after)
    dx, sx = estimate_horizontal_shift(before, after)
    print(f"位移估计：纵向 {dy:+.1f} 剖面行（分 {sy:.2f}）、横向 {dx:+.1f} 剖面列（分 {sx:.2f}）")
    if abs(dy) < 0.6 and abs(dx) < 0.6:
        print("→ 内容基本没动：这次合成滚动**没有生效**")
        return 1
    print("→ 内容确实移动了")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
