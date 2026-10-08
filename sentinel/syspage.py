"""识别"当前屏幕上显示的是 ContractMind 的合同页面"，并取出它打开的是哪份合同。

为什么需要它：用户的要求是"组件就着系统来——与合同管理里打开的内容匹配上"。
在 ContractMind 自己的页面上（浏览器 / 桌面壳），组件不应该自己再按规则猜一遍，
而应该**直接采用该合同在后台的评审结论**。

合同号从哪儿来（按可靠性排序）：
  1. 地址栏 URL —— `127.0.0.1:5173/contracts/8`。地址栏文字本来就在组件抓的那一帧里，
     OCR 能读到（实测已确认）。
  2. 页面标题 —— 有的路由会把合同名放进 `document.title`。
  3. 页面正文 —— 与后台每份合同的条款文本做相似度匹配（`match_contract`）。

页面特征词是 ContractMind 界面独有的（审核结果页的页签/列名），要求同时命中 2 个以上，
避免把普通网页误判成它的页面。
"""

from __future__ import annotations

import re

# ContractMind 审核结果页 / 合同详情页的界面词汇（同时命中 ≥2 个才算它的页面）
PAGE_HINTS: tuple[str, ...] = (
    "智能审核结果", "审核概览", "关键要素", "风险条款", "条款比对", "印章签名",
    "原文证据", "潜在影响", "按风险等级排序", "证据定位基于当前解析版本",
    "合同原文", "逻辑分页", "缺失检测", "综合意见", "报告生成",
)
PAGE_HINT_MIN = 2

# 合同路由：/contracts/8  /contracts/8/risks  #/contracts/8  contract/8
CONTRACT_ROUTE_RE = re.compile(r"contracts?/(\d+)(?:\b|/|\?|#|$)", re.IGNORECASE)
URL_HINT_RE = re.compile(r"(?:https?://|127\.0\.0\.1|localhost|:\d{4,5}/)", re.IGNORECASE)
# 审核结果页右侧面板的列头（用来划出"原文区"的右边界）
RIGHT_PANEL_HEADS: tuple[str, ...] = (
    "智能审核结果", "审核概览", "风险条款", "条款比对", "印章签名",
    "原文证据", "潜在影响", "修改建议", "参考条文", "不合理点",
)


def _joined(*texts: str) -> str:
    return "\n".join(t for t in texts if t)


def looks_like_contractmind_page(*texts: str) -> bool:
    """是不是 ContractMind 自己的页面（按界面词汇判定）。"""
    blob = _joined(*texts)
    if not blob:
        return False
    return sum(1 for h in PAGE_HINTS if h in blob) >= PAGE_HINT_MIN


def contract_id_from_text(*texts: str) -> int | None:
    """从地址栏/标题文本里取合同号。必须像 URL，避免把正文里的 "contracts/8" 误当路由。"""
    blob = _joined(*texts)
    if not blob:
        return None
    for line in blob.splitlines():
        if not URL_HINT_RE.search(line):
            continue
        m = CONTRACT_ROUTE_RE.search(line)
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                return None
    return None


def original_panel_boundary(lines) -> float | None:
    """返回"原文区"的右边界 x（物理像素）；判断不出来返回 None。

    ContractMind 审核结果页左边是合同原文、右边是审核结果。右边那一栏也会引用
    证据原文，如果不过滤，框可能落在右侧的引用上而不是原文里。
    ``lines`` 是 [(text, (x0, y0, x1, y1)), ...]。
    """
    xs = []
    for item in lines:
        try:
            text, bbox = item[0], item[1]
        except (TypeError, IndexError):
            continue
        if any(h in (text or "") for h in RIGHT_PANEL_HEADS):
            try:
                xs.append(float(bbox[0]))
            except (TypeError, IndexError, ValueError):
                continue
    if not xs:
        return None
    return min(xs) - 8.0


# ------------------------------------------------------------------ 文本匹配兜底

def _norm(text: str) -> str:
    return re.sub(r"[\s\u3000]+", "", (text or "")).lower()


def _grams(text: str, n: int = 2) -> set[str]:
    t = _norm(text)
    if len(t) < n:
        return {t} if t else set()
    return {t[i:i + n] for i in range(len(t) - n + 1)}


def similarity(a: str, b: str) -> float:
    """中文 2-gram Dice 相似度。"""
    ga, gb = _grams(a), _grams(b)
    if not ga or not gb:
        return 0.0
    inter = len(ga & gb)
    return 2.0 * inter / (len(ga) + len(gb))


def match_contract(screen_text: str, corpus: dict[int, str], min_score: float = 0.45):
    """把屏幕上的原文和后台每份合同的条款文本比一遍，返回 (合同号, 分数)。

    corpus: {contract_id: 该合同所有条款文本拼起来}。分不过阈值就返回 (None, 0.0)。
    """
    if not screen_text or not corpus:
        return None, 0.0
    # 只拿屏幕上较长的那部分正文参与比较，避免地址栏/按钮文字稀释相似度
    sample = "\n".join(ln for ln in screen_text.splitlines() if len(_norm(ln)) >= 8)
    if len(_norm(sample)) < 40:
        return None, 0.0
    best_id, best_score = None, 0.0
    for cid, text in corpus.items():
        score = similarity(sample, text)
        if score > best_score:
            best_id, best_score = cid, score
    if best_score < min_score:
        return None, best_score
    return best_id, best_score
