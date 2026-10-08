"""ContractMind 对齐自检一键跑：标准条款、参考条文、面板、悬浮球角标、同步链路、接口对照。

全部脚本都在**不改 ContractMind 任何文件**的前提下运行（只读源码 + 只调公开 HTTP 接口）。
后端没起时同步链路那一步会打印「未连接」并以成功退出——组件离线照常工作。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable

STEPS: list[tuple[str, list[str]]] = [
    ("接口/类型/评分对照", ["scripts/check_contractmind_fit.py"]),
    ("评分口径差分（对跑对方打分器）", ["scripts/qa_scoring_parity.py"]),
    ("功能台账完整性（页面/路由逐项）", ["scripts/qa_feature_inventory.py", "--write"]),
    ("taxonomy 对齐（理由/建议/别名）", ["scripts/qa_taxonomy_alignment.py"]),
    ("等级解析（高/中/低）", ["scripts/qa_levels.py"]),
    ("标准条款库映射", ["scripts/qa_standards.py"]),
    ("结论带参考条文", ["scripts/qa_finding_reference.py"]),
    ("同步链路只有一处实现", ["scripts/qa_sync_single_source.py"]),
    ("设置面板 ContractMind 一节", ["scripts/qa_panel_cm.py"]),
    ("面板布局（重叠/越界/裁字）", ["scripts/qa_panel_layout.py"]),
    ("面板跨父级重叠（渲染会不会压在一起）", ["scripts/qa_panel_overlap.py"]),
    ("面板摆放（左右择边/不越界/不压球）", ["scripts/qa_panel_placement.py"]),
    ("面板视觉规范（颜色/字号/圆角 token）", ["scripts/qa_panel_style.py"]),
    ("ControlCenter 集成（线程→GUI）", ["scripts/qa_control_center_cm.py"]),
    ("提示卡参考条文渲染", ["scripts/qa_card_reference.py"]),
    ("提示卡新功能（条款/置信度/反馈/询问AI/展开）", ["scripts/qa_card_features.py"]),
    ("建议修改方案（圈1/2/3 + 悬停气泡 + 点击替换）", ["scripts/qa_suggest_bubble.py"]),
    ("改写后重新定位（丢旧框/跳冷却/归属不变）", ["scripts/qa_relocate_after_edit.py"]),
    ("立即重新框选快捷键 + 提速参数", ["scripts/qa_rescan_hotkey.py"]),
    ("缺少条款红提示（位置/时机/去重）", ["scripts/qa_missing_toast.py"]),
    ("同步链路端到端（本地 mock 服务端）", ["scripts/qa_client_contract.py"]),
    ("同步链路离线安全", ["scripts/qa_sync_live.py"]),
    ("合同页对齐（就着系统来）", ["scripts/qa_system_page.py"]),
    ("按正文认领合同（指纹对不上也跟系统走）", ["scripts/qa_system_match.py"]),
    ("框选定位准确度（跨行/多栏/离屏）", ["scripts/qa_locate.py"]),
]


def main() -> int:
    print("=" * 60)
    print("  ContractSentinel × ContractMind 对齐自检")
    print("=" * 60)
    failed = 0
    for name, argv in STEPS:
        print(f"\n---- {name} ----", flush=True)
        proc = subprocess.run([PY, "-X", "utf8", *argv], cwd=str(ROOT),
                              capture_output=True, text=True, encoding="utf-8", errors="replace")
        tail = [ln for ln in (proc.stdout or "").strip().splitlines() if ln.strip()]
        for line in tail[-6:]:
            print("   ", line)
        if proc.returncode != 0:
            failed += 1
            print(f"    ✗ 退出码 {proc.returncode}")
            for line in (proc.stderr or "").strip().splitlines()[-8:]:
                print("    stderr:", line)
        else:
            print("    ✓")
    print("\n" + "=" * 60)
    print(f"  {'全部通过 ✓' if failed == 0 else f'{failed} 项未通过 ✗'}")
    print("=" * 60)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
