"""离线渲染验证：直接渲染覆盖层，量出"红字是否统一、是否挡住框、弹窗位置"。

不依赖前台焦点，结果可复现。

用法：.venv\\Scripts\\python.exe scripts/probe_render.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from sentinel import config  # noqa: E402
from sentinel.dpi import DisplayManager  # noqa: E402
from sentinel.overlay import Hit, OverlayApp  # noqa: E402


def band_heights(mask: np.ndarray, min_px: int = 3) -> list[int]:
    rows = mask.sum(axis=1)
    bands, in_band, start = [], False, 0
    for y, v in enumerate(rows):
        if v > min_px and not in_band:
            in_band, start = True, y
        elif v <= min_px and in_band:
            in_band = False
            if y - start >= 3:
                bands.append((start, y, y - start))
    if in_band:
        bands.append((start, len(rows), len(rows) - start))
    return [h for _s, _e, h in bands]


def main() -> int:
    config.ensure_dirs()
    display = DisplayManager()

    # 三条命中：两个短词标注 + 一条展开（含弹窗）
    hits = [
        Hit(hit_id="h1", rect=(300, 300, 900, 324), level="MEDIUM", risk_type="A",
            risk_name="固定违约金比例过高", evidence="每逾期一日应按合同总金额的 3% 支付违约金",
            suggestion="降低比例并设置上限。", expanded=True,
            marks=[{"rect": (560, 300, 620, 324), "text": "3%"}]),
        Hit(hit_id="h2", rect=(300, 400, 900, 424), level="HIGH", risk_type="B",
            risk_name="单方解除权缺少合理边界", evidence="甲方有权随时单方解除本合同",
            suggestion="补充通知期与赔偿责任。",
            marks=[{"rect": (500, 400, 660, 424), "text": "随时"}, {"rect": (700, 400, 860, 424), "text": "解除"}]),
        Hit(hit_id="h3", rect=(300, 500, 900, 524), level="LOW", risk_type="C",
            risk_name="保密范围期限与例外边界过宽", evidence="永久保密义务，无任何例外情形",
            suggestion="限定范围与期限。", marks=[{"rect": (560, 500, 700, 524), "text": "永久保密"}]),
    ]
    for h in hits:
        h.bg_color = (250, 250, 250)
        h.font_size = 16

    app = OverlayApp(display, exclude_from_capture=False)
    app.window.set_hits(hits)
    app.window.set_status("离线渲染验证")
    # 模拟悬停在 h1 上（弹窗 + 红字标注都会画出来）
    app.window._hover_hit_id = "h1"
    app.window._cursor = (450, 312)
    app.window._popup_pos = app.window._popup_position_for((450, 312), hits[0])
    app.show()

    out_dir = config.STORAGE_DIR / "qa"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "render_check.png"

    def finish() -> None:
        pix = app.window.grab()
        pix.save(str(out_path))
        from PIL import Image

        img = Image.open(out_path).convert("RGB")
        a = np.array(img).astype(np.int16)
        r, g, b = a[:, :, 0], a[:, :, 1], a[:, :, 2]

        red = (r > 130) & (r - g > 55) & (r - b > 45)
        amber = (r > 160) & (g > 100) & (b < 130) & (r - b > 70)

        print(f"渲染图 {img.size} → {out_path}")
        heights = band_heights(red)
        print(f"红字行带高度：{heights}")
        if heights:
            print(f"  最大差 {max(heights) - min(heights)}px "
                  f"→ {'✅ 字号统一' if max(heights) - min(heights) <= 4 else '❌ 字号不一致'}")

        # 框线是否仍然可见：在框的上下边采样琥珀/红色像素
        for hit in hits:
            x0, y0, x1, y1 = hit.rect
            band = amber[y0 - 3:y0 + 4, x0 + 6:x1 - 6] if hit.level == "MEDIUM" else None
            if band is not None:
                frac = float(band.any(axis=0).mean())
                print(f"  框 {hit.hit_id} 上边框仍可见比例 {frac:.2f} "
                      f"→ {'✅ 没被红字挡住' if frac > 0.5 else '❌ 框被挡住了'}")

        # 红字与框的重叠
        overlap = 0
        for hit in hits:
            for mark in hit.marks:
                mx0, my0, mx1, my1 = mark["rect"]
                region = amber[my0:my1, mx0:mx1]
                overlap += int(region.sum())
        print(f"  红字区域内出现的琥珀色像素：{overlap}（应为 0 = 红字没有盖住框）")
        app.quit()

    QTimer.singleShot(700, finish)
    QTimer.singleShot(5000, app.quit)
    return app.run()


if __name__ == "__main__":
    raise SystemExit(main())
