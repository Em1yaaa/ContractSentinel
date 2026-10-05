"""显示器诊断：Win32 看到的屏幕 vs Qt 看到的屏幕，以及我们自己的窗口落在哪块屏上。

用法：.venv\\Scripts\\python.exe scripts\\qa_screens.py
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
from sentinel.dpi import DisplayManager, enable_per_monitor_v2  # noqa: E402


def main() -> int:
    awareness = enable_per_monitor_v2()
    print(f"DPI 感知方式：{awareness}\n")

    print("=== Win32 EnumDisplayMonitors ===")
    display = DisplayManager()
    for i, m in enumerate(display.monitors):
        print(f"  #{i} {m.device}  bounds={m.bounds} work={m.work} dpi={m.dpi} scale={m.scale} primary={m.primary}")
    print(f"  虚拟桌面并集：{display.virtual_bounds()}")
    print(f"  GetSystemMetrics 主屏：{winapi.user32.GetSystemMetrics(0)}x{winapi.user32.GetSystemMetrics(1)}")

    print("\n=== Qt 看到的屏幕 ===")
    from PySide6.QtGui import QGuiApplication

    app = QGuiApplication.instance() or QGuiApplication([])
    primary = QGuiApplication.primaryScreen()
    for i, s in enumerate(QGuiApplication.screens()):
        g, ag = s.geometry(), s.availableGeometry()
        print(
            f"  #{i} {s.name()} geometry=({g.x()},{g.y()},{g.width()}x{g.height()}) "
            f"available=({ag.x()},{ag.y()},{ag.width()}x{ag.height()}) "
            f"DPR={s.devicePixelRatio()} primary={s is primary}"
        )
    vg = primary.virtualGeometry()
    print(f"  primary().virtualGeometry() = ({vg.x()},{vg.y()},{vg.width()}x{vg.height()})")

    print("\n=== 我们自己的 Qt 窗口（覆盖层 / 悬浮图标）===")
    for w in winapi.enum_windows(include_minimized=True):
        if w.process.lower().startswith("python") and w.class_name.startswith("Qt"):
            l, t, r, b = w.bounds
            screen = "?"
            for i, m in enumerate(display.monitors):
                ml, mt, mr, mb = m.bounds
                if ml <= l < mr and mt <= t < mb:
                    screen = f"#{i} {m.device}"
                    break
            print(f"  hwnd={w.hwnd} bounds=({l},{t},{r},{b}) 位于 {screen}")

    print("\n判据：若 Qt 的屏幕数量/坐标与 Win32 不一致，或我们的窗口落在你看不到的那块屏上，")
    print("      就会出现『程序在跑但你看不到』。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
