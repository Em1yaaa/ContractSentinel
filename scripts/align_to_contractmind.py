"""把我们的风险类型名对齐到 ContractMind 的 canonical 定义（对方为准）。

原则（用户 2026-10 明确）：ContractMind 是唯一事实来源，本项目的标准、规则、评分、
类型命名一律以 ContractMind 为准；本项目只是它的一个组件。

跑一次即可；重复跑不会产生变化（已对齐则输出 0 处改动）。
"""

from __future__ import annotations

import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
TAX = ROOT / "sentinel" / "taxonomy.py"

# 以 ContractMind backend/app/risk_engine/taxonomy.py::CANONICAL_RISK_NAMES 为准
FIXES = {
    "缺少争议解决条款": "争议解决条款缺失",
    "缺少不可抗力条款": "不可抗力条款缺失",
    "缺少责任上限": "责任上限条款缺失",
    "保密范围期限与例外边界过宽": "保密范围、期限与例外边界过宽",
}


def main() -> int:
    text = TAX.read_text(encoding="utf-8")
    changed = 0
    for old, new in FIXES.items():
        # 长名字先替换，避免"保密范围期限…"被别的规则误伤
        if old in text:
            changed += text.count(old)
            text = text.replace(old, new)
    if changed:
        TAX.write_text(text, encoding="utf-8")
    print(f"已按 ContractMind 对齐：{changed} 处类型名改动")
    for old, new in FIXES.items():
        print(f"  {old} → {new}")

    doc = ROOT / "docs" / "13-以ContractMind为准.md"
    if not doc.exists():
        doc.write_text(
            "# 13 · 以 ContractMind 为准（对齐原则）\n\n"
            "> **原则**：ContractMind 是唯一事实来源。本项目的风险类型、评分口径、规则库、\n"
            "> 字段命名、接口契约一律**向 ContractMind 对齐**；本项目只是它的一个组件。\n"
            "> 本地内置的规则/类型定义仅作离线兜底，一旦与对方冲突，以对方为准。\n\n"
            "## 对齐核对工具\n\n"
            "```powershell\n"
            ".venv\\Scripts\\python.exe scripts\\check_contractmind_fit.py\n"
            "```\n\n"
            "它只读对方的 `backend/app/risk_engine/*`，不改动对方任何文件，核对三项：\n"
            "① 14 类 canonical 风险类型（含中文名）；② 评分权重与封顶；③ 同步端点是否存在。\n\n"
            "## 本轮已对齐\n\n"
            "| 类型 | ContractMind（为准） | 本项目（修改前） |\n"
            "|---|---|---|\n"
            "| MISSING_DISPUTE_RESOLUTION | 争议解决条款缺失 | 缺少争议解决条款 |\n"
            "| MISSING_FORCE_MAJEURE | 不可抗力条款缺失 | 缺少不可抗力条款 |\n"
            "| MISSING_LIABILITY_CAP | 责任上限条款缺失 | 缺少责任上限 |\n"
            "| OVERBROAD_CONFIDENTIALITY | 保密范围、期限与例外边界过宽 | 保密范围期限与例外边界过宽 |\n\n"
            "对方常量名为 `CANONICAL_RISK_NAMES`（不是 `RISK_TYPES`）、别名在 `RISK_TYPE_ALIASES` /\n"
            "`RISK_NAME_ALIASES`、聚合类 `AGGREGATE_RISK_TYPES`、系统性失衡 `SYSTEMIC_IMBALANCE_TYPES`。\n"
            "评分在 `risk_engine/scoring.py`（单条封顶 20 已核对一致；总分封顶常量名待确认）。\n",
            encoding="utf-8",
        )
        print(f"已写入 {doc.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
