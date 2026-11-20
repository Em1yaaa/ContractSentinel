"""P1：屏幕 OCR（RapidOCR / ONNX Runtime，CPU）。

为什么以它为主：它同时给出**文本**与**精确行框**，且完全本地、零调用成本。
VLM 负责"看懂意思"，OCR 负责"框在哪"（docs/02 §4.3）。

坐标系约定：本模块输出的 bbox 是**截图内的像素坐标**；配合 capture.Frame.rect
（该截图在屏幕上的物理像素位置）即可换算为屏幕物理像素。
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Iterable

from ..capture import Frame


@dataclass(slots=True)
class TextLine:
    """一行识别结果。"""

    text: str
    confidence: float
    bbox: tuple[float, float, float, float]      # 截图内像素坐标 (x0, y0, x1, y1)
    line_index: int = 0

    @property
    def height(self) -> float:
        return self.bbox[3] - self.bbox[1]

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(slots=True)
class OcrResult:
    lines: list[TextLine]
    width: int
    height: int
    elapsed_ms: float
    provider: str = "rapidocr"
    warning: str | None = None

    @property
    def text(self) -> str:
        return "\n".join(line.text for line in self.lines)

    def numbered_text(self) -> str:
        """带行号的文本，供 VLM 引用行号（提升 evidence 定位稳定性）。"""
        return "\n".join(f"[{i}] {line.text}" for i, line in enumerate(self.lines))

    def to_dict(self, with_lines: bool = True) -> dict:
        out = {
            "width": self.width,
            "height": self.height,
            "elapsed_ms": round(self.elapsed_ms, 1),
            "provider": self.provider,
            "line_count": len(self.lines),
            "warning": self.warning,
        }
        if with_lines:
            out["lines"] = [line.to_dict() for line in self.lines]
        return out


_engine = None
_engine_error: str | None = None
_engine_lock = None
# 本机实测（6 逻辑核、整机负载 75%）：onnxruntime 默认开满线程会让 OCR 从
# ~1.14s 恶化到 ~3.40s（互相抢核）。因此默认只用 2 个 intra-op 线程。
DEFAULT_INTRA_THREADS = 2
_intra_threads = DEFAULT_INTRA_THREADS


def configure(intra_threads: int = DEFAULT_INTRA_THREADS) -> None:
    """设置推理线程数。必须在引擎首次创建前调用（引擎是单例）。"""
    global _intra_threads
    _intra_threads = max(1, int(intra_threads))


def current_threads() -> int:
    return _intra_threads


def _lock():
    global _engine_lock
    if _engine_lock is None:
        import threading

        _engine_lock = threading.Lock()
    return _engine_lock


def available() -> tuple[bool, str | None]:
    """引擎是否可用（未安装时返回原因，供设置面板显示"能力标签"）。"""
    global _engine, _engine_error
    if _engine is not None:
        return True, None
    if _engine_error:
        return False, _engine_error
    try:
        from rapidocr_onnxruntime import RapidOCR  # noqa: F401
    except Exception as exc:  # pragma: no cover - 取决于环境
        _engine_error = f"rapidocr_onnxruntime 未安装: {exc}"
        return False, _engine_error
    return True, None


def _get_engine():
    global _engine, _engine_error
    if _engine is not None:
        return _engine
    with _lock():                       # 预热线程与分析线程可能同时首次触发
        if _engine is not None:
            return _engine
        ok, err = available()
        if not ok:
            raise RuntimeError(err)
        from rapidocr_onnxruntime import RapidOCR

        _engine = RapidOCR(intra_op_num_threads=_intra_threads)
        return _engine


def reset_engine(reason: str = "") -> bool:
    """2026-11-12 晚：重建推理引擎（OCR 挂起自愈）。

    实测：RapidOCR/ONNX 的一次 run 偶发卡死（>15s 不返回），卡死的 run 会占住
    session 内部资源，之后**同一个 engine 实例**上的 run 全部跟着阻塞（exp72 实测
    连续两次挂起）。引擎是进程内单例，重建一个新实例（新 session、新线程池）即可
    绕开；卡死的老 worker 继续抱着旧实例，不影响新实例（各跑各的 session）。
    返回 True 表示确实重建了（原来有引擎）。
    """
    global _engine
    with _lock():
        had = _engine is not None
        _engine = None
        if reason:
            import sys
            print(f"[ocr-engine] 已重建（{reason}）", file=sys.stderr, flush=True)
        return had


def _frame_to_ndarray(frame: Frame):
    import numpy as np

    # Frame 是 BGRA，top-down；RapidOCR 需要 BGR 三通道的 ndarray
    arr = np.frombuffer(frame.data, dtype=np.uint8)
    arr = arr.reshape((frame.height, frame.width, 4))
    return np.ascontiguousarray(arr[:, :, :3])


def recognize(frame: Frame, min_confidence: float = 0.35) -> OcrResult:
    """识别一帧，返回带行框的文本行（按阅读顺序排列）。"""
    import time

    start = time.perf_counter()
    engine = _get_engine()
    img = _frame_to_ndarray(frame)
    raw, _elapse = engine(img)
    lines: list[TextLine] = []
    if raw:
        for item in raw:
            box, text, score = item[0], item[1], float(item[2])
            if score < min_confidence or not str(text).strip():
                continue
            xs = [float(p[0]) for p in box]
            ys = [float(p[1]) for p in box]
            lines.append(
                TextLine(
                    text=str(text).strip(),
                    confidence=score,
                    bbox=(min(xs), min(ys), max(xs), max(ys)),
                )
            )
    lines.sort(key=lambda ln: (round(ln.bbox[1] / max(1.0, ln.height) * 2) / 2, ln.bbox[0]))
    for i, ln in enumerate(lines):
        ln.line_index = i
    return OcrResult(
        lines=lines,
        width=frame.width,
        height=frame.height,
        elapsed_ms=(time.perf_counter() - start) * 1000.0,
    )


def filter_contract_keywords(lines: Iterable[TextLine], keywords: Iterable[str]) -> list[TextLine]:
    """廉价预筛：命中合同关键词的行（用于决定要不要请 VLM，见 docs/02 §4.3 成本控制）。"""
    kw = [k for k in keywords if k]
    return [ln for ln in lines if any(k in ln.text for k in kw)]
