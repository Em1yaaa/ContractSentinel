"""QA 反查：对截图跑一遍 OCR，检查覆盖层是否真的把提示卡与文字画到了屏幕上。

用途：在没有人眼/视觉模型的情况下，用 OCR 反查"屏幕上到底出现了什么"——
      例如提示卡上的「高风险 / 单方解除权缺少合理边界」这类文字应能被识别到。
      （这不能替代人眼审美判断，但能证明渲染管线与坐标链路真的生效了。）

用法：.venv\\Scripts\\python.exe scripts\\verify_qa.py --image storage/qa/xxx.png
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

from sentinel import capture  # noqa: E402

KEYWORDS = [
    "高风险", "中风险", "低风险",
    "单方解除", "无限责任", "违约金", "验收", "保密", "付款",
    "不合理点", "修改建议", "接受并修订", "拒绝",
    "ContractSentinel",
]


def load_frame(path: Path, max_width: int = 2400):
    from PIL import Image

    img = Image.open(path).convert("RGB")
    if img.width > max_width:
        ratio = max_width / img.width
        img = img.resize((max_width, int(img.height * ratio)), Image.LANCZOS)
    rgb = img.tobytes()
    w, h = img.size
    bgra = bytearray(w * h * 4)
    bgra[0::4] = rgb[2::3]
    bgra[1::4] = rgb[1::3]
    bgra[2::4] = rgb[0::3]
    bgra[3::4] = b"\xff" * (w * h)
    return capture.Frame(bytes(bgra), w, h, (0, 0, w, h), 0.0), (w, h), img.size


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", required=True)
    parser.add_argument("--min-confidence", type=float, default=0.5)
    args = parser.parse_args()

    path = Path(args.image)
    if not path.is_absolute():
        path = ROOT / path
    if not path.exists():
        print(f"[fatal] 找不到图片：{path}")
        return 2

    from sentinel.vision import ocr as ocr_vision

    ok, err = ocr_vision.available()
    if not ok:
        print(f"[fatal] OCR 不可用：{err}")
        return 2

    frame, scaled, original = load_frame(path)
    print(f"图片：{path.name} 原始 {original} → OCR 输入 {scaled}")
    result = ocr_vision.recognize(frame, min_confidence=args.min_confidence)
    print(f"识别到 {len(result.lines)} 行，耗时 {result.elapsed_ms:.0f}ms\n")

    found: dict[str, list[str]] = {}
    for line in result.lines:
        for kw in KEYWORDS:
            if kw in line.text:
                found.setdefault(kw, []).append(line.text.strip()[:70])

    print("关键词命中情况：")
    for kw in KEYWORDS:
        hits = found.get(kw)
        mark = "✅" if hits else "—"
        detail = f" | {hits[0]}" if hits else ""
        print(f"  {mark} {kw}{detail}")

    print("\n全部识别文本（前 40 行）：")
    for line in result.lines[:40]:
        x0, y0, x1, y1 = [int(v) for v in line.bbox]
        print(f"  [{x0:5d},{y0:5d}] {line.text[:78]}")

    return 0 if found else 1


if __name__ == "__main__":
    raise SystemExit(main())
