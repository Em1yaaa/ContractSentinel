"""融合与评分：把"规则命中"与"模型结论"合成最终结论（对齐 ContractMind 的 merger/scoring）。

合并口径（只读调研：`risk_engine/merger.py`）：
  * 判重：`risk_type` 必须相同；且"同位置"——同一片段，或证据相似度 ≥ 0.68；
  * 合并：来源含 RULE+LLM → `HYBRID`；**等级取高**；理由/建议以 LLM 侧为准；
    置信度 = `min(0.98, max(双方) + 0.03)`（双来源加成，不衰减）；
  * 有具体失衡类型时丢弃聚合类（整体失衡），避免重复计数。

评分口径（只读调研：`risk_engine/scoring.py`，v2）：
  权重 高15/中8/低3；缺失条款 7/4/2；单条款封顶 20；总分 `min(95, round(raw))`。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict
from difflib import SequenceMatcher

from .taxonomy import (
    CLAUSE_CAP,
    LEVEL_ORDER,
    MISSING_WEIGHTS,
    SCORE_WEIGHTS,
    TOTAL_CAP,
    canonical_risk_type,
    higher_level,
    is_aggregate,
    risk_name_of,
)

EVIDENCE_SIMILARITY_THRESHOLD = 0.68
HYBRID_BONUS = 0.03
CONFIDENCE_CAP = 0.98
FORMULA_VERSION = "v2-canonical-dedup"


@dataclass
class Finding:
    """统一的风险结论（规则或模型来源）。"""

    risk_type: str
    risk_level: str
    evidence: str
    risk_name: str = ""
    reason: str = ""
    potential_impact: str = ""
    suggestion: str = ""
    suggested_clause: str = ""
    confidence: float = 0.0
    source: str = "RULE"                 # RULE | LLM | HYBRID
    clause_number: str = ""
    page_number: int = 0
    segment_index: int = -1
    screen_rect: tuple[int, int, int, int] | None = None
    matched_rule: str = ""
    marks: list[dict] = field(default_factory=list)   # 关键词红字标注位置

    def __post_init__(self) -> None:
        self.risk_type = canonical_risk_type(self.risk_type, self.risk_name)
        if self.risk_type and not self.risk_name:
            self.risk_name = risk_name_of(self.risk_type)

    @property
    def level_order(self) -> int:
        return LEVEL_ORDER.get(self.risk_level, 9)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["screen_rect"] = list(self.screen_rect) if self.screen_rect else None
        return d


def _similarity(a: str, b: str) -> float:
    a_norm = "".join(a.split())
    b_norm = "".join(b.split())
    if not a_norm or not b_norm:
        return 0.0
    if a_norm in b_norm or b_norm in a_norm:
        return 1.0
    return SequenceMatcher(None, a_norm, b_norm).ratio()


def _same_location(a: Finding, b: Finding) -> bool:
    if a.segment_index >= 0 and a.segment_index == b.segment_index:
        return True
    if a.clause_number and a.clause_number == b.clause_number:
        return True
    return _similarity(a.evidence, b.evidence) >= EVIDENCE_SIMILARITY_THRESHOLD


def merge_findings(findings: list[Finding]) -> list[Finding]:
    """就地合并重复结论，返回合并后的列表（顺序按 等级 → 位置）。"""
    merged: list[Finding] = []
    for item in findings:
        if not item.risk_type:
            continue
        target = next(
            (m for m in merged if m.risk_type == item.risk_type and _same_location(m, item)), None
        )
        if target is None:
            merged.append(item)
            continue

        sources = {target.source, item.source}
        target.risk_level = higher_level(target.risk_level, item.risk_level)
        target.confidence = min(
            CONFIDENCE_CAP, max(target.confidence, item.confidence) + (HYBRID_BONUS if "RULE" in sources and "LLM" in sources else 0.0)
        )
        target.source = "HYBRID" if len(sources) > 1 else target.source
        # 证据取更长（信息更全）的一条
        if len(item.evidence) > len(target.evidence):
            target.evidence = item.evidence
        # 模型侧的语义字段优先
        for attr in ("reason", "potential_impact", "suggestion", "suggested_clause", "risk_name"):
            value = getattr(item, attr)
            if value:
                setattr(target, attr, value)
        if not target.screen_rect and item.screen_rect:
            target.screen_rect = item.screen_rect
        if not target.clause_number and item.clause_number:
            target.clause_number = item.clause_number
        if not target.matched_rule and item.matched_rule:
            target.matched_rule = item.matched_rule
        # 关键词标注位置取并集（按矩形去重）
        existing = {tuple(m.get("rect") or ()) for m in target.marks}
        for mark in item.marks:
            key = tuple(mark.get("rect") or ())
            if key and key not in existing:
                target.marks.append(mark)
                existing.add(key)

    # 有具体类型时丢弃聚合类
    specific = [f for f in merged if not is_aggregate(f.risk_type)]
    if specific:
        merged = specific

    merged.sort(key=lambda f: (f.level_order, f.segment_index if f.segment_index >= 0 else 10**6))
    return merged


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def _clause_key(clause_number: str, page_number: int, index: int) -> str:
    """条款桶的键：与 ContractMind 一致——条款号（去空白），没有就用「未编号条款-{页}-{序}」。

    对方按"每个未编号条款各自成桶"处理，所以不能拿证据原文去当键（两条不同条款只要开头
    40 字一样就会被并成一个桶，封顶就算错了）。
    """
    core = _norm_ws(clause_number)
    return core or f"未编号条款-{page_number or 0}-{index}"


def score_findings(findings: list[Finding], missing: list[dict] | None = None, visuals: list[dict] | None = None) -> dict:
    """按 ContractMind `risk_engine/scoring.py::RiskScoreService.calculate` 的口径算总分与分档。

    函数体逐条对齐对方实现（差分验证见 `scripts/qa_scoring_parity.py`，它会直接 import
    对方的 `RiskScoreService` 跑同一批用例比对）。四条容易写错的细节：

      1. **聚合类的处理是"有条件剔除"**：只有当存在**非聚合**风险时，才把聚合类（权利义务失衡等）
         剔掉；如果一份合同里**全是**聚合类，它们是要计分的。无条件 `continue` 会让这类合同算成 0 分。
      2. **去重键是 (canonical 类型, 去空白的条款号或证据)**，保留置信度最高者；
         用原始 risk_type 或截断的证据当键都会漏去重。
      3. **单条款封顶 20**：先按条款累加，再对每个条款取 min(20)。
      4. **缺失条款按去空白后的名称去重**；视觉项 `MISSING=5 / UNCERTAIN=2`。
    """
    missing = missing or []
    visuals = visuals or []

    # 1) 去重：(canonical 类型, 去空白后的条款号或证据)，保留置信度最高者
    best: dict[tuple[str, str], Finding] = {}
    for f in findings:
        canonical = canonical_risk_type(f.risk_type, f.risk_name) or f.risk_type
        bucket = _norm_ws(f.clause_number) or _norm_ws(f.evidence)
        key = (canonical, bucket)
        current = best.get(key)
        if current is None or f.confidence > current.confidence:
            best[key] = f
    unique = list(best.values())

    # 2) 聚合类：仅当存在非聚合风险时才剔除
    if any(not is_aggregate(f.risk_type) for f in unique):
        unique = [f for f in unique if not is_aggregate(f.risk_type)]

    # 3) 逐条款累加 + 单条款封顶
    risk_points: list[dict] = []
    clause_totals: dict[str, int] = {}
    counts = {"HIGH": 0, "MEDIUM": 0, "LOW": 0}
    for index, f in enumerate(unique):
        points = SCORE_WEIGHTS.get(f.risk_level, 0)
        counts[f.risk_level] = counts.get(f.risk_level, 0) + 1
        key = _clause_key(f.clause_number, f.page_number, index)
        clause_totals[key] = clause_totals.get(key, 0) + points
        risk_points.append({
            "name": f.risk_name,
            "risk_type": canonical_risk_type(f.risk_type, f.risk_name) or f.risk_type,
            "level": f.risk_level,
            "confidence": f.confidence,
            "points": points,
            "clause_number": f.clause_number,
        })
    clause_caps = [{"clause_number": key, "before": points, "after": CLAUSE_CAP}
                   for key, points in clause_totals.items() if points > CLAUSE_CAP]
    after_caps = sum(min(points, CLAUSE_CAP) for points in clause_totals.values())

    # 4) 缺失条款（按去空白名称去重）
    missing_points: list[dict] = []
    seen_missing: set[str] = set()
    for m in missing:
        name = str(m.get("name") or "").strip()
        key = _norm_ws(name)
        if not key or key in seen_missing:
            continue
        seen_missing.add(key)
        level = str(m.get("risk_level") or "MEDIUM").upper()
        missing_points.append({
            "name": name,
            "level": level,
            "points": MISSING_WEIGHTS.get(level, MISSING_WEIGHTS["MEDIUM"]),
        })

    # 5) 视觉项：缺失 5 / 不确定 2（其它状态不计）
    visual_points = [
        {"name": str(v.get("name") or ""), "points": 5 if str(v.get("status") or "").upper() == "MISSING" else 2}
        for v in visuals if str(v.get("status") or "").upper() in {"MISSING", "UNCERTAIN"}
    ]

    base_score = sum(item["points"] for item in risk_points)
    raw_total = after_caps + sum(i["points"] for i in missing_points + visual_points)
    final = min(TOTAL_CAP, round(raw_total))
    return {
        "score": final,
        "grade": _grade(final),
        "score_breakdown": {
            "risks": risk_points,
            "missing_clauses": missing_points,
            "visual": visual_points,
            "base_score": base_score,
            "high_count": counts.get("HIGH", 0),
            "medium_count": counts.get("MEDIUM", 0),
            "low_count": counts.get("LOW", 0),
            "clause_cap": CLAUSE_CAP,
            "clause_caps_applied": clause_caps,
            "risk_score_after_clause_caps": after_caps,
            "raw_total": raw_total,
            "final_score": final,
            "cap": TOTAL_CAP,
            "formula_version": FORMULA_VERSION,
        },
    }


def _grade(score: int) -> str:
    if score <= 20:
        return "低"
    if score <= 40:
        return "较低"
    if score <= 60:
        return "中等"
    if score <= 80:
        return "较高"
    return "高"
