"""风险卡片新功能自检：条款/页码/来源/置信度、潜在影响、展开按钮、正确/误报/修正、询问 AI 助手。

用一个假 display 起真的 OverlayWindow，把卡片画到 QImage 上并做几何/命中/信号三件事的断言：
  ① 收起态够小（弹窗不占屏），展开态按内容增高（参考条文 / AI 回答 / M3 按钮各自加高）；
  ② 画出来的每块都在卡片内（不越界、不重叠到按钮上）；
  ③ 点按钮的坐标 → 命中动作正确（展开/收起/正确/误报/修正/询问 AI/拒绝/接受），
     而且**画与命中用的是同一份几何**（card_layout）；
  ④ 点"正确/误报/修正"会发 feedback_made，点"询问 AI 助手"会发 ask_ai_requested；
  ⑤ 两种态的卡片渲染图落到 storage/qa/card_compact.png / card_expanded.png，便于肉眼核对。

用法：.venv\\Scripts\\python.exe scripts\\qa_card_features.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtGui import QImage, QPainter  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from sentinel.overlay import LEVEL_STYLES, Hit, OverlayWindow  # noqa: E402
from sentinel.overlay import _elide_lines as win_mod_elide_lines  # noqa: E402


class FakeDisplay:
    def scale_at(self, _x, _y):
        return 1.0

    def virtual_bounds(self):
        return 0, 0


def backend_hit(**kw) -> Hit:
    base = dict(
        hit_id="h1", rect=(40, 40, 300, 30), level="MEDIUM",
        risk_type="LONG_PAYMENT_TERM", risk_name="付款周期过长",
        evidence="乙方应在甲方付款前开具增值税专用发票，未开具发票的，甲方有权顺延付款且不承担违约责任。",
        reason="付款周期较长，将显著增加资金占用及回款风险。",
        suggestion="结合交付、验收、开票节点协商明确合理付款期限，并设置逾期责任。",
        page_number=1, potential_impact="可能增加履约、争议处理或赔偿成本；具体影响需结合交易背景确认。",
        clause_number="第二条", category="付款", source_label="企业规则",
        risk_confidence=0.86, risk_id=28, contract_id=8,
    )
    base.update(kw)
    return Hit(**base)


def main() -> int:
    app = QApplication([])
    win = OverlayWindow(FakeDisplay(), exclude_from_capture=False)
    win.resize(1000, 800)
    win.show()
    app.processEvents()

    checks: list[tuple[str, bool, str]] = []

    # ① 高度
    local = Hit(hit_id="l1", rect=(40, 40, 300, 30), level="HIGH", risk_type="X", risk_name="本地规则条",
                evidence="本地命中", reason="r", suggestion="s")
    h_local = win._card_height(local)
    h_back = win._card_height(backend_hit())
    h_exp = win._card_height(backend_hit(expanded=True))
    h_ref = win._card_height(backend_hit(expanded=True, reference_name="付款约定", reference_text="参考条文内容"))
    h_ai = win._card_height(backend_hit(expanded=True, ai_state="done", ai_text="助手回答"))
    checks.append(("① 收起态：后台结论卡片 = CARD_MIN_HEIGHT",
                   h_back == win.CARD_MIN_HEIGHT, f"{h_back} == {win.CARD_MIN_HEIGHT}"))
    checks.append(("① 收起态：本地结论卡片更矮（没有反馈按钮排）",
                   h_local == win.CARD_MIN_HEIGHT_NO_FEEDBACK and h_local < h_back,
                   f"{h_local} < {h_back}"))
    checks.append(("① 展开态变高", h_exp > h_back, f"{h_exp} > {h_back}"))
    checks.append(("① 有参考条文再加高", h_ref > h_exp, f"{h_ref} > {h_exp}"))
    checks.append(("① 有 AI 回答再加高", h_ai > h_exp, f"{h_ai} > {h_exp}"))
    checks.append(("① 卡片宽度不变", win.CARD_WIDTH == 268, str(win.CARD_WIDTH)))
    checks.append(("① 常量与行表算式一致（防漂移）",
                   win.CARD_MIN_HEIGHT == win._card_height(backend_hit())
                   and win.CARD_MIN_HEIGHT_NO_FEEDBACK == win._card_height(local),
                   f"{win.CARD_MIN_HEIGHT}/{win.CARD_MIN_HEIGHT_NO_FEEDBACK}"))

    # ①b 长文本：给够行数、各块不重叠、不越出卡片（"展开被裁掉半句"就是这里坏过）
    from PySide6.QtGui import QFontMetrics  # noqa: E402

    line_h = QFontMetrics(__import__("PySide6.QtGui", fromlist=["QFont"]).QFont("Microsoft YaHei", 8)).lineSpacing()
    long_text = "很长的风险说明文字，用来验证多行渲染不会被裁掉半句。" * 6
    long_hit = backend_hit(expanded=True, potential_impact=long_text, suggestion=long_text,
                           reference_text=long_text, ai_state="done", ai_text=long_text)
    h_long = win._card_height(long_hit)
    # 几何用"合成矩形"算：与卡片当前是否打开无关，纯测布局数学
    g_long = win.card_layout(long_hit, (0, 0, win.CARD_WIDTH, h_long))
    secs = [g_long[k] for k in ("potential", "suggest", "reference", "ai") if k in g_long]
    need = win.SECTION_LABEL_H + win.SECTION_MAX_LINES * line_h
    checks.append(("①b 长文本每块给足行数", all(s[3] >= need for s in secs),
                   f"块高={[s[3] for s in secs]} >= {need}"))
    checks.append(("①b 长文本各块互不重叠",
                   all(a[1] + a[3] <= b[1] for a, b in zip(secs, secs[1:])),
                   "顺序排列"))
    checks.append(("①b 长文本不压到按钮", secs[-1][1] + secs[-1][3] <= g_long["main"][1],
                   f"{secs[-1][1] + secs[-1][3]} <= {g_long['main'][1]}"))
    checks.append(("①b 所有内容都在卡片框内（含按钮排）",
                   g_long["m3"][1] + g_long["m3"][3] <= h_long - win.CARD_PAD + 1,
                   f"{g_long['m3'][1] + g_long['m3'][3]} <= {h_long - win.CARD_PAD}"))
    checks.append(("①b 卡片高度随内容增长", h_long > h_exp + 60, f"{h_long} >> {h_exp}"))

    # ①c 多行收尾：长文本必须被裁到 max_lines 行内（画出来才不会溢出被切）
    from PySide6.QtGui import QImage as _QI, QPainter as _QP  # noqa: E402

    img_probe = _QI(win.CARD_WIDTH, 200, _QI.Format_ARGB32)
    pp = _QP(img_probe)
    try:
        pp.setFont(__import__("PySide6.QtGui", fromlist=["QFont"]).QFont("Microsoft YaHei", 8))
        clipped = win_mod_elide_lines(pp, long_text, 248, 2)
        fm2 = pp.fontMetrics()
        wrapped = fm2.boundingRect(0, 0, 248, 10000, int(__import__("PySide6.QtCore", fromlist=["Qt"]).Qt.TextWordWrap), clipped).height()
        checks.append(("①c 长文本被收尾到 2 行内且带省略号",
                       clipped.endswith("…") and wrapped <= 2 * fm2.lineSpacing() + 1,
                       f"{len(clipped)}/{len(long_text)} 字，高 {wrapped}px"))
    finally:
        pp.end()

    # ② 几何都在卡内（注意：必须先 set_hits + toggle_card 打开卡片，几何才有意义）
    hit = backend_hit()
    win.set_hits([hit])
    win.toggle_card(hit.hit_id)
    app.processEvents()
    rect = win._card_rect_logical(hit)
    g = win.card_layout(hit, rect)
    cx, cy, cw, ch = rect
    inside = all(cx <= bx and by >= cy and bx + bw <= cx + cw and by + bh <= cy + ch
                 for bx, by, bw, bh in (g[k] for k in ("title", "meta", "evidence", "feedback", "main")))
    checks.append(("② 各块都在卡片范围内", inside, "全部在框内"))
    fb_y = g["feedback"][1]
    main_y = g["main"][1]
    checks.append(("② 主按钮排（上）与反馈排（下）不重叠",
                   main_y + g["main"][3] <= fb_y,
                   f"main底={main_y + g['main'][3]} <= feedback顶={fb_y}"))
    exp_hit = backend_hit(expanded=True, reference_name="付款约定", reference_text="参考条文")
    g_exp = win.card_layout(exp_hit, win._card_rect_logical(exp_hit))
    checks.append(("② 展开区不压到按钮", g_exp["potential"][1] + g_exp["potential"][3] <= g_exp["feedback"][1],
                   f"potential底={g_exp['potential'][1] + g_exp['potential'][3]} "
                   f"<= feedback顶={g_exp['feedback'][1]}"))

    # ③④ 命中与信号
    fired: list[tuple[str, str]] = []
    win.feedback_made.connect(lambda hid, kind: fired.append(("fb", kind)))
    win.ask_ai_requested.connect(lambda hid: fired.append(("ai", hid)))

    def center(key):
        bx, by, bw, bh = g[key]
        return int(bx + bw / 2), int(by + bh / 2)

    m = g["main"]
    half = (m[2] - 8) // 2
    expand_pt = (int(m[0] + half / 2), int(m[1] + m[3] / 2))
    ask_pt = (int(m[0] + half + 8 + half / 2), int(m[1] + m[3] / 2))
    f = g["feedback"]
    third = (f[2] - 12) // 3
    correct_pt = (int(f[0] + third / 2), int(f[1] + f[3] / 2))
    wrong_pt = (int(f[0] + third + 6 + third / 2), int(f[1] + f[3] / 2))
    fix_pt = (int(f[0] + (third + 6) * 2 + third / 2), int(f[1] + f[3] / 2))

    checks.append(("③ 收起态点主按钮左半 = 展开", win.card_action_at(*expand_pt) == "expand",
                   str(win.card_action_at(*expand_pt))))
    checks.append(("③ 点主按钮右半 = 询问 AI", win.card_action_at(*ask_pt) == "ask_ai",
                   str(win.card_action_at(*ask_pt))))
    checks.append(("③ 点反馈排左 = 正确", win.card_action_at(*correct_pt) == "fb_correct",
                   str(win.card_action_at(*correct_pt))))
    checks.append(("③ 点反馈排中 = 误报", win.card_action_at(*wrong_pt) == "fb_wrong",
                   str(win.card_action_at(*wrong_pt))))
    checks.append(("③ 点反馈排右 = 修正", win.card_action_at(*fix_pt) == "fb_fix",
                   str(win.card_action_at(*fix_pt))))

    win.handle_card_click(*correct_pt)
    checks.append(("④ 点正确会发 feedback_made", ("fb", "correct") in fired and bool(hit.fb_note),
                   f"{fired[-1] if fired else None} note={hit.fb_note!r}"))
    win.handle_card_click(*wrong_pt)
    checks.append(("④ 点误报会发 feedback_made(wrong)", ("fb", "wrong") in fired, str(fired[-1])))
    win.handle_card_click(*ask_pt)
    checks.append(("④ 点询问 AI 会发 ask_ai_requested 且状态=asking",
                   ("ai", hit.hit_id) in fired and hit.ai_state == "asking", str(fired[-1])))

    # 展开态：M3 按钮命中
    hit2 = backend_hit(hit_id="h2", expanded=True)
    win.set_hits([hit2])
    win.toggle_card(hit2.hit_id)
    app.processEvents()
    rect2 = win._card_rect_logical(hit2)
    g2 = win.card_layout(hit2, rect2)
    m3 = g2["m3"]
    half3 = (m3[2] - 8) // 2
    reject_pt = (int(m3[0] + half3 / 2), int(m3[1] + m3[3] / 2))
    accept_pt = (int(m3[0] + half3 + 8 + half3 / 2), int(m3[1] + m3[3] / 2))
    checks.append(("③ 展开态点左 = 拒绝", win.card_action_at(*reject_pt) == "reject",
                   str(win.card_action_at(*reject_pt))))
    checks.append(("③ 展开态点右 = 接受并修订", win.card_action_at(*accept_pt) == "accept",
                   str(win.card_action_at(*accept_pt))))

    # ⑤ 渲染落图
    out = ROOT / "storage" / "qa"
    out.mkdir(parents=True, exist_ok=True)
    rendered = []
    for name, h in (("card_compact.png", backend_hit()),
                    ("card_expanded.png", backend_hit(expanded=True, reference_name="付款约定",
                                                      reference_text="甲方应在验收合格并收到合法有效发票后30日内支付。",
                                                      ai_state="done",
                                                      ai_text="该条命中企业规则 LONG_PAYMENT_TERM：付款周期偏长会放大回款风险。"))):
        w, hh = win.CARD_WIDTH, win._card_height(h)
        img = QImage(w, hh, QImage.Format_ARGB32)
        img.fill(0xFFFFFFFF)
        p = QPainter(img)
        try:
            win._draw_card(p, h, LEVEL_STYLES.get(h.level, LEVEL_STYLES["MEDIUM"]), (0, 0, w, hh))
            ok = True
            err = "绘制正常"
        except Exception as exc:                    # noqa: BLE001
            ok, err = False, f"{type(exc).__name__}: {exc}"
        finally:
            p.end()
        if not img.isNull():
            img.save(str(out / name))
            rendered.append(name)
        checks.append((f"⑤ 渲染 {name}", ok, err))

    win.close()
    failed = 0
    for name, ok, extra in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name} — {extra}")
        failed += 0 if ok else 1
    print(f"\n通过 {len(checks) - failed}/{len(checks)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
