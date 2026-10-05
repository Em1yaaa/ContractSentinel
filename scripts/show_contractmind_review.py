"""查看 ContractMind 侧对某份合同的评审结论（只读）。

用途：组件是桌面延伸，ContractMind 才是评审主体。这个脚本把对方算出来的东西直接列出来，
便于对照"我屏幕上框出来的"与"它评审出来的"差在哪。

用法：
  .venv\\Scripts\\python.exe scripts\\show_contractmind_review.py                    # 最近一份合同
  .venv\\Scripts\\python.exe scripts\\show_contractmind_review.py --contract-id 1
  .venv\\Scripts\\python\\python.exe ... --user admin --password xxx                # 或 CONTRACTMIND_USER/PASSWORD
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from sentinel.contractmind_sync import RISK_MAP_PATH, ContractMindSync  # noqa: E402

LEVEL_ZH = {"HIGH": "高", "MEDIUM": "中", "LOW": "低"}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--contract-id", type=int, default=0)
    ap.add_argument("--user", default=os.environ.get("CONTRACTMIND_USER", ""))
    ap.add_argument("--password", default=os.environ.get("CONTRACTMIND_PASSWORD", ""))
    ap.add_argument("--base-url", default="")
    args = ap.parse_args()

    sync = ContractMindSync(base_url=args.base_url or None)
    # 先用本地加密令牌恢复会话（组件重启也不掉登录），省得每次都输账号密码
    if not args.user:
        try:
            sync.restore_session()
        except Exception:
            pass
    st = sync.status(refresh=True)
    print(f"基址 {sync.base_url}　可达={st.reachable}")
    if not st.reachable:
        print("后端未启动——先启动 ContractMind 再跑本脚本。")
        return 0

    if args.user:
        ok, msg = sync.login(args.user, args.password)
        print(f"登录：{msg}")
        if not ok:
            return 2
    elif not st.logged_in:
        print("未登录：请给 --user/--password（或设 CONTRACTMIND_USER/PASSWORD）。")
        return 2

    cid = args.contract_id
    if not cid:
        rows = sync.contracts_overview(limit=1)
        if not rows:
            print("对方库里还没有合同档案。先在组件里点「归档当前合同」。")
            return 0
        cid = int(rows[0]["id"])

    print("\n=== 合同档案（最近 5 份） ===")
    for c in sync.contracts_overview(limit=5):
        mark = "→" if int(c["id"]) == cid else " "
        print(f" {mark} #{c['id']} {c['name']} [{c['status']}] 风险 {c['risk_count']} 评分 {c['risk_score']}")

    summary = sync.contract_summary(cid)
    levels = summary.get("levels") or {}
    print(f"\n=== 评审（合同 {cid}） ===")
    print(f"  合同状态 {summary.get('status') or '?'}　任务状态 {summary.get('task_status') or '?'}"
          + (f"　进度 {summary.get('progress')}%" if summary.get("progress") is not None else ""))
    print(f"  风险 {summary.get('total', 0)} 条　缺失条款 {summary.get('missing_count', 0)} 条　"
          + "　".join(f"{LEVEL_ZH.get(k, k)} {v}" for k, v in sorted(levels.items())))

    print(f"\n=== 风险清单 /contracts/{cid}/risks ===")
    for r in sync.contract_risks(cid, limit=50):
        print(f"  {LEVEL_ZH.get(r['risk_level'], r['risk_level'] or '?'):2s} "
              f"{(r['risk_name'] or r['risk_type']):24s} {r['clause_number']}")
        if r["reason"]:
            print(f"      理由：{r['reason'][:70]}")
        if r["suggestion"]:
            print(f"      建议：{r['suggestion'][:70]}")

    print(f"\n=== 缺失条款 /contracts/{cid}/missing-clauses ===")
    for m in sync.missing_clauses(cid, limit=50):
        print(f"  {LEVEL_ZH.get(m['risk_level'], m['risk_level'] or '?'):2s} {m['risk_name']:16s} "
              f"{(m['reason'] or '')[:50]}")

    print("\n=== 与组件本地清单对账 ===")
    rec = sync.reconcile(cid)
    names = lambda keys: "、".join(sync_name(k) for k in keys) or "无"  # noqa: E731
    print(f"  双方都有 {len(rec.get('matched') or [])} 类：{names(rec.get('matched') or [])}")
    print(f"  对方有、本地未框出 {len(rec.get('missing_local') or [])} 类：{names(rec.get('missing_local') or [])}")
    print(f"  本地有、对方未提 {len(rec.get('extra_local') or [])} 类：{names(rec.get('extra_local') or [])}")

    print(f"\n=== hit→risk 映射（{RISK_MAP_PATH.name}） ===")
    try:
        data = json.loads(RISK_MAP_PATH.read_text(encoding="utf-8"))
        print("  " + json.dumps(data.get("map") or data, ensure_ascii=False))
    except Exception:
        print("  还没有映射（先归档并等评审完成）")

    print(f"\n报告地址：{sync.report_html_url(cid)}")
    return 0


def sync_name(key: str) -> str:
    try:
        from sentinel import taxonomy

        return taxonomy.risk_name_of(key) or key
    except Exception:
        return key


if __name__ == "__main__":
    raise SystemExit(main())
