"""PySide6 覆盖层：风险框 + 等级/类型提示卡 + 展开卡（分析/建议/接受/拒绝）。

实现要点（对应 docs/03 §2.3）：
  * 一个覆盖整个虚拟桌面的无边框透明置顶窗口，**默认鼠标穿透**，不抢焦点、不进任务栏。
  * 只有"鼠标落在卡片/按钮上"时才临时关闭穿透 —— 用定时轮询光标位置切换 WS_EX_TRANSPARENT。
  * 坐标：内部一律物理像素；绘制前按所在显示器的缩放比换算成 Qt 的逻辑像素。
  * 等级配色按 D1 决策：高=红、中=琥珀、低=白（白胶囊+深字+描边+投影），另支持高对比模式。
"""

from __future__ import annotations

import ctypes
import time
from dataclasses import dataclass, field

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QGuiApplication, QLinearGradient, QPainter, QPainterPath, QPen, QRegion
from PySide6.QtWidgets import QApplication, QWidget

import win32con
import win32gui

user32 = ctypes.WinDLL("user32", use_last_error=True)


class _RECT(ctypes.Structure):
    """Win32 RECT（子窗口几何用；与 winapi.RECT 同布局）。"""
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _POINT(ctypes.Structure):
    """Win32 POINT。"""
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def _bind_child_api() -> None:
    """2026-11-15 物理跟随：绑定子窗口相关 API 的 argtypes（避免 64 位句柄截断）。"""
    if getattr(_bind_child_api, "done", False):
        return
    user32.SetParent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    user32.SetParent.restype = ctypes.c_void_p
    user32.GetClientRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(_RECT)]
    user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(_RECT)]
    user32.ClientToScreen.argtypes = [ctypes.c_void_p, ctypes.POINTER(_POINT)]
    user32.MoveWindow.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                  ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    user32.GetDC.argtypes = [ctypes.c_void_p]
    user32.GetDC.restype = ctypes.c_void_p
    user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _bind_child_api.done = True

# SetWindowDisplayAffinity 取值：让覆盖层**不被自己的截图采到**，
# 否则我们画出来的框和卡片会进入下一轮 OCR，形成自我污染。
WDA_NONE = 0x00000000
WDA_MONITOR = 0x00000001
WDA_EXCLUDEFROMCAPTURE = 0x00000011


# --------------------------------------------------------------------------- 等级样式

@dataclass(frozen=True)
class LevelStyle:
    key: str
    label: str
    accent: str          # 框线 / 胶囊底色
    pill_text: str       # 胶囊文字色
    border: str          # 胶囊描边（保证浅色底可见）


LEVEL_STYLES: dict[str, LevelStyle] = {
    "HIGH": LevelStyle("HIGH", "高风险", "#B42332", "#FFFFFF", "#8E1A26"),
    "MEDIUM": LevelStyle("MEDIUM", "中风险", "#D99000", "#3B2A00", "#A87300"),
    "LOW": LevelStyle("LOW", "低风险", "#FFFFFF", "#16253B", "#8A97A8"),
}
HIGH_CONTRAST_LOW = LevelStyle("LOW", "低风险", "#5B6B80", "#FFFFFF", "#39485C")

LEVEL_CN = {"HIGH": "高风险", "MEDIUM": "中风险", "LOW": "低风险"}

# 液态玻璃（与悬浮「灵动岛」/设置面板同材质）：风险详情卡用它，不再是白底
_GLASS_TOP = (19, 26, 40)
_GLASS_BOTTOM = (9, 12, 20)
_GLASS_ALPHA_TOP = 238
_GLASS_ALPHA_BOTTOM = 222


@dataclass
class Hit:
    """一条待显示的风险命中（屏幕物理像素坐标）。"""

    hit_id: str
    rect: tuple[int, int, int, int]
    level: str
    risk_type: str
    risk_name: str = ""
    evidence: str = ""
    reason: str = ""
    suggestion: str = ""
    suggested_clause: str = ""
    confidence: float = 0.0
    source: str = "RULE"
    expanded: bool = False
    decision: str | None = None      # accept | reject | None
    # 原文红字标注：**只标出有问题的关键词**（不是整段替换），
    # 每项 {"rect": 屏幕物理像素框, "text": 关键词原文, "font_px": 字号估计}
    marks: list[dict] = field(default_factory=list)
    bg_color: tuple[int, int, int] | None = None   # 采样到的纸张底色 (B, G, R)
    font_size: int = 15                            # 估计的字号（屏幕物理像素）
    revision_undoable: bool = False                # 是否还在撤销窗口内
    reference_name: str = ""                       # ContractMind 标准条款库参考条文
    reference_text: str = ""
    reference_code: str = ""
    # ── ContractMind 风险条目里的信息（本地规则没有时为空/0；卡片靠它显示"第二条·第1页·企业规则·86%"）──
    page_number: int = 0
    clause_number: str = ""                        # 条款号（第二条 / 第五条…）
    category: str = ""                             # 对方的分类（付款 / 解除…），卡片第 2 行显示
    potential_impact: str = ""
    source_label: str = ""
    risk_confidence: float = 0.0                   # 对方的 confidence（注意别和"定位置信度"confidence 混用）
    risk_id: int = 0                               # 对方的 RiskFinding.id（正确/误报/修正要用它）
    contract_id: int = 0
    ai_state: str = ""                             # "" | asking | done | failed —— "询问 AI 助手"的状态
    ai_text: str = ""
    ai_variant: str = ""                           # AI 助手给的建议条款（作为备选方案）
    ai_retried: bool = False                       # 已为"凑第二个方案"再问过一次 AI
    fb_note: str = ""                              # 反馈结果小字（已回传：误报 …）
    # 「建议修改方案」的备选（按下"接受并修订"之后才出现，样式和上面按钮一致的长方形）
    variants: list[dict] = field(default_factory=list)
    variants_open: bool = False                    # 是否已经按下"接受并修订"、展开了方案列表

    def suggestion_text(self, index: int | None = None) -> str:
        """第 index 个备选（1 起）的建议内容；不传就用默认那个。

        **明确要第 N 个却不存在时返回空**，绝不回退到"修改方向"——
        修改方向是指路，不是条款，拿它替换原文会把合同写成一句指导语。
        """
        if index:
            if 1 <= index <= len(self.variants):
                return str(self.variants[index - 1].get("text") or "").strip()
            return ""
        return (self.suggested_clause or self.suggestion or "").strip()

    @property
    def title(self) -> str:
        return self.risk_name or self.risk_type


# --------------------------------------------------------------------------- 窗口

class OverlayWindow(QWidget):
    """全屏透明覆盖层。"""

    decision_made = Signal(str, str)          # (hit_id, action)
    hit_activated = Signal(str)               # 点击卡片主体
    feedback_made = Signal(str, str)          # (hit_id, correct|wrong|fix) —— 回传"判断准确吗"
    ask_ai_requested = Signal(str)            # (hit_id) —— 询问 AI 助手（问原因/依据）
    clause_requested = Signal(str)            # (hit_id) —— 请 AI **按修改方向**生成可替换条款
    suggestion_clicked = Signal(str, int)     # (hit_id, 方案号 1..3) —— 点了圈/气泡：用该方案替换文档

    # 「建议修改方案」：卡片"接受并修订"那一排给 3 个备选（圈1/圈2/圈3），
    # 悬停弹气泡显示该方案内容（挪开消失），点圈或点气泡就用它替换原文。
    VARIANT_R = 11                            # 圈的半径（逻辑像素）
    BUBBLE_W = 320                            # 气泡宽度
    BUBBLE_MAX_LINES = 6
    MAX_VARIANTS = 3

    CARD_WIDTH = 268
    CARD_PAD = 10
    # 这几行由 _card_rows() 推出来，并在自检里断言"常量 == 算式"（防漂移）
    CARD_MIN_HEIGHT = 130                    # 后台结论、收起态（含反馈按钮排），= _card_rows 算出来的值
    CARD_MIN_HEIGHT_NO_FEEDBACK = 104        # 本地结论，收起态（没有反馈按钮排）
    REFERENCE_BLOCK_HEIGHT = 40               # 兼容旧用法：展开态里"参考条文"的基准高度
    AI_BLOCK_HEIGHT = 62                      # 兼容旧用法：展开态里"AI 回答"的基准高度
    M3_BLOCK_HEIGHT = 30                      # 展开后"拒绝 / 接受并修订"那一排
    PILL_HEIGHT = 20
    BTN_H = 22
    SECTION_LABEL_H = 13                      # 每块的小标题行高
    SECTION_MAX_LINES = 3                     # 每块正文最多几行（超出用 … 收尾，绝不截半句）

    # ------------------------------------------------------------- 文字测量
    def _section_height(self, text: str, width: int, max_lines: int | None = None) -> int:
        """一块"小标题 + 正文"需要多高——**按实际文字量出来**，不是写死 34px。

        写死的后果实测过：两行的"潜在影响/建议修改"被裁掉半句，展开看起来就是坏的。
        """
        limit = max_lines or self.SECTION_MAX_LINES
        fm = QFontMetrics(QFont("Microsoft YaHei", 8))
        inner = max(60, width - 20)
        rect = fm.boundingRect(QRect(0, 0, inner, 10000),
                               int(Qt.TextWordWrap) | int(Qt.AlignTop), text or "")
        line_h = max(1, fm.lineSpacing())
        lines = max(1, min(limit, int(round(rect.height() / line_h)) or 1))
        return self.SECTION_LABEL_H + lines * line_h
    GAP = 12

    def __init__(self, display, high_contrast: bool = False, exclude_from_capture: bool = True,
                 revision_mode: str = "cover", parent_hwnd: int | None = None):
        super().__init__(None)
        self.display = display
        self.high_contrast = high_contrast
        self.exclude_from_capture = exclude_from_capture
        self.revision_mode = revision_mode if revision_mode in ("cover", "contrast") else "cover"
        self.capture_excluded = False
        # 2026-11-15 物理跟随：非 0 = 本窗口是目标窗口（WPS）的子窗口。
        # OS 让子窗口随父窗口一起移动/缩放（零轮询、零延迟）；坐标全部用父窗口
        # 客户区空间（= PrintWindow/OCR 空间，150% 屏上与物理像素 1:1）。
        self.parent_hwnd = int(parent_hwnd) if parent_hwnd else 0
        self._attached = False
        self._follow_installed = False  # 2026-11-15 Option B：wndproc 跟随钩子是否已装
        self._child_scale_cache = 0.0
        self.hits: list[Hit] = []
        self.clip_rect: tuple[int, int, int, int] | None = None  # 2026-11-12：文档可视区裁剪（物理像素）
        self.status_text = "监控中"
        self._interactive_rects: list[tuple[int, int, int, int]] = []   # 逻辑像素
        self._card_layout: dict[str, tuple[int, int, int, int]] = {}
        self._click_through = True
        self.enabled = True
        self._hover_hit_id: str | None = None      # 仅用于"框线高亮"这个视觉提示
        self._hover_variant: tuple[str, int] | None = None   # (hit_id, 圈号)：鼠标停在哪个备选圈上
        self._card_hit_id: str | None = None       # 真正在显示的提示卡（右键点开、左键收起）
        self._popup_pos: tuple[int, int] | None = None
        self._cursor: tuple[int, int] = (0, 0)
        self._hover_until: float = 0.0
        self.hover_cards = True          # 保留：是否允许出现提示卡（设置里可关）
        self.border_width = 1.0          # 框线宽度（用户要求：细一点）
        self.border_alpha = 110          # 常态描边不透明度（0-255，用户要求：别太明显）
        self.hover_alpha = 235           # 悬停时描边不透明度
        self.hover_grace_ms = 550        # 已不用于卡片显示，保留以兼容旧设置
        self.hover_pad_x = 12            # 悬停判定区左右外扩（逻辑像素）
        self.hover_pad_y = 14            # 上下外扩：命中框往往只有十几像素高
        self.right_click_pad = 6         # 右键命中判定的额外容差（物理像素，纵向）
        self.keyword_marks = False       # 是否在正文上就地把关键词标红（用户要求默认关）
        self._rbutton_down = False       # 轮询兜底用：上一帧右键是否按下
        self._lbutton_down = False

        flags = (
            Qt.FramelessWindowHint
            | Qt.Tool
            | Qt.WindowTransparentForInput
            | Qt.WindowDoesNotAcceptFocus
        )
        # 2026-11-15 Option B：overlay 恒为顶层窗口（TOPMOST），锚定目标窗口客户区原点，
        # 目标 wndproc 被 subclass 实现零延迟跟随（见 sentinel/follow.py）。
        flags |= Qt.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setMouseTracking(True)

        # 2026-11-11 跨屏修复：不用 Qt 的 virtualGeometry()——它会把"幽灵屏"算进虚拟桌面
        #（实测：左侧有一块 Windows 已不计入虚拟桌面的 1920×1080 屏，Qt 仍认它），
        # overlay 原点被拖到 -1280 逻辑像素，所有标注框整体左移、落不到正文上。
        # 改用 DisplayManager（应用坐标唯一权威）的 virtual_bounds 换算逻辑像素，
        # overlay 原点永远与虚拟桌面原点重合，框就画在采集到的位置。
        self.setGeometry(self._compute_overlay_geometry())

        self._timer = QTimer(self)
        self._timer.setInterval(60)
        self._timer.timeout.connect(self._poll_cursor)
        self._timer.start()

        # 定期重新置顶：Windows 上系统输入面板（TabTip 的 ShellHandwritingCanvas 等）
        # 会插到 z 序最上面，把我们的覆盖层压下去（真机实测过）。
        self._topmost_timer = QTimer(self)
        self._topmost_timer.setInterval(1500)
        self._topmost_timer.timeout.connect(self.raise_topmost)
        self._topmost_timer.start()

        # 2026-11-12 跨屏自动跟随：屏幕增删/分辨率变化时，DisplayManager 重新枚举，
        # overlay 自动 resize 到新的 virtual_bounds（逻辑像素），不用重启 demo。
        # 旧 bug：overlay 只在 __init__ 按当时的屏幕建一次，接上第二块屏后不扩，
        # 右屏的标注框就出界（用户反馈"不能跨屏幕"）。
        self._monitor_timer = QTimer(self)
        # 2026-11-15 子窗口模式：100ms 轮询父窗口客户区大小（WPS 改窗口大小时及时跟上）；
        # 顶层模式：3s 虚拟桌面同步（旧逻辑）。
        self._monitor_timer.setInterval(100 if self.parent_hwnd else 3000)
        self._monitor_timer.timeout.connect(self._sync_overlay_geometry)
        self._monitor_timer.start()

        # 鼠标穿透看门狗：独立于主轮询，防止"可点"状态卡住导致整屏点不动（见方法注释）
        self._through_timer = QTimer(self)
        self._through_timer.setInterval(500)
        self._through_timer.timeout.connect(self._click_through_watchdog)
        self._through_timer.start()

    def _compute_overlay_geometry(self) -> QRect:
        """overlay 几何：子窗口模式 = 父窗口客户区（逻辑像素）；顶层模式 = 虚拟桌面（旧逻辑）。

        2026-11-15 物理跟随：子窗口坐标 = 父窗口客户区空间（1:1 无缩放，实测）；
        逻辑像素 = 客户区 / 系统DPI比例（144/96=1.5），Qt 按 dpr=1.5 渲染回物理像素。
        2026-11-11 跨屏修复沿用（顶层模式）：不用 Qt virtualGeometry()（幽灵屏会把原点拖到 -1280），
        用 DisplayManager.virtual_bounds()（物理像素）/ scale 换算，原点恒与虚拟桌面原点重合。
        """
        if self.parent_hwnd:
            _bind_child_api()
            cr = _RECT()
            if user32.GetClientRect(ctypes.c_void_p(self.parent_hwnd), ctypes.byref(cr)):
                s = self._child_scale()
                return QRect(0, 0, max(1, int(cr.right / s)), max(1, int(cr.bottom / s)))
        try:
            vb = self.display.virtual_bounds()          # 物理像素，如 (0, 0, 7680, 2160)
            s = self.display.scale_at(0, 0) or 1.0
            return QRect(int(vb[0] / s), int(vb[1] / s), int((vb[2] - vb[0]) / s), int((vb[3] - vb[1]) / s))
        except Exception:
            return QGuiApplication.primaryScreen().virtualGeometry()

    def _sync_follow_geometry(self) -> None:
        """2026-11-15 Option B：把 overlay 窗口同步到目标客户区原点 + 客户区大小（GUI 线程）。

        零延迟跟随由 wndproc subclass（follow.py，同一次消息派发里 MoveWindow）负责；
        本方法是 100ms 兜底：subclass 漏掉的场景（WPS 内部重定位、最小化还原、
        窗口缩放 → 客户区尺寸变化）在这里纠正。漂移 <2px 不动（避免与 subclass 打架）。
        """
        _bind_child_api()
        cr = _RECT()
        if not user32.GetClientRect(ctypes.c_void_p(self.parent_hwnd), ctypes.byref(cr)):
            return
        pt = _POINT(0, 0)
        if not user32.ClientToScreen(ctypes.c_void_p(self.parent_hwnd), ctypes.byref(pt)):
            return
        ox, oy = int(pt.x), int(pt.y)
        if ox < -30000:  # 最小化窗口（-32000）：不追
            return
        cw, ch = int(cr.right), int(cr.bottom)
        s = self._child_scale()
        try:
            vb = self.display.virtual_bounds()
            vs = self.display.scale_at(0, 0) or 1.0
            vl, vt = int(vb[0] / vs), int(vb[1] / vs)
        except Exception:
            vl, vt = 0, 0
        target = QRect(int((ox - vl) / s), int((oy - vt) / s),
                       max(1, int(cw / s)), max(1, int(ch / s)))
        # 2026-11-15：漂移判定用真实原生窗口矩形——Qt 的 geometry() 是内部值，不反映
        # 外部搬动（最小化停泊到 (-32000,-32000) 时 Qt 仍记着旧值 → 检不出漂移 → 僵尸态）。
        nr = _RECT()
        if not user32.GetWindowRect(ctypes.c_void_p(int(self.winId())), ctypes.byref(nr)):
            return
        nl, nt = int(nr.left), int(nr.top)
        nw, nh = int(nr.right - nr.left), int(nr.bottom - nr.top)
        tl, tt = int((nl - vl) / s), int((nt - vt) / s)
        tw, th = int(nw / s), int(nh / s)
        if (abs(tl - target.x()) > 2 or abs(tt - target.y()) > 2
                or abs(tw - target.width()) > 1 or abs(th - target.height()) > 1):
            # 最小化态（WS_MINIMIZE）先 SW_RESTORE，否则回不来可见态
            if user32.IsIconic(ctypes.c_void_p(int(self.winId()))):
                user32.ShowWindow(ctypes.c_void_p(int(self.winId())), 9)  # SW_RESTORE
            # 2026-11-15：直接原生 SetWindowPos（物理坐标）——Qt setGeometry 在内部值
            # 未变时会跳过原生调用（外部搬动/最小化还原后 Qt 仍记旧值 → 窗口卡住）。
            user32.SetWindowPos(ctypes.c_void_p(int(self.winId())), 0, ox, oy, cw, ch,
                                0x0010)  # SWP_NOACTIVATE

    def _sync_overlay_geometry(self) -> None:
        """子窗口模式：轮询父窗口客户区大小，变了就 resize（WPS 改窗口大小 → 覆盖层跟上）。
        顶层模式：2026-11-12 跨屏自动跟随——每 3s 重新枚举显示器；virtual_bounds 变了就 resize。
        旧 bug：overlay 只在 __init__ 按当时的屏幕建一次，接上/拔掉第二块屏后不扩缩，
        另一块屏上的标注框出界（用户反馈"不能跨屏幕"）。
        """
        if self.parent_hwnd:
            # 2026-11-15 Option B：顶层窗口，100ms 兜底跟随（零延迟跟随在 follow.py 的 subclass 里）
            self._sync_follow_geometry()
            return
        try:
            self.display.refresh()
        except Exception:
            return
        new_geo = self._compute_overlay_geometry()
        if new_geo != self.geometry():
            self.setGeometry(new_geo)

    def raise_topmost(self) -> None:
        try:
            hwnd = int(self.winId())
            if self.parent_hwnd:
                _bind_child_api()
                actual = int(user32.GetParent(ctypes.c_void_p(hwnd)) or 0)
                if actual == self.parent_hwnd:
                    # 遗留真子窗口模式：提到同级最上（Option B 下不会走到这）
                    SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE = 0x0001, 0x0002, 0x0010
                    user32.SetWindowPos(ctypes.c_void_p(hwnd), ctypes.c_void_p(1), 0, 0, 0, 0,
                                        SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE)
                    return
            # 2026-11-15：自愈“可见但最小化”僵尸态（SW_SHOW 不清 WS_MINIMIZE）
            if user32.IsIconic(ctypes.c_void_p(hwnd)):
                user32.ShowWindow(ctypes.c_void_p(hwnd), 9)  # SW_RESTORE
            # 2026-11-15 Option B：顶层窗口 → 全局 TOPMOST
            HWND_TOPMOST = -1
            SWP_NOMOVE, SWP_NOSIZE, SWP_NOACTIVATE = 0x0002, 0x0001, 0x0010
            user32.SetWindowPos(
                ctypes.c_void_p(hwnd), ctypes.c_void_p(HWND_TOPMOST), 0, 0, 0, 0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
            )
        except Exception:
            pass

    # ------------------------------------------------------------------ 数据
    def _install_wndproc(self) -> None:
        """2026-11-20 Win32 子类化：接管覆盖层自己的 WndProc。

        Qt 的 nativeEvent 收不到 WM_NCHITTEST（被 Qt 内部消费），所以直接换掉窗口
        过程函数：卡片/框上返回 HTCLIENT（可吞右键），其余返回 HTTRANSPARENT（穿透）。
        左键落在框上时转发给 WPS，保证仍能选字/放光标。
        """
        if getattr(self, "_wndproc_proc", None) is not None:
            return
        try:
            import ctypes as _ct
            import ctypes.wintypes as _wt
            u32 = _ct.windll.user32
            u32.GetWindowLongPtrW.restype = _ct.c_void_p
            u32.GetWindowLongPtrW.argtypes = [_wt.HWND, _ct.c_int]
            u32.CallWindowProcW.restype = _ct.c_ssize_t
            u32.CallWindowProcW.argtypes = [_ct.c_void_p, _wt.HWND, _wt.UINT, _wt.WPARAM, _wt.LPARAM]
            u32.SetWindowLongPtrW.restype = _ct.c_void_p
            u32.SetWindowLongPtrW.argtypes = [_wt.HWND, _ct.c_int, _ct.c_void_p]
            hwnd = int(self.winId())
            self._wndproc_hwnd = hwnd
            self._wndproc_old = u32.GetWindowLongPtrW(hwnd, -4)
            WNDPROC = _ct.WINFUNCTYPE(_ct.c_ssize_t, _wt.HWND, _wt.UINT, _wt.WPARAM, _wt.LPARAM)
            def _proc(h, msg, wparam, lparam):
                try:
                    if msg == 0x0084:  # WM_NCHITTEST
                        x = _ct.c_short(lparam & 0xFFFF).value
                        y = _ct.c_short((lparam >> 16) & 0xFFFF).value
                        _recv = self._hit_test_receive(x, y)
                        _n = getattr(self, "_nch_n", 0)
                        if _n < 12:
                            self._nch_n = _n + 1
                            print(f"[wp-nch] @({x},{y}) recv={_recv}", flush=True)
                        return 1 if _recv else -1
                    if msg == 0x0204:  # WM_RBUTTONDOWN
                        _n = getattr(self, "_rb_n", 0)
                        if _n < 6:
                            self._rb_n = _n + 1
                            print("[wp-rb] WM_RBUTTONDOWN", flush=True)
                    if msg == 0x0204:  # WM_RBUTTONDOWN
                        if self._handle_right_click():
                            return 0
                    if msg == 0x0201:  # WM_LBUTTONDOWN
                        if self._handle_left_down():
                            return 0
                except Exception:
                    pass
                return u32.CallWindowProcW(self._wndproc_old, h, msg, wparam, lparam)
            self._wndproc_proc = WNDPROC(_proc)
            u32.SetWindowLongPtrW(hwnd, -4, self._wndproc_proc)
            print("[wndproc] overlay subclass installed", flush=True)
        except Exception as e:
            print(f"[wndproc] install failed: {type(e).__name__}: {e}", flush=True)

    def _handle_left_down(self) -> bool:
        from .winapi import cursor_pos
        cx, cy = cursor_pos()
        if self.handle_card_click(cx, cy):
            return True
        if self.hit_at_physical(cx, cy) is not None:
            self._forward_left_to_wps()
            return True
        return False

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._apply_capture_exclusion()
        # self._install_wndproc()  # 2026-11-20：Qt 会覆盖类级 wndproc，子类化无效，停用
        if self.parent_hwnd:
            # 2026-11-15 Option B：顶层窗口（无原生父）；show 时同步位置/尺寸到客户区原点
            self._sync_follow_geometry()

    def attach_to_parent(self, hwnd: int) -> None:
        """2026-11-15 Option B：（重新）锚定到 hwnd——顶层窗口 + wndproc subclass 零延迟跟随。

        可在 show 前/后调用（懒挂载：启动时目标窗口还没找到就先按顶层模式跑，
        引擎找到目标后调本方法切换到物理跟随；目标窗口换了也用它重锚）。
        幂等：同一 hwnd 重复锚定是 no-op。
        """
        hwnd = int(hwnd)
        if self.parent_hwnd == hwnd and self._follow_installed:
            return
        self.parent_hwnd = hwnd
        self._attached = True
        # 2026-11-15：_monitor_timer 切 100ms（位置/尺寸兜底跟随；零延迟跟随在 follow.py）
        # 2026-11-15：30ms 跟随 tick（~2 帧）——Wndproc 钩子在 WPS 上不稳定（Qt 会重写
        # 类级 wndproc），高频 tick 是保底：拖动/改大小延迟 ≤30ms，肉眼无感。
        self._monitor_timer.setInterval(30)
        self._install_follow(hwnd)
        if self.isVisible():
            self._sync_follow_geometry()
        print(f"[overlay] 顶层跟随: {hwnd}（客户区原点锚定 + wndproc 零延迟跟随）", flush=True)

    def _attach_to_parent(self) -> None:
        """2026-11-15 Option B：不做 SetParent（顶层窗口）；只同步位置/尺寸到目标客户区原点。"""
        self._sync_follow_geometry()

    def _install_follow(self, hwnd: int) -> None:
        """在目标窗口上装 wndproc subclass：窗口一移动就同步移动 overlay（零轮询、零延迟）。

        mover 跑在目标窗口（WPS）的线程上，只做纯 Win32 调用（GetClientRect/
        ClientToScreen/MoveWindow，不碰 Qt）；overlay 的 hwnd 在安装时捕获。
        """
        from . import follow
        hwnd_me = int(self.winId())
        target = int(hwnd)

        def _mover(wx: int, wy: int, cx: int, cy: int, no_size: bool) -> None:
            try:
                _bind_child_api()
                cr = _RECT()
                if user32.GetClientRect(ctypes.c_void_p(target), ctypes.byref(cr)):
                    pt = _POINT(0, 0)
                    if user32.ClientToScreen(ctypes.c_void_p(target), ctypes.byref(pt)):
                        user32.MoveWindow(ctypes.c_void_p(hwnd_me), int(pt.x), int(pt.y), 0, 0,
                                          0x0001 | 0x0010)  # SWP_NOSIZE | SWP_NOACTIVATE
            except Exception:
                pass

        if follow.install(target, _mover):
            self._follow_installed = True
            import atexit
            atexit.register(follow.uninstall, target)  # 进程退出时恢复 WPS 原 wndproc
            # 2026-11-15：把这个窗口的窗口级 wndproc 槽重置回 0（它的原始状态；
            # 旧版本曾把 hook 装在这里，进程重启后会留下悬空指针 → 所有消息打向死进程）。
            user32.SetWindowLongPtrW(target, -4, 0)

    def _apply_capture_exclusion(self) -> None:
        """把覆盖层从"屏幕采集"里排除掉（Win10 2004+）。

        没有这一步，我们自己的框/卡片会被下一帧截到并送进 OCR —— 自我污染。
        """
        if not self.exclude_from_capture:
            self.capture_excluded = False
            return
        hwnd = int(self.winId())
        try:
            if user32.SetWindowDisplayAffinity(ctypes.c_void_p(hwnd), WDA_EXCLUDEFROMCAPTURE):
                self.capture_excluded = True
                return
            if user32.SetWindowDisplayAffinity(ctypes.c_void_p(hwnd), WDA_MONITOR):
                self.capture_excluded = True
                return
        except Exception:
            pass
        self.capture_excluded = False

    def set_hits(self, hits: list[Hit]) -> None:
        old = self.hits
        if hits == old:
            # 2026-11-12 延迟重构：没变就不重绘。原来 16ms sync 无条件调这里 → 无条件
            # 全窗重绘（5120×1440 透明窗，实测 8-19ms/次）→ 事件循环饱和、sync 自己
            # 被拖到 ~44ms 才触发一次（框更新率掉到 ~23Hz）。
            return
        self.hits = hits
        # 卡片对应的那条被换掉了就收起（否则会挂着一张没有归属的卡）
        if self._card_hit_id and not any(h.hit_id == self._card_hit_id for h in hits):
            self._card_hit_id = None
            self._popup_pos = None
        if self._hover_variant and not any(h.hit_id == self._hover_variant[0] for h in hits):
            self._hover_variant = None
        self._layout_cards()
        self._repaint_boxes(old, hits)  # 2026-11-12：局部重绘（只画新旧框的并集区）
        # 2026-11-19（用户反馈「每次异步都卡卡的」）：这里原本是同步 repaint() 整窗重绘
        # （1922×1418 透明窗实测 68ms，直接卡住 GUI 线程 → perf-sync jitter 42~68ms）。
        # 上面 _repaint_boxes 已经把「新旧框并集 + 胶囊区」都失效了，整窗重绘是冗余的；
        # 去掉后数量变化也只重绘变化区域，OCR 结果落地时不再整窗卡一下。

    def _repaint_boxes(self, old_hits, new_hits) -> None:
        """2026-11-12 延迟重构：局部重绘——新旧框位置并集 + 状态 chip 区。

        overlay 是 5120×1440 的整屏透明窗：全窗重绘 8-19ms（DWM 合成 740 万像素），
        框本身只占几十像素。只失效相关区域后重绘 ~1-3ms，事件循环不再饱和，
        16ms sync 定时器才能准时触发（框更新率 ~23Hz → 60Hz）。
        """
        pad = 16  # 余量盖住发光/阴影（_draw_hit 的辉光外扩 ~8-12px）
        regions: list[QRect] = []
        for h in list(old_hits or []) + list(new_hits or []):
            x0, y0, x1, y1 = self._to_logical_rect(h.rect)
            regions.append(QRect(int(x0) - pad, int(y0) - pad,
                                 max(1, int(x1 - x0) + 2 * pad), max(1, int(y1 - y0) + 2 * pad)))
        try:
            text = (f"{self.status_text} · {len(self.hits)} 条" if self.status_text
                    else f"{len(self.hits)} 条")
            w = int(QFontMetrics(QFont("Microsoft YaHei", 8)).horizontalAdvance(text)) + 20
            regions.append(QRect(self.width() - w - 14 - pad, 14 - pad, w + 2 * pad, 24 + 2 * pad))
        except Exception:
            pass
        if not regions:
            self.update()
            return
        # 2026-11-12：用 QRegion（多矩形并集）而不是 QRect.united（包围盒）——
        # 框散落在文档各处时，包围盒会膨胀到几乎整屏（5120×1440），等于全窗重绘；
        # QRegion 只保留各小块，重绘量 ∝ 实际像素。
        region = QRegion()
        for r in regions:
            region = region.united(QRegion(r))
        self.update(region)

    def set_clip(self, rect: tuple[int, int, int, int] | None) -> None:
        """2026-11-12：裁剪区（物理像素）——框被文档可视边框裁掉：滚出边框即隐藏。"""
        if rect != self.clip_rect:
            self.clip_rect = rect
            self.update()

    def clear(self) -> None:
        self.hits = []
        self.clip_rect = None
        self._card_hit_id = None
        self._popup_pos = None
        self._hover_variant = None
        self._card_layout = {}
        self._interactive_rects = []
        self.update()

    def set_enabled(self, enabled: bool) -> None:
        """总开关：关闭时完全不绘制（分析可以照常进行，只是不显示）。"""
        self.enabled = bool(enabled)
        if not self.enabled:
            self._hover_hit_id = None
            self._card_hit_id = None
            self._popup_pos = None
            self._interactive_rects = []
            self._set_click_through(True)
        self.update()

    def last_drawn_rects(self) -> list[tuple[int, int, int, int]]:
        """返回"当前画面上已经画出来的区域"（屏幕物理像素）：框、弹窗、状态胶囊。

        用于防自污染：当允许被截图（远程/串流需要）时，这些区域里的字会被我们自己
        OCR 到，必须排除，否则会把标注内容当成新的合同条款。
        """
        out: list[tuple[int, int, int, int]] = []
        for hit in self.hits:
            # 2026-11-15 子窗口模式：hit.rect 在客户区空间（掩膜帧的 frame.rect 同空间）；
            # 顶层模式：hit.rect 本来就是屏幕空间（旧行为）。
            out.append(tuple(hit.rect))
            if self._card_visible(hit):
                out.append(self._local_to_client(self._card_rect_logical(hit)))
        # 状态胶囊（右上角；逻辑坐标 → 与客户区/屏幕同一空间）
        chip_w = 320
        off = 20
        out.append(self._local_to_client((self.width() - chip_w - off, 0, chip_w, 40)))
        return out

    def set_status(self, text: str) -> None:
        if text == self.status_text:
            return  # 2026-11-12 延迟重构：没变不重绘（sync 每 16ms 都会调这里）
        old_text = self.status_text
        self.status_text = text
        try:
            # 2026-11-19 修（用户截图「两个胶囊叠在一起」）：原来只按**新文案宽度**做局部重绘，
            # 新文案比旧文案短时，旧胶囊左半截永远不会被重画 → 屏幕上留下两个叠着的胶囊。
            # 现在取「旧宽度 ∪ 新宽度」一起重绘，旧胶囊一定被擦干净。
            fm = QFontMetrics(QFont("Microsoft YaHei", 8))
            n = len(self.hits)
            def _pill_w(s: str) -> int:
                t = s if s and "条" in s else (f"{s} · {n} 条" if s else f"{n} 条")
                return int(fm.horizontalAdvance(t)) + 20
            w = max(_pill_w(text), _pill_w(old_text) if old_text else 0)
            self.update(QRect(self.width() - w - 14 - 16, 14 - 16, w + 32, 24 + 32))
        except Exception:
            self.update()

    def toggle_expand(self, hit_id: str) -> None:
        for hit in self.hits:
            if hit.hit_id == hit_id:
                hit.expanded = not hit.expanded
        self._layout_cards()
        self.update()

    def _layout_cards(self) -> None:
        """弹窗不再做"避让排布"：它跟着鼠标走，位置由 _popup_pos 决定。"""
        self._card_layout = {}
        self._interactive_rects = []

    def _popup_position_for(self, cursor: tuple[int, int], hit: Hit | None = None) -> tuple[int, int]:
        """弹窗位置：**横向贴着命中框**（不压正文），**纵向与框对齐**。

        注意：不再是"跟着鼠标走"。卡片现在由右键点开、左键收起，
        跟着鼠标会让它从你点的位置跑掉，也没法点里面的按钮。
        纵向对齐到框，还有个好处：窗口移动时卡片跟着框一起走（见 _card_rect_logical）。
        """
        w = self.CARD_WIDTH
        h = self._card_height(hit)
        sw, sh = self.width(), self.height()
        if hit is not None:
            bx, by, bw, bh = self._to_logical_rect(hit.rect)
            x = bx + bw + 14
            if x + w > sw - 8:
                x = bx - w - 14
            y = by + bh / 2 - h / 2
        else:
            x = cursor[0] + 20
            y = cursor[1] - 10
        x = max(8, min(x, sw - w - 8))
        y = max(8, min(y, sh - h - 8))
        return (int(x), int(y))

    def _card_rows(self, hit: "Hit") -> list[tuple[str, int, int]]:
        """卡片的行表：`[(键, 该行高度, 与上一行的间距), ...]`（自上而下）。

        **这是唯一真源**：算卡片高度、画卡片、判断点在哪，全都用它。
        以前"高度"和"排布"各算一遍，结果长文本时最后一段压到按钮上（实测差 6px）。
        """
        w = self.CARD_WIDTH
        rows: list[tuple[str, int, int]] = [
            ("title", self.PILL_HEIGHT, 3),
            ("meta", 14, 2),
            ("evidence", 16, 6),
        ]
        if hit.expanded:
            rows.append(("potential", self._section_height(hit.potential_impact or "—", w), 6))
            if hit.fb_note:
                rows.append(("fbn", 14, 2))
            rows.append(("suggest",
                           self._section_height(hit.suggestion or hit.suggested_clause or "—", w), 6))
            if hit.reference_text or hit.reference_name:
                rows.append(("reference", self._section_height(hit.reference_text or "", w), 6))
            if hit.ai_text or hit.ai_state == "asking":
                rows.append(("ai", self._section_height(hit.ai_text or "正在询问…", w, max_lines=4), 6))
        rows.append(("main", self.BTN_H, 4))          # 展开 ▾ / 询问 AI 助手
        if hit.risk_id:
            rows.append(("feedback", self.BTN_H, 4))  # 正确 / 误报 / 修正
        n_var = min(len(hit.variants), self.MAX_VARIANTS)
        if hit.expanded and hit.variants_open:
            # 按下"接受并修订"之后：把方案列成和他上面按钮一样的长方形，一行一个。
            # ⚠ 即使一个方案都还没有（正在等 AI 按修改方向生成）也要进这个分支——
            #   否则卡片会**悄悄退回上一屏**，用户按了按钮却什么都没发生（"窗口显示有问题"）。
            #   这时至少显示一行提示 + 一个"取消（返回）"，让人看得出正在生成、也能退出去。
            rows.append(("variants_hint", 13, 4))
            for i in range(1, n_var + 1):
                rows.append((f"variant{i}", self.BTN_H, 2 if i == 1 else 4))
            rows.append(("variants_cancel", self.BTN_H, 4))
        elif hit.expanded and hit.decision is not None:
            rows.append(("decision", self.BTN_H, 4))
        elif hit.expanded:
            rows.append(("m3", self.BTN_H, 4))        # 拒绝 / 接受并修订
        return rows

    def _card_height(self, hit: "Hit | None") -> int:
        """卡片高度 = 行高之和 + 间距 + 上下内边距（与 `card_layout` 同一份行表）。"""
        if hit is None:
            return self.CARD_MIN_HEIGHT
        rows = self._card_rows(hit)
        return (self.CARD_PAD * 2
                + sum(h for _k, h, _g in rows)
                + sum(g for _k, _h, g in rows[1:]))

    def card_layout(self, hit: "Hit", card: tuple[int, int, int, int]) -> dict:
        """卡片内各块的位置（逻辑像素绝对值）。

        **画、点击命中、算高度都用 `_card_rows()` 这一份行表**，自上而下排。
        以前按钮贴底、内容从上排，两边各算一遍高度，长文本时会差几个像素压到按钮上。
        """
        x, y, w, _h = card
        pad = self.CARD_PAD
        inner = w - pad * 2
        g: dict = {"pad": pad, "body": (x, y, w, _h)}
        cy = y + pad
        for key, row_h, gap in self._card_rows(hit):
            if key == "title":
                cy += 0                                  # 首行不留上间距
            else:
                cy += gap
            g[key] = (x + pad, cy, inner, row_h)
            cy += row_h
        return g

    # ------------------------------------------------------------------ 坐标
    def _child_scale(self) -> float:
        """2026-11-15 子窗口模式比例 = 系统 DPI/96（本机 144/96=1.5），跨屏固定。

        system-aware 进程：逻辑像素 × 该比例 = 系统 DPI 设备像素
        （150% 屏上与物理像素 1:1；100% 屏上由 DWM 统一缩回，父子同空间不失配）。
        """
        if self._child_scale_cache:
            return self._child_scale_cache
        s = 1.5
        # 2026-11-15：优先取父窗口所在监视器的 DPI（GetDpiForMonitor）——旧代码
        # GetDC(None) 取的是主屏 DPI，主屏与 WPS 所在屏比例不同时框会画错位置/大小。
        try:
            if self.parent_hwnd:
                mon = user32.MonitorFromWindow(ctypes.c_void_p(self.parent_hwnd), 2)  # MONITOR_DEFAULTTONEAREST
                dpi = ctypes.c_uint32()
                shcore = ctypes.windll.shcore
                shcore.GetDpiForMonitor.argtypes = [ctypes.c_void_p, ctypes.c_uint32,
                                                    ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint32)]
                shcore.GetDpiForMonitor.restype = ctypes.c_uint32
                if shcore.GetDpiForMonitor(mon, 0, ctypes.byref(dpi), None) == 0 and dpi.value >= 48:
                    s = max(0.5, dpi.value / 96.0)
        except Exception:
            pass
        if s == 1.5:
            try:
                gdi32 = ctypes.windll.gdi32
                dc = user32.GetDC(None)
                dpi = gdi32.GetDeviceCaps(dc, 88)  # LOGPIXELSX（主屏兜底）
                if dc:
                    user32.ReleaseDC(None, dc)
                if dpi >= 48:
                    s = max(0.5, dpi / 96.0)
            except Exception:
                pass
        self._child_scale_cache = s
        return s

    def _parent_origin(self) -> tuple[int, int]:
        """2026-11-15：父窗口（WPS）客户区原点的屏幕坐标（system-aware 空间 = 150% 屏物理像素）。"""
        if not self.parent_hwnd:
            return (0, 0)
        _bind_child_api()
        r = _RECT()
        if user32.GetWindowRect(ctypes.c_void_p(self.parent_hwnd), ctypes.byref(r)):
            return (r.left, r.top)
        return (0, 0)

    def _screen_to_local(self, x: int, y: int) -> tuple[int, int]:
        """屏幕坐标 → 本控件逻辑坐标（子窗口模式：先减父窗口原点再除比例）。"""
        if self.parent_hwnd:
            ox, oy = self._parent_origin()
            s = self._child_scale()
            return (int((x - ox) / s), int((y - oy) / s))
        s = self._scale_at(x, y) or 1.0
        vl, vt = self.display.virtual_bounds()[0], self.display.virtual_bounds()[1]
        return (int((x - vl) / s), int((y - vt) / s))

    def _local_to_client(self, rect) -> tuple[int, int, int, int]:
        """逻辑矩形 → 父窗口客户区坐标（子窗口模式）/ 屏幕坐标（顶层模式，旧行为）。
        供防自污染掩膜用：掩膜帧的 frame.rect 与它同一空间。"""
        if self.parent_hwnd:
            s = self._child_scale()
            x, y, w, h = rect
            return (int(x * s), int(y * s), int((x + w) * s), int((y + h) * s))
        s = self._scale_at(0, 0) or 1.0
        vl, vt = self.display.virtual_bounds()[0], self.display.virtual_bounds()[1]
        x, y, w, h = rect
        return (int(vl + x * s), int(vt + y * s), int(vl + (x + w) * s), int(vt + (y + h) * s))

    def _local_to_screen(self, rect) -> tuple[int, int, int, int]:
        """逻辑矩形 → 屏幕坐标（QA API 用）。"""
        if self.parent_hwnd:
            ox, oy = self._parent_origin()
            cx, cy, cr_, cb = self._local_to_client(rect)
            return (cx + ox, cy + oy, cr_ + ox, cb + oy)
        return self._local_to_client(rect)

    def _scale_at(self, x: int, y: int) -> float:
        if self.parent_hwnd:
            return self._child_scale()
        try:
            return max(0.5, float(self.display.scale_at(x, y)))
        except Exception:
            return 1.0

    def _to_logical_rect(self, rect: tuple[int, int, int, int]) -> tuple[float, float, float, float]:
        if self.parent_hwnd:
            # 2026-11-15 子窗口模式：rect 在父窗口客户区空间（= PrintWindow/OCR 空间）
            # → 逻辑 = / 比例（无原点偏移，客户区原点即 (0,0)）。
            s = self._child_scale()
            return (rect[0] / s, rect[1] / s, (rect[2] - rect[0]) / s, (rect[3] - rect[1]) / s)
        s = self._scale_at(rect[0], rect[1])
        vl, vt = self.display.virtual_bounds()[0], self.display.virtual_bounds()[1]
        return ((rect[0] - vl) / s, (rect[1] - vt) / s, (rect[2] - rect[0]) / s, (rect[3] - rect[1]) / s)

    def _ideal_card_rect(self, hit: Hit) -> tuple[int, int, int, int]:
        """不考虑避让时的理想位置（命中框右侧，空间不足则左侧）。"""
        bx, by, bw, bh = self._to_logical_rect(hit.rect)
        h = self._card_height(hit)
        x = int(bx + bw + self.GAP)
        screen_w = self.width()
        if x + self.CARD_WIDTH > screen_w - 8:
            x = int(max(8, bx - self.CARD_WIDTH - self.GAP))
        y = int(max(8, min(by, self.height() - h - 8)))
        return (x, y, self.CARD_WIDTH, h)

    def _card_rect_logical(self, hit: Hit) -> tuple[int, int, int, int]:
        """提示卡矩形：只有"当前被右键点开的那一条"才有卡。

        位置**每次按当前框重算**（而不是记住打开时的坐标），这样窗口移动、
        内容滚动时卡片会跟着框一起走，不会留在原地。
        """
        if hit.hit_id != self._card_hit_id:
            return (-9999, -9999, 10, 10)
        w = self.CARD_WIDTH
        h = self._card_height(hit)
        x, y = self._popup_position_for(self._cursor, hit)
        return (int(x), int(y), w, h)

    # ------------------------------- 建议修改方案：按下"接受并修订"后列出的长方形方案 + 悬停看全文
    def variant_row_logical(self, hit: Hit, index: int) -> tuple[float, float, float, float]:
        """第 index（1 起）个方案那一行的矩形（逻辑像素）——就是卡片上的一个长方形按钮。"""
        cx, cy, cw, ch = self._card_rect_logical(hit)
        if cx < -1000:
            return -9999.0, -9999.0, 1.0, 1.0
        g = self.card_layout(hit, (cx, cy, cw, ch))
        return tuple(float(v) for v in g.get(f"variant{index}", (-9999.0, -9999.0, 1.0, 1.0)))  # type: ignore[return-value]

    def variant_bubble_logical(self, hit: Hit, index: int) -> tuple[int, int, int, int]:
        """方案全文气泡：贴着那一行的外侧（右边放不下就放左边），高度按文字量算。"""
        rx, ry, rw, rh = self.variant_row_logical(hit, index)
        text = hit.suggestion_text(index)
        fm = QFontMetrics(QFont("Microsoft YaHei", 9))
        inner_w = self.BUBBLE_W - 24
        rect = fm.boundingRect(QRect(0, 0, inner_w, 10000),
                               int(Qt.TextWordWrap) | int(Qt.AlignTop), text or "（这条没有建议内容）")
        line_h = max(1, fm.lineSpacing())
        lines = max(1, min(self.BUBBLE_MAX_LINES, int(round(rect.height() / line_h)) or 1))
        h = 34 + lines * line_h + 26
        w = self.BUBBLE_W
        sw, sh = self.width(), self.height()
        card_x, _, card_w, _ = self._card_rect_logical(hit)
        x = card_x + card_w + 10
        if x + w > sw - 8:
            x = card_x - 10 - w
        if x < 8:
            x = max(8, min(card_x, sw - w - 8))
        y = int(ry + rh / 2 - h / 2)
        y = max(8, min(y, sh - h - 8))
        return int(x), int(y), int(w), int(h)

    def variant_at_physical(self, x_phys: int, y_phys: int) -> tuple[str, int] | None:
        """屏幕物理坐标 → (hit_id, 方案号)：点/悬停落在哪个方案行或它的气泡上。"""
        hit = next((h for h in self.hits if h.hit_id == self._card_hit_id), None)
        if hit is None or not hit.variants_open or not hit.variants:
            return None
        lx, ly = self._screen_to_local(x_phys, y_phys)
        pt = QPoint(lx, ly)
        # 气泡优先（同一时刻只画悬停的那一个，位置会重叠，不能都判）
        if self._hover_variant and self._hover_variant[0] == hit.hit_id:
            i = self._hover_variant[1]
            if QRectF(*self.variant_bubble_logical(hit, i)).contains(QPointF(pt)):
                return hit.hit_id, i
        for i in range(1, min(len(hit.variants), self.MAX_VARIANTS) + 1):
            rx, ry, rw, rh = self.variant_row_logical(hit, i)
            if rw > 0 and QRectF(rx, ry, rw, rh).contains(QPointF(pt)):
                return hit.hit_id, i
        return None

    def variant_rects_physical(self) -> dict:
        """各方案行/气泡的**屏幕物理矩形**（QA / 自动化点击用）。"""
        out: dict[str, dict] = {}
        hit = next((h for h in self.hits if h.hit_id == self._card_hit_id), None)
        if hit is None or not hit.variants or not hit.expanded or not hit.variants_open:
            return out
        def phys(rect):
            x, y, w, h = rect
            sx, sy, sr, sb = self._local_to_screen(rect)
            return [sx, sy, sr, sb]

        for i in range(1, min(len(hit.variants), self.MAX_VARIANTS) + 1):
            bx, by, bw, bh = self.variant_bubble_logical(hit, i)
            out[str(i)] = {
                "label": str(hit.variants[i - 1].get("label") or ""),
                "text": hit.suggestion_text(i)[:120],
                "row": phys(self.variant_row_logical(hit, i)),
                "bubble": phys((bx, by, bw, bh)),
            }
        return out

    def handle_suggest_click(self, x_phys: int, y_phys: int) -> bool:
        """点某个方案行或它的气泡 → 用那个方案替换文档（发信号，上层派回事件循环再改 Word）。"""
        got = self.variant_at_physical(x_phys, y_phys)
        if got is None:
            return False
        hit_id, index = got
        hit = next((h for h in self.hits if h.hit_id == hit_id), None)
        if hit is None or not hit.suggestion_text(index):
            return False
        self.suggestion_clicked.emit(hit_id, index)
        self.update()
        return True

    def _point_in_box(self, pos: QPoint, hit: Hit) -> bool:
        bx, by, bw, bh = self._to_logical_rect(hit.rect)
        return QRectF(
            bx - self.hover_pad_x, by - self.hover_pad_y,
            bw + self.hover_pad_x * 2, bh + self.hover_pad_y * 2,
        ).contains(pos)

    def _point_in_popup(self, pos: QPoint) -> bool:
        hit = next((h for h in self.hits if h.hit_id == self._card_hit_id), None)
        if hit is None:
            return False
        x, y, w, h = self._card_rect_logical(hit)
        return QRectF(x - 4, y - 4, w + 8, h + 8).contains(pos)

    # ------------------------------------------------------------------ 提示卡开关
    def card_active(self) -> bool:
        """当前是否有提示卡显示（供后台引擎决定"要不要暂停 OCR"）。"""
        return bool(self._card_hit_id) and any(h.hit_id == self._card_hit_id for h in self.hits)

    # 兼容旧调用名
    def hover_card_active(self) -> bool:
        return self.card_active()

    def toggle_card(self, hit_id: str) -> bool:
        """右键点框：同一块再点一次 = 收起；点另一块 = 收起旧的、开新的。"""
        if self._card_hit_id == hit_id:
            self._card_hit_id = None
            self._popup_pos = None
        else:
            self._card_hit_id = hit_id
            self._popup_pos = None            # 让位置按当前框重算
        self.update()
        return self.card_active()

    def card_rect_physical(self) -> tuple[int, int, int, int] | None:
        """当前卡片的**屏幕物理矩形**（供 QA / 调试；没有卡片时返回 None）。"""
        hit = next((h for h in self.hits if h.hit_id == self._card_hit_id), None)
        if hit is None:
            return None
        x, y, w, h = self._card_rect_logical(hit)
        if w <= 0 or x < -1000:
            return None
        return self._local_to_screen((x, y, w, h))

    def card_hit_id(self) -> str | None:
        return self._card_hit_id

    def card_buttons_physical(self) -> dict:
        """当前卡片上各按钮的**屏幕物理矩形**（供 QA / 自动化点击，免得手算坐标）。

        与绘制共用 `card_layout`，所以这里给出的位置就是用户看到的按钮位置。
        """
        hit = next((h for h in self.hits if h.hit_id == self._card_hit_id), None)
        if hit is None:
            return {}
        def to_phys(rect):
            bx, by, bw, bh = rect
            sx, sy, sr, sb = self._local_to_screen(rect)
            return [sx, sy, sr, sb]

        g = self.card_layout(hit, self._card_rect_logical(hit))
        out: dict[str, list[int]] = {}
        if "main" in g:
            mx, my, mw, mh = g["main"]
            half = (mw - 8) // 2
            out["expand" if not hit.expanded else "collapse"] = to_phys((mx, my, half, mh))
            out["ask_ai"] = to_phys((mx + half + 8, my, half, mh))
        if "feedback" in g:
            fx, fy, fw, fh = g["feedback"]
            third = (fw - 12) // 3
            out["correct"] = to_phys((fx, fy, third, fh))
            out["wrong"] = to_phys((fx + third + 6, fy, third, fh))
            out["fix"] = to_phys((fx + (third + 6) * 2, fy, third, fh))
        if "m3" in g:
            mx, my, mw, mh = g["m3"]
            half = (mw - 8) // 2
            out["reject"] = to_phys((mx, my, half, mh))
            out["accept"] = to_phys((mx + half + 8, my, half, mh))
        if "decision" in g:
            out["decision"] = to_phys(g["decision"])
        if "variants_hint" in g:
            # 方案列表（按下"接受并修订"之后才出现）
            out["variants_hint"] = to_phys(g["variants_hint"])
            for i in range(1, min(len(hit.variants), self.MAX_VARIANTS) + 1):
                key = f"variant{i}"
                if key in g:
                    out[key] = to_phys(g[key])
                    out[f"{key}_bubble"] = to_phys(self.variant_bubble_logical(hit, i))
            if "variants_cancel" in g:
                out["variants_cancel"] = to_phys(g["variants_cancel"])
        for key in ("potential", "suggest", "reference", "ai"):
            if key in g:
                out[key] = to_phys(g[key])
        return out

    def hit_at_physical(self, x: int, y: int):
        """按屏幕物理坐标找"右键点到的那个框"（带一点纵向容差，框本身只有十几像素高）。"""
        pad = int(getattr(self, "right_click_pad", 6))
        if self.parent_hwnd:
            # 2026-11-15 子窗口模式：hit.rect 在客户区空间，屏幕点先减父窗口原点
            # （同一空间直接相减，不除比例）。
            ox, oy = self._parent_origin()
            x, y = x - ox, y - oy
        for hit in self.hits:
            rx0, ry0, rx1, ry1 = hit.rect
            if rx0 - 2 <= x <= rx1 + 2 and ry0 - pad <= y <= ry1 + pad:
                return hit
        return None

    def card_action_at(self, x_phys: int, y_phys: int) -> str | None:
        """点在卡片的哪个部位。

        返回：expand / collapse / body / accept / reject / undo /
              fb_correct / fb_wrong / fb_fix / ask_ai；不在卡上返回 None。
        坐标是**屏幕物理像素**（全局鼠标钩子给的就是物理像素）。
        """
        hit = next((h for h in self.hits if h.hit_id == self._card_hit_id), None)
        if hit is None:
            return None
        lx, ly = self._screen_to_local(x_phys, y_phys)
        pt = QPoint(lx, ly)
        cx, cy, cw, ch = self._card_rect_logical(hit)
        if not QRectF(cx - 4, cy - 4, cw + 8, ch + 8).contains(pt):
            return None

        g = self.card_layout(hit, (cx, cy, cw, ch))

        def inside(key: str, pad: int = 0) -> bool:
            if key not in g:
                return False
            bx, by, bw, bh = g[key]
            return QRectF(bx - pad, by - pad, bw + pad * 2, bh + pad * 2).contains(pt)

        # 主按钮排：左=展开/收起，右=询问 AI 助手
        if inside("main"):
            mx, my, mw, mh = g["main"]
            half = (mw - 8) // 2
            if pt.x() >= mx + half + 8:
                return "ask_ai"
            return "collapse" if hit.expanded else "expand"
        # 反馈排：正确 / 误报 / 修正
        if inside("feedback"):
            fx, fy, fw, fh = g["feedback"]
            third = (fw - 12) // 3
            if pt.x() < fx + third:
                return "fb_correct"
            if pt.x() < fx + (third + 6) * 2:
                return "fb_wrong"
            return "fb_fix"
        if inside("decision"):
            if hit.decision == "accept" and hit.revision_undoable:
                return "undo"
            return "body"
        if "variants_hint" in g:
            # 方案列表已展开：点某一行 = 用那个方案替换
            got = self.variant_at_physical(x_phys, y_phys)
            if got:
                return f"variant:{got[1]}"
            if inside("variants_cancel"):
                return "close_variants"
            return "body"
        if inside("m3"):
            mx, my, mw, mh = g["m3"]
            half = (mw - 8) // 2
            return "accept" if pt.x() >= mx + half + 8 else "reject"
        return "body"

    def handle_card_click(self, x_phys: int, y_phys: int) -> bool:
        """处理"点在卡片上"的左键；返回 True 表示这次点击被我们消费掉（要吞掉）。"""
        action = self.card_action_at(x_phys, y_phys)
        if action is None:
            return False
        hit = next((h for h in self.hits if h.hit_id == self._card_hit_id), None)
        if hit is None:
            return False
        if action in ("expand", "collapse", "body"):
            self.toggle_expand(hit.hit_id)
            if action == "expand":
                self.hit_activated.emit(hit.hit_id)
        elif action == "accept":
            # 按下"接受并修订"：
            #   列出可替换条款让用户挑（用户要求：**起码 2~3 个选项**）；
            #   不足 2 个时同时请 AI 按修改方向再生成一个，够不上也不会拿"修改方向"顶替。
            hit.expanded = True
            hit.variants_open = True
            if len(hit.variants) < 2 and hit.ai_state != "asking":
                hit.ai_state = "asking"
                self.clause_requested.emit(hit.hit_id)
        elif action == "close_variants":
            hit.variants_open = False
        elif action == "reject":
            hit.decision = "reject"
            self.decision_made.emit(hit.hit_id, "reject")
        elif action in ("fb_correct", "fb_wrong", "fb_fix"):
            hit.fb_note = {"fb_correct": "已回传：判断正确", "fb_wrong": "已回传：误报",
                           "fb_fix": "已回传：需修正"}[action]
            self.feedback_made.emit(hit.hit_id, action.replace("fb_", ""))
        elif action.startswith("variant:"):
            index = int(action.split(":", 1)[1])
            print_ok = bool(hit.suggestion_text(index))
            if print_ok:
                self.suggestion_clicked.emit(hit.hit_id, index)
        elif action == "ask_ai":
            hit.ai_state = "asking"
            self.ask_ai_requested.emit(hit.hit_id)
        self.update()
        return True

    def dismiss_card_unless_inside(self, x: int, y: int) -> bool:
        """左键按下：只要不在提示卡上，就收起提示卡。返回是否收起了。"""
        if not self.card_active():
            return False
        lx, ly = self._screen_to_local(x, y)
        hit = next((h for h in self.hits if h.hit_id == self._card_hit_id), None)
        if hit is not None:
            cx, cy, cw, ch = self._card_rect_logical(hit)
            if QRectF(cx - 4, cy - 4, cw + 8, ch + 8).contains(QPoint(int(lx), int(ly))):
                return False                   # 点在卡片上：交给卡片自己处理（按钮要能点）
        self._card_hit_id = None
        self._popup_pos = None
        self.update()
        return True

    # ------------------------------------------------------------------ 穿透切换
    def _poll_cursor(self) -> None:
        """轮询全局光标：**只用来做"框线高亮"和"卡片可点"的判定**。

        鼠标悬停不再弹出提示卡（用户要求）：悬停只是给一点视觉反馈，
        真正显示卡片要**右键点框**，收起要**左键点别处**或**右键再点同一块**。
        这样覆盖层平时仍可保持鼠标穿透，不挡你在 WPS 里的点击与输入。
        """
        pos = QPoint(*self._cursor_logical())
        previous = self._hover_hit_id
        if not self.enabled:
            self._hover_hit_id = None
            self._set_click_through(True)
            if previous is not None:
                self.update()
            return

        hovered: str | None = None
        for hit in self.hits:
            if self._point_in_box(pos, hit):
                hovered = hit.hit_id
                break
        self._hover_hit_id = hovered

        # ── 建议圈悬停：鼠标停在圈上 → 旁边弹出气泡；挪开 → 消失 ──────────────
        # ── 方案行悬停：鼠标停在某个方案行上 → 卡片旁边弹出该方案全文；挪开 → 消失 ──
        variant_hover: tuple[str, int] | None = None
        card_hit = next((h for h in self.hits if h.hit_id == self._card_hit_id), None)
        if card_hit is not None and card_hit.variants_open and card_hit.variants:
            # 先看"当前气泡"是否还在鼠标下：气泡贴在卡片旁边，鼠标从行移进气泡时不能闪掉，
            # 否则用户点不到气泡里的内容。
            if self._hover_variant and self._hover_variant[0] == card_hit.hit_id:
                i = self._hover_variant[1]
                if QRectF(*self.variant_bubble_logical(card_hit, i)).contains(QPointF(pos)):
                    variant_hover = self._hover_variant
            if variant_hover is None:
                for i in range(1, min(len(card_hit.variants), self.MAX_VARIANTS) + 1):
                    rx, ry, rw, rh = self.variant_row_logical(card_hit, i)
                    if rw > 0 and QRectF(rx, ry, rw, rh).contains(QPointF(pos)):
                        variant_hover = (card_hit.hit_id, i)
                        break
        if variant_hover != self._hover_variant:
            self._hover_variant = variant_hover
            self.update()

        # 可交互区域 = 当前那张提示卡（其余地方一律穿透）。
        # 注意：框**不做**可交互，否则会挡住你在框上选字/点光标；
        # 右键点框由全局鼠标钩子处理（见 sentinel/mousehook.py）。
        # 卡片只负责"显示"；点击由全局鼠标钩子派发（handle_card_click）。
        # 所以覆盖层**始终穿透**：既挡不住 WPS，也不会有"状态卡住=整屏点不动"。
        self._interactive_rects = [self._card_rect_logical(h)
                                   for h in self.hits if h.hit_id == self._card_hit_id]
        self._set_click_through(True)

        # ── 不依赖钩子的按键兜底 ─────────────────────────────────────────────
        # 低级鼠标钩子会被系统静默摘掉（高负载/回调超时），右键就会时灵时不灵。
        # 这里轮询 GetAsyncKeyState 做独立检测：钩子在时它照旧吞掉 WPS 右键菜单，
        # 钩子被摘了也照样能弹出/收起卡片、也能收起卡片。
        # 2026-11-20：低级鼠标钩子已启用（能吞 WPS 右键菜单），右键/左键由钩子派发，
        # 覆盖层轮询不再重复处理（避免双触发）。
        self._rbutton_down = False
        self._lbutton_down = False
        if hovered != previous:
            self.update()

    def _click_through_watchdog(self) -> None:
        """兜底：**只要鼠标不在卡片上，就强制恢复鼠标穿透**。

        为什么需要：让"卡片可点"靠的是 Windows 的 `WS_EX_TRANSPARENT`，而它是**窗口级**属性
        ——覆盖层是全屏窗口，一旦这个状态卡住（例如系统被拖慢、轮询变慢），整屏的鼠标点击
        都会被覆盖层吃掉，用户那边的表现就是"WPS 点不动了"（2026-10 真实发生过）。
        这个定时器独立于主轮询，每 0.5 秒复查一次，发现不对就立刻恢复穿透。
        """
        if not self.enabled or self._click_through:
            return
        hit = next((h for h in self.hits if h.hit_id == self._card_hit_id), None)
        inside = False
        if hit is not None:
            pos = QPoint(*self._cursor_logical())
            x, y, w, h = self._card_rect_logical(hit)
            inside = QRectF(x - 4, y - 4, w + 8, h + 8).contains(pos)
        if not inside:
            self._set_click_through(True)

    def _card_visible(self, hit: Hit) -> bool:
        """只有被右键点开的那一条才显示提示卡。"""
        return hit.hit_id == self._card_hit_id

    def _cursor_logical(self) -> tuple[int, int]:
        from .winapi import cursor_pos

        cx, cy = cursor_pos()
        pos = self._screen_to_local(cx, cy)
        self._cursor = pos
        return pos

    def _set_click_through(self, enabled: bool) -> None:
        if enabled == self._click_through:
            return
        self._click_through = enabled
        hwnd = int(self.winId())
        ex = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        if enabled:
            ex |= win32con.WS_EX_TRANSPARENT | win32con.WS_EX_LAYERED
        else:
            ex &= ~win32con.WS_EX_TRANSPARENT
        win32gui.SetWindowLong(hwnd, win32con.GWL_EXSTYLE, ex)

    # ------------------------------------------------------------------ 绘制
    def paintEvent(self, _event) -> None:  # noqa: N802（Qt 命名）
        self._paint_count = getattr(self, "_paint_count", 0) + 1
        _t0 = time.perf_counter()
        try:
            self._paint_impl(_event)
        finally:
            _dt = (time.perf_counter() - _t0) * 1000.0
            if _dt > 8.0:
                print(f"[perf-paint] {_dt:.1f}ms nhits={len(self.hits)}", flush=True)

    def _paint_impl(self, _event) -> None:
        if not self.enabled:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        # 2026-11-12：框被文档可视边框裁剪——文字滚出边框被隐藏，框也滚出边框被隐藏
        # （同一个边框位置）；卡片/气泡/状态条是弹层，不裁。
        # 2026-11-12 修复：不用 painter.setClipRect 做裁剪——它的"隐式 save"在 HiDPI 下
        # 取决于设备空间舍入后的比较，和本地逻辑空间的比较经常不一致，状态栈时而多一层
        # 时而弹穿（"Unbalanced save/restore" / "ended with 1 saved states" 刷屏）。改为
        # 手动求交：每个框只画它与文档可视区的交集（滚出边框的部分自然不画），零 painter
        # 状态操作，确定性 100%。圆角在裁剪边缘退化为直角（半径 5px，肉眼不可辨）。
        for hit in self.hits:
            full = QRectF(*self._to_logical_rect(hit.rect))
            portion = self._clip_portion(full)
            if portion is not None:
                self._draw_hit(painter, hit, portion)
        card_hit = next((h for h in self.hits if h.hit_id == self._card_hit_id), None)
        if self._hover_variant and card_hit is not None and card_hit.hit_id == self._hover_variant[0]:
            self._draw_variant_bubble(painter, card_hit, self._hover_variant[1])
        self._draw_status_chip(painter)
        painter.end()

    def _draw_variant_bubble(self, painter: QPainter, hit: Hit, index: int) -> None:
        """方案气泡：标题（方案号 + 来源）+ 该方案要替换成的文字 + 一行点击提示。"""
        x, y, w, h = self.variant_bubble_logical(hit, index)
        style = self._style(hit.level)
        self._draw_glass_body(painter, x, y, w, h, radius=8)

        pad = 12
        label = str((hit.variants[index - 1] or {}).get("label") or "")
        painter.setFont(QFont("Microsoft YaHei", 9))
        painter.setPen(QColor(235, 240, 248))
        title = f"方案 {index}" + (f" · {label}" if label else "")
        painter.drawText(QRectF(x + pad, y + 8, w - pad * 2, 18), Qt.AlignVCenter | Qt.AlignLeft,
                         _elide(painter, title, w - pad * 2))
        painter.setPen(QColor(255, 255, 255, 46))
        painter.drawLine(int(x + pad), int(y + 28), int(x + w - pad), int(y + 28))

        fm = QFontMetrics(QFont("Microsoft YaHei", 9))
        body_h = h - 34 - 24
        painter.setFont(QFont("Microsoft YaHei", 9))
        painter.setPen(QColor(200, 210, 225))
        painter.drawText(QRectF(x + pad, y + 32, w - pad * 2, body_h),
                         Qt.TextWordWrap | Qt.AlignTop | Qt.AlignLeft,
                         _elide_lines(painter, hit.suggestion_text(index), w - pad * 2,
                                      max(1, body_h // max(1, fm.lineSpacing()))))
        painter.setFont(QFont("Microsoft YaHei", 8))
        painter.setPen(QColor(120, 170, 255))
        painter.drawText(QRectF(x + pad, y + h - 22, w - pad * 2, 16), Qt.AlignVCenter | Qt.AlignLeft,
                         f"点击此处 → 用方案 {index} 替换文档原文")

    def _style(self, level: str) -> LevelStyle:
        if level == "LOW" and self.high_contrast:
            return HIGH_CONTRAST_LOW
        return LEVEL_STYLES.get(level, LEVEL_STYLES["MEDIUM"])

    def _clip_portion(self, rect: QRectF) -> QRectF | None:
        """2026-11-12：框与文档可视区（逻辑坐标）的交集；完全滚出边框 → None（不画）。

        替代 painter.setClipRect：求交是纯几何运算，不碰 painter 状态栈。
        """
        if self.clip_rect is None:
            return rect
        try:
            clip = QRectF(*self._to_logical_rect(self.clip_rect))
        except Exception:
            return rect
        inter = rect.intersected(clip)
        if inter.isEmpty() or inter.width() < 2 or inter.height() < 2:
            return None
        return inter

    def _draw_hit(self, painter: QPainter, hit: Hit, portion: QRectF | None = None) -> None:
        style = self._style(hit.level)
        bx, by, bw, bh = self._to_logical_rect(hit.rect)
        # portion：与文档可视区求交后的可见部分（None=不裁剪，画整框）
        rect = portion if portion is not None else QRectF(bx, by, bw, bh)
        hovered = hit.hit_id == self._hover_hit_id
        width = self.border_width

        # 关键：**每次画之前先把画刷清成"不填充"**。
        # QPainter 的笔/刷是跨调用保留的，上一条命中的卡片会留下一个实心琥珀色画刷
        # （卡片里的等级胶囊用它画的）；低风险框的内衬描边没有自己设画刷，
        # 就会把这个"上一条留下的刷子"用上——整条框被填成实心黄色，把正文盖住。
        # 用户截图里那块 546×23 的实心琥珀色就是这么来的（已复现）。
        painter.setBrush(Qt.NoBrush)

        # 用户要求：**不要任何背景色填充**（既不铺等级色底，也不铺"已接受"绿底），
        # 只用框线本身表达状态——这样正文永远不会被色块压住。
        # 关键词红字标注：用户要求去掉（默认关，设置里可以再打开）
        if self.keyword_marks and (self._card_visible(hit) or hit.expanded) and hit.marks:
            self._draw_keyword_marks(painter, hit)
            painter.setBrush(Qt.NoBrush)          # 标红自己也会换画刷，用完还原

        # 框：细线（画在标注之上，保证任何时候都看得见）
        alpha = self.hover_alpha if hovered else self.border_alpha
        if hit.level == "LOW":
            ring = QColor(style.border)
            ring.setAlpha(min(255, alpha + 45))
            painter.setPen(QPen(ring, width * (1.2 if hovered else 1.0)))
            painter.drawRoundedRect(rect.adjusted(-1.6, -1.6, 1.6, 1.6), 5, 5)
        stroke = QColor(style.accent)
        stroke.setAlpha(alpha)
        painter.setPen(QPen(stroke, width * (1.6 if hovered else 1.0)))
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(rect, 5, 5)

        # 框尾等级点（unslop 签名动作）：没有卡片时，扫一眼也能分出高/中/低。
        # 用户要求框内不铺任何底色 → 等级信息收在描边末端的一个 6px 圆点上。
        dot_col = style.border if hit.level == "LOW" else style.accent
        dot = QColor(dot_col)      # hex 字符串 → QColor；alpha 单独设（QColor(str, int) 不是合法重载）
        dot.setAlpha(alpha)
        painter.setPen(QPen(QColor(255, 255, 255), 1.5))
        painter.setBrush(dot)
        painter.drawEllipse(QPointF(rect.right(), rect.center().y()), 3.0, 3.0)
        painter.setBrush(Qt.NoBrush)

        # 卡片：右键点开后才出现
        if self._card_visible(hit):
            card = self._card_rect_logical(hit)
            self._draw_card(painter, hit, style, card)

    # ------------------------------------------------------------------ 关键词红字标注
    def _draw_keyword_marks(self, painter: QPainter, hit: Hit) -> None:
        """把命中的关键词**就地**标红：先用纸张底色抹掉原字，再在**同一个位置**、
        用**统一字号**的红字写上同一个词。字号取该命中的中位行高，宽度按关键字框
        水平缩放贴合——这样每个红字的大小一致，也不会溢出盖住旁边的字。
        """
        if not hit.marks:
            return
        # 统一字号：取所有标注行高的中位数（同一份文档的字号本来就一致）
        heights = [abs(m["rect"][3] - m["rect"][1]) for m in hit.marks if m.get("rect")]
        base_px = int(max(10, min(30, round((sorted(heights)[len(heights) // 2] if heights else 20) * 0.78))))
        bg = hit.bg_color or (255, 255, 255)

        for mark in hit.marks:
            rect = mark.get("rect")
            text = str(mark.get("text") or "")
            if not rect or not text:
                continue
            mx0, my0, mx1, my1 = [int(v) for v in rect]
            lx, ly, lw, lh = self._to_logical_rect((mx0, my0, mx1, my1))
            if lw <= 1 or lh <= 1:
                continue

            painter.fillRect(QRectF(lx - 0.5, ly - 0.5, lw + 1, lh + 1),
                             QColor(bg[2], bg[1], bg[0], 252))       # 抹掉原来的黑字

            font = QFont("Microsoft YaHei")
            font.setPixelSize(base_px)
            painter.setFont(font)
            metrics = painter.fontMetrics()
            text_w = max(1, metrics.horizontalAdvance(text))
            sx = max(0.7, min(1.5, lw / text_w))                     # 水平缩放贴合关键字框
            painter.save()
            painter.translate(lx, ly + (lh - base_px) / 2 + metrics.ascent())
            painter.scale(sx, 1.0)
            painter.setPen(QColor(180, 35, 50))
            painter.drawText(0, 0, text)
            painter.restore()

    # ------------------------------------------------------------------ 原文红字覆盖（保留给"整段改写"场景）
    def _draw_revision(self, painter: QPainter, hit: Hit, bx: float, by: float, bw: float, bh: float) -> None:
        """在命中文本的屏幕位置，用采样到的纸张底色铺底，再以红字绘制修订文本。

        溢出策略（docs/02 §5.4）：优先向下扩展；超过 3 倍原高度则折叠为"…（展开）"。
        """
        text = (hit.suggested_clause or hit.suggestion or "").strip()
        if not text:
            return
        font = QFont("Microsoft YaHei")
        font.setPixelSize(max(11, min(28, int(hit.font_size or 15))))
        painter.setFont(font)
        metrics = painter.fontMetrics()

        width = max(80.0, bw)
        top = revision_anchor_y(self.revision_mode, by, bh)
        if self.revision_mode == "contrast":
            # 对照模式：原文保留可见，加一条删除线
            painter.setPen(QPen(QColor(180, 35, 50), 1.4))
            painter.drawLine(int(bx), int(by + bh / 2), int(bx + bw), int(by + bh / 2))
        inner = QRectF(0, 0, width - 10, 10000)
        needed = metrics.boundingRect(inner.toRect(), Qt.TextWordWrap, text)
        box_h, truncated = revision_box_size(bh, needed.height() + 8)

        box = QRectF(bx, top, width, box_h)
        bg = hit.bg_color or (255, 255, 255)
        # 采样色可能是 BGRA，这里按 (B, G, R) 还原为 RGB
        painter.fillRect(box, QColor(bg[2], bg[1], bg[0], 246))
        style = self._style(hit.level)
        painter.setPen(QPen(QColor(style.accent), 1.2))
        painter.setBrush(Qt.NoBrush)
        painter.drawRect(box)

        painter.setPen(QColor(180, 35, 50))          # 红字（与 --danger 同色系）
        draw_area = box.adjusted(5, 4, -5, -4)
        if truncated:
            elided = metrics.elidedText(text, Qt.ElideRight, int(draw_area.width() * 3))
            painter.drawText(draw_area, Qt.TextWordWrap | Qt.AlignTop, elided + " …（展开）")
        else:
            painter.drawText(draw_area, Qt.TextWordWrap | Qt.AlignTop, text)

        # 向下扩展时画一条引出线，表明这块修订属于上面的原文
        if box_h > bh + 2:
            painter.setPen(QPen(QColor(style.accent), 1.0, Qt.DashLine))
            painter.drawLine(int(bx), int(by + bh), int(bx + min(24, bw)), int(by + bh))

    def _draw_glass_body(self, painter: QPainter, x: float, y: float, w: float, h: float, radius: float = 10) -> None:
        """液态玻璃卡体（与灵动岛/面板同材质）：柔投影 + 垂直渐变玻璃 + 1px 淡描边 + 顶部 specular + 底部内阴影。"""
        body = QRectF(x, y, w, h)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(0, 0, 0, 40))
        painter.drawRoundedRect(body.adjusted(2, 3, -2, 1), radius, radius)
        painter.setBrush(QColor(0, 0, 0, 72))
        painter.drawRoundedRect(body.adjusted(1, 2, -1, 0), radius, radius)
        grad = QLinearGradient(0, body.top(), 0, body.bottom())
        mid = ((_GLASS_TOP[0] + _GLASS_BOTTOM[0]) // 2, (_GLASS_TOP[1] + _GLASS_BOTTOM[1]) // 2,
               (_GLASS_TOP[2] + _GLASS_BOTTOM[2]) // 2, (_GLASS_ALPHA_TOP + _GLASS_ALPHA_BOTTOM) // 2)
        grad.setColorAt(0.0, QColor(*_GLASS_TOP, _GLASS_ALPHA_TOP))
        grad.setColorAt(0.5, QColor(*mid))
        grad.setColorAt(1.0, QColor(*_GLASS_BOTTOM, _GLASS_ALPHA_BOTTOM))
        painter.setBrush(grad)
        painter.setPen(QPen(QColor(255, 255, 255, 50), 1))
        painter.drawRoundedRect(body, radius, radius)
        x0, x1 = body.left() + radius, body.right() - radius
        rim = QLinearGradient(x0, 0, x1, 0)
        rim.setColorAt(0.0, QColor(255, 255, 255, 0))
        rim.setColorAt(0.5, QColor(255, 255, 255, 130))
        rim.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.setPen(QPen(rim, 1.2))
        painter.drawLine(int(x0), int(body.top()) + 1, int(x1), int(body.top()) + 1)
        inr = QLinearGradient(x0, 0, x1, 0)
        inr.setColorAt(0.0, QColor(0, 0, 0, 0))
        inr.setColorAt(0.5, QColor(0, 0, 0, 90))
        inr.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.setPen(QPen(inr, 1.4))
        painter.drawLine(int(x0 + 4), int(body.bottom()) - 1, int(x1 - 4), int(body.bottom()) - 1)

    def _draw_card(self, painter: QPainter, hit: Hit, style: LevelStyle, card: tuple[int, int, int, int]) -> None:
        x, y, w, h = card
        self._draw_glass_body(painter, x, y, w, h, radius=10)

        g = self.card_layout(hit, card)
        pad = g["pad"]

        def _col(v, default_a=255):
            # 支持 0xRRGGBB（不透明）或 0xAARRGGBB（带 alpha 的玻璃色）
            if v is None:
                return None
            if v > 0xFFFFFF:
                return QColor((v >> 16) & 255, (v >> 8) & 255, v & 255, (v >> 24) & 255)
            return QColor((v >> 16) & 255, (v >> 8) & 255, v & 255, default_a)

        def button(rect, label, *, fill, border, ink, bold=False, font_pt=8, chevron=None):
            painter.setBrush(_col(fill))
            painter.setPen(QPen(_col(border), 1) if border else Qt.NoPen)
            painter.drawRoundedRect(QRectF(*rect), 6, 6)
            f = QFont("Microsoft YaHei", font_pt)
            f.setBold(bold)
            painter.setFont(f)
            painter.setPen(_col(ink))
            tw = painter.fontMetrics().horizontalAdvance(label)
            has_chev = chevron is not None
            total = tw + (5 + 7 if has_chev else 0)          # 文字 + 5px 空隙 + 7px 折角
            x0 = rect[0] + (rect[2] - total) / 2
            painter.drawText(QRectF(x0, rect[1], total, rect[3]), Qt.AlignVCenter | Qt.AlignLeft, label)
            if has_chev:
                cx0 = x0 + tw + 5
                cy0 = rect[1] + rect[3] / 2
                p = QPainterPath()
                if chevron == "down":
                    p.moveTo(cx0, cy0 - 1.5); p.lineTo(cx0 + 3.5, cy0 + 1.5); p.lineTo(cx0 + 7, cy0 - 1.5)
                elif chevron == "up":
                    p.moveTo(cx0, cy0 + 1.5); p.lineTo(cx0 + 3.5, cy0 - 1.5); p.lineTo(cx0 + 7, cy0 + 1.5)
                else:                                          # right
                    p.moveTo(cx0 + 1.5, cy0 - 3); p.lineTo(cx0 + 4.5, cy0); p.lineTo(cx0 + 1.5, cy0 + 3)
                painter.setPen(QPen(_col(ink), 1.2))
                painter.drawPath(p)

        # ── 第一行：等级胶囊 + 风险名 ────────────────────────────────────────────
        tx, ty, tw, th = g["title"]
        pill_font = QFont("Microsoft YaHei", 8)
        pill_font.setBold(True)
        painter.setFont(pill_font)
        pill_w = painter.fontMetrics().horizontalAdvance(style.label) + 16
        pill = QRectF(tx, ty, pill_w, self.PILL_HEIGHT)
        painter.setBrush(QColor(style.accent))
        painter.setPen(QPen(QColor(style.border), 1))
        painter.drawRoundedRect(pill, 4, 4)
        painter.setPen(QColor(style.pill_text))
        painter.drawText(pill, Qt.AlignCenter, style.label)

        painter.setFont(QFont("Microsoft YaHei", 9))
        painter.setPen(QColor(235, 240, 248))
        name_rect = QRectF(tx + pill_w + 8, ty, tw - pill_w - 8, self.PILL_HEIGHT)
        painter.drawText(name_rect, Qt.AlignVCenter | Qt.AlignLeft,
                         _elide(painter, hit.title, int(name_rect.width())))

        # ── 第 2 行：条款 · 页码 · 来源 · 置信度（对方风险条目里本来就有的信息）──────
        # 不显示内部类型码（LONG_PAYMENT_TERM 这种），那是给机器看的；风险名已经在上一行。
        small = QFont("Microsoft YaHei", 8)
        painter.setFont(small)
        painter.setPen(QColor(150, 165, 185))
        bits = [hit.clause_number or "", hit.category or ""]
        if hit.page_number:
            bits.append(f"第{hit.page_number}页")
        if hit.source_label:
            bits.append(hit.source_label)
        if hit.risk_confidence > 0:
            bits.append(f"置信度 {round(hit.risk_confidence * 100)}%")
        meta = " · ".join(b for b in bits if b) or "本地规则"
        painter.drawText(QRectF(*g["meta"]), Qt.AlignVCenter | Qt.AlignLeft,
                         _elide(painter, meta, g["meta"][2]))

        # ── 第 3 行：原文证据（一行，完整内容展开看）────────────────────────────
        painter.setFont(small)
        painter.setPen(QColor(150, 165, 185))
        ev = hit.evidence or "（无原文证据）"
        painter.drawText(QRectF(*g["evidence"]), Qt.AlignVCenter | Qt.AlignLeft,
                         _elide(painter, ev, g["evidence"][2]))

        # ── 展开区 ──────────────────────────────────────────────────────────────
        if hit.expanded:
            def section(rect, label, text, color, max_lines=None):
                lx, ly, lw, lh = rect
                painter.setFont(small)
                painter.setPen(QColor(235, 240, 248))
                painter.drawText(QRectF(lx, ly, lw, self.SECTION_LABEL_H), Qt.AlignLeft, label)
                painter.setPen(QColor(color))
                lines = max_lines or self.SECTION_MAX_LINES
                painter.drawText(QRectF(lx, ly + self.SECTION_LABEL_H, lw, lh - self.SECTION_LABEL_H),
                                 Qt.TextWordWrap | Qt.AlignTop | Qt.AlignLeft,
                                 _elide_lines(painter, text, lw, lines))

            if "potential" in g:
                section(g["potential"], "潜在影响", hit.potential_impact or "—",
                        QColor(150, 165, 185).name())
            if hit.fb_note:
                painter.setFont(small)
                painter.setPen(QColor(108, 199, 87) if hit.fb_note.startswith("已") else QColor(255, 120, 120))
                painter.drawText(QRectF(*g["fbn"]), Qt.AlignVCenter | Qt.AlignLeft,
                                 _elide(painter, hit.fb_note, g["fbn"][2]))
            if "suggest" in g:
                # 这一节是 ContractMind 给的**修改方向**（指路），不是可直接替换的条款
                section(g["suggest"], "修改方向",
                           hit.suggestion or hit.suggested_clause or "—",
                        QColor(255, 120, 120).name())
            if "reference" in g:
                section(g["reference"], f"参考条文 · {hit.reference_name or hit.reference_code}",
                        hit.reference_text, QColor(120, 170, 255).name())
            if "ai" in g:
                lx, ly, lw, lh = g["ai"]
                painter.setFont(small)
                painter.setPen(QColor(235, 240, 248))
                painter.drawText(QRectF(lx, ly, lw, self.SECTION_LABEL_H), Qt.AlignLeft, "AI 助手")
                painter.setPen(QColor(120, 170, 255))
                painter.drawText(QRectF(lx, ly + self.SECTION_LABEL_H, lw, lh - self.SECTION_LABEL_H),
                                 Qt.TextWordWrap | Qt.AlignTop | Qt.AlignLeft,
                                 _elide_lines(painter, hit.ai_text or "正在询问…", lw, 4))

        # 展开区（建议方案那一排由 _draw_card 里单独画圈）
        if "decision" in g:
            rx, ry, rw, rh = g["decision"]
            if hit.decision == "accept":
                label = "已接受 · 撤销" if hit.revision_undoable else "已接受"
                button(g["decision"], label, fill=0x1A6CC757, border=0x4A6CC757, ink=0xFF6CC757)
            else:
                button(g["decision"], "已拒绝", fill=0x14FFFFFF, border=0x3DFFFFFF, ink=0xFFB8C4D8)
        elif "variants_hint" in g:
            # 按下"接受并修订"之后：先一行提示，再把方案列成长方形按钮（和上面按钮同款）
            hx, hy, hw, hh = g["variants_hint"]
            painter.setFont(QFont("Microsoft YaHei", 8))
            painter.setPen(QColor(150, 165, 185))
            if hit.ai_state == "asking":
                hint = "正在请 AI 按修改方向生成条款…"
            elif hit.variants:
                hint = f"选一个方案替换原文（共 {len(hit.variants)} 个 · 悬停看全文）"
            elif hit.ai_state == "failed":
                hint = "AI 没能给出条款，可点上方『询问 AI 助手』重试"
            else:
                hint = "没有可直接替换的条款（ContractMind 只给了修改方向）"
            painter.drawText(QRectF(hx, hy, hw, hh), Qt.AlignVCenter | Qt.AlignLeft,
                             _elide(painter, hint, hw))
            for i in range(1, min(len(hit.variants), self.MAX_VARIANTS) + 1):
                key = f"variant{i}"
                if key not in g:
                    continue
                label = str((hit.variants[i - 1] or {}).get("label") or "")
                hovered = bool(self._hover_variant == (hit.hit_id, i))
                button(g[key], f"方案{i} · {label}" if label else f"方案{i}",
                       fill=0x2EFFFFFF if hovered else 0x14FFFFFF,
                       border=0x66FFFFFF if hovered else 0x3DFFFFFF,
                       ink=0xFF78AAFF, bold=hovered)
            if "variants_cancel" in g:
                button(g["variants_cancel"], "取消（返回）", fill=0x14FFFFFF, border=0x3DFFFFFF, ink=0xFFB8C4D8)
        elif "m3" in g:
            rx, ry, rw, rh = g["m3"]
            half = (rw - 8) // 2
            button((rx, ry, half, rh), "拒绝", fill=0x14FFFFFF, border=0x3DFFFFFF, ink=0xFFB8C4D8)
            if len(hit.variants) > 1:
                label = "接受并修订"
                chev = "right"
            elif len(hit.variants) == 1:
                label = "接受并修订"
                chev = None
            else:
                # 只有修改方向、没有可替换条款时，别假装能"接受修订"——先去要一条真正的条款
                label = "让 AI 按方向写条款"
                chev = None
            button((rx + half + 8, ry, half, rh), label, fill=0xFF2E6BE6, border=0, ink=0xFFFFFFFF, chevron=chev)

        if "feedback" in g:
            fx, fy, fw, fh = g["feedback"]
            third = (fw - 12) // 3
            chosen = hit.fb_note
            button((fx, fy, third, fh), "正确",
                   fill=0x2E6CC757 if (hit.decision is None and "正确" in chosen) else 0x14FFFFFF,
                   border=0x4A6CC757, ink=0xFF6CC757)
            button((fx + third + 6, fy, third, fh), "误报",
                   fill=0x14FFFFFF, border=0x3DFFFFFF, ink=0xFFB8C4D8)
            button((fx + (third + 6) * 2, fy, third, fh), "修正",
                   fill=0x14FFFFFF, border=0x3DFFFFFF, ink=0xFFB8C4D8)

        mx, my, mw, mh = g["main"]
        half = (mw - 8) // 2
        button((mx, my, half, mh), "收起" if hit.expanded else "展开",
               fill=0x14FFFFFF, border=0x3DFFFFFF, ink=0xFF78AAFF, bold=True,
               chevron="up" if hit.expanded else "down")
        ai_label = {"asking": "询问中…", "done": "再问一次", "failed": "重试 AI"}.get(hit.ai_state, "询问 AI 助手")
        button((mx + half + 8, my, half, mh), ai_label,
               fill=0x14FFFFFF, border=0x3DFFFFFF, ink=0xFF78AAFF)

    def _draw_status_chip(self, painter: QPainter) -> None:
        n = len(self.hits)
        # 2026-11-19：状态里已经带「条」数（如「保持标注（3 条）」）时不再追加，避免「（3 条）· 3 条」
        text = (self.status_text if "条" in self.status_text
                else f"{self.status_text} · {n} 条") if self.status_text else f"{n} 条"
        font = QFont("Microsoft YaHei", 8)
        painter.setFont(font)
        w = painter.fontMetrics().horizontalAdvance(text) + 20
        chip = QRectF(self.width() - w - 14, 14, w, 24)
        painter.setPen(QPen(QColor(255, 255, 255, 50), 1))
        painter.setBrush(QColor(19, 26, 40, 220))
        painter.drawRoundedRect(chip, 12, 12)
        painter.setPen(QColor(235, 240, 248))
        painter.drawText(chip, Qt.AlignCenter, text)

    # ------------------------------------------------------------------ 交互
    def nativeEvent(self, eventType, message):  # noqa: N802
        """方案 C：WM_NCHITTEST 选择性透明。

        卡片上 / 右键按在框上 → HTCLIENT（我们接收，可吞掉 WPS 右键菜单）；
        其余一律 HTTRANSPARENT（穿透，不挡你在 WPS 里选字、点光标）。
        """
        try:
            if eventType == b"windows_generic_MSG":
                import ctypes as _ct
                import ctypes.wintypes as _wt
                msg = _ct.cast(int(message), _ct.POINTER(_wt.MSG)).contents
                if msg.message == 0x0084:  # WM_NCHITTEST
                    x = _ct.c_short(msg.lParam & 0xFFFF).value
                    y = _ct.c_short((msg.lParam >> 16) & 0xFFFF).value
                    _recv = self._hit_test_receive(x, y)
                    _n = getattr(self, "_nch_n", 0)
                    if _n < 10:
                        self._nch_n = _n + 1
                        print(f"[nch] @({x},{y}) recv={_recv}", flush=True)
                    if _recv:
                        return True, 1    # HTCLIENT
                    return True, -1       # HTTRANSPARENT
        except Exception:
            return True, -1           # 安全兜底：穿透，绝不卡住整屏
        return super().nativeEvent(eventType, message)

    def _hit_test_receive(self, sx: int, sy: int) -> bool:
        if not self.enabled:
            return False
        card = self.card_rect_physical()
        if card is not None:
            x0, y0, x1, y1 = card
            if x0 <= sx <= x1 and y0 <= sy <= y1:
                return True
        # 2026-11-20：WM_NCHITTEST 在按键**之前**调用（那时右键还没按下），所以不能按
        # 按键状态判断。改为"点在框上就接收"——右键即可被吞掉；左键由 mousePressEvent
        # 转发给 WPS（见 _forward_left_to_wps），保证框上仍能选字/放光标。
        if self.hit_at_physical(sx, sy) is not None:
            return True
        return False

    def _forward_left_to_wps(self) -> bool:
        """把落在框上的左键转发给 WPS，保证框上仍能点光标/选字。"""
        try:
            import ctypes as _ct
            import ctypes.wintypes as _wt
            from .winapi import cursor_pos
            hwnd = int(getattr(self, "parent_hwnd", 0) or 0)
            if not hwnd:
                return False
            u32 = _ct.windll.user32
            cx, cy = cursor_pos()
            pt = _wt.POINT(int(cx), int(cy))
            u32.ScreenToClient(hwnd, _ct.byref(pt))
            lp = (int(pt.y) << 16) | (int(pt.x) & 0xFFFF)
            WM_LBUTTONDOWN, WM_LBUTTONUP, MK_LBUTTON = 0x0201, 0x0202, 0x0001
            u32.PostMessageW(hwnd, WM_LBUTTONDOWN, MK_LBUTTON, lp)
            u32.PostMessageW(hwnd, WM_LBUTTONUP, 0, lp)
            return True
        except Exception:
            return False

    def _handle_right_click(self) -> bool:
        from .winapi import cursor_pos
        cx, cy = cursor_pos()
        hit = self.hit_at_physical(cx, cy)
        if hit is None:
            return False
        self.toggle_card(hit.hit_id)
        print("[right-click/C] %s → %s提示卡" % (
            hit.risk_name, "显示" if self.card_active() else "收起"), flush=True)
        return True

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        self._handle_right_click()
        event.accept()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.RightButton:
            if self._handle_right_click():
                event.accept()
                return
        if self._click_through:
            return
        pos = event.position()
        hit = next((h for h in self.hits if h.hit_id == self._card_hit_id), None)
        if hit is None:
            return
        x, y, w, h = self._card_rect_logical(hit)
        card = QRectF(x, y, w, h)
        if not card.contains(pos):
            # 2026-11-20 方案 C：框现在会接收点击（为了吞右键），左键落在框上必须转发给
            # WPS，否则框会挡住点光标/选字。
            if event.button() == Qt.LeftButton:
                self._forward_left_to_wps()
            return
        if not hit.expanded:
            self.toggle_expand(hit.hit_id)           # 点弹窗 → 展开
            self.hit_activated.emit(hit.hit_id)
            return
        btn_y = y + h - 34
        if hit.decision in ("accept", "reject"):
            whole = QRectF(x + 10, btn_y, w - 20, 26)
            if whole.contains(pos) and hit.decision == "accept" and hit.revision_undoable:
                hit.decision = None
                self.decision_made.emit(hit.hit_id, "undo")
                self.update()
            return
        btn_w = (w - 20 - 8) // 2
        reject = QRectF(x + 10, btn_y, btn_w, 26)
        accept = QRectF(x + 10 + btn_w + 8, btn_y, btn_w, 26)
        if accept.contains(pos):
            hit.decision = "accept"
            self.decision_made.emit(hit.hit_id, "accept")
            self.update()
            return
        if reject.contains(pos):
            hit.decision = "reject"
            self.decision_made.emit(hit.hit_id, "reject")
            self.update()
            return
        self.toggle_expand(hit.hit_id)               # 点空白处 → 收起


def revision_anchor_y(mode: str, rect_y: float, rect_h: float, gap: float = 6.0) -> float:
    """修订文本画在哪里：cover=覆盖原文；contrast=画在原文下方（原文保留并加删除线）。"""
    return rect_y if mode != "contrast" else rect_y + rect_h + gap


def revision_box_size(original_h: float, needed_h: float, max_ratio: float = 3.0) -> tuple[float, bool]:
    """红字覆盖框的高度决策：先向下扩展，超过原高度 max_ratio 倍就折叠。

    返回 (box_h, truncated)。抽成纯函数是为了能被离线断言（见 selftest_m3）。
    """
    box_h = max(original_h, needed_h)
    limit = max(original_h, original_h * max_ratio)
    if box_h > limit:
        return limit, True
    return box_h, False


def _elide(painter: QPainter, text: str, max_width: int) -> str:
    if not text:
        return ""
    metrics = painter.fontMetrics()
    if metrics.horizontalAdvance(text) <= max_width:
        return text
    out = text
    while out and metrics.horizontalAdvance(out + "…") > max_width:
        out = out[:-1]
    return out + "…"


def _elide_lines(painter: QPainter, text: str, width: int, max_lines: int) -> str:
    """把多行正文收尾到"最多 max_lines 行"——超出部分用省略号，**绝不裁半句**。

    展开卡片上各段的字数是不可控的（对方给的潜在影响/建议、AI 的回答都可能很长），
    以前直接 drawText 进固定高度，第二行以后就被切掉了，看起来就是"展开是坏的"。
    """
    text = text or ""
    if not text:
        return ""
    metrics = painter.fontMetrics()
    flags = int(Qt.TextWordWrap) | int(Qt.AlignTop)
    line_h = max(1, metrics.lineSpacing())
    if metrics.boundingRect(QRect(0, 0, width, 10000), flags, text).height() <= max_lines * line_h:
        return text
    lo, hi = 0, len(text)
    while lo < hi:                                  # 二分找"加省略号后仍放得下"的最长前缀
        mid = (lo + hi + 1) // 2
        probe = text[:mid].rstrip() + "…"
        if metrics.boundingRect(QRect(0, 0, width, 10000), flags, probe).height() <= max_lines * line_h:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + "…"


class OverlayApp:
    """覆盖层的启动/停止包装，便于在后台线程之外由主线程驱动。"""

    def __init__(self, display, high_contrast: bool = False, exclude_from_capture: bool = True,
                 revision_mode: str = "cover", appearance=None, parent_hwnd: int | None = None):
        self._app = QApplication.instance() or QApplication([])
        self._app.setQuitOnLastWindowClosed(False)
        self.window = OverlayWindow(
            display, high_contrast=high_contrast, exclude_from_capture=exclude_from_capture,
            revision_mode=revision_mode, parent_hwnd=parent_hwnd,
        )

    def attach_to_target(self, hwnd: int) -> None:
        """2026-11-15 物理跟随：把覆盖层挂到目标窗口之下（引擎找到目标后调用）。"""
        self.window.attach_to_parent(hwnd)
        if appearance is not None:
            self.window.border_width = float(getattr(appearance, "border_width", 1.0))
            self.window.border_alpha = int(getattr(appearance, "border_alpha", 110))
            self.window.hover_alpha = int(getattr(appearance, "hover_alpha", 235))
            self.window.hover_grace_ms = int(getattr(appearance, "hover_grace_ms", 550))
            self.window.hover_pad_x = int(getattr(appearance, "hover_pad_x", 12))
            self.window.hover_pad_y = int(getattr(appearance, "hover_pad_y", 14))

    def show(self) -> None:
        self.window.show()

    def run(self) -> int:
        self.show()
        return self._app.exec()

    def quit(self) -> None:
        self._app.quit()
