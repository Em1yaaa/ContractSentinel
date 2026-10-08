"""自检：面板里**渲染出来会不会互相压**（跨父级也算）。

`qa_panel_layout.py` 只检查"同一父级下的兄弟"，看不见跨父级的压盖。
这里把所有可见控件的矩形换算到面板坐标两两求交，只排除三类"有意"的情况：
  * 祖先/后代（子控件本来就在父控件矩形内）；
  * `QLabel#kbd`（有意内嵌在输入框右侧）；
  * 滚动区的内容容器本身（它的矩形比视口大是正常的），其子控件裁到视口后再比。

用法：.venv\\Scripts\\python.exe scripts\\qa_panel_overlap.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QRect  # noqa: E402
from PySide6.QtWidgets import QApplication, QScrollArea, QWidget  # noqa: E402

# 关掉折叠动画：几何/像素断言要确定性（审查项⑤）
import sentinel.panel as _panel
_panel.animations_enabled = lambda: False

from sentinel.panel import ControlPanel  # noqa: E402

STATE = {
    "annotations_visible": True, "hover_cards": True, "border_alpha": 110,
    "border_width": 1.0, "hover_grace_ms": 550, "hover_pad_y": 14,
    "include_images": False, "poll_interval_ms": 400,
    "hotkey": "Ctrl+Alt+H", "rescan_hotkey": "F9", "auto_archive": True,
}


def main() -> int:
    app = QApplication(sys.argv[:1])
    panel = ControlPanel(STATE, STATE["hotkey"], STATE["rescan_hotkey"])
    panel.show()
    app.processEvents()
    panel.set_contractmind_status(
        "已连接",
        "规则：contractmind · 42 条 · 8f3a2c19　理由/建议来源：ContractMind\n"
        "标准条款库：17 条　待回传：20 条　合同档案：10 份\n"
        "服务端：合同 10（完成 10）· 风险 32 项 · 均分 41.5　模型 mock-keyword-v1",
        "ok")
    panel.set_archive_state("归档：已归档 #8｜示例合同-风险演示.docx　评审完成（风险 3 条）", "ok")
    panel.set_contract_review("评审：已完成　风险 8 条（高 2 / 中 4 / 低 2）", "ok")
    panel.set_contract_risks(["✓ 高　赔偿责任不对等（第四条）", "＋ 低　付款周期过长"])
    panel.set_library("2 份", ["10-04 16:47　示例合同-风险演示.docx　3 条　已归档 #8",
                               "10-04 16:42　新建 DOCX 文档.docx　0 条　未归档"])
    panel.btn_more.click()
    panel.btn_cm_lib.click()
    panel.btn_cm_risks.click()
    for _ in range(4):
        app.processEvents()

    areas = panel.findChildren(QScrollArea)
    containers = {area.widget() for area in areas if area.widget() is not None}

    def clip_to_viewports(w: QWidget) -> QRect | None:
        """把控件矩形换算到面板坐标；被滚动区裁掉的部分不算（看不见就不算压盖）。"""
        rect = QRect(w.mapTo(panel, w.rect().topLeft()), w.size())
        cur = w.parentWidget()
        while cur is not None and cur is not panel:
            for area in areas:
                if cur is area.viewport():
                    vp_top_left = area.viewport().mapTo(panel, area.viewport().rect().topLeft())
                    vp = QRect(vp_top_left, area.viewport().size())
                    rect = rect.intersected(vp)
                    if rect.width() <= 2 or rect.height() <= 2:
                        return None
            cur = cur.parentWidget()
        return rect

    items: list[tuple[QWidget, QRect]] = []
    for w in panel.findChildren(QWidget):
        if not w.isVisible() or w in containers or w.width() <= 1 or w.height() <= 1:
            continue
        if w.objectName() == "kbd":
            continue
        r = clip_to_viewports(w)
        if r is not None:
            items.append((w, r))

    problems: list[str] = []
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            a, ra = items[i]
            b, rb = items[j]
            if a.isAncestorOf(b) or b.isAncestorOf(a):
                continue
            inter = ra.intersected(rb)
            if inter.width() > 2 and inter.height() > 2:
                ta = a.text()[:12] if hasattr(a, "text") else ""
                tb = b.text()[:12] if hasattr(b, "text") else ""
                problems.append(
                    f"重叠 {type(a).__name__}#{a.objectName()}{ta!r} × "
                    f"{type(b).__name__}#{b.objectName()}{tb!r} → {inter.width()}x{inter.height()}")

    print(f"面板 {panel.width()}x{panel.height()}｜参与检查的可见控件 {len(items)} 个")
    for p in problems[:20]:
        print("  [!]", p)
    print(f"\n重叠 {len(problems)} 处")
    panel.close()
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
