"""把截图裁一块并可选放大，便于人工核对覆盖层效果（QA 用）。

用法：
  .venv\\Scripts\\python.exe scripts\\crop_png.py --image storage/qa/x.png --box 480,800,2000,1800 --out storage/qa/crop.png
  .venv\\Scripts\\python.exe scripts\\crop_png.py --image storage/qa/x.png --box 480,800,2000,1800 --scale 0.75
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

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
    parser.add_argument("--image", required=True)
    parser.add_argument("--box", required=True, help="x0,y0,x1,y1（原图像素）")
    parser.add_argument("--out", default="")
    parser.add_argument("--scale", type=float, default=1.0, help="缩放比例，<1 缩小便于整体查看")
    args = parser.parse_args()

    from PIL import Image

    src = Path(args.image)
    if not src.is_absolute():
        src = ROOT / src
    if not src.exists():
        print(f"[fatal] 找不到图片：{src}")
        return 2

    x0, y0, x1, y1 = [int(v) for v in args.box.split(",")]
    img = Image.open(src).convert("RGB")
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(img.width, x1), min(img.height, y1)
    crop = img.crop((x0, y0, x1, y1))
    if args.scale and args.scale != 1.0:
        crop = crop.resize((max(1, int(crop.width * args.scale)), max(1, int(crop.height * args.scale))), Image.LANCZOS)

    out = Path(args.out) if args.out else src.with_name(f"{src.stem}.crop.png")
    if not out.is_absolute():
        out = ROOT / out
    out.parent.mkdir(parents=True, exist_ok=True)
    crop.save(out)
    print(f"已保存 {out}（{crop.width}x{crop.height}，源区域 {x1 - x0}x{y1 - y0}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
