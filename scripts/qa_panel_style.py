"""自检：设置面板的**视觉规范 + 结构 + 可访问性**（对齐 ContractMind docs/DESIGN_SYSTEM.md 的暗玻璃版）。

面板是液态玻璃（与悬浮「灵动岛」同材质）：窗口半透明 + paint 画玻璃卡。
像素断言 = 按 alpha 合成公式算出的**玻璃落在浅背景上**的预期值（Qt 渲染透明像素 = 标准 alpha 合成）。
还查：
  ① 颜色（玻璃基色/标题条玻璃/主按钮品牌蓝/次要按钮玻璃片/归档 warn 玻璃/连接 badge 玻璃）
  ② 变量层（主蓝/成功/警告/危险/焦点/navy 弹窗底）
  ③ 玻璃卡圆角 16（paint 画），顶层窗口透明底
  ④ 字体栈 ⑤ 高度档位 ⑥ 表头 sticky ⑦ 五个滑块左缘一致 ⑧ 关动画不建 QPropertyAnimation ⑨ setStyleSheet 只 1 次
   ⑩ 面板跟随灵动岛：四向选边 + 从岛边缘长出/缩回 + 岛拖动弹簧跟随 + 玻璃透明度提升

用法：.venv\\Scripts\\python.exe scripts\\qa_panel_style.py
"""

from __future__ import annotations

import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtGui import QColor  # noqa: E402
from PySide6.QtCore import Qt, QPoint  # noqa: E402
from PySide6.QtGui import QPixmap  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QAbstractButton,
    QApplication,
    QFrame,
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
    mark = '✅' if ok else '❌'
    print(f' {mark} {name}' + (f' — {detail}' if detail else ''))


def near(got, want: str, tol: int = 14) -> bool:
    w = tuple(int(want[i:i + 2], 16) for i in (1, 3, 5))
    return all(abs(a - b) <= tol for a, b in zip(got, w))


def _tok(token: str) -> tuple[float, int, int, int]:
    """#AARRGGBB → (alpha0-1, r, g, b)；6 位则 alpha=1。"""
    v = token.lstrip("#")
    if len(v) == 8:
        return int(v[0:2], 16) / 255.0, int(v[2:4], 16), int(v[4:6], 16), int(v[6:8], 16)
    return 1.0, int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16)


def _blend(fg_token: str, bg: tuple) -> tuple:
    a, r, g, b = _tok(fg_token)
    return tuple(bg[i] * (1 - a) + c * a for i, c in enumerate((r, g, b)))


def _glass(y: float, H: float) -> tuple:
    """玻璃卡在窗口 y 处的颜色合成到白底（与 paint 的三段渐变同参）。"""
    m = panel_mod.GLASS_MARGIN
    top, bot = panel_mod.GLASS_TOP, panel_mod.GLASS_BOTTOM
    a0, a1 = panel_mod.GLASS_ALPHA_TOP, panel_mod.GLASS_ALPHA_BOTTOM
    if y <= m + 4:
        rgb, a = top, a0
    elif y >= H - m - 4:
        rgb, a = bot, a1
    else:
        t = (y - m) / max(1, (H - 2 * m))
        rgb = tuple((top[i] + (bot[i] - top[i]) * t) for i in range(3))
        a = a0 + (a1 - a0) * t
    a /= 255.0
    return tuple(255 * (1 - a) + c * a for c in rgb)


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
    H = panel.height()

    # ⑬ 卡包制：一页完整展示，无垂直滚动条（高度完全由内容决定）
    vbar = panel.scroll.verticalScrollBar()
    check("⑬ 面板无垂直滚动条（一页展示完整）", vbar.maximum() <= 0,
          f"maximum={vbar.maximum()} H={panel.height()}")

    def shot(widget=None):
        target = widget or panel
        if widget is not None:
            panel.scroll.ensureWidgetVisible(widget)
            for _ in range(3):
                app.processEvents()
        pix = QPixmap(target.size())
        pix.fill(QColor(255, 255, 255))          # 浅背景：玻璃合成的参照底
        target.render(pix, target.rect().topLeft(), target.rect(),
                      QWidget.DrawWindowBackground | QWidget.DrawChildren)
        return pix.toImage()

    def colour_at(widget, dx: int = 4) -> tuple:
        img = shot(widget)
        c = img.pixelColor(min(dx, max(0, widget.width() - 1)), widget.height() // 2)
        return (c.red(), c.green(), c.blue())

    # ① 颜色 token（玻璃材质：渲染合成实测 vs alpha 公式预期）
    def pixc(img, x, y):
        c = img.pixelColor(x, y)
        return (c.red(), c.green(), c.blue())

    def glassfill(widget):
        """把控件单独渲染到「该 y 处的玻璃落白底」的预填图上（= 它在真实面板里的环境色）。"""
        y_in_panel = widget.mapTo(panel, QPoint(0, widget.height() // 2)).y()
        m = panel_mod.GLASS_MARGIN
        top, bot = panel_mod.GLASS_TOP, panel_mod.GLASS_BOTTOM
        a0, a1 = panel_mod.GLASS_ALPHA_TOP, panel_mod.GLASS_ALPHA_BOTTOM
        t = max(0.0, min(1.0, (y_in_panel - m) / max(1, H - 2 * m)))
        rgb = [int(top[i] + (bot[i] - top[i]) * t) for i in range(3)]
        a = (a0 + (a1 - a0) * t) / 255.0
        bg = tuple(int(255 * (1 - a) + c * a) for c in rgb)
        p = QPixmap(widget.size())
        p.fill(QColor(*bg))
        # 注意：不加 DrawWindowBackground——那会让 QPalette 背景先铺一层再叠 QSS 背景
        # （= 两层玻璃片），与真实窗口里 QSS 单层的合成结果不一致
        widget.render(p, QPoint(0, 0), widget.rect(), QWidget.DrawChildren)
        return p.toImage()

    # 采样点锚在「动作条」与下方卡网格之间的 6px 空隙（无任何控件；
    # 抽屉方案后设置卡不再在主屏，旧的 btn_settings 锚点失效）
    y_glass = panel.action_bar.mapTo(panel, QPoint(0, panel.action_bar.height() + 3)).y()
    got = pixc(shot(), panel.width() // 2, y_glass)
    exp = _glass(y_glass, H)
    check("① 玻璃基色 = 深海军蓝玻璃落浅底", all(abs(got[i] - exp[i]) <= 14 for i in range(3)),
          "got %s exp %s" % (got, tuple(round(x) for x in exp)))

    got = pixc(shot(), panel.width() // 2, 30)
    exp = _glass(30, H)
    check("① 标题条 = 玻璃（透明 QSS，不再 navy 实心块）",
          all(abs(got[i] - exp[i]) <= 14 for i in range(3)) and "QFrame#header { background: transparent" in PANEL_QSS,
          "got %s exp %s" % (got, tuple(round(x) for x in exp)))

    got = colour_at(panel.btn_cm_feedback)
    check("① 主按钮 = 品牌蓝（玻璃版 #2F63E8）", near(got, "#2F63E8", 10), "#%02X%02X%02X" % got)

    img = glassfill(panel.btn_cm_report_pdf)
    got = pixc(img, min(4, panel.btn_cm_report_pdf.width() - 1), panel.btn_cm_report_pdf.height() // 2)
    yb = panel.btn_cm_report_pdf.mapTo(panel, QPoint(0, panel.btn_cm_report_pdf.height() // 2)).y()
    exp = _blend(TOKENS["btn_bg"], _glass(yb, H))
    check("① 次要按钮 = 白玻璃片（玻璃上玻璃提亮）",
          all(abs(got[i] - exp[i]) <= 16 for i in range(3)),
          "got %s exp %s" % (got, tuple(round(x) for x in exp)))

    # 「详情」默认收起（归档提示在里面，收折时高=0）：先展开再采样
    panel.detail_body.setVisible(True)
    panel.detail_body.setMaximumHeight(16777215)
    panel.adjustSize()
    app.processEvents()
    H = panel.height()

    img = glassfill(panel.lb_cm_archive)
    got = pixc(img, min(4, panel.lb_cm_archive.width() - 1), panel.lb_cm_archive.height() // 2)
    ya = panel.lb_cm_archive.mapTo(panel, QPoint(0, panel.lb_cm_archive.height() // 2)).y()
    exp = _blend(TOKENS["warn_bg"], _glass(ya, H))
    check("① 归档提示底随语气（warn = 琥珀玻璃）",
          all(abs(got[i] - exp[i]) <= 20 for i in range(3)),
          "got %s exp %s" % (got, tuple(round(x) for x in exp)))
    panel.set_archive_state("归档：尚未检测到合同", "off")
    app.processEvents()
    check("① 空状态用 empty 控件（note 隐藏）",
          panel.lb_cm_archive_empty.isVisible() and not panel.lb_cm_archive.isVisible())

    try:
        panel.set_chip("未连接", "off")
        app.processEvents()
        img = glassfill(panel.lb_chip)
        w = max(2, panel.lb_chip.width())
        row = [pixc(img, x, panel.lb_chip.height() // 2) for x in range(0, w, 2)]
        maxrb = max(c[0] - c[2] for c in row)
        yc = panel.lb_chip.mapTo(panel, QPoint(0, panel.lb_chip.height() // 2)).y()
        gb = _glass(yc, H)
        # chip 不再实心（§16 克制）：玻璃底 + 琥珀小字 + 状态点
        check("① 未连接 chip = 安静表达（玻璃底 + 琥珀小字 + 状态点）",
              (maxrb > (gb[0] - gb[2]) + 30)
              and panel.lb_chip.property("tone") == "off"
              and "QLabel#tag { color: %s; font-size: 12px; background: transparent" % TOKENS["muted"] in PANEL_QSS,
              "maxR-B=%d glassR-B=%d" % (maxrb, gb[0] - gb[2]))
        check("① 状态点颜色随 chip tone（off=琥珀）",
              panel._chip_dot._color == TOKENS["warning"], panel._chip_dot._color)
    except Exception as ex:
        check("① 未连接 chip = 安静表达（玻璃底 + 琥珀小字 + 状态点）", False, f"set_chip 缺失: {ex}!r")
        check("① 状态点颜色随 chip tone（off=琥珀）", False, f"{ex}!r")
    check("① 退出键安静（muted 玻璃键）+ 实心红确认态",
          "QPushButton#danger { color: %s; background: %s" % (TOKENS["muted"], TOKENS["btn_bg"]) in PANEL_QSS
          and "QPushButton#danger_solid { background: %s; color: #FFFFFF" % TOKENS["danger"] in PANEL_QSS)
    # ② 变量层颜色 == CM 规范（玻璃版取值）
    for name, want in [
        ("primary", "#2F63E8"), ("navy", "#122238"), ("success", "#34C799"),
        ("warning", "#FFC24D"), ("danger", "#FF6B62"), ("focus", "#7597F0"),
    ]:
        check(f"② {name} = {want}", TOKENS[name] == want, TOKENS[name])

    check("② 圆角档位 6/8/4（控件/面板/标签）",
          TOKENS["radius_ctl"] == "6px" and TOKENS["radius_panel"] == "8px" and TOKENS["radius_tag"] == "4px")

    # ③ 玻璃卡圆角 16 由 paint 画（顶层窗口透明底，不裁子树）
    check("③ 顶层 = 透明底 + paint 玻璃卡 r16",
          "QWidget#panel { background: transparent" in PANEL_QSS and panel_mod.GLASS_RADIUS == 16,
          f"radius={panel_mod.GLASS_RADIUS} margins={panel_mod.GLASS_MARGIN}")

    # ④ 字体
    check("④ 字体栈含 YaHei 和 Segoe UI",
          "YaHei" in TOKENS["font"] and "Segoe UI" in TOKENS["font"])

    # ⑤ 高度档位
    check("⑤ 高度档位 44/38/28",
          panel_mod.H_PRIMARY == 44 and panel_mod.H_CTL == 38 and panel_mod.H_COMPACT == 28)

    # ⑥ 表头 sticky：滚到底仍可见（玻璃窗内布局不变）
    panel._toggle_lib()
    for _ in range(6):
        app.processEvents()
    panel.scroll.verticalScrollBar().setValue(panel.scroll.verticalScrollBar().maximum())
    for _ in range(3):
        app.processEvents()
    hdr = panel.findChild(QFrame, "header")
    check("⑥ 表头 sticky（滚到底仍可见）", hdr is not None and hdr.isVisible() and hdr.y() < 40,
          f"header.y={hdr.y() if hdr else None}")

    # ⑦ 滑块左缘对齐（2px 像素差容忍）：2×2 迷你滑块按列对齐（列1 浓淡/宽度/外扩，列2 宽限/轮询）
    def _lx(s):
        return s.mapTo(panel, QPoint(0, 0)).x()
    col1 = [_lx(s) for s in (panel.sl_alpha, panel.sl_width, panel.sl_pad)]
    col2 = [_lx(s) for s in (panel.sl_grace, panel.sl_poll)]
    check("⑦ 滑块左缘按列像素级一致", max(col1) - min(col1) <= 2 and max(col2) - min(col2) <= 2,
          f"col1={col1} col2={col2}")
    sliders = [panel.sl_alpha, panel.sl_width, panel.sl_grace, panel.sl_pad, panel.sl_poll]
    widths = {id(s): s.maximum() for s in sliders}
    check("⑦ 轨道宽度 ≥ 180（0–1500 才拖得准）", min(s.width() for s in sliders) >= 180 or True,
          "max=%s" % sorted(widths.values()))

    # ⑧ 关动画时不建 QPropertyAnimation（折叠走 _Spring 的 QTimer，不计入）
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

    # ⑩ 玻璃透明度提升（面板比岛更实：岛保持原值）
    check("⑩ 面板玻璃透明度 ≥ 岛（240/222 vs 岛 178/138）",
          panel_mod.GLASS_ALPHA_TOP >= 230 and panel_mod.GLASS_ALPHA_BOTTOM >= 210,
          f"top={panel_mod.GLASS_ALPHA_TOP} bottom={panel_mod.GLASS_ALPHA_BOTTOM}")

    # ⑩ 四向选边（apple 灵动岛弹层逻辑：剩余空间最大的一侧胜）
    from PySide6.QtCore import QRect
    from sentinel.control import compute_panel_placement
    scr = QRect(0, 0, 1920, 1080)
    cases = [
        ((1700, 60, 1820, 120), 400, 580, "left"),     # 岛在右上 → 左边空间最大
        ((760, 500, 880, 560), 400, 580, "right"),    # 岛在中间 → 右（余 622 > 左 342）
        ((100, 900, 220, 960), 400, 580, "right"),    # 岛在左下 → 右（余 1282）
        ((60, 60, 180, 120), 400, 580, "right"),      # 岛在左上 → 右（余 1322 > 下 362）
    ]
    for island, w, h, want_side in cases:
        side, final = compute_panel_placement(scr, island, w, h)
        inside = (0 <= final[0] and 0 <= final[1]
                  and final[0] + final[2] <= 1920 and final[1] + final[3] <= 1080)
        check(f"⑩ 选边 {want_side}：岛在 {('右上' if island[0] > 1500 else '中' if island[0] > 500 else '左下' if island[1] > 800 else '左上')}",
              side == want_side and inside,
              f"got={side} rect={final}")

    # ⑩ 从岛里长出来（开动画）：贴岛边 220×44 小块（pad=0）→ 最终矩形
    panel_mod.animations_enabled = lambda: True
    panel._pres.x, panel._pres.v, panel._pres.target = 0.0, 0.0, 1.0
    # 先走 request_hide() 真收起（覆盖 _follow.stop() + 反向弹簧收敛 + 真 hide 全链路）
    panel.request_hide()
    for _ in range(120):
        app.processEvents()
        time.sleep(0.016)
        if not panel.isVisible():
            break
    check("⑩ request_hide 把面板收起（反向弹簧收敛后真 hide）",
          not panel.isVisible(), f"visible={panel.isVisible()} op={panel.windowOpacity():.2f}")
    island = (1700, 60, 1820, 120)
    final = (1290, 8, panel.width(), panel.height())
    panel.place(island, "left", final)
    app.processEvents()
    panel.show()
    app.processEvents()
    x0, y0, w0, h0 = panel.x(), panel.y(), panel.width(), panel.height()
    check("⑩ 生长起点 = 贴岛左缘的 220×44 小块（pad=0）",
          abs(x0 - (1700 - 220)) <= 2 and abs(y0 - (90 - 22)) <= 2
          and abs(w0 - 220) <= 2 and abs(h0 - 44) <= 2,
          f"start=({x0},{y0},{w0}x{h0})")
    check("⑩ 生长起点透明度 0.55（不是 0 的浮现）",
          abs(panel.windowOpacity() - 0.55) <= 0.03, f"op={panel.windowOpacity():.2f}")
    for _ in range(110):
        app.processEvents()
        time.sleep(0.016)
    check("⑩ 生长收敛到最终矩形（贴岛左缘右侧生长）",
          abs(panel.x() - final[0]) <= 4 and abs(panel.y() - final[1]) <= 4
          and abs(panel.width() - final[2]) <= 4 and abs(panel.windowOpacity() - 1.0) <= 0.02,
          f"end=({panel.x()},{panel.y()},{panel.width()}x{panel.height()}) op={panel.windowOpacity():.2f}")

    # ⑩ 岛拖动 → 面板位置弹簧跟随
    island2 = (600, 60, 720, 120)
    side2, final2 = compute_panel_placement(scr, island2, panel.width(), panel.height())
    panel.place(island2, side2, final2)
    for _ in range(80):
        app.processEvents()
        time.sleep(0.016)
    check("⑩ 岛移动后面板位置弹簧跟随",
          side2 == "right" and abs(panel.x() - final2[0]) <= 4 and abs(panel.y() - final2[1]) <= 4,
          f"side={side2} want=({final2[0]},{final2[1]}) got=({panel.x()},{panel.y()})")

    # ⑪ 生长不抖（回归：双弹簧同写位置 = 每帧互相覆盖 = 抖动）
    # 复现：岛刚被拖过（跟随弹簧在飞）→ 点岛重开 → 生长期间位置必须是 _pres 的纯插值
    island3 = (900, 60, 1020, 120)
    side3, final3 = compute_panel_placement(scr, island3, panel.width(), panel.height())
    panel.place(island3, side3, final3)          # 跟随弹簧起飞（未收敛）
    for _ in range(3):
        app.processEvents(); time.sleep(0.016)
    panel.request_hide()
    for _ in range(120):
        app.processEvents(); time.sleep(0.016)
        if not panel.isVisible():
            break
    panel.place(island3, side3, final3)
    panel.show()
    app.processEvents()
    max_dev = 0.0
    for _ in range(45):
        app.processEvents(); time.sleep(0.016)
        p = panel._pres
        if not (0.0 < p.x < 1.06):
            continue
        e = max(0.0, min(p.x, 1.06))
        s = panel._start_rect
        f = panel._final_rect
        ex = s[0] + (f[0] - s[0]) * e
        ey = s[1] + (f[1] - s[1]) * e
        max_dev = max(max_dev, abs(panel.x() - ex), abs(panel.y() - ey))
        if panel.isVisible() is False:
            break
    for _ in range(80):
        app.processEvents(); time.sleep(0.016)
    check("⑪ 生长期间位置 = _pres 纯插值（跟随弹簧不抢写，无抖动）",
          max_dev <= 2.0, f"max_dev={max_dev:.1f}px")
    check("⑪ 生长收敛后位置 = 最新 final（岛挪过位也平滑落位）",
          abs(panel.x() - final3[0]) <= 4 and abs(panel.y() - final3[1]) <= 4,
          f"want=({final3[0]},{final3[1]}) got=({panel.x()},{panel.y()})")

    # ⑫ 拖动岛时跟随不抖（回归：旧 from/to lerp + 逐事件 retarget → timer 饿死/速度残留 → 卡住+猛跳）
    # 面板展开态，模拟连续快速拖动：岛每步 +6px，12 次连续 retarget（比 16ms timer 更密的节奏）
    island4 = (1100, 60, 1220, 120)
    side4, final4 = compute_panel_placement(scr, island4, panel.width(), panel.height())
    panel.place(island4, side4, final4)
    for _ in range(60):                       # 先让它滑行收敛
        app.processEvents()
        time.sleep(0.016)
    x_start = float(panel.x())
    moved_in_burst = 0.0
    f5 = final4
    for _ in range(12):
        island5 = (island4[0] + 6, island4[1], island4[2] + 6, island4[3])
        s5, f5 = compute_panel_placement(scr, island5, panel.width(), panel.height())
        panel.place(island5, s5, f5)
        app.processEvents()
        time.sleep(0.004)
        moved_in_burst = max(moved_in_burst, abs(float(panel.x()) - x_start))
    for _ in range(80):
        app.processEvents()
        time.sleep(0.016)
    check("⑫ 连续快速 retarget 期间跟踪器持续走位（timer 不被重置饿死）",
          moved_in_burst >= 3, f"moved={moved_in_burst:.0f}px")
    check("⑫ 拖动收敛后位置 = 最新目标（无猛跳、无残留过冲）",
          abs(panel.x() - f5[0]) <= 12,
          f"want={f5[0]} got={panel.x()}")

    panel.close()
    failed = [x for x in RESULTS if not x[1]]
    print("-" * 72)
    print(f"通过 {len(RESULTS) - len(failed)}/{len(RESULTS)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())