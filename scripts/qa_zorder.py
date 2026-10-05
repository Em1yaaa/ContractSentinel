"""z 序诊断：在每个框的位置上，屏幕最上层到底是哪个窗口（我们自己的窗口不做过滤）。

这能直接回答"标注是否被别的窗口压住"。

用法：.venv\\Scripts\\python.exe scripts\\qa_zorder.py
"""

from __future__ import annotations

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

from sentinel import winapi  # noqa: E402

WS_EX_TOPMOST = 0x00000008


def raw_top_window(x: int, y: int, skip: set[int] = frozenset()) -> int:
    """不做任何过滤的 z 序扫描：屏幕在这个点上最上层显示的是谁。"""
    hwnd = int(winapi.user32.GetTopWindow(None) or 0)
    guard = 0
    while hwnd and guard < 800:
        guard += 1
        if hwnd not in skip and winapi.user32.IsWindowVisible(ctypes.c_void_p(hwnd)) and not winapi.user32.IsIconic(ctypes.c_void_p(hwnd)):
            info = winapi.window_info(hwnd)
            if info is not None:
                l, t, r, b = info.bounds
                if l <= x < r and t <= y < b:
                    return hwnd
        hwnd = int(winapi.user32.GetWindow(ctypes.c_void_p(hwnd), 2) or 0)
    return 0


def main() -> int:
    ours = [
        w for w in winapi.enum_windows(include_minimized=True)
        if w.process.lower().startswith("python") and w.class_name.startswith("Qt")
    ]
    if not ours:
        print("[fail] 没找到我们自己的 Qt 窗口")
        return 2
    overlay = max(ours, key=lambda w: (w.bounds[2] - w.bounds[0]) * (w.bounds[3] - w.bounds[1]))
    ex = winapi.user32.GetWindowLongW(ctypes.c_void_p(overlay.hwnd), -20)
    print(f"覆盖层 hwnd={overlay.hwnd} bounds={overlay.bounds}")
    print(f"  WS_EX_TOPMOST={'是' if ex & WS_EX_TOPMOST else '否'}  WS_EX_TRANSPARENT={'是' if ex & 0x20 else '否'}  WS_EX_LAYERED={'是' if ex & 0x80000 else '否'}")

    hits_path = ROOT / "storage" / "qa" / "last_hits.json"
    hits = json.loads(hits_path.read_text(encoding="utf-8")).get("hits", []) if hits_path.exists() else []
    if not hits:
        print("[warn] 没有命中记录")
        return 1

    fg = winapi.foreground_info()
    print(f"当前前台：{fg.process if fg else '无'}\n")

    above = 0
    for hit in hits[:6]:
        x0, y0, x1, y1 = hit["rect"]
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        top = raw_top_window(cx, cy)
        info = winapi.window_info(top) if top else None
        is_ours = top == overlay.hwnd
        above += 1 if is_ours else 0
        print(
            f"  {'✅' if is_ours else '❌'} {hit.get('risk_name', '')[:14]:<14} ({cx},{cy}) "
            f"最上层={info.process if info else '无'} / 是我们的覆盖层={is_ours}"
        )

    # 打印第一个框中心的完整 z 序栈（谁压在谁上面一目了然）
    if hits:
        x0, y0, x1, y1 = hits[0]["rect"]
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        print(f"\n=== 该点 ({cx},{cy}) 的 z 序栈（从上到下）===")
        hwnd = int(winapi.user32.GetTopWindow(None) or 0)
        depth = 0
        while hwnd and depth < 12:
            if winapi.user32.IsWindowVisible(ctypes.c_void_p(hwnd)) and not winapi.user32.IsIconic(ctypes.c_void_p(hwnd)):
                info = winapi.window_info(hwnd)
                if info is not None:
                    l, t, r, b = info.bounds
                    if l <= cx < r and t <= cy < b:
                        depth += 1
                        mark = "← 我们的覆盖层" if hwnd == overlay.hwnd else ""
                        print(f"  {depth}. {info.process:<18} {info.class_name[:28]:<28} {mark}")
            hwnd = int(winapi.user32.GetWindow(ctypes.c_void_p(hwnd), 2) or 0)

    print(f"\n{above}/{len(hits[:6])} 个框位置的最上层是我们的覆盖层")
    if above == 0:
        print("→ 覆盖层不在最上层：需要重新置顶（SetWindowPos HWND_TOPMOST）")
    return 0 if above else 1


if __name__ == "__main__":
    raise SystemExit(main())
