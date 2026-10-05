"""自检：全局鼠标钩子能不能收到事件（配合 scripts/click_at.py 使用）。

用法：
  .venv\\Scripts\\python.exe scripts\\probe_mousehook.py --seconds 8
  # 另一个窗口执行：click_at.py --x 800 --y 500 --right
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


class MSG(ctypes.Structure):
    _fields_ = [("hwnd", ctypes.c_void_p), ("message", ctypes.c_uint),
                ("wParam", ctypes.c_size_t), ("lParam", ctypes.c_ssize_t),
                ("time", ctypes.c_uint), ("pt_x", ctypes.c_long), ("pt_y", ctypes.c_long)]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=float, default=8.0)
    args = parser.parse_args()

    from sentinel import mousehook as mh

    def on_right(x, y):
        print(f"  [right] ({x},{y})", flush=True)
        return False

    def on_left(x, y):
        print(f"  [left]  ({x},{y})", flush=True)
        return False

    hook = mh.MouseHook(on_right, on_left)
    ok = hook.install()
    print(f"钩子安装={ok} err={hook.last_error}")
    if not ok:
        return 2
    msg = MSG()
    end = time.time() + args.seconds
    try:
        while time.time() < end:
            while mh.user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                mh.user32.TranslateMessage(ctypes.byref(msg))
                mh.user32.DispatchMessageW(ctypes.byref(msg))
            time.sleep(0.01)
    finally:
        hook.uninstall()
    print(f"共收到 {hook.events} 个鼠标按下事件（吞掉 {hook.swallowed} 个）")
    return 0 if hook.events else 1


if __name__ == "__main__":
    raise SystemExit(main())
