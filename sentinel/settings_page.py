"""设置页 —— 独立窗口（2026-11-11）。

入口：
  * 面板标题条的齿轮
  * 悬浮岛右键 → 「设置页」

卡包式：固定尺寸、无下拉、无滚动条、一页展示完整；
三张卡 = 功能（Agent）/ 显示 / 技能。

值怎么写回：
  * 与面板 values() 同款格式 → ControlCenter.apply() 负责落盘并应用；
  * 技能走 SkillManager（添加本地 / GitHub、启用禁用、删除）。
"""

from __future__ import annotations

from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from .agent.skills import SkillManager
from .panel import (
    GLASS_BOTTOM,
    GLASS_TOP,
    PANEL_QSS,
    IconButton,
    TokenCheckBox,
    ui_font,
)

# 页面是「内容窗口」：玻璃比岛/面板更实一点（底下的东西不透出来）
_PAGE_ALPHA_TOP = 248
_PAGE_ALPHA_BOTTOM = 240
_PAGE_MARGIN = 10
_PAGE_RADIUS = 18

# 页面专属 QSS（叠在 PANEL_QSS 上：开关/滑块/复选等 token 控件沿用面板样式）
_PAGE_QSS_EXTRA = """
QWidget#pageRoot { background: transparent; }
QLabel#pageTitle { color: #FFFFFF; font-size: 16px; }
QLabel#pageSub { color: #8CFFFFFF; font-size: 12px; }
QLabel#cardTitle { color: #9EFFFFFF; font-size: 13px; }
QLabel#hint { color: #8CFFFFFF; font-size: 11px; }
QLabel#skillName { color: #9EFFFFFF; font-size: 12px; }
QLabel#skillStatus { color: #C24DFF; font-size: 11px; }
QLineEdit {
    background: #14FFFFFF;
    border: 1px solid #2EFFFFFF;
    border-radius: 8px;
    color: #9EFFFFFF;
    font-size: 12px;
    padding: 4px 8px;
}
QLineEdit:focus { border: 1px solid #76A5FF; }
QPushButton#pageBtn {
    background: #1B324E;
    color: #76A5FF;
    border: 1px solid #2EFFFFFF;
    border-radius: 8px;
    font-size: 12px;
    padding: 4px 10px;
}
QPushButton#pageBtn:hover { background: #214066; }
"""


class SettingsPage(QWidget):
    """设置页：功能 / 显示 / 技能 三张卡，固定尺寸、无滚动条。

    * 值：与面板 values() 同款 → ControlCenter.apply()（落盘 + 应用）
    * 技能：SkillManager（添加本地 / GitHub、启用禁用、删除）
    """

    settings_changed = Signal(dict)
    closed = Signal()

    W = 1200
    H = 560
    CARD_W = 276
    MAX_SKILL_ROWS = 5

    def __init__(self, settings, skill_mgr, control, parent=None):
        super().__init__(parent)
        self._settings = settings
        self._mgr = skill_mgr if skill_mgr is not None else SkillManager()
        self._control = control
        self.setObjectName("pageRoot")
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setStyleSheet(PANEL_QSS + "\n" + _PAGE_QSS_EXTRA)
        self.setFixedSize(self.W, self.H)
        self.setFocusPolicy(Qt.StrongFocus)
        self._dragging = False
        self._drag_off = None
        self._build()
        self._load_values()
        self._refresh_skills()

    # ------------------------------------------------------------------ 绘制（液态玻璃，同岛/面板材质，更实）
    def paintEvent(self, event) -> None:      # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        W, H = self.width(), self.height()
        card = QRectF(_PAGE_MARGIN, _PAGE_MARGIN, W - 2 * _PAGE_MARGIN, H - 2 * _PAGE_MARGIN)
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(QColor(0, 0, 0, 58), 6))
        painter.drawRoundedRect(card, _PAGE_RADIUS, _PAGE_RADIUS)
        painter.setPen(QPen(QColor(0, 0, 0, 92), 2.4))
        painter.drawRoundedRect(card, _PAGE_RADIUS, _PAGE_RADIUS)
        mid = ((GLASS_TOP[0] + GLASS_BOTTOM[0]) // 2, (GLASS_TOP[1] + GLASS_BOTTOM[1]) // 2,
               (GLASS_TOP[2] + GLASS_BOTTOM[2]) // 2, (_PAGE_ALPHA_TOP + _PAGE_ALPHA_BOTTOM) // 2)
        grad = QLinearGradient(0, card.top(), 0, card.bottom())
        grad.setColorAt(0.0, QColor(*GLASS_TOP, _PAGE_ALPHA_TOP))
        grad.setColorAt(0.5, QColor(*mid))
        grad.setColorAt(1.0, QColor(*GLASS_BOTTOM, _PAGE_ALPHA_BOTTOM))
        painter.setBrush(grad)
        painter.setPen(QPen(QColor(255, 255, 255, 44), 1))
        painter.drawRoundedRect(card, _PAGE_RADIUS, _PAGE_RADIUS)
        x0, x1 = card.left() + _PAGE_RADIUS, card.right() - _PAGE_RADIUS
        rim = QLinearGradient(x0, 0, x1, 0)
        rim.setColorAt(0.0, QColor(255, 255, 255, 0))
        rim.setColorAt(0.5, QColor(255, 255, 255, 118))
        rim.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.setPen(QPen(rim, 1.2))
        painter.drawLine(int(x0), int(card.top()) + 1, int(x1), int(card.top()) + 1)
        painter.end()

    # ------------------------------------------------------------------ 拖动移动窗口
    def _is_interactive(self, w) -> bool:
        """按在交互控件（按钮/开关/滑块/输入框/下拉）上就不拖动，让控件自己处理。"""
        from PySide6.QtWidgets import QCheckBox, QComboBox, QSlider, QLineEdit, QPushButton
        p = w
        while p is not None and p is not self:
            if isinstance(p, (QPushButton, QCheckBox, QComboBox, QSlider, QLineEdit)):
                return True
            p = p.parent()
        return False

    def mousePressEvent(self, event):      # noqa: N802
        if event.button() == Qt.LeftButton and not self._is_interactive(self.childAt(event.position().toPoint())):
            self._drag_off = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            self._dragging = True
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):       # noqa: N802
        if self._dragging and self._drag_off is not None and (event.buttons() & Qt.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_off)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):    # noqa: N802
        if self._dragging:
            self._dragging = False
            event.accept()
            return
        super().mouseReleaseEvent(event)

    # ------------------------------------------------------------------ 构建
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(_PAGE_MARGIN + 16, _PAGE_MARGIN + 12, _PAGE_MARGIN + 16, _PAGE_MARGIN + 16)
        root.setSpacing(10)

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(10)
        t = QLabel("设置")
        t.setObjectName("pageTitle")
        t.setFont(ui_font(16, weight=QFont.DemiBold))
        head.addWidget(t)
        sub = QLabel("ContractSentinel · 功能 / 显示 / 技能")
        sub.setObjectName("pageSub")
        sub.setFont(ui_font(12))
        head.addWidget(sub)
        head.addStretch(1)
        self.btn_close = IconButton("close", "关闭", size=30, on_navy=True)
        self.btn_close.clicked.connect(self.close)
        head.addWidget(self.btn_close)
        root.addLayout(head)

        cards = QHBoxLayout()
        cards.setContentsMargins(0, 0, 0, 0)
        cards.setSpacing(10)
        cards.addWidget(self._card_features())
        cards.addWidget(self._card_display())
        cards.addWidget(self._card_skills())
        cards.addWidget(self._card_experimental())
        root.addLayout(cards, 1)

    def _new_card(self, title: str) -> tuple:
        card = QFrame()
        card.setObjectName("card")
        card.setFixedWidth(self.CARD_W)
        v = QVBoxLayout(card)
        v.setContentsMargins(14, 12, 14, 12)
        v.setSpacing(8)
        t = QLabel(title)
        t.setObjectName("cardTitle")
        t.setFont(ui_font(13, weight=QFont.DemiBold))
        v.addWidget(t)
        return card, v

    def _slider_row(self, v: QVBoxLayout, label: str, lo: int, hi: int,
                    val: int, unit: str = "") -> QSlider:
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        lab = QLabel(label)
        lab.setObjectName("hint")
        lab.setFont(ui_font(12))
        row.addWidget(lab)
        sl = QSlider(Qt.Horizontal)
        sl.setRange(lo, hi)
        sl.setValue(val)
        row.addWidget(sl, 1)
        pill = QLabel(f"{val}{unit}")
        pill.setObjectName("hint")
        pill.setFont(ui_font(12))
        pill.setMinimumWidth(36)
        pill.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row.addWidget(pill)
        v.addLayout(row)

        def _on_change(v2: int) -> None:
            pill.setText(f"{v2}{unit}")
            self._emit()

        sl.valueChanged.connect(_on_change)
        return sl

    # ------------------------------------------------------------------ 功能卡
    def _card_features(self) -> QWidget:
        card, v = self._new_card("功能")
        self.sw_agent_enabled = TokenCheckBox("启用 Agent")
        self.sw_agent_enabled.toggled.connect(self._emit)
        v.addWidget(self.sw_agent_enabled)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        lab = QLabel("自主")
        lab.setObjectName("hint")
        lab.setFont(ui_font(12))
        row.addWidget(lab)
        self.sl_tier = QSlider(Qt.Horizontal)
        self.sl_tier.setRange(1, 3)
        self.sl_tier.setSingleStep(1)
        self.sl_tier.setPageStep(1)
        row.addWidget(self.sl_tier, 1)
        self.lb_tier = QLabel("2")
        self.lb_tier.setObjectName("hint")
        self.lb_tier.setFont(ui_font(12))
        self.lb_tier.setMinimumWidth(16)
        self.lb_tier.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row.addWidget(self.lb_tier)
        v.addLayout(row)
        self.lb_tier_desc = QLabel("")
        self.lb_tier_desc.setObjectName("hint")
        self.lb_tier_desc.setFont(ui_font(11))
        self.lb_tier_desc.setWordWrap(True)
        v.addWidget(self.lb_tier_desc)
        self.sl_tier.valueChanged.connect(self._on_tier)

        self.sl_auto = self._slider_row(v, "自动执行 ≥", 50, 100, 85, "%")
        self.sl_ask = self._slider_row(v, "询问 ≥", 30, 90, 60, "%")

        self.sw_archive = TokenCheckBox("自动归档（匹配 ≥80% 才动手）")
        self.sw_archive.toggled.connect(self._emit)
        v.addWidget(self.sw_archive)
        self.sw_second = TokenCheckBox("LLM 二次意见")
        self.sw_second.toggled.connect(self._emit)
        v.addWidget(self.sw_second)
        self.sw_report = TokenCheckBox("自动回传 ContractMind")
        self.sw_report.toggled.connect(self._emit)
        v.addWidget(self.sw_report)
        v.addStretch(1)
        return card

    def _on_tier(self, v: int) -> None:
        self.lb_tier.setText(str(v))
        desc = {1: "纯副驾：只建议，都你来动手",
                2: "半自主：高置信自动，低置信问你",
                3: "自主：阈值内全部自动执行"}.get(v, "")
        self.lb_tier_desc.setText(desc)
        self._emit()

    # ------------------------------------------------------------------ 显示卡
    def _card_display(self) -> QWidget:
        card, v = self._new_card("显示")
        self.sw_annotations = TokenCheckBox("显示标注")
        self.sw_annotations.toggled.connect(self._emit)
        v.addWidget(self.sw_annotations)
        self.sw_hover = TokenCheckBox("悬停卡")
        self.sw_hover.toggled.connect(self._emit)
        v.addWidget(self.sw_hover)
        self.sl_alpha = self._slider_row(v, "浓淡", 40, 255, 110)
        self.sw_contrast = TokenCheckBox("高对比")
        self.sw_contrast.toggled.connect(self._emit)
        v.addWidget(self.sw_contrast)
        self.sw_anim = TokenCheckBox("动画")
        self.sw_anim.toggled.connect(self._emit)
        v.addWidget(self.sw_anim)
        self.sl_border = self._slider_row(v, "边框宽度", 2, 8, 3)
        v.addStretch(1)
        return card

    # ------------------------------------------------------------------ 技能卡
    def _card_skills(self) -> QWidget:
        card, v = self._new_card("技能")
        self.sw_skills = TokenCheckBox("启用 Skill 系统")
        self.sw_skills.toggled.connect(self._emit)
        v.addWidget(self.sw_skills)

        self._skill_list = QWidget()
        sl = QVBoxLayout(self._skill_list)
        sl.setContentsMargins(0, 0, 0, 0)
        sl.setSpacing(4)
        v.addWidget(self._skill_list)

        row1 = QHBoxLayout()
        row1.setContentsMargins(0, 0, 0, 0)
        row1.setSpacing(6)
        self.ed_local = QLineEdit()
        self.ed_local.setPlaceholderText("本地路径（含 SKILL.md 的文件夹）")
        row1.addWidget(self.ed_local, 1)
        b1 = QPushButton("添加")
        b1.setObjectName("pageBtn")
        b1.clicked.connect(lambda: self._add_skill("local"))
        row1.addWidget(b1)
        v.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(6)
        self.ed_gh = QLineEdit()
        self.ed_gh.setPlaceholderText("GitHub 链接（仓库或 SKILL.md）")
        row2.addWidget(self.ed_gh, 1)
        b2 = QPushButton("添加")
        b2.setObjectName("pageBtn")
        b2.clicked.connect(lambda: self._add_skill("github"))
        row2.addWidget(b2)
        v.addLayout(row2)

        self.lb_skill_status = QLabel("")
        self.lb_skill_status.setObjectName("skillStatus")
        self.lb_skill_status.setFont(ui_font(11))
        self.lb_skill_status.setWordWrap(True)
        v.addWidget(self.lb_skill_status)
        v.addStretch(1)
        return card

    # ------------------------------------------------------------------ 实验性功能卡（2026-11-11）
    # 总开关 + 面板控件勾选（勾选=显示在面板，取消=从面板下掉；备用控件=默认可勾）
    _EXP_WIDGETS = [
        ("doc_score", "文档名/评分"),
        ("action_bar", "核心动作条"),
        ("settings", "设置组"),
        ("contractmind", "ContractMind"),
        ("library", "本机合同库"),
        ("risks", "风险清单"),
        ("footer", "底部栏"),
    ]

    def _card_experimental(self) -> QWidget:
        card, v = self._new_card("实验性功能")
        self.sw_experimental = TokenCheckBox("实验性功能（拖动/右键/增删）")
        self.sw_experimental.toggled.connect(self._on_experimental_toggled)
        v.addWidget(self.sw_experimental)
        self._exp_list = QWidget()
        el = QVBoxLayout(self._exp_list)
        el.setContentsMargins(0, 0, 0, 0)
        el.setSpacing(4)
        hint = QLabel("面板控件（勾选=显示）")
        hint.setObjectName("hint")
        hint.setFont(ui_font(11))
        el.addWidget(hint)
        self._exp_widget_checks: dict = {}
        for wid, wname in self._EXP_WIDGETS:
            cb = TokenCheckBox(wname)
            cb.setChecked(True)
            cb.setMaximumHeight(24)
            self._exp_widget_checks[wid] = cb
            el.addWidget(cb)
        v.addWidget(self._exp_list)
        v.addStretch(1)
        self._exp_list.setVisible(False)
        return card

    def _on_experimental_toggled(self, on: bool) -> None:
        self._exp_list.setVisible(bool(on))
        self._emit()

    def _refresh_skills(self) -> None:
        sl = self._skill_list.layout()
        while sl.count():
            item = sl.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        try:
            skills = self._mgr.list()
        except Exception:
            skills = []
        for sk in skills[:self.MAX_SKILL_ROWS]:
            row = QWidget()
            rh = QHBoxLayout(row)
            rh.setContentsMargins(0, 0, 0, 0)
            rh.setSpacing(6)
            name = QLabel(sk.display_name or sk.name)
            name.setObjectName("skillName")
            name.setFont(ui_font(12))
            name.setToolTip(f"{sk.name} · {sk.description or sk.source or ''}")
            rh.addWidget(name, 1)
            cb = TokenCheckBox("启用")
            cb.setChecked(bool(sk.enabled))
            cb.setMaximumHeight(24)
            cb.toggled.connect(lambda on, n=sk.name: self._set_skill(n, on))
            rh.addWidget(cb)
            btn = IconButton("close", f"删除 {sk.name}", size=24, on_navy=True)
            btn.clicked.connect(lambda _c=False, n=sk.name: self._remove_skill(n))
            rh.addWidget(btn)
            sl.addWidget(row)
        if len(skills) > self.MAX_SKILL_ROWS:
            more = QLabel(f"… 还有 {len(skills) - self.MAX_SKILL_ROWS} 个")
            more.setObjectName("hint")
            more.setFont(ui_font(11))
            sl.addWidget(more)
        if not skills:
            empty = QLabel("还没有技能，在下方添加一个")
            empty.setObjectName("hint")
            empty.setFont(ui_font(11))
            sl.addWidget(empty)

    def _set_skill(self, name: str, on: bool) -> None:
        try:
            self._mgr.set_enabled(name, bool(on))
            self._skill_status(f"{'已启用' if on else '已禁用'}：{name}")
        except Exception as exc:
            self._skill_status(f"失败：{type(exc).__name__}: {exc}")

    def _remove_skill(self, name: str) -> None:
        try:
            self._mgr.remove(name)
            self._skill_status(f"已删除：{name}")
            self._refresh_skills()
        except Exception as exc:
            self._skill_status(f"失败：{type(exc).__name__}: {exc}")

    def _add_skill(self, kind: str) -> None:
        ed = self.ed_local if kind == "local" else self.ed_gh
        text = ed.text().strip()
        if not text:
            self._skill_status("先填一个路径 / 链接")
            return
        try:
            sk = self._mgr.add_local(text) if kind == "local" else self._mgr.add_github(text)
            ed.clear()
            self._skill_status(f"已添加：{sk.name}")
            self._refresh_skills()
        except Exception as exc:
            self._skill_status(f"失败：{type(exc).__name__}: {exc}")

    def _skill_status(self, text: str) -> None:
        self.lb_skill_status.setText(text)

    # ------------------------------------------------------------------ 值
    def _load_values(self) -> None:
        ag = self._settings.agent
        ap = self._settings.appearance
        sync = self._settings.sync
        self.sw_agent_enabled.setChecked(bool(getattr(ag, "enabled", True)))
        tier = int(getattr(ag, "autonomy_tier", 2))
        self.sl_tier.setValue(tier)
        self.lb_tier.setText(str(tier))
        self.lb_tier_desc.setText({1: "纯副驾：只建议，都你来动手",
                                   2: "半自主：高置信自动，低置信问你",
                                   3: "自主：阈值内全部自动执行"}.get(tier, ""))
        self.sl_auto.setValue(int(round(float(getattr(ag, "auto_threshold", 0.85)) * 100)))
        self.sl_ask.setValue(int(round(float(getattr(ag, "ask_threshold", 0.60)) * 100)))
        self.sw_archive.setChecked(bool(getattr(ag, "auto_archive", False)))
        self.sw_second.setChecked(bool(getattr(ag, "second_opinion", True)))
        self.sw_skills.setChecked(bool(getattr(ag, "skills_enabled", True)))
        self.sw_report.setChecked(bool(getattr(sync, "report_results", False)))
        self.sw_annotations.setChecked(bool(getattr(ap, "annotations_visible", True)))
        self.sw_hover.setChecked(bool(getattr(ap, "hover_cards", True)))
        self.sl_alpha.setValue(int(getattr(ap, "border_alpha", 110)))
        self.sw_contrast.setChecked(bool(getattr(ap, "high_contrast", False)))
        self.sw_anim.setChecked(bool(getattr(ap, "animations", True)))
        self.sl_border.setValue(int(round(float(getattr(ap, "border_width", 1.5)) * 2)))
        # 实验性功能：总开关 + 控件勾选
        self.sw_experimental.setChecked(bool(getattr(ap, "experimental_enabled", False)))
        pw = getattr(ap, "panel_widgets", {}) or {}
        for wid, cb in self._exp_widget_checks.items():
            cb.setChecked(bool(pw.get(wid, {}).get("enabled", True)))
        self._exp_list.setVisible(self.sw_experimental.isChecked())

    def _emit(self) -> None:
        self.settings_changed.emit(self.values())

    def values(self) -> dict:
        existing = dict(getattr(self._settings.appearance, "panel_widgets", {}) or {})
        pw = {}
        for wid, cb in self._exp_widget_checks.items():
            e = dict(existing.get(wid, {}))
            e["enabled"] = cb.isChecked()
            pw[wid] = e
        return {
            "agent_enabled": self.sw_agent_enabled.isChecked(),
            "agent_tier": self.sl_tier.value(),
            "agent_auto_threshold": self.sl_auto.value() / 100.0,
            "agent_ask_threshold": self.sl_ask.value() / 100.0,
            "agent_auto_archive": self.sw_archive.isChecked(),
            "second_opinion": self.sw_second.isChecked(),
            "skills_enabled": self.sw_skills.isChecked(),
            "sync_report": self.sw_report.isChecked(),
            "annotations_visible": self.sw_annotations.isChecked(),
            "hover_cards": self.sw_hover.isChecked(),
            "border_alpha": self.sl_alpha.value(),
            "high_contrast": self.sw_contrast.isChecked(),
            "animations": self.sw_anim.isChecked(),
            "border_width": self.sl_border.value() / 2,
            "experimental_enabled": self.sw_experimental.isChecked(),
            "panel_widgets": pw,
        }

    # ------------------------------------------------------------------ 窗口行为
    def close(self) -> None:
        self.closed.emit()
        self.hide()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key_Escape:
            self.close()
        else:
            super().keyPressEvent(event)
