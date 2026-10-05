"""让 WPS/Word 里打开的文档滚动几行（用于验证"滚动后重新分析 + 标注跟随"）。

只滚动，不改内容、不保存。用法：
  .venv\\Scripts\\python.exe scripts\\scroll_doc.py --lines 3      # 向下
  .venv\\Scripts\\python.exe scripts\\scroll_doc.py --lines -3     # 向上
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
    parser.add_argument("--lines", type=int, default=3, help="正数向下、负数向上")
    parser.add_argument("--app", default="KWPS.Application")
    args = parser.parse_args()

    import win32com.client as win32  # type: ignore

    app = win32.GetActiveObject(args.app)
    doc = app.ActiveDocument
    win = doc.ActiveWindow
    n = abs(args.lines)
    if args.lines >= 0:
        win.SmallScroll(Down=n)
    else:
        win.SmallScroll(Up=n)
    try:
        scroll = win.Scroll
    except Exception:
        scroll = None
    print(f"[ok] {doc.Name} 已滚动 {args.lines} 行（Scroll={scroll}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
