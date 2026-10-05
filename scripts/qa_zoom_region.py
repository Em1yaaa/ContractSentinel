"""把截图里某个区域放大成 ASCII 图，看清"那到底是个框、一条线、还是一块色块"。

用法：
  .venv\\Scripts\\python.exe scripts\\qa_zoom_region.py --image storage/qa/user_shot_231939.png \
      --x0 17 --y0 512 --x1 1006 --y1 569 --cols 100 --rows 16
"""

from __future__ import annotations

import argparse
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


def load_bgra(path: Path) -> np.ndarray:
    from PySide6.QtGui import QImage

    img = QImage(str(path)).convertToFormat(QImage.Format_ARGB32)
    w, h = img.width(), img.height()
    arr = np.frombuffer(bytes(img.constBits()), dtype=np.uint8).reshape(h, img.bytesPerLine() // 4, 4)
    return arr[:, :w, :].copy()


def classify(r: int, g: int, b: int) -> str:
    mx, mn = max(r, g, b), min(r, g, b)
    if mx - mn <= 26:
        return "." if mx > 150 else "#"          # . 纸/浅灰   # 黑字
    if r > g + 25 and r > b + 25:
        return "R"                                # 红
    if r > b + 30 and g > b + 20:
        return "Y"                                # 黄/橙
    if b > r + 20:
        return "B"                                # 蓝
    if g > r + 15:
        return "G"                                # 绿
    return "+"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", required=True)
    parser.add_argument("--x0", type=int, required=True)
    parser.add_argument("--y0", type=int, required=True)
    parser.add_argument("--x1", type=int, required=True)
    parser.add_argument("--y1", type=int, required=True)
    parser.add_argument("--cols", type=int, default=100)
    parser.add_argument("--rows", type=int, default=16)
    args = parser.parse_args()

    path = Path(args.image)
    if not path.is_absolute():
        path = ROOT / path
    arr = load_bgra(path)
    sub = arr[args.y0:args.y1 + 1, args.x0:args.x1 + 1]
    h, w = sub.shape[:2]
    print(f"区域 ({args.x0},{args.y0})-({args.x1},{args.y1}) = {w}x{h}")
    print("图例：. 纸/浅色   # 深色字   R 红   Y 黄/橙   B 蓝   G 绿   + 其他彩色")
    step_x = max(1, w // args.cols)
    step_y = max(1, h // args.rows)
    for ry in range(args.rows):
        y = min(h - 1, ry * step_y)
        row = []
        for rx in range(args.cols):
            x = min(w - 1, rx * step_x)
            b, g, r = int(sub[y, x, 0]), int(sub[y, x, 1]), int(sub[y, x, 2])
            row.append(classify(r, g, b))
        print(f"{args.y0 + y:5d} " + "".join(row))

    # 精确结构：横线（每行彩色像素的 x 范围）与竖线（每列彩色像素的 y 范围）
    rgb = sub[:, :, [2, 1, 0]].astype(np.int16)
    chroma = rgb.max(axis=2) - rgb.min(axis=2)
    cmask = chroma >= 28
    print("\n有彩色像素的**行**（横线/横边）：")
    for y in range(h):
        xs = np.nonzero(cmask[y])[0]
        if xs.size >= 4:
            print(f"    y={args.y0 + y:5d} n={xs.size:5d} x {args.x0 + int(xs.min()):5d}..{args.x0 + int(xs.max()):5d}")
    print("\n有彩色像素的**列**（竖线/竖边）：")
    for x in range(w):
        ys = np.nonzero(cmask[:, x])[0]
        if ys.size >= 4:
            print(f"    x={args.x0 + x:5d} n={ys.size:5d} y {args.y0 + int(ys.min()):5d}..{args.y0 + int(ys.max()):5d}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
