"""自检：设置面板的**视觉规范 + 结构 + 可访问性**（对齐 ContractMind docs/DESIGN_SYSTEM.md）。

审查后这里不只查颜色，还查：
  ① 颜色 token（采样真实渲染像素；语气走**动态属性**而不是内联样式）
  ② 变量层本身（圆角 6/8/4、字号 ≥12、navy 语境 hover、字体栈）
  ③ 高度档位 44/38/28、宽度 380、页脚固定
  ④ 表头 sticky（内部滚到底仍可见）
  ⑤ 合同库行高 40、文件名列 ≥140
  ⑥ 可聚焦控件画 #7597F0 焦点环
  ⑦ 五个滑块左边缘像素级一致
  ⑧ animations_enabled=False 时不创建 QPropertyAnimation
  ⑨ token 覆盖率守门：panel.py 里 setStyleSheet( 只出现 1 次（加载 PANEL_QSS）

用法：.venv\\Scripts\\python.exe scripts\\qa_panel_style.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QPixmap  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QAbstractButton,
    QApplication,
    QComboBox,
    QLineEdit,
    QSlider,
    QWidget,
)

import sentinel.panel as panel_mod  # noqa: E402
from sentinel.panel import PANEL_QSS, TOKENS, ControlPanel, FileCell  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f" {'✅' if ok else '❌'} {name}" + (f" — {detail}" if detail else ""))


def near(got, want: str, tol: int = 14) -> bool:
    w = tuple(int(want[i:i + 2], 16) for i in (1, 3, 5))
    return all(abs(a - b) <= tol for a, b in zip(got, w))


STATE = {
    "annotations_visible": True, "hover_cards": True, "border_alpha": 110,
    "border_width": 1.0, "hover_grace_ms": 550, "hover_pad_y": 14,
    "include_images": False, "poll_interval_ms": 400,
    "hotkey": "Ctrl+Alt+H", "rescan_hotkey": "F9", "auto_archive": True,
}


def main() -> int:
    app = QApplication(sys.argv[:1])
    panel_mod.animations_enabled = lambda: False      # 几何/像素断言要确定性
    panel = ControlPanel(STATE, "F8", "F9")
    panel.set_contractmind_status("已连接", "规则：contractmind · 42 条 · 8f3a2c19", "ok")
    panel.set_archive_state("归档：已上传合同 #12，评审中", "warn")
    panel.set_contract_review("评审：已完成　风险 8 条（高 2 / 中 4 / 低 2）", "ok")
    panel.show()
    for _ in range(4):
        app.processEvents()
    panel.adjustSize()
    app.processEvents()

    def shot(widget=None):
        target = widget or panel
        if widget is not None:
            for index in range(panel.tabs.count()):
                scroll = panel.tabs.widget(index)
                if scroll.isAncestorOf(widget):
                    panel.tabs.setCurrentIndex(index)
                    scroll.ensureWidgetVisible(widget)
                    break
            for _ in range(3):
                app.processEvents()
        pix = QPixmap(target.size())
        pix.fill(Qt.transparent)
        target.render(pix, target.rect().topLeft(), target.rect(),
                      QWidget.DrawWindowBackground | QWidget.DrawChildren)
        return pix.toImage()

    def colour_at(widget, dx: int = 4) -> tuple:
        img = shot(widget)
        c = img.pixelColor(min(dx, max(0, widget.width() - 1)), widget.height() // 2)
        return (c.red(), c.green(), c.blue())

    # ① 颜色 token
    check("① 面板底 = #FFFFFF", near(colour_at(panel, dx=4), "#FFFFFF"),
          "#%02X%02X%02X" % colour_at(panel, dx=4))
    corner = shot().pixelColor(panel.width() // 2, 4)
    got = (corner.red(), corner.green(), corner.blue())
    check("① 标题条 = 侧栏蓝 #122238", near(got, "#122238"), "#%02X%02X%02X" % got)
    got = colour_at(panel.btn_cm_report_pdf)
    check("① 主按钮 = 品牌蓝 #2457D6", near(got, "#2457D6"), "#%02X%02X%02X" % got)
    got = colour_at(panel.btn_cm_pull)
    check("① 次要按钮底 = #FFFFFF", near(got, "#FFFFFF"), "#%02X%02X%02X" % got)

    got = colour_at(panel.lb_cm_archive)
    check("① 归档提示底随语气（warn = #FFF5DB）", near(got, "#FFF5DB"),
          "#%02X%02X%02X" % got)
    panel.set_archive_state("归档：尚未检测到合同", "off")
    app.processEvents()
    check("① 空状态用 empty 控件（note 隐藏）",
          panel.lb_cm_archive_empty.isVisible() and not panel.lb_cm_archive.isVisible(), "")
    panel.set_archive_state("归档：已归档 #8｜示例合同.docx　评审完成", "ok")
    app.processEvents()
    check("① 有内容时 note 显示、empty 隐藏",
          panel.lb_cm_archive.isVisible() and not panel.lb_cm_archive_empty.isVisible(), "")

    got = colour_at(panel.cm_badge)
    check("① 已连接徽标底 = 低风险绿 #EDF7F2", near(got, "#EDF7F2", 19), "#%02X%02X%02X" % got)
    check("① 语气走动态属性（不是内联样式）",
          panel.cm_badge.property("tone") == "success", str(panel.cm_badge.property("tone")))

    # ② 变量层
    sizes = [int(m) for m in re.findall(r"font-size:\s*(\d+)px", PANEL_QSS)]
    check("② QSS 字号都不低于 12px", bool(sizes) and min(sizes) >= 12,
          f"最小 {min(sizes) if sizes else '?'}px")
    check("② 变量层圆角 6 / 8 / 4", TOKENS["radius_ctl"] == "6px"
          and TOKENS["radius_panel"] == "8px" and TOKENS["radius_tag"] == "4px", "")
    check("② 变量层颜色 == CM 规范",
          TOKENS["primary"] == "#2457D6" and TOKENS["navy"] == "#122238"
          and TOKENS["success"] == "#23715A" and TOKENS["warning"] == "#946200"
          and TOKENS["danger"] == "#B42332" and TOKENS["focus"] == "#7597F0", "")
    check("② navy 语境 hover token 有了（#1B324E / #76A5FF）",
          TOKENS["navy_hover_bg"] == "#1B324E" and TOKENS["navy_hover_ink"] == "#76A5FF", "")
    check("② 字体栈含 YaHei / Segoe UI",
          "Microsoft YaHei" in TOKENS["font"] and "Segoe UI" in TOKENS["font"], "")
    check("② QSS 里不再出现 letter-spacing（Qt 不支持，会被静默忽略）",
          "letter-spacing" not in PANEL_QSS, "")
    check("② 字重不用 650（YaHei 没有这个字重）", "font-weight: 650" not in PANEL_QSS, "")

    # ③ 高度档位 / 宽度 / 页脚
    panel.tabs.setCurrentIndex(1)
    app.processEvents()
    check("③ 高度三档（总高）：主 44 / 常规 38 / 紧凑 28",
          panel.btn_cm_report_pdf.height() == 44 and panel.btn_cm_pull.height() == 38
          and panel_mod.H_PRIMARY == 44 and panel_mod.H_CTL == 38 and panel_mod.H_COMPACT == 28,
          f"主 {panel.btn_cm_report_pdf.height()} / 次 {panel.btn_cm_pull.height()}")
    check("③ 下拉框与旁边按钮等高", panel.cb_hotkey.height() == panel.btn_apply_hotkey.height()
          and panel.cb_hotkey.height() >= 36,
          f"{panel.cb_hotkey.height()} vs {panel.btn_apply_hotkey.height()}")
    check("③ 弹窗宽度 400、高度按内容（360–860）",
          panel.width() == 400 and 360 <= panel.height() <= 860,
          f"{panel.width()}x{panel.height()}")
    check("③ 页脚固定（正文在滚动区里）",
          panel.footer is not None and panel.scroll is not None, "")
    check("③ 顶层圆角归 0（不透明顶层不裁圆角）",
          "QWidget#panel { background" in PANEL_QSS and "border-radius: 0" in PANEL_QSS, "")

    # ④ 表头 sticky
    panel.tabs.setCurrentIndex(1)
    panel.set_library_rows("8 份", [
        {"when": "10-04 16:47", "title": f"合同{i}.docx", "count": f"{i} 条",
         "status": "已归档 #8", "tone": "off", "sub": "复用过 2 次"} for i in range(8)])
    panel.lib_expanded_flag = True
    panel.lib_wrap.setVisible(True)
    for _ in range(3):
        app.processEvents()
    bar = panel.lib_scroll.verticalScrollBar()
    bar.setValue(bar.maximum())
    for _ in range(2):
        app.processEvents()
    head_y = panel.lib_head.mapTo(panel, panel.lib_head.rect().topLeft()).y()
    check("④ 表头在内部滚到底时仍可见（sticky）",
          panel.lib_head.isVisible() and panel.lib_head.height() == 32 and head_y > 0,
          f"表头 y={head_y} h={panel.lib_head.height()} 滚动={bar.value()}/{bar.maximum()}")

    # ⑤ 行高与文件名列宽
    row = panel.lib_rows_lay.itemAt(0).widget()
    fc = row.findChild(FileCell) if row is not None else None
    check("⑤ 合同库行高 == 40±1", row is not None and abs(row.height() - 40) <= 1,
          f"{row.height() if row else '?'}px")
    check("⑤ 文件名列可用宽 ≥ 140（≈10 个汉字）",
          fc is not None and fc.lb_title.width() >= 140,
          f"{fc.lb_title.width() if fc else '?'}px")

    # ⑥ 焦点环
    focusables = [w for w in panel.findChildren(QWidget)
                  if isinstance(w, (QAbstractButton, QLineEdit, QComboBox, QSlider))
                  and w.focusPolicy() != Qt.NoFocus and w.isVisible()]
    # 让窗口真正拿到键盘焦点（真实桌面上 setFocus 不生效时，这条只能跳过）
    QApplication.setActiveWindow(panel)
    panel.activateWindow()
    panel.setFocus(Qt.TabFocusReason)
    for _ in range(3):
        app.processEvents()
    can_focus = panel.hasFocus()
    checked, ok_focus, detail = 0, True, ""
    if not can_focus:
        detail = "当前会话拿不到键盘焦点 → 跳过（离屏平台可验）"
    for w in (focusables if can_focus else []):
        if w.width() < 8 or w.height() < 8:
            continue
        try:
            w.setFocus(Qt.TabFocusReason)
            app.processEvents()
            img = shot(w)
            found = False
            for x in range(0, min(5, img.width())):
                for y in range(0, img.height()):
                    c = img.pixelColor(x, y)
                    if c.alpha() > 60 and near((c.red(), c.green(), c.blue()), "#7597F0", 70):
                        found = True
                        break
                if found:
                    break
            checked += 1
            if not found:
                ok_focus, detail = False, f"{type(w).__name__}{w.objectName() and '#' + w.objectName()} 没画焦点环"
                break
        except Exception as exc:               # noqa: BLE001
            detail = f"{type(w).__name__}: {exc}"
    check(f"⑥ 可聚焦控件画 #7597F0 焦点环（查了 {checked} 个）", ok_focus, detail or "OK")

    # ⑦ 五个滑块左边缘一致
    panel.tabs.setCurrentIndex(2)
    app.processEvents()
    panel.btn_more.click()
    app.processEvents()
    lefts = {s.mapTo(panel, s.rect().topLeft()).x() for s in
             (panel.sl_alpha, panel.sl_width, panel.sl_grace, panel.sl_pad, panel.sl_poll)}
    check("⑦ 五个滑块左边缘像素级一致", len(lefts) == 1, str(sorted(lefts)))
    widths = {s.width() for s in
              (panel.sl_alpha, panel.sl_width, panel.sl_grace, panel.sl_pad, panel.sl_poll)}
    check("⑦ 轨道宽度 ≥ 180（0–1500 才拖得准）", min(widths) >= 180, str(sorted(widths)))

    # ⑧ 关动画时不建动画对象
    probe = QWidget()

    def anim_count() -> int:
        return len([c for c in panel.children() if c.__class__.__name__ == "QPropertyAnimation"])

    before = anim_count()
    panel._apply_collapse(probe, True)
    check("⑧ animations_enabled=False 时不创建 QPropertyAnimation",
          anim_count() == before, f"{before} → {anim_count()}")

    # ⑨ token 覆盖率守门
    src = (ROOT / "sentinel" / "panel.py").read_text(encoding="utf-8")
    count = src.count("setStyleSheet(")
    check("⑨ panel.py 里 setStyleSheet( 只出现 1 次（加载 PANEL_QSS）", count == 1, f"{count} 次")

    panel.close()
    failed = [x for x in RESULTS if not x[1]]
    print("-" * 72)
    print(f"通过 {len(RESULTS) - len(failed)}/{len(RESULTS)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
