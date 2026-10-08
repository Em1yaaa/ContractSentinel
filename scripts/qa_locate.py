"""框选定位准确度自检：跨行条款、多栏重复、离屏、只露一半。

为什么单独钉：这是"框在我原文上"的核心算法，出问题的表现是**框歪了/框少了**，
而屏幕是多栏的时候（左边合同原文、右边审核结果）特别容易错——两边都有同一句证据。
实测踩过的坑：按"全局视觉下一行"扩，遇到另一栏就 break，跨行的后半句永远并不进来。

用法：.venv\\Scripts\\python.exe scripts\\qa_locate.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from sentinel.capture import Frame  # noqa: E402
from sentinel.vision.locate import find_evidence_regions  # noqa: E402
from sentinel.vision.ocr import OcrResult, TextLine  # noqa: E402

OK = "\u2705"
NO = "\u274c"
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))


class FakeFrame:
    rect = (0, 0, 3840, 2160)
    width = 3840
    height = 2160


def ocr_of(rows: list[tuple[str, tuple[float, float, float, float]]]) -> OcrResult:
    lines = [TextLine(text=t, confidence=1.0, bbox=b) for t, b in rows]
    return OcrResult(lines=lines, width=3840, height=2160, elapsed_ms=0.0)


EVID = "乙方完成开发后提交验收申请，验收是否合格以甲方满意为准，甲方有权决定是否组织验收。"

# 真实布局：左栏合同原文（该条款跨两行）＋右栏审核结果（同一句也引用了）
MULTICOL = [
    ("第三条 验收", (2100, 900, 2300, 930)),
    ("乙方完成开发后提交验收申请，验收是否合格以甲方满意为准，甲方有", (2100, 960, 2900, 990)),
    ("权决定是否组织验收。", (2100, 1000, 2400, 1030)),
    ("原文证据", (3100, 960, 3200, 990)),
    ("乙方完成开发后提交验收申请，验收是否合格以甲方满意为准，甲方有", (3100, 1010, 3800, 1040)),
    ("权决定是否组织验收。", (3100, 1050, 3400, 1080)),
]


def main() -> int:
    print("=" * 72)
    print("框选定位准确度自检")
    print("=" * 72)

    # ① 跨行 + 多栏：必须并成"左栏两行"的一整块
    r = find_evidence_regions(EVID, ocr_of(MULTICOL), FakeFrame())
    ok = len(r) == 1 and r[0].rect == (2100, 960, 2900, 1030)
    check("① 跨行条款并成一块（含后半句）", ok, f"{r[0].rect if r else None}")

    # ② 不把右栏的重复引用并进来
    check("② 不并到另一栏的重复引用", bool(r) and r[0].rect[0] == 2100 and r[0].rect[2] <= 2900,
          f"x0={r[0].rect[0] if r else '-'} x1={r[0].rect[2] if r else '-'}")

    # ③ 证据不在屏幕上 → 不画框
    off = ocr_of([("完全无关的一段文字，讲的是别的事情。", (2100, 900, 2600, 930)),
                  ("另一段也无关的话。", (2100, 960, 2400, 990))])
    r3 = find_evidence_regions(EVID, off, FakeFrame())
    check("③ 证据不在屏幕上 → 不画框", r3 == [], f"返回 {len(r3)} 个")

    # ④ 只露出前半句 → 框住可见部分（不硬凑整句）
    half = ocr_of([("乙方完成开发后提交验收申请，验收是否合格以甲方满意为准，甲方有", (2100, 960, 2900, 990))])
    r4 = find_evidence_regions(EVID, half, FakeFrame())
    check("④ 只露一半 → 框住可见那一行", len(r4) == 1 and r4[0].rect[1] == 960,
          f"{r4[0].rect if r4 else None} score={r4[0].score if r4 else 0}")

    # ⑤ 短证据正好整行 → 直接用该行
    ev5 = "甲方有权随时单方解除本合同，无需提前通知乙方，亦无需承担任何责任。"
    one = ocr_of([("甲方有权随时单方解除本合同，无需提前通知乙方，亦无需承担任何责任。", (2100, 1200, 3200, 1230))])
    r5 = find_evidence_regions(ev5, one, FakeFrame())
    check("⑤ 单行证据 → 精确命中该行", len(r5) == 1 and r5[0].rect == (2100, 1200, 3200, 1230),
          f"{r5[0].rect if r5 else None} source={r5[0].source if r5 else '-'}")

    # ⑥ 上下有别的条款文字 → 不能把它们并进来
    near = ocr_of([
        ("第二条 合同价款与支付", (2100, 700, 2400, 730)),
        ("本合同总价款为人民币 1,200,000 元。", (2100, 760, 2700, 790)),
        ("乙方完成开发后提交验收申请，验收是否合格以甲方满意为准，甲方有", (2100, 960, 2900, 990)),
        ("权决定是否组织验收。", (2100, 1000, 2400, 1030)),
        ("第四条 违约责任", (2100, 1100, 2300, 1130)),
        ("乙方逾期交付的，每逾期一日应按合同总金额的 3‰ 支付违约金。", (2100, 1160, 3000, 1190)),
    ])
    r6 = find_evidence_regions(EVID, near, FakeFrame())
    check("⑥ 不把上下相邻条款并进来", bool(r6) and r6[0].rect[1] == 960 and r6[0].rect[3] == 1030,
          f"{r6[0].rect if r6 else None}")

    failed = [x for x in RESULTS if not x[1]]
    for name, ok, detail in RESULTS:
        print(f" {(OK if ok else NO)} {name}" + (f" — {detail}" if detail else ""))
    print("-" * 72)
    print(f"通过 {len(RESULTS) - len(failed)}/{len(RESULTS)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
