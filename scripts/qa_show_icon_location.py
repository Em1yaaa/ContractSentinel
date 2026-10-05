"""生成"图标在哪 / 点开长什么样"的示意图：把图标与面板渲染合成到真实截图上。

用法：.venv\\Scripts\\python.exe scripts/qa_show_icon_location.py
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

from sentinel import winapi  # noqa: E402


def main() -> int:
    from PIL import Image, ImageDraw

    qa = ROOT / "storage" / "qa"
    screens = sorted(qa.glob("fullscreen-*.png"))
    icon_path = qa / "icon_render.png"
    panel_path = qa / "panel_render.png"
    if not screens or not icon_path.exists():
        print("[fail] 需要一张 fullscreen-*.png 和 icon_render.png（先跑 probe_icon.py）")
        return 2

    screen = Image.open(screens[-1]).convert("RGBA")
    icon = Image.open(icon_path).convert("RGBA")

    # 找到运行中的图标窗口真实位置
    widgets = [
        w for w in winapi.enum_windows(include_minimized=True)
        if w.process.lower().startswith("python") and w.class_name.startswith("Qt")
    ]
    icons = [w for w in widgets if (w.bounds[2] - w.bounds[0]) * (w.bounds[3] - w.bounds[1]) < 200_000]
    if not icons:
        print("[fail] 没找到运行中的悬浮图标窗口")
        return 3
    w = icons[0]
    x, y = w.bounds[0], w.bounds[1]
    print(f"图标真实位置：({x},{y}) 尺寸 {w.bounds[2] - w.bounds[0]}x{w.bounds[3] - w.bounds[1]}")

    icon_resized = icon.resize((w.bounds[2] - w.bounds[0], w.bounds[3] - w.bounds[1]), Image.LANCZOS)
    screen.alpha_composite(icon_resized, (x, y))

    draw = ImageDraw.Draw(screen)
    # 用醒目的方框 + 说明标注位置
    draw.rectangle([x - 14, y - 14, x + icon_resized.width + 14, y + icon_resized.height + 14],
                   outline=(180, 35, 50, 255), width=4)
    draw.text((x - 250, y + 18), "← 设置入口：点这里（或按 Ctrl+Alt+S）", fill=(180, 35, 50, 255))

    # 面板示意（放在图标左侧）
    if panel_path.exists():
        panel = Image.open(panel_path).convert("RGBA")
        px = max(8, x - panel.width - 30)
        py = max(8, y - 120)
        screen.alpha_composite(panel, (px, py))
        draw.rectangle([px - 3, py - 3, px + panel.width + 3, py + panel.height + 3],
                       outline=(36, 87, 214, 255), width=3)

    out = qa / "icon_location.png"
    screen.convert("RGB").save(out)
    crop = screen.crop((max(0, x - 900), max(0, y - 260), min(screen.width, x + 120), min(screen.height, y + 320)))
    crop.convert("RGB").save(qa / "icon_location_crop.png")
    print(f"已保存 {out}")
    print(f"已保存 {qa / 'icon_location_crop.png'}（{crop.width}x{crop.height}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
