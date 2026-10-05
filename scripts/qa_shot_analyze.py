"""分析用户给的截图：把"我们自己画的框/标签"识别出来，并和 OCR 出来的正文行做对比。

用途：用户报告"窗口位移后出 BUG"时，用它把截图里的客观事实列出来（框在哪、盖住了哪行字、
有没有画到文档外、有没有重复叠加），不依赖人眼。

用法：
  .venv\\Scripts\\python.exe scripts\\qa_shot_analyze.py --image storage/qa/user_shot_231939.png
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

# 覆盖层用色（sentinel/overlay.py LEVEL_STYLES）
PALETTE = {
    "HIGH高亮(红)": (180, 35, 50),
    "MEDIUM高亮(黄)": (242, 176, 30),
    "LOW描边(灰蓝)": (138, 151, 168),
    "主色(蓝)": (36, 87, 214),
    "成功(绿)": (35, 113, 90),
}


def load_bgra(path: Path) -> np.ndarray:
    from PySide6.QtGui import QImage

    img = QImage(str(path))
    if img.isNull():
        raise SystemExit(f"无法读取图片：{path}")
    img = img.convertToFormat(QImage.Format_ARGB32)
    w, h = img.width(), img.height()
    buf = img.constBits()
    arr = np.frombuffer(bytes(buf), dtype=np.uint8).reshape(h, img.bytesPerLine() // 4, 4)
    return arr[:, :w, :].copy()          # BGRA


def mask_for(arr: np.ndarray, rgb: tuple[int, int, int], tol: int = 30) -> np.ndarray:
    b, g, r = rgb[2], rgb[1], rgb[0]
    d = (np.abs(arr[:, :, 0].astype(np.int16) - b)
         + np.abs(arr[:, :, 1].astype(np.int16) - g)
         + np.abs(arr[:, :, 2].astype(np.int16) - r))
    return d <= tol * 3


def components(mask: np.ndarray, min_area: int = 30):
    h, w = mask.shape
    seen = np.zeros_like(mask, dtype=bool)
    out = []
    ys, xs = np.nonzero(mask)
    for sy, sx in zip(ys.tolist(), xs.tolist()):
        if seen[sy, sx]:
            continue
        q = deque([(sy, sx)])
        seen[sy, sx] = True
        x0 = x1 = sx
        y0 = y1 = sy
        n = 0
        while q:
            y, x = q.popleft()
            n += 1
            x0, x1 = min(x0, x), max(x1, x)
            y0, y1 = min(y0, y), max(y1, y)
            for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                ny, nx = y + dy, x + dx
                if 0 <= ny < h and 0 <= nx < w and mask[ny, nx] and not seen[ny, nx]:
                    seen[ny, nx] = True
                    q.append((ny, nx))
        if n >= min_area:
            out.append((x0, y0, x1, y1, n))
    return sorted(out, key=lambda r: (r[1], r[0]))


def chroma_components(arr: np.ndarray, min_chroma: int = 28, min_area: int = 40):
    """按"彩度"找彩色像素（黑白正文不会进来），返回连通块 + 平均色 + 主色相。"""
    rgb = arr[:, :, [2, 1, 0]].astype(np.int16)
    mx = rgb.max(axis=2)
    mn = rgb.min(axis=2)
    chroma = mx - mn
    mask = chroma >= min_chroma
    comps = components(mask, min_area)
    out = []
    for x0, y0, x1, y1, n in comps:
        sub = arr[y0:y1 + 1, x0:x1 + 1]
        m = mask[y0:y1 + 1, x0:x1 + 1]
        px = sub[m]
        b, g, r = (int(px[:, 0].mean()), int(px[:, 1].mean()), int(px[:, 2].mean()))
        if r > g + 25 and r > b + 25:
            hue = "红"
        elif r > b + 30 and g > b + 20:
            hue = "黄/橙"
        elif b > r + 20:
            hue = "蓝"
        elif g > r + 15:
            hue = "绿"
        else:
            hue = "其他"
        out.append({"bbox": (x0, y0, x1, y1), "px": n, "avg": (r, g, b), "hue": hue})
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", required=True)
    parser.add_argument("--min-area", type=int, default=40)
    parser.add_argument("--ocr", action="store_true", default=True)
    args = parser.parse_args()

    path = Path(args.image)
    if not path.is_absolute():
        path = ROOT / path
    arr = load_bgra(path)
    h, w = arr.shape[:2]
    print(f"图片 {w}x{h}  {path}")

    print("\n=== 彩色元素（按色相分类，用来判断「我们画了什么」）===")
    for c in sorted(chroma_components(arr, min_area=args.min_area), key=lambda c: (c["bbox"][1], c["bbox"][0])):
        x0, y0, x1, y1 = c["bbox"]
        print(f"    {c['hue']:<6} ({x0:4d},{y0:4d})-({x1:4d},{y1:4d}) {x1 - x0:4d}x{y1 - y0:<4d} "
              f"px={c['px']:<6d} 平均RGB={c['avg']}")

    print("\n=== 调色板精确匹配 ===")
    for name, rgb in PALETTE.items():
        comps = components(mask_for(arr, rgb), args.min_area)
        if not comps:
            continue
        print(f"[{name}] {len(comps)} 个连通块")
        for x0, y0, x1, y1, n in comps[:24]:
            print(f"    ({x0:4d},{y0:4d})-({x1:4d},{y1:4d})  {x1 - x0:4d}x{y1 - y0:<4d} px={n}")
        if len(comps) > 24:
            print(f"    …还有 {len(comps) - 24} 个")

    if args.ocr:
        from sentinel.vision import ocr as ocr_vision

        frame = None
        from sentinel import capture

        data = arr.tobytes()
        frame = capture.Frame(data, w, h, (0, 0, w, h), 0.0)
        res = ocr_vision.recognize(frame, min_confidence=0.3)
        print(f"\n=== OCR 正文行（{len(res.lines)} 行，含我们自己画的字）===")
        for line in sorted(res.lines, key=lambda l: l.bbox[1]):
            x0, y0, x1, y1 = [int(v) for v in line.bbox]
            print(f"    ({x0:4d},{y0:4d})-({x1:4d},{y1:4d})  {line.text[:70]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
