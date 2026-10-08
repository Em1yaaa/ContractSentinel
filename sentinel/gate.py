"""合同闸门：先判断"屏幕上这是不是合同"，再决定要不要报风险（FR-02）。

为什么必须有：风险关键词会出现在非合同场景里 —— 聊天里讨论"违约金"、代码注释里写
"解除合同"、邮件里引用条款。如果不设闸门，组件会在这些窗口上乱弹框，非常吵。

判定策略（三级递进，只做便宜的前两级；模型判定留给 M2）：
  1. 标题/文件名启发式：合同、协议、采购、服务、保密、NDA、contract、agreement…
  2. 结构启发式：OCR 文本里命中的合同要素个数（甲方/乙方/价款/验收/违约/争议…）
  3. （M2）模型判定：仅在前两级模糊时调用
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# 标题线索（命中一个即给较高基础分）
TITLE_HINTS: tuple[str, ...] = (
    "合同", "协议", "契约", "订单", "采购", "保密", "NDA", "条款",
    "contract", "agreement", "nda", "terms",
)

# 结构线索：合同要素 → 权重
ELEMENT_HINTS: dict[str, float] = {
    "甲方": 1.0,
    "乙方": 1.0,
    "丙方": 0.6,
    "合同金额": 0.8,
    "价款": 0.8,
    "总价款": 0.8,
    "人民币": 0.5,
    "验收": 0.7,
    "违约": 0.7,
    "保密": 0.6,
    "争议": 0.6,
    "仲裁": 0.5,
    "管辖": 0.5,
    "解除": 0.6,
    "不可抗力": 0.6,
    "知识产权": 0.6,
    "签署": 0.5,
    "盖章": 0.6,
    "生效": 0.5,
    "期限": 0.4,
    "付款": 0.5,
    "服务内容": 0.5,
}

# 明显的"非合同"信号（出现即大幅降权）
NEGATIVE_HINTS: tuple[str, ...] = (
    "欢迎使用", "登录", "注册", "购物车", "朋友圈", "群聊", "发送消息",
    "def ", "import ", "function ", "class ", "SELECT ", "SELECT *",
)

TITLE_WEIGHT = 0.45
ELEMENT_SCALE = 0.12
ELEMENT_CAP = 0.55
NEGATIVE_PENALTY = 0.5
THRESHOLD = 0.5
MIN_TEXT_CHARS = 40

# 应用界面信号：ContractMind 自己的管理页面（规则库/合同档案/看板…）满屏都是"合同、条款、
# 违约、保密"这类词，任何**按关键词**的合同判定都会把它当成合同——实测组件真的在一张
# 「风险规则库」页面上画出了三个框（无限责任/单方解除权/自动续约），纯属误报。
# 这类页面共有的特征是**界面词汇**：按钮、列名、状态。
# 要求**同时命中至少 3 个**才算界面：单个词（例如合同正文里出现一次"统计"）不会误伤。
UI_HINTS: tuple[str, ...] = (
    "规则库", "规则管理", "添加规则", "新建规则", "编辑规则", "规则名称", "规则编码",
    "合同档案", "合同列表", "上传合同", "开始审核", "重新审核",
    "风险等级", "风险类型", "标准条款", "提示词", "模型配置", "系统设置",
    "看板", "统计", "评测", "反馈列表", "导出", "刷新", "搜索", "筛选",
)
UI_HINT_MIN = 3


@dataclass(slots=True)
class GateResult:
    is_contract: bool
    score: float
    title_hit: str = ""
    elements: list[str] = field(default_factory=list)
    negative: str = ""
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "is_contract": self.is_contract,
            "score": round(self.score, 3),
            "title_hit": self.title_hit,
            "elements": self.elements,
            "negative": self.negative,
            "reason": self.reason,
        }


def evaluate(title: str = "", text: str = "", threshold: float = THRESHOLD) -> GateResult:
    """判断当前屏幕内容是否属于合同。"""
    title = title or ""
    text = text or ""
    lowered_title = title.lower()
    lowered_text = text.lower()

    score = 0.0
    title_hit = ""
    for hint in TITLE_HINTS:
        if hint.lower() in lowered_title:
            title_hit = hint
            score += TITLE_WEIGHT
            break

    elements: list[str] = []
    element_score = 0.0
    for key, weight in ELEMENT_HINTS.items():
        if key in text:
            elements.append(key)
            element_score += weight * ELEMENT_SCALE
    score += min(ELEMENT_CAP, element_score)

    # 扫描件常叫 a1.jpg，窗口标题没有合同线索。只认页首独立的文种标题，
    # 且至少两个主体要素；正文或新闻中随意提到“合同”不会提升分数。
    if not title_hit and sum(k in elements for k in ("甲方", "乙方", "丙方")) >= 2:
        for line in text.splitlines()[:8]:
            heading = line.strip()
            if 2 <= len(heading) <= 40 and re.search(r"(?:合同|协议)(?:书)?(?:[（(][^）)]{0,18}[）)])?$", heading):
                title_hit = "页首文种标题"
                score += TITLE_WEIGHT
                break

    negative = ""
    for hint in NEGATIVE_HINTS:
        if hint.lower() in lowered_text:
            negative = hint
            score -= NEGATIVE_PENALTY
            break

    # 文本太短说明只是零星几个字，不足以判定
    if len(text.strip()) < MIN_TEXT_CHARS and not title_hit:
        return GateResult(
            False, max(0.0, score), title_hit, elements, negative,
            f"可见文本过短（{len(text.strip())} 字），不足以判定为合同",
        )

    # 应用界面（ContractMind 自己的管理页）先排除：这类页面光靠"合同/条款/违约"这些词
    # 一定判成合同，但它不是用户要审的合同。要求同时命中 ≥3 个界面词，避免误伤正文。
    ui_hits = [hint for hint in UI_HINTS if hint in text]
    if len(ui_hits) >= UI_HINT_MIN:
        return GateResult(
            False, max(0.0, score - NEGATIVE_PENALTY), title_hit, elements, "",
            f"看起来是 ContractMind 的应用界面而非合同（界面特征 {len(ui_hits)} 项："
            f"{'、'.join(ui_hits[:5])}）",
        )

    is_contract = score >= threshold
    if is_contract:
        detail = f"标题命中「{title_hit}」" if title_hit else "标题无线索"
        reason = f"{detail}，要素 {len(elements)} 项（{'、'.join(elements[:6])}），判定为合同"
    else:
        reason = f"要素仅 {len(elements)} 项、得分 {score:.2f}"
        if negative:
            reason += f"，且出现非合同特征「{negative}」"
    return GateResult(is_contract, max(0.0, score), title_hit, elements, negative, reason)
