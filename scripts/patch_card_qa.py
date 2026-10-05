"""补丁：把卡片真实矩形暴露给 QA，并据此修正验收脚本。"""

from __future__ import annotations

import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
overlay = ROOT / "sentinel" / "overlay.py"
demo = ROOT / "scripts" / "demo_overlay.py"
flow = ROOT / "scripts" / "qa_card_flow.py"

METHOD = '''    def card_rect_physical(self) -> tuple[int, int, int, int] | None:
        """当前卡片的**屏幕物理矩形**（供 QA / 调试；没有卡片时返回 None）。"""
        hit = next((h for h in self.hits if h.hit_id == self._card_hit_id), None)
        if hit is None:
            return None
        x, y, w, h = self._card_rect_logical(hit)
        if w <= 0 or x < -1000:
            return None
        s = self._scale_at(0, 0) or 1.0
        vl, vt = self.display.virtual_bounds()[0], self.display.virtual_bounds()[1]
        return (int(vl + x * s), int(vt + y * s), int(vl + (x + w) * s), int(vt + (y + h) * s))

    def card_hit_id(self) -> str | None:'''

changed = 0

t = overlay.read_text(encoding="utf-8")
if "def card_rect_physical" not in t:
    t = t.replace("    def card_hit_id(self) -> str | None:", METHOD, 1)
    overlay.write_text(t, encoding="utf-8")
    changed += 1

s = demo.read_text(encoding="utf-8")
if '"card_rect"' not in s:
    s = s.replace('                    "card_hit_id": w.card_hit_id(),',
                  '                    "card_hit_id": w.card_hit_id(),\n'
                  '                    "card_rect": (list(w.card_rect_physical()) if w.card_rect_physical() else None),', 1)
    demo.write_text(s, encoding="utf-8")
    changed += 1

f = flow.read_text(encoding="utf-8")
f = f.replace('''    cr = card_rect()
    if cr:
        card_cx, card_cy = cr[0] + 190, cr[1] + 30     # 卡片右上方（避开按钮）
        click(card_cx, card_cy, right=False)          # 先把光标移过去（左键会点，但点在卡上不收起）
        time.sleep(1.5)
        st = state()
        check("鼠标在卡片上时取消穿透（卡片可点）", st.get("click_through") is False,
              f"click_through={st.get('click_through')}")
        # ⑤ 点在卡片上应展开
        click(card_cx, card_cy, right=False)
        time.sleep(1.5)
        st = state()
        expanded = any(h.get("expanded") for h in st.get("hits", []))
        check("左键点卡片 → 展开", expanded)
    else:
        check("取到卡片位置", False, "状态里没有 card_hit_id")''',
'''    real = state().get("card_rect")
    if real:
        card_cx, card_cy = real[0] + 60, real[1] + 40      # 卡片内、按钮以上的"卡身"区域
        click(card_cx, card_cy, right=False)
        time.sleep(1.5)
        st = state()
        check("覆盖层始终穿透（不会挡 WPS）", st.get("click_through") is True,
              f"click_through={st.get('click_through')}")
        expanded = any(h.get("expanded") for h in st.get("hits", []))
        check("左键点卡身 → 展开", expanded, f"卡片矩形={real}")
    else:
        check("取到卡片真实矩形", False, "状态里没有 card_rect")''', 1)
f = f.replace('''def card_rect() -> tuple[int, int, int, int] | None:
    """卡片矩形（屏幕物理像素）：由"当前开卡的那条框"推算，和覆盖层算法保持一致。"""
    st = state()
    card_id = st.get("card_hit_id")
    if not card_id:
        return None
    for h in st.get("hits", []):
        if h["hit_id"] == card_id:
            x0, y0, x1, y1 = h["rect"]
            return (x1, y0, x1, y1)          # 只用来算中心点，真实宽高由覆盖层决定
    return None


''', '', 1)
flow.write_text(f, encoding="utf-8")
print(f"补丁完成，改动 {changed} 处（QA 脚本已同步）")
