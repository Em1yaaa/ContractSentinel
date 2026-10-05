"""像素级核对：覆盖层画出来的框，是否落在它"应该"在的位置上。

做法：在期望矩形的**四条边**附近扫描等级色像素，找出真正画出边框的位置，
再与期望位置比较。这样能直接量出绘制偏移（例如坐标系差 1.5 倍、或跟随漂移）。

用法：
  .venv\\Scripts\\python.exe scripts\\qa_box_alignment.py --image storage/qa/x.png --hits storage/qa/last_hits.json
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

LEVEL_COLORS = {
    "HIGH": (0xB4, 0x23, 0x32),
    "MEDIUM": (0xF2, 0xB0, 0x1E),
    "LOW": (0x8A, 0x97, 0xA8),     # 低风险用它的深色内衬，白线在浅底上测不出
}


def color_mask(seg: np.ndarray, level: str) -> np.ndarray:
    """按色相判断边框像素（抗锯齿后颜色会变淡，用纯色比对会漏检）。"""
    r, g, b = seg[:, 0].astype(int), seg[:, 1].astype(int), seg[:, 2].astype(int)
    if level == "HIGH":
        return (r > 120) & (r - g > 40) & (r - b > 30)
    if level == "MEDIUM":
        return (r > 170) & (g > 110) & (b < 120) & (r - b > 80)
    if level == "LOW":
        # 低风险是白线 + 深色内衬：用"比周围更暗的灰"来近似
        return (r < 215) & (abs(r - g) < 12) & (abs(g - b) < 12)
    return np.zeros(len(seg), dtype=bool)


def scan_line(arr: np.ndarray, level: str, axis: str, center: int, lo: int, hi: int,
              search: int) -> tuple[int | None, float]:
    """沿一条边扫描，返回 (匹配最好的一行/列, 匹配比例)。"""
    best_pos, best_frac = None, 0.0
    for pos in range(center - search, center + search + 1):
        if axis == "row":
            if not (0 <= pos < arr.shape[0]):
                continue
            seg = arr[pos, lo:hi]
        else:
            if not (0 <= pos < arr.shape[1]):
                continue
            seg = arr[lo:hi, pos]
        if seg.size == 0:
            continue
        frac = float(color_mask(seg, level).mean())
        if frac > best_frac:
            best_pos, best_frac = pos, frac
    return best_pos, best_frac


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", required=True)
    parser.add_argument("--hits", default="storage/qa/last_hits.json")
    parser.add_argument("--search", type=int, default=120, help="在期望边附近搜索多少像素")
    parser.add_argument("--tol", type=int, default=45)
    args = parser.parse_args()

    from PIL import Image

    img_path = Path(args.image)
    if not img_path.is_absolute():
        img_path = ROOT / img_path
    hits_path = Path(args.hits)
    if not hits_path.is_absolute():
        hits_path = ROOT / hits_path
    if not img_path.exists() or not hits_path.exists():
        print(f"[fatal] 缺少输入：{img_path} / {hits_path}")
        return 2

    arr = np.array(Image.open(img_path).convert("RGB"))
    data = json.loads(hits_path.read_text(encoding="utf-8"))
    hits = data.get("hits", [])
    print(f"截图 {arr.shape[1]}x{arr.shape[0]} | 命中 {len(hits)} 条 | 搜索半径 {args.search}px\n")

    worst = 0
    checked = 0
    for hit in hits:
        rect = hit["rect"]
        level = hit.get("level", "MEDIUM")
        x0, y0, x1, y1 = rect

        top, top_frac = scan_line(arr, level, "row", y0, x0 + 4, x1 - 4, args.search)
        bottom, bot_frac = scan_line(arr, level, "row", y1, x0 + 4, x1 - 4, args.search)
        left, left_frac = scan_line(arr, level, "col", x0, y0 + 2, y1 - 2, args.search)
        right, right_frac = scan_line(arr, level, "col", x1, y0 + 2, y1 - 2, args.search)
        threshold = 0.5 if level != "LOW" else 0.35

        found = [f for f, v in ((top, top_frac), (bottom, bot_frac), (left, left_frac), (right, right_frac)) if v >= threshold]
        if len(found) < 2:
            print(f"  {level:<6} {hit.get('risk_name','')[:14]:<14} 未在该区域找到边框"
                  f"（最高匹配率 {max(top_frac, bot_frac, left_frac, right_frac):.2f}）")
            worst = max(worst, 999)
            continue

        dy = ((top - y0) if top is not None and top_frac >= threshold else 0,
              (bottom - y1) if bottom is not None and bot_frac >= threshold else 0)
        dx = ((left - x0) if left is not None and left_frac >= threshold else 0,
              (right - x1) if right is not None and right_frac >= threshold else 0)
        dev = max(abs(v) for v in (*dx, *dy))
        worst = max(worst, dev)
        checked += 1
        print(
            f"  {level:<6} {hit.get('risk_name','')[:14]:<14} 期望 ({x0},{y0},{x1},{y1}) | "
            f"实测边 top={top}({top_frac:.2f}) bottom={bottom}({bot_frac:.2f}) "
            f"left={left}({left_frac:.2f}) right={right}({right_frac:.2f}) | 偏差 {dev}px"
        )

    print(f"\n核对 {checked}/{len(hits)} 条，最大边缘偏差 {worst}px"
          + ("（>10px 说明画的位置不对）" if worst > 10 else "（在容差内 ✅）"))
    return 0 if worst <= 10 else 1


if __name__ == "__main__":
    raise SystemExit(main())
