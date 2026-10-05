"""找出"标注自己在跳"的像素级原因：ROI 里到底是哪块在变。

用法：.venv\\Scripts\\python.exe scripts/probe_oscillation.py [--gap 0.6] [--n 4]
"""

from __future__ import annotations

import argparse
import json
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

from sentinel import capture, config, roi as roi_mod, winapi  # noqa: E402
from sentinel.dpi import DisplayManager  # noqa: E402


def save_png(frame: capture.Frame, path: Path) -> bool:
    try:
        from PySide6.QtGui import QImage

        img = QImage(frame.data, frame.width, frame.height, frame.width * 4, QImage.Format_ARGB32)
        return bool(img.save(str(path), "PNG"))
    except Exception as exc:
        print(f"  [warn] PNG 保存失败：{exc}")
        return False


def drawn_rects() -> list[list[int]]:
    """上一次分析时画的框（来自 QA 落盘），用于估算"我们自己遮住的区域"。"""
    try:
        data = json.loads((config.STORAGE_DIR / "qa" / "last_hits.json").read_text(encoding="utf-8"))
        return [h["rect"] for h in data.get("hits", []) if h.get("rect")]
    except Exception:
        return []


def changed_bbox(a: bytes, b: bytes, w: int, h: int, step: int = 2, tol: int = 24):
    stride = w * 4
    xs0, ys0, xs1, ys1, n = w, h, 0, 0, 0
    for yy in range(0, h, step):
        base = yy * stride
        for xx in range(0, w, step):
            i = base + xx * 4
            if abs(a[i] - b[i]) > tol or abs(a[i + 1] - b[i + 1]) > tol:
                n += 1
                xs0, ys0 = min(xs0, xx), min(ys0, yy)
                xs1, ys1 = max(xs1, xx), max(ys1, yy)
    return (xs0, ys0, xs1, ys1, n) if n else None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--title", default="示例合同")
    parser.add_argument("--gap", type=float, default=0.6)
    parser.add_argument("--n", type=int, default=4)
    parser.add_argument("--out", default="storage/qa/osc")
    args = parser.parse_args()

    DisplayManager(None)                       # 打开 Per-Monitor DPI 感知，坐标才和组件一致
    out = (ROOT / args.out) if not Path(args.out).is_absolute() else Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    target = next((w for w in winapi.enum_windows() if args.title in w.title), None)
    if target is None:
        print(f"[fail] 找不到标题含「{args.title}」的窗口")
        return 2
    print(f"目标 {target.process} | client_origin={target.client_origin} client_size={target.client_size}")

    placement = roi_mod.compute_reading_roi(
        target, (-100000, -100000), max_size=roi_mod.DEFAULT_MAX_SIZE,
        toolbar_band=roi_mod.toolbar_band_px(target, 0.12, 160, 60))
    x, y, w, h = placement.rect
    print(f"ROI {w}x{h} @({x},{y})  reason={placement.reason}")

    self_rects = drawn_rects()
    print(f"上一轮画出的标注框：{len(self_rects)} 个"
          + (f"，例如 {self_rects[:3]}" if self_rects else ""))

    prev_sig = prev_masked = prev_raw = None
    for i in range(args.n):
        raw = capture.capture_rect(x, y, w, h)
        masked = capture.mask_regions(raw, self_rects) if self_rects else raw
        sig = capture.region_signature(raw.data, raw.width, raw.height, 32, 18)
        msig = capture.region_signature(masked.data, masked.width, masked.height, 32, 18)
        save_png(raw, out / f"roi_{i}.png")
        if prev_sig is not None:
            print(f"  第{i}帧：原图指纹距 {capture.signature_distance(prev_sig, sig):.4f} | "
                  f"遮住自己标注后 {capture.signature_distance(prev_masked, msig):.4f}")
            bb = changed_bbox(prev_raw, raw.data, w, h)
            if bb:
                xs0, ys0, xs1, ys1, n = bb
                print(f"      变化像素 {n}(步长2) 屏幕 ({x + xs0},{y + ys0})-({x + xs1},{y + ys1})"
                      f"  尺寸 {xs1 - xs0}x{ys1 - ys0}")
            else:
                print("      像素级无变化")
        prev_sig, prev_masked, prev_raw = sig, msig, raw.data
        time.sleep(args.gap)
    print(f"\n已保存 ROI 截图到 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
