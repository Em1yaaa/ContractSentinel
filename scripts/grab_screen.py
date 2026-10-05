"""QA 截图：把当前屏幕存成 PNG，用于人工/自动核对框选位置是否准确。

用法：.venv\\Scripts\\python.exe scripts\\grab_screen.py [--seconds 0] [--out storage/qa]
说明：仅用于开发期视觉验收；文档与设置均说明"默认不落盘截图"，
      因此本脚本产出的图片只写到本项目 storage/qa/，可随时删除。
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from sentinel import capture, winapi  # noqa: E402
from sentinel.dpi import DisplayManager  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=float, default=0.0, help="延迟多少秒后截图（给窗口切换留时间）")
    parser.add_argument("--out", type=str, default="storage/qa")
    parser.add_argument("--foreground-only", action="store_true", help="只截前台窗口客户区")
    args = parser.parse_args()

    if args.seconds > 0:
        time.sleep(args.seconds)

    display = DisplayManager()
    vl, vt, vr, vb = display.virtual_bounds()

    if args.foreground_only:
        info = winapi.foreground_info()
        if info is None:
            print("[fatal] 没有前台窗口")
            return 2
        x, y, w, h = info.client_rect
        tag = f"{info.process}"
    else:
        x, y, w, h = vl, vt, vr - vl, vb - vt
        tag = "fullscreen"

    frame = capture.capture_rect(x, y, w, h)
    out_dir = (ROOT / args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = out_dir / f"{tag}-{stamp}.png"

    from PIL import Image

    img = Image.frombytes("RGB", (frame.width, frame.height), frame.data, "raw", "BGRX")
    img.save(path)
    print(f"已保存 {path}（{frame.width}x{frame.height}, 采集 {frame.elapsed_ms:.1f}ms）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
