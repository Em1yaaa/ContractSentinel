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
    ("ControlCenter 集成（线程→GUI）", ["scripts/qa_control_center_cm.py"]),
    ("提示卡参考条文渲染", ["scripts/qa_card_reference.py"]),
    ("同步链路端到端（本地 mock 服务端）", ["scripts/qa_client_contract.py"]),
    ("同步链路离线安全", ["scripts/qa_sync_live.py"]),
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
