"""一次性补丁：把"卡片可点"从 WS_EX_TRANSPARENT 开关改成全局鼠标钩子派发。

背景：覆盖层是全屏窗口，而 WS_EX_TRANSPARENT 是**窗口级**属性——状态一卡，
整屏点击都会被覆盖层吃掉（用户那边就是"WPS 点不动了"）。
改完之后覆盖层**永远保持鼠标穿透**：挡不住任何程序，卡片按钮又必定点得到。

跑一次即可，重复跑不会重复插入（有断言保护）。
"""

from __future__ import annotations

import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
overlay = ROOT / "sentinel" / "overlay.py"
demo = ROOT / "scripts" / "demo_overlay.py"

METHODS = '''    def card_action_at(self, x_phys: int, y_phys: int) -> str | None:
        """点在卡片的哪个部位：expand / body / accept / reject / undo；不在卡上返回 None。

        坐标是**屏幕物理像素**（全局鼠标钩子给的就是物理像素）。
        """
        hit = next((h for h in self.hits if h.hit_id == self._card_hit_id), None)
        if hit is None:
            return None
        s = self._scale_at(x_phys, y_phys) or 1.0
        vl, vt = self.display.virtual_bounds()[0], self.display.virtual_bounds()[1]
        lx, ly = (x_phys - vl) / s, (y_phys - vt) / s
        pt = QPoint(int(lx), int(ly))
        cx, cy, cw, ch = self._card_rect_logical(hit)
        if not QRectF(cx - 4, cy - 4, cw + 8, ch + 8).contains(pt):
            return None
        if not hit.expanded:
            return "expand"
        btn_y, btn_h = cy + ch - 34, 26
        if hit.decision == "accept":
            whole = QRectF(cx + 10, btn_y, cw - 20, btn_h)
            return "undo" if (hit.revision_undoable and whole.contains(pt)) else "body"
        if hit.decision == "reject":
            return "body"
        btn_w = (cw - 20 - 8) // 2
        if QRectF(cx + 10 + btn_w + 8, btn_y, btn_w, btn_h).contains(pt):
            return "accept"
        if QRectF(cx + 10, btn_y, btn_w, btn_h).contains(pt):
            return "reject"
        return "body"

    def handle_card_click(self, x_phys: int, y_phys: int) -> bool:
        """处理"点在卡片上"的左键；返回 True 表示这次点击被我们消费掉（要吞掉）。"""
        action = self.card_action_at(x_phys, y_phys)
        if action is None:
            return False
        hit = next((h for h in self.hits if h.hit_id == self._card_hit_id), None)
        if hit is None:
            return False
        if action in ("expand", "body"):
            self.toggle_expand(hit.hit_id)
            if action == "expand":
                self.hit_activated.emit(hit.hit_id)
        elif action in ("accept", "reject"):
            hit.decision = action
            self.decision_made.emit(hit.hit_id, action)
        elif action == "undo":
            hit.decision = None
            self.decision_made.emit(hit.hit_id, "undo")
        self.update()
        return True

    def dismiss_card_unless_inside(self, x: int, y: int) -> bool:'''


def main() -> int:
    t = overlay.read_text(encoding="utf-8")
    changed = 0

    anchor = "    def dismiss_card_unless_inside(self, x: int, y: int) -> bool:"
    if "def handle_card_click" not in t:
        assert anchor in t
        t = t.replace(anchor, METHODS, 1)
        changed += 1

    old = """        visible = [self._card_rect_logical(h) for h in self.hits if h.hit_id == self._card_hit_id]
        self._interactive_rects = visible
        over_card = any(
            x <= pos.x() <= x + w and y <= pos.y() <= y + h for (x, y, w, h) in visible
        )
        self._set_click_through(not over_card)"""
    new = """        # 卡片只负责"显示"；点击由全局鼠标钩子派发（handle_card_click）。
        # 所以覆盖层**始终穿透**：既挡不住 WPS，也不会有"状态卡住=整屏点不动"。
        self._interactive_rects = [self._card_rect_logical(h)
                                   for h in self.hits if h.hit_id == self._card_hit_id]
        self._set_click_through(True)"""
    if old in t:
        t = t.replace(old, new, 1)
        changed += 1
    overlay.write_text(t, encoding="utf-8")

    s = demo.read_text(encoding="utf-8")
    old2 = """    def on_left_down(x: int, y: int) -> bool:
        if app.window.dismiss_card_unless_inside(x, y):
            print("[left-click] 收起提示卡", flush=True)
        return False                           # 左键一律放行，照常落到 WPS 上"""
    new2 = """    def on_left_down(x: int, y: int) -> bool:
        # ① 点在卡片上 → 我们自己处理（展开/收起/接受/拒绝），并吞掉这次点击
        if app.window.handle_card_click(x, y):
            print(f"[card-click] 卡片交互 @({x},{y})", flush=True)
            return True
        # ② 其它地方 → 收起卡片，点击照常落到 WPS 上
        if app.window.dismiss_card_unless_inside(x, y):
            print("[left-click] 收起提示卡", flush=True)
        return False"""
    if old2 in s:
        s = s.replace(old2, new2, 1)
        changed += 1
    demo.write_text(s, encoding="utf-8")

    print(f"补丁完成，改动 {changed} 处")
    return 0 if changed else 1


if __name__ == "__main__":
    raise SystemExit(main())
