"""验证悬浮图标真的画出了东西（离屏 grab，不受"截图排除"影响）。

用法：.venv\\Scripts\\python.exe scripts/probe_icon.py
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

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from sentinel import config  # noqa: E402
from sentinel.control import ControlPanel, FloatingIcon  # noqa: E402


def main() -> int:
    config.ensure_dirs()
    app = QApplication.instance() or QApplication([])

    icon = FloatingIcon(enabled=True)
    icon.badge = 6
    icon.move(40, 40)
    icon.show()

    panel = ControlPanel(
        {
            "annotations_visible": True, "hover_cards": True, "border_alpha": 110,
            "border_width": 1.0, "hover_grace_ms": 150, "hover_pad_y": 14,
            "include_images": False, "poll_interval_ms": 400,
        },
        "Ctrl+Alt+H",
    )
    panel.set_status("状态：示例 · 命中 6 条")
    panel.set_hotkey_result("已注册：Ctrl+Alt+H", True)
    panel.move(120, 40)
    panel.show()

    out_dir = config.STORAGE_DIR / "qa"
    out_dir.mkdir(parents=True, exist_ok=True)

    def grab_all() -> None:
        icon_path = out_dir / "icon_render.png"
        panel_path = out_dir / "panel_render.png"
        icon.grab().save(str(icon_path))
        panel.grab().save(str(panel_path))

        from PIL import Image

        for path, label in ((panel_path, "设置面板"),):
            img = Image.open(path).convert("RGBA")
            data = list(img.getdata())
            opaque = sum(1 for _r, _g, _b, a in data if a > 30)
            print(f"{label}: {img.size} 不透明像素占比 {opaque / len(data):.2f} → {path}")

        img = Image.open(icon_path).convert("RGBA")
        data = list(img.getdata())
        opaque = sum(1 for _r, _g, _b, a in data if a > 30)
        blues = sum(1 for r, g, b, a in data if a > 60 and b > r + 30)
        print(f"悬浮图标: {img.size} 不透明像素占比 {opaque / len(data):.2f} 偏蓝像素 {blues} → {icon_path}")

        # 放大 4 倍便于观看
        big = Image.open(icon_path).convert("RGBA")
        bg = Image.new("RGBA", big.size, (240, 240, 240, 255))
        composed = Image.alpha_composite(bg, big).resize((big.width * 6, big.height * 6), Image.NEAREST)
        composed.convert("RGB").save(out_dir / "icon_render_big.png")
        print(f"放大图（灰底便于观看）→ {out_dir / 'icon_render_big.png'}")
        app.quit()

    QTimer.singleShot(900, grab_all)
    QTimer.singleShot(6000, app.quit)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
