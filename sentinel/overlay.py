"""PySide6 覆盖层：风险框 + 等级/类型提示卡 + 展开卡（分析/建议/接受/拒绝）。

实现要点（对应 docs/03 §2.3）：
  * 一个覆盖整个虚拟桌面的无边框透明置顶窗口，**默认鼠标穿透**，不抢焦点、不进任务栏。
  * 只有"鼠标落在卡片/按钮上"时才临时关闭穿透 —— 用定时轮询光标位置切换 WS_EX_TRANSPARENT。
  * 坐标：内部一律物理像素；绘制前按覆盖层窗口 DPR 和实际原点换算成 Qt 的逻辑像素。
  * 等级配色按 D1 决策：高=红、中=琥珀、低=白（白胶囊+深字+描边+投影），另支持高对比模式。
"""

from __future__ import annotations

import ctypes
import time
from dataclasses import dataclass, field

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import QApplication, QWidget

import win32con
import win32gui

user32 = ctypes.WinDLL("user32", use_last_error=True)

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
    "MEDIUM": LevelStyle("MEDIUM", "中风险", "#F2B01E", "#3B2A00", "#C98A00"),
    "LOW": LevelStyle("LOW", "低风险", "#FFFFFF", "#16253B", "#8A97A8"),
}
HIGH_CONTRAST_LOW = LevelStyle("LOW", "低风险", "#5B6B80", "#FFFFFF", "#39485C")

LEVEL_CN = {"HIGH": "高风险", "MEDIUM": "中风险", "LOW": "低风险"}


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
                 revision_mode: str = "cover"):
        super().__init__(None)
        self.display = display
        self.high_contrast = high_contrast
        self.exclude_from_capture = exclude_from_capture
        self.revision_mode = revision_mode if revision_mode in ("cover", "contrast") else "cover"
        self.capture_excluded = False
        self.hits: list[Hit] = []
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

        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowTransparentForInput
            | Qt.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setMouseTracking(True)

        geo = QGuiApplication.primaryScreen().virtualGeometry()
        self.setGeometry(geo)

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

        # 鼠标穿透看门狗：独立于主轮询，防止"可点"状态卡住导致整屏点不动（见方法注释）
        self._through_timer = QTimer(self)
        self._through_timer.setInterval(500)
        self._through_timer.timeout.connect(self._click_through_watchdog)
        self._through_timer.start()

    def raise_topmost(self) -> None:
        try:
            hwnd = int(self.winId())
            HWND_TOPMOST = -1
            SWP_NOMOVE, SWP_NOSIZE, SWP_NOACTIVATE = 0x0002, 0x0001, 0x0010
            user32.SetWindowPos(
                ctypes.c_void_p(hwnd), ctypes.c_void_p(HWND_TOPMOST), 0, 0, 0, 0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
            )
        except Exception:
            pass

    # ------------------------------------------------------------------ 数据
    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        # Qt 的混合缩放虚拟桌面存在逻辑坐标空隙，原生覆盖层使用真实物理边界。
        try:
            left, top, right, bottom = self.display.virtual_bounds()
            win32gui.SetWindowPos(int(self.winId()), win32con.HWND_TOPMOST,
                                 left, top, right - left, bottom - top,
                                 win32con.SWP_NOACTIVATE)
        except Exception:
            pass
        # Windows 的 WM_DPICHANGED 会随后按旧逻辑尺寸再次调整窗口。
        # 等 DPI 事件处理完再校准，否则混合缩放时仅覆盖半块主屏。
        self._bounds_sync_attempts = 0
        QTimer.singleShot(50, self._sync_desktop_bounds)
        self._apply_capture_exclusion()

    def _sync_desktop_bounds(self) -> None:
        if not self.isVisible():
            return
        try:
            left, top, right, bottom = self.display.virtual_bounds()
            if win32gui.GetWindowRect(int(self.winId())) == (left, top, right, bottom):
                return
            win32gui.SetWindowPos(int(self.winId()), win32con.HWND_TOPMOST,
                                 left, top, right - left, bottom - top,
                                 win32con.SWP_NOACTIVATE)
            self._bounds_sync_attempts += 1
            if self._bounds_sync_attempts < 4:
                QTimer.singleShot(50, self._sync_desktop_bounds)
        except Exception:
            pass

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
        self.hits = hits
        # 卡片对应的那条被换掉了就收起（否则会挂着一张没有归属的卡）
        if self._card_hit_id and not any(h.hit_id == self._card_hit_id for h in hits):
            self._card_hit_id = None
            self._popup_pos = None
        if self._hover_variant and not any(h.hit_id == self._hover_variant[0] for h in hits):
            self._hover_variant = None
        self._layout_cards()

    def clear(self) -> None:
        self.hits = []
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
        s = self._scale_at(0, 0) or 1.0
        vl, vt = self._origin_physical()

        def to_phys(rect_logical) -> tuple[int, int, int, int]:
            x, y, w, h = rect_logical
            return (
                int(vl + x * s), int(vt + y * s),
                int(vl + (x + w) * s), int(vt + (y + h) * s),
            )

        for hit in self.hits:
            x0, y0, x1, y1 = hit.rect
            # The normal risk box is transparent. Mask its border, not the
            # underlying clause: otherwise the next OCR silently loses that risk.
            if self.keyword_marks and (self._card_visible(hit) or hit.expanded):
                out.append(tuple(hit.rect))
            else:
                pad = max(2, int(self.border_width * s) + 1)
                out.extend(((x0-pad, y0-pad, x1+pad, y0+pad),
                            (x0-pad, y1-pad, x1+pad, y1+pad),
                            (x0-pad, y0-pad, x0+pad, y1+pad),
                            (x1-pad, y0-pad, x1+pad, y1+pad)))
            if self._card_visible(hit):
                out.append(to_phys(self._card_rect_logical(hit)))
        # 状态胶囊（右上角）
        chip_w = 320
        out.append(to_phys((self.width() - chip_w - 20, 0, chip_w + 20, 40)))
        return out

    def set_status(self, text: str) -> None:
        self.status_text = text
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
            rows.append(("original", self._section_height(hit.evidence or "（无原文证据）", w, max_lines=3), 6))
            rows.append(("reason", self._section_height(hit.reason or "（未提供风险原因）", w), 6))
            rows.append(("potential", self._section_height(hit.potential_impact or "（对方未给出）", w), 6))
            if hit.fb_note:
                rows.append(("fbn", 14, 2))
            rows.append(("suggest",
                         self._section_height(hit.suggestion or hit.suggested_clause or "（对方未给出）", w), 6))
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
    def _scale_at(self, x: int, y: int) -> float:
        # 一个 QWidget 的 QPainter 始终使用同一个 DPR，不能按目标显示器分别缩放。
        try:
            return max(0.5, float(self.devicePixelRatioF()))
        except Exception:
            return 1.0

    def _origin_physical(self) -> tuple[int, int]:
        try:
            return win32gui.GetWindowRect(int(self.winId()))[:2]
        except Exception:
            return self.display.virtual_bounds()[:2]

    def _to_logical_rect(self, rect: tuple[int, int, int, int]) -> tuple[float, float, float, float]:
        s = self._scale_at(rect[0], rect[1])
        vl, vt = self._origin_physical()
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
        s = self._scale_at(x_phys, y_phys) or 1.0
        vl, vt = self._origin_physical()
        pt = QPoint(int((x_phys - vl) / s), int((y_phys - vt) / s))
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
        s = self._scale_at(0, 0) or 1.0
        vl, vt = self._origin_physical()

        def phys(rect):
            x, y, w, h = rect
            return [int(vl + x * s), int(vt + y * s), int(vl + (x + w) * s), int(vt + (y + h) * s)]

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
        s = self._scale_at(0, 0) or 1.0
        vl, vt = self._origin_physical()
        return (int(vl + x * s), int(vt + y * s), int(vl + (x + w) * s), int(vt + (y + h) * s))

    def card_hit_id(self) -> str | None:
        return self._card_hit_id

    def card_buttons_physical(self) -> dict:
        """当前卡片上各按钮的**屏幕物理矩形**（供 QA / 自动化点击，免得手算坐标）。

        与绘制共用 `card_layout`，所以这里给出的位置就是用户看到的按钮位置。
        """
        hit = next((h for h in self.hits if h.hit_id == self._card_hit_id), None)
        if hit is None:
            return {}
        s = self._scale_at(0, 0) or 1.0
        vl, vt = self._origin_physical()

        def to_phys(rect):
            bx, by, bw, bh = rect
            return [int(vl + bx * s), int(vt + by * s), int(vl + (bx + bw) * s), int(vt + (by + bh) * s)]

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
        s = self._scale_at(x_phys, y_phys) or 1.0
        vl, vt = self._origin_physical()
        lx, ly = (x_phys - vl) / s, (y_phys - vt) / s
        pt = QPoint(int(lx), int(ly))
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
        s = self._scale_at(0, 0) or 1.0
        vl, vt = self._origin_physical()
        lx, ly = (x - vl) / s, (y - vt) / s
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
        try:
            from . import winapi as _wa
            _wa.bind()
            u32 = _wa.user32
            r_down = bool(u32.GetAsyncKeyState(0x02) & 0x8000)     # VK_RBUTTON
            l_down = bool(u32.GetAsyncKeyState(0x01) & 0x8000)     # VK_LBUTTON
            if r_down and not self._rbutton_down and not self.card_active():
                hit = self.hit_at_physical(*_wa.cursor_pos())
                if hit is not None:
                    self.toggle_card(hit.hit_id)
                    print("[right-click/poll] %s → %s提示卡" % (
                        hit.risk_name, "显示" if self.card_active() else "收起"), flush=True)
            if l_down and not self._lbutton_down and self.card_active():
                self.dismiss_card_unless_inside(*_wa.cursor_pos())
            self._rbutton_down, self._lbutton_down = r_down, l_down
        except Exception:
            pass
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
        return self.hover_cards and hit.hit_id == self._card_hit_id

    def _cursor_logical(self) -> tuple[int, int]:
        from .winapi import cursor_pos

        cx, cy = cursor_pos()
        s = self._scale_at(cx, cy)
        vl, vt = self._origin_physical()
        pos = (int((cx - vl) / s), int((cy - vt) / s))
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
        if not self.enabled:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        for hit in self.hits:
            self._draw_hit(painter, hit)
        card_hit = next((h for h in self.hits if h.hit_id == self._card_hit_id), None)
        if self._hover_variant and card_hit is not None and card_hit.hit_id == self._hover_variant[0]:
            self._draw_variant_bubble(painter, card_hit, self._hover_variant[1])
        self._draw_status_chip(painter)
        painter.end()

    def _draw_variant_bubble(self, painter: QPainter, hit: Hit, index: int) -> None:
        """方案气泡：标题（方案号 + 来源）+ 该方案要替换成的文字 + 一行点击提示。"""
        x, y, w, h = self.variant_bubble_logical(hit, index)
        style = self._style(hit.level)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(18, 35, 59, 38))
        painter.drawRoundedRect(QRectF(x + 1.5, y + 2.5, w, h), 8, 8)
        painter.setBrush(QColor(255, 255, 255, 252))
        painter.setPen(QPen(QColor(style.border), 1))
        painter.drawRoundedRect(QRectF(x, y, w, h), 8, 8)

        pad = 12
        label = str((hit.variants[index - 1] or {}).get("label") or "")
        painter.setFont(QFont("Microsoft YaHei", 9))
        painter.setPen(QColor(22, 37, 59))
        title = f"方案 {index}" + (f" · {label}" if label else "")
        painter.drawText(QRectF(x + pad, y + 8, w - pad * 2, 18), Qt.AlignVCenter | Qt.AlignLeft,
                         _elide(painter, title, w - pad * 2))
        painter.setPen(QColor(style.border))
        painter.drawLine(int(x + pad), int(y + 28), int(x + w - pad), int(y + 28))

        fm = QFontMetrics(QFont("Microsoft YaHei", 9))
        body_h = h - 34 - 24
        painter.setFont(QFont("Microsoft YaHei", 9))
        painter.setPen(QColor(22, 37, 59))
        painter.drawText(QRectF(x + pad, y + 32, w - pad * 2, body_h),
                         Qt.TextWordWrap | Qt.AlignTop | Qt.AlignLeft,
                         _elide_lines(painter, hit.suggestion_text(index), w - pad * 2,
                                      max(1, body_h // max(1, fm.lineSpacing()))))
        painter.setFont(QFont("Microsoft YaHei", 8))
        painter.setPen(QColor(36, 87, 214))
        painter.drawText(QRectF(x + pad, y + h - 22, w - pad * 2, 16), Qt.AlignVCenter | Qt.AlignLeft,
                         f"点击此处 → 用方案 {index} 替换文档原文")

    def _style(self, level: str) -> LevelStyle:
        if level == "LOW" and self.high_contrast:
            return HIGH_CONTRAST_LOW
        return LEVEL_STYLES.get(level, LEVEL_STYLES["MEDIUM"])

    def _draw_hit(self, painter: QPainter, hit: Hit) -> None:
        style = self._style(hit.level)
        bx, by, bw, bh = self._to_logical_rect(hit.rect)
        rect = QRectF(bx, by, bw, bh)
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

    def _draw_card(self, painter: QPainter, hit: Hit, style: LevelStyle, card: tuple[int, int, int, int]) -> None:
        x, y, w, h = card
        shadow = QRectF(x + 1.5, y + 2.5, w, h)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(18, 35, 59, 38))
        painter.drawRoundedRect(shadow, 8, 8)

        body = QRectF(x, y, w, h)
        painter.setBrush(QColor(255, 255, 255, 246))
        painter.setPen(QPen(QColor(225, 231, 239), 1))
        painter.drawRoundedRect(body, 8, 8)

        g = self.card_layout(hit, card)
        pad = g["pad"]

        def button(rect, label, *, fill, border, ink, bold=False, font_pt=8):
            painter.setBrush(QColor(fill))
            painter.setPen(QPen(QColor(border), 1) if border else Qt.NoPen)
            painter.drawRoundedRect(QRectF(*rect), 6, 6)
            f = QFont("Microsoft YaHei", font_pt)
            f.setBold(bold)
            painter.setFont(f)
            painter.setPen(QColor(ink))
            painter.drawText(QRectF(*rect), Qt.AlignCenter, label)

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
        painter.setPen(QColor(22, 37, 59))
        name_rect = QRectF(tx + pill_w + 8, ty, tw - pill_w - 8, self.PILL_HEIGHT)
        painter.drawText(name_rect, Qt.AlignVCenter | Qt.AlignLeft,
                         _elide(painter, hit.title, int(name_rect.width())))

        # ── 第 2 行：条款 · 页码 · 来源 · 置信度（对方风险条目里本来就有的信息）──────
        # 不显示内部类型码（LONG_PAYMENT_TERM 这种），那是给机器看的；风险名已经在上一行。
        small = QFont("Microsoft YaHei", 8)
        painter.setFont(small)
        painter.setPen(QColor(83, 100, 122))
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
        painter.setPen(QColor(83, 100, 122))
        ev = " ".join((hit.evidence or "（无原文证据）").split())
        painter.drawText(QRectF(*g["evidence"]), Qt.AlignVCenter | Qt.AlignLeft,
                         _elide(painter, ev, g["evidence"][2]))

        # ── 展开区 ──────────────────────────────────────────────────────────────
        if hit.expanded:
            def section(rect, label, text, color, max_lines=None):
                lx, ly, lw, lh = rect
                painter.setFont(small)
                painter.setPen(QColor(22, 37, 59))
                painter.drawText(QRectF(lx, ly, lw, self.SECTION_LABEL_H), Qt.AlignLeft, label)
                painter.setPen(QColor(color))
                lines = max_lines or self.SECTION_MAX_LINES
                painter.drawText(QRectF(lx, ly + self.SECTION_LABEL_H, lw, lh - self.SECTION_LABEL_H),
                                 Qt.TextWordWrap | Qt.AlignTop | Qt.AlignLeft,
                                 _elide_lines(painter, text, lw, lines))

            if "original" in g:
                section(g["original"], "风险原文", hit.evidence or "（无原文证据）",
                        QColor(83, 100, 122).name())
            if "reason" in g:
                section(g["reason"], "风险原因", hit.reason or "（未提供风险原因）",
                        QColor(22, 37, 59).name())
            if "potential" in g:
                section(g["potential"], "潜在影响", hit.potential_impact or "（对方未给出）",
                        QColor(83, 100, 122).name())
            if hit.fb_note:
                painter.setFont(small)
                painter.setPen(QColor(35, 113, 90) if hit.fb_note.startswith("已") else QColor(180, 35, 50))
                painter.drawText(QRectF(*g["fbn"]), Qt.AlignVCenter | Qt.AlignLeft,
                                 _elide(painter, hit.fb_note, g["fbn"][2]))
            if "suggest" in g:
                # 这一节是 ContractMind 给的**修改方向**（指路），不是可直接替换的条款
                section(g["suggest"], "修改方向（ContractMind）",
                        hit.suggestion or hit.suggested_clause or "（对方未给出）",
                        QColor(180, 35, 50).name())
            if "reference" in g:
                section(g["reference"], f"参考条文 · {hit.reference_name or hit.reference_code}",
                        hit.reference_text, QColor(36, 87, 214).name())
            if "ai" in g:
                lx, ly, lw, lh = g["ai"]
                painter.setFont(small)
                painter.setPen(QColor(22, 37, 59))
                painter.drawText(QRectF(lx, ly, lw, self.SECTION_LABEL_H), Qt.AlignLeft, "AI 助手")
                painter.setPen(QColor(36, 87, 214))
                painter.drawText(QRectF(lx, ly + self.SECTION_LABEL_H, lw, lh - self.SECTION_LABEL_H),
                                 Qt.TextWordWrap | Qt.AlignTop | Qt.AlignLeft,
                                 _elide_lines(painter, hit.ai_text or "正在询问…", lw, 4))

        # 展开区（建议方案那一排由 _draw_card 里单独画圈）
        if "decision" in g:
            rx, ry, rw, rh = g["decision"]
            if hit.decision == "accept":
                label = "已接受 · 撤销" if hit.revision_undoable else "已接受"
                button(g["decision"], label, fill=0xEDF7F2, border=0x23715A, ink=0x23715A)
            else:
                button(g["decision"], "已拒绝", fill=0xF5F7FA, border=0xE1E7EF, ink=0x53647A)
        elif "variants_hint" in g:
            # 按下"接受并修订"之后：先一行提示，再把方案列成长方形按钮（和上面按钮同款）
            hx, hy, hw, hh = g["variants_hint"]
            painter.setFont(QFont("Microsoft YaHei", 8))
            painter.setPen(QColor(83, 100, 122))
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
                       fill=0xEEF3FE if hovered else 0xFFFFFF,
                       border=0x2457D6 if hovered else 0xE1E7EF,
                       ink=0x2457D6, bold=hovered)
            if "variants_cancel" in g:
                button(g["variants_cancel"], "取消（返回）", fill=0xF5F7FA, border=0xE1E7EF, ink=0x53647A)
        elif "m3" in g:
            rx, ry, rw, rh = g["m3"]
            half = (rw - 8) // 2
            button((rx, ry, half, rh), "拒绝", fill=0xFFFFFF, border=0xE1E7EF, ink=0x53647A)
            if len(hit.variants) > 1:
                label = "接受并修订 ▸"
            elif len(hit.variants) == 1:
                label = "接受并修订"
            else:
                # 只有修改方向、没有可替换条款时，别假装能"接受修订"——先去要一条真正的条款
                label = "让 AI 按方向写条款"
            button((rx + half + 8, ry, half, rh), label, fill=0x2457D6, border=0, ink=0xFFFFFF)

        if "feedback" in g:
            fx, fy, fw, fh = g["feedback"]
            third = (fw - 12) // 3
            chosen = hit.fb_note
            button((fx, fy, third, fh), "正确",
                   fill=0xEDF7F2 if (hit.decision is None and "正确" in chosen) else 0xFFFFFF,
                   border=0x23715A, ink=0x23715A)
            button((fx + third + 6, fy, third, fh), "误报",
                   fill=0xFFFFFF, border=0xE1E7EF, ink=0x53647A)
            button((fx + (third + 6) * 2, fy, third, fh), "修正",
                   fill=0xFFFFFF, border=0xE1E7EF, ink=0x53647A)

        mx, my, mw, mh = g["main"]
        half = (mw - 8) // 2
        button((mx, my, half, mh), "收起 ▴" if hit.expanded else "展开 ▾",
               fill=0xFFFFFF, border=0xE1E7EF, ink=0x2457D6, bold=True)
        ai_label = {"asking": "询问中…", "done": "再问一次", "failed": "重试 AI"}.get(hit.ai_state, "询问 AI 助手")
        button((mx + half + 8, my, half, mh), ai_label,
               fill=0xFFFFFF, border=0xDCE6F8, ink=0x2457D6)

    def _draw_status_chip(self, painter: QPainter) -> None:
        text = f"ContractSentinel · {self.status_text}"
        font = QFont("Microsoft YaHei", 8)
        painter.setFont(font)
        # 虚拟桌面顶部可能在副屏负坐标；状态条须落在当前文档所在屏幕内。
        anchor = getattr(self, "status_anchor", None)
        monitor = self.display.monitor_at(*anchor) if anchor else self.display.primary
        ml, mt, mw, mh = self._to_logical_rect(monitor.work)
        w = min(painter.fontMetrics().horizontalAdvance(text) + 20, max(180, mw - 28))
        chip = QRectF(ml + mw - w - 14, mt + 14, w, 26)
        painter.setPen(QPen(QColor(225, 231, 239), 1))
        painter.setBrush(QColor(255, 255, 255, 235))
        painter.drawRoundedRect(chip, 12, 12)
        painter.setPen(QColor(22, 37, 59))
        painter.drawText(chip, Qt.AlignCenter, _elide(painter, text, int(w - 20)))

    # ------------------------------------------------------------------ 交互
    def mousePressEvent(self, event) -> None:  # noqa: N802
        if self._click_through:
            return
        pos = event.position()
        hit = next((h for h in self.hits if h.hit_id == self._card_hit_id), None)
        if hit is None:
            return
        x, y, w, h = self._card_rect_logical(hit)
        card = QRectF(x, y, w, h)
        if not card.contains(pos):
            return                                  # 点击框本身不做处理（保持文档可正常操作）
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
                 revision_mode: str = "cover", appearance=None):
        self._app = QApplication.instance() or QApplication([])
        self._app.setQuitOnLastWindowClosed(False)
        self.window = OverlayWindow(
            display, high_contrast=high_contrast, exclude_from_capture=exclude_from_capture,
            revision_mode=revision_mode,
        )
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
