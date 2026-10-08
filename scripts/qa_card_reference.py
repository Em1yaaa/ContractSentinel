"""卡片渲染自检：带/不带「参考条文」两种卡片的几何与绘制是否都正常。

用一个最小的假 display 起真的 OverlayWindow，把卡片画到 QImage 上：
  * 没有参考条文时，卡片高度必须是原高度（不能白留一块空白）；
  * 有参考条文时高度增加，且画出来确实多了内容（比较非白像素）；
  * 两种情况都不能抛异常。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QRect  # noqa: E402
from PySide6.QtGui import QImage, QPainter  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from sentinel.overlay import LEVEL_STYLES, Hit, OverlayWindow  # noqa: E402


class FakeDisplay:
    def scale_at(self, _x, _y):
        return 1.0

    def virtual_bounds(self):
        return 0, 0


def ink(image: QImage) -> int:
    """数一下"不是纯白"的像素，用来判断那块区域到底有没有画东西。"""
    count = 0
    for y in range(image.height()):
        for x in range(image.width()):
            c = image.pixelColor(x, y)
            if c.red() < 245 or c.green() < 245 or c.blue() < 245:
                count += 1
    return count


def main() -> int:
    app = QApplication([])
    win = OverlayWindow(FakeDisplay(), exclude_from_capture=False)
    win.resize(900, 700)
    win.show()
    app.processEvents()

    base = Hit(hit_id="a", rect=(40, 40, 300, 30), level="HIGH", risk_type="UNLIMITED_LIABILITY",
               risk_name="无限责任", evidence="乙方承担全部赔偿责任", reason="责任不设上限",
               suggestion="建议约定累计赔偿上限", expanded=True)
    with_ref = Hit(hit_id="b", rect=(40, 40, 300, 30), level="MEDIUM", risk_type="MISSING_FORCE_MAJEURE",
                   risk_name="不可抗力条款缺失", evidence="本合同未约定不可抗力", reason="缺少免责安排",
                   suggestion="建议增加不可抗力条款",
                   reference_name="不可抗力", reference_text="发生不可抗力时，受影响方应及时通知并提供证明，合理减损。",
                   reference_code="STD_FORCE", expanded=True)

    checks: list[tuple[str, bool, str]] = []
    h_base = win._card_height(base)
    h_ref = win._card_height(with_ref)
    # 高度现在是按内容量出来的（见 overlay._card_rows）：没有参考条文就不加这一块，
    # 有就变高。所以断言"增量"而不是"等于某个常数"。
    checks.append(("无参考条文时不含这一块",
                   h_base == win._card_height(Hit(hit_id="a", rect=(40, 40, 300, 30), level="HIGH",
                                                  risk_type="X", risk_name="无限责任", evidence="乙方承担全部赔偿责任",
                                                  reason="责任不设上限", suggestion="建议约定累计赔偿上限",
                                                  expanded=True)), f"{h_base}"))
    checks.append(("有参考条文会变高", h_ref > h_base, f"{h_ref} > {h_base}"))
    checks.append(("收起时不加高", win._card_height(Hit(hit_id="c", rect=(0, 0, 10, 10), level="LOW",
                                                   risk_type="X", reference_text="x", expanded=False))
                   == win.CARD_MIN_HEIGHT_NO_FEEDBACK, "收起高度"))

    # 真的画一遍：不带参考 / 带参考，各自统计墨量（带参考的那张墨一定更多）
    def render(hit: Hit) -> tuple[QImage, int]:
        w, h = win.CARD_WIDTH, win._card_height(hit)
        img = QImage(w, h, QImage.Format_ARGB32)
        img.fill(0xFFFFFFFF)
        p = QPainter(img)
        try:
            win._draw_card(p, hit, LEVEL_STYLES.get(hit.level, LEVEL_STYLES["MEDIUM"]), (0, 0, w, h))
        finally:
            p.end()
        return img, ink(img)

    try:
        img_a, ink_a = render(base)
        img_b, ink_b = render(with_ref)
        ok = True
        err = "绘制正常"
    except Exception as exc:
        img_a = img_b = QImage()
        ink_a = ink_b = 0
        ok = False
        err = f"{type(exc).__name__}: {exc}"
    checks.append(("两种卡片都能绘制", ok, err))
    checks.append(("参考条文区确实有内容", ink_b > ink_a, f"带参考 {ink_b} px > 不带 {ink_a} px"))

    out = ROOT / "storage" / "qa"
    out.mkdir(parents=True, exist_ok=True)
    if not img_a.isNull():
        img_a.save(str(out / "card_no_reference.png"))
        img_b.save(str(out / "card_with_reference.png"))

    win.close()
    failed = 0
    for name, ok, extra in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name} — {extra}")
        failed += 0 if ok else 1
    print(f"\n通过 {len(checks) - failed}/{len(checks)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
