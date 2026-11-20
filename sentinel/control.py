"""悬浮控件：桌面小图标 + 设置/调试面板 + 全局快捷键（参考豆包的浮动入口）。

三块：
  * `FloatingIcon`  —— 屏幕上的液态玻璃灵动岛，可拖动，单击展开面板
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

from PySide6.QtCore import QAbstractNativeEventFilter, QObject, QPoint, QRect, QRectF, QThread, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QGuiApplication, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

import win32con
import win32gui

from . import config
from . import winapi
from .panel import (  # 设置弹窗（设计 token + 控件 + 面板）都在 panel.py
    DEFAULT_HIDE_HOTKEY,
    DEFAULT_RESCAN_HOTKEY,
    PANEL_MAX_HEIGHT,
    PANEL_MAX_HEIGHT_EXPANDED,
    PANEL_QSS,
    PRESET_HOTKEYS,
    ControlPanel,
)

user32 = ctypes.WinDLL("user32", use_last_error=True)
WDA_EXCLUDEFROMCAPTURE = 0x00000011
WM_HOTKEY = 0x0312

MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN = 0x0001, 0x0002, 0x0004, 0x0008
MOD_NOREPEAT = 0x4000

VK_NAMES: dict[str, int] = {f"F{i}": 0x6F + i for i in range(1, 13)}
VK_NAMES.update({chr(c): c for c in range(ord("A"), ord("Z") + 1)})
VK_NAMES.update({str(d): ord(str(d)) for d in range(10)})
VK_NAMES.update({"Space": 0x20, "Tab": 0x09, "Esc": 0x1B, "Insert": 0x2D, "Home": 0x24, "End": 0x23})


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
    """全局快捷键：注册后由 Windows 发 WM_HOTKEY，Qt 原生事件过滤里接住。

    一台机器上会注册多个（临时隐藏 / 打开面板 / 立即重新框选），所以每个实例带自己的
    `hotkey_id`：注册和解绑都用它，事件过滤也按 `wParam` 认领，避免互相抢。
    """

    def __init__(self, hwnd: int, hotkey_id: int = 1):
        super().__init__()
        self.hwnd = hwnd
        self.hotkey_id = int(hotkey_id)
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
        ok = bool(user32.RegisterHotKey(wt.HWND(self.hwnd), self.hotkey_id, mods, vk))
        if not ok:
            return False, f"注册失败（可能已被别的程序占用）：{text}"
        self.current = text
        self.registered = True
        self.callback = callback
        return True, f"已注册：{text}"

    def unregister(self) -> None:
        if self.registered:
            user32.UnregisterHotKey(wt.HWND(self.hwnd), self.hotkey_id)
            self.registered = False
            self.callback = None

    def nativeEventFilter(self, event_type, message):  # noqa: N802
        if event_type in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            try:
                msg = ctypes.cast(int(message), ctypes.POINTER(wt.MSG)).contents
            except Exception:
                return False, 0
            if msg.message == WM_HOTKEY and self.callback is not None:
                if int(getattr(msg, "wParam", self.hotkey_id) or 0) != self.hotkey_id:
                    return False, 0                   # 不是发给我的那条，交给别人
                self.callback()
                return True, 0
        return False, 0


# --------------------------------------------------------------------------- 悬浮图标

class FloatingIcon(QWidget):
    """悬浮「灵动岛」—— 液态玻璃（Liquid Glass）材质。单击展开/收起设置面板。

    材质（Apple Liquid Glass 语言 × skills/apple-design 的 17 条）：
      * 底色是**半透明深海军蓝玻璃**（上亮下暗，光能穿过去，桌面在岛背后若隐若现）；
      * 顶部一条 1px **specular 高光边**（光打在玻璃上缘）= 材质的标志；
      * 下缘暗内阴影 = 玻璃厚度；底部柔投影，面越大投影越厚（§12 材质与层次）。
      * 若 DWM 合成可用则再叠一层真 blur-behind：胶囊背后的桌面被真正模糊。
    内容（克制 + 活力，§12 vibrancy）：
      * 安静：小玻璃胶囊（盾牌 + 状态点）；
      * 有命中/待回传：胶囊**弹簧伸长**，白 95% 文字「N 条风险」+ 半透明琥珀「回传 N」
        小胶囊（颜色只给实心层，玻璃面上不堆饱和色）；
      * 字体 Segoe UI DemiBold（规范里的系统字体），不用雅黑粗体。
    动效（§1/§3/§4/§5）：真弹簧（damping 1.0 / response 0.38s，60fps 积分）——
      随时可打断，重目标从当前值+当前速度继续，无跳变无「墙」；按压**即时**变暗（§1）。
    交互与原来一致：左键单击开设置、左键拖动换位置、F8 临时隐藏、F9 重新框选；位置仍由你决定。
    """

    clicked = Signal()
    moved = Signal(int, int)
    dragged = Signal()   # 拖动中每帧发（面板跟随）
    open_settings_page = Signal()   # 右键菜单 → 设置页（2026-11-11：独立窗口）
    open_panel = Signal()           # 右键菜单 → 打开面板
    quit_requested = Signal()       # 右键菜单 → 退出

    SIZE = 44                 # 胶囊高度（宽度由弹簧驱动伸缩）
    WIDTH_IDLE = 92           # 安静态：盾牌 + 状态点
    WIDTH_MAX = 340
    MARGIN = 6
    DRAG_THRESHOLD = 4
    PANEL_HOTKEY = "Ctrl+Alt+S"      # 打开设置面板的快捷键（找不到图标时的备用入口）

    # 液态玻璃：半透明深海军蓝（ContractMind 头版同族），上亮下暗
    GLASS_TOP = (19, 26, 40)      # 玻璃上缘（亮一点，接高光）
    GLASS_BOTTOM = (9, 12, 20)    # 玻璃下缘（沉一点，厚度感）
    ALPHA_TOP = 178
    ALPHA_BOTTOM = 138
    # 弹簧（§4：Apple 用 damping + response，不用质量/刚度/阻尼三元组）
    SPRING_RESPONSE = 0.38        # 秒；response 越小越脆生。Apple 默认档 0.3–0.4
    SPRING_DAMPING = 1.0          # 临界阻尼，无过冲——岛是 UI 不是物理玩具

    def __init__(self, enabled: bool = True, exclude_from_capture: bool = True, parent=None):
        super().__init__(parent)
        self.exclude_from_capture = exclude_from_capture
        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool | Qt.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.annotations_on = enabled
        self.badge = 0                 # 本屏命中数（岛展开后的白色文字）
        self.sync_badge = 0            # 待回传条数（岛展开后的琥珀胶囊）
        self.sync_state = "off"        # off / warn / ok，安静态右侧状态点
        self.agent_state = "IDLE"      # agent 状态（docs/18）：IDLE / MONITORING / ANALYZING / DECIDING / SYNCING
        self._sync_hint = "ContractMind 未连接"
        self._hit_hint = ""
        self._drag_origin: QPoint | None = None
        self._press_pos: QPoint | None = None
        self._virtual_bounds: QRect | None = None   # 虚拟桌面范围（逻辑像素），跨屏夹取用
        self._hover = False
        self._pressed = False
        self._w = float(self.WIDTH_IDLE)     # 弹簧状态量：位置（当前宽度）
        self._w_vel = 0.0                       # 弹簧状态量：速度（px/s）
        self._w_target = float(self.WIDTH_IDLE)
        self._anim = None               # QTimer 60fps 积分器
        self.setFixedSize(self.WIDTH_IDLE, self.SIZE)
        self.setToolTip("ContractSentinel · 单击打开设置")
        self.setMouseTracking(True)

    # ------------------------------------------------------------------ 位置
    def set_virtual_bounds(self, rect) -> None:
        """设置虚拟桌面范围（逻辑像素，来自 DisplayManager.virtual_bounds）。
        2026-11-11 跨屏修复：夹取用这个范围而不是只第一屏——岛可以拖到任何屏幕，
        不会再被夹回第一屏右缘、拖不过去。"""
        try:
            self._virtual_bounds = QRect(int(rect.x()), int(rect.y()),
                                         int(rect.width()), int(rect.height()))
        except Exception:
            self._virtual_bounds = None

    def _clamp_bounds(self) -> QRect:
        """夹取范围：优先虚拟桌面；没设过时退回所有屏幕的并集（至少不锁死第一屏）。"""
        if self._virtual_bounds is not None and self._virtual_bounds.width() > 0:
            return self._virtual_bounds
        vb = None
        for s in QGuiApplication.screens():
            g = s.availableGeometry()
            vb = g if vb is None else vb.united(g)
        return vb if vb is not None else QGuiApplication.primaryScreen().availableGeometry()

    def place_default(self) -> None:
        screen = QGuiApplication.primaryScreen().availableGeometry()
        self.move(screen.right() - self.width() - 24, screen.top() + int(screen.height() * 0.42))

    def clamp_to_screen(self) -> None:
        vb = self._clamp_bounds()
        x = min(max(self.x(), vb.left()), vb.right() - self.width())
        y = min(max(self.y(), vb.top()), vb.bottom() - self.SIZE)
        self.move(x, y)

    # ------------------------------------------------------------------ 状态
    def set_annotations_on(self, on: bool) -> None:
        self.annotations_on = on
        self._relayout()
        self.update()
    # ------------------------------------------------------------------ 液态玻璃材质（DWM blur-behind，尽力而为）
    def _enable_blur_behind(self) -> None:
        """把整个客户区交给 DWM 做背景模糊：胶囊背后的桌面真的虚化。失败也无妨——
        半透明底已经提供了玻璃感。"""
        try:
            hwnd = int(self.winId())
            class _Margins(ctypes.Structure):
                _fields_ = [(f, ctypes.c_int) for f in (
                    "cxLeftWindow", "cxRightWindow", "cyTopWindow", "cyBottomWindow")]
            ctypes.WinDLL("dwmapi").DwmExtendFrameIntoClientArea(
                ctypes.c_void_p(hwnd), _Margins(-1, -1, -1, -1))
        except Exception:
            pass

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._enable_blur_behind()
        if not self.exclude_from_capture:
            return                          # 允许被截图（远程/串流观看时必须）
        hwnd = int(self.winId())
        try:
            user32.SetWindowDisplayAffinity(ctypes.c_void_p(hwnd), WDA_EXCLUDEFROMCAPTURE)
        except Exception:
            pass

    # ------------------------------------------------------------------ 弹簧（§3 可打断 / §5 速度交接）
    @staticmethod
    def _island_font():
        # §15：优先平台系统字体（Windows = Segoe UI），DemiBold 做层级不靠粗黑
        f = QFont("Segoe UI", 10, QFont.DemiBold)
        return f

    @staticmethod
    def _adv(fm, s: str) -> int:
        """文本宽度：取「Segoe UI 度量」与「中文字体度量」的较大者。

        2026-11-19（用户截图「3 条风」被切掉最后一个字）：Segoe UI 没有 CJK 字形，
        Qt 的 QFontMetrics 对中文回退字体会低估宽度（实测按它算出的岛宽 92 放不下
        「3 条风险」），胶囊被固定成安静态宽度后右侧文字直接被裁掉。
        用中文字体再量一次取最大值，宽度宁可多几像素也不裁字。
        """
        from PySide6.QtGui import QFontMetrics
        a = int(fm.horizontalAdvance(s))
        try:
            b = int(QFontMetrics(QFont("Microsoft YaHei", 10, QFont.DemiBold)).horizontalAdvance(s))
        except Exception:
            b = 0
        return max(a, b)

    def _target_width(self) -> int:
        from PySide6.QtGui import QFontMetrics
        fm = QFontMetrics(self._island_font())
        adv = (lambda s: self._adv(fm, s))
        w = 14 + 15 + 10                       # 左内距 + 盾牌 + 间隔
        if self.badge:
            w += 6 + 8 + adv(f"{min(99, self.badge)} 条风险") + 10
        if self.sync_badge and self.sync_state != "off":
            w += 10 + 14 + adv(f"{min(99, self.sync_badge)}") + 14
        if not self.badge and not self.sync_badge and self.sync_state != "off":
            w += 8 + 14
        w += 16                                # 右内距
        return max(self.WIDTH_IDLE, min(self.WIDTH_MAX, int(w)))

    def _relayout(self, animate: bool = True) -> None:
        """内容变了 → 改弹簧目标。位置与速度**保持**（从当前呈现值重目标，§3）。"""
        if not QThread.currentThread().isMainThread():
            QTimer.singleShot(0, lambda: self._relayout(animate))
            return
        self._w_target = float(self._target_width())
        # 2026-11-19（用户截图「3 条风」被裁）：变宽**立即**生效，不走弹簧。
        # 实测事件循环被同步定时器/重绘占满时，16ms 的弹簧积分器会饿死 → 窗口仍停在安静态
        # 宽度，而 update() 已经按新文案重画 → 文字被窗口右缘裁掉。收窄仍走弹簧（有回弹感）。
        if abs(self._w_target - self._w) > 2:
            # 2026-11-19（用户报「没命中时不回到小岛样子」）：宽度变化一律立即生效。
            # 弹簧积分器在事件循环繁忙时会饿死 → 岛停在旧宽度（放大后收不回去 / 文字被裁）。
            self._w, self._w_vel = self._w_target, 0.0
            self._set_w(int(round(self._w)))
            return
        ok = True
        try:
            from .panel import animations_enabled
            ok = animate and animations_enabled()
        except Exception:
            ok = animate
        if not ok:
            self._w, self._w_vel = self._w_target, 0.0
            self._set_w(int(self._w))
            return
        if self._anim is None:
            self._anim = QTimer(self)
            self._anim.setInterval(16)         # ~60fps，显示器同步感（§11）
            self._anim.timeout.connect(self._anim_step)
        self._anim.start()

    def _anim_step(self) -> None:
        # 二阶弹簧：a = w0²(T−x) − 2·w0·v，ζ=1（临界阻尼，Apple UI 默认档）
        w0 = 2.0 * 3.141592653589793 / self.SPRING_RESPONSE
        dt = 0.016
        a = w0 * w0 * (self._w_target - self._w) - 2.0 * w0 * self._w_vel
        self._w_vel += a * dt
        self._w += self._w_vel * dt
        if abs(self._w_target - self._w) < 0.5 and abs(self._w_vel) < 4.0:
            self._w, self._w_vel = self._w_target, 0.0
            self._anim.stop()
        self._set_w(int(round(self._w)))

    def _set_w(self, w: int) -> None:
        w = max(60, min(480, int(w)))
        cur = self.width()
        if w != cur:
            # 保持左上角锚定：只往右长，不往左缩（§7 空间一致性——从源生长）
            self.setFixedSize(w, self.SIZE)
            # 2026-11-19（用户截图「3 条风」被截断）：悬浮岛默认贴在屏幕右上角，胶囊变宽时是
            # 向右生长的 → 超出屏幕右缘的那部分直接被切掉（badge 文字被切掉最后一个字）。
            # 规则：右边越界就改成「右缘锚定」，等宽向左生长；整体仍夹在虚拟桌面内。
            try:
                vb = self._clamp_bounds()
                if self.x() + w > vb.right():
                    nx = max(vb.left(), vb.right() - w)
                    if nx != self.x():
                        self.move(nx, self.y())
            except Exception:
                pass
        self.update()

    # ------------------------------------------------------------------ 绘制（液态玻璃）
    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        try:
            self._paint_island(painter)
        finally:
            painter.end()

    def _paint_island(self, painter) -> None:
        from PySide6.QtGui import QFontMetrics
        W, H = self.width(), self.SIZE
        radius = H / 2
        body = QRectF(3, 3, W - 6, H - 6)

        # 0) 底部柔投影：两层扩散的胶囊（§12 大面 = 厚投影；按压时收紧 = 贴手）
        press = self._pressed
        sp = 2 if press else 3
        dy = 1 if press else 2
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(0, 0, 0, 46))
        painter.drawRoundedRect(body.adjusted(sp, dy + sp, -sp, dy - sp + 2), radius, radius)
        painter.setBrush(QColor(0, 0, 0, 78))
        painter.drawRoundedRect(body.adjusted(sp, dy + 1, -sp, dy - 1), radius, radius)

        # 1) 玻璃本体：垂直渐变，上亮下暗 + 半透明（桌面在背后若隐若现）
        at = self.ALPHA_TOP if self.annotations_on else int(self.ALPHA_TOP * 0.62)
        ab = self.ALPHA_BOTTOM if self.annotations_on else int(self.ALPHA_BOTTOM * 0.62)
        if self._hover and not press:
            at = min(255, at + 26)            # 悬停：玻璃更实一点（§1 即时反馈）
        if press:
            at = max(0, at - 40)              # 按压：瞬间变暗（不是等 release）
        grad = QLinearGradient(0, body.top(), 0, body.bottom())
        grad.setColorAt(0.0, QColor(*self.GLASS_TOP, at))
        grad.setColorAt(0.5, QColor((self.GLASS_TOP[0] + self.GLASS_BOTTOM[0]) // 2,
                                     (self.GLASS_TOP[1] + self.GLASS_BOTTOM[1]) // 2,
                                     (self.GLASS_TOP[2] + self.GLASS_BOTTOM[2]) // 2, (at + ab) // 2))
        grad.setColorAt(1.0, QColor(*self.GLASS_BOTTOM, ab))
        painter.setBrush(grad)
        # 1px 描边：整体很淡，光感主要靠下一条 specular 边
        painter.setPen(QPen(QColor(255, 255, 255, 44), 1))
        painter.drawRoundedRect(body, radius, radius)

        # 2) specular 高光边：沿上缘的亮弧（§12：bright top edge = light catching the material）
        top_arc = QPainterPath()
        top_arc.moveTo(body.left() + 6, body.top() + 1.2)
        top_arc.lineTo(body.right() - 6, body.top() + 1.2)
        rim = QLinearGradient(0, 0, body.width(), 0)
        rim.setColorAt(0.0, QColor(255, 255, 255, 0))
        rim.setColorAt(0.5, QColor(255, 255, 255, 150 if self._hover else 118))
        rim.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.setPen(QPen(rim, 1.2))
        painter.setBrush(Qt.NoBrush)
        painter.drawPath(top_arc)

        # 3) 下缘内阴影：玻璃厚度（暗弧压在下缘）
        bottom_arc = QPainterPath()
        bottom_arc.moveTo(body.left() + 8, body.bottom() - 1.6)
        bottom_arc.lineTo(body.right() - 8, body.bottom() - 1.6)
        inner = QLinearGradient(0, 0, body.width(), 0)
        inner.setColorAt(0.0, QColor(0, 0, 0, 0))
        inner.setColorAt(0.5, QColor(0, 0, 0, 96))
        inner.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.setPen(QPen(inner, 1.6))
        painter.drawPath(bottom_arc)

        # 4) 内容（vibrancy：玻璃面上的文字要高对比、稍重，不放饱和色）
        x = 15
        cy = H / 2
        if self.agent_state != "IDLE":
            # agent 状态点（最左）：蓝=分析中 / 琥珀=决策中 / 绿=同步中
            agent_col = {"MONITORING": QColor(120, 170, 255, 190),
                         "ANALYZING": QColor(74, 144, 226, 230),
                         "DECIDING": QColor(240, 180, 41, 230),
                         "SYNCING": QColor(108, 199, 87, 230),
                         "REPORTING": QColor(108, 199, 87, 230)}.get(self.agent_state)
            if agent_col is not None:
                painter.setPen(Qt.NoPen)
                painter.setBrush(agent_col)
                painter.drawEllipse(QRectF(7, cy - 3, 6, 6))
        shield = QRectF(x, cy - 8, 14, 16)
        painter.setPen(QPen(QColor(255, 255, 255, 235), 1.6))
        path = QPainterPath()
        path.moveTo(shield.left(), shield.top() + 3)
        path.quadTo(shield.left(), shield.top(), shield.center().x(), shield.top())
        path.quadTo(shield.right(), shield.top(), shield.right(), shield.top() + 3)
        path.quadTo(shield.right(), shield.bottom() - 4, shield.center().x(), shield.bottom())
        path.quadTo(shield.left(), shield.bottom() - 4, shield.left(), shield.top() + 3)
        painter.drawPath(path)
        if not self.annotations_on:                      # 关闭：盾牌上一道斜杠
            painter.drawLine(int(shield.left() - 3), int(shield.bottom()),
                             int(shield.right() + 3), int(shield.top()))

        x = shield.right() + 10
        f = self._island_font()
        fm = QFontMetrics(f)
        painter.setFont(f)
        th = fm.height()
        white = QColor(255, 255, 255, 242 if self.annotations_on else 150)

        if self.badge:
            # 红点 + 「N 条风险」：系统红在玻璃上更亮一档
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(255, 69, 58, 230))
            painter.drawEllipse(QRectF(x, cy - 3, 6, 6))
            x += 6 + 8
            txt = f"{min(99, self.badge)} 条风险"
            # 2026-11-19：绘制矩形也按"中文字体实测宽度"给足（原 QFontMetrics 低估 CJK 宽度 → 裁字）
            tw_badge = self._adv(fm, txt)
            painter.setPen(white)
            painter.drawText(QRectF(x, (H - th) / 2, tw_badge + 4, th),
                             Qt.AlignLeft | Qt.AlignVCenter, txt)
            x += tw_badge + 10

        if self.sync_badge and self.sync_state != "off":
            # 琥珀小胶囊：半透明琥珀底 + 亮琥珀字（颜色放在实心层，§12）
            # 2026-11-19：未连接（state=off）时不显示待回传计数——那个数字永远停在 99，
            # 岛被它撑着收不回去，用户看到的「永远不会变成小岛」就是它。
            txt = f"{min(99, self.sync_badge)}"
            tw = self._adv(fm, txt)
            pill = QRectF(x, (H - 24) / 2, tw + 20, 24)
            painter.setPen(QPen(QColor(240, 180, 41, 96), 1))
            painter.setBrush(QColor(240, 180, 41, 42))
            painter.drawRoundedRect(pill, 12, 12)
            painter.setPen(QColor(255, 194, 77, 240))
            painter.drawText(pill, Qt.AlignCenter, txt)
        elif self.sync_state != "off":
            dot_col = QColor(52, 199, 153) if self.sync_state == "ok" else (
                QColor(240, 180, 41) if self.sync_state == "warn" else QColor(255, 255, 255, 120))
            painter.setPen(Qt.NoPen)
            painter.setBrush(dot_col)
            painter.drawEllipse(QRectF(W - 17, cy - 3.5, 7, 7))

    def set_badge(self, count: int, hint: str = "") -> None:
        """本屏命中数 → 岛弹簧伸长显示「N 条风险」。"""
        self.badge = max(0, int(count))
        if hint:
            self._hit_hint = hint
        self._update_tip()
        self._relayout()

    def set_sync_badge(self, pending: int, state: str = "off", hint: str = "") -> None:
        """待回传条数 + 连接档位 → 琥珀胶囊 / 安静状态点。"""
        self.sync_badge = max(0, int(pending))
        self.sync_state = state or "off"
        self._sync_hint = hint or self._sync_hint
        self._update_tip()
        self._relayout()

    def set_agent_state(self, state: str) -> None:
        """Agent 状态 → 岛最左小圆点（蓝=分析中 / 琥珀=决策中 / 绿=同步中）。"""
        self.agent_state = state or "IDLE"
        self._update_tip()
        self.update()

    def _update_tip(self) -> None:
        tips = ["ContractSentinel · 单击打开设置"]
        if self.badge:
            tips.append(f"本屏命中 {self.badge} 条" + (f"（{self._hit_hint}）" if self._hit_hint else ""))
        tips.append(self._sync_hint)
        if self.agent_state != "IDLE":
            cn = {"MONITORING": "监控中", "ANALYZING": "分析中", "DECIDING": "决策中",
                  "SYNCING": "同步中", "REPORTING": "汇报中"}.get(self.agent_state, self.agent_state)
            tips.append(f"Agent：{cn}")
        self.setToolTip("\n".join(tips))

    # ------------------------------------------------------------------ 交互（与旧版一致）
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
            self._pressed = True                 # §1：按压瞬间给反馈，不等 release
            self.update()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._pressed and self._drag_origin is not None and self._press_pos is not None:
            delta = event.globalPosition().toPoint() - self._press_pos
            if delta.manhattanLength() > self.DRAG_THRESHOLD:
                self.move(self._drag_origin + delta)
                self.clamp_to_screen()
                self.dragged.emit()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.LeftButton:
            return
        moved = self._drag_origin is not None and (self.pos() - self._drag_origin).manhattanLength() > self.DRAG_THRESHOLD
        self._pressed = False
        self.update()
        if moved:
            self.moved.emit(self.x(), self.y())
        else:
            self.clicked.emit()

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        """右键菜单：设置页 / 打开面板 / 退出（2026-11-11：设置页是独立窗口）。"""
        menu = QMenu(self)
        menu.addAction("设置页")
        menu.addAction("打开面板")
        menu.addAction("退出")
        action = menu.exec(event.globalPos())
        if action is None:
            return
        if action.text() == "设置页":
            self.open_settings_page.emit()
        elif action.text() == "打开面板":
            self.open_panel.emit()
        else:
            self.quit_requested.emit()

# --------------------------------------------------------------------------- 设置面板


# 「缺少条款」气泡：合同里**找不到对应原文**的条款（对方 MissingClause），没法框选，
# 所以在悬浮球旁边用危险色"气泡"提示一下，尖角指向悬浮球。
# 颜色同样取 ContractMind 的 token：
# 危险 #B42332 ｜ 危险底 #FFF7F8 ｜ 危险描边 #F0D3D7 ｜ 正文 #16253B ｜ 次级 #8A6A70
MISSING_TOAST_QSS = """
QLabel { font-family: "Inter", "Segoe UI", "Microsoft YaHei", "PingFang SC", sans-serif;
         color: #16253B; font-size: 12px; background: transparent; }
QLabel#mtTitle { color: #B42332; font-size: 13px; font-weight: 600; }
QLabel#mtBody { color: #16253B; font-size: 12px; }
QLabel#mtHint { color: #8A6A70; font-size: 12px; }
"""


class MissingToast(QWidget):
    """悬浮球旁边的红色**气泡**：这份合同缺少条款，没有原文可框选。

    样子是手绘的气泡（圆角矩形 + 指向悬浮球的三角尖角），不是普通方框：
      * 窗口是透明的，气泡本体在 paintEvent 里用 QPainter 画 —— **不能靠 QSS 画背景**，
        透明窗口上 stylesheet 背景不会绘制（与设置面板踩过的坑同一个原因）；
      * 尖角挂在**朝悬浮球的那一侧**，纵向对准悬浮球的中心；
      * 点一下打开设置面板看详情，过一会儿自己消失；不抢焦点、不进任务栏、不参与截图。
    """

    clicked = Signal()
    MAX_NAMES = 4
    TAIL_W = 10          # 尖角伸出多长
    TAIL_H = 16          # 尖角底部多宽
    RADIUS = 8
    PAD = 12

    def __init__(self, names: list[str], contract_label: str = "", parent=None):
        super().__init__(parent)
        self.setObjectName("missingToast")
        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool | Qt.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)   # 让气泡外沿真透明
        self.setStyleSheet(MISSING_TOAST_QSS)

        clean = [str(n).strip() for n in names if str(n).strip()]
        self.names = clean
        self.side = "left"          # left = 气泡在悬浮球左边（尖角朝右）；right = 反过来
        self._tail_cy = 0           # 尖角中心的 y（窗口内坐标）

        shown = clean[: self.MAX_NAMES]
        more = len(clean) - len(shown)

        # 留出尖角的位置：尖角在哪一侧，那一侧就多留 TAIL_W
        outer = QVBoxLayout(self)
        outer.setContentsMargins(self.PAD + self.TAIL_W, self.PAD, self.PAD, self.PAD)
        outer.setSpacing(6)

        head = QHBoxLayout()
        head.setSpacing(6)
        title = QLabel(f"缺少条款 · {len(clean)} 条")
        title.setObjectName("mtTitle")
        head.addWidget(title)
        head.addStretch(1)
        close = QLabel("✕")
        close.setObjectName("mtHint")
        head.addWidget(close)
        outer.addLayout(head)

        body = QLabel("、".join(shown) + (f" 等 {len(clean)} 条" if more > 0 else ""))
        body.setObjectName("mtBody")
        body.setWordWrap(True)
        outer.addWidget(body)

        hint = QLabel("合同里找不到这些条款的原文，无法框选" +
                      (f"（{contract_label}）" if contract_label else "") + " · 点这里看详情")
        hint.setObjectName("mtHint")
        hint.setWordWrap(True)
        outer.addWidget(hint)
        self.lb_hint = hint
        self.setFixedWidth(288)      # 含尖角的总宽（正文约 266）

    # ------------------------------------------------------------------ 形状
    def _card_rect(self) -> QRectF:
        """气泡本体（圆角矩形）在窗口里的矩形；尖角占的那一条不算在内。"""
        w = self.width()
        h = self.height()
        if self.side == "left":               # 尖角在右边
            return QRectF(0.5, 0.5, w - self.TAIL_W - 1, h - 1)
        return QRectF(self.TAIL_W + 0.5, 0.5, w - self.TAIL_W - 1, h - 1)

    def set_tail(self, center_y: float, side: str = "left") -> None:
        """设置尖角：朝哪一侧、纵向对准哪里（悬浮球中心换算成窗口内坐标）。"""
        self.side = "left" if side == "left" else "right"
        lo = self.RADIUS + self.TAIL_H / 2 + 2
        hi = max(lo, self.height() - self.RADIUS - self.TAIL_H / 2 - 2)
        self._tail_cy = max(lo, min(float(center_y), hi))
        # 边距要跟着尖角换边：尖角在哪侧，那侧多留 TAIL_W
        lay = self.layout()
        if lay is not None:
            if self.side == "left":
                lay.setContentsMargins(self.PAD + self.TAIL_W, self.PAD, self.PAD, self.PAD)
            else:
                lay.setContentsMargins(self.PAD, self.PAD, self.PAD + self.TAIL_W, self.PAD)
        self.update()

    def paintEvent(self, event) -> None:      # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        card = self._card_rect()
        path = QPainterPath()
        path.addRoundedRect(card, self.RADIUS, self.RADIUS)

        tail = QPainterPath()
        half = self.TAIL_H / 2
        if self.side == "left":               # 尖角在右，指向右边的悬浮球
            tail.moveTo(card.right() - 1, self._tail_cy - half)
            tail.lineTo(self.width(), self._tail_cy)
            tail.lineTo(card.right() - 1, self._tail_cy + half)
        else:                                 # 尖角在左
            tail.moveTo(card.left() + 1, self._tail_cy - half)
            tail.lineTo(0, self._tail_cy)
            tail.lineTo(card.left() + 1, self._tail_cy + half)
        tail.closeSubpath()
        path = path.united(tail)

        painter.setPen(QPen(QColor("#F0D3D7"), 1))
        painter.setBrush(QBrush(QColor("#FFF7F8")))
        painter.drawPath(path)

    def mousePressEvent(self, event) -> None:      # noqa: N802
        self.clicked.emit()
        event.accept()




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
    risk_rows = Signal(list, list)           # (结构化风险行, 对账行) —— 面板栅格化用
    select = Signal(int)
    archive = Signal(str, str)
    hit_ai = Signal(str, bool, str)          # (hit_id, 成功?, 回答或错误) —— 卡片上"询问 AI 助手"的异步回答
    missing = Signal(list, str)              # (缺失条款名列表, 合同标识) —— 悬浮球旁边的红色提示
    agent_event = Signal(object)             # Agent 活动（Activity）—— 岛状态点 + 面板 Agent 卡行



def compute_panel_placement(screen, island_rect: tuple, w: int, h: int) -> tuple:
    """四向选边（Apple 灵动岛弹层的做法）：left/right/bottom/top 里挑剩余空间最大的一侧。

    锚定边始终面向岛：
      left   -> 面板右缘 = 岛左缘 - 10
      right  -> 面板左缘 = 岛右缘 + 10
      bottom -> 面板上缘 = 岛下缘 + 10
      top    -> 面板下缘 = 岛上缘 - 10
    垂直轴对岛中心。返回 (side, (x, y, w, h))，矩形已夹进屏幕可用区。
    全部方向都放不下时（极窄屏）取“越界最少”的方向兜底。
    """
    SL, ST = screen.left() + 8, screen.top() + 8
    SR, SB = screen.right() - 8, screen.bottom() - 8
    ix0, iy0, ix1, iy1 = island_rect
    cx = (ix0 + ix1) // 2
    cy = (iy0 + iy1) // 2
    pad = 10
    cands = []
    y = max(ST, min(cy - h // 2, SB - h))
    x = ix0 - w - pad
    cands.append(("left", (max(SL, min(x, SR - w)), y, w, h), x - SL, x >= SL))
    x = ix1 + pad
    cands.append(("right", (max(SL, min(x, SR - w)), y, w, h), SR - (x + w), x + w <= SR))
    x = max(SL, min(cx - w // 2, SR - w))
    y = iy1 + pad
    cands.append(("bottom", (x, max(ST, min(y, SB - h)), w, h), SB - (y + h), y + h <= SB))
    y = iy0 - h - pad
    cands.append(("top", (x, max(ST, min(y, SB - h)), w, h), y - ST, y >= ST))
    fitting = [c for c in cands if c[3]]
    side, rect, _slack, _ok = max(fitting or cands, key=lambda c: c[2])
    return side, (max(SL, min(rect[0], SR - w)), max(ST, min(rect[1], SB - h)), w, h)


class ControlCenter:
    """把图标、面板、快捷键、覆盖层串起来，并负责持久化。"""

    PANEL_HOTKEY = "Ctrl+Alt+S"      # 打开设置面板的快捷键（找不到图标时的备用入口）

    def __init__(self, overlay_window, settings, settings_path: Path, on_status=None):
        self.window = overlay_window
        self.settings = settings
        self.settings_path = settings_path
        self.on_status = on_status
        self.hidden_once = False
        self._panel_open = False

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
            "rescan_hotkey": getattr(appearance, "rescan_hotkey", DEFAULT_RESCAN_HOTKEY),
            "auto_archive": bool(getattr(self._sync_cfg(), "archive_contracts", False)),
            "agent_tier": int(getattr(settings.agent, "autonomy_tier", 2)),
            "agent_auto_archive": bool(getattr(settings.agent, "auto_archive", False)),
            "agent_auto_threshold": int(round(float(getattr(settings.agent, "auto_threshold", 0.85)) * 100)),
            "agent_ask_threshold": int(round(float(getattr(settings.agent, "ask_threshold", 0.60)) * 100)),
            "experimental_enabled": bool(getattr(appearance, "experimental_enabled", False)),
            "panel_widgets": dict(getattr(appearance, "panel_widgets", {}) or {}),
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
        self.icon.dragged.connect(self._follow_panel)
        self._last_user_drag = 0.0   # 2026-11-11 自动回锚：上次用户拖岛的时间戳

        self.panel = ControlPanel(state, state["hotkey"], state["rescan_hotkey"])
        self.panel.settings_changed.connect(self.apply)
        self.panel.hide_once_requested.connect(self.hide_once)
        self.panel.quit_requested.connect(self._quit)
        # 面板内容变高变矮（展开更多设置/风险清单/合同库）后重新摆放，避免底部顶出屏幕
        self.panel.relayout_requested.connect(self._place_panel_if_visible)
        # Esc 关闭走正常关闭路径（归还焦点、补弹提示）
        self.panel.close_requested.connect(self.toggle_panel)
        # 点某条风险 → 打开该合同的报告页（设计系统：风险点击联动页面）
        self.panel.cm_risk_selected.connect(lambda _i: self._cm_action("report"))
        self._prev_foreground = 0

        # 「立即重新框选」：真正的重扫动作由覆盖层引擎实现，这里只留一个钩子由 main() 挂上。
        # 漏框/忘框时按快捷键手动刷新一次，比等下一次自动扫描快得多。
        self.rescan_hook = None
        self.rescan_result = ("", "")
        # 「缺少条款」红色提示：记已提示过的(合同+条款集合)、面板开着时暂存的、当前那张卡
        self.missing_toast = None
        self._missing_shown: set[str] = set()
        self._pending_missing: tuple[list[str], str] | None = None
        self._toast_side = ""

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

        # ---------------- Agent 化（docs/18）：共享大脑 + 策略 + 主循环 + 技能 ----------------
        self.agent_skills = None
        self.shared_brain = None
        self.agent_sync = None
        self.agent_loop = None
        self.decision_store = None
        # 注意：不要再建 self.agent_feed_hook 实例属性——它会遮蔽下面同名的方法，
        # main() 里 `engine.agent_feed = control.agent_feed_hook` 就会拿到 None（2026-11-11 修）。
        try:
            from .agent import AgentLoop, SharedBrain, SkillManager, SyncCoordinator
            from .decisions import DecisionStore

            self.decision_store = DecisionStore()
            self.agent_skills = SkillManager()
            self.shared_brain = SharedBrain(self.cm_sync)
            self.agent_sync = SyncCoordinator(self.cm_sync, self.decision_store)
            self.agent_loop = AgentLoop(self.shared_brain, cm_sync=self.cm_sync, sync=self.agent_sync,
                                        settings=self.settings, on_event=self._on_agent_event)
            self.agent_loop.start()
        except Exception as exc:
            print(f"[warn] Agent 不可用（不影响组件主功能）：{type(exc).__name__}: {exc}", flush=True)

        # 设置页（2026-11-11）：独立窗口，卡包式（功能 / 显示 / 技能）。
        # 齿轮与岛的右键都进这里；值走 panel values() 同款格式 → apply() 落盘并应用。
        try:
            from .settings_page import SettingsPage
            self.settings_page = SettingsPage(self.settings, getattr(self, "agent_skills", None), self)
            self.settings_page.settings_changed.connect(self.apply)
            self.panel.settings_page_requested.connect(self._open_settings_page)
            self.icon.open_settings_page.connect(self._open_settings_page)
            self.icon.open_panel.connect(self.toggle_panel)
            self.icon.quit_requested.connect(self._quit)
        except Exception as exc:
            print(f"[warn] 设置页不可用：{type(exc).__name__}: {exc}", flush=True)
            self.settings_page = None
        self.panel.cm_login_clicked.connect(self._cm_login)
        self.panel.cm_action.connect(self._cm_action)
        self.panel.cm_contract_selected.connect(self._cm_contract_selected)
        self._cm_bridge = _CmBridge()
        self._cm_bridge.agent_event.connect(self._apply_agent_event)
        self._cm_bridge.status.connect(self.panel.set_contractmind_status)
        self._cm_bridge.contracts.connect(self.panel.set_contract_list)
        self._cm_bridge.review.connect(self.panel.set_contract_review)
        self._cm_bridge.risks.connect(self.panel.set_contract_risks)
        self._cm_bridge.risk_rows.connect(self._on_risk_rows)
        self._cm_bridge.archive.connect(self.panel.set_archive_state)
        # 缺失条款提示（悬浮球旁边的红色小卡）：只在**没打开设置面板**时弹
        self._cm_bridge.missing.connect(self._on_missing_clauses)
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
        # 2026-11-11 自动回锚：岛被幽灵屏挪走（非用户拖）时拉回保存位置，5 秒一查
        self._reanchor_timer = QTimer()
        self._reanchor_timer.timeout.connect(self._auto_reanchor)
        self._reanchor_timer.start(5000)

        self.hotkeys = HotkeyManager(int(self.icon.winId()), 1)          # 临时隐藏本次显示
        self.panel_hotkeys = HotkeyManager(int(self.icon.winId()), 2)    # 打开设置面板
        self.rescan_hotkeys = HotkeyManager(int(self.icon.winId()), 3)   # 立即重新框选
        self.apply(dict(state), initial=True)
        ok_panel, msg_panel = self.panel_hotkeys.register(self.PANEL_HOTKEY, self.toggle_panel)
        self.panel_hotkey_result = (ok_panel, msg_panel)

    # ------------------------------------------------------------------ Agent（docs/18）
    def _on_agent_event(self, act) -> None:
        """AgentLoop 工作线程 → 信号（自动排队到 GUI 线程）。"""
        self._cm_bridge.agent_event.emit(act)

    _AGENT_STATE_CN = {"IDLE": "待命", "MONITORING": "监控中", "ANALYZING": "分析中",
                       "DECIDING": "决策中", "SYNCING": "同步中", "REPORTING": "汇报中"}

    def _apply_agent_event(self, act) -> None:
        state_cn = self._AGENT_STATE_CN.get(getattr(act, "state", ""), "待命")
        brain = self.shared_brain.label() if self.shared_brain else "大脑离线（规则模式）"
        self.panel.set_agent_view(state_cn, brain, getattr(act, "detail", ""))
        self.icon.set_agent_state(getattr(act, "state", "IDLE"))

    def agent_feed_hook(self, findings, doc_hash, window_title, contract_id=None, local=None) -> None:
        """覆盖层引擎把本轮 findings 喂给 agent（分析线程调用，内部线程安全）。"""
        if self.agent_loop is not None:
            self.agent_loop.feed_findings(findings, doc_hash, window_title,
                                          contract_id=contract_id, local=local)

    def trigger_rescan(self) -> None:
        """按快捷键 / 点面板：立刻丢掉当前标注、重新识别并框选一遍。

        真正的重扫在覆盖层引擎里（`rescan_hook`）。这里只负责触发 + 把结果告诉用户，
        所以即使引擎不在（比如只开了面板做设置），也只提示而不报错。
        """
        if self.rescan_hook is None:
            self.panel.set_rescan_result("组件未就绪，暂时不能重新框选", ok=False)
            return
        try:
            message = str(self.rescan_hook() or "")
        except Exception as exc:                     # noqa: BLE001
            message = f"{type(exc).__name__}: {exc}"
        self.panel.set_rescan_result(message, ok=True)
        if self.on_status is not None:
            try:
                self.on_status(message)
            except Exception:
                pass
        print(f"[rescan] 手动重新框选 → {message}", flush=True)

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

    # ------------------------------------------- 卡片上的"正确/误报/修正"与"询问 AI 助手"
    def feedback_for_hit(self, hit, kind: str) -> tuple[bool, str]:
        """卡片上三个按钮的实现（kind: correct | wrong | fix）。

        `correct` → is_correct=True；`wrong` → 误报；`fix` → 标记需修正并打开该合同页面
        （ContractMind 的"修正"能改等级/类型/建议，桌面卡片不做那种重表单，直接把人送过去）。
        真正的 HTTP 调用在 `ContractMindSync.send_risk_feedback`（与面板回传共用 payload 实现）。
        """
        if self.cm_sync is None:
            return False, "同步未初始化"
        risk_id = int(getattr(hit, "risk_id", 0) or 0)
        if not risk_id:
            return False, "这条是本地规则结论，ContractMind 里没有对应条目"
        is_correct = kind == "correct"
        comment = {"correct": "桌面组件标记：判断正确",
                   "wrong": "桌面组件标记：误报",
                   "fix": "桌面组件标记：判断需修正"}.get(kind, "")
        ok, msg = self.cm_sync.send_risk_feedback(
            risk_id, is_correct,
            risk_name=str(getattr(hit, "risk_name", "") or ""),
            reason=str(getattr(hit, "reason", "") or ""),
            comment=comment,
        )
        if ok and kind == "fix":
            # 等级/类型/建议的"改"在 ContractMind 页面上做（那是它的表单），
            # 这里不替它造一个半成品表单，也不打开 API 地址（那是 JSON，不是界面）。
            msg = "已回传：需修正（在该合同页上完成修正）"
        return ok, msg

    def on_ai_answer(self, callback) -> None:
        """注册"询问 AI 助手"回答的回调：`callback(hit_id, ok, 文本)`，在 GUI 线程调用。"""
        self._cm_bridge.hit_ai.connect(callback)

    def ask_ai_for_hit(self, hit, question: str = "", want_clause: bool = False,
                       extra: str = "") -> None:
        """卡片上"询问 AI 助手"：后台线程问，回答通过信号回 GUI（绝不阻塞界面）。

        `want_clause=True` 时走"按 ContractMind 的修改方向改写原条款"这条路
        （用户要求：替换内容要按它给的方向写），拿到的是可直接替换的条款正文。
        """
        if self.cm_sync is None:
            self._cm_bridge.hit_ai.emit(str(getattr(hit, "hit_id", "")), False, "同步未初始化")
            return
        hit_id = str(getattr(hit, "hit_id", ""))
        cid = int(getattr(hit, "contract_id", 0) or self._cm_effective_contract_id() or 0)

        def work() -> None:
            try:
                if want_clause:
                    ok, text, clause = self.cm_sync.ask_for_clause(
                        cid, str(getattr(hit, "risk_name", "") or ""),
                        direction=str(getattr(hit, "suggestion", "") or ""),
                        original_clause=str(getattr(hit, "evidence", "") or ""),
                        evidence=str(getattr(hit, "evidence", "") or ""),
                        extra=extra,
                    )
                else:
                    ok, text, clause = self.cm_sync.ask_about_risk(
                        cid, str(getattr(hit, "risk_name", "") or ""),
                        evidence=str(getattr(hit, "evidence", "") or ""),
                        question=question,
                    )
                if clause:
                    hit.ai_variant = clause          # 作为备选方案（可替换条款）
            except Exception as exc:                # noqa: BLE001
                ok, text = False, f"{type(exc).__name__}: {exc}"
            self._cm_bridge.hit_ai.emit(hit_id, bool(ok), str(text))

        threading.Thread(target=work, name="cm-ask-ai", daemon=True).start()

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

        rows_out: list[dict] = []
        for r in rows:
            when = _t.strftime("%m-%d %H:%M", _t.localtime(r["scanned_at"])) if r["scanned_at"] else "?"
            title = r["title"] or "未命名"      # 不提前截断：宽度交给 ElidedLabel 省略
            # 每份都标出归档状态：用户要能看出"这份到底传上去没有"
            if r.get("archived_id"):
                arch, tone = f"已归档 #{r['archived_id']}", "off"
            elif self.auto_archive_on:
                arch, tone = "待归档", "warn"
            else:
                arch, tone = "未归档", "off"
            rows_out.append({
                "when": when, "title": title, "count": f"{r['hits']} 条",
                "status": arch, "tone": tone,
                "sub": f"复用过 {r['reused']} 次" if r["reused"] else "",
            })
        more = total - len(rows)
        self.panel.set_library_rows(f"{total} 份", rows_out, "ok",
                                    more_text=f"…还有 {more} 份" if more > 0 else "")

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
                # 顶部胶囊：只放连接状态（未连接用琥珀语气提醒；版本号不进标题栏）
                try:
                    self.panel.set_chip(head, tone="" if tone == "ok" else "warn")
                except Exception:
                    pass
                # 「回传决策」上的待处理角标（规范：待处理动作给个数字）
                try:
                    pending_n = int(getattr(st, "pending_feedback", 0) or 0)
                    self.panel.set_feedback_badge(pending_n, "danger" if not st.reachable else "warn")
                except Exception:
                    pass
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
            rows_out: list[dict] = []
            shown = risks[:MAX_RISK_LINES]
            for r in shown:
                level = zh.get(str(r.get("risk_level") or ""), str(r.get("risk_level") or "?"))
                name = str(r.get("risk_name") or "") or str(r.get("risk_type") or "")
                if tax is not None and not r.get("risk_name"):
                    name = tax.risk_name_of(str(r.get("canonical") or "")) or name
                clause = str(r.get("clause_number") or "").strip()
                is_missing = str(r.get("kind") or "") == "missing"
                suffix = "（缺失条款）" if is_missing else (f"（{clause}）" if clause else "")
                # 标记两态，避免圆点被当成"等级符号"：✓ = 本地也框出来了；＋ = 对方有、本地没框出
                mark = "＋" if (r.get("canonical") and r["canonical"] in missing) else "✓"
                lines.append(f"{mark} {level}　{name}{suffix}")
                rows_out.append({"done": mark == "✓", "level": level, "name": name,
                                 "note": suffix.strip("（）") if suffix else ""})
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
            reconcile = [ln for ln in lines if ln.strip().startswith(("＋ 对方有", "－ 本地有", "…"))]
            self._cm_bridge.risk_rows.emit(rows_out, reconcile)
            # 缺失条款：合同里**没有对应原文**，所以一条也框不出来。在悬浮球旁边给个红色提示，
            # 免得用户以为"组件坏了/没识别到"。（面板开着的时候不弹，见 _on_missing_clauses）
            missing_rows = [r for r in risks if str(r.get("kind") or "") == "missing"]
            if missing_rows:
                names = [str(r.get("risk_name") or r.get("risk_type") or "").strip()
                         for r in missing_rows]
                label = str(getattr(self, "_cm_archive_name", "") or "").strip() or f"合同 #{contract_id}"
                self._cm_bridge.missing.emit([n for n in names if n], label)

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
        if action == "rescan":              # 键帽点击 = 快捷键同效
            self.trigger_rescan()
            return
        if action == "hide_once":
            self.hide_once()
            return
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

    def _on_risk_rows(self, rows: list, reconcile: list) -> None:
        """结构化风险行 → 面板的栅格列表（比纯文本对齐得好，且能上等级徽标）。"""
        try:
            self.panel.set_risk_rows(list(rows), list(reconcile),
                                     header=self.panel.lb_cm_review.text())
        except Exception as exc:                       # noqa: BLE001
            print(f"[warn] 风险清单渲染失败（不影响其它功能）：{type(exc).__name__}: {exc}", flush=True)

    # ------------------------------------------------------------------ 缺失条款提示
    def _place_beside_icon(self, widget: QWidget, gap: int = 12,
                           need_room: int = 260) -> None:
        """把一个小窗口摆到悬浮球旁边：**靠屏幕右边就摆左边，否则摆右边**（用户要求）。

        `need_room` 是"右侧还剩多少空间算够"：悬浮球一般在屏幕右缘，右侧只剩几十像素，
        所以默认都会摆到左边；用户把球拖到屏幕中间或左侧时，就摆到右边。
        像气泡那种带尖角的窗口，这里还会顺手把尖角对准悬浮球中心。
        """
        screen = QGuiApplication.primaryScreen().availableGeometry()
        room_right = screen.right() - (self.icon.x() + self.icon.width())
        side = "left" if room_right < need_room else "right"
        icon_cy = self.icon.y() + self.icon.height() / 2

        if side == "left":
            x = self.icon.x() - widget.width() - gap
        else:
            x = self.icon.x() + self.icon.width() + gap
        x = max(screen.left() + 8, min(x, screen.right() - widget.width() - 8))
        y = int(icon_cy - widget.height() / 2)
        y = max(screen.top() + 8, min(y, screen.bottom() - widget.height() - 8))
        widget.move(int(x), int(y))

        if hasattr(widget, "set_tail"):                       # 气泡：尖角朝悬浮球
            widget.set_tail(icon_cy - y, side)
        self._toast_side = "左" if side == "left" else "右"

    def _hide_missing_toast(self) -> None:
        if self.missing_toast is not None:
            try:
                self.missing_toast.close()
            except Exception:
                pass
            self.missing_toast = None

    def _on_missing_clauses(self, names: list, contract_label: str = "") -> None:
        """后台取回"缺失条款"（合同里没有原文、框不出来）→ 在悬浮球旁边用红色提示一次。

        规则（用户要求）：
          * **设置面板开着的时候不弹**——面板里本来就有这份清单，别重复打扰；
            这时先记下来，等面板一关再弹。
          * 同一份合同 + 同一批条款只提示一次，不反复冒。
          * 过了一会儿自己消失；点它打开设置面板看详情。
        """
        clean = [str(n).strip() for n in (names or []) if str(n).strip()]
        if not clean:
            return
        key = f"{contract_label}|{'、'.join(sorted(clean))}"
        if key in self._missing_shown:
            return
        self._missing_shown.add(key)
        if self.panel.isVisible():
            self._pending_missing = (clean, contract_label)
            print(f"[缺失条款] 设置面板正开着 → 先不弹提示（{len(clean)} 条："
                  f"{'、'.join(clean[:4])}）", flush=True)
            return
        self._show_missing_toast(clean, contract_label)

    def _show_missing_toast(self, names: list[str], contract_label: str = "") -> None:
        self._hide_missing_toast()
        toast = MissingToast(names, contract_label)
        toast.clicked.connect(self._on_missing_toast_clicked)
        toast.adjustSize()
        self._place_beside_icon(toast)
        toast.show()
        try:
            hwnd = int(toast.winId())
            user32.SetWindowDisplayAffinity(ctypes.c_void_p(hwnd), WDA_EXCLUDEFROMCAPTURE)
        except Exception:
            pass
        self.missing_toast = toast
        QTimer.singleShot(12000, lambda: self._close_toast_if_same(toast))
        print(f"[缺失条款] 已在悬浮球{getattr(self, '_toast_side', '')}侧提示 {len(names)} 条："
              f"{'、'.join(names[:4])}", flush=True)

    def _close_toast_if_same(self, toast) -> None:
        if self.missing_toast is toast:
            self._hide_missing_toast()

    def _on_missing_toast_clicked(self) -> None:
        self._hide_missing_toast()
        self.toggle_panel()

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
        self._place_beside_icon(toast, gap=12, need_room=0)   # 启动提示也按"左/右"规则摆
        toast.show()
        self._startup_toast = toast
        try:
            hwnd = int(toast.winId())
            user32.SetWindowDisplayAffinity(ctypes.c_void_p(hwnd), WDA_EXCLUDEFROMCAPTURE)
        except Exception:
            pass
        QTimer.singleShot(int(seconds * 1000), toast.close)

    def _apply_icon_tooltip(self) -> None:
        """面板开着时把悬浮球的悬停提示清空。

        提示框是独立小窗、位置就在球旁边；面板也在球旁边，两者会叠在一起
        （实测截屏：提示文字压在面板标题行上，看起来就是"组件重叠"）。
        以**面板当前是否可见**为准，避免调用方忘了同步标志位。
        """
        try:
            if self.panel.isVisible():
                self.icon.setToolTip("")
            else:
                self.icon.set_badge(getattr(self.icon, "badge", 0),
                                    getattr(self.icon, "_hit_hint", ""))
        except Exception:
            pass

    def _hide_startup_toast(self) -> None:
        """收起启动提示条（打开设置面板时用，避免两个窗口在悬浮球旁边叠在一起）。"""
        toast = getattr(self, "_startup_toast", None)
        if toast is not None:
            try:
                toast.close()
            except Exception:
                pass
            self._startup_toast = None

    # ------------------------------------------------------------------ 行为
    def _screen_for_icon(self):
        """悬浮球所在那块屏幕的可用区域（多屏时不能永远按主屏算）。"""
        try:
            point = self.icon.frameGeometry().center()
            scr = QGuiApplication.screenAt(point) or QGuiApplication.primaryScreen()
            return scr.availableGeometry()
        except Exception:
            return QGuiApplication.primaryScreen().availableGeometry()

    def _compute_panel_placement(self, refresh_size: bool = True):
        """量面板放置：四向选边（apple 灵动岛弹层逻辑），返回 (screen, island_rect, side, final_rect)。

        refresh_size=False 时轻算（岛拖动跟随用：不重测高度，位置弹簧 0.12s 跟上）。
        """
        screen = self._screen_for_icon()
        if refresh_size:
            expanded = (self.panel.library_expanded() or self.panel.risks_expanded())
            want = self.panel.height()   # 双态方案：外框跟随内容（≤580 上限），不再恒定
            cap = max(420, min(want, screen.height() - 32))
            for _ in range(2):
                self.panel.adjustSize()
                QApplication.processEvents()
            self.panel.fit_height(cap)
            self._last_cap = cap
            QApplication.processEvents()
        w, h = self.panel.width(), self.panel.height()
        island = (self.icon.x(), self.icon.y(),
                  self.icon.x() + self.icon.width(),
                  self.icon.y() + self.icon.height())
        side, final = compute_panel_placement(screen, island, w, h)
        return screen, island, side, final

    def _place_panel(self, smooth: bool = False) -> None:
        """摆放面板：算边 → 把锚点交给面板 → 面板自己决定（未显示=停在最终位；开着=弹簧跟随）。"""
        screen, island, side, final = self._compute_panel_placement(refresh_size=not smooth)
        self._panel_side = side
        self.panel.place(island, side, final)
        if final[3] > screen.height() - 16:
            print(f"[warn] 面板高 {final[3]}px，超过屏幕可用高度 {screen.height()}px，底部可能被截断"
                  f"（可收起风险清单/合同库）", flush=True)

    def _follow_panel(self) -> None:
        """岛被拖动：面板位置弹簧跟上（§7 空间一致性：弹窗跟着它的岛走）。"""
        if not self.panel.isVisible():
            return
        screen, island, side, final = self._compute_panel_placement(refresh_size=False)
        self._panel_side = side
        self.panel.place(island, side, final)

    def _place_panel_if_visible(self) -> None:
        """面板正开着就重新量一次并摆放（关着就别动，用户下次打开会重新算）。"""
        if self.panel.isVisible():
            self._place_panel()

    def show(self) -> None:
        self.icon.show()
        self._place_panel()
        self.show_startup_toast()

    def _restore_foreground(self) -> None:
        """关掉面板后把前台焦点还给打开面板前那个窗口（docs §5：不抢焦点）。

        面板是 Tool 窗口但 activateWindow() 会夺键盘焦点；不还的话，
        用户关掉设置面板后 WPS/Word 里的打字光标是断的。
        """
        hwnd = int(getattr(self, "_prev_foreground", 0) or 0)
        self._prev_foreground = 0
        if not hwnd:
            return
        try:
            if not win32gui.IsWindow(hwnd):
                return
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            win32gui.SetForegroundWindow(hwnd)
        except Exception:                       # 前台锁定（Windows 限制）失败就放弃，不影响功能
            pass

    def toggle_panel(self) -> None:
        if self.panel.isVisible():
            self.panel.request_hide()   # 反向弹簧淡出（可打断），收敛后才真 hide
            self._panel_open = False
            self._apply_icon_tooltip()
            self._restore_foreground()
            # 面板关掉之后，把"面板开着时没弹"的缺失条款提示补上
            if self._pending_missing:
                names, label = self._pending_missing
                self._pending_missing = None
                self._show_missing_toast(list(names), label)
        else:
            # 打开设置面板 → 立刻收起缺失条款提示（用户要求：面板开着时不显示这种提示），
            # 也收起启动提示条、并清掉悬浮球悬停提示——它们都在球旁边，会和面板叠在一起。
            self._hide_missing_toast()
            self._hide_startup_toast()
            self._panel_open = True
            try:
                self._prev_foreground = winapi.foreground_hwnd()
            except Exception:
                self._prev_foreground = 0
            self._apply_icon_tooltip()
            self._place_panel()
            self.panel.show()
            self.panel.raise_()
            self.panel.activateWindow()
            self.panel.setFocus()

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
        rescan_hotkey = str(values.get("rescan_hotkey", "") or DEFAULT_RESCAN_HOTKEY)
        appearance.rescan_hotkey = rescan_hotkey
        # 打开即自动归档（默认关）：写进 sync.archive_contracts 持久化
        if "auto_archive" in values:
            sync_cfg = self._sync_cfg()
            sync_cfg.archive_contracts = bool(values.get("auto_archive"))
            if not initial:
                state = "开" if sync_cfg.archive_contracts else "关"
                print(f"[归档] 打开合同即自动归档：{state}", flush=True)
        # Agent（docs/18）：自主档位 / 自动归档 / 阈值 → settings.agent（原地改，主循环读同一对象）
        # 阈值单位归一：面板 values() 给小数（0.85），启动 state 给百分数（85）——>1.5 一律当百分数
        def _to_frac(v, default):
            v = float(v)
            return v / 100.0 if v > 1.5 else v
        ag = self.settings.agent
        if "agent_tier" in values:
            ag.autonomy_tier = int(values.get("agent_tier", 2))
        if "agent_auto_archive" in values:
            ag.auto_archive = bool(values.get("agent_auto_archive"))
        if "agent_auto_threshold" in values:
            ag.auto_threshold = _to_frac(values.get("agent_auto_threshold"), 0.85)
        if "agent_ask_threshold" in values:
            ag.ask_threshold = _to_frac(values.get("agent_ask_threshold"), 0.60)
        if "agent_enabled" in values:
            ag.enabled = bool(values.get("agent_enabled", True))
        if "second_opinion" in values:
            ag.second_opinion = bool(values.get("second_opinion", True))
        if "high_contrast" in values:
            appearance.high_contrast = bool(values.get("high_contrast", False))
        if "animations" in values:
            appearance.animations = bool(values.get("animations", True))
        if "sync_report" in values:
            self._sync_cfg().report_results = bool(values.get("sync_report", False))
        if "skills_enabled" in values:
            ag.skills_enabled = bool(values.get("skills_enabled", True))
        # 实验性功能（2026-11-11）：总开关 + 面板控件显隐配置
        if "experimental_enabled" in values:
            appearance.experimental_enabled = bool(values.get("experimental_enabled", False))
            self.panel.set_experimental_mode(appearance.experimental_enabled)
        if "panel_widgets" in values:
            appearance.panel_widgets = values.get("panel_widgets", {}) or {}
            self.panel.set_experimental_widgets(appearance.panel_widgets)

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
        ok_r, msg_r = (self.rescan_hotkeys.register(rescan_hotkey, self.trigger_rescan)
                       if rescan_hotkey else (False, "未设置快捷键"))
        self.rescan_result = (msg_r, rescan_hotkey)
        if ok_r:
            # 注册成功时也把"按一下会做什么"写清楚，面板上就不只是"已注册"三个字
            self.panel.set_rescan_result(f"已注册：{rescan_hotkey}（按一下立刻重新框选）", ok=True)
        else:
            self.panel.set_rescan_result(msg_r, ok=False)
        # 把"已注册的键"回写：面板用 kbd 显示它，combo 里的是"待应用值"
        try:
            self.panel.set_registered_hotkeys(hotkey, rescan_hotkey)
        except Exception:
            pass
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
            # 标题条第二行：状态点 + 一句话（规范：● 未监控 · python.exe · 命中 0 条）
            low = status_text
            if "未监控" in low:
                self.panel.set_guard_state(f"{low} · 命中 {count} 条", "off")
            elif "不在屏幕上" in low or "遮挡" in low:
                self.panel.set_guard_state(f"已收起标注 · 命中 {count} 条", "warn")
            elif "非合同" in low:
                self.panel.set_guard_state(f"非合同内容 · 命中 {count} 条", "off")
            elif "冷却" in low or "繁忙" in low:
                self.panel.set_guard_state(f"{low} · 命中 {count} 条", "warn")
            else:
                self.panel.set_guard_state(f"守护中 · 命中 {count} 条", "ok")

    def set_local_risks(self, hits: list) -> None:
        """把本地分析命中的风险条款传给面板——框里重点展示本合同的风险。

        2026-11-11：用户要求面板重点展示"本合同的风险条款"。本地分析检测到的
        风险（屏幕上框出来的那些）是最直接的来源，优先于 CM 评审汇总。
        只在命中集合变化时更新（避免每轮 sync 都重建行导致闪烁）。"""
        sig = tuple((h.hit_id, h.level, h.risk_name) for h in hits)
        if sig == getattr(self, "_local_risk_sig", None):
            return
        self._local_risk_sig = sig
        if not hits:
            # 没有本地命中（前台不是合同）：不动风险区，保留 CM 评审数据
            return
        zh = {"HIGH": "高", "MEDIUM": "中", "LOW": "低"}
        rows = []
        for h in hits:
            level = zh.get(str(h.level or ""), str(h.level or "?"))
            name = str(h.risk_name or "") or str(h.risk_type or "")
            note = str(h.clause_number or "").strip()
            if not note:
                ev = str(h.evidence or "").strip()
                note = ev[:28] + ("…" if len(ev) > 28 else "")
            rows.append({"done": True, "level": level, "name": name, "note": note})
        order = {"高": 0, "中": 1, "低": 2}
        rows.sort(key=lambda r: order.get(r["level"], 3))
        header = f"本地检测：{len(rows)} 条风险"
        self.panel.set_risk_rows(rows, [], header)

    def _on_icon_moved(self, x: int, y: int) -> None:
        import time
        self._last_user_drag = time.time()   # 用户刚拖过，回锚别跟手
        self.settings.appearance.icon_pos = (x, y)
        self.save()
        self._follow_panel()

    def _auto_reanchor(self) -> None:
        """2026-11-11 自动回锚：岛被幽灵屏挪走（非用户拖）时拉回保存位置。
        判据：岛当前位置离保存位置 >30px，且 5 秒内没有用户拖拽 → 幽灵屏挪的 → 拉回。
        用户刚拖过（5 秒内）就不动，避免跟手。"""
        import time
        icon = self.icon
        saved = self.settings.appearance.icon_pos
        if not saved:
            return
        try:
            sx, sy = int(saved[0]), int(saved[1])
        except Exception:
            return
        cx, cy = icon.x(), icon.y()
        if abs(cx - sx) > 30 or abs(cy - sy) > 30:
            if time.time() - self._last_user_drag > 5:
                icon.move(sx, sy)
                icon.clamp_to_screen()
                self._follow_panel()

    def _open_settings_page(self) -> None:
        """打开设置页（独立窗口）：放在岛的旁边，夹进虚拟桌面（跨屏也放得下）。"""
        page = getattr(self, "settings_page", None)
        if page is None:
            return
        icon = self.icon
        ix, iy = icon.x(), icon.y()
        iw, ih = icon.width(), icon.height()
        pw, ph = page.width(), page.height()
        vb = icon._clamp_bounds()
        # 摆放：面板永远在岛的右侧，所以设置页优先放岛的左侧（互不压）；
        # 若岛在副屏，则把设置页放到主屏居中——不压副屏上的岛/面板/你正在用的窗口。
        from PySide6.QtGui import QGuiApplication
        primary = QGuiApplication.primaryScreen()
        pg = primary.geometry() if primary else None
        on_primary = pg is not None and pg.left() <= ix < pg.right() and pg.top() <= iy < pg.bottom()
        if on_primary:
            x = ix - pw - 12
            if x < vb.left():
                x = ix + iw + 12
            y = iy + (ih - ph) // 2
        elif pg is not None:
            x = pg.left() + (pg.width() - pw) // 2
            y = pg.top() + (pg.height() - ph) // 2
        else:
            x = ix - pw - 12
            y = iy + (ih - ph) // 2
        x = min(max(x, vb.left()), max(vb.left(), vb.right() - pw))
        y = min(max(y, vb.top()), max(vb.top(), vb.bottom() - ph))
        page.move(int(x), int(y))
        page.show()
        page.raise_()
        page.activateWindow()

    def _quit(self) -> None:
        self.hotkeys.unregister()
        self.panel_hotkeys.unregister()
        self.rescan_hotkeys.unregister()
        QApplication.instance().quit()

    def save(self) -> None:
        try:
            self.settings.save(self.settings_path)
        except Exception:
            pass
