"""悬浮球设置弹窗 —— 按 ContractMind 前端规范重做的一屏。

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

import re

from PySide6.QtCore import (
    QLineF,
    Property,
    QEasingCurve,
    QPropertyAnimation,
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
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QStyle,
    QStyleOptionButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

# --------------------------------------------------------------------------- 设计变量层
TOKENS: dict[str, str] = {
    # 规范原文（ContractMind docs/DESIGN_SYSTEM.md）
    "primary": "#2457D6",
    "primary_hover": "#1E40AF",
    "ink": "#16253B",
    "muted": "#53647A",
    "line": "#E1E7EF",
    "bg": "#F5F7FA",
    "panel": "#FFFFFF",
    "navy": "#122238",
    "navy_active": "#24466D",
    "danger": "#B42332",
    "warning": "#946200",
    "success": "#23715A",
    "focus": "#7597F0",
    "radius_ctl": "6px",
    "radius_panel": "8px",
    "radius_tag": "4px",
    # 弹窗里用到的派生值（都由上面那组推出来，不另立一套色）
    "field_line": "#DBE2EB",
    "pill_bg": "#F0F3F8",
    "pill_ink": "#53647A",
    "chip_line": "#526985",
    "chip_ink": "#A7C2E3",
    "navy_text": "#9EB1C9",
    "navy_dot_on": "#329372",
    # 深蓝标题条上的 hover（= 项目 .nav-link:hover / .nav-link.active::before）
    "navy_hover_bg": "#1B324E",
    "navy_hover_ink": "#76A5FF",
    "eyebrow": "#526780",
    "hover_bg": "#EDF2F9",
    "pressed_bg": "#E1E7EF",
    "disabled_ink": "#A8B4C4",
    "success_bg": "#EDF7F2",
    "warn_bg": "#FFF5DB",
    "danger_bg": "#FCECEF",
    "banner_ink": "#7D5B0E",
    "note_bg": "#F3F7FF",
    "note_line": "#DBE6F7",
    "note_ink": "#41618D",
    "card_bg": "#F8FAFC",
    "row_line": "#EDF0F5",
    "row_hover": "#F3F6FC",
    "skeleton": "#EDF0F5",
    "tag_line": "#D4DEEE",
    "tag_bg": "#F7F9FD",
    "tag_ink": "#466186",
    "file_bg": "#F3F7FD",
    "file_line": "#D9E3F3",
    "file_ink": "#3D68B2",
    "track_off": "#C3CCD8",
    "font": '"Inter", "Segoe UI", "Microsoft YaHei", "PingFang SC", sans-serif',
}

PANEL_WIDTH = 400
# 高度口径统一（写进 docs/03）：默认 580，展开合同库/风险清单时放宽到 760，都不超过屏高-32
PANEL_MAX_HEIGHT = 700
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
/* ContractSentinel 设置弹窗 —— 全部取值来自 TOKENS（对齐 ContractMind 设计规范） */
/* 顶层窗口不透明，所以圆角归 0（非透明顶层窗口不裁圆角，留着会露四个角的底色） */
QWidget#panel {{ background: {t['panel']}; border: 1px solid {t['line']}; border-radius: 0; }}
QFrame#header {{ background: {t['navy']};
                 border-bottom: 1px solid rgba(255,255,255,0.08); }}
QWidget#body {{ background: {t['panel']}; }}
QWidget#card {{ background: {t['card_bg']}; border: none; border-radius: {t['radius_panel']}; }}
QFrame#footer {{ background: {t['panel']}; border-top: 1px solid {t['line']}; }}

QLabel {{ color: {t['ink']}; font-family: {t['font']}; font-size: 14px; }}
QLabel#title {{ color: #FFFFFF; font-size: 16px; font-weight: 600; }}
QLabel#navyText {{ color: {t['navy_text']}; font-size: 12px; }}
QLabel#navyText[tone="warn"] {{ color: #F2B01E; }}
QLabel#navyText[tone="off"] {{ color: #F2B01E; }}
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
QLabel#tag {{ color: {t['tag_ink']}; font-size: 12px; background: {t['tag_bg']};
              border: 1px solid {t['tag_line']}; border-radius: {t['radius_tag']};
              padding: 0 6px; }}
QLabel#tag[tone="warn"] {{ color: {t['warning']}; background: {t['warn_bg']};
                           border-color: #F0DFA8; }}
QLabel#note {{ color: {t['note_ink']}; font-size: 13px; background: {t['note_bg']};
               border: 1px solid {t['note_line']}; border-radius: {t['radius_tag']};
               padding: 8px 12px; }}
QLabel#note[tone="success"] {{ color: {t['success']}; background: {t['success_bg']};
                               border-color: #CFE9DE; }}
QLabel#note[tone="warn"] {{ color: {t['warning']}; background: {t['warn_bg']};
                            border-color: #F0DFA8; }}
QLabel#note[tone="busy"] {{ color: {t['primary']}; }}
QLabel#empty {{ color: {t['muted']}; font-size: 12px; padding: 26px 12px; }}
QLabel#banner {{ color: {t['banner_ink']}; font-size: 12px; background: {t['warn_bg']};
                 border-radius: {t['radius_tag']}; padding: 8px 12px; }}
QLabel#score {{ font-size: 18px; font-weight: 600; color: {t['ink']}; }}
QLabel#score[tone="danger"] {{ color: {t['danger']}; }}
QLabel#score[tone="warn"] {{ color: {t['warning']}; }}
QLabel#score[tone="success"] {{ color: {t['success']}; }}
QLabel#kbd {{ color: {t['muted']}; font-size: 12px; background: {t['panel']};
              border: 1px solid #DCE3EC; border-radius: 3px; padding: 0 5px; }}
QLabel#riskName {{ color: {t['ink']}; font-size: 13px; }}
QLabel#riskNote {{ color: {t['muted']}; font-size: 12px; }}
QLabel#rowTitle {{ color: {t['ink']}; font-size: 14px; font-weight: 500; }}
QLabel#cellSub {{ color: {t['muted']}; font-size: 12px; }}
QLabel#skeleton {{ background: {t['skeleton']}; border-radius: 4px; }}
QWidget#tableHead {{ background: {t['card_bg']}; }}

QCheckBox {{ color: {t['ink']}; font-family: {t['font']}; font-size: 14px;
             spacing: 10px; padding: 8px 0; }}
QCheckBox:disabled {{ color: {t['disabled_ink']}; }}

QPushButton {{ background: {t['panel']}; color: {t['ink']}; border: 1px solid {t['field_line']};
               border-radius: {t['radius_ctl']}; padding: 0 14px; min-height: {H_CTL - 2}px;
               max-height: {H_CTL - 2}px;
               font-family: {t['font']}; font-size: 14px; font-weight: 500; }}
QPushButton:hover {{ border-color: {t['primary']}; color: {t['primary']}; }}
QPushButton:pressed {{ background: {t['pressed_bg']}; }}
QPushButton:focus {{ border-color: {t['focus']}; }}
QPushButton:disabled {{ color: {t['disabled_ink']}; border-color: {t['field_line']}; }}
QPushButton#primary {{ background: {t['primary']}; color: #FFFFFF;
                       border: 1px solid {t['primary']}; font-weight: 500; }}
QPushButton#primary:hover {{ background: {t['primary_hover']}; border-color: {t['primary_hover']};
                             color: #FFFFFF; }}
QPushButton#primary:focus {{ border-color: {t['focus']}; }}
QPushButton#danger {{ color: {t['danger']}; border-color: #F0D3D7; }}
QPushButton#danger:hover {{ border-color: {t['danger']}; background: #FFF7F8; color: {t['danger']}; }}
QPushButton#danger:focus {{ border-color: {t['focus']}; }}
QPushButton#icon {{ background: transparent; border: none; padding: 0; }}
QPushButton#flat {{ background: transparent; border: none; padding: 0 4px;
                    color: {t['eyebrow']}; font-size: 12px; font-weight: 700; }}
QPushButton#flat:hover {{ color: {t['primary']}; }}
QPushButton#primary_big {{ background: {t['primary']}; color: #FFFFFF;
                           border: 1px solid {t['primary']}; min-height: {H_PRIMARY - 2}px;
                           max-height: {H_PRIMARY - 2}px; font-size: 14px; font-weight: 600; }}
QPushButton#primary_big:hover {{ background: {t['primary_hover']}; border-color: {t['primary_hover']}; }}
QPushButton#primary_big:focus {{ border-color: {t['focus']}; }}
QPushButton#compact {{ min-height: {H_COMPACT - 2}px; max-height: {H_COMPACT - 2}px; padding: 0 10px;
                       font-size: 12px; }}
QPushButton#compact:focus {{ border-color: {t['focus']}; }}

QLineEdit, QComboBox {{ background: {t['panel']}; color: {t['ink']};
                        border: 1px solid {t['field_line']}; border-radius: {t['radius_ctl']};
                        padding: 0 10px; min-height: {H_CTL - 2}px; max-height: {H_CTL - 2}px;
                        font-family: {t['font']}; font-size: 14px; }}
QLineEdit:hover, QComboBox:hover {{ border-color: #C3CCD8; }}
QLineEdit:focus, QComboBox:focus {{ border-color: {t['focus']}; }}
QLineEdit:disabled, QComboBox:disabled {{ color: {t['disabled_ink']}; }}
QComboBox::drop-down {{ border: none; width: 22px; }}
QComboBox QAbstractItemView {{ border: 1px solid {t['line']}; border-radius: {t['radius_ctl']};
                               background: {t['panel']}; selection-background-color: {t['hover_bg']};
                               selection-color: {t['ink']}; outline: none; padding: 4px; }}

QSlider::groove:horizontal {{ height: 6px; background: {t['line']}; border-radius: 3px; }}
QSlider::sub-page:horizontal {{ background: {t['primary']}; border-radius: 3px; }}
QSlider::handle:horizontal {{ width: 16px; height: 16px; margin: -5px 0; border-radius: 8px;
                              background: {t['panel']}; border: 1px solid #C9D6EA; }}
QSlider::handle:horizontal:hover {{ border-color: {t['primary']}; }}
QSlider:focus {{ border: none; }}

QFrame#sep {{ background: {t['line']}; max-height: 1px; border: none; }}
QFrame#rowline {{ background: {t['row_line']}; max-height: 1px; border: none; }}
QScrollArea {{ border: none; background: transparent; }}
QTabWidget::pane {{ border: 0; background: {t['panel']}; }}
QTabBar::tab {{ background: {t['bg']}; color: {t['muted']}; padding: 11px 23px;
                border-bottom: 2px solid {t['line']}; }}
QTabBar::tab:selected {{ background: {t['panel']}; color: {t['primary']};
                         border-bottom: 2px solid {t['primary']}; }}
QTabBar::tab:hover {{ color: {t['primary']}; }}
QTabBar::tab:focus {{ border: 2px solid {t['focus']}; }}
QScrollBar:vertical {{ background: transparent; width: 8px; margin: 2px 0; }}
QScrollBar::handle:vertical {{ background: #D8DFE9; border-radius: 4px; min-height: 24px; }}
QScrollBar::handle:vertical:hover {{ background: #C3CCD8; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; }}
QToolTip {{ background: {t['navy']}; color: #FFFFFF; border: none; padding: 5px 8px;
            border-radius: {t['radius_tag']}; font-family: {t['font']}; font-size: 12px; }}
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
        self._fit()
        self.setAccessibleName(text)

    def set_open(self, value: bool) -> None:
        self._open = bool(value)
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
        paint_icon(painter, "chevron_up" if self._open else "chevron_down",
                   QRectF(8 + tw + 4, (self.height() - 16) / 2, 16, 16), ink)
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
    lay.setContentsMargins(0, top, 0, 10)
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
    cm_endpoint_changed = Signal(str)
    cm_action = Signal(str)
    cm_contract_selected = Signal(int)
    cm_risk_selected = Signal(int)      # 点某条风险（对齐设计系统"风险点击联动页面"）
    close_requested = Signal()          # Esc 关闭（由 ControlCenter 走正常关闭路径）
    relayout_requested = Signal()

    MAX_ARCHIVE_LINES = 30

    def __init__(self, state: dict, hotkey_text: str, rescan_hotkey_text: str = "",
                 parent=None):
        super().__init__(parent)
        self.setObjectName("panel")
        self.setWindowTitle("ContractSentinel 控制面板")
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, False)
        self.setStyleSheet(PANEL_QSS)
        self.setFixedWidth(PANEL_WIDTH)
        self.setFocusPolicy(Qt.StrongFocus)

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
        outer.setContentsMargins(1, 1, 1, 1)
        outer.setSpacing(0)
        outer.addWidget(self._build_header())

        self.tabs = QTabWidget()
        outer.addWidget(self.tabs, 1)

        def tab_body(title):
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            scroll.setFrameShape(QFrame.NoFrame)
            body = QWidget()
            body.setObjectName("body")
            scroll.setWidget(body)
            lay = QVBoxLayout(body)
            lay.setContentsMargins(16, 4, 16, 16)
            lay.setSpacing(0)
            self.tabs.addTab(scroll, title)
            return scroll, lay

        self.scroll, layout = tab_body("连接")
        self.body_layout = layout
        self.review_scroll, review_layout = tab_body("当前合同")
        self.settings_scroll, settings_layout = tab_body("标注设置")

        self.banner = WrapLabel("", max_text_width=316)
        self.banner.setObjectName("banner")
        self.banner.setFont(ui_font(12))
        self.banner.setVisible(False)
        layout.addWidget(self.banner)
        self._banner_timer = QTimer(self)
        self._banner_timer.setSingleShot(True)
        self._banner_timer.timeout.connect(lambda: self.banner.setVisible(False))

        self._build_contractmind(layout, state, review_layout)
        layout.addStretch(1)
        self._build_library(review_layout)
        self._build_risks(review_layout)
        self._build_actions(review_layout)
        review_layout.addStretch(1)
        self._build_display(settings_layout, state)
        self._build_hotkeys(settings_layout)
        self._build_more(settings_layout, state)
        settings_layout.addStretch(1)

        self.footer = self._build_footer()
        outer.addWidget(self.footer)
        self._setup_tab_order()
        self.setMinimumHeight(360)
        self.setMaximumHeight(PANEL_MAX_HEIGHT)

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
        self.lb_chip = ElidedLabel("v1.2", cap=140, pad_x=7)
        self.lb_chip.setObjectName("tag")
        self.lb_chip.setFont(ui_font(12))
        tabular(self.lb_chip)
        row.addWidget(self.lb_chip)
        col.addLayout(row)
        outer_lay.addLayout(col, 1)

        self.btn_hide_once = IconButton("eye_off", "立即隐藏本次全部标注", size=32, on_navy=True)
        self.btn_hide_once.clicked.connect(self.hide_once_requested.emit)
        outer_lay.addWidget(self.btn_hide_once, 0, Qt.AlignVCenter)

        # 数据镜像：qa/复制用（不进布局）
        self.status = QLabel("状态：启动中…")
        self.status.setVisible(False)
        return header

    # ------------------------------------------------------------------ 显示
    def _build_display(self, layout: QVBoxLayout, state: dict) -> None:
        layout.addWidget(eyebrow_row("显示", top=12))
        self.sw_display = TokenCheckBox("在页面上显示标注")
        self.sw_display.setChecked(bool(state.get("annotations_visible", True)))
        self.sw_display.toggled.connect(self._emit)
        layout.addWidget(self.sw_display)

        self.sw_hover = TokenCheckBox("允许显示风险详情卡（右键打开）")
        self.sw_hover.setChecked(bool(state.get("hover_cards", True)))
        self.sw_hover.toggled.connect(self._emit)
        layout.addWidget(self.sw_hover)

        self.sw_images = TokenCheckBox("同时监控图片查看器")
        self.sw_images.setChecked(bool(state.get("include_images", False)))
        self.sw_images.toggled.connect(self._emit)
        layout.addWidget(self.sw_images)
        help_text = WrapLabel("右键风险框查看证据、原因和建议；F9 可重新识别当前页面。", max_text_width=350)
        help_text.setObjectName("muted")
        layout.addWidget(help_text)

        self.grid_display = self._slider_grid()
        self.sl_alpha = self._add_slider(self.grid_display, 0, "框线浓淡", 40, 255,
                                        int(state.get("border_alpha", 110)))
        self.lb_alpha = self.grid_display.layout().itemAtPosition(0, 2).widget()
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
        return f"{value}{(' ' + unit) if unit else ''}"

    def _on_slider(self, slider: QSlider, pillw, label: str, value: int, unit: str) -> None:
        pillw.setText(self._fmt_slider(label, value, unit))
        if slider is self.sl_width:
            self.lb_width = pillw
        self._commit_timer.start()            # 停手 150ms 再落盘（拖动时不写设置）

    # ------------------------------------------------------------------ 快捷键
    def _build_hotkeys(self, layout: QVBoxLayout) -> None:
        layout.addWidget(divider())
        layout.addWidget(eyebrow_row("快捷键", pill("可改", tabular_digits=False)))

        self.cb_hotkey, self.lb_hotkey, self.btn_apply_hotkey, self._holder_hotkey = self._hotkey_row(
            layout, "临时隐藏", self._registered_hotkey, "按一下隐藏 / 恢复本次标注")
        self.cb_rescan, self.lb_rescan, self.btn_apply_rescan, self._holder_rescan = self._hotkey_row(
            layout, "重新框选", self._registered_rescan, "按一下丢掉旧框，立刻重新识别并框选一遍")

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
        self._on_hotkey_edited()

    # ------------------------------------------------------------------ 更多设置
    def _build_more(self, layout: QVBoxLayout, state: dict) -> None:
        head = QWidget()
        head_lay = QHBoxLayout(head)
        head_lay.setContentsMargins(0, 12, 0, 0)
        head_lay.setSpacing(8)
        self.btn_more = ChevronToggle("更多设置")
        self.btn_more.clicked.connect(self._toggle_more)
        head_lay.addWidget(self.btn_more)
        head_lay.addStretch(1)
        layout.addWidget(head)

        self.more = QWidget()
        self.more.setObjectName("card")
        outer = QVBoxLayout(self.more)
        outer.setContentsMargins(0, 0, 0, 0)
        grid_holder = self._slider_grid()
        grid_holder.layout().setContentsMargins(12, 12, 12, 12)
        outer.addWidget(grid_holder)

        self.sl_width = self._add_slider(grid_holder, 0, "框线宽度", 1, 4,
                                         int(round(float(state.get("border_width", 1.0)) * 2)),
                                         unit="")
        self.lb_width = grid_holder.layout().itemAtPosition(0, 2).widget()
        self.sl_grace = self._add_slider(grid_holder, 1, "悬停宽限", 0, 1500,
                                         int(state.get("hover_grace_ms", 550)), step=50, unit="ms")
        self.lb_grace = grid_holder.layout().itemAtPosition(1, 2).widget()
        self.sl_pad = self._add_slider(grid_holder, 2, "悬停外扩", 0, 40,
                                       int(state.get("hover_pad_y", 14)), unit="px")
        self.lb_pad = grid_holder.layout().itemAtPosition(2, 2).widget()
        self.sl_poll = self._add_slider(grid_holder, 3, "轮询间隔", 150, 1500,
                                        int(state.get("poll_interval_ms", 400)), step=50, unit="ms")
        self.lb_poll = grid_holder.layout().itemAtPosition(3, 2).widget()

        # 横向外扩是派生值：只读展示（不再静默派生）
        pad_row = QHBoxLayout()
        pad_row.setContentsMargins(12, 6, 12, 0)
        pad_row.setSpacing(10)
        lab = QLabel("横向外扩")
        lab.setObjectName("muted")
        lab.setFont(ui_font(12))
        lab.setFixedWidth(60)
        pad_row.addWidget(lab)
        self.lb_pad_x = pill(f"横向 {max(6, int(state.get('hover_pad_y', 14)) - 2)} px", cap=90)
        pad_row.addWidget(self.lb_pad_x)
        pad_row.addStretch(1)
        outer.addLayout(pad_row)

        privacy = QWidget()
        priv_lay = QHBoxLayout(privacy)
        priv_lay.setContentsMargins(12, 8, 12, 12)
        priv_lay.setSpacing(8)
        privacy_note = WrapLabel("图片识别在本机完成；归档功能开启后才会上传合同。", max_text_width=280)
        privacy_note.setObjectName("muted")
        priv_lay.addWidget(privacy_note)
        priv_lay.addWidget(tag("隐私"))
        priv_lay.addStretch(1)
        outer.addWidget(privacy)

        self.more.setVisible(False)
        layout.addWidget(self.more)

    # ------------------------------------------------------------------ ContractMind
    def _build_contractmind(self, layout: QVBoxLayout, state: dict,
                            contract_layout: QVBoxLayout | None = None) -> None:
        contract_layout = contract_layout if contract_layout is not None else layout
        layout.addWidget(divider())
        self.lb_cm_state = QLabel("检查中…")     # 数据镜像（自检/复制用）
        self.lb_cm_state.setObjectName("muted")
        self.lb_cm_state.setVisible(False)
        self.cm_badge = badge("检查中…", "off", cap=100)
        layout.addWidget(eyebrow_row("ContractMind", self.cm_badge))

        self.lb_cm_note = WrapLabel("—", max_text_width=316)
        self.lb_cm_note.setObjectName("note")
        layout.addWidget(self.lb_cm_note)

        login = QVBoxLayout()
        login.setContentsMargins(0, 10, 0, 0)
        login.setSpacing(8)
        endpoint_label = QLabel("ContractMind 服务地址")
        endpoint_label.setObjectName("muted")
        login.addWidget(endpoint_label)
        endpoint = QHBoxLayout()
        self.ed_cm_endpoint = QLineEdit(str(state.get("base_url") or ""))
        self.ed_cm_endpoint.setAccessibleName("ContractMind 服务地址")
        self.ed_cm_endpoint.setToolTip("使用对应网页的后端地址，例如 http://127.0.0.1:8001/api/v1")
        self.btn_cm_endpoint = QPushButton("应用")
        self.btn_cm_endpoint.clicked.connect(
            lambda: self.cm_endpoint_changed.emit(self.ed_cm_endpoint.text().strip()))
        endpoint.addWidget(self.ed_cm_endpoint, 1)
        endpoint.addWidget(self.btn_cm_endpoint)
        login.addLayout(endpoint)
        user_label = QLabel("账号")
        user_label.setObjectName("muted")
        login.addWidget(user_label)
        self.ed_cm_user = QLineEdit(str(state.get("last_username") or ""))
        self.ed_cm_user.setPlaceholderText("与当前服务网页相同的账号")
        self.ed_cm_user.setAccessibleName("ContractMind 账号")
        login.addWidget(self.ed_cm_user)
        pwd_label = QLabel("密码")
        pwd_label.setObjectName("muted")
        login.addWidget(pwd_label)
        self.ed_cm_pwd = QLineEdit()
        self.ed_cm_pwd.setPlaceholderText("密码")
        self.ed_cm_pwd.setAccessibleName("ContractMind 密码")
        self.ed_cm_pwd.setEchoMode(QLineEdit.Password)
        login.addWidget(self.ed_cm_pwd)
        self.ed_cm_pwd.returnPressed.connect(self.cm_login_clicked.emit)
        self.btn_cm_login = QPushButton("登录 ContractMind")
        self.btn_cm_login.setObjectName("primary")
        self.btn_cm_login.clicked.connect(self.cm_login_clicked.emit)
        login.addWidget(self.btn_cm_login)
        self.lb_login_result = WrapLabel("本地标注无需登录；同步审核结果和报告需登录。密码不落盘。", max_text_width=350)
        self.lb_login_result.setObjectName("muted")
        login.addWidget(self.lb_login_result)
        layout.addLayout(login)

        # inline-meta：两列栅格（直接进 layout，不再套 HBox+stretch —— 那样会被裁字）
        self.meta_row = QWidget()
        self.meta_grid = QGridLayout(self.meta_row)
        self.meta_grid.setContentsMargins(0, 10, 0, 0)
        self.meta_grid.setHorizontalSpacing(14)
        self.meta_grid.setVerticalSpacing(4)
        self.meta_grid.setColumnStretch(0, 1)
        self.meta_grid.setColumnStretch(1, 1)
        layout.addWidget(self.meta_row)
        self.lb_cm_detail = WrapLabel("—", max_text_width=316)   # 数据镜像
        self.lb_cm_detail.setVisible(False)
        layout.addWidget(self.lb_cm_detail)

        # 均分单独一行（18px 数字混在 12px 两列里会破节奏）
        self.score_row = QWidget()
        sr = QHBoxLayout(self.score_row)
        sr.setContentsMargins(0, 8, 0, 0)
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
        self.lb_score_hint = WrapLabel("风险分越高越应关注，超过 60 分优先复核",
                                       max_text_width=316)
        self.lb_score_hint.setObjectName("muted")
        self.lb_score_hint.setFont(ui_font(12))
        sr.addWidget(self.lb_score_hint)
        sr.addStretch(1)
        self.score_row.setVisible(False)
        layout.addWidget(self.score_row)

        self.tag_mock = tag("mock")
        self.tag_mock.setVisible(False)
        mock_row = QHBoxLayout()
        mock_row.setContentsMargins(0, 8, 0, 0)
        mock_row.addWidget(self.tag_mock)
        mock_row.addStretch(1)
        layout.addLayout(mock_row)

        # 归档状态：note（有内容）与 empty（空状态）分成两个控件，互斥显隐
        self.lb_cm_archive = WrapLabel("", max_text_width=316)
        self.lb_cm_archive.setObjectName("note")
        self.lb_cm_archive.setFont(ui_font(13))
        self.lb_cm_archive.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.lb_cm_archive.setVisible(False)
        contract_layout.addWidget(self.lb_cm_archive)

        self.lb_cm_archive_empty = WrapLabel("打开 WPS 合同或合同图片即可开始本地标注", max_text_width=316)
        self.lb_cm_archive_empty.setObjectName("empty")
        self.lb_cm_archive_empty.setAlignment(Qt.AlignCenter)
        contract_layout.addWidget(self.lb_cm_archive_empty)

        # loading / 错误 / 骨架
        self.state_row = StateRow("empty", "")
        self.state_row.setVisible(False)
        self.state_row.retry.connect(lambda: self.cm_action.emit("refresh"))
        layout.addWidget(self.state_row)


        arc = QWidget()
        arc_lay = QHBoxLayout(arc)
        arc_lay.setContentsMargins(0, 12, 0, 0)
        arc_lay.setSpacing(10)
        self.lb_archive_switch = WrapLabel("打开合同即自动归档并评审", max_text_width=250)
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
        contract_layout.addWidget(arc)

        arch = QHBoxLayout()
        arch.setContentsMargins(0, 12, 0, 0)
        arch.setSpacing(10)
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
        self.cb_cm_contract.setMinimumContentsLength(12)
        self.cb_cm_contract.currentIndexChanged.connect(self._on_contract_changed)
        arch.addWidget(self.cb_cm_contract, 1)
        contract_layout.addLayout(arch)

    # ------------------------------------------------------------------ 本机合同库
    def _build_library(self, layout: QVBoxLayout) -> None:
        layout.addWidget(divider())
        self.lb_lib_state = QLabel("—")          # 数据镜像
        self.lb_lib_state.setObjectName("muted")
        self.lb_lib_state.setVisible(False)
        self.lib_pill = pill("0 份", cap=90)
        self.btn_cm_lib = ChevronToggle("查看本机合同库")
        self.btn_cm_lib.clicked.connect(self._toggle_lib)
        head_right = QWidget()
        hr = QHBoxLayout(head_right)
        hr.setContentsMargins(0, 0, 0, 0)
        hr.setSpacing(8)
        hr.addWidget(self.lib_pill)
        hr.addWidget(self.btn_cm_lib)
        layout.addWidget(eyebrow_row("本机合同库", head_right))

        self.lb_cm_lib = QLabel("")               # 数据镜像（纯文本）
        self.lb_cm_lib.setVisible(False)
        layout.addWidget(self.lb_cm_lib)

        self.lb_lib_empty = WrapLabel("打开一份合同就会自动识别并入库", max_text_width=316)
        self.lb_lib_empty.setObjectName("empty")
        self.lb_lib_empty.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.lb_lib_empty)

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
        layout.addWidget(self.lib_wrap)
        self.lib_expanded_flag = False

    # ------------------------------------------------------------------ 风险清单
    def _build_risks(self, layout: QVBoxLayout) -> None:
        layout.addWidget(divider())
        self.risk_badge = badge("—", "off", cap=100)
        self.risk_badge.setVisible(False)
        self.btn_cm_risks = ChevronToggle("查看风险清单")
        self.btn_cm_risks.clicked.connect(self._toggle_risks)
        head_right = QWidget()
        hr = QHBoxLayout(head_right)
        hr.setContentsMargins(0, 0, 0, 0)
        hr.setSpacing(8)
        hr.addWidget(self.risk_badge)
        hr.addWidget(self.btn_cm_risks)
        layout.addWidget(eyebrow_row("风险清单", head_right))

        self.lb_cm_review = WrapLabel("", max_text_width=316)
        self.lb_cm_review.setObjectName("riskNote")
        self.lb_cm_review.setFont(ui_font(12))
        self.lb_cm_review.setVisible(False)
        layout.addWidget(self.lb_cm_review)

        self.lb_cm_risks = QLabel("")             # 数据镜像
        self.lb_cm_risks.setVisible(False)
        layout.addWidget(self.lb_cm_risks)

        self.risk_box = QWidget()
        self.risk_box.setObjectName("card")
        self.risk_rows_lay = QVBoxLayout(self.risk_box)
        self.risk_rows_lay.setContentsMargins(10, 8, 10, 8)
        self.risk_rows_lay.setSpacing(0)
        self.risk_box.setVisible(False)
        layout.addWidget(self.risk_box)

        self.lb_risk_empty = WrapLabel("本地预筛请右键屏幕风险框查看详情；登录后可同步完整审核清单。", max_text_width=316)
        self.lb_risk_empty.setObjectName("empty")
        self.lb_risk_empty.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.lb_risk_empty)
        self.risks_open = False

    def _build_actions(self, lay: QVBoxLayout) -> None:
        lay.addWidget(divider())
        lay.addWidget(eyebrow_row("同步与报告"))
        self.btn_cm_report_pdf = ActionButton("报告存 PDF", "download", primary=True)
        self.btn_cm_report_pdf.setToolTip("对方两种格式都有：HTML 直接在浏览器里看，PDF 便于留档")
        lay.addWidget(self.btn_cm_report_pdf)

        grid = QGridLayout()
        grid.setSpacing(10)
        self.btn_cm_pull = ActionButton("拉取规则", "refresh")
        self.btn_cm_archive = ActionButton("归档当前合同", "archive")
        self.btn_cm_feedback = ActionButton("回传决策", "send")
        self.btn_cm_report = ActionButton("查看报告", "doc")
        grid.addWidget(self.btn_cm_pull, 0, 0)
        grid.addWidget(self.btn_cm_archive, 0, 1)
        grid.addWidget(self.btn_cm_feedback, 1, 0)
        grid.addWidget(self.btn_cm_report, 1, 1)
        lay.addLayout(grid)

        for btn, action in ((self.btn_cm_pull, "pull_rules"), (self.btn_cm_archive, "archive"),
                            (self.btn_cm_feedback, "feedback"), (self.btn_cm_report, "report"),
                            (self.btn_cm_report_pdf, "report_pdf")):
            btn.clicked.connect(lambda _=False, a=action: self.cm_action.emit(a))

    # ------------------------------------------------------------------ 页脚
    def _build_footer(self) -> QWidget:
        footer = QFrame()
        footer.setObjectName("footer")
        lay = QVBoxLayout(footer)
        lay.setContentsMargins(16, 8, 16, 8)
        lay.setSpacing(0)

        foot = QHBoxLayout()
        foot.setContentsMargins(0, 2, 0, 0)
        foot.setSpacing(8)
        self.btn_hotkey_hint = QLabel("F8 隐藏 · F9 重扫")
        self.btn_hotkey_hint.setObjectName("muted")
        self.btn_hotkey_hint.setFont(ui_font(12))
        foot.addWidget(self.btn_hotkey_hint, 1)
        self.btn_quit = QPushButton("退出组件")
        self.btn_quit.setObjectName("danger")
        self.btn_quit.clicked.connect(self._on_quit_clicked)
        foot.addWidget(self.btn_quit)
        lay.addLayout(foot)

        return footer

    def _on_quit_clicked(self) -> None:
        """二次确认：原地两态（QMessageBox 会抢 WPS 焦点，且 Tool 窗口上很突兀）。"""
        if getattr(self, "_quit_armed", False):
            self.quit_requested.emit()
            return
        self._quit_armed = True
        self.btn_quit.setText("确认退出？")
        self.btn_quit.setObjectName("primary")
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

    # ------------------------------------------------------------------ 外部接口
    def set_login_busy(self, busy: bool) -> None:
        self.btn_cm_login.setEnabled(not busy)
        self.btn_cm_endpoint.setEnabled(not busy)
        self.ed_cm_user.setEnabled(not busy)
        self.ed_cm_pwd.setEnabled(not busy)
        self.btn_cm_login.setText("正在登录…" if busy else "登录 ContractMind")
        if busy:
            self.lb_login_result.setText("正在验证当前服务的账号…")
            set_tone(self.lb_login_result, "off")

    def set_login_result(self, ok: bool, message: str) -> None:
        self.set_login_busy(False)
        self.lb_login_result.setText(message)
        set_tone(self.lb_login_result, "success" if ok else "danger")
        if ok:
            self.ed_cm_pwd.clear()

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
            "ok": TOKENS["navy_dot_on"], "warn": "#F2B01E", "off": TOKENS["danger"],
        }.get(tone, TOKENS["navy_text"]))

    def show_banner(self, text: str, seconds: float = 2.5) -> None:
        """body 顶部一条自动消失的 inline 提示（照项目 .offline-banner 的规格）。"""
        self.banner.setText(text)
        self.banner.setVisible(True)
        self._banner_timer.start(int(max(0.5, seconds) * 1000))

    def set_chip(self, text: str) -> None:
        self.lb_chip.setText(text or "v1.2")

    def set_loading(self, busy: bool, text: str = "正在检查…") -> None:
        if busy:
            self.state_row.kind = "busy"
            self.state_row.lb.setText(text)
            self.state_row.btn.setVisible(False)
            self.state_row.skeleton.setVisible(True)
            self.state_row.setVisible(True)
        else:
            self.state_row.stop()
            self.state_row.setVisible(False)

    def set_error(self, text: str) -> None:
        self.state_row.kind = "error"
        self.state_row.lb.setText(text or "检查失败（可重试）")
        self.state_row.skeleton.setVisible(False)
        self.state_row.btn.setVisible(True)
        self.state_row.setVisible(True)

    def set_contractmind_status(self, text: str, detail: str = "", state: str = "") -> None:
        self.set_loading(False)
        self.lb_cm_state.setText(text)
        tone = {"ok": "success", "warn": "warn", "off": "off"}.get(state, "off")
        set_tone(self.cm_badge, tone)
        self.cm_badge.setText(text or "—")
        if detail:
            self.lb_cm_detail.setText(detail)
            self._render_meta(detail)
        snapshot = self._snapshot_from(detail) if detail else ""
        self.lb_cm_note.setText((text or "—") + (f" · {snapshot}" if snapshot else ""))

    @staticmethod
    def _snapshot_from(detail: str) -> str:
        for part in (detail or "").replace("\n", "　").split("　"):
            if "规则" in part and ("条" in part):
                s = part.replace("规则：", "").strip()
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
        self.tag_mock.setVisible(False)
        self.score_row.setVisible(False)

        def add_meta(text: str) -> None:
            nonlocal col
            lab = WrapLabel(text, max_text_width=165)
            lab.setObjectName("muted")
            lab.setFont(ui_font(12))
            tabular(lab)
            grid.addWidget(lab, col // 2, col % 2)
            col += 1

        for seg in parts:
            nonlocal_score = re.search(r"均分\s*[：:]?\s*([0-9]+(?:\.[0-9]+)?)", seg)
            rest = seg
            if nonlocal_score:
                score = nonlocal_score.group(1)
                rest = re.sub(r"[·\s]*均分\s*[：:]?\s*[0-9]+(?:\.[0-9]+)?", "", seg).strip(" ·")
            # 长行（"服务端：合同 12（完成 9）· 风险 34 项"）按 · 拆短，整句不许换行会撑爆宽度
            for s in ([rest] if len(rest) <= 52 else
                      [x.strip(" ·") for x in rest.split("·") if x.strip(" ·")]):
                if not s:
                    continue
                if "模型" in s or "keyword" in s.lower() or s.lower().startswith("qwen"):
                    self.tag_mock.setText(s)
                    self.tag_mock.setVisible(True)
                    continue
                add_meta(s)
        if score:
            self.lb_score.setText(score)
            try:
                num = float(score)
                set_tone(self.lb_score,
                         "danger" if num > 60 else ("warn" if num > 30 else "success"))
            except Exception:
                set_tone(self.lb_score, "off")
            self.score_row.setVisible(True)

    def set_archive_state(self, text: str, tone: str = "off") -> None:
        raw = str(text or "")
        empty = (tone == "off") and (not raw or "尚未检测到合同" in raw)
        body = re.sub(r"^归档：", "", raw).strip()
        self.lb_cm_archive.setVisible(not empty)
        self.lb_cm_archive_empty.setVisible(empty)
        if empty:
            self.lb_cm_archive.setText("")
            return
        self.lb_cm_archive.setText(body)
        set_tone(self.lb_cm_archive, {"ok": "success", "warn": "warn",
                                      "busy": "busy", "off": "off"}.get(tone, "off"))

    def set_contract_review(self, text: str, state: str = "") -> None:
        self.lb_cm_review.setText(text)
        self.lb_cm_review.setVisible(bool(text))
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
                lab = WrapLabel(ln, max_text_width=300)
                lab.setObjectName("riskNote")
                lab.setFont(ui_font(12))
                self.risk_rows_lay.addWidget(lab)
        finally:
            self.risk_box.setUpdatesEnabled(True)
        has = bool(rows) or bool(reconcile)
        self.risk_box.setVisible(has and self.risks_open)
        self.lb_risk_empty.setVisible(not has)
        self.btn_cm_risks.setVisible(has)
        mirror = []
        for row in rows:
            mark = "✓" if row.get("done") else "＋"
            note = f"（{row['note']}）" if row.get("note") else ""
            mirror.append(f"{mark} {row.get('level', '')}　{row.get('name', '')}{note}")
        mirror.extend(reconcile or [])
        self.lb_cm_risks.setText("\n".join(mirror))
        if header:
            self.lb_cm_review.setText(header)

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
        mirror = [f"{row.get('when', '')}　{row.get('title', '')}　{row.get('count', '')}　"
                  f"{row.get('status', '')}" + (f"　{row['sub']}" if row.get("sub") else "")
                  for row in rows]
        if more_text:
            mirror.append(more_text)
        self.lb_cm_lib.setText("\n".join(mirror))
        has = bool(rows)
        self.lib_wrap.setVisible(has and self.lib_expanded_flag)
        self.lb_lib_empty.setVisible(not has)
        self.btn_cm_lib.setVisible(has)
        self.btn_cm_lib.set_open(self.lib_expanded_flag)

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

    # ------------------------------------------------------------------ 折叠
    def _toggle_more(self) -> None:
        visible = not self.more.isVisible()
        self._apply_collapse(self.more, visible)
        self.btn_more.set_open(visible)
        self._after_resize()

    def _toggle_lib(self) -> None:
        self.lib_expanded_flag = not self.lib_expanded_flag
        self.lib_wrap.setVisible(self.lib_expanded_flag and bool(self.lb_cm_lib.text()))
        self.btn_cm_lib.setText("收起本机合同库" if self.lib_expanded_flag else "查看本机合同库")
        self.btn_cm_lib.set_open(self.lib_expanded_flag)
        self._after_resize()

    def _toggle_risks(self) -> None:
        self.risks_open = not self.risks_open
        self.risk_box.setVisible(self.risks_open and bool(self.lb_cm_risks.text()))
        self.btn_cm_risks.setText("收起风险清单" if self.risks_open else "查看风险清单")
        self.btn_cm_risks.set_open(self.risks_open)
        self._after_resize()

    def risks_expanded(self) -> bool:
        return bool(self.risks_open) and self.risk_box.isVisible()

    def library_expanded(self) -> bool:
        return self.lib_expanded_flag and self.lib_wrap.isVisible()

    def _apply_collapse(self, widget: QWidget, visible: bool) -> None:
        """折叠：max-height 过渡 180ms；系统关动画时直接切（且不建动画对象）。"""
        if not animations_enabled():
            widget.setVisible(visible)
            return
        widget.setVisible(True)
        anim = QPropertyAnimation(widget, b"maximumHeight", self)
        anim.setDuration(180)
        anim.setStartValue(widget.height() if visible else max(0, widget.height()))
        anim.setEndValue(widget.sizeHint().height() if visible else 0)
        anim.setEasingCurve(QEasingCurve.InOutQuad)
        anim.finished.connect(lambda: (not visible) and widget.setVisible(False))
        anim.start(QPropertyAnimation.DeleteWhenStopped)
        self._anim = anim

    def _after_resize(self) -> None:
        self.adjustSize()
        self.relayout_requested.emit()

    def fit_height(self, max_total: int) -> int:
        """固定舒适的标签页高度，内容独立滚动，切换时窗口不跳动。"""
        total = int(max(360, min(700, int(max_total))))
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
        if not items:
            self.lb_cm_review.setVisible(False)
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
        return True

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
        }

    # ------------------------------------------------------------------ 键盘
    def _setup_tab_order(self) -> None:
        chain = [self.tabs, self.ed_cm_endpoint, self.btn_cm_endpoint,
                 self.ed_cm_user, self.ed_cm_pwd, self.btn_cm_login,
                 self.sw_display, self.sw_hover, self.sw_images, self.sl_alpha, self.btn_more,
                 self.sl_width, self.sl_grace, self.sl_pad, self.sl_poll,
                 self.btn_hide_once, self.cb_hotkey, self.btn_apply_hotkey,
                 self.cb_rescan, self.btn_apply_rescan,
                 self.sw_cm_archive,
                 self.cb_cm_contract, self.btn_cm_lib, self.btn_cm_risks,
                 self.btn_cm_report_pdf, self.btn_cm_pull, self.btn_cm_archive,
                 self.btn_cm_feedback, self.btn_cm_report, self.btn_quit]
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
