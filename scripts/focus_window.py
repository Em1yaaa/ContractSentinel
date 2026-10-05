"""把指定窗口切到前台（测试/演示辅助）：按进程名或标题片段查找。

用法：
  .venv\\Scripts\\python.exe scripts\\focus_window.py --process wps.exe
  .venv\\Scripts\\python.exe scripts\\focus_window.py --title 示例合同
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


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--process", default=None, help="进程名，例如 wps.exe")
    parser.add_argument("--title", default=None, help="标题包含的字符串")
    parser.add_argument("--list", action="store_true", help="只列出候选窗口")
    args = parser.parse_args()

    windows = winapi.enum_windows(include_minimized=True)
    candidates = []
    for w in windows:
        if args.process and w.process.lower() != args.process.lower():
            continue
        if args.title and args.title not in w.title:
            continue
        candidates.append(w)

    if args.list or not candidates:
        print("候选窗口：")
        for w in (candidates or windows)[:25]:
            print(f"  {w.process:<16} {w.title[:60]}  iconic={w.iconic}")
        return 0 if candidates else 1

    target = candidates[0]
    hwnd = target.hwnd
    if target.iconic:
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        time.sleep(0.3)

    # SetForegroundWindow 有"前台锁定"限制：别的进程正占着前台时会被系统拒绝
    # （实测返回成功但前台仍是 WorkBuddy.exe）。标准绕法：把自己的线程输入挂到
    # 当前前台线程上，再调用，之后解绑。
    import ctypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    fg = user32.GetForegroundWindow()
    if fg and fg != hwnd:
        fg_thread = user32.GetWindowThreadProcessId(fg, None)
        my_thread = kernel32.GetCurrentThreadId()
        attached = user32.AttachThreadInput(fg_thread, my_thread, True)
        try:
            win32gui.BringWindowToTop(hwnd)
            win32gui.SetForegroundWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(fg_thread, my_thread, False)
    try:
        win32gui.SetForegroundWindow(hwnd)
    except Exception as exc:
        print(f"[warn] SetForegroundWindow 失败（{exc}），尝试 BringWindowToTop")
        win32gui.BringWindowToTop(hwnd)
    time.sleep(0.4)
    fg = winapi.foreground_info()
    ok = fg is not None and fg.hwnd == hwnd
    print(f"{'已聚焦' if ok else '未确认聚焦'}：{target.process} | {target.title[:60]}")
    if fg:
        print(f"前台实际为：{fg.process} | {fg.title[:60]}")
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
