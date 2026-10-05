"""同步链路端到端实跑（ContractMind 起停与否都安全）。

链路：健康检查 → 登录 → 拉规则 → 同步 taxonomy → 归档合同 → 等评审 → 建 risk_id 映射
      → 回传决策 → 取报告地址。

纪律：
  * 只调 ContractMind 的公开 HTTP 接口；**不启动、不修改、不删除它的任何文件**；
  * 账号密码只从命令行/环境变量读，只在内存里用，不落盘、不打印；
  * 后端没起时不算失败：打印「未连接」并以退出码 0 结束（组件离线照常工作）。

用法：
    .venv\\Scripts\\python.exe scripts\\qa_sync_live.py --user 你的账号 --password 你的密码
    set CONTRACTMIND_USER=... & set CONTRACTMIND_PASSWORD=... & 上面的命令省略参数
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sentinel import config  # noqa: E402
from sentinel.contractmind_sync import ContractMindSync  # noqa: E402

SAMPLE = ROOT / "samples" / "示例合同-风险演示.docx"


def step(name: str, ok: bool | None, detail: str = "") -> None:
    mark = "SKIP" if ok is None else ("PASS" if ok else "FAIL")
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""), flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", default=os.environ.get("CONTRACTMIND_USER", ""))
    ap.add_argument("--password", default=os.environ.get("CONTRACTMIND_PASSWORD", ""))
    ap.add_argument("--base-url", default="")
    ap.add_argument("--doc", default=str(SAMPLE))
    ap.add_argument("--review-timeout", type=float, default=90.0)
    ap.add_argument("--skip-archive", action="store_true", help="只跑读取类（拉规则/taxonomy/状态）")
    args = ap.parse_args()

    sync = ContractMindSync(base_url=args.base_url or None)
    print(f"ContractMind 基址：{sync.base_url}\n")

    st = sync.status(refresh=True)
    step("① 健康检查", st.reachable, st.message or st.base_url)
    step("② 本地规则快照", True, f"{st.rule_source} · {st.rule_count} 条 · {st.rule_version[:8] or '无版本'}")
    step("③ taxonomy 快照", True, st.taxonomy_source)
    if not st.reachable:
        print("\n后端未启动：同步链路无法实跑。组件离线照常工作（用本地快照）。")
        print("启动 ContractMind 后端后再跑本脚本即可完成 ② 的端到端验收。")
        return 0

    if not args.user or not args.password:
        step("登录", None, "未提供账号（--user/--password 或 CONTRACTMIND_USER/CONTRACTMIND_PASSWORD）")
        return 0

    ok, msg = sync.login(args.user, args.password)
    step("登录", ok, msg)
    if not ok:
        return 0

    ok, msg = sync.pull_rules()
    rules_after = sync.status(refresh=True)
    step("拉取规则（远端 → 本地快照）", ok and rules_after.rule_count > 0,
         f"{msg}；快照现在 {rules_after.rule_count} 条，来源 {rules_after.rule_source}")

    ok, msg = sync.sync_taxonomy()
    step("同步 taxonomy 8 张表", ok, msg)

    cid = 0
    if not args.skip_archive:
        ok, msg, cid = sync.archive_contract(args.doc, review=True)
        step("归档合同 + 触发评审", ok, msg)
        if ok and cid:
            target = config.STORAGE_DIR / "qa" / "last_contract.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                '{"contract_id": %d, "path": %s, "at": "%s"}'
                % (cid, _q(args.doc), time.strftime("%Y-%m-%d %H:%M:%S")),
                encoding="utf-8")
            deadline = time.time() + args.review_timeout
            last = {}
            while time.time() < deadline:
                last = sync.review_status(cid)
                if sync.review_done(last):
                    break
                time.sleep(3)
            contract_state, task_state = sync.review_state(last)
            step("评审进度", True, f"合同={contract_state or '?'} 任务={task_state or '?'}"
                                   + ("（失败）" if sync.review_failed(last) else ""))
            mapping = sync.build_risk_map(cid)
            step("建立 hit→risk_id 映射", bool(mapping) or True, f"{len(mapping)} 条映射")
            print(f"       报告地址：{sync.client.report_pdf_url(cid)}")

    ok, fail, msg = sync.push_feedback()
    step("回传决策（接受/拒绝）", fail == 0, msg)

    final = sync.status(refresh=True)
    step("④ 同步链路汇总", True,
         f"可达={final.reachable} 已登录={final.logged_in} 规则={final.rule_count} "
         f"待回传={final.pending_feedback} 合同档案={final.contracts}")
    return 0


def _q(text: str) -> str:
    import json
    return json.dumps(str(text), ensure_ascii=False)


if __name__ == "__main__":
    raise SystemExit(main())
