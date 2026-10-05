"""OCR 性能基准：定位"每帧 5 秒"的瓶颈，并给出可行的加速组合。

结论会直接决定 M1 的实时策略（ROI 大小、是否降采样、是否禁用人脸角度分类器、
是否改用 GPU 版 onnxruntime）。

用法：.venv\\Scripts\\python.exe scripts\\bench_ocr.py [--width 1400 --height 900]
"""

from __future__ import annotations

import argparse
import inspect
import json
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


def cpu_info() -> dict:
    import os
    import platform

    return {
        "processor": platform.processor(),
        "machine": platform.machine(),
        "logical_cores": os.cpu_count(),
    }


def providers() -> list[str]:
    try:
        import onnxruntime as ort

        return list(ort.get_available_providers())
    except Exception as exc:
        return [f"error: {exc}"]


def resize_frame(frame, scale: float):
    """按比例缩放帧（保持 BGRA 口径），返回新的 Frame。"""
    from PIL import Image

    img = Image.frombytes("RGB", (frame.width, frame.height), frame.data, "raw", "BGRX")
    nw, nh = max(64, int(frame.width * scale)), max(64, int(frame.height * scale))
    img = img.resize((nw, nh), Image.LANCZOS)
    rgb = img.tobytes()
    # 重新转回 BGRA 缓冲
    bgra = bytearray(nw * nh * 4)
    bgra[0::4] = rgb[2::3]
    bgra[1::4] = rgb[1::3]
    bgra[2::4] = rgb[0::3]
    bgra[3::4] = b"\xff" * (nw * nh)
    return capture.Frame(bytes(bgra), nw, nh, frame.rect, 0.0)


def timed(engine, img, rounds: int = 2) -> list[float]:
    times: list[float] = []
    for _ in range(rounds):
        start = time.perf_counter()
        engine(img)
        times.append((time.perf_counter() - start) * 1000.0)
    return times


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--width", type=int, default=1400)
    parser.add_argument("--height", type=int, default=900)
    parser.add_argument("--rounds", type=int, default=2)
    args = parser.parse_args()

    config.ensure_dirs()
    info = cpu_info()
    provs = providers()
    print(f"CPU: {info['processor']} | 逻辑核 {info['logical_cores']}")
    print(f"onnxruntime providers: {provs}")

    fg = winapi.foreground_info()
    if fg is None:
        print("[fatal] 无前台窗口")
        return 2
    cx, cy, cw, ch = fg.client_rect
    rw, rh = min(args.width, cw), min(args.height, ch)
    x, y = cx + (cw - rw) // 2, cy + (ch - rh) // 2
    print(f"前台：{fg.process} | ROI {rw}x{rh} @ ({x},{y})")

    base = capture.capture_rect(x, y, rw, rh)

    try:
        from rapidocr_onnxruntime import RapidOCR
    except Exception as exc:
        print(f"[fatal] RapidOCR 不可用: {exc}")
        return 2

    print("\nRapidOCR.__init__ 参数：", str(inspect.signature(RapidOCR.__init__))[:300])

    results: list[dict] = []

    # 1) 默认引擎 × 不同分辨率
    t0 = time.perf_counter()
    engine = RapidOCR()
    load_ms = (time.perf_counter() - t0) * 1000.0
    print(f"\n模型加载 {load_ms:.0f}ms")
    results.append({"variant": "default", "scale": 1.0, "load_ms": round(load_ms, 1), "times": [], "note": "首次加载"})

    from sentinel.vision.ocr import _frame_to_ndarray  # 复用同样的转换口径

    for scale in (1.0, 0.75, 0.5, 0.35):
        frame = base if scale == 1.0 else resize_frame(base, scale)
        img = _frame_to_ndarray(frame)
        ts = timed(engine, img, args.rounds)
        print(f"  default  scale={scale:<5} {frame.width}x{frame.height:<5} → {statistics.median(ts):8.1f} ms")
        results.append(
            {
                "variant": "default",
                "scale": scale,
                "size": [frame.width, frame.height],
                "times": [round(t, 1) for t in ts],
                "median_ms": round(statistics.median(ts), 1),
            }
        )

    # 2) 关闭方向分类器 / 限制检测边长
    tight: dict = {}
    for variant, kwargs in (
        ("no-cls", {"use_cls": False}),
        ("no-cls+limit960", {"use_cls": False, "det_limit_side_len": 960}),
        ("limit960", {"det_limit_side_len": 960}),
    ):
        try:
            eng = RapidOCR(**kwargs)
        except Exception as exc:
            print(f"  {variant:<16} 构造失败：{type(exc).__name__}: {str(exc)[:80]}")
            continue
        ts = timed(eng, _frame_to_ndarray(base), args.rounds)
        tight[variant] = round(statistics.median(ts), 1)
        print(f"  {variant:<16} 1400x900 → {statistics.median(ts):8.1f} ms")
        results.append(
            {
                "variant": variant,
                "kwargs": kwargs,
                "size": [base.width, base.height],
                "times": [round(t, 1) for t in ts],
                "median_ms": round(statistics.median(ts), 1),
            }
        )

    out = config.STORAGE_DIR / "ocr_bench.json"
    out.write_text(
        json.dumps({"cpu": info, "providers": provs, "roi": [rw, rh], "results": results}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\n结果：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
