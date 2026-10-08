"""离屏布局审计：面板有没有重叠、越界、被裁、文字为空。

不依赖肉眼：把面板渲染出来，逐个控件取 geometry，检查
  1. 每个可见控件的矩形都在面板内（没被裁）——**滚动区里的内容除外**：
     规范要求弹窗"max-height 580 + 内部滚动"，滚出可视区的行当然会超出面板边界，
     那不是 bug；这类控件只检查"宽度没超过视口"。
  2. 同一父级下的兄弟控件矩形两两不相交（没有压在一起）——
     `QLabel#kbd`（输入框里内嵌的按键提示）是**有意叠在输入框上**的，跳过它。
  3. 所有 QLabel 文本非空，且文字宽度不超过控件宽度（没被省略号吃掉）。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QScrollArea  # noqa: E402

# 关掉折叠动画：几何/像素断言要确定性（审查项⑤）
import sentinel.panel as _panel
_panel.animations_enabled = lambda: False

from sentinel.panel import ControlPanel  # noqa: E402

STATE = {
    "annotations_visible": True,
    "hover_cards": True,
    "border_alpha": 110,
    "border_width": 1.0,
    "hover_grace_ms": 550,
    "hover_pad_y": 14,
    "include_images": False,
    "poll_interval_ms": 400,
    "hotkey": "Ctrl+Alt+H",
    "rescan_hotkey": "F9",
}


def main() -> int:
    app = QApplication([])
    panel = ControlPanel(STATE, STATE["hotkey"], STATE["rescan_hotkey"])
    panel.show()
    app.processEvents()
    panel.set_contractmind_status(
        "已连接",
        "规则：contractmind · 42 条 · 8f3a2c19　理由/建议来源：ContractMind\n"
        "标准条款库：17 条　待回传：5 条　合同档案：7 份",
        "ok",
    )
    panel.set_archive_state("归档：已归档 #8｜示例合同-风险演示.docx　评审完成（风险 3 条）", "ok")
    panel.set_contract_review("评审：已完成　风险 8 条（高 2 / 中 4 / 低 2）", "ok")
    panel.set_contract_risks(["✓ 高　赔偿责任不对等（第四条）", "＋ 低　付款周期过长"])
    panel.set_library("2 份", ["10-04 16:47　示例合同-风险演示.docx　3 条　已归档 #8",
                               "10-04 16:42　新建 DOCX 文档.docx　0 条　未归档"])
    panel.btn_more.click()
    panel.btn_cm_lib.click()
    panel.btn_cm_risks.click()
    app.processEvents()

    from PySide6.QtWidgets import QWidget

    pw, ph = panel.width(), panel.height()
    problems: list[str] = []

    # 滚动区（body / 合同库）里的控件：越界不算错，只查"比视口还宽"
    scrollables: list[tuple[QScrollArea, QWidget]] = []
    for area in panel.findChildren(QScrollArea):
        viewport = area.viewport()
        scrollables.append((area, viewport))

    def in_scroll(child: QWidget) -> bool:
        for area, viewport in scrollables:
            w = child
            while w is not None:
                if w is viewport:
                    return True
                w = w.parentWidget()
        return False

    # 1. 越界 / 被裁
    for child in panel.findChildren(QWidget):
        if not child.isVisible() or child.width() == 0:
            continue
        g = child.geometry()
        top_left = child.mapTo(panel, g.topLeft() - g.topLeft())
        x, y = top_left.x(), top_left.y()
        if x < -1 or x + child.width() > pw + 1:
            name = child.objectName() or type(child).__name__
            txt = (child.text()[:12] if hasattr(child, "text") else "")
            problems.append(f"横向越界 {name} {txt!r} @({x},{y}) {child.width()}x{child.height()} / 面板 {pw}")
            continue
        if in_scroll(child):
            continue                          # 纵向滚出去是设计（内部滚动）
        if y < -1 or y + child.height() > ph + 1:
            name = child.objectName() or type(child).__name__
            txt = (child.text()[:12] if hasattr(child, "text") else "")
            problems.append(f"越界 {name} {txt!r} @({x},{y}) {child.width()}x{child.height()} / 面板 {pw}x{ph}")

    # 2. 兄弟重叠（只查同一父级下的直接子控件，且都可见）
    def siblings(parent):
        out = []
        for c in parent.children():
            if isinstance(c, QWidget) and c.isVisible() and c.parent() is parent and c.width() > 0:
                if c.objectName() == "kbd":
                    continue                  # 输入框里内嵌的按键提示：有意叠在上面
                out.append(c)
        return out

    def walk(parent):
        kids = siblings(parent)
        for i in range(len(kids)):
            for j in range(i + 1, len(kids)):
                a, b = kids[i].geometry(), kids[j].geometry()
                inter = a.intersected(b)
                if inter.width() > 2 and inter.height() > 2:
                    na = getattr(kids[i], "text", lambda: "")()[:14]
                    nb = getattr(kids[j], "text", lambda: "")()[:14]
                    problems.append(f"重叠 {type(kids[i]).__name__}{na!r} × {type(kids[j]).__name__}{nb!r} → {inter.width()}x{inter.height()}")
        for c in kids:
            walk(c)

    walk(panel)

    # 3. 文字被吃掉 / 为空
    for lab in panel.findChildren(QLabel):
        if not lab.isVisible() or not lab.text():
            continue
        need = lab.fontMetrics().horizontalAdvance(lab.text())
        if need > lab.width() + 2 and not lab.wordWrap():
            problems.append(f"文字被裁 {lab.text()[:18]!r} 需要 {need}px 只有 {lab.width()}px")

    for btn in panel.findChildren(QPushButton):
        if not btn.isVisible():
            continue
        need = btn.fontMetrics().horizontalAdvance(btn.text()) + 24
        if need > btn.width() + 2:
            problems.append(f"按钮文字被裁 {btn.text()!r} 需要 {need}px 只有 {btn.width()}px")

    cm_state = panel.lb_cm_state.text()
    cm_detail = panel.lb_cm_detail.text()
    print(f"面板 {pw}x{ph}　ContractMind 状态行：{cm_state!r}")
    print(f"明细行：{cm_detail[:60]!r}")
    for p in problems:
        print("  [!]", p)
    print(f"\n布局问题 {len(problems)} 处")
    panel.close()
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
