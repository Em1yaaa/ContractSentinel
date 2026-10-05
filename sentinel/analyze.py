"""分析层（M1）：规则快路径 + 条款级合并。

链路：截图 → P1 OCR（行框）→ 规则匹配 → **多行合并成一个条款框** → Hit（屏幕物理像素）

规则来源由 `sentinel.rules` 决定（ContractMind 快照 → 内置兜底）。
合并的意义：一条风险条款常常跨 2–4 行，若逐行画框屏幕会"贴满膏药"；
合并后一个条款只出一个框、一张卡，证据也是完整条款原文。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from . import capture
from .overlay import Hit
from .rules import RULE_CONFIDENCE, RuleSet
from .taxonomy import LEVEL_ORDER, canonical_risk_type, risk_name_of, systemic_assessment
from .vision import locate
from .vision.ocr import OcrResult

MAX_EVIDENCE_CHARS = 200
MERGE_LINE_GAP = 1          # 行号间隔 ≤1 视为同一段
MAX_MERGED_LINES = 5        # 一个框最多合并 5 行（再多说明规则太宽，不该合并）


@dataclass(slots=True)
class MatchedLine:
    rule_code: str
    rule_name: str
    category: str
    risk_type: str
    risk_name: str
    level: str
    line_index: int
    text: str
    matched: str
    confidence: float
    suggestion: str

    def to_dict(self) -> dict:
        return {
            "rule_code": self.rule_code,
            "risk_type": self.risk_type,
            "risk_name": self.risk_name,
            "level": self.level,
            "line_index": self.line_index,
            "matched": self.matched,
            "text": self.text[:100],
        }


@dataclass(slots=True)
class AnalyzeOutcome:
    hits: list[Hit]
    matched_lines: list[MatchedLine]
    lines_scanned: int
    rules_tested: int
    rule_source: str
    rule_version: str
    elapsed_ms: float
    frame_rect: tuple[int, int, int, int]
    systemic_note: str = ""
    merged_groups: int = 0
    group_sizes: list[int] = field(default_factory=list)
    overlaps_merged: int = 0
    artifact_lines: int = 0

    def summary(self) -> dict:
        return {
            "hits": len(self.hits),
            "matched_lines": len(self.matched_lines),
            "merged_groups": self.merged_groups,
            "lines_scanned": self.lines_scanned,
            "rules_tested": self.rules_tested,
            "rule_source": self.rule_source,
            "rule_version": self.rule_version,
            "elapsed_ms": round(self.elapsed_ms, 1),
            "systemic_note": self.systemic_note,
            "artifact_lines": self.artifact_lines,
        }


def plausible_lines(ocr: OcrResult) -> set[int]:
    """挑出"几何上说得通"的 OCR 行，返回可用的 line_index 集合。

    动机（用户截图实测）：允许被截图时，我们自己的标注会被 OCR 读成一条**很宽很矮的伪行**
    （例：22 个字却横跨 988px，而正文每字约 17px）。这种伪行一旦和相邻正文行合并成一组，
    画出来的框就会横跨大半张纸——用户看到的就是"窗口一动，标注就跑到别处去了"。

    判据用"每个字占多少像素"和"行高"两个稳健统计量：正文行是稳定的，
    伪行要么超宽、要么超高。文本很短（<4 字）的行不做判断，免得误杀标题。
    """
    lines = [ln for ln in ocr.lines if ln.text and ln.text.strip()]
    if len(lines) < 5:
        return {ln.line_index for ln in ocr.lines}

    char_w = sorted(
        (ln.bbox[2] - ln.bbox[0]) / max(1, len("".join(ln.text.split()))) for ln in lines
    )
    heights = sorted(ln.bbox[3] - ln.bbox[1] for ln in lines)
    med_cw = char_w[len(char_w) // 2]
    med_h = heights[len(heights) // 2]
    max_cw = max(med_cw * 1.9, med_cw + 12)
    max_h = max(med_h * 2.2, med_h + 10)

    keep: set[int] = set()
    for ln in ocr.lines:
        text = "".join((ln.text or "").split())
        w = ln.bbox[2] - ln.bbox[0]
        h = ln.bbox[3] - ln.bbox[1]
        if len(text) >= 4:
            cw = w / len(text)
            if cw > max_cw or h > max_h:
                continue
        keep.add(ln.line_index)
    return keep


def analyze(
    frame: capture.Frame,
    ocr: OcrResult,
    rule_set: RuleSet,
    process_name: str = "",
    max_hits: int = 6,
    min_confidence: float = 0.4,
    merge_lines: bool = True,
) -> AnalyzeOutcome:
    start = time.perf_counter()
    rules = [r for r in rule_set.rules if r.enabled]
    matched: list[MatchedLine] = []
    keep_lines = plausible_lines(ocr)
    artifact_lines = sum(1 for ln in ocr.lines if ln.line_index not in keep_lines)

    for line in ocr.lines:
        if line.line_index not in keep_lines:
            continue
        if line.confidence < min_confidence:
            continue
        for rule in rules:
            if rule.applicable_processes and process_name.lower() not in {
                p.lower() for p in rule.applicable_processes
            }:
                continue
            ok, token = rule.match(line.text)
            if not ok:
                continue
            risk_type = rule.risk_type or canonical_risk_type(rule.name, rule.name)
            matched.append(
                MatchedLine(
                    rule_code=rule.code,
                    rule_name=rule.name or risk_name_of(risk_type),
                    category=rule.category,
                    risk_type=risk_type,
                    risk_name=rule.risk_name or risk_name_of(risk_type),
                    level=rule.default_level,
                    line_index=line.line_index,
                    text=line.text.strip(),
                    matched=token,
                    confidence=max(RULE_CONFIDENCE, line.confidence),
                    suggestion=rule.suggestion_template,
                )
            )

    groups = _merge_groups(matched) if merge_lines else [[m] for m in matched]
    hits = [_to_hit(group, ocr, frame) for group in groups]
    hits, overlaps = _resolve_overlaps(hits)
    hits.sort(key=lambda h: (LEVEL_ORDER.get(h.level, 9), h.rect[1], h.rect[0]))
    hits = hits[:max_hits]

    note = systemic_assessment([h.risk_type for h in hits])
    return AnalyzeOutcome(
        hits=hits,
        matched_lines=matched,
        lines_scanned=len(ocr.lines),
        rules_tested=len(rules),
        rule_source=rule_set.source,
        rule_version=rule_set.version,
        elapsed_ms=(time.perf_counter() - start) * 1000.0,
        frame_rect=frame.rect,
        systemic_note=note,
        merged_groups=len(groups),
        group_sizes=[len(g) for g in groups],
        overlaps_merged=overlaps,
        artifact_lines=artifact_lines,
    )


def _resolve_overlaps(hits: list[Hit], overlap_ratio: float = 0.5) -> tuple[list[Hit], int]:
    """同一处文本被多条规则命中时，只保留一个框：等级取高，其余并入理由。

    没有这一步，屏幕上的同一句话会叠出 2–3 个框。本机实测：违约金那一行同时被
    「固定违约金比例过高」「无限责任」「缺少责任上限」命中，叠了三个框。
    """
    kept: list[Hit] = []
    merged = 0
    for hit in sorted(hits, key=lambda h: LEVEL_ORDER.get(h.level, 9)):
        target = next((k for k in kept if _rect_overlap_ratio(k.rect, hit.rect) >= overlap_ratio), None)
        if target is None:
            kept.append(hit)
            continue
        merged += 1
        if hit.risk_name and hit.risk_name not in target.reason:
            target.reason += f"；同一处还命中：{hit.risk_name}"
        if LEVEL_ORDER.get(hit.level, 9) < LEVEL_ORDER.get(target.level, 9):
            target.level = hit.level
            target.risk_type = hit.risk_type
            target.risk_name = hit.risk_name
    return kept, merged


def _rect_overlap_ratio(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    if inter <= 0:
        return 0.0
    area_a = max(1, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / min(area_a, area_b)


def _keyword_marks(group: list[MatchedLine], ocr: OcrResult, frame: capture.Frame) -> list[dict]:
    """算出"错误关键词"在原文中的像素位置（用于就地标红）。

    做法：在 OCR 行文本里找到关键词的字符区间，按字符比例线性映射到该行的像素框中。
    这样红字就出现在**原来的位置**、与原文字号接近，用户一眼能看到错在哪几个字上。
    """
    marks: list[dict] = []
    for item in group:
        line = next((ln for ln in ocr.lines if ln.line_index == item.line_index), None)
        if line is None or not line.text:
            continue
        x0, y0, x1, y1 = line.bbox
        width = max(1.0, x1 - x0)
        length = max(1, len(line.text))
        for token in _mark_tokens(item):
            start = line.text.find(token)
            if start < 0:
                continue
            end = start + len(token)
            mx0 = x0 + width * start / length
            mx1 = x0 + width * end / length
            marks.append(
                {
                    "rect": locate.frame_to_screen((mx0, y0, mx1, y1), frame),
                    "text": token,
                    "font_px": int(max(10, min(30, round((y1 - y0) / 1.15)))),
                }
            )
            break                                   # 每行只标第一个命中词，避免刷屏
    return marks


def _mark_tokens(item: MatchedLine) -> list[str]:
    """该命中里值得标红的词：优先规则命中的关键词，其次整段里最"刺眼"的短串。"""
    token = (item.matched or "").strip()
    tokens = []
    if token and len(token) <= 30:
        tokens.append(token)
    for kw in ("上不封顶", "随时解除", "单方解除", "无需承担", "任何损失", "全部赔偿责任",
               "永久保密", "无任何例外", "另行决定", "甲方满意", "甲方认可"):
        if kw not in tokens:
            tokens.append(kw)
    return tokens


def _merge_groups(matched: list[MatchedLine]) -> list[list[MatchedLine]]:
    """按同一条规则 + 行号相邻分组：一条跨行条款只出一个框。"""
    by_rule: dict[str, list[MatchedLine]] = {}
    for item in matched:
        by_rule.setdefault(item.rule_code, []).append(item)

    groups: list[list[MatchedLine]] = []
    for items in by_rule.values():
        items.sort(key=lambda m: m.line_index)
        current: list[MatchedLine] = []
        for item in items:
            if not current:
                current = [item]
                continue
            gap = item.line_index - current[-1].line_index
            same_semantics = item.risk_type == current[-1].risk_type
            if 0 < gap <= MERGE_LINE_GAP and same_semantics and len(current) < MAX_MERGED_LINES:
                current.append(item)
            else:
                groups.append(current)
                current = [item]
        if current:
            groups.append(current)
    return groups


def _to_hit(group: list[MatchedLine], ocr: OcrResult, frame: capture.Frame) -> Hit:
    head = group[0]
    line_boxes = []
    texts = []
    for item in group:
        line = next((ln for ln in ocr.lines if ln.line_index == item.line_index), None)
        if line is None:
            continue
        line_boxes.append(line.bbox)
        texts.append(line.text.strip())

    if line_boxes:
        x0 = min(b[0] for b in line_boxes)
        y0 = min(b[1] for b in line_boxes)
        x1 = max(b[2] for b in line_boxes)
        y1 = max(b[3] for b in line_boxes)
        rect = locate.frame_to_screen((x0, y0, x1, y1), frame)
    else:                                   # 极端兜底：没有行框就不画框
        rect = (frame.rect[0], frame.rect[1], frame.rect[0], frame.rect[1])

    evidence = " ".join(texts)[:MAX_EVIDENCE_CHARS]
    span = f"{group[0].line_index}" if len(group) == 1 else f"{group[0].line_index}-{group[-1].line_index}"
    confidence = max(item.confidence for item in group)
    category = f"（{head.category}）" if head.category else ""

    reason = (
        f"命中规则 {head.rule_code}{category}："
        f"「{head.matched}」出现在「{head.text[:60]}」"
        + (f"，并延续至后续 {len(group) - 1} 行" if len(group) > 1 else "")
    )
    return Hit(
        hit_id=f"{head.rule_code}:{span}",
        rect=rect,
        level=head.level,
        risk_type=head.risk_type,
        risk_name=head.risk_name,
        evidence=evidence,
        reason=reason,
        suggestion=head.suggestion,
        suggested_clause="",
        confidence=round(confidence, 3),
        source="RULE",
        marks=_keyword_marks(group, ocr, frame),
    )
