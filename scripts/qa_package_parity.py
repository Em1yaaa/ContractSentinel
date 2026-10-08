"""交付包一致性对照：证明对方装的那份和我这份**结论完全相同**。

做法：在两个目录里各起一个子进程（各自 cwd = 自己的根目录，各自读自己的 storage），
跑同一批文档级筛选，把结论逐条拿出来比对。这不是"看起来一样"，是同一个输入下
规则、类型、理由、建议、等级、证据都逐字段相等。

比对的七项：
  ① 规则快照：版本 + 规则条数 + 规则编码集合
  ② 风险类型 / 理由 / 建议 / 证据信号快照：8 张表逐值相等
  ③ 标准条款快照：条数 + 条款文本
  ④ 决定行为的设置项：自动归档开关、后端地址、外观、监控范围、分析参数
  ⑤ 文档级筛选结论：对 samples/ 里每份 .txt 逐条比对（类型/等级/证据/理由/建议）
  ⑥ 交付包里没有个人数据：storage 只应有那四份文件，且无 .db / .bin / 凭据
  ⑦ 交付包里没有写死的本机路径

用法：
  .venv\\Scripts\\python.exe scripts\\qa_package_parity.py --other ..\\dist\\ContractSentinel-20261005
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

OK = "\u2705"
NO = "\u274c"
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))


# 子进程里跑的小程序：把"这份目录里能拿到的结论"整体导成 JSON
PROBE = r'''
import json, sys, tempfile
from pathlib import Path
sys.path.insert(0, ".")
from sentinel import config, rules as rules_mod
from sentinel.docscan import DocumentScanner, FindingLibrary

out = {"root": str(Path(".").resolve())}

rs = rules_mod.load_rules()
out["rules"] = {"version": rules_mod.rules_version([r for r in rs.rules if r.enabled]),
                "count": len([r for r in rs.rules if r.enabled]),
                "codes": sorted(r.code for r in rs.rules if r.enabled)}

tax = Path("storage/contractmind_taxonomy.json")
tables = {}
if tax.is_file():
    tables = (json.loads(tax.read_text(encoding="utf-8")) or {}).get("tables") or {}
out["taxonomy_tables"] = sorted(tables)
out["taxonomy_digest"] = json.dumps(tables, ensure_ascii=False, sort_keys=True)

std = Path("storage/contractmind_standards.json")
items = (json.loads(std.read_text(encoding="utf-8")) or {}).get("standard_clauses") or [] if std.is_file() else []
out["standards"] = {"count": len(items),
                    "texts": [str(i.get("standard_text") or i.get("text") or "") for i in items]}

s = config.Settings.load()
out["settings"] = {
    "archive_contracts": bool(s.sync.archive_contracts),
    "base_url": s.sync.contractmind_base_url,
    "pull_rules": bool(s.sync.pull_rules),
    "report_results": bool(s.sync.report_results),
    "appearance": s.to_dict()["appearance"],
    "monitor": s.to_dict()["monitor"],
    "analysis": s.to_dict()["analysis"],
}

# 用一次性的空合同库做"冷扫"：这样比的是**规则本身**，
# 而不是"我这边的库里恰好存着某个更早的结论"。也不会往目录里写东西。
cold = FindingLibrary(Path(tempfile.mkdtemp(prefix="parity-")) / "probe.db")
scanner = DocumentScanner(rs, library=cold)
findings = {}
for p in sorted(Path("samples").glob("*.txt")):
    text = p.read_text(encoding="utf-8", errors="replace")
    got = scanner.findings_for(text, title=p.stem, path=str(p), persist=False)
    findings[p.name] = [{"id": f.finding_id, "code": f.rule_code, "type": f.risk_type,
                         "name": f.risk_name, "level": f.level, "clause": f.clause_number,
                         "evidence": f.evidence, "reason": f.reason,
                         "suggestion": f.suggestion, "reference": f.reference_name}
                        for f in got]
out["findings"] = findings
cold.close()
print(json.dumps(out, ensure_ascii=False))
'''


def probe(root: Path) -> dict:
    venv_python = ROOT / ".venv" / "Scripts" / "python.exe"
    exe = str(venv_python) if venv_python.is_file() else sys.executable
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run([exe, "-X", "utf8", "-c", PROBE], cwd=str(root), env=env,
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        raise RuntimeError(f"{root} 探测失败：\n{proc.stdout}\n{proc.stderr}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


def main() -> int:
    ap = argparse.ArgumentParser(description="交付包一致性对照")
    ap.add_argument("--other", required=True, help="交付包目录（解压后的）")
    ap.add_argument("--pristine", default=None,
                    help="未运行过的干净交付树（默认用 --other）；用来断言「不含凭据/日志/编译缓存」")
    args = ap.parse_args()
    other = Path(args.other).resolve()
    if not other.is_dir():
        print(f"{NO} 目录不存在：{other}")
        return 1
    pristine_dir = Path(args.pristine).resolve() if args.pristine else None
    if pristine_dir is not None and not pristine_dir.is_dir():
        print(f"{NO} 干净交付树不存在：{pristine_dir}")
        return 1

    print("=" * 72)
    print("交付包一致性对照")
    print(f"  本机：{ROOT}")
    print(f"  对方：{other}")
    if pristine_dir is not None:
        print(f"  干净树：{pristine_dir}")
    print("=" * 72)
    mine, theirs = probe(ROOT), probe(other)

    # ① 规则
    a, b = mine["rules"], theirs["rules"]
    check("① 规则快照版本一致", a["version"] == b["version"], f"{a['version']} / {b['version']}")
    check("① 规则条数一致", a["count"] == b["count"], f"{a['count']} / {b['count']}")
    check("① 规则编码集合一致", a["codes"] == b["codes"],
          "一致" if a["codes"] == b["codes"] else "不一致")

    # ② taxonomy
    check("② 类型/理由/建议快照：表名一致", mine["taxonomy_tables"] == theirs["taxonomy_tables"],
          f"{len(mine['taxonomy_tables'])} 张表")
    check("② 类型/理由/建议快照：内容逐值一致", mine["taxonomy_digest"] == theirs["taxonomy_digest"],
          f"digest {hash(mine['taxonomy_digest']) & 0xffff:04x} / {hash(theirs['taxonomy_digest']) & 0xffff:04x}")

    # ③ 标准条款
    check("③ 标准条款条数一致", mine["standards"]["count"] == theirs["standards"]["count"],
          f"{mine['standards']['count']} / {theirs['standards']['count']}")
    check("③ 标准条款文本一致", mine["standards"]["texts"] == theirs["standards"]["texts"])

    # ④ 设置
    diff = [k for k in mine["settings"] if mine["settings"][k] != theirs["settings"][k]]
    check("④ 决定行为的设置项一致", not diff, "全部一致" if not diff else f"差异：{diff}")

    # ⑤ 文档级筛选结论
    names_a, names_b = set(mine["findings"]), set(theirs["findings"])
    check("⑤ 样例文件集合一致", names_a == names_b, f"{len(names_a)} / {len(names_b)}")
    bad = []
    total = 0
    for name in sorted(names_a & names_b):
        fa, fb = mine["findings"][name], theirs["findings"][name]
        total += len(fa)
        if fa != fb:
            bad.append(f"{name}（{len(fa)} vs {len(fb)} 条）")
    check("⑤ 每份样例的结论逐条一致", not bad,
          f"{len(names_a & names_b)} 份、共 {total} 条" + ("" if not bad else f"；不一致：{bad}"))

    # ⑥ 交付内容：四份必要文件必须在；（"不多不少"只在干净树上下断言——
    # 对方跑过自检/组件之后，storage 里出现合同库、决策库、qa 产物都是正常的）
    expect = ["contractmind_standards.json", "contractmind_taxonomy.json",
              "rules_snapshot.json", "settings.json"]
    got = sorted(p.name for p in (other / "storage").iterdir()) if (other / "storage").is_dir() else []
    missing = [f for f in expect if f not in got]
    runtime_marks = ("qa", "doc_library.db", "decisions.db", "analysis_cache.db", "last_contract.json")
    used = any((other / "storage" / m).exists() for m in runtime_marks) or any(
        p.name.endswith("_selftest.json") for p in (other / "storage").glob("*"))
    pristine = pristine_dir or other
    p_got = sorted(p.name for p in (pristine / "storage").iterdir()) if (pristine / "storage").is_dir() else []
    if used:
        check("⑥ storage 含四份必要文件（副本已运行过，跳过「仅四份」断言）",
              not missing, f"缺：{missing}" if missing else "、".join(got))
    else:
        check("⑥ storage 只含四份必要文件", p_got == expect, "、".join(p_got))

    banned = []
    for p in pristine.rglob("*"):
        if not p.is_file():
            continue
        parts = p.relative_to(pristine).parts
        if ".venv" in parts or "__pycache__" in parts:
            continue
        if p.suffix.lower() in {".pyc", ".log"} or p.name == "contractmind_session.bin":
            banned.append(str(p.relative_to(pristine)))
    check("⑥b 干净交付树内无凭据 / 无日志 / 无编译缓存", not banned,
          "、".join(banned[:6]) if banned else f"干净（检查 {pristine.name}）")

    # ⑦ 无写死本机路径（审计器自己必然包含这些模式字面量，按文件豁免；.venv 是对方自己的）
    self_exempt = {"scripts/make_package.py", "scripts/qa_package_parity.py"}
    hits = []
    for p in pristine.rglob("*.py"):
        parts = p.relative_to(pristine).parts
        if ".venv" in parts or "__pycache__" in parts:
            continue
        rel = str(p.relative_to(pristine)).replace("\\", "/")
        if rel in self_exempt:
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        for i, line in enumerate(text.splitlines(), 1):
            if re.search(r"[Ff]:[\\/]{1,2}fwwb", line):
                hits.append(f"{rel}:{i}")
    check("⑦ 源码里没有写死的本机路径", not hits, "、".join(hits) if hits else "干净")

    failed = [r for r in RESULTS if not r[1]]
    for name, ok, detail in RESULTS:
        print(f" {(OK if ok else NO)} {name}" + (f" — {detail}" if detail else ""))
    print("-" * 72)
    print(f"通过 {len(RESULTS) - len(failed)}/{len(RESULTS)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
