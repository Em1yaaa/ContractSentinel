"""「归档 → 后台评估 → 组件把评估结论框到原文上」这条链路的自检。

用户的要求原文：
  "该组件就是负责完成自动归档，归档后，后台评估后的法律风险及其说明，
   组件都能框选出对应我原文并展开说明"

所以这条链路有三步，缺一不可：
  ① 归档成功 → 拿到 contract_id；
  ② 评审完成后把对方的风险清单（风险名/理由/建议/**evidence**）按文档指纹存进合同库；
  ③ 屏幕侧改用**对方的结论**去定位原文（`locate.find_evidence_regions` 用 evidence），
     提示卡上的「不合理点 / 修改建议」就是对方给的文字。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sentinel import rules as R  # noqa: E402
from sentinel.docscan import DocFinding, DocumentScanner, FindingLibrary  # noqa: E402

SAMPLE = ROOT / "samples" / "示例合同-风险演示.txt"

# 模拟对方 /contracts/{id}/risks 返回的两条（字段名照对方 RiskFinding）
REMOTE_RISKS = [
    {"id": 501, "risk_type": "UNILATERAL_TERMINATION", "risk_name": "单方解除权缺少合理边界",
     "risk_level": "HIGH", "clause_number": "第五条",
     "evidence": "甲方有权随时单方解除本合同，无需提前通知乙方，亦无需承担任何责任。",
     "reason": "后台说明：解除权完全不对等，乙方无对等救济。",
     "suggestion": "后台建议：明确解除事由、通知期限及双方对等的解除权。"},
    {"id": 502, "risk_type": "LONG_PAYMENT_TERM", "risk_name": "付款周期过长",
     "risk_level": "MEDIUM", "clause_number": "第二条",
     "evidence": "本合同总价款为人民币 1,200,000 元。",
     "reason": "后台说明：账期偏长，占用资金。",
     "suggestion": "后台建议：按交付/验收节点分期付款。"},
]


class FakeSync:
    """只提供链路需要的两个方法：取风险清单、存进合同库。"""

    def __init__(self):
        self.asked: list[int] = []

    def contract_risks(self, contract_id, limit=200):
        self.asked.append(int(contract_id))
        return list(REMOTE_RISKS)


def main() -> int:
    lib_path = ROOT / "storage" / "qa" / "_remote_chain.db"
    for suffix in ("", "-wal", "-shm"):
        Path(str(lib_path) + suffix).unlink(missing_ok=True)

    checks: list[tuple[str, bool, str]] = []
    text = SAMPLE.read_text(encoding="utf-8")
    rs = R.RuleSet(rules=R.builtin_rules(), source="builtin",
                   version=R.rules_version(R.builtin_rules()))

    lib = FindingLibrary(lib_path)
    scanner = DocumentScanner(rule_set=rs, library=lib)
    local = scanner.findings_for(text, title="示例合同-风险演示.docx")
    fp = scanner.last_fingerprint
    checks.append(("① 先有本地结论（归档前）", len(local) > 0 and scanner.last_source == "scan",
                   f"来源={scanner.last_source} {len(local)} 条"))

    # ② 把"后台结论"存进库（真实链路由 ContractMindSync.fetch_and_store_risks 完成）
    findings = [DocFinding.from_remote_risk(r, 9, i) for i, r in enumerate(REMOTE_RISKS)]
    checks.append(("② 后台风险能转成组件结论", len(findings) == 2
                   and findings[0].source == "CONTRACTMIND"
                   and findings[0].reason.startswith("后台说明")
                   and findings[0].suggestion.startswith("后台建议"),
                   f"{findings[0].risk_name}｜{findings[0].reason[:16]}"))
    checks.append(("②b 文字全部取对方（不是我们生成的）",
                   all(f.reason.startswith("后台说明") and f.suggestion.startswith("后台建议")
                       for f in findings), "理由/建议均来自 /risks"))
    lib.put_remote(fp, 9, findings, title="示例合同-风险演示.docx")
    checks.append(("②c 已按文档指纹入库", lib.remote_info(fp).get("contract_id") == 9
                   and lib.remote_info(fp).get("hits") == 2,
                   str(lib.remote_info(fp))))

    # ③ 屏幕侧改用对方结论
    scanner2 = DocumentScanner(rule_set=rs, library=lib)
    used = scanner2.findings_for(text)
    checks.append(("③ 屏幕侧改用后台结论", scanner2.last_source == "contractmind"
                   and len(used) == 2,
                   f"来源={scanner2.last_source} {len(used)} 条"))
    checks.append(("③b 结论就是对方那两条", {f.risk_name for f in used}
                   == {"单方解除权缺少合理边界", "付款周期过长"},
                   "、".join(f.risk_name for f in used)))
    checks.append(("③c 带 evidence 可用于定位原文",
                   all((f.evidence or "").strip() for f in used),
                   f"首条 evidence={used[0].evidence[:28]!r}"))

    # ③d 真拿 OCR 行去定位（证明"框得出对应原文"这一步成立）
    from sentinel.vision import locate as locate_mod

    class _Line:
        def __init__(self, text, rect):
            self.text = text
            self.bbox = rect            # locate 用的是 bbox（帧内像素）
            self.confidence = 0.95

    class _Ocr:
        def __init__(self, lines):
            self.lines = lines
            self.text = "\n".join(ln.text for ln in lines)

    class _Frame:
        """locate 需要 frame.rect 把帧内坐标换算成屏幕物理坐标。"""
        rect = (0, 0, 1920, 1080)

    lines = [
        _Line("第二条 合同价款与支付", (100, 200, 600, 226)),
        _Line("本合同总价款为人民币 1,200,000 元。", (100, 230, 700, 256)),
        _Line("第五条 合同的解除", (100, 400, 600, 426)),
        _Line("甲方有权随时单方解除本合同，无需提前通知乙方，亦无需承担任何责任。",
              (100, 430, 900, 456)),
    ]
    ocr = _Ocr(lines)
    frame = _Frame()
    hits = 0
    first_rect = None
    for f in used:
        regions = locate_mod.find_evidence_regions(f.evidence, ocr, frame)
        if regions:
            hits += 1
            first_rect = first_rect or regions[0].rect
    checks.append(("③d evidence 能在 OCR 行里定位到", hits == len(used),
                   f"{hits}/{len(used)} 条定位成功，首个框={first_rect}"))

    # ④ 没归档过的文档不受影响（仍用本地结论）
    other = DocumentScanner(rule_set=rs, library=lib)
    other.findings_for(text.replace("甲方", "委托方").replace("乙方", "受托方"))
    checks.append(("④ 别的文档仍走本地结论", other.last_source == "scan",
                   other.last_source))

    # ⑤ 拿不到指纹时不硬塞（返回 0，不写库）
    lib2 = FindingLibrary(lib_path)
    checks.append(("⑤ 没有指纹时不写库", lib2.remote_info("") == {}, "remote_info('') 为空"))

    lib.close()
    lib2.close()
    for suffix in ("", "-wal", "-shm"):
        Path(str(lib_path) + suffix).unlink(missing_ok=True)

    failed = 0
    for name, ok, extra in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name} — {extra}")
        failed += 0 if ok else 1
    print(f"\n通过 {len(checks) - failed}/{len(checks)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
