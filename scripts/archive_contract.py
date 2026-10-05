"""合同归档 + 触发评审（对齐 ContractMind 现有接口）。

流程（每一步都是对**方已有**接口，路径实读源码确认）：

  ① `POST /api/v1/contracts/upload`             上传本地合同（multipart 字段名 file）
  ② `POST /api/v1/contracts/{id}/review`        触发它的评审流水线
  ③ `GET  /api/v1/contracts/{id}/review-status`  轮询进度
  ④ `GET  /api/v1/contracts/{id}/reviews`       取评审结论（风险条目）
  ⑤ 把"结论里的风险"与"组件本地 hit_id"建立映射，写到
     `storage/contractmind_risk_map.json`，供 sync_feedback.py 回传使用

**实现只有一处**：真正的调用在 `sentinel/contractmind_sync.py::ContractMindSync`
（① archive_contract、③ review_status、④ reviews、⑤ build_risk_map）。
面板上的「归档当前合同」按钮走的是同一份实现，本文件只负责命令行交互与打印。

用法：
  .venv\\Scripts\\python.exe scripts\\archive_contract.py --file samples\\示例合同-风险演示.docx          # dry-run
  .venv\\Scripts\\python.exe scripts\\archive_contract.py --file ... --send --user u --password p
  .venv\\Scripts\\python.exe scripts\\archive_contract.py --contract-id 12 --status                        # 只看进度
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

from sentinel import config  # noqa: E402
from sentinel.contractmind_sync import RISK_MAP_PATH, ContractMindSync, build_risk_map  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", default="", help="要归档的本地合同文件")
    parser.add_argument("--send", action="store_true", help="真正调用对方接口（默认 dry-run）")
    parser.add_argument("--user", default="")
    parser.add_argument("--password", default="")
    parser.add_argument("--base-url", default="")
    parser.add_argument("--contract-id", type=int, default=0, help="只看该合同的进度/结论")
    parser.add_argument("--status", action="store_true", help="只查询进度，不上传")
    parser.add_argument("--wait", type=float, default=0.0, help="触发后等待评审完成的秒数（0=不等）")
    parser.add_argument("--no-review", action="store_true", help="只上传，不触发评审")
    args = parser.parse_args()

    sync = ContractMindSync(base_url=args.base_url or None)

    print("=" * 68)
    print(f"  合同归档 / 评审（{'真调用' if args.send else 'dry-run，不联网'}）")
    print(f"  基址 {sync.base_url}")
    print("=" * 68)

    if not args.send:
        print("\n将依次调用（以对方真实路由为准）：")
        print("  ① POST /api/v1/contracts/upload                multipart 字段名 file")
        print("  ② POST /api/v1/contracts/{id}/review")
        print("  ③ GET  /api/v1/contracts/{id}/review-status")
        print("  ④ GET  /api/v1/contracts/{id}/reviews")
        print(f"  ⑤ 写映射 {RISK_MAP_PATH.name}（hit_id → 对方 risk_id）")
        if args.file:
            p = Path(args.file)
            print(f"\n待归档文件：{p}（存在={p.exists()}，{p.stat().st_size if p.exists() else 0} 字节）")
        print("\n[dry-run 结束] 加 --send --user/--password 才会真正调用。")
        return 0

    if not (args.user and args.password):
        print("[fail] --send 需要 --user/--password")
        return 2
    ok_login, msg_login = sync.login(args.user, args.password)
    if not ok_login:
        print(f"[fail] {msg_login}")
        return 2

    contract_id = args.contract_id
    if args.file and not args.status:
        print(f"\n① 上传 {args.file} …")
        ok, msg, cid = sync.archive_contract(args.file, review=not args.no_review)
        print(f"   {msg}")
        if not ok:
            return 1
        contract_id = cid

    if not contract_id:
        print("没有 contract_id，无法继续。")
        return 1

    print(f"\n③ 评审进度 contract {contract_id}：{sync.review_status(contract_id)}")
    if args.wait > 0:
        deadline = time.time() + args.wait
        while time.time() < deadline:
            st = sync.review_status(contract_id)
            contract_state, task_state = sync.review_state(st)
            print(f"   …合同={contract_state or '?'} 任务={task_state or '?'}")
            if sync.review_done(st):
                break
            time.sleep(5)

    summary = sync.contract_summary(contract_id)
    levels = summary.get("levels") or {}
    print(f"④ 评审结论：风险 {summary.get('total', 0)} 条"
          + f" + 缺失条款 {summary.get('missing_count', 0)} 条"
          + ("　" + " / ".join(f"{k} {v}" for k, v in sorted(levels.items())) if levels else ""))

    # ⑤ 建立 hit_id → risk_id 映射（与面板「归档当前合同」同一实现）
    local = []
    hits_file = config.STORAGE_DIR / "qa" / "last_hits.json"
    if hits_file.exists():
        import json

        try:
            local = json.loads(hits_file.read_text(encoding="utf-8")).get("hits") or []
        except Exception:
            local = []
    mapping = sync.build_risk_map(
        contract_id,
        local=[{"hit_id": h.get("hit_id"), "risk_type": h.get("risk_type")} for h in local],
    )
    if mapping:
        print(f"⑤ 已写入 {RISK_MAP_PATH.name}：{len(mapping)} 条映射")
    else:
        print("⑤ 未产生映射（本地没有清单或类型对不上）")
    print(f"\n报告地址：{sync.client.report_pdf_url(contract_id)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
