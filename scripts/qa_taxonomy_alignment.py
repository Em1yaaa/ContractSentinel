"""taxonomy 对齐自检（目标项 ③）：理由与建议文字必须以 ContractMind 为准。

对方 `risk_engine/taxonomy.py` 里有 8 张表，`sync_taxonomy.py` 只读导出到
`storage/contractmind_taxonomy.json`。组件运行时的取值函数（`reason_for` / `suggestion_for` /
`evidence_signals_for` / `canonical_risk_type` / `risk_name_of`）都必须以这份快照为准。

这里钉四件事：

  1. **覆盖优先**：对方给了 overrides 的风险类型，取到的文字必须与对方**逐字节相同**；
  2. **兜底正确**：对方没给的类型，才用我们自己的文案，且绝不能串到别的类型的 override 上；
  3. **端到端**：真跑一遍文档级筛选，清单里每一条的 reason/suggestion 必须等于对方文字；
  4. **快照不陈旧**：快照记录的源码指纹 == 对方 `taxonomy.py` 现在的指纹，
     对不上就说明对方改过而我们还用着旧快照——这时必须重新导出，而不是继续用旧值。
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sentinel import taxonomy  # noqa: E402
from sentinel.docscan import DocumentScanner  # noqa: E402
from sentinel.paths import app_dir  # noqa: E402

CM_TAXONOMY = app_dir() / "risk_engine" / "taxonomy.py"   # 可配置 / 自动发现
SNAPSHOT = ROOT / "storage" / "contractmind_taxonomy.json"
SAMPLE = ROOT / "samples" / "示例合同-风险演示.txt"
TABLE_NAMES = (
    "CANONICAL_RISK_NAMES", "RISK_TYPE_ALIASES", "RISK_NAME_ALIASES",
    "AGGREGATE_RISK_TYPES", "SYSTEMIC_IMBALANCE_TYPES", "RISK_EVIDENCE_SIGNALS",
    "RISK_REASON_OVERRIDES", "RISK_SUGGESTION_OVERRIDES",
)


def snapshot() -> dict:
    try:
        return json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    except Exception:
        return {}


def main() -> int:
    checks: list[tuple[str, bool, str]] = []
    snap = snapshot()
    tables = snap.get("tables") or {}

    # 0. 快照就位
    checks.append(("快照存在且 8 张表齐全", bool(tables) and all(k in tables for k in TABLE_NAMES),
                   f"{len(tables)}/8 张表"))
    checks.append(("运行时确实在读快照", taxonomy.cm_loaded_from().startswith("ContractMind 快照"),
                   taxonomy.cm_loaded_from()))

    # 4. 快照不陈旧：源码指纹对得上
    if CM_TAXONOMY.exists():
        live = hashlib.sha256(CM_TAXONOMY.read_bytes()).hexdigest()[:16]
        recorded = str(snap.get("source_sha256_16") or "")
        checks.append(("快照未陈旧（源码指纹一致）", live == recorded,
                       f"现在 {live} / 快照 {recorded}"
                       + ("" if live == recorded else "　→ 请重跑 scripts\\sync_taxonomy.py")))
    else:
        checks.append(("对方 taxonomy.py 可读", False, str(CM_TAXONOMY)))

    # 1. 覆盖优先：逐字节相同
    reasons = tables.get("RISK_REASON_OVERRIDES") or {}
    suggestions = tables.get("RISK_SUGGESTION_OVERRIDES") or {}
    checks.append(("对方确实给了 overrides", bool(reasons) and bool(suggestions),
                   f"reason {len(reasons)} 条 / suggestion {len(suggestions)} 条"))
    for risk_type, want in reasons.items():
        got = taxonomy.reason_for(risk_type, "【我们自己的兜底文案】")
        checks.append((f"理由取对方文字：{risk_type}", got == want, got[:46] + ("…" if len(got) > 46 else "")))
    for risk_type, want in suggestions.items():
        got = taxonomy.suggestion_for(risk_type, "【我们自己的兜底文案】")
        checks.append((f"建议取对方文字：{risk_type}", got == want, got[:46] + ("…" if len(got) > 46 else "")))

    # 2. 兜底正确：没 override 的类型用我们的文案，且不串台
    override_texts = set(reasons.values()) | set(suggestions.values())
    no_override = [t for t in taxonomy.RISK_TYPES if t not in reasons and t not in suggestions]
    checks.append(("存在没有 override 的类型（可用于验证兜底）", bool(no_override),
                   f"{len(no_override)} 类：" + "、".join(no_override[:4])))
    ok_fallback = True
    detail = []
    for t in no_override:
        got_r = taxonomy.reason_for(t, "FALLBACK-R")
        got_s = taxonomy.suggestion_for(t, "FALLBACK-S")
        if got_r != "FALLBACK-R" or got_s != "FALLBACK-S" or got_r in override_texts or got_s in override_texts:
            ok_fallback = False
            detail.append(f"{t}: {got_r[:24]}")
    checks.append(("无 override 时用兜底且不串台", ok_fallback, "；".join(detail) or "全部正确兜底"))
    checks.append(("空兜底不报错", taxonomy.reason_for("SOME_UNKNOWN", "") == ""
                   and taxonomy.suggestion_for("SOME_UNKNOWN", "") == "", "返回空串"))

    # 5. 证据关键词逐项一致（这是"就地标红的关键词从哪来"的依据）
    signals = tables.get("RISK_EVIDENCE_SIGNALS") or {}
    bad = [k for k, v in signals.items() if list(taxonomy.evidence_signals_for(k)) != list(v)]
    checks.append(("RISK_EVIDENCE_SIGNALS 逐项一致", not bad,
                   f"{len(signals)} 类全部一致" if not bad else f"不一致：{bad}"))

    # 6. 规范名与别名
    names = tables.get("CANONICAL_RISK_NAMES") or {}
    bad_names = [k for k, v in names.items() if taxonomy.risk_name_of(k) != v]
    checks.append(("CANONICAL_RISK_NAMES 逐项一致", not bad_names,
                   f"{len(names)} 类全部一致" if not bad_names else f"不一致：{bad_names}"))
    aliases = dict(tables.get("RISK_TYPE_ALIASES") or {})
    aliases.update(tables.get("RISK_NAME_ALIASES") or {})
    bad_alias = [(a, w, taxonomy.canonical_risk_type(a)) for a, w in aliases.items()
                 if taxonomy.canonical_risk_type(a) != w]
    checks.append(("别名解析与对方一致", not bad_alias,
                   f"{len(aliases)} 条别名" + ("" if not bad_alias else f"，错的：{bad_alias[:3]}")))

    # 6b. 别名要真的有用：远端评审结论用别名时，仍能与本地清单配上（否则反馈被静默跳过）
    from sentinel.contractmind_sync import build_risk_map  # noqa: E402

    local = [
        {"hit_id": "ASYMMETRIC_LIABILITY:7", "risk_type": "ASYMMETRIC_LIABILITY"},
        {"hit_id": "MISSING_DISPUTE_RESOLUTION:9", "risk_type": "MISSING_DISPUTE_RESOLUTION"},
        {"hit_id": "OVERBROAD_IP_OWNERSHIP:3", "risk_type": "OVERBROAD_IP_OWNERSHIP"},
        {"hit_id": "RIGHTS_OBLIGATIONS_IMBALANCE:1", "risk_type": "RIGHTS_OBLIGATIONS_IMBALANCE"},
    ]
    remote = [
        {"id": 101, "risk_type": "UNEQUAL_LIABILITY"},                     # 英文别名
        {"id": 102, "risk_type": "MISSING_DISPUTE"},                       # 英文别名
        {"id": 103, "risk_type": "UNCLEAR_IP"},                            # 英文别名
        {"id": 104, "risk_type": "", "risk_name": "整体权利义务严重失衡"},     # 只有中文名（别名表整句）
    ]
    mapping = build_risk_map(local, remote)
    checks.append(("别名类型也能建映射", len(mapping) == 4, f"{len(mapping)}/4 → {mapping}"))
    checks.append(("同类型多条按序对应", build_risk_map(
        [{"hit_id": "A", "risk_type": "X"}], [{"id": 1, "risk_type": "X"}, {"id": 2, "risk_type": "X"}]) == {"A": 1},
        "取第一条"))
    checks.append(("类型对不上就不猜 id", build_risk_map(
        [{"hit_id": "A", "risk_type": "Y"}], [{"id": 1, "risk_type": "X"}]) == {},
        "返回空映射而不错配"))

    # 6c. 风险清单 + 与本地清单对账（对方有、本地没框出来的要能指出来）
    #     `contract_risks` 取的是 `/contracts/{id}/risks`（不是 `/reviews`），
    #     缺失条款走 `/contracts/{id}/missing-clauses` —— 给个最小 client 模拟这两个端点。
    from sentinel.contractmind_sync import ContractMindSync  # noqa: E402

    RISK_ROWS = [
        {"id": 1, "risk_type": "UNEQUAL_LIABILITY", "risk_name": "赔偿责任不对等",
         "risk_level": "HIGH", "clause_number": "第四条", "evidence": "e", "reason": "r"},
        {"id": 2, "risk_type": "LONG_PAYMENT_TERM", "risk_name": "付款周期过长",
         "risk_level": "LOW", "clause_number": "", "evidence": "", "reason": ""},
    ]
    MISSING_ROWS = [
        {"id": 9, "name": "责任上限", "missing_type": "MISSING_LIABILITY_CAP",
         "risk_level": "HIGH", "reason": "关键必备条款缺失", "recommended_clause": "约定上限"},
    ]

    class _FakeClient:
        def contract_risks(self, _cid, limit=50):
            return RISK_ROWS

        def missing_clauses(self, _cid):
            return MISSING_ROWS

    class _Fake(ContractMindSync):
        def __init__(self):
            self.client = _FakeClient()

    fake = _Fake()
    listed = fake.contract_risks(1)
    checks.append(("风险清单字段对齐对方 RiskFinding", len(listed) == 2
                   and listed[0]["canonical"] == "ASYMMETRIC_LIABILITY"
                   and listed[0]["risk_level"] == "HIGH"
                   and set(listed[0]) >= {"id", "risk_type", "risk_name", "risk_level", "clause_number"},
                   f"{len(listed)} 条，首条 canonical={listed[0]['canonical']}"))
    missing = fake.missing_clauses(1)
    checks.append(("缺失条款清单可读", len(missing) == 1 and missing[0]["risk_name"] == "责任上限"
                   and missing[0]["kind"] == "missing" and missing[0]["canonical"] == "MISSING_LIABILITY_CAP",
                   f"{missing[0]['risk_name']} → {missing[0]['canonical']}"))
    rec = fake.reconcile(1, local_findings=[{"hit_id": "h1", "risk_type": "ASYMMETRIC_LIABILITY"}])
    checks.append(("对账指出对方有本地无（风险+缺失一起算）",
                   rec.get("missing_local") == ["LONG_PAYMENT_TERM", "MISSING_LIABILITY_CAP"]
                   and rec.get("remote_risks") == 2 and rec.get("remote_missing") == 1,
                   f"missing={rec.get('missing_local')} matched={rec.get('matched')}"))
    checks.append(("对账也指出本地有对方无",
                   fake.reconcile(1, local_findings=[{"hit_id": "h", "risk_type": "MISSING_FORCE_MAJEURE"}]
                                  ).get("extra_local") == ["MISSING_FORCE_MAJEURE"],
                   "extra_local 正确"))
    checks.append(("对账不做位置猜测（只看类型集合）",
                   fake.reconcile(1, local_findings=[]).get("missing_local")
                   == ["ASYMMETRIC_LIABILITY", "LONG_PAYMENT_TERM", "MISSING_LIABILITY_CAP"],
                   "本地为空 → 两条都算未框出"))

    # 3. 端到端：文档级清单里的文字必须就是对方文字
    text = SAMPLE.read_text(encoding="utf-8") if SAMPLE.exists() else ""
    findings = DocumentScanner().findings_for(text)
    checks.append(("示例合同筛出清单", bool(findings), f"{len(findings)} 条"))
    mismatched: list[str] = []
    covered = 0
    for f in findings:
        want_r = reasons.get(f.risk_type)
        want_s = suggestions.get(f.risk_type)
        if want_r is not None:
            covered += 1
            if f.reason != want_r:
                mismatched.append(f"{f.risk_type} 理由≠对方")
        elif not f.reason:
            mismatched.append(f"{f.risk_type} 理由为空")
        if want_s is not None:
            if f.suggestion != want_s:
                mismatched.append(f"{f.risk_type} 建议≠对方")
        elif not f.suggestion:
            mismatched.append(f"{f.risk_type} 建议为空")
    checks.append(("清单文字与对方一致", not mismatched, "；".join(mismatched) or "全部一致"))
    checks.append(("清单覆盖到了有 override 的类型", covered >= 1,
                   f"{covered} 条命中带 override 的类型"))

    failed = 0
    for name, ok, extra in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name} — {extra}")
        failed += 0 if ok else 1
    print(f"\n通过 {len(checks) - failed}/{len(checks)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
