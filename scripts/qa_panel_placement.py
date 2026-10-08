"""自检：设置面板的**摆放**（左右择边、不越界、不压住悬浮球、多屏按球所在屏）。

用户反馈过"弹出的设置窗口注意左右侧显示问题"，这里把几种悬浮球位置都跑一遍：
  ① 球贴屏幕右缘 → 面板应在**左侧**；
  ② 球贴屏幕左缘 → 面板应在**右侧**；
  ③ 球在屏幕中间 → 左右都可以，但必须完全在屏幕内、且不压住球；
  ④ 屏幕很矮/很窄时 → 仍然不越界。

用法：.venv\\Scripts\\python.exe scripts\\qa_panel_placement.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from sentinel.control import ControlCenter  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f" {'✅' if ok else '❌'} {name}" + (f" — {detail}" if detail else ""))


class FakeOverlay:
    def set_enabled(self, value):
        pass


def main() -> int:
    app = QApplication(sys.argv[:1])
    settings = type("S", (), {})()
    settings.appearance = type("A", (), {})()
    settings.monitor = type("M", (), {"include_images": False, "poll_interval_ms": 400})()
    settings.sync = type("Y", (), {"archive_contracts": False, "enabled": False})()

    center = ControlCenter(FakeOverlay(), settings, ROOT / "storage" / "qa" / "_settings_test.json")
    center._cm_status_timer.stop()
    center.icon.show()
    screen = QGuiApplication.primaryScreen().availableGeometry()
    icon_w = center.icon.width()
    icon_h = center.icon.height()

    def place(x: int, y: int) -> tuple:
        center.icon.move(x, y)
        app.processEvents()
        center._place_panel()
        app.processEvents()
        p = center.panel
        return p.x(), p.y(), p.width(), p.height()

    def overlaps_icon(r: tuple, x: int, y: int) -> bool:
        ox = min(r[0] + r[2], x + icon_w) - max(r[0], x)
        oy = min(r[1] + r[3], y + icon_h) - max(r[1], y)
        return ox > 0 and oy > 0

    def inside_ok(r: tuple) -> bool:
        return (r[0] >= screen.left() and r[1] >= screen.top()
                and r[0] + r[2] <= screen.right() + 1 and r[1] + r[3] <= screen.bottom() + 1)

    # ① 球贴右缘
    x1, y1 = screen.right() - icon_w - 4, screen.top() + 400
    r1 = place(x1, y1)
    check("① 球贴右缘 → 面板在左侧", r1[0] + r1[2] <= x1, f"面板右缘 {r1[0] + r1[2]} ≤ 球 x {x1}")
    check("① 完全在屏幕内", inside_ok(r1), f"面板 {r1}")
    check("① 不压住球", not overlaps_icon(r1, x1, y1), f"面板 {r1} vs 球 ({x1},{y1})")

    # ② 球贴左缘
    x2, y2 = screen.left() + 4, screen.top() + 400
    r2 = place(x2, y2)
    check("② 球贴左缘 → 面板在右侧", r2[0] >= x2 + icon_w, f"面板 x {r2[0]} ≥ 球右缘 {x2 + icon_w}")
    check("② 完全在屏幕内", inside_ok(r2), f"面板 {r2}")
    check("② 不压住球", not overlaps_icon(r2, x2, y2), f"面板 {r2} vs 球 ({x2},{y2})")

    # ③ 球在中间（两边都放不下时贴边也不能越界/压球）
    x3, y3 = screen.center().x() - icon_w // 2, screen.center().y()
    r3 = place(x3, y3)
    check("③ 球在中间：完全在屏幕内", inside_ok(r3), f"面板 {r3}")
    check("③ 球在中间：不压住球", not overlaps_icon(r3, x3, y3), f"面板 {r3} vs 球 ({x3},{y3})")

    # ④ 球贴屏幕底部：面板要往上抬，底部不出屏
    x4, y4 = screen.right() - icon_w - 4, screen.bottom() - icon_h - 2
    r4 = place(x4, y4)
    check("④ 球贴底边：面板底部不出屏", r4[1] + r4[3] <= screen.bottom() + 1, f"底部 {r4[1] + r4[3]}")

    # ⑤ 球贴屏幕顶部：面板顶部不出屏
    x5, y5 = screen.right() - icon_w - 4, screen.top()
    r5 = place(x5, y5)
    check("⑤ 球贴顶边：面板顶部不出屏", r5[1] >= screen.top(), f"顶部 {r5[1]}")

    # ⑥ 展开内容后重新摆放仍然不越界
    center.panel.btn_more.click()
    center.panel.btn_cm_lib.click()
    app.processEvents()
    r6 = place(x1, y1)
    check("⑥ 展开「更多设置」后仍完全在屏幕内", inside_ok(r6), f"面板 {r6}")

    center.panel.hide()
    center.icon.hide()
    failed = [x for x in RESULTS if not x[1]]
    print("-" * 72)
    print(f"通过 {len(RESULTS) - len(failed)}/{len(RESULTS)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
