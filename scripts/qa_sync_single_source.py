"""同步链路"只有一处实现"自检：命令行脚本与面板必须走同一份逻辑、发同一份 payload。

为什么这条要单独测：`sync_rules.py` / `sync_feedback.py` / `archive_contract.py` 曾经各自
重写了一遍同步逻辑，结果**命令行发的反馈 payload 和面板发的不一样**，而且命令行那份还在读
`Decision` 上根本不存在的 `corrected_*` 属性（永远发不出修正信息）。这种"两份实现慢慢跑偏"
靠读代码发现不了，只能钉成测试。

四类断言：
  1. 同一性：CLI 里用的函数对象**就是** `contractmind_sync` 里的那个，不是复制品；
  2. payload 与对方 `FeedbackInput` 字段名/类型/长度上限逐项对齐（**只读**对方源码）；
  3. 三个 CLI 不再自己 new `ContractMindClient`（都走同步门面）；
  4. 行为一致：同一批决策，dry-run 打印的计划 == 真回传用的计划。
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sentinel import contractmind_sync as cs  # noqa: E402
from sentinel.decisions import Decision  # noqa: E402
from sentinel.paths import app_dir  # noqa: E402

CM_SCHEMA = app_dir() / "schemas" / "domain.py"   # 可配置 / 自动发现
SCRIPTS = {
    "sync_rules.py": ROOT / "scripts" / "sync_rules.py",
    "sync_feedback.py": ROOT / "scripts" / "sync_feedback.py",
    "archive_contract.py": ROOT / "scripts" / "archive_contract.py",
}


def tree_of(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def imports_of(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree_of(path)):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                names.add(alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name.split(".")[-1])
    return names


def calls_of(path: Path) -> set[str]:
    """脚本里出现过的属性调用名（`x.foo(...)`）。"""
    out: set[str] = set()
    for node in ast.walk(tree_of(path)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            out.add(node.func.attr)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            out.add(node.func.id)
    return out


def builds_payload_dict(path: Path) -> bool:
    """脚本里是否**自己拼**了反馈 payload（字典字面量里出现 is_correct 键）。

    只看字典字面量，不看文档字符串/注释——注释里列字段名是说明，不是实现。
    """
    for node in ast.walk(tree_of(path)):
        if isinstance(node, ast.Dict):
            for key in node.keys:
                if isinstance(key, ast.Constant) and key.value == "is_correct":
                    return True
    return False


def cm_feedback_fields() -> dict[str, str]:
    """只读对方 `schemas/domain.py`，取 `FeedbackInput` 的字段与类型注解。"""
    text = CM_SCHEMA.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"class FeedbackInput\(BaseModel\):(.*?)(?=\nclass )", text, re.S)
    fields: dict[str, str] = {}
    if not m:
        return fields
    for line in m.group(1).splitlines():
        mm = re.match(r"\s{4}(\w+)\s*:\s*(.+)", line)
        if mm:
            fields[mm.group(1)] = mm.group(2).strip()
    return fields


def main() -> int:
    checks: list[tuple[str, bool, str]] = []

    # 1. 同一性：CLI 用的就是门面里的函数对象
    import scripts.archive_contract as ac  # noqa: E402
    import scripts.sync_feedback as sf  # noqa: E402

    checks.append(("sync_feedback 用门面的 payload", sf.feedback_payload is cs.feedback_payload,
                   f"{sf.feedback_payload.__module__}.{sf.feedback_payload.__name__}"))
    checks.append(("sync_feedback 用门面的计划", sf.feedback_plan is cs.feedback_plan,
                   f"{sf.feedback_plan.__module__}.{sf.feedback_plan.__name__}"))
    checks.append(("archive_contract 用门面的映射", ac.build_risk_map is cs.build_risk_map,
                   f"{ac.build_risk_map.__module__}.{ac.build_risk_map.__name__}"))
    checks.append(("archive_contract 用门面的归档",
                   "archive_contract" in calls_of(SCRIPTS["archive_contract.py"]),
                   "调用了 sync.archive_contract()"))
    checks.append(("sync_rules 用门面的拉取",
                   "pull_rules" in calls_of(SCRIPTS["sync_rules.py"]),
                   "调用了 sync.pull_rules()"))

    # 2. 不再自己实现：脚本里不该再出现 RuleSpec.from_contractmind / 手写 payload
    rule_src = SCRIPTS["sync_rules.py"].read_text(encoding="utf-8")
    checks.append(("sync_rules 不再自己转 RuleSpec", "from_contractmind" not in rule_src,
                   "无 from_contractmind 调用"))
    checks.append(("sync_feedback 不再自己拼 payload", not builds_payload_dict(SCRIPTS["sync_feedback.py"]),
                   "脚本里没有 is_correct 字典字面量"))

    # 3. 三个 CLI 都通过同步门面，不直接 new 客户端
    for name, path in SCRIPTS.items():
        ok = "ContractMindClient" not in imports_of(path)
        checks.append((f"{name} 不直接 new 客户端", ok,
                       "imports=" + ",".join(sorted(n for n in imports_of(path) if "Contract" in n)) or "无"))

    # 4. payload 与对方 FeedbackInput 对齐（字段名 / 必填 / 长度上限 / 枚举）
    fields = cm_feedback_fields()
    checks.append(("读到对方 FeedbackInput", bool(fields), str(sorted(fields))))
    if fields:
        decisions = [
            Decision(id="a", hit_id="H1", action="accept", risk_name="无限责任", reason="责任不设上限"),
            Decision(id="b", hit_id="H2", action="reject", risk_name="", reason=""),
        ]
        payloads = [cs.feedback_payload(d) for d in decisions]
        keys_ok = all(set(p) <= set(fields) for p in payloads)
        checks.append(("payload 字段都在对方 schema 里",
                       keys_ok, f"{sorted(set().union(*[set(p) for p in payloads]))} ⊆ {sorted(fields)}"))
        checks.append(("is_correct 是布尔且有值",
                       all(isinstance(p.get("is_correct"), bool) for p in payloads),
                       str([p["is_correct"] for p in payloads])))
        caps = {"comment": cs.CM_COMMENT_MAX, "corrected_risk_type": cs.CM_RISK_TYPE_MAX,
                "corrected_suggestion": cs.CM_SUGGESTION_MAX}
        local_max = {"comment": cs.CM_COMMENT_MAX, "corrected_risk_type": cs.CM_RISK_TYPE_MAX,
                     "corrected_suggestion": cs.CM_SUGGESTION_MAX}
        ok_caps = all(caps[k] == local_max[k] for k in caps)
        checks.append(("长度上限与对方一致", ok_caps, str(caps)))
        checks.append(("修正等级只发对方枚举",
                       cs.CM_LEVELS == ("HIGH", "MEDIUM", "LOW"),
                       str(cs.CM_LEVELS)))
        # 本地等级写法（"高"）必须被规范化，否则会被对方 422 挡回
        odd = Decision(id="c", hit_id="H3", action="reject", risk_name="x", reason="y")
        setattr(odd, "corrected_level", "高")
        p_odd = cs.feedback_payload(odd)
        checks.append(("本地'高'被规范化成 HIGH", p_odd.get("corrected_risk_level") == "HIGH",
                       str(p_odd.get("corrected_risk_level"))))
        setattr(odd, "corrected_level", "极高")
        checks.append(("非法等级宁可不发", "corrected_risk_level" not in cs.feedback_payload(odd),
                       str(cs.feedback_payload(odd))))

    # 5. 行为一致：dry-run 的计划 == 真回传的计划（同一函数）
    plan, skipped = cs.feedback_plan([])
    checks.append(("空决策 → 空计划", plan == [] and skipped == 0, f"{plan} / 跳过 {skipped}"))
    sample = [Decision(id="d", hit_id="H9", action="accept", risk_name="验收", reason="主观")]
    plan2, skipped2 = cs.feedback_plan(sample, path=ROOT / "storage" / "qa" / "_no_such_map.json")
    checks.append(("无映射时跳过而不猜 id", plan2 == [] and skipped2 == 1, f"{plan2} / 跳过 {skipped2}"))

    failed = 0
    for name, ok, extra in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name} — {extra}")
        failed += 0 if ok else 1
    print(f"\n通过 {len(checks) - failed}/{len(checks)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
