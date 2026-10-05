"""稳定性采样：连续观察目标窗口的几何与可见性是否在"用户没动"的情况下自己变化。

用法：.venv\\Scripts\\python.exe scripts/probe_stability.py [--seconds 8]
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

from sentinel import winapi  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=float, default=8.0)
    parser.add_argument("--title", default="示例合同")
    args = parser.parse_args()

    ours = {
        w.hwnd for w in winapi.enum_windows(include_minimized=True)
        if w.process.lower().startswith("python") and w.class_name.startswith("Qt")
    }

    target = next((w for w in winapi.enum_windows(include_minimized=True) if args.title in w.title), None)
    if target is None:
        print(f"[fail] 找不到标题含「{args.title}」的窗口")
        return 2
    hwnd = target.hwnd
    print(f"目标 hwnd={hwnd} {target.process} | {target.title[:40]}")

    print(f"{'时间':>6} {'前台':<18} {'frame bounds':<26} {'client 原点':<14} {'尺寸':<12} {'可见':<6}")
    deadline = time.time() + args.seconds
    changes = 0
    prev = None
    while time.time() < deadline:
        info = winapi.window_info(hwnd)
        if info is None:
            print("  窗口消失了")
            break
        fg = winapi.foreground_info()
        vis = winapi.is_partially_visible(hwnd, ours)
        row = (
            f"{(fg.process if fg else '?'):<18} {str(info.bounds):<26} "
            f"{str(info.client_origin):<14} {str(info.client_size):<12} {'是' if vis else '否':<6}"
        )
        if row != prev:
            changes += 1
            print(f"{time.strftime('%H:%M:%S'):>6} {row}")
            prev = row
        time.sleep(0.4)

    print(f"\n状态变化次数：{changes}（>1 说明在没人操作时会自己变 → 标注就会跳）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
