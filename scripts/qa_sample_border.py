"""采样截图里框边的真实像素颜色（用于核对"到底画没画、画在哪、什么颜色"）。

用法：.venv\\Scripts\\python.exe scripts\\qa_sample_border.py [--images storage/qa] [--index 0]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--images", default="storage/qa")
    parser.add_argument("--hits", default="storage/qa/last_hits.json")
    parser.add_argument("--range", type=int, default=80, help="在期望边上下搜索多少像素")
    args = parser.parse_args()

    from PIL import Image

    qa_dir = ROOT / args.images
    pngs = sorted(qa_dir.glob("fullscreen-*.png"))
    if not pngs:
        print("[fatal] 没有找到截图")
        return 2
    png = pngs[-1]
    arr = np.array(Image.open(png).convert("RGB"))
    hits = json.loads((ROOT / args.hits).read_text(encoding="utf-8")).get("hits", [])
    print(f"图：{png.name}  {arr.shape[1]}x{arr.shape[0]} | 命中 {len(hits)} 条\n")

    for hit in hits:
        x0, y0, x1, y1 = hit["rect"]
        seg_lo, seg_hi = x0 + 5, x1 - 5
        best = None
        for y in range(max(0, y0 - args.range), min(arr.shape[0], y0 + args.range)):
            seg = arr[y, seg_lo:seg_hi].astype(int)
            r, g, b = seg[:, 0], seg[:, 1], seg[:, 2]
            colored = ((r > 120) & (r - g > 40) & (r - b > 30)).mean()      # 偏红
            amber = ((r > 170) & (g > 110) & (b < 120) & (r - b > 80)).mean()  # 琥珀
            frac = max(colored, amber)
            if best is None or frac > best[1]:
                best = (y, frac, seg.mean(axis=0))
        y, frac, mean = best or (None, 0.0, np.zeros(3))
        print(
            f"  {hit['level']:<6} {hit.get('risk_name','')[:14]:<14} 期望上边 y0={y0} | "
            f"最像框线的一行 y={y}（偏差 {(y - y0) if y is not None else 'NA'}）占比 {frac:.2f} "
            f"该行均色 RGB=({mean[0]:.0f},{mean[1]:.0f},{mean[2]:.0f})"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
