"""导出设置面板与悬浮球的预览图（供人眼确认视觉，不参与功能）。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication  # noqa: E402

from sentinel.control import ControlPanel, FloatingIcon  # noqa: E402

STATE = {
    "annotations_visible": True,
    "hover_cards": True,
    "border_alpha": 110,
    "border_width": 1.0,
    "hover_grace_ms": 550,
    "hover_pad_y": 14,
    "include_images": False,
    "poll_interval_ms": 400,
    "hotkey": "Ctrl+Alt+H",
}

DETAIL = ("规则：contractmind · 42 条 · 8f3a2c19　理由/建议来源：ContractMind\n"
          "标准条款库：17 条（修改建议的参考条文）\n"
          "待回传：5 条　合同档案：7 份\n"
          "服务端：合同 12（完成 9）· 风险 34 项 · 均分 41.2　模型 qwen2.5-7b")


def main() -> int:
    app = QApplication([])
    out = ROOT / "storage" / "qa"
    out.mkdir(parents=True, exist_ok=True)

    panel = ControlPanel(STATE, STATE["hotkey"])
    panel.show()
    app.processEvents()
    panel.set_contractmind_status("已连接", DETAIL, "ok")
    app.processEvents()
    panel.grab().save(str(out / "panel_cm.png"))
    print(f"面板 {panel.width()}x{panel.height()} → {out / 'panel_cm.png'}")

    icon = FloatingIcon(enabled=True, exclude_from_capture=False)
    icon.show()
    app.processEvents()
    icon.set_badge(3, "高 2 / 中 1")
    icon.set_sync_badge(5, "ok", "ContractMind 已连接 · 5 条决策待回传")
    app.processEvents()
    icon.grab().save(str(out / "icon_badges.png"))
    print(f"悬浮球 {icon.width()}x{icon.height()} → {out / 'icon_badges.png'}")

    panel.close()
    icon.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
