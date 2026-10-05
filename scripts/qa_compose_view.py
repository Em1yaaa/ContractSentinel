"""把"覆盖层自己的渲染"叠加到"屏幕截图"上，得到"用户本应看到的样子"。

因为覆盖层默认不进入屏幕截图（WDA_EXCLUDEFROMCAPTURE），单独截屏看不到它；
但把两路合成就等于真实观感——既能给你看效果，也能确认标注位置对不对。

用法：.venv\\Scripts\\python.exe scripts/qa_compose_view.py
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


def main() -> int:
    from PIL import Image

    qa = ROOT / "storage" / "qa"
    overlay_path = qa / "overlay_keywords.png"
    screens = sorted(qa.glob("fullscreen-*.png"))
    if not overlay_path.exists() or not screens:
        print("[fail] 需要 overlay_keywords.png 与至少一张 fullscreen-*.png")
        return 2
    screen_path = screens[-1]

    screen = Image.open(screen_path).convert("RGBA")
    overlay = Image.open(overlay_path).convert("RGBA")
    if overlay.size != screen.size:
        overlay = overlay.resize(screen.size, Image.LANCZOS)

    composed = Image.alpha_composite(screen, overlay)
    out = qa / "user_should_see.png"
    composed.convert("RGB").save(out)

    # 顺便报一下覆盖层里"红色像素"的分布，确认红字标注真的画出来了
    px = overlay.load()
    w, h = overlay.size
    red = 0
    for y in range(0, h, 4):
        for x in range(0, w, 4):
            r, g, b, a = px[x, y]
            if a > 40 and r > 140 and r - g > 60 and r - b > 50:
                red += 1
    print(f"屏幕 {screen_path.name} + 覆盖层 → {out.name}")
    print(f"  叠加层里的红色像素采样数：{red}（红字标注/高风险框都会计入）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
