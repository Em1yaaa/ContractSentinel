"""移动窗口（QA/演示用：验证"标注跟随窗口移动"）。

用法：
  .venv\\Scripts\\python.exe scripts\\move_window.py --process wps.exe --dx 300 --dy 150
  .venv\\Scripts\\python.exe scripts\\move_window.py --process wps.exe --dx -300 --dy -150   # 移回去
"""

from __future__ import annotations

import argparse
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

import win32con  # noqa: E402
import win32gui  # noqa: E402

from sentinel import winapi  # noqa: E402
from sentinel.dpi import DisplayManager  # noqa: E402

DisplayManager(None)   # 不声明 DPI 感知的话，--dx/--dy 会被系统按缩放倍数放大（实测 1.5 倍）

SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004
SWP_SHOWWINDOW = 0x0040


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--process", default="wps.exe")
    parser.add_argument("--title", default="")
    parser.add_argument("--dx", type=int, default=0)
    parser.add_argument("--dy", type=int, default=0)
    args = parser.parse_args()

    targets = [
        w for w in winapi.enum_windows(include_minimized=False)
        if w.process.lower() == args.process.lower() and (not args.title or args.title in w.title)
    ]
    if not targets:
        print(f"[fatal] 找不到 {args.process} 的窗口")
        return 2
    # 优先移动**前台**窗口（WPS 有多个顶层窗口，随便挑一个会移错对象）
    fg = winapi.foreground_info()
    win = targets[0]
    if fg is not None:
        same = [w for w in targets if w.hwnd == fg.hwnd]
        if same:
            win = same[0]
        else:
            print(f"[warn] 前台窗口是 {fg.process}（不是 {args.process}），将移动枚举到的第一个匹配窗口")
    l, t, r, b = win.bounds
    new_left, new_top = l + args.dx, t + args.dy
    win32gui.SetWindowPos(
        win.hwnd, 0, new_left, new_top, 0, 0,
        SWP_NOSIZE | SWP_NOZORDER | SWP_SHOWWINDOW,
    )
    time.sleep(0.4)
    after = winapi.window_info(win.hwnd)
    print(f"窗口 {win.title[:40]}")
    print(f"  位置：({l},{t}) → ({new_left},{new_top})")
    print(f"  客户区原点：{win.client_origin} → {after.client_origin if after else '?'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
