"""OCR 线程数实验：本机只有 6 个逻辑核且系统负载高，onnxruntime 默认开满线程会互相抢。

目标：找出"单帧耗时 / 稳定性"最好的 intra_op_num_threads 配置。
用法：.venv\\Scripts\\python.exe scripts\\bench_threads.py [--width 1300 --height 900]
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


def cpu_load_sample(seconds: float = 1.0) -> float:
    """用进程 CPU 时间差粗略估计整机负载（避免依赖 WMI）。"""
    try:
        import ctypes

        idle = ctypes.c_ulonglong()
        kernel = ctypes.c_ulonglong()
        user = ctypes.c_ulonglong()
        ctypes.windll.kernel32.GetSystemTimes(
            ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
        )
        total0 = kernel.value + user.value
        idle0 = idle.value
        time.sleep(seconds)
        ctypes.windll.kernel32.GetSystemTimes(
            ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
        )
        total1 = kernel.value + user.value
        idle1 = idle.value
        busy = (total1 - total0) - (idle1 - idle0)
        return round(100.0 * busy / max(1, total1 - total0), 1)
    except Exception:
        return -1.0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--width", type=int, default=1300)
    parser.add_argument("--height", type=int, default=900)
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()

    config.ensure_dirs()
    print(f"整机 CPU 负载（采样 1s）：{cpu_load_sample()}%")

    fg = winapi.foreground_info()
    if fg is None:
        print("[fatal] 无前台窗口")
        return 2
    cx, cy, cw, ch = fg.client_rect
    rw, rh = min(args.width, cw), min(args.height, ch)
    x, y = cx + (cw - rw) // 2, cy + (rh and (ch - rh) // 2)
    frame = capture.capture_rect(x, y, rw, rh)
    img = _frame_to_ndarray(frame)
    print(f"前台 {fg.process} | ROI {rw}x{rh} | 采集 {frame.elapsed_ms:.1f}ms")

    from rapidocr_onnxruntime import RapidOCR

    variants = [
        ("default(全核)", {}),
        ("intra=2", {"intra_op_num_threads": 2}),
        ("intra=3", {"intra_op_num_threads": 3}),
        ("intra=2,inter=1", {"intra_op_num_threads": 2, "inter_op_num_threads": 1}),
        ("intra=1", {"intra_op_num_threads": 1}),
    ]

    results = []
    for label, kwargs in variants:
        try:
            engine = RapidOCR(**kwargs)
            engine(img)                                  # 预热
            times = []
            lines = 0
            for _ in range(args.rounds):
                start = time.perf_counter()
                out, _ = engine(img)
                times.append((time.perf_counter() - start) * 1000.0)
                lines = len(out or [])
            med = statistics.median(times)
            spread = max(times) - min(times)
            results.append((label, med, spread, lines))
            print(f"{label:<16} 中位 {med:7.1f}ms  波动 {spread:6.1f}ms  行 {lines}  各轮 {[round(t) for t in times]}")
        except Exception as exc:
            print(f"{label:<16} 失败：{type(exc).__name__}: {str(exc)[:120]}")

    if results:
        best = min(results, key=lambda r: r[1])
        print(f"\n最快：{best[0]}（{best[1]:.0f}ms）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
