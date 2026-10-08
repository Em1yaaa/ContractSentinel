"""阅读区（ROI）与变化检测：决定"什么时候分析、分析哪块屏幕"。

实测约束（docs/07 §2）：
  * GDI 采 4K 全窗口 46–110 ms，采 1280×900 阅读区仅 12.8 ms；
  * OCR 1280×900 约 1.39 s，而整屏截图要 14 s。
  → 因此必须"只采阅读区"，并且**只在画面变化后停止滚动时**才分析（而不是固定帧率）。

ROI 策略：光标附近 ∪ 视口中心（docs/02 §4.2），再按最大尺寸裁剪到窗口客户区内。
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from . import capture
from .winapi import WindowInfo

DEFAULT_MAX_SIZE = (1300, 900)
DEFAULT_MIN_SIZE = (420, 300)


@dataclass(slots=True)
class ReadingRoi:
    rect: tuple[int, int, int, int]          # 屏幕物理像素 (x, y, w, h)
    reason: str                              # cursor | center | cursor+center
    cursor_inside: bool

    def to_dict(self) -> dict:
        return {"rect": list(self.rect), "reason": self.reason, "cursor_inside": self.cursor_inside}


def compute_reading_roi(
    window: WindowInfo,
    cursor: tuple[int, int],
    max_size: tuple[int, int] = DEFAULT_MAX_SIZE,
    min_size: tuple[int, int] = DEFAULT_MIN_SIZE,
    toolbar_band: int = 0,
) -> ReadingRoi:
    """算出"正在阅读"的区域。

    以光标为锚点居中取窗（用户在读哪一段，鼠标通常就在附近）；
    光标不在客户区内时退回视口中心。
    `toolbar_band` 用于排除文档应用顶部的工具栏/功能区带（见 config.MonitorSettings）。
    """
    cx, cy = window.client_origin
    cw, ch = window.client_size
    if cw <= 0 or ch <= 0:
        return ReadingRoi((cx, cy, max(1, cw), max(1, ch)), "empty", False)

    body_top = cy + max(0, min(toolbar_band, max(0, ch - min_size[1])))
    body_h = ch - (body_top - cy)
    if body_h < min_size[1]:
        body_top, body_h = cy, ch

    mx = min(max_size[0], cw)
    my = min(max_size[1], body_h)
    wx, wy = cursor
    inside = (cx <= wx < cx + cw) and (body_top <= wy < body_top + body_h)

    if inside:
        target_x, target_y = wx, wy
        reason = "cursor"
    else:
        target_x, target_y = cx + cw // 2, body_top + body_h // 2
        reason = "center"

    x = target_x - mx // 2
    y = target_y - my // 2
    x = max(cx, min(x, cx + cw - mx))
    y = max(body_top, min(y, body_top + body_h - my))

    if mx < min_size[0] and cw >= min_size[0]:
        mx = min(cw, min_size[0])
    if my < min_size[1] and body_h >= min_size[1]:
        my = min(body_h, min_size[1])
    return ReadingRoi((x, y, mx, my), reason, inside)


def window_roi(window: WindowInfo, clamp: tuple[int, int, int, int] | None = None) -> ReadingRoi:
    """整窗 ROI：给"ContractMind 合同页"这类需要**看全一页**的场景用。

    为什么不用 `compute_reading_roi`：它是"以光标为中心取一块"，在合同页上只能截到原文栏的
    一条窄边，证据原文读不全 → 3 条结论一条都定位不到（实测 `命中 0`）。
    这里直接取窗口矩形（含地址栏，便于顺带读出 URL），必要时裁进屏幕。
    """
    x, y, w, h = window.bounds
    if w <= 0 or h <= 0:
        x, y = window.client_origin
        w, h = window.client_size
    l, t, r, b = x, y, x + max(1, w), y + max(1, h)
    if clamp is not None:
        cl, ct, cr, cb = clamp
        l, t, r, b = max(l, cl), max(t, ct), min(r, cr), min(b, cb)
    return ReadingRoi((int(l), int(t), int(max(1, r - l)), int(max(1, b - t))), "window", True)


def image_roi(window: WindowInfo, clamp: tuple[int, int, int, int] | None = None) -> ReadingRoi:
    """图片查看器取完整客户区，保留页首标题/主体，排除顶部与底部工具栏。"""
    x, y = window.client_origin
    w, h = window.client_size
    band = min(80, max(0, h // 16))
    l, t, r, b = x, y + band, x + w, y + h - band
    if clamp is not None:
        cl, ct, cr, cb = clamp
        l, t, r, b = max(l, cl), max(t, ct), min(r, cr), min(b, cb)
    return ReadingRoi((int(l), int(t), int(max(1, r - l)), int(max(1, b - t))), "image-page", True)


def toolbar_band_px(window: WindowInfo, ratio: float, max_px: int, min_px: int) -> int:
    """按客户区高度算出"顶部工具栏带"的像素高度（文档类应用用于排除功能区）。"""
    h = window.client_size[1]
    if h <= 0 or ratio <= 0:
        return 0
    band = int(min(max_px, max(min_px, h * ratio)))
    return band if h - band >= 200 else 0


@dataclass(slots=True)
class ChangeState:
    signature: bytes
    distance: float
    window_changed: bool
    changed: bool
    stable_ms: float
    should_analyze: bool
    reason: str
    mask: bytes = b""
    distance_analyzed: float = 0.0     # 与"上次分析过的画面"的差异（缩放/换页会很大）


class ChangeTracker:
    """基于"降采样指纹 + 停顿时长"的分析节流器。

    关键点：**不按固定帧率分析**——只有画面变了、并且停下来了，才值得付出 1.4 s 的 OCR 成本。
    """

    def __init__(
        self,
        change_threshold: float = 0.02,
        stable_ms: float = 600.0,
        min_interval_ms: float = 1200.0,
        grid: tuple[int, int] = (32, 18),
        same_threshold: float | None = None,
    ):
        self.change_threshold = change_threshold
        self.stable_ms = stable_ms
        self.min_interval_ms = min_interval_ms
        self.grid = grid
        # "和上次分析时一样"的容差：可以按场景调（文档模式希望更宽容，避免自己的框线
        # 带来的一点点差异就触发整页重扫）
        self.same_threshold = (same_threshold if same_threshold is not None
                               else max(0.003, change_threshold * 0.2))
        self._last_signature: bytes | None = None
        self._last_hwnd: int = 0
        self._last_change_ts: float = time.monotonic()
        self._last_analyzed_signature: bytes | None = None
        self._last_analyze_ts: float = 0.0
        self._last_mask: bytes = b""
        self._last_analyzed_mask: bytes = b""

    # ---------------------------------------------------------------- 自身标注屏蔽
    def cell_mask(self, rects, frame: capture.Frame) -> bytes:
        """把"被我们自己标注盖住"的指纹格子标记出来（1 = 屏蔽）。

        为什么需要：允许被截图时，我们画的框/红字也在画面里。若把这些格子算进
        变化检测，就会陷入"画了标注 → 画面变了 → 重新分析 → 标注更多 → 画面又变"
        的自激循环——屏幕上看起来就是**标注自己在乱跳**。
        """
        cols, rows = self.grid
        mask = bytearray(cols * rows)
        if not rects:
            return bytes(mask)
        fx0, fy0 = frame.rect[0], frame.rect[1]
        fx1, fy1 = fx0 + frame.width, fy0 + frame.height
        sx = frame.width / cols
        sy = frame.height / rows
        for rect in rects:
            rx0, ry0, rx1, ry1 = rect
            if rx1 <= fx0 or rx0 >= fx1 or ry1 <= fy0 or ry0 >= fy1:
                continue
            gx0 = max(0, min(cols - 1, int((rx0 - fx0) / sx)))
            gx1 = max(0, min(cols - 1, int((rx1 - fx0) / sx)))
            gy0 = max(0, min(rows - 1, int((ry0 - fy0) / sy)))
            gy1 = max(0, min(rows - 1, int((ry1 - fy0) / sy)))
            for gy in range(gy0, gy1 + 1):
                base = gy * cols
                for gx in range(gx0, gx1 + 1):
                    mask[base + gx] = 1
        return bytes(mask)

    @staticmethod
    def _distance(a: bytes, b: bytes, ma: bytes, mb: bytes) -> float:
        """只在"两轮都没被自己标注盖住"的格子上比差异。"""
        if not a or not b or len(a) != len(b):
            return 1.0
        total = 0
        n = 0
        for i, (x, y) in enumerate(zip(a, b)):
            if (ma and ma[i]) or (mb and mb[i]):
                continue
            total += abs(x - y)
            n += 1
        return (total / (n * 255.0)) if n else 0.0

    def update(self, frame: capture.Frame, hwnd: int, exclude_rects=None) -> ChangeState:
        signature = capture.region_signature(frame.data, frame.width, frame.height, *self.grid)
        mask = self.cell_mask(exclude_rects, frame)
        now = time.monotonic()
        window_changed = hwnd != self._last_hwnd

        if (self._last_signature is None or window_changed
                or frame.width != getattr(self, "_last_w", frame.width)):
            distance = 1.0
        else:
            distance = self._distance(self._last_signature, signature, self._last_mask, mask)

        changed = bool(window_changed or distance >= self.change_threshold)
        if changed:
            self._last_change_ts = now
        stable = (now - self._last_change_ts) * 1000.0

        # "和上次分析时一样"必须是**容差比较**：光标闪烁/抗锯齿/自身重绘都会让
        # 指纹抖 0.0003 这种量级，用严格相等会导致永远在重新分析（＝标注一直重画）。
        same_threshold = self.same_threshold
        dist_analyzed = self._distance(self._last_analyzed_signature or b"", signature,
                                       self._last_analyzed_mask, mask)
        same_as_analyzed = bool(self._last_analyzed_signature) and dist_analyzed < same_threshold
        interval_ok = (now - self._last_analyze_ts) * 1000.0 >= self.min_interval_ms
        # 判据：画面停下来（≥ stable_ms）**并且**与"上次分析过的画面"确有差异。
        # 不能用"相邻帧变了"当条件——那样"变了之后停下来"就永远等不到分析时机。
        should = stable >= self.stable_ms and not same_as_analyzed and interval_ok

        if same_as_analyzed:
            reason = "内容与上次分析结果一致"
        elif stable < self.stable_ms:
            reason = f"画面仍在变化（稳定 {stable:.0f}ms < {self.stable_ms:.0f}ms）"
        elif not interval_ok:
            reason = "距上次分析过近"
        elif should:
            reason = "画面已稳定，可分析"
        else:
            reason = "无需分析"

        self._last_signature = signature
        self._last_mask = mask
        self._last_hwnd = hwnd
        self._last_w = frame.width
        return ChangeState(signature, distance, window_changed, changed, stable, should, reason, mask,
                           dist_analyzed)

    def mark_analyzed(self, state: ChangeState) -> None:
        self._last_analyzed_signature = state.signature
        self._last_analyzed_mask = state.mask
        self._last_analyze_ts = time.monotonic()
