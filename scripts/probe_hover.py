"""定向探测覆盖层悬停逻辑：在受控条件下检查"只有鼠标下的那张卡片可见"。

用法：.venv\\Scripts\\python.exe scripts\\probe_hover.py
"""

from __future__ import annotations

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

from PySide6.QtCore import QTimer  # noqa: E402

from sentinel.dpi import DisplayManager  # noqa: E402
from sentinel.overlay import Hit, OverlayApp  # noqa: E402

# 逻辑坐标 → 物理坐标：屏幕 150% 缩放
SCALE = 1.5


def phys(x: int, y: int) -> tuple[int, int]:
    return int(x * SCALE), int(y * SCALE)


def main() -> int:
    display = DisplayManager()
    app = OverlayApp(display, exclude_from_capture=False)
    hits = [
        Hit(hit_id="h1", rect=(300, 300, 900, 330), level="HIGH", risk_type="A", risk_name="风险一",
            evidence="第一段原文", suggested_clause="修订后的第一段条款文本。"),
        Hit(hit_id="h2", rect=(300, 500, 900, 530), level="MEDIUM", risk_type="B", risk_name="风险二",
            evidence="第二段原文", suggested_clause="修订后的第二段条款文本。"),
    ]
    app.window.set_hits(hits)
    app.window.set_status("悬停探测")
    app.show()

    steps = [
        ("鼠标在远处", (2600, 1500), 400),
        ("鼠标在命中1框内", (600, 315), 400),
        ("鼠标在命中2框内", (600, 515), 400),
        ("刚移开(宽限期内)", (2600, 1500), 300),
        ("移开超过宽限期", (2600, 1500), 1100),
    ]
    index = [0]

    def run_step() -> None:
        if index[0] >= len(steps):
            app.quit()
            return
        label, (px, py), wait_ms = steps[index[0]]
        ctypes.windll.user32.SetCursorPos(px, py)
        index[0] += 1
        QTimer.singleShot(wait_ms, lambda: report(label))

    def report(label: str) -> None:
        hover = app.window._hover_hit_id
        visible = [h.hit_id for h in app.window.hits if app.window._card_visible(h)]
        print(f"  {label:<16} 悬停={hover or '无':<6} 可见卡片={visible or '无'}")
        run_step()

    QTimer.singleShot(600, run_step)
    QTimer.singleShot(6000, app.quit)
    code = app.run()
    print(f"\n退出码 {code}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
