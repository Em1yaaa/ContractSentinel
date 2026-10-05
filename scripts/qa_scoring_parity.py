"""评分口径差分验证：拿 ContractMind **真实的** `RiskScoreService` 跟我们的实现对跑。

为什么能这么干：对方的 `risk_engine/scoring.py` 与 `services/missing.py` 是**纯函数**，
不碰数据库、不写文件。我们只读 import 它的类，把同一批用例喂进去，逐字段比对结果——
这是"评分口径一致"能拿到的最硬证据（比抄常量名强得多）。

它直接抓出过三处不一致：
  * 聚合类（权利义务失衡等）被无条件剔除 —— 对方是"只有当存在非聚合风险时才剔除"，
    所以"整份合同只有聚合类风险"时我们算成 0 分而对方不是；
  * 去重键用的是原始 `risk_type` 与截断的证据 —— 对方用 canonical 类型 + 去空白的条款号/证据；
  * 未编号条款拿证据前 40 字当桶 —— 对方是每个未编号条款各自成桶（`未编号条款-{页}-{序}`）。

用法：
  .venv\\Scripts\\python.exe scripts\\qa_scoring_parity.py
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sentinel import fuse  # noqa: E402
from sentinel.paths import backend_dir  # noqa: E402

CM_BACKEND = backend_dir()      # 可配置 / 自动发现，不写死路径

FIELDS = ("score", "grade", "base_score", "risk_score_after_clause_caps",
          "raw_total", "final_score", "cap", "clause_cap",
          "high_count", "medium_count", "low_count", "formula_version")


def cm_scorer():
    """只读 import 对方的打分服务（纯逻辑，无副作用）。

    对方模块内部用的是 `from app.risk_engine...` 这种绝对导入，所以要把它的 `backend/`
    放进 sys.path（而不是 `backend/app`）。`app/__init__.py` 只是文档字符串，import 无副作用。
    """
    if str(CM_BACKEND) not in sys.path:
        sys.path.insert(0, str(CM_BACKEND))
    from app.risk_engine.scoring import RiskScoreService

    return RiskScoreService()


def cm_risk(risk_type="", risk_name="", risk_level="MEDIUM", confidence=0.9,
            clause_number="", page_number=1, evidence=""):
    return SimpleNamespace(risk_type=risk_type, risk_name=risk_name, risk_level=risk_level,
                           confidence=confidence, clause_number=clause_number,
                           page_number=page_number, evidence=evidence)


def our_finding(risk_type="", risk_name="", risk_level="MEDIUM", confidence=0.9,
                clause_number="", page_number=1, evidence=""):
    return fuse.Finding(risk_type=risk_type, risk_name=risk_name, risk_level=risk_level,
                        confidence=confidence, clause_number=clause_number,
                        page_number=page_number, evidence=evidence)


# ---------------------------------------------------------------- 用例
def cases() -> list[dict]:
    return [
        {"name": "空清单", "risks": [], "missing": [], "visuals": []},
        {"name": "单条 HIGH", "risks": [cm_risk("UNLIMITED_LIABILITY", "无限责任", "HIGH")],
         "missing": [], "visuals": []},
        {"name": "三条不同条款", "risks": [
            cm_risk("UNLIMITED_LIABILITY", "无限责任", "HIGH", clause_number="第四条"),
            cm_risk("LONG_PAYMENT_TERM", "付款周期过长", "MEDIUM", clause_number="第二条"),
            cm_risk("MISSING_DISPUTE_RESOLUTION", "争议解决条款缺失", "LOW", clause_number="第九条"),
        ], "missing": [], "visuals": []},
        {"name": "同一条款超封顶（3×HIGH=45→20）", "risks": [
            cm_risk("UNLIMITED_LIABILITY", "无限责任", "HIGH", clause_number="第四条", evidence="a"),
            cm_risk("ASYMMETRIC_LIABILITY", "赔偿责任不对等", "HIGH", clause_number="第四条", evidence="b"),
            cm_risk("UNILATERAL_TERMINATION", "单方解除", "HIGH", clause_number="第四条", evidence="c"),
        ], "missing": [], "visuals": []},
        {"name": "未编号条款各自成桶（不该并成一个桶）", "risks": [
            cm_risk("UNLIMITED_LIABILITY", "无限责任", "HIGH", clause_number="", evidence="同样开头" * 3),
            cm_risk("ASYMMETRIC_LIABILITY", "赔偿责任不对等", "HIGH", clause_number="", evidence="同样开头" * 3),
        ], "missing": [], "visuals": []},
        {"name": "别名与 canonical 应视为同一类型去重", "risks": [
            cm_risk("UNEQUAL_LIABILITY", "赔偿责任不对等", "HIGH", clause_number="第四条", confidence=0.5),
            cm_risk("ASYMMETRIC_LIABILITY", "赔偿责任不对等", "HIGH", clause_number="第四条", confidence=0.9),
        ], "missing": [], "visuals": []},
        {"name": "只有聚合类 → 必须计分（不能剔成 0）", "risks": [
            cm_risk("RIGHTS_OBLIGATIONS_IMBALANCE", "整体权利义务失衡", "MEDIUM"),
            cm_risk("OVERALL_IMBALANCE", "合同整体失衡", "MEDIUM"),
        ], "missing": [], "visuals": []},
        {"name": "聚合类 + 非聚合 → 聚合被剔除", "risks": [
            cm_risk("RIGHTS_OBLIGATIONS_IMBALANCE", "整体权利义务失衡", "HIGH"),
            cm_risk("UNLIMITED_LIABILITY", "无限责任", "HIGH", clause_number="第四条"),
        ], "missing": [], "visuals": []},
        {"name": "缺失条款 + 去空白去重",
         "risks": [], "missing": [
             SimpleNamespace(name="责任上限", reason="关键必备条款缺失", risk_level="HIGH"),
             SimpleNamespace(name="责任 上限", reason="关键必备条款缺失", risk_level="HIGH"),
             SimpleNamespace(name="争议解决", reason="", risk_level="MEDIUM"),
         ], "visuals": []},
        {"name": "视觉项 MISSING/UNCERTAIN/DETECTED",
         "risks": [], "missing": [], "visuals": [
             SimpleNamespace(finding_type="SEAL", status="MISSING", page_number=1),
             SimpleNamespace(finding_type="SIGN", status="UNCERTAIN", page_number=2),
             SimpleNamespace(finding_type="LOGO", status="DETECTED", page_number=3),
         ]},
        {"name": "总分封顶 95", "risks": [
            cm_risk("UNLIMITED_LIABILITY", "无限责任", "HIGH", clause_number=f"第{i}条", evidence=f"e{i}")
            for i in range(1, 11)
        ], "missing": [], "visuals": []},
        {"name": "同条款 MEDIUM+HIGH（8+15=23→20）", "risks": [
            cm_risk("LONG_PAYMENT_TERM", "付款周期过长", "MEDIUM", clause_number="第二条", evidence="a"),
            cm_risk("SUBJECTIVE_ACCEPTANCE", "验收标准主观", "HIGH", clause_number="第二条", evidence="b"),
        ], "missing": [], "visuals": []},
    ]


def to_ours(risks) -> list:
    out = []
    for r in risks:
        out.append(our_finding(r.risk_type, r.risk_name, r.risk_level, r.confidence,
                               r.clause_number, r.page_number, r.evidence))
    return out


def main() -> int:
    try:
        cm = cm_scorer()
    except Exception as exc:
        print(f"[SKIP] 无法只读 import 对方的打分服务：{type(exc).__name__}: {exc}")
        return 0

    checks: list[tuple[str, bool, str]] = []
    checks.append(("常量一致：WEIGHTS", cm.WEIGHTS == fuse.SCORE_WEIGHTS, str(cm.WEIGHTS)))
    checks.append(("常量一致：MISSING_WEIGHTS", cm.MISSING_WEIGHTS == fuse.MISSING_WEIGHTS,
                   str(cm.MISSING_WEIGHTS)))
    checks.append(("常量一致：CLAUSE_CAP", cm.CLAUSE_CAP == fuse.CLAUSE_CAP, str(cm.CLAUSE_CAP)))
    checks.append(("常量一致：REGULAR_SCORE_CAP = TOTAL_CAP",
                   cm.REGULAR_SCORE_CAP == fuse.TOTAL_CAP, str(cm.REGULAR_SCORE_CAP)))

    for case in cases():
        theirs = cm.calculate(case["risks"], case["missing"], case["visuals"])
        ours = fuse.score_findings(to_ours(case["risks"]), _dicts(case["missing"]), _dicts(case["visuals"]))
        tb, ob = theirs["score_breakdown"], ours["score_breakdown"]
        diffs = []
        if theirs["score"] != ours["score"]:
            diffs.append(f"score {ours['score']}≠{theirs['score']}")
        if theirs["grade"] != ours["grade"]:
            diffs.append(f"grade {ours['grade']!r}≠{theirs['grade']!r}")
        for field in FIELDS[2:]:
            if field == "formula_version":
                continue
            if tb.get(field) != ob.get(field):
                diffs.append(f"{field} {ob.get(field)}≠{tb.get(field)}")
        # 计数与封顶明细也要一致
        if len(tb.get("clause_caps_applied") or []) != len(ob.get("clause_caps_applied") or []):
            diffs.append(f"clause_caps_applied {len(ob.get('clause_caps_applied') or [])}"
                         f"≠{len(tb.get('clause_caps_applied') or [])}")
        if len(tb.get("risks") or []) != len(ob.get("risks") or []):
            diffs.append(f"risk 条数 {len(ob.get('risks') or [])}≠{len(tb.get('risks') or [])}")
        if len(tb.get("missing_clauses") or []) != len(ob.get("missing_clauses") or []):
            diffs.append(f"missing 条数 {len(ob.get('missing_clauses') or [])}"
                         f"≠{len(tb.get('missing_clauses') or [])}")
        checks.append((f"差分一致：{case['name']}", not diffs,
                       f"分数 {ours['score']}／{ours['grade']}" if not diffs else "；".join(diffs)))

    failed = 0
    for name, ok, extra in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name} — {extra}")
        failed += 0 if ok else 1
    print(f"\n通过 {len(checks) - failed}/{len(checks)}")
    return 1 if failed else 0


def _dicts(items) -> list[dict]:
    out = []
    for it in items:
        if isinstance(it, dict):
            out.append(it)
        else:
            out.append({"name": getattr(it, "name", ""), "risk_level": getattr(it, "risk_level", "MEDIUM"),
                        "reason": getattr(it, "reason", ""), "status": getattr(it, "status", ""),
                        "finding_type": getattr(it, "finding_type", ""),
                        "page_number": getattr(it, "page_number", 0)})
    return out


if __name__ == "__main__":
    raise SystemExit(main())
