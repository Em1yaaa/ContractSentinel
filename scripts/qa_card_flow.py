"""右键弹窗交互的自动化验收：右键框 → 弹卡 → 左键点卡展开 → 点按钮。

我看不到屏幕，所以每一步都靠 `--qa-state` 落盘的覆盖层状态来判定。

用法（先另开一个窗口把组件跑起来）：
  .venv\\Scripts\\python.exe scripts\\demo_overlay.py --pin-title 示例合同 --allow-capture --any-fg ^
      --qa-state storage/qa/overlay_state.json --seconds 120
  .venv\\Scripts\\python.exe scripts\\qa_card_flow.py
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

PY = str(ROOT / ".venv" / "Scripts" / "python.exe")
STATE = ROOT / "storage" / "qa" / "overlay_state.json"
HITS = ROOT / "storage" / "qa" / "last_hits.json"


def state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def hits() -> list[dict]:
    for name in ("last_follow.json", "last_hits.json"):
        path = ROOT / "storage" / "qa" / name
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("hits"):
                return data["hits"]
        except Exception:
            continue
    return []


def click(x: int, y: int, right: bool = False) -> None:
    args = [PY, "-X", "utf8", str(ROOT / "scripts" / "click_at.py"), "--x", str(x), "--y", str(y)]
    args.append("--right" if right else "--left")
    subprocess.run(args, cwd=str(ROOT), capture_output=True, text=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--index", type=int, default=-1, help="右键第几条（默认挑最高等级那条）")
    parser.add_argument("--wait", type=float, default=6.0)
    args = parser.parse_args()

    ok = True

    def check(name: str, passed: bool, detail: str = "") -> None:
        nonlocal ok
        ok = ok and passed
        print(f"{'OK ' if passed else '!! '}{name}{('  ' + detail) if detail else ''}")

    # 用组件**当前真正画着**的框（overlay_state.json），不要用 last_hits.json：
    # 后者只在"重新分析"时写，可能属于另一个窗口/上一轮，会和当前状态不同步。
    items = (state().get("hits") or hits())
    # 防"陈旧状态"：状态文件可能是**上一个**实例留下的，看着像最新、其实组件现在是 0 条。
    # 实测踩过：用陈旧框去点，结果误判成"右键不起作用"。
    age = time.time() - float(state().get("ts") or 0)
    if not items or age > 15:
        print(f"[fail] 组件当前没有可用标注（状态文件 {age:.0f} 秒前的，命中 {len(items)} 条）。"
              f"确认目标窗口**可见**且组件在跑，再跑本脚本。")
        return 2
    if not items:
        print("[fail] 还没有标注（先让组件分析了至少一轮）")
        return 2
    idx = args.index if args.index >= 0 else 0
    idx = min(idx, len(items) - 1)
    rect = items[idx]["rect"]
    cx, cy = (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2
    print(f"目标条款：{items[idx]['risk_name']} 框={rect} → 右键点 ({cx},{cy})")

    # ① 右键框 → 应弹出卡片
    click(cx, cy, right=True)
    time.sleep(args.wait)
    st = state()
    check("右键后弹出提示卡", bool(st.get("card_hit_id")), f"card={st.get('card_hit_id')}")

    # ② 右键同一框 → 应收起
    click(cx, cy, right=True)
    time.sleep(2.5)
    check("右键同一框收起卡片", not state().get("card_hit_id"))

    # ③ 再打开，然后左键点别处 → 应收起
    click(cx, cy, right=True)
    time.sleep(2.5)
    opened = bool(state().get("card_hit_id"))
    click(200, 200, right=False)
    time.sleep(2.5)
    check("左键点别处收起卡片", opened and not state().get("card_hit_id"))

    # ④ 再打开，把鼠标移到卡片上：应取消鼠标穿透（这样卡片才点得动）
    click(cx, cy, right=True)
    time.sleep(2.5)
    real = state().get("card_rect")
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
        check("取到卡片真实矩形", False, "状态里没有 card_rect")

    # ⑥ 鼠标移开 → 必须恢复穿透（这条是防"整屏点不动"的保险）
    click(200, 200, right=False)
    time.sleep(2.0)
    check("鼠标移开后恢复穿透", state().get("click_through") is True,
          f"click_through={state().get('click_through')}")

    print("\n结论：" + ("全部通过 ✓" if ok else "有未通过项 ✗"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
