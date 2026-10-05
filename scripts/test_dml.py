"""对比 CPU 与 DirectML(GPU) 两种推理后端的 OCR 耗时。

背景：本机 CPU 路径实测 3.7–8.3 秒/帧，无法支撑实时监控；
本机有 NVIDIA RTX 5060，RapidOCR 配置里支持 use_dml 开关。

用法：.venv\\Scripts\\python.exe scripts\\test_dml.py [--width 1400 --height 900]
"""

from __future__ import annotations

import argparse
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from sentinel import capture, config, winapi  # noqa: E402
from sentinel.vision.ocr import _frame_to_ndarray  # noqa: E402


def measure(engine, img, rounds: int = 3) -> tuple[list[float], int]:
    engine(img)                                     # 预热
    times: list[float] = []
    result = None
    for _ in range(rounds):
        start = time.perf_counter()
        result, _ = engine(img)
        times.append((time.perf_counter() - start) * 1000.0)
    return times, len(result or [])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--width", type=int, default=1400)
    parser.add_argument("--height", type=int, default=900)
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()

    config.ensure_dirs()
    try:
        import onnxruntime as ort

        print("onnxruntime:", ort.__version__, "| providers:", ort.get_available_providers())
    except Exception as exc:
        print("onnxruntime 导入失败:", exc)
        return 2

    fg = winapi.foreground_info()
    if fg is None:
        print("[fatal] 无前台窗口")
        return 2
    cx, cy, cw, ch = fg.client_rect
    rw, rh = min(args.width, cw), min(args.height, ch)
    x, y = cx + (cw - rw) // 2, cy + (ch - rh) // 2
    frame = capture.capture_rect(x, y, rw, rh)
    img = _frame_to_ndarray(frame)
    print(f"前台 {fg.process} | ROI {rw}x{rh} | 采集 {frame.elapsed_ms:.1f}ms")

    from rapidocr_onnxruntime import RapidOCR

    summary: dict = {}
    for label, kwargs in (("CPU", {}), ("DirectML", {"use_dml": True})):
        try:
            engine = RapidOCR(**kwargs)
            times, lines = measure(engine, img, args.rounds)
            summary[label] = times
            print(f"{label:<9} 各轮 {[round(t,1) for t in times]}  中位 {statistics.median(times):.1f}ms  行 {lines}")
        except Exception as exc:
            print(f"{label:<9} 失败：{type(exc).__name__}: {str(exc)[:200]}")

    if "CPU" in summary and "DirectML" in summary:
        speedup = statistics.median(summary["CPU"]) / max(1.0, statistics.median(summary["DirectML"]))
        print(f"\n加速比：{speedup:.1f}×")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
