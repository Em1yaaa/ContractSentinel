"""标准条款库接入自检：ContractMind 的 17 条标准条款 → 组件里"修改建议的参考条文"。

断言的是**映射关系本身**（这是 ContractMind 词汇体系与我们的风险类型之间的桥），
不是模糊效果：哪一类风险应该引用哪一条标准条款，写死在期望表里；
两类"整体失衡"是整份合同的判断、不该挂到某一条具体条文上，期望就是「无参考」。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sentinel import standards, taxonomy  # noqa: E402

# 风险类型 → 期望引用的标准条款 code（None = 期望不给参考）
EXPECTED = {
    "LONG_PAYMENT_TERM": "STD_PAYMENT",
    "SUBJECTIVE_ACCEPTANCE": "STD_ACCEPTANCE",
    "EXCESSIVE_LIQUIDATED_DAMAGES": "STD_LIABILITY",
    "UNLIMITED_LIABILITY": "STD_CAP",
    "ASYMMETRIC_LIABILITY": "STD_LIABILITY",
    "UNILATERAL_TERMINATION": "STD_TERMINATION",
    "UNILATERAL_MODIFICATION": "STD_CHANGE",
    "OVERBROAD_IP_OWNERSHIP": "STD_IP",
    "OVERBROAD_CONFIDENTIALITY": "STD_CONFIDENTIAL",
    "MISSING_DISPUTE_RESOLUTION": "STD_DISPUTE",
    "MISSING_LIABILITY_CAP": "STD_CAP",
    "MISSING_FORCE_MAJEURE": "STD_FORCE",
    "RIGHTS_OBLIGATIONS_IMBALANCE": None,   # 整份合同的判断，不挂具体条文
    "OVERALL_IMBALANCE": None,
}


def main() -> int:
    checks: list[tuple[str, bool, str]] = []

    # 0. 索引可用
    checks.append(("标准条款索引已就绪", standards.count() > 0, standards.status_text()))

    # 1. 逐类型映射
    for risk_type, want in EXPECTED.items():
        name = taxonomy.risk_name_of(risk_type)
        marks = list(taxonomy.evidence_signals_for(risk_type))
        got = standards.reference_for(risk_type, name, marks, "")
        got_code = got[2] if got else None
        shown = f"{got[2]} {got[0]}" if got else "（无参考）"
        checks.append((f"{risk_type} → {want or '无参考'}", got_code == want, f"实际 {shown}"))

    # 2. 参考条文正文非空且不是占位符
    got = standards.reference_for("MISSING_FORCE_MAJEURE", "不可抗力条款缺失", [], "")
    ok = bool(got and len(got[1]) >= 8)
    checks.append(("参考条文正文可用", ok, (got[1][:40] if got else "None")))

    # 3. 宁缺勿错：空查询、无锚点命中都不给参考
    empty = standards.reference_for("", "", [], "")
    noise = standards.reference_for("SOME_UNKNOWN_TYPE", "完全无关的说法", ["的"], "")
    checks.append(("空/无关查询不给参考", empty is None and noise is None, f"empty={empty} noise={noise}"))

    # 4. 标准条款字段名与对方模型一致
    items = standards.load_index()
    first = items[0]
    fields_ok = all(hasattr(first, f) for f in
                    ("code", "name", "clause_category", "keywords", "contract_type", "standard_text"))
    checks.append(("字段对齐对方 StandardClause", fields_ok, f"{first.code} / {first.name}"))

    failed = 0
    for name, ok, extra in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name} — {extra}")
        failed += 0 if ok else 1
    print(f"\n通过 {len(checks) - failed}/{len(checks)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
