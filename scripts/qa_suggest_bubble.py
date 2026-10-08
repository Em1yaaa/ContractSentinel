"""「建议修改方案」自检（新交互）：按"接受并修订"→ 才列出长方形方案 → 悬停看全文 → 点它替换。

用户明确要的交互：
  · 先有「接受并修订」按钮；**按下之后**才把备选方案列出来；
  · 方案用**和上面按钮一样的长方形**（不是圆圈）；
  · 鼠标放到某个方案上 → 旁边气泡显示该方案完整内容（挪开消失）；
  · 点方案行或点气泡 → 用该方案替换 Word 原文；
  · 还能「取消」返回。

用法：.venv\\Scripts\\python.exe scripts\\qa_suggest_bubble.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QPointF, QRectF  # noqa: E402
from PySide6.QtGui import QFont, QFontMetrics  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from sentinel.overlay import Hit, OverlayWindow  # noqa: E402

OK = "\u2705"
NO = "\u274c"
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))


class FakeDisplay:
    def scale_at(self, _x, _y):
        return 1.0

    def virtual_bounds(self):
        return 0, 0


def mk(n: int = 3, hit_id: str = "a") -> Hit:
    texts = ["方案一：结合交付、验收、开票节点协商明确合理付款期限，并设置逾期责任。",
             "方案二：甲方应在收到合法有效发票后 30 日内支付合同款项，逾期按日计息。",
             "方案三：按里程碑分三期付款，验收合格后支付尾款。"]
    labels = ["ContractMind 建议", "参考条文 · 付款约定", "AI 助手"]
    hit = Hit(hit_id=hit_id, rect=(400, 300, 800, 330), level="MEDIUM", risk_type="LONG_PAYMENT_TERM",
              risk_name="付款周期过长", evidence="乙方应在甲方付款前开具增值税专用发票",
              suggestion=texts[0], expanded=True, risk_id=28)
    hit.variants = [{"label": labels[i], "text": texts[i]} for i in range(min(n, 3))]
    return hit


def center_xyxy(rect_xyxy) -> tuple[int, int]:
    """`card_buttons_physical()` 给的是 [x0,y0,x1,y1]。"""
    x0, y0, x1, y1 = rect_xyxy
    return (x0 + x1) // 2, (y0 + y1) // 2


def center_xywh(rect_xywh) -> tuple[int, int]:
    """`variant_row_logical()` 给的是 (x, y, w, h)。"""
    x, y, w, h = rect_xywh
    return int(x + w / 2), int(y + h / 2)


def main() -> int:
    app = QApplication([])
    win = OverlayWindow(FakeDisplay(), exclude_from_capture=False)
    win.resize(1500, 1000)
    win.show()

    hit = mk(3)
    win.set_hits([hit])
    win.toggle_card(hit.hit_id)
    app.processEvents()

    # ① 按下之前：只有 接受/拒绝，不列方案
    pre = win.card_buttons_physical()
    check("① 没按『接受并修订』之前不显示方案行",
          "accept" in pre and not any(k.startswith("variant") for k in pre),
          f"按钮={sorted(pre)}")
    check("① 方案内容这时也拿不到（variants 未展开）", win.variant_rects_physical() == {}, "")

    # ② 按下之后：列出长方形方案行
    win.handle_card_click(*center_xyxy(pre["accept"]))
    app.processEvents()
    check("② 按下后展开方案列表", hit.variants_open)
    post = win.card_buttons_physical()
    rows = [k for k in post if re.fullmatch(r"variant[0-9]+", k)]
    check("② 每个方案一行长方形按钮", rows == ["variant1", "variant2", "variant3"], str(sorted(rows)))
    check("② 按下后不再显示 接受/拒绝（避免重复点）", "accept" not in post, f"按钮={sorted(post)}")
    # 长方形：宽远大于高（不是圆）
    w1 = post["variant1"][2] - post["variant1"][0]
    h1 = post["variant1"][3] - post["variant1"][1]
    check("② 是长方形（宽 > 高）", w1 > h1 * 4, f"{w1}x{h1}")
    check("② 与其他内容块同宽（左右对齐）",
          abs(w1 - (post["suggest"][2] - post["suggest"][0])) <= 2,
          f"方案行 {w1} vs 建议修改块 {post['suggest'][2] - post['suggest'][0]}")
    check("② 有『取消』可返回", "variants_cancel" in post, "")

    # ③ 悬停气泡：全长文本、在卡片外侧、高度随文字量
    b1 = win.variant_bubble_logical(hit, 1)
    card = win._card_rect_logical(hit)
    check("③ 气泡在卡片外侧", b1[0] >= card[0] + card[2] or b1[0] + b1[2] <= card[0],
          f"气泡 x={b1[0]} 卡片 {card[0]}~{card[0] + card[2]}")
    long_hit = mk(3, hit_id="long")
    long_hit.variants[0]["text"] = "很长的方案内容，用来验证气泡高度。" * 12
    win.set_hits([long_hit])
    win.toggle_card(long_hit.hit_id)
    long_hit.variants_open = True
    bl = win.variant_bubble_logical(long_hit, 1)
    fm = QFontMetrics(QFont("Microsoft YaHei", 9))
    cap = 34 + win.BUBBLE_MAX_LINES * fm.lineSpacing() + 26
    check("③ 超长方案的气泡高度受限（不溢出）", bl[3] <= cap + 2, f"{bl[3]} <= {cap}")

    # ④ 点击命中：行、气泡、空白
    for i in (1, 2, 3):
        got = win.variant_at_physical(*center_xywh(win.variant_row_logical(long_hit, i)))
        check(f"④ 点方案{i} 命中方案{i}", got == (long_hit.hit_id, i), str(got))
    win._hover_variant = (long_hit.hit_id, 2)
    bx, by, bw, bh = win.variant_bubble_logical(long_hit, 2)
    check("④ 悬停后点气泡 = 方案2",
          win.variant_at_physical(int(bx + bw / 2), int(by + 10)) == (long_hit.hit_id, 2), "")
    check("④ 点空白不误命中", win.variant_at_physical(20, 20) is None, "")
    fired: list[tuple[str, int]] = []
    win.suggestion_clicked.connect(lambda hid, i: fired.append((hid, i)))
    win.handle_suggest_click(*center_xywh(win.variant_row_logical(long_hit, 3)))
    check("④ 点方案3 会发 suggestion_clicked(hit_id, 3)", fired == [(long_hit.hit_id, 3)], str(fired))

    # ⑤ 只有一个方案：按下也要先**列出**方案（用户要求"起码 2~3 个选项"），
    #    并且同时去请 AI 按修改方向再生成一条；绝不直接替换。
    one = mk(1, hit_id="one")
    win.set_hits([one])
    win.toggle_card(one.hit_id)
    b = win.card_buttons_physical()
    fired_accept: list[tuple[str, str]] = []
    fired_clause: list[str] = []
    win.decision_made.connect(lambda hid, act: fired_accept.append((hid, act)))
    win.clause_requested.connect(lambda hid: fired_clause.append(hid))
    win.handle_card_click(*center_xyxy(b["accept"]))
    check("⑤ 按下『接受并修订』先列出方案，不直接替换",
          one.variants_open and ("one" not in [h for h, _ in fired_accept]),
          f"open={one.variants_open} 替换={fired_accept}")
    check("⑤ 方案不足 2 个时自动请 AI 按方向补一条", "one" in fired_clause, str(fired_clause))

    # ⑥ 取消返回
    hit2 = mk(3, hit_id="c")
    win.set_hits([hit2])
    win.toggle_card(hit2.hit_id)
    win.handle_card_click(*center_xyxy(win.card_buttons_physical()["accept"]))
    post2 = win.card_buttons_physical()
    win.handle_card_click(*center_xyxy(post2["variants_cancel"]))
    check("⑥ 点『取消』回到 接受/拒绝", (not hit2.variants_open) and "accept" in win.card_buttons_physical(), "")

    # ⑦ **关键语义**：ContractMind 给的是"修改方向"（指路），不是能替换进合同的条款。
    #    只有方向、没有可替换条款时，绝不能拿方向去替换原文，而应请 AI 按方向生成条款。
    only_dir = Hit(hit_id="dir", rect=(400, 300, 800, 330), level="MEDIUM", risk_type="LONG_PAYMENT_TERM",
                   risk_name="付款周期过长", evidence="乙方应在甲方付款前开具增值税专用发票",
                   suggestion="结合交付、验收、开票节点协商明确合理付款期限，并设置逾期责任。",
                   expanded=True, risk_id=28)
    only_dir.variants = []                      # 方向 ≠ 可替换条款
    win.set_hits([only_dir])
    win.toggle_card(only_dir.hit_id)
    b3 = win.card_buttons_physical()
    fired_accept2: list[tuple[str, str]] = []
    fired_clause2: list[str] = []
    win.decision_made.connect(lambda hid, act: fired_accept2.append((hid, act)))
    win.clause_requested.connect(lambda hid: fired_clause2.append(hid))
    win.handle_card_click(*center_xyxy(b3["accept"]))
    check("⑦ 只有修改方向时不替换、改为请 AI 按方向生成条款",
          ("dir" not in [h for h, _ in fired_accept2]) and ("dir" in fired_clause2),
          f"替换={fired_accept2} 生成条款={fired_clause2}")
    check("⑦ 列表照样打开（等 AI 条款回来补进方案里）", only_dir.variants_open,
          f"open={only_dir.variants_open}")
    check("⑦ 方案里绝不能出现那句修改方向",
          all(only_dir.suggestion not in (v.get("text") or "") for v in only_dir.variants),
          str([v.get("text") for v in only_dir.variants]))
    # ⑧ 一个方案都没有时（正在等 AI），卡片**不能悄悄退回上一屏**——那正是
    #    "按了按钮却什么都没发生"。必须看得到提示行 + 取消，并且不再出现"接受并修订"。
    b4 = win.card_buttons_physical()
    check("⑧ 等 AI 期间有提示行", "variants_hint" in b4, str(sorted(b4)))
    check("⑧ 等 AI 期间有『取消（返回）』", "variants_cancel" in b4, "")
    check("⑧ 等 AI 期间不再显示『接受并修订』（避免连点）", "accept" not in b4, "")

    win.close()
    failed = [x for x in RESULTS if not x[1]]
    for name, ok, detail in RESULTS:
        print(f" {(OK if ok else NO)} {name}" + (f" — {detail}" if detail else ""))
    print("-" * 72)
    print(f"通过 {len(RESULTS) - len(failed)}/{len(RESULTS)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
