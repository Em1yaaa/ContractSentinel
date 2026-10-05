"""合同库自检：没识别过 → 扫完入库；识别过 → 直接取库；规则变了 → 重扫。

这三条正好对应用户的诉求：「没识别过的就马上开始识别，并入库」
「已经识别过的就在原有的库里识别定位」。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sentinel import rules as R  # noqa: E402
from sentinel.docscan import DocumentScanner, FindingLibrary  # noqa: E402

SAMPLE = ROOT / "samples" / "示例合同-风险演示.txt"


def main() -> int:
    lib_path = ROOT / "storage" / "qa" / "_lib_test.db"
    lib_path.unlink(missing_ok=True)
    text = SAMPLE.read_text(encoding="utf-8")
    builtin = R.RuleSet(rules=R.builtin_rules(), source="builtin",
                        version=R.rules_version(R.builtin_rules()))

    checks: list[tuple[str, bool, str]] = []

    # 1) 第一次：合同库里没有 → 必须真扫 + 入库
    lib = FindingLibrary(lib_path)
    checks.append(("合同库可用", lib.ok and lib.count() == 0, f"库内 {lib.count()} 份"))
    sc1 = DocumentScanner(rule_set=builtin, library=lib)
    f1 = sc1.findings_for(text, title="示例合同-风险演示.docx", path=str(SAMPLE))
    checks.append(("① 没识别过 → 扫描并入库",
                   sc1.last_source == "scan" and len(f1) > 0 and lib.count() == 1,
                   f"来源={sc1.last_source} 结论={len(f1)} 条 库内={lib.count()} 份"))

    # 2) 换个进程（新 scanner、新库对象）再打开同一份 → 必须走库、不重扫
    lib2 = FindingLibrary(lib_path)
    sc2 = DocumentScanner(rule_set=builtin, library=lib2)
    f2 = sc2.findings_for(text)
    checks.append(("② 识别过 → 直接取库（不重扫）",
                   sc2.last_source == "library" and lib2.hits == 1,
                   f"来源={sc2.last_source} 库命中={lib2.hits} 次"))
    checks.append(("②b 取库的结论与首次扫描逐字段一致",
                   [x.to_store() for x in f1] == [x.to_store() for x in f2],
                   f"{len(f2)} 条，逐字段比对"))

    # 3) 规则版本变了 → 库里旧记录失效，重扫并覆盖
    other = R.RuleSet(rules=R.builtin_rules()[:3], source="builtin", version="DIFFERENT-VERSION")
    lib3 = FindingLibrary(lib_path)
    sc3 = DocumentScanner(rule_set=other, library=lib3)
    sc3.findings_for(text)
    checks.append(("③ 规则版本变了 → 重扫（不吃过期结论）",
                   sc3.last_source == "scan" and lib3.hits == 0,
                   f"来源={sc3.last_source} 库命中={lib3.hits}"))

    # 4) 内容不同的另一份合同 → 各存一份，互不覆盖
    lib4 = FindingLibrary(lib_path)
    other_text = text.replace("甲方", "委托方").replace("乙方", "受托方")
    sc4 = DocumentScanner(rule_set=builtin, library=lib4)
    sc4.findings_for(other_text, title="另一份合同.docx")
    docs = lib4.docs()
    checks.append(("④ 不同合同各存一份", len(docs) == 2 or len(docs) == 3,
                   "库内 " + str(len(docs)) + " 份：" + "、".join(d["title"] or "?" for d in docs)))

    # 5) 库路径不可用 → 退化成每次扫，不抛
    #    用一个"父级是文件"的路径，保证 mkdir 一定失败（用不存在的盘符不保险，机器上可能真有映射盘）
    broken = FindingLibrary(SAMPLE / "x.db")
    sc5 = DocumentScanner(rule_set=builtin, library=broken)
    f5 = sc5.findings_for(text)
    checks.append(("⑤ 库不可用时退化成扫描、不崩", (not broken.ok) and len(f5) == len(f1),
                   f"ok={broken.ok} 结论={len(f5)} 条"))

    # 6) persist=False（屏幕累积文本 / 空文档）→ 不写库，避免堆重复记录
    lib6 = FindingLibrary(lib_path)
    sc6 = DocumentScanner(rule_set=builtin, library=lib6)
    before_n = lib6.count()
    sc6.findings_for("这是一段会变的屏幕累积文字" * 3, title="新建 DOCX 文档.docx", persist=False)
    sc6b = DocumentScanner(rule_set=builtin, library=lib6)
    sc6b.findings_for("这是一段会变的屏幕累积文字" * 6, title="新建 DOCX 文档.docx", persist=False)
    checks.append(("⑥ 屏幕累积文本不入库（不堆重复）",
                   lib6.count() == before_n and sc6b.last_source == "scan",
                   f"库内 {before_n} → {lib6.count()} 份"))

    # 7) 正文抽取必须保留段落换行。
    #    真事故：`read_file_text` 先做 `</w:p>`→换行、再统一提取 `<w:t>`，换行被丢在标签外，
    #    整篇粘成一行 → 每条结论的 evidence 都退化成文档开头 → 框全画在最上面。
    from sentinel.document import DocumentResolver

    disk_text = DocumentResolver.read_file_text(ROOT / "samples" / "示例合同-风险演示.docx")
    checks.append(("⑦ docx 正文保留段落换行",
                   disk_text.count("\n") >= 5 and "第一条" in disk_text,
                   f"{len(disk_text)} 字 / 换行 {disk_text.count(chr(10))} 个"))

    # 8) 快照里每条规则都得有名字，否则卡片标题是空的（对方的 AUTO_RENEWAL 等归不到 canonical 类型）
    all_rules = R.load_rules()
    nameless = [r.code for r in all_rules.rules if not r.risk_name]
    checks.append(("⑧ 规则都有名字（卡片标题不为空）", not nameless,
                   f"{all_rules.count} 条" + (f"，无名：{nameless}" if nameless else "全部有名字")))

    failed = 0
    for name, ok, extra in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name} — {extra}")
        failed += 0 if ok else 1
    print(f"\n通过 {len(checks) - failed}/{len(checks)}")
    for obj in (lib, lib2, lib3, lib4, broken):
        obj.close()
    try:
        lib_path.unlink(missing_ok=True)
        (ROOT / "storage" / "qa" / "_lib_test.db-wal").unlink(missing_ok=True)
        (ROOT / "storage" / "qa" / "_lib_test.db-shm").unlink(missing_ok=True)
    except Exception as exc:
        print(f"（清理临时库失败，不影响结论：{type(exc).__name__}）")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
