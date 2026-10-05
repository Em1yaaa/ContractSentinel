"""让 WPS/Word 里的文档缩放（验证"缩放后标注是否还准"）。

只改视图缩放比例，**不改文档内容、不保存**。用法：
  .venv\\Scripts\\python.exe scripts\\zoom_doc.py --percent 130
  .venv\\Scripts\\python.exe scripts\\zoom_doc.py --delta 10      # 当前比例 +10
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
    parser.add_argument("--percent", type=int, default=0, help="直接设定缩放百分比")
    parser.add_argument("--delta", type=int, default=0, help="在当前比例上增加/减少")
    parser.add_argument("--app", default="KWPS.Application")
    parser.add_argument("--show", action="store_true", help="只打印当前缩放比例")
    args = parser.parse_args()

    import win32com.client as win32  # type: ignore

    app = win32.GetActiveObject(args.app)
    view = app.ActiveDocument.ActiveWindow.View
    before = int(view.Zoom.Percentage)
    if args.percent:
        target = args.percent
    elif args.delta:
        target = before + args.delta
    else:
        print(f"[info] 当前缩放 {before}%")
        return 0
    target = max(10, min(500, target))
    view.Zoom.Percentage = target
    print(f"[ok] 缩放 {before}% → {target}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
