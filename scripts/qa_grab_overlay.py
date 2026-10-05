"""抓取"覆盖层窗口自己的渲染内容"（绕过截屏排除），用于诊断"程序在跑但看不到"。

WDA_EXCLUDEFROMCAPTURE 只影响屏幕截图；PrintWindow 是把窗口画到 DC 上，
因此可以用它看清楚覆盖层当前到底画了什么。

用法：.venv\\Scripts\\python.exe scripts\\qa_grab_overlay.py
"""

from __future__ import annotations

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

from sentinel import capture, config, winapi  # noqa: E402


def main() -> int:
    config.ensure_dirs()
    candidates = [
        w for w in winapi.enum_windows(include_minimized=True)
        if w.process.lower().startswith("python") and w.class_name.startswith("Qt")
    ]
    if not candidates:
        print("[fail] 没有找到我们自己的 Qt 窗口（组件可能没在跑）")
        return 2

    # 覆盖层 = 面积最大的那个
    overlay = max(candidates, key=lambda w: (w.bounds[2] - w.bounds[0]) * (w.bounds[3] - w.bounds[1]))
    print(f"覆盖层 hwnd={overlay.hwnd} bounds={overlay.bounds} 可见={not overlay.iconic}")

    try:
        frame = capture.capture_window(overlay.hwnd, client_only=False, full_content=True)
    except Exception as exc:
        print(f"[fail] PrintWindow 失败：{type(exc).__name__}: {exc}")
        return 3

    from PIL import Image

    out = config.STORAGE_DIR / "qa" / "overlay_render.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    img = Image.frombytes("RGB", (frame.width, frame.height), frame.data, "raw", "BGRX")
    img.save(out)
    # 统计"非黑"像素比例：覆盖层是透明底，PrintWindow 可能给出全黑
    small = img.resize((160, 90))
    pixels = list(small.getdata())
    nonblack = sum(1 for r, g, b in pixels if r + g + b > 30)
    print(f"已保存 {out}（{frame.width}x{frame.height}，非黑像素比例 {nonblack / len(pixels):.2f}）")

    from sentinel.vision import ocr as ocr_vision

    res = ocr_vision.recognize(frame, min_confidence=0.35)
    print(f"覆盖层渲染内容 OCR：{len(res.lines)} 行")
    for line in res.lines[:10]:
        x0, y0, x1, y1 = [int(v) for v in line.bbox]
        print(f"  [{x0:5d},{y0:5d}] {line.text[:60]}")
    if not res.lines:
        print("  （没有识别到任何文字：可能覆盖层是透明底、PrintWindow 画出来是空的）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
