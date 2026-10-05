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
) -> list[HitRegion]:
    """在 OCR 行里反查 evidence，返回**一条**最合适的区域（覆盖整条条款）。

    做法（这一版是"文档清单投影"的核心，所以按条款的物理形态来做）：
      1. 先找**锚行**：其文本被证据包含、且最长的那一行（一条条款里最长的那行最可靠）；
      2. 再沿**视觉相邻**（按 y 排序、间隙不超过一个行高）向上/向下扩，
         只吸收"文本确实属于该证据"的行，累计文本不超过证据长度；
      3. 把这几行并起来作为框。

    为什么不能简单"取所有相交候选的并集"：OCR 行的**索引顺序不等于视觉顺序**，
    按索引相邻会把条款上下好几行（甚至别的条款）并进同一个框（实测 5–8 行、180–276px 高）。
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

    # 锚行：**优先"证据开头所在的这一行"**（条款的第一行），它最稳；
    # 找不到再退回"被证据包含且最长的行"。
    # 为什么优先开头：证据是按 60 字截断的，可能正好断在行中间，
    # 于是最长子串会落在第二行上，框就整体偏了。
    anchor_k, anchor_len = None, 0
    head = target[:12]
    if len(head) >= 6:
        for k in order:
            if head in texts[k]:
                anchor_k = k
                break
    if anchor_k is None:
        for k in order:
            t = texts[k]
            if len(t) >= 6 and t in target and len(t) > anchor_len:
                anchor_k, anchor_len = k, len(t)
    if anchor_k is None:
        # 证据本身就在某一行里（短证据 / 单行条款）
        for k in order:
            if target in texts[k]:
                return [HitRegion(rect=frame_to_screen(boxes[k], frame), source="ocr-line",
                                  score=1.0, text=lines[k].text)]
        # 再退一步：多行滑窗相似度
        for span in range(2, max_lines + 1):
            for start in range(0, len(order) - span + 1):
                window = [order[start + i] for i in range(span)]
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

    picked = [anchor_k]
    acc = texts[anchor_k]
    pos = order.index(anchor_k)
    for step in (1, -1):
        j = pos + step
        while 0 <= j < len(order):
            k = order[j]
            t = texts[k]
            gap = (boxes[k][1] - boxes[order[j - 1]][3]) if step > 0 else (boxes[order[j + 1]][1] - boxes[k][3])
            if (len(t) >= 2 and t in target and len(acc) + len(t) <= len(target) + 12
                    and gap <= 1.6 * line_height(k)):
                picked.append(k)
                acc += t
                j += step
                continue
            if step > 0:
                break                     # 向下遇到不属于该条款的行就停
            j += step                     # 向上继续找（中间可能夹着换行符产生的空行）
            if abs(j - pos) > max_lines + 2:
                break
    picked.sort(key=lambda k: boxes[k][1])
    x0 = min(boxes[k][0] for k in picked)
    y0 = min(boxes[k][1] for k in picked)
    x1 = max(boxes[k][2] for k in picked)
    y1 = max(boxes[k][3] for k in picked)
    return [HitRegion(rect=frame_to_screen((x0, y0, x1, y1), frame), source="ocr-evidence",
                      score=1.0, text=" ".join(lines[k].text for k in picked))]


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
