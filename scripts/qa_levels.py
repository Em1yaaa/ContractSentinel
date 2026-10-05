"""等级解析自检：界面说的「高 / 中 / 低」必须真的解析成 HIGH / MEDIUM / LOW。

这是一个**修过的真 bug**的回归钉子：`LEVEL_CN` 里是「高风险 / 中风险 / 低风险」，
而界面与用户口语用的是裸单字「高 / 中 / 低」，只认前者的话，传进来的「高」
会被悄悄落成默认值 MEDIUM —— 白/黄/红三档里最难的一档就变成了中间档。

同时钉住"严格解析"这条线：要往 ContractMind 发的 `corrected_risk_level` 是枚举
（`Literal["HIGH","MEDIUM","LOW"]`），认不出来必须**不发**，不能默认成 MEDIUM 发出去。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sentinel import taxonomy  # noqa: E402

# 输入 → 期望的宽松结果（normalize_level）
NORMALIZE_CASES = [
    ("高", "HIGH"), ("中", "MEDIUM"), ("低", "LOW"),
    ("高风险", "HIGH"), ("中风险", "MEDIUM"), ("低风险", "LOW"),
    ("HIGH", "HIGH"), ("medium", "MEDIUM"), (" low ", "LOW"),
    ("不构成低风险", "LOW"), ("严重", "MEDIUM"),          # 认不出的走默认值
    ("", "MEDIUM"), (None, "MEDIUM"),
]

# 输入 → 期望的严格结果（parse_level，认不出 = None）
PARSE_CASES = [
    ("高", "HIGH"), ("中", "MEDIUM"), ("低", "LOW"),
    ("高风险条款", "HIGH"), ("HIGH", "HIGH"),
    ("极高", None), ("中性", None), ("高等", None), ("", None), (None, None),
]


def main() -> int:
    checks: list[tuple[str, bool, str]] = []

    checks.append(("LEVELS 与 ContractMind 枚举一致", tuple(taxonomy.LEVELS) == ("HIGH", "MEDIUM", "LOW"),
                   str(taxonomy.LEVELS)))
    checks.append(("三个中文等级都在 LEVEL_CN 里", len(taxonomy.LEVEL_CN) == 3, str(taxonomy.LEVEL_CN)))

    for value, want in NORMALIZE_CASES:
        got = taxonomy.normalize_level(value)
        checks.append((f"normalize {value!r} → {want}", got == want, repr(got)))

    for value, want in PARSE_CASES:
        got = taxonomy.parse_level(value)
        checks.append((f"parse {value!r} → {want}", got == want, repr(got)))

    # 宽松/严格两条线的区别必须成立：严格不兜底
    checks.append(("严格不兜底（'极高' → None，宽松 → MEDIUM）",
                   taxonomy.parse_level("极高") is None and taxonomy.normalize_level("极高") == "MEDIUM",
                   f"parse={taxonomy.parse_level('极高')} normalize={taxonomy.normalize_level('极高')}"))

    # default 可覆盖（其它调用点用到）
    checks.append(("default 可覆盖", taxonomy.normalize_level("", default="LOW") == "LOW",
                   taxonomy.normalize_level("", default="LOW")))

    # 排序口径不受影响
    checks.append(("LEVEL_ORDER 仍是 高<中<低",
                   taxonomy.LEVEL_ORDER == {"HIGH": 0, "MEDIUM": 1, "LOW": 2},
                   str(taxonomy.LEVEL_ORDER)))
    checks.append(("higher_level 取更高风险", taxonomy.higher_level("LOW", "HIGH") == "HIGH",
                   taxonomy.higher_level("LOW", "HIGH")))

    # 视觉模型那条路径必须和这里同口径：模型返回「高」时不能再被降成 MEDIUM
    try:
        from sentinel.vision import prompts as vision_prompts  # noqa: E402

        checks.append(("VLM level_of 与 parse_level 同口径",
                       all(vision_prompts.level_of(v) == (taxonomy.parse_level(v) or "MEDIUM")
                           for v in ("高", "中", "低", "HIGH", "medium", "", "极高")),
                       f"高→{vision_prompts.level_of('高')} 极高→{vision_prompts.level_of('极高')}"))
        checks.append(("prompts 不再自带等级字典",
                       not hasattr(vision_prompts, "LEVEL_CN"),
                       "唯一的等级口径在 taxonomy"))
    except Exception as exc:
        checks.append(("VLM level_of 与 parse_level 同口径", False, f"{type(exc).__name__}: {exc}"))

    failed = 0
    for name, ok, extra in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name} — {extra}")
        failed += 0 if ok else 1
    print(f"\n通过 {len(checks) - failed}/{len(checks)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
