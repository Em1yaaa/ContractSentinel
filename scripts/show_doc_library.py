"""看看「合同库」里现在有什么（`storage/doc_library.db`）。

合同库按「文档指纹 + 规则版本」保存文档级结论：
  * 打开没识别过的合同 → 扫一遍并入库；
  * 打开识别过的合同（同一份文本、规则没变）→ 直接取库，不重扫。

用法：
  .venv\\Scripts\\python.exe scripts\\show_doc_library.py
  .venv\\Scripts\\python.exe scripts\\show_doc_library.py --findings    # 连每条的结论一起列
  .venv\\Scripts\\python\\python.exe ... --clear                        # 清空合同库
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from sentinel import rules as R  # noqa: E402
from sentinel.docscan import DocumentScanner, FindingLibrary  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--findings", action="store_true", help="连每份合同的结论一起列出")
    ap.add_argument("--clear", action="store_true", help="清空合同库")
    ap.add_argument("--forget", default="", help="按标题/路径关键字删掉匹配的记录")
    ap.add_argument("--limit", type=int, default=20)
    args = ap.parse_args()

    lib = FindingLibrary()
    print(f"合同库：{lib.path}")
    print(f"可用={lib.ok}　入库 {lib.count()} 份")
    if not lib.ok:
        print("库不可用——组件会退化成每次扫描（不影响主功能）。")
        return 0

    if args.clear:
        with lib._session() as conn:            # noqa: SLF001 - 自己的库，直接清
            conn.execute("DELETE FROM doc_library")
        print("已清空。下次打开任何合同都会重新识别并入库。")
        return 0

    if args.forget:
        key = args.forget
        with lib._session() as conn:            # noqa: SLF001
            cur = conn.execute(
                "DELETE FROM doc_library WHERE title LIKE ? OR path LIKE ?",
                (f"%{key}%", f"%{key}%"),
            )
            removed = cur.rowcount
        print(f"已删除 {removed} 条匹配「{key}」的记录。")
        return 0

    rows = lib.docs(limit=args.limit)
    if not rows:
        print("\n还是空的。打开一份合同（别被别的窗口挡住）就会自动识别并入库。")
        return 0

    cur_rules = R.load_rules()
    print(f"当前规则版本：{cur_rules.source} · {cur_rules.version[:8]} · {cur_rules.count} 条\n")
    print("=== 最近入库的合同 ===")
    for r in rows:
        when = time.strftime("%m-%d %H:%M", time.localtime(r["scanned_at"])) if r["scanned_at"] else "?"
        fresh = "✓当前规则" if r["rules_version"] == cur_rules.version else "⚠规则已变(会重扫)"
        arch = f"已归档 #{r['archived_id']}" if r.get("archived_id") else "未归档"
        print(f"  [{when}] {(r['title'] or '未命名')[:38]:40s} {r['hits']} 条  "
              f"{arch:12s} 复用过 {r['reused']} 次  {fresh}")
        if r["path"]:
            print(f"            {r['path']}")

    if args.findings:
        for r in rows:
            stored = lib.get(r["fingerprint"], r["rules_version"])
            if stored is None:
                continue
            print(f"\n=== {(r['title'] or '未命名')}（{len(stored)} 条，取自库） ===")
            for f in stored:
                print(f"  {f.level:6s} {f.risk_name or f.risk_type:24s} {f.clause_number} :: "
                      f"{(f.evidence or '')[:44]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
