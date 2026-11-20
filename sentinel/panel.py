"""设置面板 —— 液态玻璃（与悬浮「灵动岛」同材质）+ 苹果式交互（弹簧/可打断/按压反馈）。

这一版把"设计变量层"放在最上面（`TOKENS`），QSS 与自绘控件全部从它取值，
所以调一处颜色 = 全局一致，不会再出现"分隔线灰度不统一""蓝是浏览器原生蓝"这类问题。

与 Web 规范的对应关系（Qt 没有的东西就用等价手段实现，逐条写在注释里）：

| Web 规范 | 这里的做法 |
|---|---|
| `:root` CSS 变量 | `TOKENS` 字典 + `build_qss()`，`qa_panel_style.py` 会断言取值 |
| `font-variant-numeric: tabular-nums` | `tabular()`：`QFont.setFeature(QFont.Tag("tnum"), 1)`；另加"数值列右对齐 + 定宽" |
| `el-checkbox` 自绘视觉 | `TokenCheckBox`：16×16、radius 4、选中 #2457D6 + 手绘白色对勾 SVG 路径 |
| `el-switch` | `TokenSwitch`：44×22、滑块 18px 白圆、150ms 动画（系统关动画时不转） |
| `el-slider` | QSS 轨道 6px + 16px 白圆 handle（QSS 无 box-shadow，用 1px 描边近似） |
| `grid-template-columns` | `QGridLayout` + `setColumnMinimumWidth`（96/1fr/52、62/1fr/40/84、22/46/1fr） |
| `position: sticky` footer | 页脚放在滚动区**外面**，永远可见（等价效果） |
| `lucide` SVG 图标 | `paint_icon()` 用 QPainter 画同一套线性图标（16px、stroke 1.6），不引入资源文件 |
| `@media (prefers-reduced-motion)` | 读 Windows 的 `MinAnimate`（关掉系统动画就不做过渡） |
| `:focus-visible` outline | QSS 的 `:focus` 用 `--focus` 描边（Qt 无 outline-offset，用 3px 边框近似） |
"""

from __future__ import annotations

import math
import os
import re
import threading
import time

_T0 = time.monotonic()


import sys
from PySide6.QtCore import (
    QEvent,
    QLineF,
    QPoint,
    Property,
    QEasingCurve,
    QPropertyAnimation,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QStyle,
    QStyleOptionButton,
    QVBoxLayout,
    QWidget,
)

# --------------------------------------------------------------------------- 设计变量层
TOKENS: dict[str, str] = {
    # 液态玻璃（暗玻璃版）——窗口半透明，玻璃材质由 paint 绘制（与悬浮「灵动岛」同源材质）
    # 颜色用 8 位 #AARRGGBB（alpha 在前）：QSS 与自绘同取一处，玻璃上的控件自动适配暗底
    "primary": "#2F63E8",
    "primary_hover": "#3E74F2",
    "ink": "#F2FFFFFF",
    "muted": "#9EFFFFFF",
    "line": "#24FFFFFF",
    "bg": "#0B0F18",
    "panel": "transparent",
    "navy": "#122238",
    "navy_active": "#24466D",
    "danger": "#FF6B62",
    "warning": "#FFC24D",
    "success": "#34C799",
    "focus": "#7597F0",
    "radius_ctl": "6px",
    "radius_panel": "8px",
    "radius_tag": "4px",
    "field_line": "#33FFFFFF",
    "field_bg": "#17FFFFFF",
    "btn_bg": "#17FFFFFF",
    "btn_hover": "#21FFFFFF",
    "pill_bg": "#1FFFFFFF",
    "pill_ink": "#CCFFFFFF",
    "chip_line": "#73F0B429",
    "chip_ink": "#FFC24D",
    "navy_text": "#9EFFFFFF",
    "navy_dot_on": "#34C799",
    "navy_hover_bg": "#1B324E",
    "navy_hover_ink": "#76A5FF",
    "eyebrow": "#8CFFFFFF",
    "hover_bg": "#14FFFFFF",
    "pressed_bg": "#0DFFFFFF",
    "disabled_ink": "#66FFFFFF",
    "success_bg": "#2934C799",
    "warn_bg": "#2EF0B429",
    "danger_bg": "#29FF453A",
    "banner_ink": "#FFC24D",
    "note_bg": "#14FFFFFF",
    "note_line": "#29FFFFFF",
    "note_ink": "#B3FFFFFF",
    "card_bg": "#12FFFFFF",
    "row_line": "#1EFFFFFF",
    "row_hover": "#14FFFFFF",
    "skeleton": "#1AFFFFFF",
    "tag_line": "#2EFFFFFF",
    "tag_bg": "#14FFFFFF",
    "tag_ink": "#B3FFFFFF",
    "file_bg": "#14FFFFFF",
    "file_line": "#2EFFFFFF",
    "file_ink": "#76A5FF",
    "track_off": "#40FFFFFF",
    "font": '"Inter", "Segoe UI", "Microsoft YaHei", "PingFang SC", sans-serif',
}

# 玻璃材质（面板与灵动岛同一组参数：半透明深海军蓝 + 顶部 specular 高光 + 底部内阴影）
GLASS_TOP = (19, 26, 40)
GLASS_BOTTOM = (9, 12, 20)
GLASS_ALPHA_TOP = 240
GLASS_ALPHA_BOTTOM = 222
GLASS_RADIUS = 16
GLASS_MARGIN = 12

PANEL_WIDTH = 400
# 高度口径统一（写进 docs/03）：默认 580，展开合同库/风险清单时放宽到 760，都不超过屏高-32
PANEL_MAX_HEIGHT = 580
PANEL_MAX_HEIGHT_EXPANDED = 760
HEADER_H = 56
# 控件高度三档（对齐 Element Plus）：主操作 44 / 常规 38 / 紧凑 28
H_PRIMARY = 44
H_CTL = 38
H_COMPACT = 28

# 字体：模块级建一次，自绘与 QSS 同源（否则拉丁数字字形不同，pill 宽度会抖）
UI_FONT = QFont()
UI_FONT.setFamilies(["Inter", "Segoe UI", "Microsoft YaHei", "PingFang SC"])
UI_FONT.setPixelSize(14)


def ui_font(size: int = 14, weight: int = 400, spacing: float = 0.0) -> QFont:
    """按需取一个字体（带缓存）：字距用 QFont.setLetterSpacing —— QSS 里根本没有这个属性。"""
    key = (int(size), int(weight), round(float(spacing), 2))
    got = _FONT_CACHE.get(key)
    if got is not None:
        return got
    f = QFont()
    f.setFamilies(["Inter", "Segoe UI", "Microsoft YaHei", "PingFang SC"])
    f.setPixelSize(int(size))
    f.setWeight(QFont.Weight(int(weight)))
    if spacing:
        f.setLetterSpacing(QFont.AbsoluteSpacing, float(spacing))
    _FONT_CACHE[key] = f
    return f


_FONT_CACHE: dict[tuple, QFont] = {}


def build_qss(t: dict[str, str] = TOKENS) -> str:
    """把变量层渲染成一份 QSS。

    注意：**QSS 不支持 letter-spacing**（会被静默忽略），字距一律在代码里用
    `ui_font(..., spacing=…)` 设置；字重也别写 650（YaHei 只有 Light/Regular/Bold）。
    """
    return f"""
 /* ContractSentinel 设置面板 —— 液态玻璃：整块窗口是深海军蓝玻璃（与悬浮「灵动岛」同材质）。
    窗口半透明、DWM blur-behind 虚化背后桌面；圆角/高光/内阴影由 paint 画。
    全部取值来自 TOKENS 的暗玻璃版（ContractMind 规范色族：navy/蓝/琥珀/红/绿）。 */
 QWidget#panel {{ background: transparent; border: none; border-radius: 0; }}
 QFrame#header {{ background: transparent; border: none; }}
 QWidget#body {{ background: transparent; }}
 QFrame#footer {{ background: transparent; border-top: 1px solid {t['line']}; }}

 QLabel {{ color: {t['ink']}; font-family: {t['font']}; font-size: 14px; }}
 QLabel#title {{ color: #FFFFFF; font-size: 16px; font-weight: 600; }}
  QLabel#docName {{ color: #FFFFFF; font-size: 14px; font-weight: 500; }}
 QLabel#navyText {{ color: {t['navy_text']}; font-size: 12px; }}
   QLabel#navyText[tone="warn"] {{ color: {t['warning']}; }}
   QLabel#navyText[tone="off"] {{ color: {t['warning']}; }}
 QLabel#muted {{ color: {t['muted']}; font-size: 12px; }}
 QLabel#hint {{ color: {t['muted']}; font-size: 12px; }}
 QLabel#eyebrow {{ color: {t['eyebrow']}; font-size: 12px; font-weight: 700; }}
 QLabel#pill {{ color: {t['pill_ink']}; font-size: 12px; background: {t['pill_bg']};
                border-radius: {t['radius_tag']}; padding: 2px 7px; }}
 QLabel#badge {{ border-radius: {t['radius_tag']}; padding: 2px 7px; font-size: 12px;
                 font-weight: 600; color: {t['muted']}; background: {t['pill_bg']}; }}
 QLabel#badge[tone="success"] {{ color: {t['success']}; background: {t['success_bg']}; }}
 QLabel#badge[tone="warn"] {{ color: {t['warning']}; background: {t['warn_bg']}; }}
 QLabel#badge[tone="danger"] {{ color: {t['danger']}; background: {t['danger_bg']}; }}
 QLabel#badge[tone="off"] {{ color: {t['muted']}; background: {t['pill_bg']}; }}
 /* 状态 chip 走「状态点 + 小字」的安静表达（§16 克制：玻璃面上只留一个蓝实色 + 状态点） */
 QLabel#tag {{ color: {t['muted']}; font-size: 12px; background: transparent;
               border: none; padding: 0; }}
 QLabel#tag[tone="warn"] {{ color: {t['warning']}; }}
 QLabel#tag[tone="off"] {{ color: {t['warning']}; }}
 QLabel#tag[tone="success"] {{ color: {t['success']}; }}
 QLabel#tag[tone="danger"] {{ color: {t['danger']}; }}
   QLabel#keycap {{ color: {t['pill_ink']}; background: {t['pill_bg']};
                    border: 1px solid {t['field_line']}; border-radius: 4px;
                    padding: 0 6px; font-size: 12px; }}
   QLabel#note {{ color: {t['note_ink']}; font-size: 13px; background: {t['note_bg']};
                border: 1px solid {t['note_line']}; border-radius: {t['radius_tag']};
                padding: 8px 12px; }}
 QLabel#note[tone="success"] {{ color: {t['success']}; background: {t['success_bg']};
                               border-color: rgba(52,199,153,0.30); }}
 QLabel#note[tone="warn"] {{ color: {t['warning']}; background: {t['warn_bg']};
                            border-color: {t['chip_line']}; }}
 QLabel#note[tone="busy"] {{ color: {t['navy_hover_ink']}; }}
 QLabel#empty {{ color: {t['muted']}; font-size: 12px; padding: 26px 12px; }}
 QLabel#banner {{ color: {t['banner_ink']}; font-size: 12px; background: {t['warn_bg']};
                  border-radius: {t['radius_tag']}; padding: 8px 12px; }}
 QLabel#score {{ font-size: 18px; font-weight: 600; color: {t['ink']}; }}
 QLabel#score[tone="danger"] {{ color: {t['danger']}; }}
 QLabel#score[tone="warn"] {{ color: {t['warning']}; }}
 QLabel#score[tone="success"] {{ color: {t['success']}; }}
 QLabel#kbd {{ color: {t['pill_ink']}; font-size: 12px; background: {t['pill_bg']};
               border: 1px solid {t['field_line']}; border-radius: 3px; padding: 0 5px; }}
 QLabel#riskName {{ color: {t['ink']}; font-size: 13px; }}
 QLabel#riskNote {{ color: {t['muted']}; font-size: 12px; }}
 QLabel#rowTitle {{ color: {t['ink']}; font-size: 14px; font-weight: 500; }}
 QLabel#cellSub {{ color: {t['muted']}; font-size: 12px; }}
 QLabel#skeleton {{ background: {t['skeleton']}; border-radius: 4px; }}
 QWidget#tableHead {{ background: {t['card_bg']}; }}

 /* 设置抽屉：比面板玻璃更实（压过底下的卡片不能透） */
 QWidget#drawer {{ background: rgba(12,19,30, 250); border: 1px solid rgba(255,255,255,30);
              border-radius: 14px; }}

 QCheckBox {{ color: {t['ink']}; font-family: {t['font']}; font-size: 14px;
              spacing: 10px; padding: 5px 0; }}
 QCheckBox:disabled {{ color: {t['disabled_ink']}; }}

 /* Apple §1：按压反馈在 :pressed 瞬间给出，不等 release */
 QPushButton {{ background: {t['btn_bg']}; color: {t['ink']}; border: 1px solid {t['field_line']};
                border-radius: {t['radius_ctl']}; padding: 0 14px; min-height: {H_CTL - 2}px;
                max-height: {H_CTL - 2}px;
                font-family: {t['font']}; font-size: 14px; font-weight: 500; }}
 QPushButton:hover {{ border-color: rgba(255,255,255,0.40); color: #FFFFFF; background: {t['btn_hover']}; }}
 QPushButton:pressed {{ background: {t['pressed_bg']}; border-color: rgba(255,255,255,0.25); }}
 QPushButton:focus {{ border-color: {t['focus']}; }}
 QPushButton:disabled {{ color: {t['disabled_ink']}; border-color: rgba(255,255,255,0.12); }}
 QPushButton#primary {{ background: {t['primary']}; color: #FFFFFF;
                        border: 1px solid {t['primary']}; font-weight: 500; }}
 QPushButton#primary:hover {{ background: {t['primary_hover']}; border-color: {t['primary_hover']};
                              color: #FFFFFF; }}
 QPushButton#primary:focus {{ border-color: {t['focus']}; }}
 /* 「退出组件」默认是安静的玻璃键（hover 才显红）；二次确认切成实心红 */
 QPushButton#danger {{ color: {t['muted']}; background: {t['btn_bg']};
                      border: 1px solid {t['field_line']}; }}
 QPushButton#danger:hover {{ color: {t['danger']}; border-color: rgba(255,69,58,0.40);
                             background: {t['danger_bg']}; }}
 QPushButton#danger:focus {{ border-color: {t['focus']}; }}
 QPushButton#danger_solid {{ background: {t['danger']}; color: #FFFFFF;
                             border: 1px solid {t['danger']}; font-weight: 600; }}
 QPushButton#danger_solid:hover {{ background: #E8554D; border-color: #E8554D; color: #FFFFFF; }}
 QPushButton#danger_solid:focus {{ border-color: {t['focus']}; }}
 QPushButton#icon {{ background: transparent; border: none; padding: 0; }}
 QPushButton#flat {{ background: transparent; border: none; padding: 0 4px;
                     color: {t['eyebrow']}; font-size: 12px; font-weight: 700; }}
 QPushButton#flat:hover {{ color: {t['navy_hover_ink']}; }}
 QPushButton#primary_big {{ background: {t['primary']}; color: #FFFFFF;
                            border: 1px solid {t['primary']}; min-height: {H_PRIMARY - 2}px;
                            max-height: {H_PRIMARY - 2}px; font-size: 14px; font-weight: 600; }}
 QPushButton#primary_big:hover {{ background: {t['primary_hover']}; border-color: {t['primary_hover']}; }}
 QPushButton#primary_big:focus {{ border-color: {t['focus']}; }}
 QPushButton#compact {{ min-height: {H_COMPACT - 2}px; max-height: {H_COMPACT - 2}px; padding: 0 10px;
                        font-size: 12px; }}
 QPushButton#compact:focus {{ border-color: {t['focus']}; }}

 QLineEdit, QComboBox {{ background: {t['field_bg']}; color: {t['ink']};
                         border: 1px solid {t['field_line']}; border-radius: {t['radius_ctl']};
                         padding: 0 10px; min-height: {H_CTL - 2}px; max-height: {H_CTL - 2}px;
                         font-family: {t['font']}; font-size: 14px; }}
 QLineEdit:hover, QComboBox:hover {{ border-color: rgba(255,255,255,0.35); }}
 QLineEdit:focus, QComboBox:focus {{ border-color: {t['focus']}; }}
 QLineEdit:disabled, QComboBox:disabled {{ color: {t['disabled_ink']}; }}
 QComboBox::drop-down {{ border: none; width: 22px; }}
 QComboBox QAbstractItemView {{ border: 1px solid rgba(255,255,255,0.22); border-radius: {t['radius_ctl']};
                                background: {t['navy']}; selection-background-color: rgba(77,125,247,0.38);
                                selection-color: #FFFFFF; outline: none; padding: 4px; }}

 QSlider::groove:horizontal {{ height: 6px; background: {t['track_off']}; border-radius: 3px; }}
 QSlider::sub-page:horizontal {{ background: {t['primary']}; border-radius: 3px; }}
 QSlider::handle:horizontal {{ width: 16px; height: 16px; margin: -5px 0; border-radius: 8px;
                               background: #FFFFFF; border: 1px solid rgba(255,255,255,0.45); }}
 QSlider::handle:horizontal:hover {{ border-color: {t['primary']}; }}
 QSlider:focus {{ border: none; }}

 QFrame#sep {{ background: {t['line']}; max-height: 1px; border: none; }}
 QFrame#rowline {{ background: {t['row_line']}; max-height: 1px; border: none; }}
 QScrollArea {{ border: none; background: transparent; }}
    QWidget#card {{ background: rgba(255, 255, 255, 0.05); border: 1px solid rgba(255, 255, 255, 0.09); border-radius: 12px; }}
 QScrollBar:vertical {{ background: transparent; width: 8px; margin: 2px 0; }}
 QScrollBar::handle:vertical {{ background: rgba(255,255,255,0.26); border-radius: 4px; min-height: 24px; }}
 QScrollBar::handle:vertical:hover {{ background: rgba(255,255,255,0.40); }}
 QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; }}
 QToolTip {{ background: rgba(18,34,56,0.97); color: #FFFFFF; border: 1px solid rgba(255,255,255,0.16);
            padding: 5px 8px; border-radius: {t['radius_tag']}; font-family: {t['font']}; font-size: 12px; }}
 """


PANEL_QSS = build_qss()

# --------------------------------------------------------------------------- 小工具


def set_tone(widget, tone: str, prop: str = "tone") -> None:
    """动态属性 + 重新 polish：颜色全部回到变量层，不再用内联 setStyleSheet。

    QSS 里写 `QLabel#badge[tone="success"]`，切状态时改属性再 unpolish/polish。
    好处：将来做高对比主题只改变量层；`qa_panel_style.py` 也能直接断言 QSS。
    """
    if widget.property(prop) == tone:
        return
    widget.setProperty(prop, tone)
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


def tabular(label: QLabel) -> QLabel:
    """数值列用等宽数字（规范的 tabular-nums）；失败要吭声，不能静默失效。"""
    f = QFont(label.font())
    try:
        f.setFeature(QFont.Tag("tnum"), 1)
    except Exception as exc:                   # noqa: BLE001
        print(f"[warn] tabular-nums 不可用（{type(exc).__name__}）：数字列可能不齐", flush=True)
    label.setFont(f)
    return label


def animations_enabled() -> bool:
    """系统的"显示动画"关掉时不做过渡（等价于 Web 的 prefers-reduced-motion）。"""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\Desktop\WindowMetrics") as k:
            return str(winreg.QueryValueEx(k, "MinAnimate")[0]) != "0"
    except Exception:
        return True


def paint_icon(painter: QPainter, name: str, rect: QRectF, color: str,
               width: float | None = None) -> None:
    """一套极简线性图标（等价 lucide），不引入资源文件。

    * 坐标全用浮点（QLineF/QRectF）：1.6px 描边落在整数坐标上会偏半像素；
    * 描边按尺寸等比：stroke = 1.6 * 边长/16（14px 图标 → 1.4），光学粗细一致。
    """
    box = max(1.0, min(rect.width(), rect.height()))
    stroke = float(width) if width else round(1.6 * box / 16.0, 2)
    painter.save()
    pen = QPen(QColor(color), stroke)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.NoBrush)
    u = box / 16.0                            # 以 16 为基准的缩放单位
    x, y = rect.x(), rect.y()
    cx, cy = x + rect.width() / 2, y + rect.height() / 2

    def L(x1: float, y1: float, x2: float, y2: float) -> None:
        painter.drawLine(QLineF(x + x1 * u, y + y1 * u, x + x2 * u, y + y2 * u))

    def R(rx: float, ry: float, rw: float, rh: float) -> None:
        painter.drawRect(QRectF(x + rx * u, y + ry * u, rw * u, rh * u))

    if name == "gear":                        # 设置（简齿轮：双圆 + 8 齿）
        painter.drawEllipse(QRectF(x + 3 * u, y + 3 * u, 10 * u, 10 * u))
        painter.drawEllipse(QRectF(x + 5.75 * u, y + 5.75 * u, 4.5 * u, 4.5 * u))
        L(8.0, 0.6, 8.0, 2.6)
        L(8.0, 13.4, 8.0, 15.4)
        L(0.6, 8.0, 2.6, 8.0)
        L(13.4, 8.0, 15.4, 8.0)
        L(2.8, 2.8, 4.2, 4.2)
        L(11.8, 11.8, 13.2, 13.2)
        L(13.2, 2.8, 11.8, 4.2)
        L(4.2, 11.8, 2.8, 13.2)
        painter.restore()                       # 2026-11-12：提前 return 前必须弹回（漏了会刷 "ended with 1 saved states"）
        return
    if name == "close":                        # 关闭（x）
        L(4.2, 4.2, 11.8, 11.8)
        L(11.8, 4.2, 4.2, 11.8)
        painter.restore()                       # 2026-11-12：同上
        return
    if name == "refresh":                     # 拉取规则
        painter.drawArc(QRectF(x + 2 * u, y + 2 * u, 12 * u, 12 * u), 40 * 16, 280 * 16)
        L(8.5, 1.3, 12.0, 4.6)
        L(8.5, 1.3, 5.2, 4.6)
    elif name == "archive":                   # 归档当前合同（lucide archive）
        painter.drawRoundedRect(QRectF(x + 1.5 * u, y + 2 * u, 13 * u, 3.5 * u), 1, 1)
        L(3.0, 5.5, 3.0, 14.0)
        L(13.0, 5.5, 13.0, 14.0)
        L(3.0, 14.0, 13.0, 14.0)
        L(6.5, 9.0, 9.5, 9.0)
    elif name == "send":                      # 回传决策（带折痕的纸飞机）
        path = QPainterPath()
        path.moveTo(x + 1.5 * u, cy)
        path.lineTo(x + 14.5 * u, y + 1.8 * u)
        path.lineTo(x + 8.0 * u, y + 14.2 * u)
        path.lineTo(x + 6.4 * u, cy + 1.2 * u)
        path.closeSubpath()
        painter.drawPath(path)
        L(14.2, 1.8, 7.3, 8.7)                # 折痕
    elif name == "doc":                       # 查看报告（file-text，带折角）
        path = QPainterPath()
        path.moveTo(x + 10.0 * u, y + 1.5 * u)
        path.lineTo(x + 4.5 * u, y + 1.5 * u)
        path.lineTo(x + 3.0 * u, y + 3.0 * u)
        path.lineTo(x + 3.0 * u, y + 14.5 * u)
        path.lineTo(x + 13.0 * u, y + 14.5 * u)
        path.lineTo(x + 13.0 * u, y + 4.67 * u)
        path.closeSubpath()
        painter.drawPath(path)
        L(10.0, 1.5, 10.0, 5.0)
        L(10.0, 5.0, 13.5, 5.0)
        L(6.0, 9.0, 10.5, 9.0)
        L(6.0, 11.5, 10.5, 11.5)
    elif name == "download":                  # 报告存 PDF
        L(8.0, 2.0, 8.0, 10.5)
        L(4.5, 7.0, 8.0, 10.5)
        L(11.5, 7.0, 8.0, 10.5)
        L(2.5, 14.0, 13.5, 14.0)
    elif name == "check":                     # 已处理
        L(3.0, 8.5, 6.5, 12.0)
        L(6.5, 12.0, 13.0, 4.5)
    elif name == "plus":                      # 缺失条款
        L(8.0, 3.0, 8.0, 13.0)
        L(3.0, 8.0, 13.0, 8.0)
    elif name == "eye_off":                   # 立即隐藏（整只眼 + 斜杠）
        path = QPainterPath()
        path.moveTo(x + 1.5 * u, cy)
        path.quadTo(x + 8 * u, y + 2.5 * u, x + 14.5 * u, cy)
        path.quadTo(x + 8 * u, y + 13.5 * u, x + 1.5 * u, cy)
        painter.drawPath(path)
        painter.drawEllipse(QRectF(cx - 2 * u, cy - 2 * u, 4 * u, 4 * u))
        L(2.0, 14.0, 14.0, 2.0)
    elif name == "chevron_down":
        L(4.0, 6.0, 8.0, 10.0)
        L(8.0, 10.0, 12.0, 6.0)
    elif name == "chevron_up":
        L(4.0, 10.0, 8.0, 6.0)
        L(8.0, 6.0, 12.0, 10.0)
    painter.restore()


# --------------------------------------------------------------------------- 控件


class _Spring:
    """二阶临界阻尼弹簧（apple-design §3 可打断 / §4 弹簧 / §5 速度交接）。

    位置与速度都是状态量：重目标从**当前值+当前速度**继续，不跳变、不打墙。
    response（秒）≈ Apple 的 response 概念，UI 默认档 0.28–0.38；damping=1.0 不过冲。
    """

    def __init__(self, x0: float, target: float, response: float = 0.35,
                 damping: float = 1.0, tol: float = 0.005,
                 on_step: "Callable[[float], None] | None" = None,
                 on_done: "Callable[[], None] | None" = None):
        self.x = float(x0)
        self.v = 0.0
        self.target = float(target)
        self.response = float(response)
        self.damping = float(damping)
        self.tol = float(tol)
        self.on_step = on_step
        self.on_done = on_done
        self._t = QTimer()
        self._t.setInterval(16)          # ~60fps，显示器同步感（§11）
        self._t.timeout.connect(self._step)

    def retarget(self, target: float) -> None:
        """重目标：x/v 保持（从呈现值继续，§3/§5）。

        只启动不活跃的 timer：岛拖动时每个 mouseMove 都 retarget，
        若每次都 start() 会不断重置 16ms 倒计时 → _step 饿死 → 面板卡住+猛跳 = 抖。
        """
        self.target = float(target)
        if not self._t.isActive():
            self._t.start()

    def stop(self) -> None:
        """停 timer：x/v/target 都保留，下次 retarget 从当前位置继续（不打墙）。"""
        self._t.stop()

    def _step(self) -> None:
        w0 = 2.0 * math.pi / self.response
        dt = 1.0 / 60.0
        a = w0 * w0 * (self.target - self.x) - 2.0 * self.damping * w0 * self.v
        self.v += a * dt
        self.x += self.v * dt
        settled = abs(self.target - self.x) < self.tol and abs(self.v) < self.tol * 8
        if settled:
            self.x, self.v = self.target, 0.0
            self._t.stop()
        if self.on_step is not None:
            self.on_step(self.x)
        if settled and self.on_done is not None:
            self.on_done()


class _Tracker:
    """二维位置跟踪器（跟随用）：对移动目标的二阶临界阻尼跟踪（apple-design §4 弹簧 / §5 速度交接 / §7 空间一致性）。

    px/py/vx/vy 是状态量；目标 (tx/ty) 可随时改写（岛在被拖动）；
    每个 tick 用真实 dt 积分一次。不做 per-event retarget、没有 0→1 参数空间、
    不重置 timer——面板以 0.12s 响应自然追随移动目标：滞后是惯性的物理后果，不是抖动。
    """

    def __init__(self, x0: float, y0: float, response: float = 0.12,
                 damping: float = 1.0,
                 on_step: "Callable[[float, float], None] | None" = None):
        self.x, self.y = float(x0), float(y0)
        self.vx = self.vy = 0.0
        self.tx, self.ty = float(x0), float(y0)
        self.response = float(response)
        self.damping = float(damping)
        self.on_step = on_step
        self._t = QTimer()
        self._t.setInterval(16)          # ~60fps
        self._t.timeout.connect(self._tick)
        self._last = 0.0

    def set_target(self, x: float, y: float) -> None:
        """只改目标，不启动 timer（生长/收缩中调用：位置由 _pres 独占）。"""
        self.tx, self.ty = float(x), float(y)

    def retarget(self, x: float, y: float) -> None:
        """改目标 + 启动 timer（只在 timer 停着时启动：连续高频 retarget 也不饿死）。"""
        self.set_target(x, y)
        if not self._t.isActive():
            self._last = 0.0
            self._t.start()

    def stop(self) -> None:
        self._t.stop()

    def reset(self, x: float, y: float) -> None:
        """状态归位到 (x, y) 且速度清零（交接新段之前用）。"""
        self.x, self.y = float(x), float(y)
        self.vx = self.vy = 0.0

    def snap(self) -> None:
        """直接贴到目标（动画关/隐藏收尾）：状态清零，无残留速度。"""
        self.x, self.y = self.tx, self.ty
        self.vx = self.vy = 0.0
        if self.on_step is not None:
            self.on_step(self.x, self.y)

    def _tick(self) -> None:
        now = time.monotonic()
        dt = 1.0 / 60.0 if self._last == 0.0 else max(1.0 / 240.0, min(1.0 / 15.0, now - self._last))
        self._last = now
        w0 = 2.0 * math.pi / self.response
        # 微步积分：半隐式欧拉在 w0·dt > 2 时不稳定（response=0.12 → 2/w0≈38ms；
        # 事件循环卡顿产生的 30-60ms 大 dt 会把积分吹爆）→ 每步切成 ≤90Hz 的微步。
        n = max(1, int(math.ceil(dt * 90.0)))
        h = dt / n
        vmax = 2500.0
        for _ in range(n):
            ax = w0 * w0 * (self.tx - self.x) - 2.0 * self.damping * w0 * self.vx
            ay = w0 * w0 * (self.ty - self.y) - 2.0 * self.damping * w0 * self.vy
            self.vx += ax * h
            self.vy += ay * h
            self.vx = max(-vmax, min(vmax, self.vx))
            self.vy = max(-vmax, min(vmax, self.vy))
            self.x += self.vx * h
            self.y += self.vy * h
        if (abs(self.tx - self.x) < 1.0 and abs(self.ty - self.y) < 1.0
                and abs(self.vx) < 3.0 and abs(self.vy) < 3.0):
            self.x, self.y = self.tx, self.ty
            self.vx = self.vy = 0.0
            self._t.stop()
            self._last = 0.0
        if self.on_step is not None:
            self.on_step(self.x, self.y)


class TokenCheckBox(QCheckBox):
    """自绘方形勾选框（16×16 / radius 4 / 选中 #2457D6 + 白勾），四态都画。

    焦点环用 #7597F0（规范 focus token），不靠 QSS 的 border（那会改宽度导致内容跳 1px）。
    """

    BOX = 16
    GAP = 10

    def __init__(self, text: str, parent=None):
        super().__init__(text, parent)
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumHeight(36)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAccessibleName(text)

    def paintEvent(self, event) -> None:      # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        enabled = self.isEnabled()
        hovered = self.underMouse() and enabled
        pressed = self.isDown() and enabled
        checked = self.isChecked()
        box = QRectF(1, (self.height() - self.BOX) / 2, self.BOX, self.BOX)

        if hovered or pressed:                # 整行 hover / 按下底色（规范要求）
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(TOKENS["pressed_bg"] if pressed else TOKENS["hover_bg"]))
            painter.drawRoundedRect(QRectF(0, 2, self.width(), self.height() - 4), 4, 4)

        border = TOKENS["field_line"]
        if not enabled:
            border = TOKENS["disabled_ink"]
        elif checked:
            border = TOKENS["primary"]
        elif hovered:
            border = TOKENS["primary"]
        painter.setPen(QPen(QColor(border), 1))
        painter.setBrush(QBrush(QColor(TOKENS["primary"])) if checked else Qt.NoBrush)
        painter.drawRoundedRect(box, 4, 4)
        if checked:
            paint_icon(painter, "check", box.adjusted(3, 3, -3, -3), "#FFFFFF", 2.0)

        if self.hasFocus():
            painter.setPen(QPen(QColor(TOKENS["focus"]), 2))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(box.adjusted(-2, -2, 2, 2), 6, 6)

        ink = TOKENS["ink"] if enabled else TOKENS["disabled_ink"]
        painter.setPen(QPen(QColor(ink)))
        painter.setFont(ui_font(14))
        start = 1 + self.BOX + self.GAP          # 1 + 16 + 10 = 27（与 QSS spacing 一致）
        painter.drawText(QRectF(start, 0, self.width() - start - 2, self.height()),
                         Qt.AlignVCenter | Qt.AlignLeft, self.text())
        painter.end()


class TokenSwitch(QWidget):
    """开关语义（44×22，开 #2457D6 / 关 #C3CCD8，滑块 18px 白圆）。

    它是"打开合同即自动归档并评审"这种高影响开关，所以**必须键盘可达**：
    Tab 能停、空格/回车能切、有焦点环、有 accessible name。
    """

    toggled = Signal(bool)

    def __init__(self, checked: bool = False, parent=None):
        super().__init__(parent)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(44, 22)
        self.setFocusPolicy(Qt.StrongFocus)
        self._checked = bool(checked)
        self._pos = 22.0 if self._checked else 2.0
        self._anim = QPropertyAnimation(self, b"knob", self)
        self._anim.setDuration(150)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)

    def _get_knob(self) -> float:
        return self._pos

    def _set_knob(self, value: float) -> None:
        self._pos = float(value)
        self.update()

    knob = Property(float, _get_knob, _set_knob)

    def isChecked(self) -> bool:              # noqa: N802
        return self._checked

    def setChecked(self, value: bool) -> None:      # noqa: N802
        value = bool(value)
        if value == self._checked:
            return
        self._checked = value
        target = 22.0 if value else 2.0
        if animations_enabled():
            self._anim.stop()
            self._anim.setStartValue(self._pos)
            self._anim.setEndValue(target)
            self._anim.start()
        else:
            self._set_knob(target)

    def mousePressEvent(self, event) -> None:      # noqa: N802
        self.setFocus(Qt.MouseFocusReason)
        self.setChecked(not self._checked)
        self.toggled.emit(self._checked)
        event.accept()

    def keyPressEvent(self, event) -> None:        # noqa: N802
        if event.key() in (Qt.Key_Space, Qt.Key_Return, Qt.Key_Enter):
            self.setChecked(not self._checked)
            self.toggled.emit(self._checked)
            event.accept()
            return
        super().keyPressEvent(event)

    def set_tooltip(self, text: str) -> None:
        self.setToolTip(text)
        self.setAccessibleDescription(text)

    def paintEvent(self, event) -> None:      # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        track = QRectF(0.5, 0.5, self.width() - 1, self.height() - 1)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(TOKENS["primary"] if self._checked else TOKENS["track_off"]))
        painter.drawRoundedRect(track, 11, 11)
        painter.setBrush(QColor("#FFFFFF"))
        painter.setPen(QPen(QColor(18, 34, 56, 40), 1))
        painter.drawEllipse(QRectF(self._pos, 2, 18, 18))
        if self.hasFocus():
            painter.setPen(QPen(QColor(TOKENS["focus"]), 2))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(track.adjusted(-2, -2, 2, 2), 13, 13)
        painter.end()


class ChevronToggle(QPushButton):
    """分区标题右侧的展开触发器：文字 + 手绘 chevron（不用 emoji）。"""

    def __init__(self, text: str, parent=None):
        super().__init__(text, parent)
        self.setObjectName("flat")
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        # 绘制用的字体在这里建一次：宽度量算与绘制必须同源，否则会偏宽/裁字
        self._f = ui_font(12, weight=QFont.Bold, spacing=1.2)
        self.setFont(self._f)
        self._open = False
        self._rot = 0.0
        self._rot_spring = _Spring(0.0, 0.0, 0.28, tol=1.5,
                                   on_step=lambda r, s=self: (setattr(s, "_rot", float(r)), s.update()))
        self._fit()
        self.setAccessibleName(text)

    def set_open(self, value: bool) -> None:
        """箭头 0↔180° 弹簧旋转（可打断：运动中再点一次，从当前角度+角速度重目标）。"""
        self._open = bool(value)
        target = 180.0 if value else 0.0
        if animations_enabled():
            self._rot_spring.retarget(target)
        else:
            self._rot_spring.x, self._rot_spring.v = target, 0.0
            self.update()

    def setText(self, text: str) -> None:      # noqa: N802
        super().setText(text)
        self.setAccessibleName(text)
        self._fit()

    def _fit(self) -> None:
        fm = QFontMetrics(self._f)
        need = fm.horizontalAdvance(self.text()) + 16 + 16      # 文字 + 箭头 + 左右各 8 padding
        self.setMinimumWidth(max(64, need))
        self.setFixedHeight(28)

    def sizeHint(self) -> QSize:               # noqa: N802
        return QSize(self.minimumWidth(), 28)

    def paintEvent(self, event) -> None:      # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setFont(self._f)
        ink = TOKENS["focus"] if self.hasFocus() else (
            TOKENS["primary"] if self.underMouse() else TOKENS["eyebrow"])
        painter.setPen(QColor(ink))
        fm = QFontMetrics(self._f)
        tw = fm.horizontalAdvance(self.text())
        painter.drawText(QRectF(8, 0, tw + 2, self.height()), Qt.AlignVCenter | Qt.AlignLeft,
                         self.text())
        cx = 8 + tw + 4 + 8
        cy = self.height() / 2
        painter.save()
        painter.translate(cx, cy)
        painter.rotate(-self._rot)
        paint_icon(painter, "chevron_down", QRectF(-8, -8, 16, 16), ink)
        painter.restore()
        if self.hasFocus():
            painter.setPen(QPen(QColor(TOKENS["focus"]), 2))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 6, 6)
        painter.end()


class IconButton(QPushButton):
    """透明图标按钮。深蓝标题条上和白色正文里用**不同语境**的 hover 色。"""

    def __init__(self, icon: str, tooltip: str = "", size: int = 34,
                 on_navy: bool = False, parent=None):
        super().__init__("", parent)
        self.setObjectName("icon")
        self.icon_name = icon
        self.box = int(size)
        self.on_navy = bool(on_navy)
        self.setToolTip(tooltip)
        self.setAccessibleName(tooltip or icon)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setFixedSize(self.box, self.box)

    def sizeHint(self) -> QSize:              # noqa: N802
        return QSize(self.box, self.box)

    def paintEvent(self, event) -> None:      # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        hover = self.underMouse()
        if self.on_navy:
            bg = TOKENS["navy_hover_bg"]      # 压在 #122238 上：亮灰会浮出一块，必须用深蓝
            ink = TOKENS["navy_hover_ink"] if hover else "#C7D3E6"
        else:
            bg = TOKENS["hover_bg"]
            ink = TOKENS["primary"] if hover else TOKENS["muted"]
        if hover:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(bg))
            painter.drawRoundedRect(QRectF(self.rect()), 6, 6)
        inset = (self.box - 16) / 2
        paint_icon(painter, self.icon_name, QRectF(inset, inset, 16, 16), ink)
        if self.hasFocus():
            painter.setPen(QPen(QColor(TOKENS["focus"]), 2))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 6, 6)
        painter.end()


class ActionButton(QPushButton):
    """带线性图标的动作按钮（页脚那几颗）。文字过长会省略，不再静默裁切。"""

    def __init__(self, text: str, icon: str, primary: bool = False, parent=None):
        super().__init__(text, parent)
        self.icon_name = icon
        self.setObjectName("primary_big" if primary else "")
        self.setCursor(Qt.PointingHandCursor)
        self.setAccessibleName(text)
        self.badge = ""
        self._badge_tone = "warn"
        if primary:
            self.setMinimumHeight(H_PRIMARY)
            self.setMaximumHeight(H_PRIMARY)
        else:
            self.setMinimumHeight(H_CTL)

    def set_badge(self, text: str, tone: str = "warn") -> None:
        self.badge = str(text or "")
        self._badge_tone = tone
        self.update()

    def paintEvent(self, event) -> None:      # noqa: N802
        # 只让 QSS 画**底和边框**（opt.text 清空），文字由下面自绘一次。
        # 直接 super().paintEvent() 会把文本先画出来，和自绘的文字叠成重影（真机踩过）。
        painter = QPainter(self)
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        opt.text = ""
        self.style().drawControl(QStyle.CE_PushButton, opt, painter, self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        on_primary = self.objectName() == "primary_big"
        ink = "#FFFFFF" if on_primary else TOKENS["muted"]
        f = ui_font(14)
        painter.setFont(f)
        fm = QFontMetrics(f)
        bf = ui_font(11, weight=QFont.Bold)
        badge_w = (QFontMetrics(bf).horizontalAdvance(self.badge) + 14) if self.badge else 0
        pad = 10
        avail = self.width() - pad * 2
        fixed = 16 + 7 + badge_w + (6 if self.badge else 0)
        text = self.text()
        tw = fm.horizontalAdvance(text)
        if fixed + tw > avail:                # 放不下就省略，别静默裁
            text = fm.elidedText(text, Qt.ElideRight, max(20, avail - fixed))
            tw = fm.horizontalAdvance(text)
        if not self.icon_name:
            painter.drawText(QRectF(0, 0, self.width(), self.height()), Qt.AlignCenter, text)
            return
        total = fixed + tw
        x = (self.width() - total) / 2
        y = (self.height() - 16) / 2
        paint_icon(painter, self.icon_name, QRectF(x, y, 16, 16), ink)
        painter.setPen(QColor(ink))
        painter.drawText(QRectF(x + 23, 0, tw + 2, self.height()),
                         Qt.AlignVCenter | Qt.AlignLeft, text)
        if self.badge:
            bx = x + 23 + tw + 6
            by = (self.height() - 18) / 2
            bg = {"warn": TOKENS["warn_bg"], "danger": TOKENS["danger_bg"],
                  "off": TOKENS["pill_bg"]}.get(self._badge_tone, TOKENS["warn_bg"])
            fg = {"warn": TOKENS["warning"], "danger": TOKENS["danger"],
                  "off": TOKENS["muted"]}.get(self._badge_tone, TOKENS["warning"])
            if self._badge_tone == "warn":
                # warn = 描边徽章（少而净：填充只留给主按钮与危险确认）
                q = QColor(bg)
                q.setAlpha(46)
                painter.setPen(QPen(QColor(fg), 1.0))
                painter.setBrush(q)
            else:
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(bg))
            painter.drawRoundedRect(QRectF(bx, by, badge_w, 18), 4, 4)
            painter.setFont(bf)
            painter.setPen(QColor(fg))
            painter.drawText(QRectF(bx, by, badge_w, 18), Qt.AlignCenter, self.badge)
        if self.hasFocus():
            pen = QPen(QColor(TOKENS["focus"]), 2)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 6, 6)
        painter.end()


class TokenComboBox(QComboBox):
    """下拉框：自绘 chevron（QSS 里 ::drop-down 设为无边框后，某些风格会把箭头画没）。"""

    def paintEvent(self, event) -> None:      # noqa: N802
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        r = QRectF(self.width() - 24, (self.height() - 16) / 2, 16, 16)
        paint_icon(painter, "chevron_down", r, TOKENS["muted"])
        painter.end()


class StateRow(QWidget):
    """loading / 错误 / 骨架：设计要求"所有请求显示 loading、空状态和可恢复错误"。"""

    retry = Signal()

    def __init__(self, kind: str = "empty", text: str = "", parent=None):
        super().__init__(parent)
        self.kind = kind
        self._angle = 0
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 6, 0, 6)
        lay.setSpacing(8)
        self.lb = QLabel(text)
        self.lb.setObjectName("muted")
        lay.addWidget(self.lb)
        self.btn = QPushButton("重试")
        self.btn.setObjectName("compact")
        self.btn.clicked.connect(self.retry.emit)
        self.btn.setVisible(kind == "error")
        lay.addWidget(self.btn)
        lay.addStretch(1)
        self.skeleton = QWidget()
        sk = QVBoxLayout(self.skeleton)
        sk.setContentsMargins(0, 4, 0, 4)
        sk.setSpacing(10)
        for ratio in (1.0, 0.85, 0.65):
            bar = QWidget()
            bar.setObjectName("skeleton")
            bar.setFixedHeight(8)
            bar.setMinimumWidth(40)
            sk.addWidget(bar)
            bar.setProperty("ratio", ratio)
        for i in range(sk.count()):
            w = sk.itemAt(i).widget()
            if w is not None:
                w.setMinimumWidth(int(160 * float(w.property("ratio") or 1.0)))
        self.skeleton.setVisible(kind == "busy")
        lay.addWidget(self.skeleton, 1)
        self._timer = None
        if kind == "busy":
            from PySide6.QtCore import QTimer as _QTimer

            self._timer = _QTimer(self)
            self._timer.timeout.connect(self._tick)
            if animations_enabled():
                self._timer.start(75)

    def _tick(self) -> None:
        self._angle = (self._angle + 30) % 360
        self.update()

    def stop(self) -> None:
        if self._timer is not None:
            self._timer.stop()

    def paintEvent(self, event) -> None:      # noqa: N802
        super().paintEvent(event)
        if self.kind != "busy":
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setPen(QPen(QColor(TOKENS["primary"]), 1.6))
        painter.setBrush(Qt.NoBrush)
        box = QRectF(4, (self.height() - 14) / 2, 14, 14)
        painter.drawArc(box, int(self._angle * 16), 270 * 16)
        painter.end()


def divider(row_line: bool = False) -> QFrame:
    line = QFrame()
    line.setObjectName("rowline" if row_line else "sep")
    line.setFrameShape(QFrame.HLine)
    return line


def pill(text: str, tabular_digits: bool = True, cap: int = 120) -> "ElidedLabel":
    lab = ElidedLabel(text, cap=cap, pad_x=7)       # QSS: padding 2px 7px
    lab.setObjectName("pill")
    lab.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
    lab.setMinimumWidth(24)
    lab.setFont(ui_font(12))
    if tabular_digits:
        tabular(lab)
    return lab


def badge(text: str, tone: str = "success", cap: int = 120) -> "ElidedLabel":
    lab = ElidedLabel(text, cap=cap, pad_x=7)       # QSS: padding 2px 7px
    lab.setObjectName("badge")
    lab.setProperty("tone", tone)
    lab.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
    lab.setMinimumWidth(24)
    lab.setFont(ui_font(12, weight=QFont.DemiBold))
    tabular(lab)
    return lab


def tag(text: str, tone: str = "") -> "ElidedLabel":
    lab = ElidedLabel(text, cap=200, pad_x=7)       # QSS: padding 0 6px + 1px 边框
    lab.setObjectName("tag")
    if tone:
        lab.setProperty("tone", tone)
    lab.setFont(ui_font(12))
    return lab


def kbd(text: str) -> "ElidedLabel":
    lab = ElidedLabel(text, cap=200, pad_x=6)       # QSS: padding 0 5px + 1px 边框
    lab.setObjectName("kbd")
    lab.setFont(ui_font(12))
    return lab


def eyebrow_row(title: str, right: QWidget | None = None, top: int = 20) -> QWidget:
    """分组标签行：eyebrow（12/700 + 1.7 字距，字距在代码里设）+ 右侧胶囊。"""
    wrap = QWidget()
    lay = QHBoxLayout(wrap)
    lay.setContentsMargins(0, top, 0, 2)
    lay.setSpacing(8)
    lab = ElidedLabel(title, cap=200)
    lab.setObjectName("eyebrow")
    lab.setFont(ui_font(12, weight=QFont.Bold, spacing=1.7))
    lab.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
    lab.setMinimumWidth(24)
    lay.addWidget(lab)
    lay.addStretch(1)
    if right is not None:
        lay.addWidget(right)
    return wrap


class FileCell(QWidget):
    """合同库一行的文件单元：28×32 的 DOC 方块 + 名称（可省略）+ 副行（时间/复用）。"""

    def __init__(self, title: str, sub: str = "", parent=None):
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        self.symbol = _FileSymbol()
        lay.addWidget(self.symbol)
        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(1)
        self.lb_title = ElidedLabel(title, shrink=True)
        self.lb_title.setObjectName("rowTitle")
        self.lb_title.setFont(ui_font(14, weight=QFont.Medium))
        self.lb_title.setMinimumWidth(40)
        self.lb_title.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
        self.lb_sub = ElidedLabel(sub, shrink=True)
        self.lb_sub.setObjectName("cellSub")
        self.lb_sub.setFont(ui_font(12))
        self.lb_sub.setVisible(bool(sub))
        col.addWidget(self.lb_title)
        col.addWidget(self.lb_sub)
        lay.addLayout(col, 1)

    def set_row(self, title: str, sub: str) -> None:
        """复用行控件时只更新文本（避免轮询时反复销毁重建）。"""
        self.lb_title.setText(title)
        self.lb_sub.setText(sub)
        self.lb_sub.setVisible(bool(sub))


class _FileSymbol(QWidget):
    """文件类型小方块（DOC）：28×32、radius 4、10/700。"""

    def __init__(self, text: str = "DOC", parent=None):
        super().__init__(parent)
        self.text = text
        self.setFixedSize(28, 32)

    def paintEvent(self, event) -> None:      # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setPen(QPen(QColor(TOKENS["file_line"]), 1))
        painter.setBrush(QColor(TOKENS["file_bg"]))
        painter.drawRoundedRect(QRectF(0.5, 0.5, 27, 31), 4, 4)
        f = ui_font(10, weight=QFont.Bold)
        painter.setFont(f)
        painter.setPen(QColor(TOKENS["file_ink"]))
        painter.drawText(QRectF(0, 0, 28, 32), Qt.AlignCenter, self.text)
        painter.end()


class RiskRow(QWidget):
    """风险清单一行：图标（已处理/缺失）+ 等级徽标 + （名称 / 备注上下两行）。"""

    LEVEL_TONE = {"高": "danger", "中": "warn", "低": "success"}
    clicked = Signal(int)

    def __init__(self, index: int, done: bool, level: str, name: str, note: str = "",
                 parent=None):
        super().__init__(parent)
        self.index = int(index)
        self.done = done
        self.level = level
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumHeight(34)
        self.setAccessibleName(f"{level}风险 {name}" + (f"（{note}）" if note else ""))
        grid = QGridLayout(self)
        grid.setContentsMargins(0, 4, 0, 4)
        grid.setHorizontalSpacing(10)
        grid.setColumnMinimumWidth(0, 22)
        grid.setColumnMinimumWidth(1, 46)
        self.badge = badge(level or "—", tone=self.LEVEL_TONE.get(level, "off"), cap=60)
        self.badge.setAlignment(Qt.AlignCenter)
        grid.addWidget(self.badge, 0, 1, Qt.AlignTop)
        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(2)
        self.lb_name = WrapLabel(name, max_text_width=286)
        self.lb_name.setObjectName("riskName")
        self.lb_name.setFont(ui_font(13))
        col.addWidget(self.lb_name)
        if note:
            self.lb_note = WrapLabel(note, max_text_width=286)
            self.lb_note.setObjectName("riskNote")
            self.lb_note.setFont(ui_font(12))
            col.addWidget(self.lb_note)
        grid.addLayout(col, 0, 2)
        grid.setColumnStretch(2, 1)

    def mousePressEvent(self, event) -> None:      # noqa: N802
        self.clicked.emit(self.index)
        event.accept()

    def enterEvent(self, event) -> None:      # noqa: N802
        self.update()

    def leaveEvent(self, event) -> None:      # noqa: N802
        self.update()

    def paintEvent(self, event) -> None:      # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        if self.underMouse():
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(TOKENS["row_hover"]))
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(0, 1, 0, -1), 4, 4)
        rect = QRectF(2, (self.height() - 14) / 2, 14, 14)
        if self.done:
            paint_icon(painter, "check", rect, TOKENS["success"])
        else:
            paint_icon(painter, "plus", rect, TOKENS["warning"])
        painter.end()


# --------------------------------------------------------------------------- 预设键

VK_PRESETS = [
    "Ctrl+Alt+H", "Ctrl+Alt+S", "Ctrl+Shift+H", "Alt+`", "Alt+Q", "F8", "F9", "F10",
    "Ctrl+Alt+R", "Ctrl+Alt+空格",
]
PRESET_HOTKEYS = VK_PRESETS
DEFAULT_RESCAN_HOTKEY = "F9"
DEFAULT_HIDE_HOTKEY = "Ctrl+Alt+H"


# --------------------------------------------------------------------------- 面板

class ControlPanel(QWidget):
    """悬浮球点开的设置弹窗（380 宽 · 高度按内容 580/760 · 标题条 + 滚动正文 + 固定页脚）。"""

    settings_changed = Signal(dict)
    hide_once_requested = Signal()
    quit_requested = Signal()
    cm_login_clicked = Signal()
    cm_action = Signal(str)
    cm_contract_selected = Signal(int)
    cm_risk_selected = Signal(int)      # 点某条风险（对齐设计系统"风险点击联动页面"）
    close_requested = Signal()          # Esc 关闭（由 ControlCenter 走正常关闭路径）
    relayout_requested = Signal()
    settings_page_requested = Signal()  # 齿轮 → 设置页（独立窗口，2026-11-11）

    MAX_ARCHIVE_LINES = 30

    def __init__(self, state: dict, hotkey_text: str, rescan_hotkey_text: str = "",
                 parent=None):
        super().__init__(parent)
        self.setObjectName("panel")
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)   # 液态玻璃：整块窗口是玻璃（材质由 paint 画）
        self.setStyleSheet(PANEL_QSS)
        self.setFixedWidth(PANEL_WIDTH)
        self.setFocusPolicy(Qt.StrongFocus)

        # 出场/退场弹簧（§3 可打断 / §7 空间一致性：从岛的边缘"长出来"，收回时缩回岛边）
        self._pres = _Spring(0.0, 1.0, 0.28, damping=0.95, tol=0.01,
                             on_step=self._apply_present, on_done=self._pres_done)
        self._presenting = False
        # 放置三元组（由 ControlCenter 计算提供）：岛窗口矩形 / 面板朝向 / 最终矩形
        self._island_rect: tuple | None = None
        self._panel_side = "right"
        self._final_rect: tuple | None = None
        self._start_rect: tuple | None = None
        self.setWindowOpacity(0.0)
        # 跟随跟踪器：岛被拖动时，面板位置以 0.12s 响应的二阶阻尼跟踪跟上（只动位置，不动尺寸）
        self._follow = _Tracker(float(self.x()), float(self.y()), 0.12,
                                on_step=self._follow_apply)
        # 分区展开/收起的高度弹簧（同一个 _Spring 机制）
        self._collapse_widget: QWidget | None = None
        self._collapse = _Spring(0.0, 0.0, 0.30, tol=0.75,
                                 on_step=self._collapse_step, on_done=self._collapse_done)
        self._cap = PANEL_MAX_HEIGHT

        # 快捷键的"已注册 / 待应用"两态
        self._registered_hotkey = hotkey_text or PRESET_HOTKEYS[0]
        self._registered_rescan = rescan_hotkey_text or DEFAULT_RESCAN_HOTKEY
        self._pending_hotkey = self._registered_hotkey
        self._pending_rescan = self._registered_rescan
        # 内容行缓存（复用，避免轮询时反复建/销）
        self._lib_cache: list = []
        self._risk_cache: list = []

        # 拖动滑块时不落盘，停手 150ms 再写设置
        self._commit_timer = QTimer(self)
        self._commit_timer.setSingleShot(True)
        self._commit_timer.setInterval(150)
        self._commit_timer.timeout.connect(self._emit)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(GLASS_MARGIN, GLASS_MARGIN, GLASS_MARGIN, GLASS_MARGIN)   # 玻璃卡在窗内，四周留影
        outer.setSpacing(0)
        outer.addWidget(self._build_header())

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setFocusPolicy(Qt.NoFocus)
        body = QWidget()
        self.body = body
        body.setObjectName("body")
        self.scroll.setWidget(body)
        outer.addWidget(self.scroll, 1)
        layout = _VisibleOnlyLayout(body)   # 外壳：banner（默认隐藏）+ 卡片网格
        layout.setContentsMargins(16, 2, 16, 8)
        layout.setSpacing(0)
        self.body_layout = layout

        self.banner = WrapLabel("", max_text_width=316)
        self.banner.setObjectName("banner")
        self.banner.setFont(ui_font(12))
        self.banner.setVisible(False)
        layout.addWidget(self.banner)
        layout.addWidget(self._build_doc_score_row())
        self._banner_timer = QTimer(self)
        self._banner_timer.setSingleShot(True)
        self._banner_timer.timeout.connect(lambda: self.banner.setVisible(False))
        self._drawer_anim = None

        # 正文顶部 = 核心动作条：[回传决策(主)] [F8] [F9]——使用频率最高的功能放最显眼处
        self.action_bar = QWidget()
        self.action_bar.setObjectName("card")
        ab = QHBoxLayout(self.action_bar)
        ab.setContentsMargins(10, 6, 10, 6)
        ab.setSpacing(8)
        self.btn_cm_feedback = ActionButton("回传决策", "send", primary=True)
        self.btn_cm_feedback.setToolTip("把你审过的每条风险结论回传给 ContractMind，它据此收敛")
        ab.addWidget(self.btn_cm_feedback, 3)
        self._keycap_action_hotkey = self._action_keycap("hotkey", self._registered_hotkey)
        ab.addWidget(self._keycap_action_hotkey)
        self._keycap_action_rescan = self._action_keycap("rescan", self._registered_rescan)
        ab.addWidget(self._keycap_action_rescan)
        layout.addWidget(self.action_bar)

        grid = _VisibleOnlyGrid()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        layout.addLayout(grid)
        self.card_grid = grid
        self._build_settings_group(state)
        self._build_contractmind(grid, state)
        self._build_library(grid)
        self._build_risks(grid)
        self.card_grid.slot_widgets = (self.lib_section, self.risk_section)

        self.footer = self._build_footer()
        outer.addWidget(self.footer)
        self._setup_tab_order()
        self.setMinimumHeight(360)
        self.setMaximumHeight(PANEL_MAX_HEIGHT)
        # 实验性功能（2026-11-11）：默认关；开=控件可拖动/右键/增删
        self._experimental_on = False
        self._exp_config: dict = {}
        self._exp_drag = None

    # ------------------------------------------------------------------ 实验性功能（2026-11-11）
    # 控件映射：id -> QWidget（可显隐/拖动/右键配置；关开关即还原）
    _EXP_WIDGET_IDS = ("doc_score", "action_bar", "settings", "contractmind",
                       "library", "risks", "footer")

    def _exp_widget_map(self) -> dict:
        return {
            "doc_score": getattr(self, "_doc_score_row", None),
            "action_bar": getattr(self, "action_bar", None),
            "settings": getattr(self, "settings_body", None),
            "contractmind": getattr(self, "cm_card", None),
            "library": getattr(self, "lib_section", None),
            "risks": getattr(self, "risk_section", None),
            "footer": getattr(self, "footer", None),
        }

    def set_experimental_mode(self, on: bool) -> None:
        """实验性功能开关：开=控件可拖动/右键；关=还原（去交互、按默认显隐）。"""
        self._experimental_on = bool(on)
        # 装到 self 及所有子控件：右键/拖动落在子控件（如风险行）上也能捕获
        targets = [self] + self.findChildren(QWidget)
        for w in targets:
            if on:
                w.installEventFilter(self)
            else:
                w.removeEventFilter(self)
        self._apply_exp_widgets(getattr(self, "_exp_config", {}) or {})

    def set_experimental_widgets(self, config: dict) -> None:
        """按设置里的控件配置（{id: {enabled}}）显隐面板控件。"""
        self._exp_config = config or {}
        self._apply_exp_widgets(self._exp_config)

    def _apply_exp_widgets(self, config: dict) -> None:
        for wid, w in self._exp_widget_map().items():
            if w is None:
                continue
            cfg = (config or {}).get(wid, {})
            w.setVisible(bool(cfg.get("enabled", True)))
            h = cfg.get("height")
            if h:
                try:
                    w.setFixedHeight(int(h))
                except Exception:
                    pass

    def _find_exp_widget(self, obj):
        """右键/拖动落在子控件上时，向上找它所属的实验控件（映射容器）。"""
        mapped = self._exp_widget_map()
        cur = obj
        seen = set()
        while cur is not None and id(cur) not in seen:
            seen.add(id(cur))
            for wid, w in mapped.items():
                if cur is w:
                    return wid, w
            p = cur.parent()
            cur = p if isinstance(p, QWidget) else None
        return None, None

    def eventFilter(self, obj, event) -> bool:
        if getattr(self, "_experimental_on", False):
            t = event.type()
            if t == QEvent.Type.MouseButtonPress:
                if event.button() == Qt.RightButton:
                    wid, w = self._find_exp_widget(obj)
                    if w is not None:
                        self._exp_show_menu(wid, w, event.globalPosition().toPoint())
                        return True
                elif event.button() == Qt.LeftButton:
                    wid, w = self._find_exp_widget(obj)
                    if w is not None:
                        cursor = event.globalPosition().toPoint()
                        geo = w.geometry()
                        # 光标在控件底部 7px 内 = 缩放；否则 = 拖动移动
                        w_top = w.mapToGlobal(QPoint(0, 0)).y()
                        mode = "resize" if (cursor.y() - w_top) >= geo.height() - 7 else "move"
                        self._exp_drag = (wid, w, cursor, geo, mode)
                        return False
            elif t == QEvent.Type.MouseMove and getattr(self, "_exp_drag", None):
                wid0, w0, p0, geo0, mode = self._exp_drag
                cursor = event.globalPosition().toPoint()
                dx = cursor.x() - p0.x()
                dy = cursor.y() - p0.y()
                if mode == "move" and (abs(dx) + abs(dy)) > 6:
                    w0.setGeometry(geo0.x() + dx, geo0.y() + dy, geo0.width(), geo0.height())
                    w0.raise_()
                elif mode == "resize" and abs(dy) > 3:
                    w0.setFixedHeight(max(40, geo0.height() + dy))
                return False
            elif t == QEvent.Type.MouseButtonRelease and getattr(self, "_exp_drag", None):
                wid0, w0, p0, geo0, mode = self._exp_drag
                self._exp_drag = None
                cursor = event.globalPosition().toPoint()
                dx = cursor.x() - p0.x()
                dy = cursor.y() - p0.y()
                if mode == "move" and (abs(dx) + abs(dy)) > 6:
                    self._exp_reorder_at(wid0, w0)
                elif mode == "resize" and abs(dy) > 3:
                    cfg = dict(getattr(self, "_exp_config", {}) or {})
                    cfg[wid0] = dict(cfg.get(wid0, {}))
                    cfg[wid0]["height"] = int(w0.height())
                    self.set_experimental_widgets(cfg)
                    self._emit()
                return False
        return super().eventFilter(obj, event)

    def _exp_show_menu(self, wid: str, w: QWidget, pos) -> None:
        menu = QMenu(self)
        menu.addAction("移除该控件（从面板下掉）", lambda: self._exp_set_enabled(wid, False))
        menu.addAction("恢复该控件", lambda: self._exp_set_enabled(wid, True))
        menu.addSeparator()
        size_menu = menu.addMenu("大小")
        for label, h in (("小", 0.8), ("中", 1.0), ("大", 1.2)):
            size_menu.addAction(label, lambda _c=False, hh=h: self._exp_set_scale(wid, hh))
        style_menu = menu.addMenu("样式")
        style_menu.addAction("默认", lambda: self._exp_set_style(wid, "default"))
        style_menu.addAction("高亮", lambda: self._exp_set_style(wid, "highlight"))
        menu.exec(pos)

    def _exp_set_enabled(self, wid: str, on: bool) -> None:
        cfg = dict(getattr(self, "_exp_config", {}) or {})
        cfg[wid] = {"enabled": bool(on)}
        self.set_experimental_widgets(cfg)
        self._emit()

    def _exp_set_scale(self, wid: str, scale: float) -> None:
        w = self._exp_widget_map().get(wid)
        if w is None:
            return
        base = w.sizeHint().height()
        w.setFixedHeight(max(40, int(base * scale)))
        self._emit()

    def _exp_set_style(self, wid: str, style: str) -> None:
        w = self._exp_widget_map().get(wid)
        if w is None:
            return
        if style == "highlight":
            w.setStyleSheet("background: #1B324E; border: 1px solid #76A5FF; border-radius: 10px;")
        else:
            w.setStyleSheet("")
        self._emit()

    def _exp_layout_of(self, w):
        """控件所属的可重排布局（body 纵排 或 卡片网格）。"""
        if w.parent() is getattr(self, "body", None):
            return getattr(self, "body_layout", None)
        if w.parent() is getattr(self, "card_grid", None):
            return getattr(self, "card_grid", None)
        return None

    def _exp_reorder_at(self, wid: str, w: QWidget) -> None:
        """拖动松手：按控件最终中心 Y 决定插入到哪个索引（像桌面图标落位，不只到顶）。"""
        lay = self._exp_layout_of(w)
        if lay is None:
            return
        others = []
        for i in range(lay.count()):
            item = lay.itemAt(i)
            if item is None:
                continue
            ow = item.widget()
            if ow is None or ow is w or not ow.isVisible():
                continue
            og = ow.geometry()
            others.append(og.y() + og.height() / 2.0)
        wg = w.geometry()
        wc = wg.y() + wg.height() / 2.0
        target = sum(1 for cy in others if cy < wc)
        try:
            if isinstance(lay, QGridLayout):
                col = lay.column(w)
                lay.removeWidget(w)
                lay.addWidget(w, target, col)
            else:
                lay.removeWidget(w)
                lay.insertWidget(min(target, lay.count()), w)
        except Exception:
            pass
        self._emit()
        self._emit()

    # ------------------------------------------------------------------ 液态玻璃材质
    def _enable_blur_behind(self) -> None:
        """把整个客户区交给 DWM 做背景模糊（尽力而为）：玻璃后面的桌面真正虚化。失败也不影响半透明底。"""
        try:
            import ctypes

            class _M(ctypes.Structure):
                _fields_ = [(f, ctypes.c_int) for f in (
                    "cxLeftWindow", "cxRightWindow", "cyTopWindow", "cyBottomWindow")]

            ctypes.WinDLL("dwmapi").DwmExtendFrameIntoClientArea(
                ctypes.c_void_p(int(self.winId())), _M(-1, -1, -1, -1))
        except Exception:
            pass

    def showEvent(self, event) -> None:      # noqa: N802
        super().showEvent(event)
        self._enable_blur_behind()
        f = self._final_rect
        if f is None:
            # 没经过 place()（兜底）：不再「凭空浮现」——以当前位置为终点，
            # 从收缩 50% 的起点长回来（同样走弹簧，§7 空间一致性）。
            f = (self.x(), self.y(), self.width(), self.height())
            self._final_rect = f
            self._start_rect = (self.x(), self.y(), max(80, int(f[2] * 0.5)), max(40, int(f[3] * 0.5)))
        if not animations_enabled():
            self._pres.x, self._pres.v = 1.0, 0.0
            self._finalize_present()
            return
        # 从岛里长出来（§7 空间一致性）：贴岛边缘的 160×36 小块 → 最终矩形
        # 弹簧阻尼 0.85 带一点回弹；透明度 0.25→1 同步
        s = self._start_rect or (f[0], f[1], f[2], f[3])
        self._presenting = True
        self._follow.stop()                # 生长期间位置由 _pres 独占，跟随弹簧先停（双弹簧同写 = 抖）
        self._relax_geometry_lock()
        self._lock_geometry(s[2], s[3])
        self.setGeometry(int(s[0]), int(s[1]), int(s[2]), int(s[3]))
        self.setWindowOpacity(0.55)
        if self._pres.target != 1.0:         # 收一半又点开：从 0 重来（x/v 重置避免残留速度）
            self._pres.x, self._pres.v = 0.0, 0.0
        self._pres.retarget(1.0)

    def moveEvent(self, event) -> None:      # noqa: N802
        pass

    def _apply_present(self, p: float) -> None:
        """生长/收缩：几何在 起点(贴岛)↔最终矩形 间插值 + 透明度 0.25↔1。
        p 是弹簧值（可能轻微过冲），过冲被夹在 1.06 内 = 一点弹性回弹。"""
        if self._final_rect is None:
            self.setWindowOpacity(max(0.0, min(1.0, p)))
            return
        self._presenting = True
        e = max(0.0, min(float(p), 1.06))
        self.setWindowOpacity(0.55 + 0.45 * max(0.0, min(1.0, float(p))))
        s = self._start_rect or self._final_rect
        f = self._final_rect
        x0 = s[0] + (f[0] - s[0]) * e
        y0 = s[1] + (f[1] - s[1]) * e
        x1 = (s[0] + s[2]) + ((f[0] + f[2]) - (s[0] + s[2])) * e
        y1 = (s[1] + s[3]) + ((f[1] + f[3]) - (s[1] + s[3])) * e
        w = max(48, int(x1 - x0))
        h = max(28, int(y1 - y0))
        self._lock_geometry(w, h)
        self.setGeometry(int(x0), int(y0), w, h)

    def _relax_geometry_lock(self) -> None:
        """生长期间放开固定宽/高（否则 fit_height 锁定的高度会挡住尺寸插值）。"""
        self.setMinimumWidth(1)
        self.setMaximumWidth(10000)
        self.setMinimumHeight(1)
        self.setMaximumHeight(10000)

    def _lock_geometry(self, w: int, h: int) -> None:
        self.setFixedWidth(int(w))
        self.setFixedHeight(int(h))

    def _finalize_present(self) -> None:
        """生长收敛：恢复固定宽 + fit_height 锁高 + 精确落位。"""
        self._presenting = False
        self._restore_final_geometry()
        self.setWindowOpacity(1.0)

    def _restore_final_geometry(self) -> None:
        f = self._final_rect
        if f is None:
            return
        self.setMinimumWidth(PANEL_WIDTH)
        self.setMaximumWidth(PANEL_WIDTH)
        self.setMinimumHeight(360)
        self.setMaximumHeight(PANEL_MAX_HEIGHT)
        self.setGeometry(int(f[0]), int(f[1]), int(f[2]), int(f[3]))
        self.fit_height(self._cap)

    def _pres_done(self) -> None:
        if self._pres.target > 0.5:
            self._finalize_present()
            # 生长收敛 → 位置交接给跟随跟踪器（状态归位到当前位置、速度清零；岛若生长期间挪过位，平滑滑到新位，§5）
            self._follow.reset(float(self.x()), float(self.y()))
            self.follow_rect(self._final_rect)
        else:
            self._hide_for_real()

    def request_hide(self) -> None:
        """隐藏：反向弹簧把面板缩回岛的边缘（§3 可打断；§7 回到源）。"""
        if not self.isVisible():
            return
        if not animations_enabled():
            self._hide_for_real()
            return
        self._follow.stop()
        self._presenting = True
        self._relax_geometry_lock()
        self._pres.retarget(0.0)

    def _hide_for_real(self) -> None:
        self._presenting = False
        self._pres.x, self._pres.v = 0.0, 0.0
        self._restore_final_geometry()
        self._follow.reset(float(self.x()), float(self.y()))
        self._follow.set_target(float(self.x()), float(self.y()))
        self._follow.stop()
        self.setWindowOpacity(0.0)
        super().hide()

    # ------------------------------------------------------------------ 放置（跟随岛）
    def place(self, island_rect: tuple, side: str, final_rect: tuple) -> None:
        """接收放置结果：岛的窗口矩形 + 面板朝向(left/right/top/bottom) + 最终矩形。
        未显示 → 停在最终位置；显示且已展开 → 位置弹簧跟随；显示且生长/收缩中 → 换目标。"""
        self._island_rect = tuple(island_rect)
        self._panel_side = side if side in ("left", "right", "top", "bottom") else "right"
        self._final_rect = tuple(final_rect)
        self._start_rect = self._start_for_side(self._island_rect, self._panel_side)
        if not self.isVisible():
            self._relax_geometry_lock()
            self._lock_geometry(final_rect[2], final_rect[3])
            self.move(int(final_rect[0]), int(final_rect[1]))
            return
        if self._presenting:
            # 生长/收缩进行中：只更新跟随目标（timer 不开），位置仍由 _pres 独占
            self._final_rect = tuple(final_rect)
            self._follow.set_target(float(final_rect[0]), float(final_rect[1]))
            return
        self.follow_rect(tuple(final_rect))

    def _start_for_side(self, island_rect: tuple, side: str) -> tuple:
        """生长起点：贴岛边缘的 160×36 小块，垂直轴对岛中心（夹进屏幕）。"""
        ix0, iy0, ix1, iy1 = island_rect
        cx = (ix0 + ix1) / 2.0
        cy = (iy0 + iy1) / 2.0
        w, h, pad = 220, 44, 0          # pad=0：起点贴岛边缘（从岛里长出来）
        if side == "left":
            x, y = ix0 - pad - w, cy - h / 2
        elif side == "right":
            x, y = ix1 + pad, cy - h / 2
        elif side == "bottom":
            x, y = cx - w / 2, iy1 + pad
        else:
            x, y = cx - w / 2, iy0 - pad - h
        try:
            a = (QGuiApplication.screenAt(self.mapToGlobal(QPoint(0, 0)))
                 or QGuiApplication.primaryScreen()).availableGeometry()
            x = max(a.left() + 8, min(x, a.right() - w - 8))
            y = max(a.top() + 8, min(y, a.bottom() - h - 8))
        except Exception:
            pass
        return (int(x), int(y), w, h)

    def follow_rect(self, final_rect: tuple) -> None:
        """岛移动/重新放置：位置跟踪器以 0.12s 响应跟上（§5 速度交接：从当前位置+速度继续，不逐事件重置）。"""
        self._final_rect = tuple(final_rect)
        if not self.isVisible():
            return
        if self._presenting:
            self._follow.set_target(float(final_rect[0]), float(final_rect[1]))
            return                              # 生长/收缩中：只换目标，timer 不开（位置由 _pres 独占）
        if not animations_enabled():
            self.move(int(final_rect[0]), int(final_rect[1]))
            self._follow.reset(float(self.x()), float(self.y()))
            self._follow.set_target(float(self.x()), float(self.y()))
            return
        self._follow.retarget(float(final_rect[0]), float(final_rect[1]))

    def _follow_apply(self, x: float, y: float) -> None:
        """跟踪器步进：只写位置（尺寸不动；生长/收缩中由 _pres 独占，这里让位）。"""
        if self._presenting:
            return
        self.move(int(x), int(y))

    def paintEvent(self, event) -> None:      # noqa: N802
        """液态玻璃卡：半透明深海军蓝（上亮下暗）+ 1px specular 顶缘 + 下缘内阴影 + 柔投影。"""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        W, H = self.width(), self.height()
        m, r = GLASS_MARGIN, GLASS_RADIUS
        card = QRectF(m, m, W - 2 * m, H - 2 * m)
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(QColor(0, 0, 0, 58), 6))
        painter.drawRoundedRect(card, r, r)
        painter.setPen(QPen(QColor(0, 0, 0, 92), 2.4))
        painter.drawRoundedRect(card, r, r)
        grad = QLinearGradient(0, card.top(), 0, card.bottom())
        mid = ((GLASS_TOP[0] + GLASS_BOTTOM[0]) // 2, (GLASS_TOP[1] + GLASS_BOTTOM[1]) // 2,
               (GLASS_TOP[2] + GLASS_BOTTOM[2]) // 2, (GLASS_ALPHA_TOP + GLASS_ALPHA_BOTTOM) // 2)
        grad.setColorAt(0.0, QColor(*GLASS_TOP, GLASS_ALPHA_TOP))
        grad.setColorAt(0.5, QColor(*mid))
        grad.setColorAt(1.0, QColor(*GLASS_BOTTOM, GLASS_ALPHA_BOTTOM))
        painter.setBrush(grad)
        painter.setPen(QPen(QColor(255, 255, 255, 44), 1))
        painter.drawRoundedRect(card, r, r)
        # specular 顶缘：光打在玻璃上沿（§12 bright top edge）
        x0, x1 = card.left() + r, card.right() - r
        rim = QLinearGradient(x0, 0, x1, 0)
        rim.setColorAt(0.0, QColor(255, 255, 255, 0))
        rim.setColorAt(0.5, QColor(255, 255, 255, 118))
        rim.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.setPen(QPen(rim, 1.2))
        painter.drawLine(int(x0), int(card.top()) + 1, int(x1), int(card.top()) + 1)
        # 下缘内阴影：玻璃厚度
        inr = QLinearGradient(x0, 0, x1, 0)
        inr.setColorAt(0.0, QColor(0, 0, 0, 0))
        inr.setColorAt(0.5, QColor(0, 0, 0, 96))
        inr.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.setPen(QPen(inr, 1.4))
        painter.drawLine(int(x0 + 4), int(card.bottom()) - 1, int(x1 - 4), int(card.bottom()) - 1)
        painter.end()

    # ------------------------------------------------------------------ 标题条
    def _build_header(self) -> QWidget:
        header = QFrame()
        header.setObjectName("header")
        header.setFixedHeight(HEADER_H)
        outer_lay = QHBoxLayout(header)
        outer_lay.setContentsMargins(16, 4, 16, 4)
        outer_lay.setSpacing(8)

        # 左列：标题 + 状态行（图标按钮单独占右侧，纵向居中，不会压到状态行/胶囊）
        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(2)
        title = QLabel("ContractSentinel")
        title.setObjectName("title")
        title.setFont(ui_font(16, weight=QFont.DemiBold, spacing=-0.3))
        col.addWidget(title)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        self._guard_dot = _Dot()
        row.addWidget(self._guard_dot)
        self.lb_guard = QLabel("守护中")
        self.lb_guard.setObjectName("navyText")
        self.lb_guard.setFont(ui_font(12))
        row.addWidget(self.lb_guard)
        row.addStretch(1)
        self._chip_dot = _Dot(TOKENS["muted"])
        row.addWidget(self._chip_dot)
        self.lb_chip = ElidedLabel("未连接", cap=140, pad_x=7)
        self.lb_chip.setObjectName("tag")
        self.lb_chip.setFont(ui_font(12))
        tabular(self.lb_chip)
        row.addWidget(self.lb_chip)
        col.addLayout(row)
        outer_lay.addLayout(col, 1)

        self.btn_settings_gear = IconButton("gear", "设置页（独立窗口）", size=32, on_navy=True)
        self.btn_settings_gear.clicked.connect(lambda: self.settings_page_requested.emit())
        outer_lay.addWidget(self.btn_settings_gear, 0, Qt.AlignVCenter)

        self.btn_hide_once = IconButton("eye_off", "立即隐藏本次全部标注", size=32, on_navy=True)
        self.btn_hide_once.clicked.connect(self.hide_once_requested.emit)
        outer_lay.addWidget(self.btn_hide_once, 0, Qt.AlignVCenter)

        # 数据镜像：qa/复制用（不进布局）
        self.status = QLabel("状态：启动中…")
        self.status.setVisible(False)
        return header

    def _build_doc_score_row(self) -> QWidget:
        """顶部文档行：文档名称（左）+ 得分（右，大号）。

        2026-11-11：合同大脑卡从面板拿掉后，文档名+得分是用户最关心的两项，
        提到正文最上面；模型/归档/登录等细节收进设置页或 tooltip，不再占主屏。"""
        row = QWidget()
        lay = QHBoxLayout(row)
        lay.setContentsMargins(16, 10, 16, 4)
        lay.setSpacing(10)
        self.lb_doc_name = ElidedLabel("—", cap=250, shrink=True)
        self.lb_doc_name.setObjectName("docName")
        self.lb_doc_name.setFont(ui_font(14, weight=QFont.Medium))
        self.lb_doc_name.setToolTip("当前文档")
        lay.addWidget(self.lb_doc_name, 1)
        self.lb_score_top = QLabel("—")
        self.lb_score_top.setObjectName("score")
        self.lb_score_top.setFont(ui_font(20, weight=QFont.DemiBold))
        tabular(self.lb_score_top)
        self.lb_score_top.setToolTip("风险得分：低于 40 需重点关注 / 40–70 一般 / 高于 70 较好")
        lay.addWidget(self.lb_score_top, 0, Qt.AlignVCenter)
        self._doc_score_row = row   # 实验性功能：存引用以便显隐/拖动/右键
        return row

    # ------------------------------------------------------------------ 设置组（Apple 式：主屏只留状态+操作，设置按需展开）
    def _build_settings_group(self, state: dict) -> None:
        """设置抽屉（方案轮：主屏不再占设置卡，右上角齿轮 → 侧滑抽屉）。

        内容 = 显示/快捷键/进阶滑块；抽屉比面板玻璃更不透明，开着时底下的卡片不透出。
        """
        self.set_card = self.settings_drawer = QWidget(self)
        self.settings_drawer.setObjectName("drawer")
        self.settings_drawer.setFixedWidth(280)
        self.settings_drawer.setVisible(False)
        d_lay = QVBoxLayout(self.settings_drawer)
        d_lay.setContentsMargins(12, 12, 12, 12)
        d_lay.setSpacing(10)

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(6)
        lab = QLabel("设置")
        lab.setObjectName("title")
        lab.setFont(ui_font(14, weight=QFont.DemiBold))
        head.addWidget(lab)
        head.addStretch(1)
        self.btn_drawer_close = IconButton("close", "关闭设置", size=26)
        self.btn_drawer_close.clicked.connect(self._toggle_settings_drawer)
        head.addWidget(self.btn_drawer_close)
        d_lay.addLayout(head)

        self.settings_body = QWidget()
        sb = _VisibleOnlyLayout(self.settings_body)
        sb.setContentsMargins(0, 0, 0, 0)
        sb.setSpacing(4)
        self._build_display(sb, state)
        self._build_more(sb, state)
        self._build_hotkeys(sb)
        self._build_agent(sb, state)
        self._build_skills(sb, state)
        self.settings_body.setVisible(True)
        self.settings_body.setMaximumHeight(self.settings_body.sizeHint().height())   # 顶对齐，多余空间沉底
        d_lay.addWidget(self.settings_body)
        d_lay.addStretch(1)
        self._settings_open = True
        self.btn_settings = self.settings_body        # 兼容锚点（QA 用它换算玻璃基色采样 y）

    def _tset_visible(self, w, visible: bool) -> None:
        """显隐与 maxHeight 同步：隐藏=0（sizeHint 不计它），显示=放开。
        弹簧动画中让弹簧驱动 maxH，这里只设可见性。"""
        c = getattr(self, "_collapse", None)
        if c is not None and getattr(c, "_collapse_widget", None) is w and c._t.isActive():
            w.setVisible(bool(visible))
            return
        w.setVisible(bool(visible))
        w.setMaximumHeight(16777215 if visible else 0)

    def _section_sync(self, which: str, want: bool) -> None:
        """合同库/风险清单整段的显隐弹簧（数据驱动出现/消失，岛只呈现相关的事）。"""
        sec = self.lib_section if which == "lib" else self.risk_section
        shown = sec.isVisible() and sec.maximumHeight() > 0
        if (want and not shown) or (not want and shown):
            self._apply_collapse(sec, want)

    def _toggle_settings(self) -> None:
        self._settings_open = True           # 卡包制：设置卡常开，不再折叠

    def settings_expanded(self) -> bool:
        return True

    def _toggle_more_actions(self) -> None:
        self._more_actions_open = True

    def actions_expanded(self) -> bool:
        return True

    def _toggle_detail(self) -> None:
        self._detail_open = True

    def detail_expanded(self) -> bool:
        return True

    # ------------------------------------------------------------------ 显示
    def _build_display(self, layout: QVBoxLayout, state: dict) -> None:
        # 一行双开关（半宽卡放不下长文案：短名 + tooltip）
        self.cb_row_wrap = QWidget()
        self.cb_row_wrap.setMaximumHeight(32)
        row = QHBoxLayout(self.cb_row_wrap)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        self.sw_display = TokenCheckBox("标注")
        self.sw_display.setChecked(bool(state.get("annotations_visible", True)))
        self.sw_display.toggled.connect(self._emit)
        self.sw_display.setToolTip("在页面上显示标注（关掉后标注隐藏，提示卡也不再出现）")
        self.sw_display.setMaximumHeight(28)
        row.addWidget(self.sw_display)
        self.sw_hover = TokenCheckBox("悬停卡")
        self.sw_hover.setChecked(bool(state.get("hover_cards", True)))
        self.sw_hover.toggled.connect(self._emit)
        self.sw_hover.setToolTip("提示卡只在鼠标悬停时出现（关掉则常显）")
        self.sw_hover.setMaximumHeight(28)
        row.addWidget(self.sw_hover)
        row.addStretch(1)
        layout.addWidget(self.cb_row_wrap)

        # 浓淡滑块：标签在上 + 整宽滑轨（与 2×2 进阶滑块同款，左缘按列对齐）
        self.grid_display = QWidget()
        self.grid_display.setMaximumHeight(40)
        ag = QGridLayout(self.grid_display)
        ag.setContentsMargins(0, 0, 0, 0)
        self.sl_alpha, self.lb_alpha = self._add_mini_slider(ag, 0, 0, "浓淡", 40, 255,
                                                            int(state.get("border_alpha", 110)))
        layout.addWidget(self.grid_display)

    # ------------------------------------------------------------------ 滑块栅格
    def _slider_grid(self) -> QWidget:
        """所有滑块共用 60 / 1fr / 52 的栅格 → 折叠前后轨道左右边缘像素级对齐。"""
        holder = QWidget()
        grid = QGridLayout(holder)
        grid.setContentsMargins(12, 8, 12, 0)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(4)
        grid.setColumnMinimumWidth(0, 60)
        grid.setColumnMinimumWidth(2, 52)
        grid.setColumnStretch(1, 1)
        return holder

    def _narrow_slider_grid(self) -> QWidget:
        """半宽设置卡用的窄滑块栅格：30 / 1fr / 34，行高 28。"""
        holder = QWidget()
        grid = QGridLayout(holder)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(0)
        grid.setColumnMinimumWidth(0, 30)
        grid.setColumnMinimumWidth(2, 34)
        grid.setColumnStretch(1, 1)
        return holder

    def _add_narrow_slider(self, holder: QWidget, row: int, label: str, lo: int, hi: int,
                           value: int, step: int = 1, unit: str = "") -> QSlider:
        grid = holder.layout()
        lab = QLabel(label)
        lab.setObjectName("muted")
        lab.setFont(ui_font(11))
        lab.setFixedWidth(30)
        lab.setToolTip(self._fmt_slider(label, value, unit) + (f"（{lo}–{hi}{(' ' + unit) if unit else ''}）"))
        grid.addWidget(lab, row, 0)
        sl = QSlider(Qt.Horizontal)
        sl.setRange(lo, hi)
        sl.setSingleStep(step)
        sl.setValue(value)
        sl.setFixedHeight(22)
        sl.setAccessibleName(label)
        sl.setAccessibleDescription(f"{lo} 到 {hi}{(' ' + unit) if unit else ''}")
        grid.addWidget(sl, row, 1)
        val = pill(self._fmt_slider(label, value, unit), cap=34)
        val.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        grid.addWidget(val, row, 2)
        grid.setRowMinimumHeight(row, 24)
        sl.valueChanged.connect(lambda v, s=sl, w=val, lb=label, u=unit: self._on_slider(s, w, lb, v, u))
        sl.sliderReleased.connect(self._emit)
        return sl

    def _add_mini_slider(self, grid: QGridLayout, row: int, col: int, label: str, lo: int, hi: int,
                         value: int, step: int = 1, unit: str = "") -> tuple:
        """2×2 迷你滑块：标签+数值在上、整宽滑轨在下（半宽卡专用）。"""
        cell = QWidget()
        cv = QVBoxLayout(cell)
        cv.setContentsMargins(0, 0, 0, 0)
        cv.setSpacing(2)
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(4)
        lab = QLabel(label)
        lab.setObjectName("muted")
        lab.setFont(ui_font(11))
        lab.setToolTip(self._fmt_slider(label, value, unit) + (f"（{lo}–{hi}{(' ' + unit) if unit else ''}）"))
        top.addWidget(lab)
        top.addStretch(1)
        def _compact(v):
            if unit:
                return f"{v}{unit}"
            return self._fmt_slider(label, v, unit)
        val = pill(_compact(value), cap=48)
        val.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        top.addWidget(val)
        cv.addLayout(top)
        sl = QSlider(Qt.Horizontal)
        sl.setRange(lo, hi)
        sl.setSingleStep(step)
        sl.setValue(value)
        sl.setFixedHeight(22)
        sl.setAccessibleName(label)
        sl.setAccessibleDescription(f"{lo} 到 {hi}{(' ' + unit) if unit else ''}")
        cv.addWidget(sl)
        grid.addWidget(cell, row, col)
        sl.valueChanged.connect(lambda v, s=sl, w=val, lb=label, u=unit: self._on_slider(s, w, lb, v, u))
        sl.sliderReleased.connect(self._emit)
        return sl, val

    def _add_slider(self, holder: QWidget, row: int, label: str, lo: int, hi: int,
                    value: int, step: int = 1, unit: str = "") -> QSlider:
        grid = holder.layout()
        lab = QLabel(label)
        lab.setObjectName("muted")
        lab.setFont(ui_font(12))
        lab.setFixedWidth(60)
        grid.addWidget(lab, row, 0)
        sl = QSlider(Qt.Horizontal)
        sl.setRange(lo, hi)
        sl.setSingleStep(step)
        sl.setValue(value)
        sl.setFixedHeight(22)                 # 否则 handle 的 margin:-5px 会被裁
        sl.setAccessibleName(label)
        sl.setAccessibleDescription(f"{lo} 到 {hi}{(' ' + unit) if unit else ''}")
        grid.addWidget(sl, row, 1)
        val = pill(self._fmt_slider(label, value, unit), cap=52)
        val.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        grid.addWidget(val, row, 2)
        grid.setRowMinimumHeight(row, 32)
        sl.valueChanged.connect(lambda v, s=sl, w=val, lb=label, u=unit: self._on_slider(s, w, lb, v, u))
        sl.sliderReleased.connect(self._emit)
        return sl

    @staticmethod
    def _fmt_slider(label: str, value: int, unit: str) -> str:
        if "宽度" in label:
            return f"{value / 2:.1f}"
        if "浓淡" in label:
            return f"{round(value * 100 / 255)}%"
        if "外扩" in label:
            return f"{value}/{max(6, value - 2)}"
        return f"{value}{(' ' + unit) if unit else ''}"
    def _on_slider(self, slider: QSlider, pillw, label: str, value: int, unit: str) -> None:
        pillw.setText(self._fmt_slider(label, value, unit))
        if slider is self.sl_width:
            self.lb_width = pillw
        self._commit_timer.start()            # 停手 150ms 再落盘（拖动时不写设置）

    # ------------------------------------------------------------------ 快捷键
    def _build_hotkeys(self, layout: QVBoxLayout) -> None:
        # 快捷键重设（设置抽屉里两行）：[名称][当前键][输入框][应用]
        self.hk_wrap = QWidget()
        hk_lay = QVBoxLayout(self.hk_wrap)
        hk_lay.setContentsMargins(0, 0, 0, 0)
        hk_lay.setSpacing(6)
        self.cb_hotkey, self.lb_hotkey, self.btn_apply_hotkey, self._holder_hotkey = self._hotkey_pair(
            hk_lay, self._registered_hotkey, "按一下隐藏 / 恢复本次标注", "hotkey", label="隐藏/恢复")
        self.cb_rescan, self.lb_rescan, self.btn_apply_rescan, self._holder_rescan = self._hotkey_pair(
            hk_lay, self._registered_rescan, "按一下丢掉旧框，立刻重新识别并框选一遍", "rescan", label="重识别")
        layout.addWidget(self.hk_wrap)

    # ------------------------------------------------------------------ Agent（docs/18：半自主 + 阈值）
    def _build_agent(self, layout: QVBoxLayout, state: dict) -> None:
        """Agent：自主档位 + 自动归档 + 阈值。卡包式小控件，无下拉。"""
        self.agent_wrap = QWidget()
        aw = QVBoxLayout(self.agent_wrap)
        aw.setContentsMargins(0, 0, 0, 0)
        aw.setSpacing(6)
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(6)
        lab = QLabel("Agent")
        lab.setObjectName("title")
        lab.setFont(ui_font(13, weight=QFont.DemiBold))
        head.addWidget(lab)
        self.lb_agent_tier_desc = WrapLabel("半自主：高置信自动，低置信问你", max_text_width=240)
        self.lb_agent_tier_desc.setObjectName("hint")
        self.lb_agent_tier_desc.setFont(ui_font(11))
        head.addWidget(self.lb_agent_tier_desc, 1)
        aw.addLayout(head)

        self.agent_sliders = QWidget()
        ag = QGridLayout(self.agent_sliders)
        ag.setContentsMargins(0, 0, 0, 0)
        ag.setHorizontalSpacing(10)
        ag.setVerticalSpacing(2)
        ag.setColumnStretch(0, 1)
        ag.setColumnStretch(1, 1)
        self.sl_agent_tier, self.lb_agent_tier = self._add_mini_slider(ag, 0, 0, "自主", 1, 3,
                                                                       int(state.get("agent_tier", 2)))
        self.sl_agent_tier.setSingleStep(1)
        self.sl_agent_tier.setPageStep(1)
        self.sl_agent_tier.valueChanged.connect(self._update_tier_desc)
        self.sl_agent_auto, self.lb_agent_auto = self._add_mini_slider(ag, 0, 1, "自动≥", 50, 100,
                                                                       int(state.get("agent_auto_threshold", 85)), unit="%")
        self.sl_agent_ask, self.lb_agent_ask = self._add_mini_slider(ag, 1, 1, "问≥", 30, 90,
                                                                     int(state.get("agent_ask_threshold", 60)), unit="%")
        aw.addWidget(self.agent_sliders)
        self.sw_agent_archive = TokenCheckBox("自动归档（匹配≥80% 才动手）")
        self.sw_agent_archive.setChecked(bool(state.get("agent_auto_archive", False)))
        self.sw_agent_archive.toggled.connect(self._emit)
        self.sw_agent_archive.setMaximumHeight(28)
        aw.addWidget(self.sw_agent_archive)
        layout.addWidget(self.agent_wrap)
        self._update_tier_desc()

    def _update_tier_desc(self) -> None:
        desc = {1: "纯副驾：只建议，都你来动手",
                2: "半自主：高置信自动，低置信问你",
                3: "自主：阈值内全部自动执行"}.get(getattr(self, "sl_agent_tier", None) and self.sl_agent_tier.value(), "")
        if desc:
            self.lb_agent_tier_desc.setText(desc)

    # ------------------------------------------------------------------ Skills（docs/18 §6：SKILL.md 标准格式）
    def _build_skills(self, layout: QVBoxLayout, state: dict) -> None:
        """技能：列表（启用/删除）+ 添加（本地路径 / GitHub 链接）。"""
        self.skills_wrap = QWidget()
        sw = QVBoxLayout(self.skills_wrap)
        sw.setContentsMargins(0, 0, 0, 0)
        sw.setSpacing(6)
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(6)
        lab = QLabel("技能")
        lab.setObjectName("title")
        lab.setFont(ui_font(13, weight=QFont.DemiBold))
        head.addWidget(lab)
        hint = WrapLabel("启用的技能会注入共享大脑的提示词", max_text_width=240)
        hint.setObjectName("hint")
        hint.setFont(ui_font(11))
        head.addWidget(hint, 1)
        sw.addLayout(head)

        self._skills_rows = QWidget()
        self._skills_rows_lay = QVBoxLayout(self._skills_rows)
        self._skills_rows_lay.setContentsMargins(0, 0, 0, 0)
        self._skills_rows_lay.setSpacing(2)
        sw.addWidget(self._skills_rows)

        add_row = QHBoxLayout()
        add_row.setContentsMargins(0, 0, 0, 0)
        add_row.setSpacing(6)
        self.ed_skill_add = QLineEdit()
        self.ed_skill_add.setPlaceholderText("本地文件夹或 GitHub 链接")
        self.ed_skill_add.setMaximumHeight(28)
        add_row.addWidget(self.ed_skill_add, 1)
        self.btn_skill_add = QPushButton("添加")
        self.btn_skill_add.setMaximumHeight(28)
        self.btn_skill_add.clicked.connect(self._add_skill)
        add_row.addWidget(self.btn_skill_add)
        sw.addLayout(add_row)
        self.lb_skill_status = WrapLabel("—", max_text_width=260)
        self.lb_skill_status.setObjectName("hint")
        self.lb_skill_status.setFont(ui_font(11))
        sw.addWidget(self.lb_skill_status)
        layout.addWidget(self.skills_wrap)
        self._rebuild_skill_rows()

    def _rebuild_skill_rows(self) -> None:
        try:
            from .agent.skills import SkillManager
            mgr = SkillManager()
        except Exception:
            mgr = None
        lay = self._skills_rows_lay
        while lay.count():
            it = lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.deleteLater()
        if mgr is None:
            return
        for sk in mgr.list():
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(6)
            nm = QLabel(sk.display_name if sk.display_name != sk.name else sk.name)
            nm.setObjectName("muted")
            nm.setFont(ui_font(12))
            nm.setToolTip(sk.description)
            row.addWidget(nm, 1)
            cb = TokenCheckBox("启用")
            cb.setChecked(sk.enabled)
            cb.setMaximumHeight(24)
            def on_toggle(v, n=sk.name, m=mgr):
                m.set_enabled(n, bool(v))
            cb.toggled.connect(on_toggle)
            row.addWidget(cb)
            rm = QPushButton("移除")
            rm.setMaximumHeight(24)
            def on_remove(n=sk.name, m=mgr):
                if m.remove(n):
                    self._rebuild_skill_rows()
            rm.clicked.connect(on_remove)
            row.addWidget(rm)
            self._skills_rows_lay.addLayout(row)

    def _add_skill(self) -> None:
        raw = self.ed_skill_add.text().strip()
        if not raw:
            return
        self.btn_skill_add.setEnabled(False)
        self.lb_skill_status.setText("添加中（GitHub 链接要几秒）…")

        def run():
            try:
                from .agent.skills import SkillManager
                mgr = SkillManager()
                if raw.lower().startswith("http"):
                    sk = mgr.add_github(raw)
                else:
                    sk = mgr.add_local(raw)
                res = (True, f"已添加：{sk.display_name}", "")
            except Exception as exc:
                res = (False, "", f"{type(exc).__name__}: {str(exc)[:80]}")
            QTimer.singleShot(0, lambda: self._skill_add_done(res))
        threading.Thread(target=run, daemon=True).start()

    def _skill_add_done(self, res) -> None:
        ok, msg, err = res
        self.btn_skill_add.setEnabled(True)
        self.lb_skill_status.setText(msg if ok else f"添加失败：{err}")
        if ok:
            self.ed_skill_add.clear()
            self._rebuild_skill_rows()

    def _hotkey_row(self, layout: QVBoxLayout, label: str, registered: str, hint: str):
        row = QHBoxLayout()
        row.setContentsMargins(0, 6, 0, 0)
        row.setSpacing(10)
        name = QLabel(label)
        name.setObjectName("muted")
        name.setFont(ui_font(12))
        name.setFixedWidth(56)
        row.addWidget(name)

        holder = _InputHolder(registered, registered)
        row.addWidget(holder, 1)
        apply_btn = QPushButton("应用")
        row.addWidget(apply_btn)
        layout.addLayout(row)

        status_row = QHBoxLayout()
        status_row.setContentsMargins(66, 2, 0, 0)
        status_row.setSpacing(6)
        dot = _Dot(TOKENS["success"])
        status_row.addWidget(dot)
        status = WrapLabel(hint, max_text_width=280)   # 普通 QLabel 会把整句中文当一个"词"顶出右边距
        status.setObjectName("hint")
        status.setFont(ui_font(12))
        status_row.addWidget(status, 1)
        layout.addLayout(status_row)

        def on_apply() -> None:
            if holder is self._holder_hotkey:
                self._registered_hotkey = holder.pending()
            else:
                self._registered_rescan = holder.pending()
            holder.mark_applied()
            self._on_hotkey_edited()          # 应用完把"未应用/点亮"状态清掉，否则按钮一直亮着
            self._emit()

        apply_btn.clicked.connect(on_apply)
        holder.changed.connect(self._on_hotkey_edited)
        return holder.combo, status, apply_btn, holder

    def _hotkey_pair(self, lay: QVBoxLayout, registered: str, hint: str, kind: str, label: str = ""):
        """一行快捷键重设：[名称][当前键][输入框][应用]。"""
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        if label:
            nm = QLabel(label)
            nm.setObjectName("muted")
            nm.setFont(ui_font(11))
            nm.setFixedWidth(58)
            nm.setToolTip(hint)
            row.addWidget(nm)
        keycap = QLabel(registered or ("F8" if kind == "hotkey" else "F9"))
        keycap.setObjectName("keycap")
        keycap.setFont(ui_font(11))
        keycap.setToolTip(hint)
        row.addWidget(keycap)
        holder = _InputHolder(registered, registered)
        holder.setToolTip(hint)
        holder.setFixedWidth(90)
        holder.setFixedHeight(28)
        row.addWidget(holder)
        apply_btn = QPushButton("应用")
        apply_btn.setFixedWidth(40)
        apply_btn.setToolTip(hint)
        row.addWidget(apply_btn)
        row.addStretch(1)
        lay.addLayout(row)
        status = WrapLabel(hint, max_text_width=10)
        status.setObjectName("hint")
        status.setVisible(False)
        status.setMaximumHeight(0)

        def on_apply() -> None:
            key = holder.pending()
            if kind == "hotkey":
                self._registered_hotkey = key
                self._keycap_action_hotkey.setText(key)
            else:
                self._registered_rescan = key
                self._keycap_action_rescan.setText(key)
            holder.mark_applied()
            keycap.setText(key)
            self._on_hotkey_edited()
            self._emit()

        apply_btn.clicked.connect(on_apply)
        holder.changed.connect(self._on_hotkey_edited)
        if kind == "hotkey":
            self._keycap_hotkey = keycap
        else:
            self._keycap_rescan = keycap
        return holder.combo, status, apply_btn, holder

    def _on_hotkey_edited(self) -> None:
        """下拉框改动只是"待应用"，**不落盘**（否则没点应用就把未注册的键写进设置）。"""
        for holder, btn in ((self._holder_hotkey, self.btn_apply_hotkey),
                            (self._holder_rescan, self.btn_apply_rescan)):
            pending = holder.pending() != holder.registered()
            btn.setObjectName("primary" if pending else "")
            btn.setEnabled(pending)
            style = btn.style()
            style.unpolish(btn)
            style.polish(btn)

    def set_registered_hotkeys(self, hotkey: str, rescan: str) -> None:
        """ControlCenter 注册完成后回写（kbd 显示已注册键，清掉"未应用"）。"""
        self._registered_hotkey = hotkey or self._registered_hotkey
        self._registered_rescan = rescan or self._registered_rescan
        self._holder_hotkey.set_registered(self._registered_hotkey)
        self._holder_rescan.set_registered(self._registered_rescan)
        kc1 = getattr(self, "_keycap_hotkey", None)
        kc2 = getattr(self, "_keycap_rescan", None)
        if kc1 is not None:
            kc1.setText(hotkey or self._registered_hotkey)
        if kc2 is not None:
            kc2.setText(rescan or self._registered_rescan)
        self._on_hotkey_edited()

    # ------------------------------------------------------------------ 更多设置
    def _build_more(self, layout: QVBoxLayout, state: dict) -> None:
        # 卡包制：无「更多设置」折叠头——隐私行 + 4 条进阶滑块（2×2）平铺进设置卡
        self.img_row_wrap = QWidget()
        self.img_row_wrap.setMaximumHeight(28)
        row = QHBoxLayout(self.img_row_wrap)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        self.sw_images = TokenCheckBox("图片")
        self.sw_images.setChecked(bool(state.get("include_images", False)))
        self.sw_images.toggled.connect(self._emit)
        self.sw_images.setToolTip("同时监控图片查看器（合同正文可能进入外部软件的内存/缓存）")
        self.sw_images.setMaximumHeight(28)
        row.addWidget(self.sw_images)
        row.addWidget(tag("隐私"))
        row.addStretch(1)
        layout.addWidget(self.img_row_wrap)

        # 4 条进阶滑块 2×2 并排（标签+数值在上、整宽滑轨在下：半宽卡也拖得开）
        self.more = QWidget()
        mg = QGridLayout(self.more)
        mg.setContentsMargins(0, 0, 0, 0)
        mg.setHorizontalSpacing(10)
        mg.setVerticalSpacing(2)
        mg.setColumnStretch(0, 1)
        mg.setColumnStretch(1, 1)
        self.sl_width, self.lb_width = self._add_mini_slider(mg, 0, 0, "宽度", 1, 4,
                                                            int(round(float(state.get("border_width", 1.0)) * 2)))
        self.sl_grace, self.lb_grace = self._add_mini_slider(mg, 0, 1, "宽限", 0, 1500,
                                                             int(state.get("hover_grace_ms", 550)), step=50, unit="ms")
        self.sl_pad, self.lb_pad = self._add_mini_slider(mg, 1, 0, "外扩", 0, 40,
                                                         int(state.get("hover_pad_y", 14)), unit="px")
        self.lb_pad_x = pill(f"横向 {max(6, int(state.get('hover_pad_y', 14)) - 2)} px", cap=90)
        self.lb_pad_x.setVisible(False)
        self.lb_pad_x.setMaximumHeight(0)   # 横向外扩已并进「外扩」值（14/12）
        self.sl_poll, self.lb_poll = self._add_mini_slider(mg, 1, 1, "轮询", 150, 1500,
                                                           int(state.get("poll_interval_ms", 400)), step=50, unit="ms")
        self.more.setVisible(True)
        layout.addWidget(self.more)
        self._more_open = True
        self.btn_more = None

    # ------------------------------------------------------------------ ContractMind
    def _build_contractmind(self, layout: QVBoxLayout, state: dict) -> None:
        # 模块卡片化：整段 ContractMind 包进圆角玻璃卡（内边距带来留白，打破连片感）
        self.cm_card = QWidget()
        self.cm_card.setObjectName("card")
        c_lay = QVBoxLayout(self.cm_card)
        c_lay.setContentsMargins(10, 8, 10, 8)
        c_lay.setSpacing(0)

        self.lb_cm_state = QLabel("检查中…")     # 数据镜像（自检/复制用）
        self.lb_cm_state.setObjectName("muted")
        self.lb_cm_state.setVisible(False)
        self.cm_badge = badge("检查中…", "off", cap=100)
        c_lay.addWidget(eyebrow_row("合同大脑", self.cm_badge, top=4))

        self.lb_cm_note = WrapLabel("—", max_text_width=160)
        self.lb_cm_note.setMaximumHeight(40)   # 状态行：单行注解，不膨胀
        self.lb_cm_note.setObjectName("note")
        self.lb_cm_note.setFont(ui_font(12))        # 降噪：状态行比正文小一号
        self.lb_cm_note.setTextFormat(Qt.RichText)  # 数字加粗提亮（_note_html）
        c_lay.addWidget(self.lb_cm_note)

        # Agent（docs/18）：状态 + 共享大脑 + 最近活动，各一行、不膨胀
        self.lb_agent_state = WrapLabel("Agent：待命", max_text_width=170)
        self.lb_agent_state.setObjectName("note")
        self.lb_agent_state.setFont(ui_font(12))
        self.lb_agent_state.setMaximumHeight(20)
        c_lay.addWidget(self.lb_agent_state)
        self.lb_agent_activity = WrapLabel("—", max_text_width=170)
        self.lb_agent_activity.setObjectName("muted")
        self.lb_agent_activity.setFont(ui_font(11))
        self.lb_agent_activity.setMaximumHeight(18)
        c_lay.addWidget(self.lb_agent_activity)

        # 「详情」：明细/均分/mock/归档态/loading/登录/自动归档/合同档案 收进一条折叠行——
        # 主屏只留状态行+操作（克制），点「详情」弹簧展开。
        self.detail_body = QWidget()
        d_lay = QVBoxLayout(self.detail_body)
        d_lay.setContentsMargins(0, 0, 0, 0)
        d_lay.setSpacing(0)

        # inline-meta：两列栅格（直接进 d_lay，不再套 HBox+stretch —— 那样会被裁字）
        self.meta_row = QWidget()
        self.meta_grid = QGridLayout(self.meta_row)
        self.meta_grid.setContentsMargins(0, 4, 0, 0)
        self.meta_grid.setVerticalSpacing(2)
        self.meta_grid.setColumnStretch(0, 1)   # 单列：卡是半宽，两列会挤爆
        d_lay.addWidget(self.meta_row)
        self.lb_cm_detail = WrapLabel("—", max_text_width=170)   # 数据镜像
        self.lb_cm_detail.setVisible(False)
        d_lay.addWidget(self.lb_cm_detail)

        # 均分单独一行（18px 数字混在 12px 两列里会破节奏）
        self.score_row = QWidget()
        sr = QHBoxLayout(self.score_row)
        sr.setContentsMargins(0, 4, 0, 0)
        sr.setSpacing(8)
        lab = QLabel("均分")
        lab.setObjectName("muted")
        lab.setFont(ui_font(12))
        sr.addWidget(lab)
        self.lb_score = QLabel("—")
        self.lb_score.setObjectName("score")
        self.lb_score.setFont(ui_font(18, weight=QFont.DemiBold))
        tabular(self.lb_score)
        sr.addWidget(self.lb_score)
        self.lb_score_hint = WrapLabel("低于 40 需重点关注 / 40–70 一般 / 高于 70 较好",
                                       max_text_width=170)
        self.lb_score_hint.setObjectName("muted")
        self.lb_score_hint.setFont(ui_font(12))
        self.lb_score_hint.setVisible(False)
        self.lb_score_hint.setMaximumHeight(0)   # 半宽卡放不下长注解：进 tooltip
        self.lb_score.setToolTip("低于 40 需重点关注 / 40–70 一般 / 高于 70 较好")
        sr.addWidget(self.lb_score_hint)
        sr.addStretch(1)
        self.score_row.setVisible(False)
        self.score_row.setMaximumHeight(0)
        d_lay.addWidget(self.score_row)

        self.tag_mock = tag("mock")
        self.tag_mock.setVisible(False)
        mock_row = QHBoxLayout()
        mock_row.setContentsMargins(0, 8, 0, 0)
        mock_row.addWidget(self.tag_mock)
        mock_row.addStretch(1)
        d_lay.addLayout(mock_row)

        # 归档状态：note（有内容）与 empty（空状态）分成两个控件，互斥显隐
        self.lb_cm_archive = WrapLabel("", max_text_width=170)
        self.lb_cm_archive.setMaximumHeight(40)   # 归档行：单行注解，不膨胀
        self.lb_cm_archive.setObjectName("note")
        self.lb_cm_archive.setFont(ui_font(13))
        self.lb_cm_archive.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.lb_cm_archive.setVisible(False)
        self.lb_cm_archive.setMaximumHeight(0)
        d_lay.addWidget(self.lb_cm_archive)

        self.lb_cm_archive_empty = WrapLabel("尚未检测到合同", max_text_width=170)
        self.lb_cm_archive_empty.setObjectName("empty")
        self.lb_cm_archive_empty.setAlignment(Qt.AlignCenter)
        d_lay.addWidget(self.lb_cm_archive_empty)

        # loading / 错误 / 骨架
        self.state_row = StateRow("empty", "")
        self.state_row.setVisible(False)
        self.state_row.retry.connect(lambda: self.cm_action.emit("refresh"))
        self.state_row.setMaximumHeight(0)
        d_lay.addWidget(self.state_row)

        self.login_wrap = QWidget()
        login = QHBoxLayout(self.login_wrap)
        login.setContentsMargins(0, 0, 0, 0)
        login.setSpacing(8)
        self.ed_cm_user = QLineEdit()
        self.ed_cm_user.setPlaceholderText("账号")
        self.ed_cm_user.setAccessibleName("ContractMind 账号")
        self.ed_cm_pwd = QLineEdit()
        self.ed_cm_pwd.setPlaceholderText("密码")
        self.ed_cm_pwd.setAccessibleName("ContractMind 密码")
        self.ed_cm_pwd.setEchoMode(QLineEdit.Password)
        self.btn_cm_login = QPushButton("登录")
        self.btn_cm_login.setObjectName("primary")
        self.btn_cm_login.clicked.connect(self.cm_login_clicked.emit)
        login.addWidget(self.ed_cm_user, 1)
        login.addWidget(self.ed_cm_pwd, 1)
        login.addWidget(self.btn_cm_login)
        self.login_wrap.setVisible(False)   # 未连接时才需要登录（数据驱动）
        self.login_wrap.setMaximumHeight(0)
        d_lay.addWidget(self.login_wrap)

        arc = QWidget()
        arc_lay = QHBoxLayout(arc)
        arc_lay.setContentsMargins(0, 4, 0, 0)
        arc_lay.setSpacing(8)
        self.lb_archive_switch = WrapLabel("自动归档", max_text_width=60)
        self.lb_archive_switch.setToolTip("打开合同即自动归档并评审（同一份只归档一次，需已登录）")
        arc_lay.addWidget(self.lb_archive_switch, 1)
        self.sw_cm_archive = TokenSwitch(bool(state.get("auto_archive", False)))
        self.sw_cm_archive.set_tooltip(
            "关（默认）：打开合同只在**本机**识别并存入合同库，不上传任何东西。\n"
            "开：打开一份有新内容的合同就自动上传到 ContractMind 并触发评审——\n"
            "　　· 会在 ContractMind 的数据库里创建记录\n"
            "　　· 会把合同正文发送到它那边\n"
            "　　· 用真模型时会消耗你的模型额度\n"
            "同一份合同只会自动归档一次（按文档指纹去重）。需要已登录。")
        self.sw_cm_archive.toggled.connect(lambda _v: self._emit())
        arc_lay.addWidget(self.sw_cm_archive, 0, Qt.AlignTop)
        d_lay.addWidget(arc)

        self.arch_wrap = QWidget()
        arch = QHBoxLayout(self.arch_wrap)
        arch.setContentsMargins(0, 4, 0, 0)
        arch.setSpacing(8)
        name = QLabel("合同档案")
        name.setObjectName("muted")
        name.setFont(ui_font(12))
        name.setFixedWidth(56)
        self.lb_archive_name = name
        name.setToolTip("ContractMind **服务端**上的合同档案：只有点过「归档当前合同」上传过的才会出现在这里")
        arch.addWidget(name)
        self.cb_cm_contract = TokenComboBox()
        self.cb_cm_contract.setToolTip("ContractMind 上最近的合同档案；选中后『查看报告』针对这一份。")
        self.cb_cm_contract.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.cb_cm_contract.setMinimumContentsLength(8)
        self.cb_cm_contract.currentIndexChanged.connect(self._on_contract_changed)
        arch.addWidget(self.cb_cm_contract, 1)
        self.arch_wrap.setVisible(False)
        self.arch_wrap.setMaximumHeight(0)
        d_lay.addWidget(self.arch_wrap)   # 稍后由 _build_footer 收养

        self.btn_detail = None            # 「详情」不再是折叠行：明细与状态同卡平铺
        self.detail_body.setVisible(True)
        self.detail_body.setMaximumHeight(16777215)
        c_lay.addWidget(self.detail_body)
        self._detail_open = True
        # 2026-11-11：合同大脑卡藏起来（控件保留做数据镜像/自检），不再占网格；
        # 文档名+得分已提到顶部行，库/风险占满全宽。
        self.cm_card.setParent(self.body)
        self.cm_card.setVisible(False)
        self.cm_card.setMaximumHeight(0)

    # ------------------------------------------------------------------ 本机合同库
    def _build_library(self, layout: QVBoxLayout) -> None:
        # 卡包制：数据卡——整段圆角卡，随数据弹簧出现/消失，无折叠行
        self.lib_section = QWidget()
        self.lib_section.setObjectName("card")
        s_lay = QVBoxLayout(self.lib_section)
        s_lay.setContentsMargins(10, 0, 10, 0)
        s_lay.setSpacing(1)
        self.lb_lib_state = QLabel("—")          # 数据镜像
        self.lb_lib_state.setObjectName("muted")
        self.lb_lib_state.setVisible(False)
        self.lib_pill = pill("0 份", cap=90)
        self.btn_cm_lib = None                   # 「查看本机合同库」不再需要（卡直接展示）
        head_right = QWidget()
        hr = QHBoxLayout(head_right)
        hr.setContentsMargins(0, 0, 0, 0)
        hr.setSpacing(8)
        hr.addWidget(self.lib_pill)
        s_lay.addWidget(eyebrow_row("本机合同库", head_right, top=0))

        # 2026-11-11：本机合同库改成下拉（一行），不再用大表格占空间
        self.cb_lib = QComboBox()
        self.cb_lib.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.cb_lib.setMinimumContentsLength(8)
        self.cb_lib.setToolTip("本机合同库（打开的合同自动入库）")
        s_lay.addWidget(self.cb_lib)

        self.lb_cm_lib = WrapLabel("", max_text_width=158)   # 数据镜像（半宽卡内换行）
        self.lb_cm_lib.setVisible(False)
        s_lay.addWidget(self.lb_cm_lib)

        self.lb_lib_empty = WrapLabel("打开合同自动入库", max_text_width=158)
        self.lb_lib_empty.setMaximumHeight(24)
        self.lb_lib_empty.setObjectName("empty")
        self.lb_lib_empty.setAlignment(Qt.AlignCenter)
        s_lay.addWidget(self.lb_lib_empty)

        # 表头固定 + 只有行滚动（等价 el-table 的 sticky header）
        self.lib_wrap = QWidget()
        wrap_lay = QVBoxLayout(self.lib_wrap)
        wrap_lay.setContentsMargins(0, 0, 0, 0)
        wrap_lay.setSpacing(0)

        self.lib_head = QWidget()
        self.lib_head.setObjectName("tableHead")
        self.lib_head.setFixedHeight(32)
        hg = QGridLayout(self.lib_head)
        hg.setContentsMargins(8, 0, 8, 0)
        hg.setHorizontalSpacing(8)
        hg.setColumnMinimumWidth(1, 46)
        hg.setColumnMinimumWidth(2, 84)
        for col, text, align in ((0, "合同", Qt.AlignLeft), (1, "条数", Qt.AlignRight),
                                 (2, "状态", Qt.AlignLeft)):
            lab = QLabel(text)
            lab.setObjectName("muted")
            lab.setFont(ui_font(12))
            lab.setAlignment(align | Qt.AlignVCenter)
            hg.addWidget(lab, 0, col)
        hg.setColumnStretch(0, 1)
        wrap_lay.addWidget(self.lib_head)

        self.lib_rows = QWidget()
        self.lib_rows_lay = QVBoxLayout(self.lib_rows)
        self.lib_rows_lay.setContentsMargins(0, 0, 0, 0)
        self.lib_rows_lay.setSpacing(0)

        self.lib_scroll = _WheelPassScroll()
        self.lib_scroll.setWidgetResizable(True)
        self.lib_scroll.setFrameShape(QFrame.NoFrame)
        self.lib_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.lib_scroll.setFocusPolicy(Qt.NoFocus)
        self.lib_scroll.setMaximumHeight(190)
        self.lib_scroll.setWidget(self.lib_rows)
        wrap_lay.addWidget(self.lib_scroll)

        self.lib_wrap.setVisible(False)
        self.lib_wrap.setMaximumHeight(0)
        s_lay.addWidget(self.lib_wrap)
        self.lib_section.setVisible(False)
        self.lib_section.setMaximumHeight(0)
        layout.addWidget(self.lib_section, 0, 0, 1, 2)
        self.lib_expanded_flag = False

    # ------------------------------------------------------------------ 风险清单
    def _build_risks(self, layout: QVBoxLayout) -> None:
        # 卡包制：风险卡——整段圆角卡，有评审数据时弹簧出现，无折叠行
        self.risk_section = QWidget()
        self.risk_section.setObjectName("card")
        r_lay = QVBoxLayout(self.risk_section)
        r_lay.setContentsMargins(10, 0, 10, 2)
        r_lay.setSpacing(1)
        self.risk_badge = badge("—", "off", cap=100)
        self.risk_badge.setVisible(False)
        self.btn_cm_risks = None                 # 「查看风险清单」不再需要
        head_right = QWidget()
        hr = QHBoxLayout(head_right)
        hr.setContentsMargins(0, 0, 0, 0)
        hr.setSpacing(8)
        hr.addWidget(self.risk_badge)
        r_lay.addWidget(eyebrow_row("风险清单", head_right, top=2))

        self.lb_cm_review = WrapLabel("", max_text_width=158)
        self.lb_cm_review.setObjectName("riskNote")
        self.lb_cm_review.setFont(ui_font(12))
        self.lb_cm_review.setVisible(False)
        self.lb_cm_review.setMaximumHeight(0)
        r_lay.addWidget(self.lb_cm_review)

        self.lb_cm_risks = WrapLabel("", max_text_width=158)   # 数据镜像（半宽卡内换行）
        self.lb_cm_risks.setVisible(False)
        r_lay.addWidget(self.lb_cm_risks)

        self.risk_box = QWidget()
        self.risk_box.setMaximumHeight(0)   # 内嵌容器：卡样式由 section 提供
        self.risk_rows_lay = QVBoxLayout(self.risk_box)
        self.risk_rows_lay.setContentsMargins(0, 0, 0, 0)
        self.risk_rows_lay.setSpacing(0)
        self.risk_box.setVisible(False)
        r_lay.addWidget(self.risk_box)

        self.lb_risk_empty = WrapLabel("暂无风险", max_text_width=158)
        self.lb_risk_empty.setMaximumHeight(24)
        self.lb_risk_empty.setObjectName("empty")
        self.lb_risk_empty.setAlignment(Qt.AlignCenter)
        r_lay.addWidget(self.lb_risk_empty)
        self.risk_section.setVisible(False)
        self.risk_section.setMaximumHeight(0)
        layout.addWidget(self.risk_section, 1, 0, 1, 2)
        self.risks_open = True

    # ------------------------------------------------------------------ 页脚
    def _build_footer(self) -> QWidget:
        footer = QFrame()
        footer.setObjectName("footer")
        lay = QVBoxLayout(footer)
        lay.setContentsMargins(16, 4, 16, 4)
        lay.setSpacing(4)

        card = QWidget()
        card.setObjectName("card")
        card_lay = QVBoxLayout(card)
        card_lay.setContentsMargins(10, 4, 10, 4)
        card_lay.setSpacing(4)
        lay.addWidget(card)

        # 底部 = 低频操作，一行极简：PDF（文字）+ 3 个图标按钮 + 退出
        self.btn_cm_report_pdf = ActionButton("报告存 PDF", "download")
        self.btn_cm_report_pdf.setMaximumHeight(38)
        self.btn_cm_report_pdf.setToolTip("HTML 直接在浏览器里看，PDF 便于留档")
        top_row = QWidget()
        tr = QHBoxLayout(top_row)
        tr.setContentsMargins(0, 0, 0, 0)
        tr.setSpacing(6)
        self.btn_cm_report_pdf.setMinimumWidth(118)
        tr.addWidget(self.btn_cm_report_pdf, 3)
        self.btn_cm_report = IconButton("doc", "查看报告")
        self.btn_cm_pull = IconButton("refresh", "拉取规则")
        self.btn_cm_archive = IconButton("archive", "归档当前合同")
        for _b in (self.btn_cm_report, self.btn_cm_pull, self.btn_cm_archive):
            tr.addWidget(_b, 0, Qt.AlignVCenter)
        self.btn_quit = QPushButton("退出组件")
        self.btn_quit.setObjectName("danger")
        self.btn_quit.setMaximumHeight(22)
        self.btn_quit.clicked.connect(self._on_quit_clicked)
        tr.addWidget(self.btn_quit)
        card_lay.addWidget(top_row)
        self.btn_more_actions = None
        self._more_actions_open = True

        # 合同档案下拉（原 CM 卡详情区）：有档案项时才出现
        if getattr(self, "arch_wrap", None) is not None:
            self.arch_wrap.setParent(card)
            card_lay.addWidget(self.arch_wrap)

        self.btn_hotkey_hint = QLabel("F8 隐藏 · F9 重扫", card)
        self.btn_hotkey_hint.setObjectName("muted")
        self.btn_hotkey_hint.setFont(ui_font(12))
        self.btn_hotkey_hint.setVisible(False)
        for btn, action in ((self.btn_cm_pull, "pull_rules"), (self.btn_cm_archive, "archive"),
                            (self.btn_cm_report, "report"),
                            (self.btn_cm_report_pdf, "report_pdf")):
            btn.clicked.connect(lambda _=False, a=action: self.cm_action.emit(a))
        self._flash_timer = QTimer(self)
        self._flash_timer.setSingleShot(True)
        self._flash_timer.timeout.connect(self._unflash_feedback)
        self.btn_cm_feedback.clicked.connect(self._on_feedback_click)
        return footer

    def _on_quit_clicked(self) -> None:
        """二次确认：原地两态（QMessageBox 会抢 WPS 焦点，且 Tool 窗口上很突兀）。"""
        if getattr(self, "_quit_armed", False):
            self.quit_requested.emit()
            return
        self._quit_armed = True
        self.btn_quit.setText("确认退出？")
        self.btn_quit.setObjectName("danger_solid")
        self._restyle(self.btn_quit)
        self._quit_timer = QTimer(self)
        self._quit_timer.setSingleShot(True)
        self._quit_timer.timeout.connect(self._disarm_quit)
        self._quit_timer.start(3000)

    def _disarm_quit(self) -> None:
        self._quit_armed = False
        self.btn_quit.setText("退出组件")
        self.btn_quit.setObjectName("danger")
        self._restyle(self.btn_quit)

    @staticmethod
    def _restyle(widget) -> None:
        style = widget.style()
        style.unpolish(widget)
        style.polish(widget)
        widget.update()

    def _on_feedback_click(self) -> None:
        if self._flash_timer.isActive():
            return
        self._flash_saved = self.btn_cm_feedback.text()
        self.btn_cm_feedback.setText("回传中…")
        self._flash_timer.start(2500)
        self.cm_action.emit("feedback")

    def _unflash_feedback(self) -> None:
        self.btn_cm_feedback.setText(getattr(self, "_flash_saved", "回传决策"))

    def _action_keycap(self, kind: str, default: str) -> QLabel:
        cap = QLabel(default or ("F8" if kind == "hotkey" else "F9"))
        cap.setObjectName("keycap")
        cap.setFont(ui_font(11))
        cap.setAlignment(Qt.AlignCenter)
        cap.setFixedSize(44, 30)
        tip = ("隐藏 / 恢复本次标注" if kind == "hotkey" else "丢掉旧框，重新识别")
        cap.setToolTip(tip + "——点一下直接触发")
        cap.setCursor(Qt.PointingHandCursor)
        cap.mousePressEvent = lambda _e, k=kind: self.cm_action.emit(
            "hide_once" if k == "hotkey" else "rescan")
        return cap

    def _layout_drawer(self) -> None:
        d = self.settings_drawer
        d.setGeometry(max(12, self.width() - 12 - d.width()), 0, d.width(), self.height())

    def _toggle_settings_drawer(self) -> None:
        if self._drawer_anim is not None and self._drawer_anim.state() == QPropertyAnimation.Running:
            return
        d = self.settings_drawer
        self._layout_drawer()
        x0 = d.x()
        self._drawer_anim = QPropertyAnimation(d, b"pos")
        self._drawer_anim.setDuration(250)
        self._drawer_anim.setEasingCurve(QEasingCurve.InOutCubic)
        if d.isVisible():
            self._drawer_anim.setStartValue(QPoint(x0, 0))
            self._drawer_anim.setEndValue(QPoint(x0 + 320, 0))
            self._drawer_anim.finished.connect(lambda: d.setVisible(False))
        else:
            d.setVisible(True)
            self._drawer_anim.setStartValue(QPoint(x0 + 320, 0))
            self._drawer_anim.setEndValue(QPoint(x0, 0))
        self._drawer_anim.start()

    # ------------------------------------------------------------------ 外部接口
    def set_status(self, text: str) -> None:
        """状态有**可见落点**：并进标题条那一句话（以前写进一个不可见 label，等于没反馈）。"""
        self.status.setText(text)
        self.set_guard_state(text, getattr(self, "_guard_tone", "ok"))

    def set_guard_state(self, text: str, tone: str = "ok") -> None:
        self._guard_tone = tone
        clean = re.sub(r"^状态：", "", str(text or "")).strip()
        clean = re.sub(r"\s*·\s*$", "", clean)
        self.lb_guard.setText(clean or "守护中")
        set_tone(self.lb_guard, tone)
        self._guard_dot.set_color({
            "ok": TOKENS["navy_dot_on"], "warn": "#E0A33C", "off": TOKENS["danger"],
        }.get(tone, TOKENS["navy_text"]))

    def show_banner(self, text: str, seconds: float = 2.5) -> None:
        """body 顶部一条自动消失的 inline 提示（照项目 .offline-banner 的规格）。"""
        self.banner.setText(text)
        self.banner.setVisible(True)
        self._banner_timer.start(int(max(0.5, seconds) * 1000))

    def set_chip(self, text: str, tone: str = "") -> None:
        self.lb_chip.setText(text or "未连接")
        set_tone(self.lb_chip, tone)
        self._chip_dot.set_color({
            "": TOKENS["muted"], "off": TOKENS["warning"], "warn": TOKENS["warning"],
            "danger": TOKENS["danger"], "success": TOKENS["success"],
        }.get(tone, TOKENS["muted"]))
    def set_loading(self, busy: bool, text: str = "正在检查…") -> None:
        if busy:
            self.state_row.kind = "busy"
            self.state_row.lb.setText(text)
            self.state_row.btn.setVisible(False)
            self.state_row.skeleton.setVisible(True)
            self._tset_visible(self.state_row, True)
        else:
            self.state_row.stop()
            self._tset_visible(self.state_row, False)

    def set_error(self, text: str) -> None:
        self.state_row.kind = "error"
        self.state_row.lb.setText(text or "检查失败（可重试）")
        self.state_row.skeleton.setVisible(False)
        self.state_row.btn.setVisible(True)
        self._tset_visible(self.state_row, True)

    def set_contractmind_status(self, text: str, detail: str = "", state: str = "") -> None:
        self.set_loading(False)
        self.lb_cm_state.setText(text)
        self._tset_visible(self.login_wrap, state != "ok")   # 未连接才显示登录行
        tone = {"ok": "success", "warn": "warn", "off": "off"}.get(state, "off")
        set_tone(self.cm_badge, tone)
        self.cm_badge.setText(text or "—")
        if detail:
            self.lb_cm_detail.setText(detail)
            self._render_meta(detail)
            if self.meta_grid.count():
                self._tset_visible(self.lb_cm_detail, False)   # 明细已由 meta 行呈现，不重复
            else:
                self._tset_visible(self.lb_cm_detail, True)
        else:
            self._tset_visible(self.lb_cm_detail, False)
        snapshot = self._snapshot_from(detail) if detail else ""
        self.lb_cm_note.setText(self._note_html(text or "—"))   # 快照已进 meta 行，注解不再重复

    def set_agent_view(self, state_cn: str, brain_label: str, activity: str = "") -> None:
        """Agent 卡行：状态 + 共享大脑 + 最近活动（GUI 线程调用）。"""
        self.lb_agent_state.setText(f"Agent：{state_cn} · {brain_label}")
        if activity:
            self.lb_agent_activity.setText(f"最近：{activity[:44]}")

    @staticmethod
    def _note_html(text: str) -> str:
        """状态行降噪：数字（19条 / 42 条 / 8 条…）加粗提亮，其余保持灰底注解感。"""
        esc = (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        return re.sub(r"(\d[\d,.]*)(?=\s*(?:条|份|项|个|%|/\d))",
                      '<b style="color:#F2F5FA">\1</b>', esc)

    @staticmethod
    def _snapshot_from(detail: str) -> str:
        for part in (detail or "").replace("\n", "　").split("　"):
            if "规则" in part and ("条" in part):
                s = part.replace("规则：", "").split("·")[0].strip()
                return re.sub(r"[\s·\-]+$", "", s)
        head = (detail or "").split("\n")[0][:40]
        return re.sub(r"[\s·\-]+$", "", head)

    def _render_meta(self, detail: str) -> None:
        """明细拆成两列小栅格；均分单独一行；模型名做成常驻 mock 标签。"""
        grid = self.meta_grid
        while grid.count():
            item = grid.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        parts: list[str] = []
        for line in (detail or "").split("\n"):
            for seg in line.replace("　　", "　").split("　"):
                seg = seg.strip()
                if not seg or seg.startswith("理由/建议来源"):
                    continue
                parts.append(seg)
        score = None
        col = 0
        self._tset_visible(self.tag_mock, False)
        self._tset_visible(self.score_row, False)

        def add_meta(text: str) -> None:
            nonlocal col
            if col >= 2:                 # 半宽卡最多 2 行明细（一行放不下就换行，不挤）
                return
            lab = WrapLabel(text, max_text_width=160)
            lab.setObjectName("muted")
            lab.setFont(ui_font(12))
            tabular(lab)
            grid.addWidget(lab, col, 0)
            col += 1

        for seg in parts:
            nonlocal_score = re.search(r"均分\s*[：:]?\s*([0-9]+(?:\.[0-9]+)?)", seg)
            rest = seg
            if nonlocal_score:
                score = nonlocal_score.group(1)
                rest = re.sub(r"[·\s]*均分\s*[：:]?\s*[0-9]+(?:\.[0-9]+)?", "", seg).strip(" ·")
            # 长行（"服务端：合同 12（完成 9）· 风险 34 项"）按 · 拆短，整句不许换行会撑爆宽度
            if len(rest) <= 24:
                segs = [rest]
            else:
                segs = [x.strip(" ·") for x in rest.split("·") if x.strip(" ·")]
            for s in segs:
                if not s:
                    continue
                if "模型" in s or "keyword" in s.lower() or s.lower().startswith("qwen"):
                    self.tag_mock.setText(s)
                    self._tset_visible(self.tag_mock, True)
                    continue
                add_meta(s)
        if score:
            self.lb_score.setText(score)
            try:
                num = float(score)
                set_tone(self.lb_score,
                         "danger" if num < 40 else ("success" if num > 70 else "warn"))
            except Exception:
                set_tone(self.lb_score, "off")
            self._tset_visible(self.score_row, True)
            # 2026-11-11：镜像到顶部文档行（合同大脑卡藏起来后，得分在这里看）
            self.lb_score_top.setText(score)
            try:
                num = float(score)
                set_tone(self.lb_score_top,
                         "danger" if num < 40 else ("success" if num > 70 else "warn"))
            except Exception:
                set_tone(self.lb_score_top, "off")

    def set_archive_state(self, text: str, tone: str = "off") -> None:
        raw = str(text or "")
        empty = (tone == "off") and (not raw or "尚未检测到合同" in raw)
        body = re.sub(r"^归档：", "", raw).strip()
        self._tset_visible(self.lb_cm_archive, not empty)
        self._tset_visible(self.lb_cm_archive_empty, empty)
        if empty:
            self.lb_cm_archive.setText("")
            return
        self.lb_cm_archive.setText(body)
        set_tone(self.lb_cm_archive, {"ok": "success", "warn": "warn",
                                      "busy": "busy", "off": "off"}.get(tone, "off"))

    def set_contract_review(self, text: str, state: str = "") -> None:
        self.lb_cm_review.setText(text)
        self._tset_visible(self.lb_cm_review, bool(text))
        self._section_sync("risk", bool(text) or self.risk_box.isVisible())
        if not text:
            self.risk_badge.setVisible(False)
            return
        self.risk_badge.setVisible(True)
        head = text.replace("评审：", "").strip().split("　")[0].split(" ")[0]
        self.risk_badge.setText(head or "—")
        set_tone(self.risk_badge, {"ok": "success", "warn": "warn"}.get(state, "off"))

    def set_contract_risks(self, lines: list[str], header: str = "") -> None:
        rows = []
        for line in lines:
            raw = line.strip()
            if not raw or raw.startswith(("＋ 对方有", "－ 本地有", "…")):
                continue
            done = raw.startswith("✓")
            parts = raw.lstrip("✓＋ ").strip().split("　")
            level = parts[0].strip() if parts else ""
            name = parts[1].strip() if len(parts) > 1 else raw
            note = ""
            if "（" in name and name.endswith("）"):
                name, note = name[:-1].split("（", 1)
            rows.append({"done": done, "level": level, "name": name, "note": note})
        reconcile = [ln for ln in lines if ln.strip().startswith(("＋ 对方有", "－ 本地有", "…"))]
        self.set_risk_rows(rows, reconcile, header)

    def set_risk_rows(self, rows: list[dict], reconcile: list[str] | None = None,
                      header: str = "") -> None:
        self.risk_box.setUpdatesEnabled(False)
        try:
            while self.risk_rows_lay.count():
                item = self.risk_rows_lay.takeAt(0)
                w = item.widget()
                if w is not None:
                    w.setParent(None)
                    w.deleteLater()
            for i, row in enumerate(rows):
                if i:
                    line = divider(row_line=True)
                    line.setFixedHeight(1)
                    self.risk_rows_lay.addWidget(line)
                widget = RiskRow(i, bool(row.get("done")), str(row.get("level", "")),
                                 str(row.get("name", "")), str(row.get("note", "")))
                widget.clicked.connect(self.cm_risk_selected.emit)
                self.risk_rows_lay.addWidget(widget)
            for ln in (reconcile or []):
                lab = WrapLabel(ln, max_text_width=158)
                lab.setObjectName("riskNote")
                lab.setFont(ui_font(12))
                self.risk_rows_lay.addWidget(lab)
        finally:
            self.risk_box.setUpdatesEnabled(True)
        has = bool(rows) or bool(reconcile)
        self._tset_visible(self.risk_box, has and self.risks_open)
        self._section_sync("risk", has or self.lb_cm_review.isVisible())
        self.lb_risk_empty.setVisible(not has and not self.lb_cm_review.isVisible())
        mirror = []
        for row in rows:
            mark = "✓" if row.get("done") else "＋"
            note = f"（{row['note']}）" if row.get("note") else ""
            mirror.append(f"{mark} {row.get('level', '')}　{row.get('name', '')}{note}")
        mirror.extend(reconcile or [])
        self.lb_cm_risks.setText("\n".join(mirror))
        if header:
            self.lb_cm_review.setText(header)
            self._tset_visible(self.lb_cm_review, True)
        # 2026-11-11 修：重构时删掉了 `text` 变量，这里残留引用导致每次 CM 轮询抛 NameError
        self.lb_risk_empty.setVisible(not has and not bool(self.lb_cm_risks.text()))

    def set_library(self, state: str, lines: list[str], tone: str = "") -> None:
        rows = []
        for ln in lines:
            if ln.strip().startswith("…"):
                continue
            parts = [p for p in ln.replace("　", "|").split("|") if p.strip()]
            if len(parts) < 4:
                continue
            rows.append({"when": parts[0], "title": parts[1], "count": parts[2],
                         "status": parts[3], "sub": parts[4] if len(parts) > 4 else "",
                         "tone": "warn" if "待归档" in parts[3] else "off"})
        extra = [ln for ln in lines if ln.strip().startswith("…")]
        self.set_library_rows(state, rows, tone, more_text=(extra[0] if extra else ""))

    def set_library_rows(self, state: str, rows: list[dict], tone: str = "",
                         more_text: str = "") -> None:
        self.lb_lib_state.setText(state)
        self.lib_pill.setText(state or "0 份")
        self.lib_rows.setUpdatesEnabled(False)
        try:
            # 行数不变时复用行控件，只更新文本（轮询 400ms 下不再反复建/销）
            reuse = len(rows) == len(self._lib_cache)
            if reuse:
                for i, row in enumerate(rows):
                    widget = self._lib_cache[i]
                    widget["title"].set_row(str(row.get("title", "")), self._sub_of(row))
                    widget["count"].setText(str(row.get("count", "")))
                    widget["status"].setText(str(row.get("status", "")))
                    set_tone(widget["status"], str(row.get("tone", "off")))
            else:
                while self.lib_rows_lay.count():
                    item = self.lib_rows_lay.takeAt(0)
                    w = item.widget()
                    if w is not None:
                        w.setParent(None)
                        w.deleteLater()
                self._lib_cache = []
                for i, row in enumerate(rows):
                    if i:
                        line = divider(row_line=True)
                        self.lib_rows_lay.addWidget(line)
                    holder, cell, count, status = self._lib_row(row)
                    self.lib_rows_lay.addWidget(holder)
                    self._lib_cache.append({"title": cell, "count": count, "status": status})
        finally:
            self.lib_rows.setUpdatesEnabled(True)
        has = bool(rows)
        mirror = []
        for row in rows[:2]:
            t = str(row.get("title", "")).strip()
            if len(t) > 9:
                t = t[:8] + "…"
            mirror.append(f"{t} {row.get('count', '')} 条")
        if more_text:
            mirror.append(more_text)
        self.lb_cm_lib.setText("\n".join(mirror))
        # 2026-11-11：镜像行藏起来（下拉已展示，镜像只留数据不占空间）
        self._tset_visible(self.lb_cm_lib, has and self.lib_expanded_flag)
        self._tset_visible(self.lib_wrap, has and self.lib_expanded_flag)
        self.lb_lib_empty.setVisible(not has)
        self._section_sync("lib", has)
        # 2026-11-11：顶部文档名 = 本机合同库首条（真实文档名，如 示例合同-风险演示.docx）
        if rows:
            first_title = str(rows[0].get("title", "")).strip()
            if first_title:
                self.lb_doc_name.setText(first_title)
        # 本机合同库下拉（替代大表格，一行展示）
        new_items = []
        for row in rows:
            title = str(row.get("title", "")).strip()
            count = str(row.get("count", ""))
            new_items.append(f"{title} · {count} 条" if count else title)
        cur = [self.cb_lib.itemText(i) for i in range(self.cb_lib.count())]
        if new_items != cur:
            self.cb_lib.blockSignals(True)
            self.cb_lib.clear()
            for it in new_items:
                self.cb_lib.addItem(it, it)
            self.cb_lib.blockSignals(False)

    @staticmethod
    def _sub_of(row: dict) -> str:
        bits = [str(row.get("when", "")).strip()]
        if row.get("sub"):
            bits.append(str(row["sub"]))
        return " · ".join([b for b in bits if b])

    def _lib_row(self, row: dict) -> tuple[QWidget, FileCell, QLabel, QLabel]:
        holder = QWidget()
        grid = QGridLayout(holder)
        grid.setContentsMargins(8, 4, 8, 4)
        grid.setHorizontalSpacing(8)
        grid.setColumnMinimumWidth(1, 46)
        grid.setColumnMinimumWidth(2, 84)
        cell = FileCell(str(row.get("title", "")), self._sub_of(row))
        grid.addWidget(cell, 0, 0)
        count = pill(str(row.get("count", "")), cap=46)
        count.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        grid.addWidget(count, 0, 1)
        status = badge(str(row.get("status", "")), str(row.get("tone", "off")), cap=84)
        status.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        grid.addWidget(status, 0, 2)
        grid.setColumnStretch(0, 1)
        holder.setMinimumHeight(40)
        holder.setMaximumHeight(40)
        return holder, cell, count, status

    def set_hotkey_result(self, text: str, ok: bool = True) -> None:
        self.lb_hotkey.setText(text)
        set_tone(self.lb_hotkey, "success" if ok else "danger", prop="result")

    def set_rescan_result(self, text: str, ok: bool = True) -> None:
        self.lb_rescan.setText(text)
        set_tone(self.lb_rescan, "success" if ok else "danger", prop="result")

    def set_visible_switch(self, on: bool) -> None:
        self.sw_display.blockSignals(True)
        self.sw_display.setChecked(on)
        self.sw_display.blockSignals(False)

    def set_feedback_badge(self, count: int, tone: str = "warn") -> None:
        self.btn_cm_feedback.set_badge(str(count) if count else "", tone)

    # ------------------------------------------------------------------ 折叠（卡包制后保留为兼容空操作）
    def _toggle_more(self) -> None:
        self._more_open = True

    def _toggle_lib(self) -> None:
        self.lib_expanded_flag = not self.lib_expanded_flag
        want = self.lib_expanded_flag and bool(self.lb_cm_lib.text())
        self._tset_visible(self.lib_wrap, want)

    def _toggle_risks(self) -> None:
        self.risks_open = not self.risks_open
        want = self.risks_open and bool(self.lb_cm_risks.text())
        self._tset_visible(self.risk_box, want)

    def risks_expanded(self) -> bool:
        return bool(self.risk_section.isVisible() and self.risk_section.maximumHeight() > 0)

    def library_expanded(self) -> bool:
        return bool(self.lib_section.isVisible() and self.lib_section.maximumHeight() > 0)

    def _apply_collapse(self, widget: QWidget, visible: bool) -> None:
        """折叠：高度由弹簧驱动（§3/§4/§5 可打断、重目标从当前值+速度继续）；系统关动画直接跳。"""
        self._collapse_widget = widget
        target = widget.sizeHint().height() if visible else 0
        widget.setVisible(True)
        if not animations_enabled():
            self._collapse.x, self._collapse.v = float(target), 0.0
            widget.setMaximumHeight(target if visible else 0)
            if not visible:
                widget.setVisible(False)
            self.fit_height(self._cap)
            self.relayout_requested.emit()
            return
        self._collapse.retarget(float(target))

    def _collapse_step(self, x: float) -> None:
        w = self._collapse_widget
        if w is not None:
            w.setMaximumHeight(max(0, int(x)))
            self.fit_height(self._cap)

    def _collapse_done(self) -> None:
        w = self._collapse_widget
        if w is not None and self._collapse.target <= 0:
            w.setVisible(False)
        self.fit_height(self._cap)
        self.relayout_requested.emit()

    def _after_resize(self) -> None:
        self.adjustSize()
        self.relayout_requested.emit()

    def fit_height(self, max_total: int) -> int:
        """按内容算高度（头 + 真实页脚高 + 正文 sizeHint），夹到 max_total。"""
        self._cap = int(max_total)
        content = self.body_layout.sizeHint().height() + 4 + 16 + 24   # +2*GLASS_MARGIN：窗口含玻璃留影；旧算法少 24px→恒差 2px→滚动条常驻

        chrome = HEADER_H + max(0, self.footer.sizeHint().height()) + 2
        total = int(max(360, min(content + chrome, int(max_total))))
        # 正文 maxH = 内容理想高：内容 ≤ 视口 → 零滚动；内容 > 视口 → 滚动条恰好多出的量
        if getattr(self, "body", None) is not None:
            self.body.setMaximumHeight(max(0, self.body_layout.sizeHint().height()))
        self.setMinimumHeight(total)
        self.setMaximumHeight(total)
        self.resize(self.width(), total)
        return total

    # ------------------------------------------------------------------ 合同档案
    def _on_contract_changed(self, _index: int) -> None:
        self.cm_contract_selected.emit(self.selected_contract_id())

    def selected_contract_id(self) -> int:
        try:
            return int(self.cb_cm_contract.currentData() or 0)
        except Exception:
            return 0

    def set_contract_list(self, items: list[dict]) -> None:
        keep = self.selected_contract_id()
        labels = [self._contract_label(it) for it in items]
        if labels == [self.cb_cm_contract.itemText(i) for i in range(self.cb_cm_contract.count())] \
                and [it.get("id") for it in items] == [self.cb_cm_contract.itemData(i)
                                                       for i in range(self.cb_cm_contract.count())]:
            return
        self.cb_cm_contract.blockSignals(True)
        self.cb_cm_contract.clear()
        for it, label in zip(items, labels):
            self.cb_cm_contract.addItem(label, int(it.get("id") or 0))
        if keep:
            idx = self.cb_cm_contract.findData(keep)
            if idx >= 0:
                self.cb_cm_contract.setCurrentIndex(idx)
        self.cb_cm_contract.blockSignals(False)
        # 2026-11-11：存合同名（顶部文档行用）
        self._contract_names = {int(it.get("id") or 0): str(it.get("name") or "") for it in items}
        self._update_doc_name()
        if not items:
            self._tset_visible(self.lb_cm_review, False)
            return
        now = self.selected_contract_id()
        if now and now != keep:
            self.cm_contract_selected.emit(now)

    @staticmethod
    def _contract_label(item: dict) -> str:
        name = str(item.get("name") or "").strip() or f"合同 {item.get('id')}"
        if len(name) > 16:
            name = name[:16] + "…"
        status = {"PENDING": "待处理", "PARSING": "解析中", "PARSED": "已解析",
                  "ANALYZING": "评审中", "COMPLETED": "已完成", "FAILED": "失败",
                  "REVIEWING": "评审中", "UPLOADED": "已上传"}.get(
            str(item.get("status") or ""), str(item.get("status") or ""))
        risks = item.get("risk_count")
        tail = f" · 风险 {risks}" if risks not in (None, "") else ""
        return f"{name} · {status}{tail}" if status else f"{name}{tail}"

    def select_contract(self, contract_id: int) -> bool:
        idx = self.cb_cm_contract.findData(int(contract_id or 0))
        if idx < 0:
            return False
        if idx != self.cb_cm_contract.currentIndex():
            self.cb_cm_contract.setCurrentIndex(idx)
        self._update_doc_name()
        return True

    def _update_doc_name(self) -> None:
        """顶部文档行：显示当前选中合同的名称（合同大脑卡藏起来后，文档名在这里看）。"""
        cid = self.selected_contract_id()
        names = getattr(self, "_contract_names", {})
        name = names.get(cid, "") if names else ""
        self.lb_doc_name.setText(name or "—")

    def contractmind_credentials(self) -> tuple[str, str]:
        return self.ed_cm_user.text().strip(), self.ed_cm_pwd.text()

    # ------------------------------------------------------------------ 设置值
    def _emit(self) -> None:
        self.lb_alpha.setText(str(self.sl_alpha.value()))
        self.lb_pad_x.setText(f"横向 {max(6, self.sl_pad.value() - 2)} px")
        for pillw, sl, label, unit in ((self.lb_width, self.sl_width, "框线宽度", ""),
                                       (self.lb_grace, self.sl_grace, "悬停宽限", "ms"),
                                       (self.lb_pad, self.sl_pad, "悬停外扩", "px"),
                                       (self.lb_poll, self.sl_poll, "轮询间隔", "ms")):
            pillw.setText(self._fmt_slider(label, sl.value(), unit))
        self.settings_changed.emit(self.values())

    def values(self) -> dict:
        return {
            "annotations_visible": self.sw_display.isChecked(),
            "hover_cards": self.sw_hover.isChecked(),
            "border_alpha": self.sl_alpha.value(),
            "border_width": self.sl_width.value() / 2,
            "hover_grace_ms": self.sl_grace.value(),
            "hover_pad_y": self.sl_pad.value(),
            "hover_pad_x": max(6, self.sl_pad.value() - 2),
            "include_images": self.sw_images.isChecked(),
            "poll_interval_ms": self.sl_poll.value(),
            # 只返回**已注册**的键，避免把没点"应用"的值写进设置
            "hotkey": self._registered_hotkey,
            "rescan_hotkey": self._registered_rescan,
            "auto_archive": self.sw_cm_archive.isChecked(),
            "agent_tier": self.sl_agent_tier.value(),
            "agent_auto_archive": self.sw_agent_archive.isChecked(),
            "agent_auto_threshold": self.sl_agent_auto.value() / 100.0,
            "agent_ask_threshold": self.sl_agent_ask.value() / 100.0,
            "panel_widgets": dict(getattr(self, "_exp_config", {}) or {}),
        }

    # ------------------------------------------------------------------ 键盘
    def _setup_tab_order(self) -> None:
        chain = [w for w in (self.sw_display, self.sw_hover, self.sl_alpha, self.btn_more,
                 self.sl_width, self.sl_grace, self.sl_pad, self.sl_poll, self.sw_images,
                 self.btn_hide_once, self.cb_hotkey, self.btn_apply_hotkey,
                 self.cb_rescan, self.btn_apply_rescan,
                 self.ed_cm_user, self.ed_cm_pwd, self.btn_cm_login, self.sw_cm_archive,
                 self.cb_cm_contract, self.btn_cm_lib, self.btn_cm_risks,
                 self.btn_cm_report_pdf, self.btn_cm_pull, self.btn_cm_archive,
                 self.btn_cm_feedback, self.btn_cm_report, self.btn_quit) if w is not None]
        for a, b in zip(chain, chain[1:]):
            try:
                QWidget.setTabOrder(a, b)
            except Exception:
                pass

    def keyPressEvent(self, event) -> None:        # noqa: N802
        if event.key() == Qt.Key_Escape:
            self.close_requested.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class WrapLabel(QLabel):
    """会换行的说明文字，且**不把布局顶宽**（中文没空格，Qt 会把整句当一个词算最小宽）。"""

    def __init__(self, text: str = "", max_text_width: int = 316, parent=None):
        super().__init__(text, parent)
        self.setWordWrap(True)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Minimum)
        self.max_text_width = int(max_text_width)

    def minimumSizeHint(self) -> QSize:        # noqa: N802
        return QSize(0, super().minimumSizeHint().height())

    def sizeHint(self) -> QSize:               # noqa: N802
        base = super().sizeHint()
        w = min(base.width(), self.max_text_width)
        h = self.heightForWidth(w) if w > 0 else base.height()
        return QSize(w, max(h, base.height()))


class ElidedLabel(QLabel):
    """单行过长就省略号截断；`sizeHint` 不超过 cap，`minimumSizeHint` 可缩（shrink=True）。

    `pad_x` = QSS 里那个胶囊的左右内边距（含 1px 边框）。Qt 的 sizeHint **不把它算进去**，
    于是 "v1.2" 只分到 24px → 真机上只剩个 "v"（预览图抓到的）。这里显式加回来。
    """

    def __init__(self, text: str = "", cap: int = 120, shrink: bool = False,
                 pad_x: int = 0, parent=None):
        super().__init__(text, parent)
        self.full_text = text
        self.cap = int(cap)
        self.shrink = bool(shrink)
        self.pad_x = int(pad_x)

    def setText(self, text: str) -> None:      # noqa: N802
        self.full_text = str(text)
        super().setText(self.full_text)
        self._apply()

    def set_full_text(self, text: str) -> None:
        self.setText(text)

    def sizeHint(self) -> QSize:               # noqa: N802
        fm = self.fontMetrics()
        w = min(fm.horizontalAdvance(self.full_text) + 2, self.cap) + self.pad_x * 2
        return QSize(max(24 + self.pad_x * 2, w), super().sizeHint().height())

    def minimumSizeHint(self) -> QSize:        # noqa: N802
        if not self.shrink:
            return self.sizeHint()
        return QSize(24 + self.pad_x * 2, super().minimumSizeHint().height())

    def resizeEvent(self, event) -> None:      # noqa: N802
        super().resizeEvent(event)
        self._apply()

    def _apply(self) -> None:
        w = self.width() - self.pad_x * 2      # 可用宽要扣掉左右内边距
        if w <= 0:
            return
        fm = self.fontMetrics()
        shown = self.full_text if fm.horizontalAdvance(self.full_text) <= w \
            else fm.elidedText(self.full_text, Qt.ElideRight, w)
        if shown != self.text():
            super().setText(shown)
        self.setToolTip(self.full_text if shown != self.full_text else "")


class _VisibleOnlyGrid(QGridLayout):
    """sizeHint 只算「可见 or 已显式收折(maxHeight<默认)」的控件——按行取最高，
    隐藏的行高=0（卡片随数据出现/消失，网格行自然塌陷）。"""

    def sizeHint(self) -> QSize:
        s = super().sizeHint()
        # 此 PySide6 的 itemAt 返回裸 QWidgetItem（无 row()）——按已知装配序直接算行高：
        # 前两个控件 = 第 0 行（设置卡 | 状态卡），后两个 = 第 1 行（库 | 风险）
        def hh(w) -> int:
            if w is None:
                return 0
            mx = w.maximumHeight()
            if w.isHidden() and mx >= 16777215:
                return 0
            return min(w.sizeHint().height(), mx) if mx < 16777215 else w.sizeHint().height()
        ws = getattr(self, "slot_widgets", None)
        h = self.contentsMargins().top() + self.contentsMargins().bottom()
        if ws is not None and len(ws) == 2:
            # 2026-11-11 新布局：库 + 风险 全宽上下堆叠
            h += hh(ws[0]) + (6 + hh(ws[1]) if hh(ws[1]) else 0)
        elif ws is not None and len(ws) == 3:
            left = hh(ws[0])
            right = hh(ws[1]) + (6 + hh(ws[2]) if hh(ws[2]) else 0)
            h += max(left, right)
        else:
            h += s.height()
        return QSize(s.width(), h)


class _VisibleOnlyLayout(QVBoxLayout):
    """sizeHint 只算「可见 or 已显式收折(maxHeight<默认)」的子项。

    隐藏的镜像标签/空状态/加载态不再虚增面板高度——面板只长到内容需要的程度
    （苹果灵动岛弹层的克制）；可见内容超出可视区才滚动。
    """

    def sizeHint(self) -> QSize:
        s = super().sizeHint()
        for i in range(self.count()):
            w = self.itemAt(i).widget()
            if w is not None and w.isHidden() and w.maximumHeight() >= 16777215:
                h = self.contentsMargins().top() + self.contentsMargins().bottom()
                n = 0
                for j in range(self.count()):
                    it = self.itemAt(j)
                    ww = it.widget()
                    if ww is not None:
                        mx = ww.maximumHeight()
                        if ww.isHidden() and mx >= 16777215:
                            continue
                        h += min(ww.sizeHint().height(), mx) if mx < 16777215 else ww.sizeHint().height()
                        n += 1
                    elif it.layout() is not None:
                        h += it.layout().sizeHint().height()
                        n += 1
                sp = self.spacing()
                if sp > 0 and n > 1:
                    h += sp * (n - 1)
                return QSize(s.width(), max(h, self.minimumSize().height()))
        return s


class _WheelPassScroll(QScrollArea):
    """内层滚动区：到顶/到底时把滚轮事件交还外层，避免"卡住不滚"。"""

    def wheelEvent(self, event) -> None:      # noqa: N802
        bar = self.verticalScrollBar()
        delta = event.angleDelta().y()
        at_top = bar.value() <= bar.minimum()
        at_bottom = bar.value() >= bar.maximum()
        if (delta > 0 and at_top) or (delta < 0 and at_bottom):
            event.ignore()
            return
        super().wheelEvent(event)


class _InputHolder(QWidget):
    """输入框外壳：下拉框显示"待应用值"，右侧 kbd 显示"已注册值"，两者不同时给"未应用"标签。"""

    changed = Signal()

    def __init__(self, pending: str, registered: str, parent=None):
        super().__init__(parent)
        self._registered = registered or pending
        self.combo = TokenComboBox(self)
        self.combo.addItems(PRESET_HOTKEYS)
        for extra in (pending, registered):
            if extra and extra not in PRESET_HOTKEYS:
                self.combo.addItem(extra)
        self.combo.setCurrentText(pending or registered)
        self.combo.setAccessibleName("快捷键")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.combo)
        self.kbd = kbd(self._registered)
        self.kbd.setParent(self)
        self.kbd.setFixedHeight(22)
        self.kbd.adjustSize()
        self.tag = tag("未应用", tone="warn")
        self.tag.setParent(self)
        self.tag.adjustSize()
        self.tag.setVisible(False)
        self.setFixedHeight(H_CTL)
        self.combo.currentTextChanged.connect(lambda _t: (self._refresh(), self.changed.emit()))

    def pending(self) -> str:
        return self.combo.currentText()

    def registered(self) -> str:
        return self._registered

    def set_registered(self, value: str) -> None:
        self._registered = value or self._registered
        self.kbd.setText(self._registered)
        self.kbd.adjustSize()
        self.kbd.setFixedHeight(22)
        self._refresh()

    def mark_applied(self) -> None:
        self._registered = self.pending()
        self.kbd.setText(self._registered)
        self.kbd.adjustSize()
        self.kbd.setFixedHeight(22)
        self._refresh()

    def _refresh(self) -> None:
        changed = self.pending() != self._registered
        self.tag.setVisible(changed)
        self._place()

    def _place(self) -> None:
        x_kbd = max(26, self.width() - self.kbd.width() - (self.tag.width() + 12 if self.tag.isVisible() else 30))
        self.kbd.move(x_kbd, (self.height() - self.kbd.height()) // 2)
        self.tag.move(max(26, self.width() - self.tag.width() - 26),
                      (self.height() - self.tag.height()) // 2)

    def resizeEvent(self, event) -> None:      # noqa: N802
        super().resizeEvent(event)
        self._place()


class _Dot(QWidget):
    """6px 状态圆点。"""

    def __init__(self, color: str = TOKENS["navy_dot_on"], parent=None):
        super().__init__(parent)
        self._color = color
        self.setFixedSize(6, 6)

    def set_color(self, color: str) -> None:
        self._color = color
        self.update()

    def paintEvent(self, event) -> None:      # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(self._color))
        painter.drawEllipse(QRectF(0, 0, 6, 6))
        painter.end()
