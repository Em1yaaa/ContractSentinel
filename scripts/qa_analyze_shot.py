"""量化分析用户提供的截图：框线、红字、弹窗各自在哪、多大、有没有互相压住。

用法：.venv\\Scripts\\python.exe scripts/qa_analyze_shot.py --image <png>
"""

from __future__ import annotations

import argparse
import sys
from collections import deque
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


def components(mask: np.ndarray, min_pixels: int = 40, max_items: int = 40) -> list[tuple[int, int, int, int, int]]:
    """简单的 4 邻域连通域，返回 [(x0,y0,x1,y1,像素数)]。"""
    h, w = mask.shape
    seen = np.zeros_like(mask, dtype=bool)
    out: list[tuple[int, int, int, int, int]] = []
    for y in range(h):
        for x in range(w):
            if not mask[y, x] or seen[y, x]:
                continue
            q = deque([(x, y)])
            seen[y, x] = True
            x0 = x1 = x
            y0 = y1 = y
            count = 0
            while q:
                cx, cy = q.popleft()
                count += 1
                x0, x1 = min(x0, cx), max(x1, cx)
                y0, y1 = min(y0, cy), max(y1, cy)
                for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                    if 0 <= nx < w and 0 <= ny < h and mask[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        q.append((nx, ny))
            if count >= min_pixels:
                out.append((x0, y0, x1, y1, count))
    out.sort(key=lambda r: -r[4])
    return out[:max_items]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", required=True)
    args = parser.parse_args()

    from PIL import Image

    path = Path(args.image)
    if not path.is_absolute():
        path = ROOT / path
    img = Image.open(path).convert("RGB")
    a = np.array(img).astype(np.int16)
    r, g, b = a[:, :, 0], a[:, :, 1], a[:, :, 2]
    h, w = r.shape
    print(f"图片 {path.name}  {w}x{h}\n")

    masks = {
        "红字/高风险(红)": (r > 130) & (r - g > 55) & (r - b > 45),
        "中风险(琥珀)": (r > 160) & (g > 100) & (b < 130) & (r - b > 70),
        "蓝色元素(主色)": (b > 120) & (b - r > 40),
        "深色文字": (r < 120) & (g < 120) & (b < 130),
    }
    for name, mask in masks.items():
        comps = components(mask, min_pixels=30, max_items=8)
        print(f"【{name}】像素 {int(mask.sum())}，主要连通块 {len(comps)} 个：")
        for x0, y0, x1, y1, c in comps[:6]:
            print(f"   ({x0:4d},{y0:4d})-({x1:4d},{y1:4d})  宽{x1-x0:4d} 高{y1-y0:3d}  像素{c}")
        print()

    # 红字块的"字高"是否一致：看每个红字块的竖直厚度分布
    red = masks["红字/高风险(红)"]
    rows = red.sum(axis=1)
    bands = []
    in_band = False
    start = 0
    for y, v in enumerate(rows):
        if v > 3 and not in_band:
            in_band, start = True, y
        elif v <= 3 and in_band:
            in_band = False
            if y - start >= 4:
                bands.append((start, y, y - start))
    print("红字所在的行带（起点, 终点, 高度）：")
    for s, e, hh in bands[:14]:
        print(f"   y={s:4d}..{e:4d}  高 {hh}px")
    if bands:
        heights = [hh for _s, _e, hh in bands]
        print(f"   高度范围 {min(heights)}–{max(heights)}px（差异 >4px 说明字号不统一）")

    print("\nOCR 文本（前 24 行）：")
    from sentinel.capture import Frame
    from sentinel.vision import ocr as ocr_vision

    rgb = img.tobytes()
    bgra = bytearray(w * h * 4)
    bgra[0::4] = rgb[2::3]
    bgra[1::4] = rgb[1::3]
    bgra[2::4] = rgb[0::3]
    bgra[3::4] = b"\xff" * (w * h)
    frame = Frame(bytes(bgra), w, h, (0, 0, w, h), 0.0)
    res = ocr_vision.recognize(frame, min_confidence=0.4)
    for line in res.lines[:24]:
        x0, y0, x1, y1 = [int(v) for v in line.bbox]
        print(f"   [{x0:4d},{y0:4d}] {line.text[:60]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
