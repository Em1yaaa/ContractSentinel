"""分析管线：规则快路径 + VLM 慢路径 + 融合 → 可直接上屏的 Hit 列表。

这是 M2 的收口模块，把此前各自独立的部件串成一条真实可用的链路：
    OCR 行框  →  规则命中（RULE）
    候选裁图 + OCR 带行号文本  →  VLM 结构化风险（LLM）
    →  按 canonical 类型与位置融合（HYBRID / 等级取高 / 置信度 +0.03）
    →  证据反查 OCR 行框（或 VLM 的 bbox_2d）得到屏幕物理像素
    →  Hit（供覆盖层绘制）

VLM 未配置或失败时，管线**自动退化为纯规则路径**，并把失败原因回传（不允许静默降级）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from . import capture, fuse
from .analyze import analyze
from .overlay import Hit
from .rules import RuleSet
from .vision import locate
from .vision.ocr import OcrResult
from .vision.vlm import VlmClient


@dataclass
class PipelineResult:
    hits: list[Hit]
    rule_hits: int
    llm_risks: int
    merged: int
    vlm_used: bool
    vlm_error: str | None
    score: dict
    summary: str
    elapsed_ms: float
    findings: list[fuse.Finding] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "rule_hits": self.rule_hits,
            "llm_risks": self.llm_risks,
            "merged": self.merged,
            "vlm_used": self.vlm_used,
            "vlm_error": self.vlm_error,
            "score": self.score,
            "summary": self.summary,
            "elapsed_ms": round(self.elapsed_ms, 1),
        }


def _rule_finding(hit: Hit, ocr: OcrResult, frame: capture.Frame) -> fuse.Finding:
    return fuse.Finding(
        risk_type=hit.risk_type,
        risk_level=hit.level,
        evidence=hit.evidence,
        risk_name=hit.risk_name,
        reason=hit.reason,
        suggestion=hit.suggestion,
        suggested_clause=hit.suggested_clause,
        confidence=hit.confidence,
        source="RULE",
        marks=list(getattr(hit, "marks", []) or []),
        screen_rect=hit.rect,
    )


def _text_seen_in(evidence: str, line_text: str) -> bool:
    """证据文字能不能在候选行里**真的看到**（至少连续 4 字命中，或该行 ≥40% 的字出现在证据里）。

    为什么必须查：模型（尤其是能力弱的）会给出"屏幕根本不存在的证据文字"。以前只要 bbox 与
    某行相交就把框吸附过去，于是同一行上会冒出两条名字完全不同的框（实测 400% 缩放下
    "单方解除权"和"保密"两条框位置一模一样）。宁可**这一条不画框**（结论仍保留），
    也不要画在错误的位置上。
    """
    ev = "".join((evidence or "").split())
    line = "".join((line_text or "").split())
    if not ev or not line:
        return False
    for n in (6, 5, 4):
        for i in range(0, max(0, len(ev) - n + 1)):
            if ev[i:i + n] in line:
                return True
    chars = set(line)
    if not chars:
        return False
    return sum(1 for ch in chars if ch in ev) / len(chars) >= 0.4


def _snap_bbox_to_text(bbox_2d, evidence: str, ocr: OcrResult, frame: capture.Frame):
    """把模型给的归一化 bbox **吸附到真实存在的文字行**上。

    为什么必须做：模型（尤其是能力弱的视觉模型）经常给一个很大的框，甚至给到根本不存在的
    位置。直接照画就会出现"横跨大半张纸的巨框"——用户看到的就是"框跑到别的地方去了"。
    这里只接受"与某行 OCR 文字确实相交、**而且那行里真能看到证据文字**"的候选，
    并在多行之间挑最合适的**一行**：证据文字匹配优先，其次与候选框的重叠面积最大。
    一行都对不上就返回 None（不画框）。
    """
    cand = locate.map_normalized_bbox(bbox_2d, frame)
    cx0, cy0, cx1, cy1 = cand
    if cx1 <= cx0 or cy1 <= cy0:
        return None
    ev = "".join((evidence or "").split())
    best = None
    best_score = -1.0
    for line in ocr.lines:
        if not (line.text or "").strip():
            continue
        box = locate.frame_to_screen(line.bbox, frame)
        x0, y0, x1, y1 = box
        ox = max(0, min(cx1, x1) - max(cx0, x0))
        oy = max(0, min(cy1, y1) - max(cy0, y0))
        if ox <= 0 or oy <= 0:
            continue
        if ev and not _text_seen_in(ev, line.text):
            continue                       # 这行里根本没有证据文字 → 不能拿它当位置
        area = max(1.0, (x1 - x0) * (y1 - y0))
        overlap = (ox * oy) / area         # 候选框覆盖了这行的多少
        text = "".join(line.text.split())
        sim = 1.0 if (ev and len(ev) >= 4 and ev[:12] in text) else 0.0
        score = sim * 2.0 + overlap
        if score > best_score:
            best_score = score
            best = box
    return best


def _vlm_finding(item, ocr: OcrResult, frame: capture.Frame) -> fuse.Finding:
    """把 VLM 的一条风险转成 Finding，并尽力定位到屏幕矩形。

    定位优先级：① 证据文字能在 OCR 行里找到 → 用那一行；② 归一化 bbox 与真实文字行相交
    → 吸附到那一行；③ 都对不上 → **不画框**（结论仍然保留，只是不画在屏幕上）。
    """
    rect = None
    regions = locate.find_evidence_regions(item.evidence, ocr, frame) if item.evidence else []
    if regions:
        rect = regions[0].rect
    elif item.bbox_2d:
        rect = _snap_bbox_to_text(item.bbox_2d, item.evidence, ocr, frame)
    return fuse.Finding(
        risk_type=item.risk_type,
        risk_level=item.risk_level,
        evidence=item.evidence,
        risk_name=item.risk_name,
        reason=item.reason,
        potential_impact=item.potential_impact,
        suggestion=item.suggestion,
        suggested_clause=item.suggested_clause,
        confidence=max(0.5, item.confidence),
        source="LLM",
        screen_rect=rect,
        marks=_evidence_marks(item, ocr, frame),
    )


def _evidence_marks(item, ocr: OcrResult, frame: capture.Frame) -> list[dict]:
    """模型结论也给出"红字标边"位置：把 evidence 落到 OCR 行上并按字符比例取像素区间。"""
    evidence = (item.evidence or "").strip()
    if not evidence:
        return []
    marks: list[dict] = []
    for line in ocr.lines:
        text = line.text or ""
        if not text:
            continue
        # 用 evidence 的头 10 个字在行里找锚点
        probe = evidence[:10]
        start = text.find(probe)
        if start < 0:
            continue
        x0, y0, x1, y1 = line.bbox
        width = max(1.0, x1 - x0)
        length = max(1, len(text))
        end = min(len(text), start + max(len(probe), min(len(evidence), len(text) - start)))
        mx0 = x0 + width * start / length
        mx1 = x0 + width * end / length
        marks.append(
            {
                "rect": locate.frame_to_screen((mx0, y0, mx1, y1), frame),
                "text": text[start:end],
                "font_px": int(max(10, min(30, round((y1 - y0) / 1.15)))),
            }
        )
        break
    return marks


def _to_hit(finding: fuse.Finding, index: int, ocr: OcrResult, frame: capture.Frame) -> Hit:
    rect = finding.screen_rect or (0, 0, 0, 0)
    marks = list(finding.marks) if getattr(finding, "marks", None) else _evidence_marks(finding, ocr, frame)
    return Hit(
        hit_id=f"{finding.risk_type}:{finding.clause_number or finding.evidence[:12] or index}",
        rect=tuple(rect),
        level=finding.risk_level,
        risk_type=finding.risk_type,
        risk_name=finding.risk_name,
        evidence=finding.evidence,
        reason=finding.reason,
        suggestion=finding.suggestion or finding.suggested_clause,
        suggested_clause=finding.suggested_clause,
        confidence=finding.confidence,
        source=finding.source,
        marks=marks,
    )


def run_pipeline(
    frame: capture.Frame,
    ocr: OcrResult,
    rule_set: RuleSet,
    vlm_client: VlmClient | None = None,
    process_name: str = "",
    window_title: str = "",
    app: str = "",
    min_confidence: float = 0.4,
    max_hits: int = 16,
    context_text: str = "",
) -> PipelineResult:
    start = time.perf_counter()

    outcome = analyze(frame, ocr, rule_set, process_name=process_name,
                      min_confidence=min_confidence, max_hits=max_hits * 2)
    findings = [_rule_finding(h, ocr, frame) for h in outcome.hits]

    vlm_used = False
    vlm_error: str | None = None
    llm_risks = 0
    if vlm_client is not None and getattr(vlm_client, "ready", False):
        numbered = ocr.numbered_text()
        if context_text:
            numbered = f"{numbered}\n\n--- 文档上下文（来自全文定位）---\n{context_text[:1200]}"
        result = vlm_client.analyze_frame(
            frame, ocr_numbered_text=numbered, window_title=window_title, app=app
        )
        if result.ok:
            vlm_used = True
            for item in result.risks:
                # 证据必须能在屏幕上找到对应文本，否则只保留在侧栏、不画框
                findings.append(_vlm_finding(item, ocr, frame))
                llm_risks += 1
        else:
            vlm_error = result.error or "未知错误"

    merged = fuse.merge_findings(findings)
    hits = [_to_hit(f, i, ocr, frame) for i, f in enumerate(merged) if f.screen_rect][:max_hits]
    score = fuse.score_findings(merged)

    if vlm_error:
        summary = f"规则 {len(outcome.hits)} 条；模型调用失败（{vlm_error[:40]}），已退化为规则结果"
    elif vlm_used:
        summary = f"规则 {len(outcome.hits)} 条 + 模型 {llm_risks} 条 → 融合 {len(merged)} 条"
    else:
        summary = f"规则 {len(outcome.hits)} 条（未启用模型）"

    return PipelineResult(
        hits=hits,
        rule_hits=len(outcome.hits),
        llm_risks=llm_risks,
        merged=len(merged),
        vlm_used=vlm_used,
        vlm_error=vlm_error,
        score=score,
        summary=summary,
        elapsed_ms=(time.perf_counter() - start) * 1000.0,
        findings=merged,
    )
