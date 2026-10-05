"""验证 PrintWindow：窗口被遮挡时能否仍抓到它自己的内容。

用法：.venv\\Scripts\\python.exe scripts\\probe_printwindow.py [--title 示例合同]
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

from sentinel import capture, config, winapi  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--title", default="示例合同")
    args = parser.parse_args()
    config.ensure_dirs()

    target = next((w for w in winapi.enum_windows(include_minimized=False) if args.title in w.title), None)
    if target is None:
        print(f"[fail] 找不到标题含「{args.title}」的窗口")
        return 2
    fg = winapi.foreground_info()
    print(f"目标：{target.process} | {target.title[:40]}")
    print(f"前台：{fg.process if fg else '无'}（目标是否前台 = {bool(fg and fg.hwnd == target.hwnd)}）")
    print(f"客户区：{target.client_origin} {target.client_size}")

    results = {}
    for label, kwargs in (("PrintWindow(客户区)", dict(client_only=True, full_content=True)),
                          ("PrintWindow(整窗)", dict(client_only=False, full_content=True))):
        try:
            frame = capture.capture_window(target.hwnd, **kwargs)
            from sentinel.vision import ocr as ocr_vision

            res = ocr_vision.recognize(frame, min_confidence=0.4)
            ok = len(res.lines) > 0
            results[label] = (frame, res)
            print(f"  {label}: {frame.width}x{frame.height} 采集 {frame.elapsed_ms:.0f}ms | OCR {len(res.lines)} 行")
            for line in res.lines[:4]:
                print(f"      · {line.text[:60]}")
        except Exception as exc:
            print(f"  {label}: 失败 {type(exc).__name__}: {exc}")

    # 屏幕采集对照
    x, y, w, h = target.client_rect
    roi = (x + max(0, (w - 1300) // 2), y + max(0, (h - 900) // 2), min(1300, w), min(900, h))
    frame = capture.capture_rect(*roi)
    from sentinel.vision import ocr as ocr_vision

    res = ocr_vision.recognize(frame, min_confidence=0.4)
    print(f"  屏幕采集对照: {frame.width}x{frame.height} | OCR {len(res.lines)} 行")
    for line in res.lines[:4]:
        print(f"      · {line.text[:60]}")
    print("\n判据：若 PrintWindow 能读到合同条款、而屏幕采集读到的是别的窗口内容，就说明必须用 PrintWindow")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
