"""悬浮控件：桌面小图标 + 设置/调试面板 + 全局快捷键（参考豆包的浮动入口）。

三块：
  * `FloatingIcon`  —— 屏幕上的圆形小图标，可拖动，单击展开面板
  * `ControlPanel`  —— 无边框面板：显示开关、悬停方式、边框浓淡、临时隐藏快捷键、更多设置
  * `HotkeyManager` —— 全局快捷键（RegisterHotKey + Qt 原生事件过滤），支持单键或组合键

设计口径（对齐 docs/03 的设计 token）：
  主色 #2457D6、文本 #16253B、次级 #53647A、分隔线 #E1E7EF、背景 #F5F7FA、危险 #B42332。
  图标与面板同样**不进入屏幕截图**（WDA_EXCLUDEFROMCAPTURE），避免被自己识别到。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import threading
import time
from dataclasses import dataclass, asdict
from pathlib import Path

from PySide6.QtCore import QAbstractNativeEventFilter, QObject, QPoint, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

import win32con
import win32gui

from . import config

user32 = ctypes.WinDLL("user32", use_last_error=True)
WDA_EXCLUDEFROMCAPTURE = 0x00000011
WM_HOTKEY = 0x0312

MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN = 0x0001, 0x0002, 0x0004, 0x0008
MOD_NOREPEAT = 0x4000

VK_NAMES: dict[str, int] = {f"F{i}": 0x6F + i for i in range(1, 13)}
VK_NAMES.update({chr(c): c for c in range(ord("A"), ord("Z") + 1)})
VK_NAMES.update({str(d): ord(str(d)) for d in range(10)})
VK_NAMES.update({"Space": 0x20, "Tab": 0x09, "Esc": 0x1B, "Insert": 0x2D, "Home": 0x24, "End": 0x23})

PRESET_HOTKEYS = [
    "Ctrl+Alt+H", "Ctrl+Alt+S", "Ctrl+Shift+H", "Alt+`", "Alt+Q", "F8", "F9", "Ctrl+Alt+空格",
]

# ContractMind 的合同状态（对齐对方 models/entities.py 里的状态取值）
STATUS_ZH = {
    "PENDING": "待处理", "PARSING": "解析中", "PARSED": "已解析", "ANALYZING": "评审中",
    "COMPLETED": "已完成", "FAILED": "失败", "REVIEWING": "评审中", "UPLOADED": "已上传",
}

# 面板里最多列几条对方风险 / 本机合同库记录。
# 面板高度随内容变，列表太长会长过屏幕（实测 12+8 行时到 1142px，超过 1392 可用高度的一半还多），
# 所以这两个上限压小一点，保证展开后仍在屏内。
MAX_RISK_LINES = 8
MAX_LIB_LINES = 6


def parse_hotkey(text: str) -> tuple[int, int] | None:
    """把 "Ctrl+Alt+H" / "F8" 解析成 (修饰键掩码, 虚拟键码)。"""
    if not text:
        return None
    mods = 0
    key = None
    for part in [p.strip() for p in text.replace("＋", "+").split("+") if p.strip()]:
        low = part.lower()
        if low in ("ctrl", "control"):
            mods |= MOD_CONTROL
        elif low == "alt":
            mods |= MOD_ALT
        elif low == "shift":
            mods |= MOD_SHIFT
        elif low in ("win", "super"):
            mods |= MOD_WIN
        else:
            key = part.upper() if len(part) == 1 else part
            if key == "空格":
                key = "Space"
            if key not in VK_NAMES:
                return None
    if key is None:
        return None
    return mods | MOD_NOREPEAT, VK_NAMES[key]


class HotkeyManager(QAbstractNativeEventFilter):
    """全局快捷键：注册后由 Windows 发 WM_HOTKEY，Qt 原生事件过滤里接住。"""

    def __init__(self, hwnd: int):
        super().__init__()
        self.hwnd = hwnd
        self.callback = None
        self.current = ""
        self.registered = False
        QGuiApplication.instance().installNativeEventFilter(self)

    def register(self, text: str, callback) -> tuple[bool, str]:
        self.unregister()
        parsed = parse_hotkey(text)
        if parsed is None:
            return False, f"无法解析快捷键：{text}"
        mods, vk = parsed
        ok = bool(user32.RegisterHotKey(wt.HWND(self.hwnd), 1, mods, vk))
        if not ok:
            return False, f"注册失败（可能已被别的程序占用）：{text}"
        self.current = text
        self.registered = True
        self.callback = callback
        return True, f"已注册：{text}"

    def unregister(self) -> None:
        if self.registered:
            user32.UnregisterHotKey(wt.HWND(self.hwnd), 1)
            self.registered = False
            self.callback = None

    def nativeEventFilter(self, event_type, message):  # noqa: N802
        if event_type in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            try:
                msg = ctypes.cast(int(message), ctypes.POINTER(wt.MSG)).contents
            except Exception:
                return False, 0
            if msg.message == WM_HOTKEY and self.callback is not None:
                self.callback()
                return True, 0
        return False, 0


# --------------------------------------------------------------------------- 悬浮图标

class FloatingIcon(QWidget):
    """可拖动的圆形小图标（豆包式）。单击展开/收起设置面板。"""

    clicked = Signal()
    moved = Signal(int, int)

    SIZE = 58
    MARGIN = 6
    DRAG_THRESHOLD = 4
    PANEL_HOTKEY = "Ctrl+Alt+S"      # 打开设置面板的快捷键（找不到图标时的备用入口）

    def __init__(self, enabled: bool = True, exclude_from_capture: bool = True, parent=None):
        super().__init__(parent)
        self.exclude_from_capture = exclude_from_capture
        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool | Qt.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setToolTip("ContractSentinel · 单击打开设置")
        self.annotations_on = enabled
        self.badge = 0                 # 右上：本屏命中数（危险色）
        self.sync_badge = 0            # 左下：待回传 ContractMind 的决策数（主色）
        self.sync_state = "off"        # off / warn / ok，决定左下角点是否显示
        self._sync_hint = "ContractMind 未连接"
        self._hit_hint = ""
        self._drag_origin: QPoint | None = None
        self._press_pos: QPoint | None = None
        self._hover = False
        self._pressed = False
        self.setMouseTracking(True)

    # ------------------------------------------------------------------ 位置
    def place_default(self) -> None:
        screen = QGuiApplication.primaryScreen().availableGeometry()
        self.move(screen.right() - self.SIZE - 24, screen.top() + int(screen.height() * 0.42))

    def clamp_to_screen(self) -> None:
        screen = QGuiApplication.primaryScreen().availableGeometry()
        x = min(max(self.x(), screen.left()), screen.right() - self.SIZE)
        y = min(max(self.y(), screen.top()), screen.bottom() - self.SIZE)
        self.move(x, y)

    # ------------------------------------------------------------------ 状态
    def set_annotations_on(self, on: bool) -> None:
        self.annotations_on = on
        self.update()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self.exclude_from_capture:
            return                          # 允许被截图（远程/串流观看时必须）
        hwnd = int(self.winId())
        try:
            user32.SetWindowDisplayAffinity(ctypes.c_void_p(hwnd), WDA_EXCLUDEFROMCAPTURE)
        except Exception:
            pass

    # ------------------------------------------------------------------ 绘制
    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(3, 3, self.SIZE - 6, self.SIZE - 6)

        # 阴影 + 圆底
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(18, 35, 59, 46))
        painter.drawEllipse(rect.adjusted(1, 2, 1, 2))
        base = QColor("#2457D6") if self.annotations_on else QColor("#8A97A8")
        if self._hover:
            base = base.lighter(112)
        painter.setBrush(base)
        painter.drawEllipse(rect)

        # 外圈高光，让它在任何背景上都显眼
        painter.setPen(QPen(QColor(255, 255, 255, 200), 2))
        painter.setBrush(Qt.NoBrush)
        painter.drawEllipse(rect.adjusted(1.5, 1.5, -1.5, -1.5))

        # 盾牌 + 勾（表示"守护中"）
        pen = QPen(QColor(255, 255, 255), 1.8)
        painter.setPen(pen)
        path = QPainterPath()
        cx, cy = self.SIZE / 2, self.SIZE / 2
        shield = QRectF(cx - 7.5, cy - 9, 15, 18)
        path.moveTo(shield.left(), shield.top() + 3)
        path.quadTo(shield.left(), shield.top(), shield.center().x(), shield.top())
        path.quadTo(shield.right(), shield.top(), shield.right(), shield.top() + 3)
        path.quadTo(shield.right(), shield.bottom() - 4, shield.center().x(), shield.bottom())
        path.quadTo(shield.left(), shield.bottom() - 4, shield.left(), shield.top() + 3)
        painter.drawPath(path)
        if not self.annotations_on:                      # 关闭时画一条斜杠
            painter.drawLine(int(cx - 9), int(cy + 9), int(cx + 9), int(cy - 9))

        # 命中数角标（右上，危险色）
        if self.badge:
            badge = QRectF(self.SIZE - 20, 0, 18, 18)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#B42332"))
            painter.drawEllipse(badge)
            painter.setPen(QColor(255, 255, 255))
            font = QFont("Microsoft YaHei", 7)
            font.setBold(True)
            painter.setFont(font)
            painter.drawText(badge, Qt.AlignCenter, str(min(99, self.badge)))

        # ContractMind 同步角标（左下，主色；未连接时画灰点）
        if self.sync_badge or self.sync_state != "off":
            colour = {"ok": "#23715A", "warn": "#946200"}.get(self.sync_state, "#8A97A8")
            dot = QRectF(0, self.SIZE - 20, 18, 18)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(colour))
            painter.drawEllipse(dot)
            painter.setPen(QColor(255, 255, 255))
            font = QFont("Microsoft YaHei", 7)
            font.setBold(True)
            painter.setFont(font)
            text = str(min(99, self.sync_badge)) if self.sync_badge else ("✓" if self.sync_state == "ok" else "!")
            painter.drawText(dot, Qt.AlignCenter, text)
        painter.end()

    def set_badge(self, count: int, hint: str = "") -> None:
        """右上角命中数角标；并把条数写进悬停提示（角标太小，看不清就悬停）。"""
        self.badge = max(0, int(count))
        if hint:
            self._hit_hint = hint
        tips = ["ContractSentinel · 单击打开设置"]
        if self.badge:
            tips.append(f"本屏命中 {self.badge} 条" + (f"（{self._hit_hint}）" if self._hit_hint else ""))
        tips.append(self._sync_hint)
        self.setToolTip("\n".join(tips))
        self.update()

    def set_sync_badge(self, pending: int, state: str = "off", hint: str = "") -> None:
        """左下角同步角标：待回传条数 + 连接档位；并同步鼠标悬停提示。"""
        self.sync_badge = max(0, int(pending))
        self.sync_state = state or "off"
        self._sync_hint = hint or self._sync_hint
        tips = ["ContractSentinel · 单击打开设置"]
        if self.badge:
            tips.append(f"本屏命中 {self.badge} 条" + (f"（{self._hit_hint}）" if self._hit_hint else ""))
        tips.append(self._sync_hint)
        self.setToolTip("\n".join(tips))
        self.update()

    # ------------------------------------------------------------------ 交互
    def enterEvent(self, event) -> None:  # noqa: N802
        self._hover = True
        self.update()

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover = False
        self.update()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._press_pos = event.globalPosition().toPoint()
            self._drag_origin = self.pos()
            self._pressed = True

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._pressed and self._drag_origin is not None and self._press_pos is not None:
            delta = event.globalPosition().toPoint() - self._press_pos
            if delta.manhattanLength() > self.DRAG_THRESHOLD:
                self.move(self._drag_origin + delta)
                self.clamp_to_screen()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.LeftButton:
            return
        moved = self._drag_origin is not None and (self.pos() - self._drag_origin).manhattanLength() > self.DRAG_THRESHOLD
        self._pressed = False
        if moved:
            self.moved.emit(self.x(), self.y())
        else:
            self.clicked.emit()


# --------------------------------------------------------------------------- 设置面板

PANEL_QSS = """
/* ContractSentinel 设置面板 —— 对齐 ContractMind 视觉规范
   primary #2457D6 / ink #16253B / muted #53647A / line #E1E7EF / bg #F5F7FA
   间距 4·8·12·16，圆角 输入与按钮 8 / 面板 12 / 标签 6 */
QWidget#panel {
    background: #FFFFFF;
    border: 1px solid #E1E7EF;
    border-radius: 12px;
}
QLabel { color: #16253B; font-family: 'Microsoft YaHei'; font-size: 12px; }
QLabel#title { font-size: 14px; font-weight: 600; letter-spacing: 0.3px; }
QLabel#muted { color: #53647A; font-size: 11px; }
QLabel#section { color: #53647A; font-size: 11px; font-weight: 600; padding-top: 2px; }

QCheckBox { color: #16253B; font-family: 'Microsoft YaHei'; font-size: 12px; spacing: 9px; padding: 3px 0; }
QCheckBox::indicator { width: 16px; height: 16px; border-radius: 5px;
                       border: 1px solid #C7D2E0; background: #FFFFFF; }
QCheckBox::indicator:hover { border-color: #2457D6; }
QCheckBox::indicator:checked { background: #2457D6; border-color: #2457D6;
                               image: none; }

QPushButton { background: #FFFFFF; color: #16253B; border: 1px solid #E1E7EF;
              border-radius: 8px; padding: 7px 12px; min-height: 18px;
              font-family: 'Microsoft YaHei'; font-size: 12px; }
QPushButton:hover { border-color: #2457D6; color: #2457D6; background: #F7F9FE; }
QPushButton:pressed { background: #EEF3FE; }
QPushButton#primary { background: #2457D6; color: #FFFFFF; border: none; font-weight: 600; }
QPushButton#primary:hover { background: #1E40AF; color: #FFFFFF; }
QPushButton#danger { color: #B42332; border-color: #F0D3D7; background: #FFF7F8; }
QPushButton#danger:hover { border-color: #B42332; background: #FDF0F2; }

QComboBox { background: #FFFFFF; color: #16253B; border: 1px solid #E1E7EF;
            border-radius: 8px; padding: 5px 10px; min-height: 18px;
            font-family: 'Microsoft YaHei'; font-size: 12px; }
QComboBox:hover { border-color: #2457D6; }
QComboBox::drop-down { border: none; width: 18px; }
QComboBox QAbstractItemView { border: 1px solid #E1E7EF; border-radius: 8px;
                              background: #FFFFFF; selection-background-color: #EEF3FE;
                              selection-color: #16253B; outline: none; padding: 4px; }

QSlider::groove:horizontal { height: 5px; background: #E9EEF5; border-radius: 3px; }
QSlider::sub-page:horizontal { background: #2457D6; border-radius: 3px; }
QSlider::handle:horizontal { width: 14px; height: 14px; margin: -5px 0; border-radius: 7px;
                             background: #FFFFFF; border: 2px solid #2457D6; }
QSlider::handle:horizontal:hover { background: #EEF3FE; }

QFrame#sep { background: #E1E7EF; max-height: 1px; border: none; }
QScrollArea { border: none; background: transparent; }
QToolTip { background: #16253B; color: #FFFFFF; border: none; padding: 5px 8px; border-radius: 6px; }
"""


class ControlPanel(QWidget):
    """无边框设置/调试面板。"""

    settings_changed = Signal(dict)
    hide_once_requested = Signal()
    quit_requested = Signal()
    cm_login_clicked = Signal()
    cm_action = Signal(str)
    cm_contract_selected = Signal(int)

    def __init__(self, state: dict, hotkey_text: str, parent=None):
        super().__init__(parent)
        self.setObjectName("panel")
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        # 注意：这里**不能**用 WA_TranslucentBackground —— 顶层窗口设成半透明后，
        # 面板背景会被抓成完全透明（实测 grab 出来的中心像素 alpha=0，等于面板看不见）。
        # 圆角靠 QSS 的 border-radius 表达即可。
        self.setAttribute(Qt.WA_TranslucentBackground, False)
        self.setStyleSheet(PANEL_QSS)
        self.setFixedWidth(336)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(11)

        title = QLabel("ContractSentinel")
        title.setObjectName("title")
        layout.addWidget(title)

        self.status = QLabel("状态：启动中…")
        self.status.setObjectName("muted")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        layout.addWidget(self._separator())

        # —— 显示开关（用户要求：开关就在这里）
        self.sw_display = QCheckBox("在页面上显示标注")
        self.sw_display.setChecked(bool(state.get("annotations_visible", True)))
        self.sw_display.toggled.connect(self._emit)
        layout.addWidget(self.sw_display)

        self.sw_hover = QCheckBox("提示卡只在鼠标悬停时出现")
        self.sw_hover.setChecked(bool(state.get("hover_cards", True)))
        self.sw_hover.toggled.connect(self._emit)
        layout.addWidget(self.sw_hover)

        # —— 边框浓淡
        row = QHBoxLayout()
        row.addWidget(QLabel("框线浓淡"))
        self.sl_alpha = QSlider(Qt.Horizontal)
        self.sl_alpha.setRange(40, 255)
        self.sl_alpha.setValue(int(state.get("border_alpha", 110)))
        self.sl_alpha.valueChanged.connect(self._emit)
        row.addWidget(self.sl_alpha, 1)
        self.lb_alpha = QLabel(str(self.sl_alpha.value()))
        self.lb_alpha.setObjectName("muted")
        row.addWidget(self.lb_alpha)
        layout.addLayout(row)

        # —— 临时隐藏快捷键
        layout.addWidget(self._separator())
        layout.addWidget(QLabel("临时关闭本次显示的快捷键"))
        hk_row = QHBoxLayout()
        self.cb_hotkey = QComboBox()
        self.cb_hotkey.addItems(PRESET_HOTKEYS)
        if hotkey_text and hotkey_text not in PRESET_HOTKEYS:
            self.cb_hotkey.addItem(hotkey_text)
        self.cb_hotkey.setCurrentText(hotkey_text or PRESET_HOTKEYS[0])
        self.cb_hotkey.currentTextChanged.connect(self._emit)
        hk_row.addWidget(self.cb_hotkey, 1)
        self.btn_apply_hotkey = QPushButton("应用")
        self.btn_apply_hotkey.clicked.connect(self._emit)
        hk_row.addWidget(self.btn_apply_hotkey)
        layout.addLayout(hk_row)

        self.lb_hotkey = QLabel("")
        self.lb_hotkey.setObjectName("muted")
        self.lb_hotkey.setWordWrap(True)
        layout.addWidget(self.lb_hotkey)

        self.btn_hide_once = QPushButton("立即临时隐藏本次显示")
        self.btn_hide_once.clicked.connect(self.hide_once_requested.emit)
        layout.addWidget(self.btn_hide_once)

        # —— 更多设置
        self.btn_more = QPushButton("更多设置 ▾")
        self.btn_more.clicked.connect(self._toggle_more)
        layout.addWidget(self.btn_more)

        self.more = QWidget()
        more_layout = QVBoxLayout(self.more)
        more_layout.setContentsMargins(0, 4, 0, 0)
        more_layout.setSpacing(7)

        row2 = QHBoxLayout()
        row2.addWidget(QLabel("框线宽度"))
        self.sl_width = QSlider(Qt.Horizontal)
        self.sl_width.setRange(1, 4)
        self.sl_width.setValue(int(round(float(state.get("border_width", 1.0)) * 2)))
        self.sl_width.valueChanged.connect(self._emit)
        row2.addWidget(self.sl_width, 1)
        self.lb_width = QLabel(f"{self.sl_width.value() / 2:.1f}")
        self.lb_width.setObjectName("muted")
        row2.addWidget(self.lb_width)
        more_layout.addLayout(row2)

        row3 = QHBoxLayout()
        row3.addWidget(QLabel("悬停宽限(ms)"))
        self.sl_grace = QSlider(Qt.Horizontal)
        self.sl_grace.setRange(0, 1500)
        self.sl_grace.setSingleStep(50)
        self.sl_grace.setValue(int(state.get("hover_grace_ms", 550)))
        self.sl_grace.valueChanged.connect(self._emit)
        row3.addWidget(self.sl_grace, 1)
        self.lb_grace = QLabel(str(self.sl_grace.value()))
        self.lb_grace.setObjectName("muted")
        row3.addWidget(self.lb_grace)
        more_layout.addLayout(row3)

        row4 = QHBoxLayout()
        row4.addWidget(QLabel("悬停判定外扩(px)"))
        self.sl_pad = QSlider(Qt.Horizontal)
        self.sl_pad.setRange(0, 40)
        self.sl_pad.setValue(int(state.get("hover_pad_y", 14)))
        self.sl_pad.valueChanged.connect(self._emit)
        row4.addWidget(self.sl_pad, 1)
        self.lb_pad = QLabel(str(self.sl_pad.value()))
        self.lb_pad.setObjectName("muted")
        row4.addWidget(self.lb_pad)
        more_layout.addLayout(row4)

        self.sw_images = QCheckBox("同时监控图片查看器（隐私相关）")
        self.sw_images.setChecked(bool(state.get("include_images", False)))
        self.sw_images.toggled.connect(self._emit)
        more_layout.addWidget(self.sw_images)

        row5 = QHBoxLayout()
        row5.addWidget(QLabel("轮询间隔(ms)"))
        self.sl_poll = QSlider(Qt.Horizontal)
        self.sl_poll.setRange(150, 1500)
        self.sl_poll.setSingleStep(50)
        self.sl_poll.setValue(int(state.get("poll_interval_ms", 400)))
        self.sl_poll.valueChanged.connect(self._emit)
        row5.addWidget(self.sl_poll, 1)
        self.lb_poll = QLabel(str(self.sl_poll.value()))
        self.lb_poll.setObjectName("muted")
        row5.addWidget(self.lb_poll)
        more_layout.addLayout(row5)

        self.more.setVisible(False)
        layout.addWidget(self.more)

        layout.addWidget(self._separator())
        foot = QHBoxLayout()
        self.btn_hotkey_hint = QLabel("快捷键可在上面修改")
        self.btn_hotkey_hint.setObjectName("muted")
        foot.addWidget(self.btn_hotkey_hint, 1)
        btn_quit = QPushButton("退出组件")
        btn_quit.clicked.connect(self.quit_requested.emit)
        foot.addWidget(btn_quit)
        layout.addLayout(foot)

        # ---------------------------------------------------------------- ContractMind 一节
        # 对齐 ContractMind 的 SettingsView / ContractsView / FeedbackView：
        # 组件是它的桌面延伸，所以这里把它的能力接进来（状态 + 四个动作），而不是重造它的页面。
        layout.addWidget(self._separator())
        cm_head = QHBoxLayout()
        cm_title = QLabel("ContractMind")
        cm_title.setObjectName("section")
        cm_head.addWidget(cm_title, 1)
        self.lb_cm_state = QLabel("检查中…")
        self.lb_cm_state.setObjectName("muted")
        cm_head.addWidget(self.lb_cm_state)
        layout.addLayout(cm_head)

        self.lb_cm_detail = QLabel("—")
        self.lb_cm_detail.setObjectName("muted")
        self.lb_cm_detail.setWordWrap(True)
        layout.addWidget(self.lb_cm_detail)

        # 归档状态：**常驻显示**——用户要能一眼看出"有没有发现新合同、归档到哪一步了"
        self.lb_cm_archive = QLabel("归档：尚未检测到合同")
        self.lb_cm_archive.setObjectName("archive")
        self.lb_cm_archive.setWordWrap(True)
        self.lb_cm_archive.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.lb_cm_archive)

        cm_login = QHBoxLayout()
        cm_login.setSpacing(8)
        self.ed_cm_user = QLineEdit()
        self.ed_cm_user.setPlaceholderText("账号")
        self.ed_cm_pwd = QLineEdit()
        self.ed_cm_pwd.setPlaceholderText("密码")
        self.ed_cm_pwd.setEchoMode(QLineEdit.Password)
        self.btn_cm_login = QPushButton("登录")
        self.btn_cm_login.clicked.connect(self.cm_login_clicked.emit)
        cm_login.addWidget(self.ed_cm_user, 1)
        cm_login.addWidget(self.ed_cm_pwd, 1)
        cm_login.addWidget(self.btn_cm_login)
        layout.addLayout(cm_login)

        # 「打开即自动归档」：默认**关**。开了才会把本机打开的合同上传到 ContractMind，
        # 那会写它的数据库、把合同正文发过去并触发一次评审（真模型还会消耗额度）。
        self.sw_cm_archive = QCheckBox("打开合同即自动归档并评审")
        self.sw_cm_archive.setToolTip(
            "关（默认）：打开合同只在**本机**识别并存入合同库，不上传任何东西。\n"
            "开：打开一份有新内容的合同就自动上传到 ContractMind 并触发评审——\n"
            "　　· 会在 ContractMind 的数据库里创建记录\n"
            "　　· 会把合同正文发送到它那边\n"
            "　　· 用真模型时会消耗你的模型额度\n"
            "同一份合同只会自动归档一次（按文档指纹去重）。需要已登录。")
        self.sw_cm_archive.setChecked(bool(state.get("auto_archive", False)))
        self.sw_cm_archive.toggled.connect(self._emit)
        layout.addWidget(self.sw_cm_archive)

        # 合同档案（对齐对方 ContractsView 的列表）：选中哪一份，「查看报告」和「回传决策」就用它
        cm_archive = QHBoxLayout()
        cm_archive.setSpacing(8)
        self.lb_archive_name = QLabel("合同档案")
        self.lb_archive_name.setObjectName("muted")
        self.lb_archive_name.setToolTip("ContractMind **服务端**上的合同档案：只有点过「归档当前合同」"
                                        "上传过的才会出现在这里")
        cm_archive.addWidget(self.lb_archive_name)
        self.cb_cm_contract = QComboBox()
        self.cb_cm_contract.setToolTip("ContractMind 上最近的合同档案；选中后『查看报告』针对这一份。\n"
                                       "注意：它只包含**已归档上传**的合同——本机打开过的合同在下面的"
                                       "「本机合同库」里。")
        self.cb_cm_contract.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.cb_cm_contract.setMinimumContentsLength(12)
        cm_archive.addWidget(self.cb_cm_contract, 1)
        layout.addLayout(cm_archive)

        # 本机合同库：**组件本地**识别过的合同（storage/doc_library.db）。
        # 和上面的「合同档案」是两件事：档案 = 已上传到 ContractMind 的；
        # 合同库 = 你在这台机器上打开过、组件筛过并留下结论的。
        layout.addWidget(self._separator())
        lib_head = QHBoxLayout()
        lib_title = QLabel("本机合同库")
        lib_title.setObjectName("section")
        lib_title.setToolTip("组件在本机识别过的合同：打开即识别，结论入库，下次打开直接取用")
        lib_head.addWidget(lib_title, 1)
        self.lb_lib_state = QLabel("—")
        self.lb_lib_state.setObjectName("muted")
        lib_head.addWidget(self.lb_lib_state)
        layout.addLayout(lib_head)

        self.btn_cm_lib = QPushButton("查看本机合同库 ▾")
        self.btn_cm_lib.setObjectName("cm")
        self.btn_cm_lib.setVisible(False)
        self.btn_cm_lib.clicked.connect(self._toggle_lib)
        layout.addWidget(self.btn_cm_lib)

        self.lb_cm_lib = QLabel("")
        self.lb_cm_lib.setObjectName("muted")
        self.lb_cm_lib.setWordWrap(True)
        self.lb_cm_lib.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.lb_cm_lib.setVisible(False)
        layout.addWidget(self.lb_cm_lib)

        self.lb_cm_review = QLabel("")
        self.lb_cm_review.setObjectName("muted")
        self.lb_cm_review.setWordWrap(True)
        self.lb_cm_review.setVisible(False)
        layout.addWidget(self.lb_cm_review)

        # 风险清单（对齐对方 ContractDetailView 的风险条目区）：
        # 折叠起来不占地方，展开后按行列出，并标出"对方有、本地没框出来"的类型
        self.btn_cm_risks = QPushButton("查看风险清单 ▾")
        self.btn_cm_risks.setObjectName("cm")
        self.btn_cm_risks.setVisible(False)
        self.btn_cm_risks.clicked.connect(self._toggle_risks)
        layout.addWidget(self.btn_cm_risks)

        self.lb_cm_risks = QLabel("")
        self.lb_cm_risks.setObjectName("muted")
        self.lb_cm_risks.setWordWrap(True)
        self.lb_cm_risks.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.lb_cm_risks.setVisible(False)
        layout.addWidget(self.lb_cm_risks)

        cm_actions = QGridLayout()
        cm_actions.setSpacing(8)
        self.btn_cm_pull = QPushButton("拉取规则")
        self.btn_cm_archive = QPushButton("归档当前合同")
        self.btn_cm_feedback = QPushButton("回传决策")
        self.btn_cm_report = QPushButton("查看报告")
        self.btn_cm_report_pdf = QPushButton("报告存 PDF")
        self.btn_cm_report_pdf.setToolTip("对方两种格式都有：HTML 直接在浏览器里看，PDF 便于留档")
        for btn in (self.btn_cm_pull, self.btn_cm_archive, self.btn_cm_feedback,
                    self.btn_cm_report, self.btn_cm_report_pdf):
            btn.setObjectName("cm")
        # 两行两列 + 一颗跨列的 PDF：一行四颗会把「归档当前合同」挤到省略号（审计实测 96px→70px）
        cm_actions.addWidget(self.btn_cm_pull, 0, 0)
        cm_actions.addWidget(self.btn_cm_archive, 0, 1)
        cm_actions.addWidget(self.btn_cm_feedback, 1, 0)
        cm_actions.addWidget(self.btn_cm_report, 1, 1)
        cm_actions.addWidget(self.btn_cm_report_pdf, 2, 0, 1, 2)
        layout.addLayout(cm_actions)
        self.btn_cm_pull.clicked.connect(lambda: self.cm_action.emit("pull_rules"))
        self.btn_cm_archive.clicked.connect(lambda: self.cm_action.emit("archive"))
        self.btn_cm_feedback.clicked.connect(lambda: self.cm_action.emit("feedback"))
        self.btn_cm_report.clicked.connect(lambda: self.cm_action.emit("report"))
        self.btn_cm_report_pdf.clicked.connect(lambda: self.cm_action.emit("report_pdf"))
        self.cb_cm_contract.currentIndexChanged.connect(self._on_contract_changed)

    # ------------------------------------------------------------------ 合同档案
    def _on_contract_changed(self, _index: int) -> None:
        self.cm_contract_selected.emit(self.selected_contract_id())

    def selected_contract_id(self) -> int:
        try:
            return int(self.cb_cm_contract.currentData() or 0)
        except Exception:
            return 0

    def set_contract_list(self, items: list[dict]) -> None:
        """刷新合同档案下拉（保留当前选中项；列表内容没变就不动，避免收起用户展开的下拉）。"""
        keep = self.selected_contract_id()
        labels = [self._contract_label(it) for it in items]
        if labels == [self.cb_cm_contract.itemText(i) for i in range(self.cb_cm_contract.count())] \
                and [it.get("id") for it in items] == [self.cb_cm_contract.itemData(i) for i in range(self.cb_cm_contract.count())]:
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
        # 首次填充时 Qt 会自动选中第 0 项，但不发信号；这里补发一次，
        # 让 ControlCenter 的"当前合同"跟下拉里真正显示的保持一致。
        now = self.selected_contract_id()
        if now and now != keep:
            self.cm_contract_selected.emit(now)

    @staticmethod
    def _contract_label(item: dict) -> str:
        name = str(item.get("name") or "").strip() or f"合同 {item.get('id')}"
        if len(name) > 16:
            name = name[:16] + "…"
        status = STATUS_ZH.get(str(item.get("status") or ""), str(item.get("status") or ""))
        risks = item.get("risk_count")
        tail = f" · 风险 {risks}" if risks not in (None, "") else ""
        return f"{name} · {status}{tail}" if status else f"{name}{tail}"

    def _toggle_risks(self) -> None:
        visible = not self.lb_cm_risks.isVisible()
        self.lb_cm_risks.setVisible(visible and bool(self.lb_cm_risks.text()))
        self.btn_cm_risks.setText("收起风险清单 ▴" if visible else "查看风险清单 ▾")
        self.adjustSize()

    def set_contract_risks(self, lines: list[str], header: str = "") -> None:
        """风险清单内容（每行一条）。空清单就把整块收起来。"""
        text = "\n".join(lines)
        self.lb_cm_risks.setText(text)
        has = bool(lines)
        self.btn_cm_risks.setVisible(has)
        if not has:
            self.lb_cm_risks.setVisible(False)
            self.btn_cm_risks.setText("查看风险清单 ▾")
        if header:
            self.lb_cm_review.setText(header)
        self.adjustSize()

    def risks_expanded(self) -> bool:
        return self.lb_cm_risks.isVisible()

    def _toggle_lib(self) -> None:
        visible = not self.lb_cm_lib.isVisible()
        self.lb_cm_lib.setVisible(visible and bool(self.lb_cm_lib.text()))
        self.btn_cm_lib.setText("收起本机合同库 ▴" if visible else "查看本机合同库 ▾")
        self.adjustSize()

    def set_library(self, state: str, lines: list[str], tone: str = "") -> None:
        """本机合同库的状态与内容。内容为空时只显示状态行、不出按钮。"""
        self.lb_lib_state.setText(state)
        colour = {"ok": "#23715A", "warn": "#946200", "off": "#53647A"}.get(tone, "#53647A")
        self.lb_lib_state.setStyleSheet(f"color: {colour};")
        self.lb_cm_lib.setText("\n".join(lines))
        has = bool(lines)
        self.btn_cm_lib.setVisible(has)
        if not has:
            self.lb_cm_lib.setVisible(False)
            self.btn_cm_lib.setText("查看本机合同库 ▾")

    def library_expanded(self) -> bool:
        return self.lb_cm_lib.isVisible()

    def select_contract(self, contract_id: int) -> bool:
        """按 id 选中下拉项（不改动用户当前选择时静默返回 False）。"""
        idx = self.cb_cm_contract.findData(int(contract_id or 0))
        if idx < 0:
            return False
        if idx != self.cb_cm_contract.currentIndex():
            self.cb_cm_contract.setCurrentIndex(idx)      # 触发 cm_contract_selected
        return True

    def set_contract_review(self, text: str, state: str = "") -> None:
        """选中合同的评审/风险摘要（对齐对方 ContractDetailView 的结论区）。"""
        self.lb_cm_review.setText(text)
        colour = {"ok": "#23715A", "warn": "#946200", "off": "#53647A"}.get(state, "#53647A")
        self.lb_cm_review.setStyleSheet(f"color: {colour};")
        self.lb_cm_review.setVisible(bool(text))

    # ------------------------------------------------------------------ ContractMind 状态
    def set_archive_state(self, text: str, tone: str = "off") -> None:
        """归档状态行（检测到的合同 / 上传中 / 已归档 #N / 评审进度）。"""
        self.lb_cm_archive.setText(text)
        colour = {"ok": "#23715A", "warn": "#946200", "busy": "#2457D6",
                  "off": "#53647A"}.get(tone, "#53647A")
        self.lb_cm_archive.setStyleSheet(
            f"color: {colour}; font-size: 11px; font-weight: 600;"
            f" background: #F7F9FE; border: 1px solid #E1E7EF;"
            f" border-radius: 6px; padding: 6px 8px;")

    def set_contractmind_status(self, text: str, detail: str = "", state: str = "") -> None:
        """由 ControlCenter 调用：刷新"连接状态"与明细行。state: ok|warn|off。"""
        self.lb_cm_state.setText(text)
        colour = {"ok": "#23715A", "warn": "#946200", "off": "#53647A"}.get(state, "#53647A")
        self.lb_cm_state.setStyleSheet(f"color: {colour};")
        if detail:
            self.lb_cm_detail.setText(detail)

    def contractmind_credentials(self) -> tuple[str, str]:
        return self.ed_cm_user.text().strip(), self.ed_cm_pwd.text()

    # ------------------------------------------------------------------ 内部
    @staticmethod
    def _separator() -> QFrame:
        line = QFrame()
        line.setObjectName("sep")
        line.setFrameShape(QFrame.HLine)
        return line

    def _toggle_more(self) -> None:
        visible = not self.more.isVisible()
        self.more.setVisible(visible)
        self.btn_more.setText("更多设置 ▴" if visible else "更多设置 ▾")
        self.adjustSize()

    def _emit(self) -> None:
        self.lb_alpha.setText(str(self.sl_alpha.value()))
        self.lb_width.setText(f"{self.sl_width.value() / 2:.1f}")
        self.lb_grace.setText(str(self.sl_grace.value()))
        self.lb_pad.setText(str(self.sl_pad.value()))
        self.lb_poll.setText(str(self.sl_poll.value()))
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
            "hotkey": self.cb_hotkey.currentText(),
            "auto_archive": self.sw_cm_archive.isChecked(),
        }

    def set_status(self, text: str) -> None:
        self.status.setText(text)

    def set_hotkey_result(self, text: str, ok: bool = True) -> None:
        self.lb_hotkey.setText(text)
        self.lb_hotkey.setStyleSheet(f"color: {'#23715A' if ok else '#B42332'};")

    def set_visible_switch(self, on: bool) -> None:
        self.sw_display.blockSignals(True)
        self.sw_display.setChecked(on)
        self.sw_display.blockSignals(False)


# --------------------------------------------------------------------------- 组合入口

def _zh_types(types: list[str], tax) -> list[str]:
    """把 canonical 类型翻成中文名（翻不出来就原样），用于对账行。"""
    out: list[str] = []
    for t in types:
        name = ""
        if tax is not None:
            try:
                name = tax.risk_name_of(t) or ""
            except Exception:
                name = ""
        out.append(name or t)
    return out


class _CmBridge(QObject):
    """把后台线程的状态文本marshal回 GUI 线程（Qt 信号跨线程自动排队）。"""

    status = Signal(str, str, str)
    contracts = Signal(list)
    review = Signal(str, str)
    risks = Signal(list, str)
    select = Signal(int)
    archive = Signal(str, str)


class ControlCenter:
    """把图标、面板、快捷键、覆盖层串起来，并负责持久化。"""

    PANEL_HOTKEY = "Ctrl+Alt+S"      # 打开设置面板的快捷键（找不到图标时的备用入口）

    def __init__(self, overlay_window, settings, settings_path: Path, on_status=None):
        self.window = overlay_window
        self.settings = settings
        self.settings_path = settings_path
        self.on_status = on_status
        self.hidden_once = False

        appearance = settings.appearance
        state = {
            "annotations_visible": getattr(appearance, "annotations_visible", True),
            "hover_cards": getattr(appearance, "hover_cards", True),
            "border_alpha": getattr(appearance, "border_alpha", 110),
            "border_width": getattr(appearance, "border_width", 1.0),
            "hover_grace_ms": getattr(appearance, "hover_grace_ms", 550),
            "hover_pad_y": getattr(appearance, "hover_pad_y", 14),
            "include_images": settings.monitor.include_images,
            "poll_interval_ms": settings.monitor.poll_interval_ms,
            "hotkey": getattr(appearance, "hide_hotkey", "Ctrl+Alt+H"),
            "auto_archive": bool(getattr(self._sync_cfg(), "archive_contracts", False)),
        }
        self.icon = FloatingIcon(enabled=state["annotations_visible"],
                                 exclude_from_capture=bool(getattr(appearance, "exclude_from_capture", True))
                                 and not bool(getattr(appearance, "allow_capture", False)))
        pos = getattr(appearance, "icon_pos", None)
        if pos:
            self.icon.move(int(pos[0]), int(pos[1]))
            self.icon.clamp_to_screen()
        else:
            self.icon.place_default()
        self.icon.clicked.connect(self.toggle_panel)
        self.icon.moved.connect(self._on_icon_moved)

        self.panel = ControlPanel(state, state["hotkey"])
        self.panel.settings_changed.connect(self.apply)
        self.panel.hide_once_requested.connect(self.hide_once)
        self.panel.quit_requested.connect(self._quit)

        # ---------------- ContractMind 同步（组件是它的桌面延伸） ----------------
        # 网络调用一律放后台线程，UI 只通过信号更新；未登录/服务不可达都给提示而不是报错。
        self.cm_sync = None
        self._cm_thread_busy = False
        self._cm_seen: set[str] = set()
        self._cm_contract_id = 0
        # 自动归档中/已提示过的按 key 去重，避免同一步反复发起或刷屏
        self._auto_archiving: set[str] = set()
        # 归档状态行里要显示的文件名（评审进度更新时用）
        self._cm_archive_name = ""
        # 当前文档的指纹（后台结论回来后按它挂到原文上）
        self._current_fingerprint = ""
        # 后台结论已就绪时的回调（由 main() 挂到覆盖层，让它重新定位）
        self.on_remote_ready = None
        try:
            from .contractmind_sync import ContractMindSync

            self.cm_sync = ContractMindSync()
        except Exception as exc:              # 同步模块不可用不影响组件主功能
            print(f"[warn] ContractMind 同步不可用：{type(exc).__name__}: {exc}", flush=True)
        self.panel.cm_login_clicked.connect(self._cm_login)
        self.panel.cm_action.connect(self._cm_action)
        self.panel.cm_contract_selected.connect(self._cm_contract_selected)
        self._cm_bridge = _CmBridge()
        self._cm_bridge.status.connect(self.panel.set_contractmind_status)
        self._cm_bridge.contracts.connect(self.panel.set_contract_list)
        self._cm_bridge.review.connect(self.panel.set_contract_review)
        self._cm_bridge.risks.connect(self.panel.set_contract_risks)
        self._cm_bridge.archive.connect(self.panel.set_archive_state)
        # 选中的切换也只能由 GUI 线程做（后台线程一律走信号，绝不直接读/写控件）
        self._cm_bridge.select.connect(self.panel.select_contract)
        if self.cm_sync is not None:
            self._cm_status_timer = QTimer()
            self._cm_status_timer.timeout.connect(lambda: self._cm_refresh_status(force=False))
            self._cm_status_timer.start(15000)
            QTimer.singleShot(800, lambda: self._cm_refresh_status(force=True))
        # 本机合同库是本地库，独立于 ContractMind 连接，自己按节拍刷新
        self.refresh_library()
        self._lib_timer = QTimer()
        self._lib_timer.timeout.connect(self.refresh_library)
        self._lib_timer.start(10000)

        self.hotkeys = HotkeyManager(int(self.icon.winId()))
        self.panel_hotkeys = HotkeyManager(int(self.icon.winId()))
        self.apply(dict(state), initial=True)
        ok_panel, msg_panel = self.panel_hotkeys.register(self.PANEL_HOTKEY, self.toggle_panel)
        self.panel_hotkey_result = (ok_panel, msg_panel)

    # ------------------------------------------------------------------ 打开即自动归档
    def _sync_cfg(self):
        """拿 `settings.sync`；万一传进来的 settings 是个残缺对象，补一个默认的空壳而不是崩。"""
        cfg = getattr(self.settings, "sync", None)
        if cfg is None:
            cfg = type("SyncCfg", (), {"archive_contracts": False, "enabled": False})()
            try:
                self.settings.sync = cfg
            except Exception:
                pass
        return cfg

    @property
    def auto_archive_on(self) -> bool:
        return bool(getattr(self._sync_cfg(), "archive_contracts", False))

    @staticmethod
    def _rules_version() -> str:
        try:
            from . import rules as rules_mod

            return str(rules_mod.load_rules().version or "")
        except Exception:
            return ""

    def maybe_auto_archive(self, path: str, title: str = "", fingerprint: str = "") -> None:
        """覆盖层在「合同闸门确认是合同」之后调用（每轮都调，所以这里必须**便宜**）。

        不管开关开没开，都先把"检测到哪份合同"显示出来——用户要能看出组件到底发没发现
        新合同、以及为什么没归档（没开开关 / 未登录 / 已归档过）。
        """
        if not path or self.cm_sync is None:
            return
        # 记住"当前这份文档的指纹"：后台评审结论回来后要按它挂到原文上
        if fingerprint:
            self._current_fingerprint = fingerprint
        rules_version = self._rules_version()
        lib = None
        archived = 0
        try:
            from .docscan import FindingLibrary

            lib = FindingLibrary()
            if fingerprint:
                archived = lib.archived_id(fingerprint, rules_version)
        except Exception:
            lib = None

        name = title or Path(path).name
        if archived:
            self._cm_note_once(f"archived:{path}",
                              f"[归档] 已归档过（#{archived}），跳过：{name}")
            self._cm_archive_ui(f"归档：已归档 #{archived}｜{name}", "ok")
            return
        if not self.auto_archive_on:
            self._cm_note_once(f"off:{path}",
                              f"[归档] 检测到合同「{name}」但自动归档开关未开，未上传")
            self._cm_archive_ui(f"归档：检测到合同「{name}」· 待归档（自动归档开关未开）", "warn")
            return
        if not self.cm_sync.logged_in:
            self._cm_note_once(f"need-login:{path}",
                              f"[归档] 检测到合同「{name}」但未登录，未上传"
                              f"（在设置面板里点「登录」即可）")
            self._cm_archive_ui(f"归档：检测到合同「{name}」· 无法归档（未登录）", "warn")
            return
        if path in self._auto_archiving:
            self._cm_archive_ui(f"归档：上传中…｜{name}", "busy")
            return

        self._cm_note_once(f"start:{path}", f"[归档] 检测到新合同「{name}」，开始上传…")
        self._cm_archive_ui(f"归档：检测到新合同「{name}」· 开始归档…", "busy")
        self._auto_archiving.add(path)

        def work() -> None:
            try:
                ok, msg, cid = self.cm_sync.archive_contract(path, review=True)
                if ok and cid:
                    self._cm_remember_contract(cid, path)
                    self._cm_contract_id = int(cid)
                    self._cm_archive_name = name
                    if lib is not None and fingerprint:
                        lib.mark_archived(fingerprint, rules_version, int(cid),
                                          title=title, path=path)
                    print(f"[归档] 已自动归档：{name} → contract_id={cid}", flush=True)
                    self._cm_archive_ui(f"归档：已归档 #{cid}｜{name}　（评审已触发，进度见下）", "ok")
                    try:
                        self._cm_bridge.select.emit(int(cid))
                    except Exception:
                        pass
                    self.refresh_library()
                    self._cm_watch_review(int(cid))
                else:
                    print(f"[归档] 自动归档未完成：{name}｜{msg}", flush=True)
                    self._cm_archive_ui(f"归档：失败｜{name}\n{msg}", "warn")
            finally:
                self._auto_archiving.discard(path)

        threading.Thread(target=work, name="cm-auto-archive", daemon=True).start()

    def _cm_apply_remote_risks(self, contract_id: int) -> int:
        """把对方的评审结论存进合同库，并让覆盖层重新按这些结论去框原文。

        这是用户要的那条链路：**归档 → 后台评估 → 组件把评估结论框到对应原文上并展开说明**。
        """
        if self.cm_sync is None or not contract_id:
            return 0
        fp = self._current_fingerprint
        if not fp:
            print("[后台] 评审完成，但拿不到文档指纹，无法把结论挂到原文上", flush=True)
            return 0
        n = self.cm_sync.fetch_and_store_risks(int(contract_id), fp)
        print(f"[后台] 已接收 ContractMind 评审结论：{n} 条（将按原文定位框选）", flush=True)
        hook = getattr(self, "on_remote_ready", None)
        if callable(hook):
            try:
                hook()
            except Exception as exc:
                print(f"[后台] 通知覆盖层失败：{type(exc).__name__}: {exc}", flush=True)
        return n

    def _cm_note_once(self, key: str, message: str) -> None:
        """同一个 key 只打一行日志：自动归档每轮都会被调用，不能每轮刷屏。"""
        if key in self._cm_seen:
            return
        self._cm_seen.add(key)
        print(message, flush=True)

    def _cm_archive_ui(self, text: str, tone: str) -> None:
        try:
            self._cm_bridge.archive.emit(text, tone)
        except Exception:
            pass

    # ------------------------------------------------------------------ 本机合同库
    def refresh_library(self) -> None:
        """读本机合同库（`storage/doc_library.db`）刷面板。

        这是本地 SQLite，毫秒级，直接在 GUI 线程读；不像 ContractMind 那些要走后台线程。
        """
        try:
            from .docscan import FindingLibrary

            lib = FindingLibrary()
        except Exception as exc:
            self.panel.set_library(f"不可用（{type(exc).__name__}）", [], "off")
            return
        try:
            rows = lib.docs(limit=MAX_LIB_LINES)
            total = lib.count()
        except Exception:
            rows, total = [], 0
        if not lib.ok:
            self.panel.set_library("不可用", [], "off")
            return
        if not rows:
            self.panel.set_library("空（打开一份合同就会自动识别并入库）", [], "off")
            return
        import time as _t

        lines: list[str] = []
        for r in rows:
            when = _t.strftime("%m-%d %H:%M", _t.localtime(r["scanned_at"])) if r["scanned_at"] else "?"
            title = (r["title"] or "未命名")[:26]
            # 每份都标出归档状态：用户要能看出"这份到底传上去没有"
            if r.get("archived_id"):
                arch = f"已归档 #{r['archived_id']}"
            elif self.auto_archive_on:
                arch = "待归档"
            else:
                arch = "未归档"
            lines.append(f"{when}　{title}　{r['hits']} 条　{arch}"
                         + (f"　复用过 {r['reused']} 次" if r["reused"] else ""))
        more = total - len(rows)
        if more > 0:
            lines.append(f"…还有 {more} 份")
        self.panel.set_library(f"{total} 份", lines, "ok")

    # ------------------------------------------------------------------ ContractMind 同步
    def _cm_ui(self, text: str, detail: str = "", state: str = "off") -> None:
        try:
            self._cm_bridge.status.emit(text, detail, state)
        except Exception:
            pass

    def _cm_badge(self, st) -> None:
        """把同步状态同步到悬浮球左下角的小圆点（待回传 + 连接档位）。"""
        tone = "ok" if (st.reachable and st.logged_in) else ("warn" if st.reachable else "off")
        if tone == "off":
            hint = "ContractMind 未连接（组件用本地快照照常工作）"
        elif st.pending_feedback:
            hint = f"ContractMind 已连接 · {st.pending_feedback} 条决策待回传"
        else:
            hint = "ContractMind 已连接 · 无待回传"
        try:
            self.icon.set_sync_badge(st.pending_feedback, tone, hint)
        except Exception:
            pass

    def _cm_refresh_status(self, force: bool = False) -> None:
        if self.cm_sync is None or self._cm_thread_busy:
            return
        self._cm_thread_busy = True

        def work() -> None:
            try:
                # 先用本地加密 token 恢复登录（重启组件不必重新登录，自动归档才无人值守）
                if not getattr(self.cm_sync, "logged_in", False):
                    restore = getattr(self.cm_sync, "restore_session", None)
                    if callable(restore):
                        try:
                            if restore():
                                print(f"[登录] 已用本地令牌自动恢复会话"
                                      f"（{getattr(self.cm_sync, 'username', '') or '?'}）", flush=True)
                        except Exception:
                            pass
                st = self.cm_sync.status(refresh=force)
                if st.standards_count == 0:
                    # 标准条款库是**只读**导出（读对方 seed_data.py），不需要登录也不需要联网；
                    # 首次发现为空就自动补一次，让"参考条文"开箱可用。
                    try:
                        ok_std, _ = self.cm_sync.sync_standards()
                        if ok_std:
                            self.cm_sync._status_cache = None
                            st = self.cm_sync.status(refresh=False)
                    except Exception:
                        pass
                if st.reachable:
                    head, tone = ("已连接" if st.logged_in else "已连接（未登录）"), ("ok" if st.logged_in else "warn")
                else:
                    head, tone = "未连接", "off"
                detail = (f"规则：{st.rule_source} · {st.rule_count} 条 · {st.rule_version[:8]}　"
                          f"理由/建议来源：{'ContractMind' if '快照' in st.taxonomy_source else '本地'}\n"
                          f"标准条款库：{st.standards_count} 条（修改建议的参考条文）\n"
                          f"待回传：{st.pending_feedback} 条"
                          + (f"　合同档案：{st.contracts} 份" if st.contracts >= 0 else ""))
                extra = getattr(st, "extra", {}) or {}
                if extra.get("server"):
                    detail += f"\n服务端：{extra['server']}"
                # 「打开即自动归档」开着却没登录 = 这个功能等于没开，必须在面板上说出来
                if self.auto_archive_on and not st.logged_in:
                    detail += "\n⚠ 打开即自动归档：已开启但**未登录**，无法归档——请点「登录」"
                    tone = "warn"
                elif self.auto_archive_on:
                    detail += "\n打开即自动归档：已开启（同一份只归档一次）"
                if not st.reachable:
                    # 换成别人的电脑后最常见的两种情况：后端没起、端口不是 8000。
                    # 所以这里把地址和两条具体动作写出来，而不是只说"未连接"。
                    try:
                        base_url = self._sync_cfg().contractmind_base_url
                    except Exception:
                        base_url = "http://127.0.0.1:8000/api/v1"
                    detail += (f"\n⚠ 连不上 ContractMind 后端：{base_url}"
                               f"\n   ① 先启动它（uvicorn 监听 127.0.0.1:8000）"
                               f"\n   ② 端口不同就改 storage\\settings.json 的 sync.contractmind_base_url")
                    tone = "warn"
                self._cm_ui(head, detail, tone)
                self._cm_badge(st)
                if st.logged_in:
                    self._cm_load_contracts()
            finally:
                self._cm_thread_busy = False

        threading.Thread(target=work, name="cm-status", daemon=True).start()

    # ------------------------------------------------------------------ 合同档案 / 评审摘要
    def _cm_load_contracts(self) -> None:
        """后台取最近合同档案 → 下拉列表（对齐对方 ContractsView）。

        注意：这个方法在**工作线程**里跑，所以只读 `self._cm_contract_id` 这类普通属性，
        绝不碰 Qt 控件（读控件要选中的话，就是跨线程访问 GUI，真机上会偶发崩）。
        """
        if self.cm_sync is None:
            return
        try:
            items = self.cm_sync.contracts_overview(limit=8)
        except Exception:
            items = []
        try:
            self._cm_bridge.contracts.emit(items)
        except Exception:
            return
        # 选中优先级：用户在本次会话里选过的 → 上次归档记录
        current = self._cm_contract_id or self._cm_last_contract_id()
        ids = {int(it.get("id") or 0) for it in items}
        if current and current in ids and current != self._cm_contract_id:
            self._cm_contract_id = int(current)
            try:
                self._cm_bridge.select.emit(int(current))
            except Exception:
                pass
        if current:
            self._cm_contract_id = int(current)
            self._cm_load_review(current)

    def _cm_contract_selected(self, contract_id: int) -> None:
        self._cm_contract_id = int(contract_id or 0)
        if self._cm_contract_id:
            self._cm_load_review(self._cm_contract_id)
        else:
            self._cm_bridge.review.emit("", "off")

    def _cm_load_review(self, contract_id: int) -> None:
        """后台取该合同的评审进度 + 风险等级分布 → 面板摘要行。"""
        if self.cm_sync is None or not contract_id:
            return

        def work() -> None:
            try:
                summary = self.cm_sync.contract_summary(int(contract_id))
            except Exception:
                summary = {}
            if not summary:
                self._cm_bridge.review.emit("", "off")
                return
            status = (STATUS_ZH.get(str(summary.get("status") or ""), str(summary.get("status") or ""))
                      or STATUS_ZH.get(str(summary.get("task_status") or ""),
                                       str(summary.get("task_status") or "")))
            levels = summary.get("levels") or {}
            order = ("HIGH", "MEDIUM", "LOW")
            zh = {"HIGH": "高", "MEDIUM": "中", "LOW": "低"}
            parts = [f"{zh.get(k, k)} {levels[k]}" for k in order if levels.get(k)]
            parts += [f"{k} {v}" for k, v in levels.items() if k not in order]
            total = summary.get("total", 0)
            text = f"评审：{status or '进行中'}　风险 {total} 条"
            if parts:
                text += "（" + " / ".join(parts) + "）"
            progress = summary.get("progress")
            if isinstance(progress, int) and 0 < progress < 100 and str(summary.get("stage") or ""):
                text += f"　{progress}% {summary['stage']}"
            done = str(summary.get("status") or "").upper() == "COMPLETED"
            self._cm_bridge.review.emit(text, "ok" if done else "warn")
            self._cm_load_risks(int(contract_id))

        threading.Thread(target=work, name="cm-review", daemon=True).start()

    def _cm_load_risks(self, contract_id: int) -> None:
        """后台取该合同的风险清单，并与本地清单对账 → 面板可展开的列表。"""
        if self.cm_sync is None or not contract_id:
            return

        def work() -> None:
            try:
                risks = self.cm_sync.contract_risks(int(contract_id), limit=20)
            except Exception:
                risks = []
            try:
                # 缺失条款也是"对方筛出来的东西"，跟风险条目并列显示
                risks = [*risks, *self.cm_sync.missing_clauses(int(contract_id), limit=20)]
            except Exception:
                pass
            if not risks:
                self._cm_bridge.risks.emit([], "")
                return
            try:
                rec = self.cm_sync.reconcile(int(contract_id))
            except Exception:
                rec = {}
            zh = {"HIGH": "高", "MEDIUM": "中", "LOW": "低"}
            missing = set(rec.get("missing_local") or [])
            try:
                from . import taxonomy as tax
            except Exception:
                tax = None
            lines: list[str] = []
            shown = risks[:MAX_RISK_LINES]
            for r in shown:
                level = zh.get(str(r.get("risk_level") or ""), str(r.get("risk_level") or "?"))
                name = str(r.get("risk_name") or "") or str(r.get("risk_type") or "")
                if tax is not None and not r.get("risk_name"):
                    name = tax.risk_name_of(str(r.get("canonical") or "")) or name
                clause = str(r.get("clause_number") or "").strip()
                suffix = "（缺失条款）" if str(r.get("kind") or "") == "missing" else (
                    f"（{clause}）" if clause else "")
                # 标记两态，避免圆点被当成"等级符号"：✓ = 本地也框出来了；＋ = 对方有、本地没框出
                mark = "＋" if (r.get("canonical") and r["canonical"] in missing) else "✓"
                lines.append(f"{mark} {level}　{name}{suffix}")
            if len(risks) > len(shown):
                lines.append(f"…还有 {len(risks) - len(shown)} 条（点『查看报告』看全部）")
            if rec.get("missing_local"):
                lines.append("")
                lines.append("＋ 对方有、本地未框出 " + str(len(rec["missing_local"])) + " 类："
                             + "、".join(_zh_types(rec["missing_local"], tax)))
            if rec.get("extra_local"):
                lines.append("－ 本地有、对方未提 " + str(len(rec["extra_local"])) + " 类："
                             + "、".join(_zh_types(rec["extra_local"], tax)))
            self._cm_bridge.risks.emit(lines, "")

        threading.Thread(target=work, name="cm-risks", daemon=True).start()

    def _cm_login(self) -> None:
        user, pwd = self.panel.contractmind_credentials()
        if not user or not pwd:
            self._cm_ui("未登录", "请先填写 ContractMind 账号与密码（密码只存内存，不落盘）", "warn")
            return
        if self.cm_sync is None:
            self._cm_ui("不可用", "同步模块未加载", "off")
            return
        self._cm_ui("登录中…", "", "warn")

        def work() -> None:
            ok, msg = self.cm_sync.login(user, pwd)
            self._cm_ui("已登录" if ok else "登录失败", msg, "ok" if ok else "warn")
            if ok:
                self._cm_refresh_status(force=True)

        threading.Thread(target=work, name="cm-login", daemon=True).start()

    def _cm_action(self, action: str) -> None:
        if self.cm_sync is None:
            self._cm_ui("不可用", "同步模块未加载", "off")
            return
        user, pwd = self.panel.contractmind_credentials()
        # 在这里（GUI 线程）把"下拉里选的是哪一份"落到普通属性上，后台线程只读属性
        try:
            picked = int(self.panel.selected_contract_id() or 0)
            if picked:
                self._cm_contract_id = picked
        except Exception:
            pass

        def work() -> None:
            try:
                if action == "pull_rules":
                    self._cm_ui("拉取规则中…", "", "warn")
                    ok, msg = self.cm_sync.pull_rules(user, pwd)
                    self._cm_ui("规则已更新" if ok else "拉取未完成", msg, "ok" if ok else "warn")
                elif action == "archive":
                    self._cm_ui("归档中…", "上传当前合同并触发 ContractMind 评审", "warn")
                    path = self._cm_current_document()
                    self._cm_archive_ui(f"归档：手动归档中…｜{Path(path).name}", "busy")
                    ok, msg, cid = self.cm_sync.archive_contract(path, review=True)
                    if ok and cid:
                        self._cm_remember_contract(cid, path)
                        self._cm_contract_id = int(cid)
                        self._cm_archive_name = Path(path).name
                        # 手动归档也要写归档标记，否则同一份之后会被自动归档再传一遍
                        self._cm_mark_archived(path, int(cid), Path(path).name)
                        self._cm_archive_ui(
                            f"归档：已归档 #{cid}｜{Path(path).name}　（评审已触发）", "ok")
                        self.refresh_library()
                        self._cm_watch_review(int(cid))
                    self._cm_ui("已归档" if ok else "归档未完成", msg, "ok" if ok else "warn")
                elif action == "feedback":
                    self._cm_ui("回传中…", "", "warn")
                    ok, fail, msg = self.cm_sync.push_feedback()
                    self._cm_ui("回传完成" if fail == 0 and ok else "回传部分完成", msg,
                                "ok" if fail == 0 and ok else "warn")
                elif action in ("report", "report_pdf"):
                    cid = self._cm_effective_contract_id()
                    if not cid:
                        self._cm_ui("暂无报告", "请先『归档当前合同』并等评审完成", "warn")
                    else:
                        # 对方两种格式都有：HTML 直接在浏览器里看（默认），PDF 便于留档
                        want_pdf = action == "report_pdf"
                        url = (self.cm_sync.report_pdf_url(cid) if want_pdf
                               else self.cm_sync.report_html_url(cid))
                        self._cm_ui(f"已打开评审报告（{'PDF' if want_pdf else 'HTML'}）",
                                    f"合同 {cid}　{url}", "ok")
                        try:
                            import webbrowser
                            webbrowser.open(url)
                        except Exception:
                            pass
                self._cm_refresh_status(force=True)
            except Exception as exc:
                self._cm_ui("操作失败", f"{type(exc).__name__}: {exc}", "warn")

        threading.Thread(target=work, name=f"cm-{action}", daemon=True).start()

    def _cm_current_document(self) -> str:
        """当前要归档的文件：优先取文档解析器认出的路径，退回内置示例。"""
        for attr in ("last_document_ref", "_last_document_ref"):
            try:
                ref = getattr(self.window, attr, None)
                if ref is not None and getattr(ref, "path", ""):
                    return str(ref.path)
            except Exception:
                continue
        return str(Path(__file__).resolve().parent.parent / "samples" / "示例合同-风险演示.docx")

    def _cm_effective_contract_id(self) -> int:
        """当前要看的合同：本次会话选中的 → 上次归档记录。

        只读普通属性——调用点在后台线程里，不能读 Qt 控件。
        控件上的选择由 `_cm_contract_selected`（GUI 线程槽）同步进 `_cm_contract_id`。
        """
        return int(self._cm_contract_id or self._cm_last_contract_id() or 0)

    def _cm_watch_review(self, contract_id: int, tries: int = 6, delay_s: float = 5.0) -> None:
        """归档后追几轮评审进度（对方评审是异步任务），完成或到底就停。"""

        def work() -> None:
            for _ in range(max(1, tries)):
                try:
                    summary = self.cm_sync.contract_summary(contract_id) if self.cm_sync else {}
                except Exception:
                    summary = {}
                if not summary:
                    return
                status = str(summary.get("status") or "").upper()
                task_status = str(summary.get("task_status") or "").upper()
                levels = summary.get("levels") or {}
                zh = {"HIGH": "高", "MEDIUM": "中", "LOW": "低"}
                parts = [f"{zh[k]} {levels[k]}" for k in ("HIGH", "MEDIUM", "LOW") if levels.get(k)]
                label = STATUS_ZH.get(status, status) or STATUS_ZH.get(task_status, task_status) or "进行中"
                text = (f"评审：{label}　风险 {summary.get('total', 0)} 条"
                        + ("（" + " / ".join(parts) + "）" if parts else ""))
                self._cm_bridge.review.emit(text, "ok" if status == "COMPLETED" else "warn")
                # 归档状态行同步显示"归档到哪一步了"：上传完成 → 评审中 N% → 评审完成
                progress = summary.get("progress")
                name = getattr(self, "_cm_archive_name", "") or ""
                if status == "COMPLETED":
                    self._cm_archive_ui(
                        f"归档：已归档 #{contract_id}｜{name}　评审完成"
                        f"（风险 {summary.get('total', 0)} 条"
                        + ("、" + " / ".join(parts) if parts else "") + "）", "ok")
                else:
                    pct = f" {progress}%" if isinstance(progress, int) and 0 <= progress < 100 else ""
                    self._cm_archive_ui(
                        f"归档：已归档 #{contract_id}｜{name}　评审中{pct}（{label}）", "busy")
                if status in ("COMPLETED", "FAILED") or task_status in ("COMPLETED", "FAILED"):
                    # 评审完成 → 把对方的结论按文档指纹存下来，并通知覆盖层改用后台结论框原文
                    if status == "COMPLETED":
                        self._cm_apply_remote_risks(int(contract_id))
                    self._cm_load_contracts()
                    return
                time.sleep(delay_s)
            if self.cm_sync:
                try:
                    self.cm_sync.build_risk_map(contract_id)
                except Exception:
                    pass

        threading.Thread(target=work, name="cm-watch", daemon=True).start()

    def _cm_last_contract_id(self) -> int:
        try:
            data = json.loads((config.STORAGE_DIR / "qa" / "last_contract.json").read_text(encoding="utf-8"))
            return int(data.get("contract_id") or 0)
        except Exception:
            return 0

    def _cm_mark_archived(self, path: str, contract_id: int, title: str = "") -> None:
        """给"刚刚成功归档的这份"打上归档标记：算出它的文档指纹并写进合同库。

        手动归档和自动归档共用这条路径——否则手动传过的文档没有标记，
        下次打开会被自动归档**再传一遍**（真发生过：示例合同被传了两次）。
        """
        try:
            import hashlib

            from .docscan import FindingLibrary
            from .document import DocumentResolver

            text = DocumentResolver.read_file_text(Path(path))
            if not text:
                return
            norm = "".join(text.split())
            if len(norm) < 40:
                return
            fp = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]
            FindingLibrary().mark_archived(fp, self._rules_version(), int(contract_id),
                                           title=title, path=str(path))
        except Exception:
            pass

    def _cm_remember_contract(self, contract_id: int, path: str) -> None:
        """记下最近归档的合同，供『回传决策』建立 risk_id 映射与『查看报告』使用。"""
        target = getattr(self, "last_contract_path", None) or (
            config.STORAGE_DIR / "qa" / "last_contract.json")
        try:
            target = Path(target)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(
                {"contract_id": int(contract_id), "path": str(path),
                 "at": time.strftime("%Y-%m-%d %H:%M:%S")},
                ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        try:
            self.cm_sync.build_risk_map(int(contract_id))
        except Exception:
            pass

    # ------------------------------------------------------------------ 启动提示
    def show_startup_toast(self, seconds: float = 6.0) -> None:
        """在图标旁边弹一条很短的提示，告诉用户"设置入口在这里"（随后自动消失）。"""
        toast = QWidget()
        toast.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool | Qt.WindowDoesNotAcceptFocus
        )
        toast.setAttribute(Qt.WA_ShowWithoutActivating, True)
        toast.setStyleSheet(
            "background:#2457D6; color:#FFFFFF; border-radius:8px; padding:8px 12px;"
            " font-family:'Microsoft YaHei'; font-size:12px;"
        )
        label = QLabel("ContractSentinel 已启动 · 点这里打开设置（或按 Ctrl+Alt+S）", toast)
        lay = QHBoxLayout(toast)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.addWidget(label)
        toast.adjustSize()
        toast.move(max(8, self.icon.x() - toast.width() - 12), self.icon.y())
        toast.show()
        try:
            hwnd = int(toast.winId())
            user32.SetWindowDisplayAffinity(ctypes.c_void_p(hwnd), WDA_EXCLUDEFROMCAPTURE)
        except Exception:
            pass
        QTimer.singleShot(int(seconds * 1000), toast.close)

    # ------------------------------------------------------------------ 行为
    def _place_panel(self) -> None:
        """把面板整个放进当前屏幕可用区域。

        面板高度是随内容变的（展开「更多设置」/ 风险清单 / 合同库都会变高）。
        注意要**量两次**：刚 setVisible 过的控件，第一次 adjustSize 拿到的还是旧高度，
        于是按旧高度算出的 y 会让面板底部顶出屏幕（实测 1142px 的面板被放到 y=314）。
        """
        screen = QGuiApplication.primaryScreen().availableGeometry()
        for _ in range(2):
            self.panel.adjustSize()
            QApplication.processEvents()
        w, h = self.panel.width(), self.panel.height()
        x = max(screen.left() + 8, min(self.icon.x() - w - 10, screen.right() - w - 8))
        y = min(self.icon.y(), screen.bottom() - h - 8)
        y = max(screen.top() + 8, y)
        self.panel.move(int(x), int(y))
        if h > screen.height() - 16:
            print(f"[warn] 面板高 {h}px，超过屏幕可用高度 {screen.height()}px，底部可能被截断"
                  f"（可收起风险清单/合同库）", flush=True)

    def show(self) -> None:
        self.icon.show()
        self._place_panel()
        self.show_startup_toast()

    def toggle_panel(self) -> None:
        if self.panel.isVisible():
            self.panel.hide()
        else:
            self._place_panel()
            self.panel.show()
            self.panel.raise_()
            self.panel.activateWindow()

    def hide_once(self) -> None:
        """临时关闭本次显示（快捷键/按钮）；再按一次恢复。"""
        self.hidden_once = not self.hidden_once
        self._sync_visibility()
        label = "已临时隐藏本次显示" if self.hidden_once else "已恢复显示"
        self.panel.set_status(f"状态：{label} · 命中 {getattr(self.icon, 'badge', 0)} 条")
        if self.on_status:
            self.on_status(label)

    def apply(self, values: dict, initial: bool = False) -> None:
        appearance = self.settings.appearance
        appearance.annotations_visible = bool(values.get("annotations_visible", True))
        appearance.keyword_marks = bool(values.get("keyword_marks", False))
        appearance.hover_cards = bool(values.get("hover_cards", True))
        appearance.border_alpha = int(values.get("border_alpha", 110))
        appearance.border_width = float(values.get("border_width", 1.0))
        appearance.hover_grace_ms = int(values.get("hover_grace_ms", 550))
        appearance.hover_pad_y = int(values.get("hover_pad_y", 14))
        appearance.hover_pad_x = int(values.get("hover_pad_x", 12))
        settings_monitor = self.settings.monitor
        settings_monitor.include_images = bool(values.get("include_images", False))
        settings_monitor.poll_interval_ms = int(values.get("poll_interval_ms", 400))
        hotkey = str(values.get("hotkey", "") or "")
        if hotkey != getattr(appearance, "hide_hotkey", ""):
            appearance.hide_hotkey = hotkey
        # 打开即自动归档（默认关）：写进 sync.archive_contracts 持久化
        if "auto_archive" in values:
            sync_cfg = self._sync_cfg()
            sync_cfg.archive_contracts = bool(values.get("auto_archive"))
            if not initial:
                state = "开" if sync_cfg.archive_contracts else "关"
                print(f"[归档] 打开合同即自动归档：{state}", flush=True)

        # 应用到覆盖层
        self.window.border_alpha = appearance.border_alpha
        self.window.hover_alpha = max(appearance.border_alpha, 200)
        self.window.border_width = appearance.border_width
        self.window.hover_grace_ms = appearance.hover_grace_ms
        self.window.hover_pad_y = appearance.hover_pad_y
        self.window.hover_pad_x = appearance.hover_pad_x
        self.window.hover_cards = appearance.hover_cards
        self.window.keyword_marks = bool(getattr(appearance, "keyword_marks", False))
        self.icon.set_annotations_on(appearance.annotations_visible)

        ok, msg = self.hotkeys.register(hotkey, self.hide_once) if hotkey else (False, "未设置快捷键")
        self.panel.set_hotkey_result(msg, ok)
        self._sync_visibility()
        if not initial:
            self.save()

    def _sync_visibility(self) -> None:
        visible = bool(self.settings.appearance.annotations_visible) and not self.hidden_once
        self.window.set_enabled(visible)
        self.panel.set_visible_switch(bool(self.settings.appearance.annotations_visible))

    def set_badge(self, count: int, status_text: str = "") -> None:
        self.icon.set_badge(count)
        if status_text:
            self.panel.set_status(f"状态：{status_text} · 命中 {count} 条")

    def _on_icon_moved(self, x: int, y: int) -> None:
        self.settings.appearance.icon_pos = (x, y)
        self.save()

    def _quit(self) -> None:
        self.hotkeys.unregister()
        QApplication.instance().quit()

    def save(self) -> None:
        try:
            self.settings.save(self.settings_path)
        except Exception:
            pass
