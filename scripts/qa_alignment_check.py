"""核对"当前屏幕上的框"是否真的落在文字上（截图 + OCR + 命中列表三方比对）。

用法：
  .venv\\Scripts\\python.exe scripts\\qa_alignment_check.py --image storage/qa/xxx.png \
      --hits storage/qa/last_follow.json
"""

from __future__ import annotations

import argparse
import json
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

import numpy as np  # noqa: E402

from sentinel import capture  # noqa: E402
from sentinel.vision import ocr as ocr_vision  # noqa: E402


def load_bgra(path: Path) -> np.ndarray:
    from PySide6.QtGui import QImage

    img = QImage(str(path)).convertToFormat(QImage.Format_ARGB32)
    w, h = img.width(), img.height()
    arr = np.frombuffer(bytes(img.constBits()), dtype=np.uint8).reshape(h, img.bytesPerLine() // 4, 4)
    return arr[:, :w, :].copy()


def iou(a, b) -> float:
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    if inter <= 0:
        return 0.0
    area_a = max(1, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / (area_a + area_b - inter)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", required=True)
    parser.add_argument("--hits", default="storage/qa/last_follow.json")
    parser.add_argument("--min-iou", type=float, default=0.5)
    args = parser.parse_args()

    img_path = Path(args.image)
    if not img_path.is_absolute():
        img_path = ROOT / img_path
    hits_path = Path(args.hits)
    if not hits_path.is_absolute():
        hits_path = ROOT / hits_path
    hits = json.loads(hits_path.read_text(encoding="utf-8"))["hits"]

    arr = load_bgra(img_path)
    h, w = arr.shape[:2]
    frame = capture.Frame(arr.tobytes(), w, h, (0, 0, w, h), 0.0)
    res = ocr_vision.recognize(frame, min_confidence=0.3)
    lines = [(tuple(int(v) for v in ln.bbox), ln.text) for ln in res.lines]
    print(f"截图 {w}x{h} | 命中 {len(hits)} 条 | OCR 行 {len(lines)} 行\n")

    bad = 0
    for hit in hits:
        rect = tuple(hit["rect"])
        # 与框相交的**所有**文字行取并集再比：一条条款常常跨 2–4 个视觉行，
        # 只跟"最近的那一行"比 IoU 会把正确的多行框判成错了。
        covering = [box for box, _t in lines if iou(rect, box) > 0.02
                    or (box[0] < rect[2] and rect[0] < box[2] and box[1] < rect[3] and rect[1] < box[3])]
        if covering:
            union = (min(b[0] for b in covering), min(b[1] for b in covering),
                     max(b[2] for b in covering), max(b[3] for b in covering))
            text = " / ".join(t for box, t in lines if box in covering)[:40]
        else:
            union, text = None, ""
        score = iou(rect, union) if union else 0.0
        ok = score >= args.min_iou
        bad += 0 if ok else 1
        mark = "OK " if ok else "!! "
        line = (f"{mark}{hit['level']:<6}{hit['risk_name'][:16]:<18} 框={list(rect)} "
                f"覆盖{len(covering)}行 IoU={score:.2f}")
        if union:
            line += f" 文字并集={list(union)} 「{text}」"
        print(line)
    print(f"\n落在文字上的：{len(hits) - bad}/{len(hits)}（与所覆盖文字行的并集比 IoU ≥ {args.min_iou} 视为正确）")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
