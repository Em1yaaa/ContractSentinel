"""检查我们自己的两个窗口：覆盖层 + 悬浮图标（在哪、是否可见、谁压在它上面）。

用法：.venv\\Scripts\\python.exe scripts/qa_widgets.py
"""

from __future__ import annotations

import ctypes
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

from sentinel import winapi  # noqa: E402

GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020


def main() -> int:
    u = winapi.user32
    ours = [
        w for w in winapi.enum_windows(include_minimized=True)
        if w.process.lower().startswith("python") and w.class_name.startswith("Qt")
    ]
    if not ours:
        print("[fail] 没有找到我们自己的 Qt 窗口 —— 组件可能没在运行（或图标被 --no-icon 关了）")
        return 2

    fg = winapi.foreground_info()
    print(f"当前前台：{fg.process if fg else '无'} | {(fg.title if fg else '')[:40]}\n")

    for w in sorted(ours, key=lambda x: -(x.bounds[2] - x.bounds[0]) * (x.bounds[3] - x.bounds[1])):
        area = (w.bounds[2] - w.bounds[0]) * (w.bounds[3] - w.bounds[1])
        kind = "覆盖层" if area > 1_000_000 else "悬浮图标"
        ex = u.GetWindowLongW(ctypes.c_void_p(w.hwnd), GWL_EXSTYLE)
        visible = bool(u.IsWindowVisible(ctypes.c_void_p(w.hwnd)))
        print(
            f"{kind}: hwnd={w.hwnd} bounds={w.bounds} 可见={visible} "
            f"TOPMOST={bool(ex & WS_EX_TOPMOST)} 穿透={bool(ex & WS_EX_TRANSPARENT)}"
        )
        if kind == "悬浮图标":
            cx = (w.bounds[0] + w.bounds[2]) // 2
            cy = (w.bounds[1] + w.bounds[3]) // 2
            top = winapi.first_covering_window(cx, cy)
            info = winapi.window_info(top) if top else None
            is_ours = top == w.hwnd
            print(f"   图标中心 ({cx},{cy}) 最上层={info.process if info else '无'} / 是我们={is_ours}")
            if not is_ours:
                print("   → 图标被别的窗口压住了，用户看不到")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
