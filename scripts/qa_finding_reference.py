"""自检：文档级清单里的每条结论是否带上了 ContractMind 标准条款的参考条文。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sentinel.docscan import DocumentScanner  # noqa: E402


def main() -> int:
    text = (ROOT / "samples" / "示例合同-风险演示.txt").read_text(encoding="utf-8")
    scanner = DocumentScanner()
    findings = scanner.findings_for(text)
    print(f"清单 {len(findings)} 条\n")
    with_ref = 0
    for f in findings:
        tag = f"{f.reference_code} {f.reference_name}" if f.reference_code else "—"
        if f.reference_code:
            with_ref += 1
        print(f"{f.level:6s} {f.risk_type:30s} → {tag}")

    problems = []
    if not findings:
        problems.append("清单为空")
    # 每条挂上参考的，正文必须非空（否则卡片会画出"参考条文 · XXX"却没有内容）
    for f in findings:
        if f.reference_code and len(f.reference_text or "") < 8:
            problems.append(f"{f.risk_type} 有 reference_code 但正文为空")
        if not f.reference_code and f.reference_text:
            problems.append(f"{f.risk_type} 没有 code 却有正文")

    # 缓存：同一份文本第二次调用不重算
    before = scanner.scans
    again = scanner.findings_for(text)
    same = before == scanner.scans and len(again) == len(findings)
    print(f"\n命中参考条文 {with_ref}/{len(findings)} 条；缓存复用 {same}")
    for p in problems:
        print("  [!]", p)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
