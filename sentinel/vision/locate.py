"""把模型结论映射回屏幕物理像素矩形（docs/02 §5.1 锚点投影的视觉路径实现）。

两条来源：
  A. VLM 的 `evidence` 逐字原文 → 在 OCR 行里模糊反查 → 行框并集（**优先，精度高**）
  B. VLM 的 `bbox_2d`（归一化 0–1000）→ 直接映射（图片/扫描件/OCR 失效时的兜底）

坐标系：输入是"帧内像素"，输出是"屏幕物理像素"（frame.rect 给出该帧在屏幕上的位置）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher

from ..capture import Frame
from .ocr import OcrResult, TextLine


@dataclass(slots=True)
class HitRegion:
    """一个可绘制到屏幕上的命中区域。"""

    rect: tuple[int, int, int, int]        # 屏幕物理像素 (x0, y0, x1, y1)
    source: str                            # ocr-evidence | vlm-bbox | ocr-line
    score: float = 1.0
    text: str = ""

    def to_dict(self) -> dict:
        return {"rect": list(self.rect), "source": self.source, "score": round(self.score, 3), "text": self.text[:80]}


_PUNCT = re.compile(r"[\s，。、；：！？“”‘’（）()《》【】\[\]…·,.;:!?\"'<>|/\\—_\-]+")


def _norm(text: str) -> str:
    return _PUNCT.sub("", (text or "")).lower()


def frame_to_screen(rect: tuple[float, float, float, float], frame: Frame) -> tuple[int, int, int, int]:
    """帧内像素矩形 → 屏幕物理像素矩形。"""
    ox, oy = frame.rect[0], frame.rect[1]
    x0, y0, x1, y1 = rect
    return (int(round(ox + x0)), int(round(oy + y0)), int(round(ox + x1)), int(round(oy + y1)))


def map_normalized_bbox(bbox_2d: list[float], frame: Frame) -> tuple[int, int, int, int]:
    """归一化 0–1000 坐标 → 屏幕物理像素矩形。"""
    x1, y1, x2, y2 = [max(0.0, min(1000.0, float(v))) for v in bbox_2d]
    w, h = frame.width, frame.height
    return frame_to_screen((x1 / 1000.0 * w, y1 / 1000.0 * h, x2 / 1000.0 * w, y2 / 1000.0 * h), frame)


def find_evidence_regions(
    evidence: str,
    ocr: OcrResult,
    frame: Frame,
    max_lines: int = 4,
    threshold: float = 0.72,
    min_coverage: float = 0.5,
) -> list[HitRegion]:
    """在 OCR 行里反查 evidence，返回**一条**最合适的区域（覆盖整条条款）。

    做法（这一版是"文档清单投影"的核心，所以按条款的物理形态来做）：
      1. 先找**锚行**：优先"证据开头所在的这一行"；找不到再取被证据包含且最长的行；
      2. 再沿**同栏相邻**（按 y 排序、x 与锚行重叠、间隙不超过一个行高）向上/向下扩，
         只吸收"文本确实属于该证据"的行；
      3. 把这几行并起来作为框。

    两个实测踩过的坑：
      * 不能按"全局视觉下一行"扩：屏幕常常是多栏的（左边合同原文、右边审核结果），
        全局下一行可能是**另一栏**的文字，一遇到不匹配就提前 break，后半句永远并不进来
        （实测"付款周期过长"的证据换行后只框住了第一行）。
      * 不能"取所有相交候选的并集"：OCR 行索引不等于视觉顺序，会把上下几条条款并进来。
    另外加了覆盖率门槛：并出来的文字不足证据的一半，就**不画**（宁缺勿错）。
    """
    target = _norm(evidence)
    if not target or not ocr.lines:
        return []

    lines = ocr.lines
    order = sorted(range(len(lines)), key=lambda k: (lines[k].bbox[1], lines[k].bbox[0]))
    texts = [_norm(ln.text) for ln in lines]
    boxes = [tuple(ln.bbox) for ln in lines]

    def line_height(k: int) -> float:
        return max(1.0, boxes[k][3] - boxes[k][1])

    def same_column(a: int, b: int, slack: float = 48.0) -> bool:
        """两行是不是同一栏：x 区间要有重叠，或左边界挨得很近。"""
        ax0, _, ax1, _ = boxes[a]
        bx0, _, bx1, _ = boxes[b]
        overlap = min(ax1, bx1) - max(ax0, bx0)
        if overlap > 0 and overlap >= 0.5 * min(ax1 - ax0, bx1 - bx0):
            return True
        return abs(ax0 - bx0) <= slack

    # 证据本身就在某一行里（短证据 / 单行条款）
    for k in order:
        if target and target in texts[k]:
            return [HitRegion(rect=frame_to_screen(boxes[k], frame), source="ocr-line",
                              score=1.0, text=lines[k].text)]

    def grow(anchor: int) -> tuple[list[int], float]:
        """从锚行沿**同栏**上下扩，返回 (行集合, 覆盖率)。"""
        picked = [anchor]
        acc = texts[anchor]
        pos = order.index(anchor)
        for step in (1, -1):
            j = pos + step
            misses = 0
            while 0 <= j < len(order):
                k = order[j]
                if not same_column(anchor, k):
                    j += step                       # 另一栏：跳过，不当作"终止"
                    misses += 1
                    if misses > 12:
                        break
                    continue
                t = texts[k]
                gap = (boxes[k][1] - boxes[order[j - 1]][3]) if step > 0 else (boxes[order[j + 1]][1] - boxes[k][3])
                if (len(t) >= 2 and t in target and len(acc) + len(t) <= len(target) + 12
                        and gap <= 1.6 * line_height(k)):
                    picked.append(k)
                    acc += t
                    j += step
                    misses = 0
                    continue
                if step > 0:
                    break                           # 同栏里遇到不属于该条款的行就停
                j += step
                if abs(j - pos) > max_lines + 2:
                    break
        coverage = len(acc) / max(1, len(target))
        return picked, coverage

    # 候选锚行：优先"证据开头所在行"，再补上"被证据包含且较长的行"；按覆盖率挑最好的
    candidates: list[int] = []
    # 2026-11-20：缩放重排时每行更短，证据开头 12 字可能被拆到两行 → 锚行永远找不到。
    # 逐级缩短头部再试，找到就用（短头仍足够唯一）；再配合下方 grow 的相邻行吸收。
    for _hl in (12, 10, 8, 6, 5):
        if len(target) < _hl:
            continue
        _h = target[:_hl]
        _hit_lines = [k for k in order if _h in texts[k]]
        if _hit_lines:
            candidates += _hit_lines
            break
    candidates += [k for k in order if len(texts[k]) >= 6 and texts[k] in target]
    seen: set[int] = set()
    best: tuple[list[int], float] | None = None
    for k in candidates:
        if k in seen:
            continue
        seen.add(k)
        picked, coverage = grow(k)
        if best is None or coverage > best[1]:
            best = (picked, coverage)
        if coverage >= 0.98:                        # 已经全覆盖，不用再试
            break
    if best is not None and best[1] >= min_coverage:
        picked, coverage = best
        picked.sort(key=lambda k: boxes[k][1])
        x0 = min(boxes[k][0] for k in picked)
        y0 = min(boxes[k][1] for k in picked)
        x1 = max(boxes[k][2] for k in picked)
        y1 = max(boxes[k][3] for k in picked)
        return [HitRegion(rect=frame_to_screen((x0, y0, x1, y1), frame), source="ocr-evidence",
                          score=round(min(1.0, coverage), 3),
                          text=" ".join(lines[k].text for k in picked))]

    # 再退一步：同栏多行滑窗相似度
    for span in range(2, max_lines + 1):
        for start in range(0, len(order) - span + 1):
            window = [order[start + i] for i in range(span)]
            if not all(same_column(window[0], k) for k in window[1:]):
                continue
            window.sort(key=lambda k: boxes[k][1])
            joined = _norm("".join(texts[k] for k in window))
            if len(joined) < 6:
                continue
            ratio = SequenceMatcher(None, target, joined).ratio()
            if ratio >= threshold:
                x0 = min(boxes[k][0] for k in window)
                y0 = min(boxes[k][1] for k in window)
                x1 = max(boxes[k][2] for k in window)
                y1 = max(boxes[k][3] for k in window)
                return [HitRegion(rect=frame_to_screen((x0, y0, x1, y1), frame),
                                  source="ocr-evidence", score=ratio,
                                  text=" ".join(lines[k].text for k in window))]
    return []


def _merge_overlapping(hits: list[HitRegion], iou_ratio: float = 0.35) -> list[HitRegion]:
    """把高度重叠的候选合并，避免一屏画出一堆重复框。"""
    out: list[HitRegion] = []
    for hit in hits:
        merged = False
        for existing in out:
            if _area_overlap_ratio(existing.rect, hit.rect) > iou_ratio:
                existing.rect = _union(existing.rect, hit.rect)
                existing.score = max(existing.score, hit.score)
                merged = True
                break
        if not merged:
            out.append(hit)
    return out


def _area_overlap_ratio(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    if inter <= 0:
        return 0.0
    area_a = max(1, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / min(area_a, area_b)


def _union(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


def line_rects_touching(
    lines: list[TextLine], region: tuple[int, int, int, int], frame: Frame
) -> list[tuple[int, int, int, int]]:
    """给定屏幕矩形，找出与之相交的 OCR 行（用于"多行命中 → 多个框"或逐行重绘）。"""
    ox, oy = frame.rect[0], frame.rect[1]
    local = (region[0] - ox, region[1] - oy, region[2] - ox, region[3] - oy)
    out = []
    for line in lines:
        x0, y0, x1, y1 = line.bbox
        if x1 < local[0] or x0 > local[2] or y1 < local[1] or y0 > local[3]:
            continue
        out.append(frame_to_screen(line.bbox, frame))
    return out
