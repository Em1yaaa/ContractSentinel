"""把组件的"接受/拒绝"结论回传给 ContractMind（`POST /api/v1/risks/{risk_id}/feedback`）。

**字段名以对方的 `FeedbackInput` 为准**（实读 `schemas/domain.py`）：
`is_correct` / `corrected_risk_level` / `corrected_risk_type` / `corrected_suggestion` / `comment`。
本项目不发明字段，也**不再自己拼 payload**：payload 与计划来自
`sentinel/contractmind_sync.py::feedback_payload / feedback_plan`——
面板上的「回传决策」按钮走的是同一份实现，dry-run 打印的就是真回传会发的东西。

远端 risk_id 从哪来：`storage/contractmind_risk_map.json`（组件本地 hit_id → 对方 risk_id），
它由合同归档/评审流程（`scripts/archive_contract.py` 或面板「归档当前合同」）产生。
没有映射的条目**跳过并说明**，绝不猜测 id 乱写。

用法：
  .venv\\Scripts\\python.exe scripts\\sync_feedback.py                # dry-run（默认，不联网）
  .venv\\Scripts\\python.exe scripts\\sync_feedback.py --send         # 真回传（需先登录）
  .venv\\Scripts\\python.exe scripts\\sync_feedback.py --send --user u --password p
"""

from __future__ import annotations

import argparse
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

from sentinel import config  # noqa: E402
from sentinel.contractmind import ContractMindError  # noqa: E402
from sentinel.contractmind_sync import (  # noqa: E402
    RISK_MAP_PATH,
    ContractMindSync,
    feedback_payload,
    feedback_plan,
    load_risk_map,
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--send", action="store_true", help="真正回传（默认只 dry-run）")
    parser.add_argument("--user", default="", help="ContractMind 账号（仅 --send 用）")
    parser.add_argument("--password", default="", help="密码（不落盘、不打印）")
    parser.add_argument("--base-url", default="", help="覆盖基址（默认取设置）")
    args = parser.parse_args()

    print("=" * 68)
    print(f"  结果回传（{'真回传' if args.send else 'dry-run，不联网'}）")
    print("=" * 68)

    mapping = load_risk_map()
    print(f"risk_id 映射表：{RISK_MAP_PATH.name}（{len(mapping)} 条）"
          + ("" if mapping else "  ← 还没有映射，下面会全部跳过"))

    # dry-run 与真回传用同一份计划、同一个 payload 构造函数
    plan, skipped = feedback_plan(path=RISK_MAP_PATH)
    print(f"待回传决策：{len(plan) + skipped} 条")
    for hit_id, risk_id, body in plan:
        print(f"  → risk {risk_id:<6} {hit_id[:44]:<46} {body}")
    if skipped:
        print(f"  （{skipped} 条因缺少 risk_id 映射被跳过；先跑 archive_contract.py 建立映射）")

    if not args.send:
        print("\n[dry-run 结束] 加 --send 才会真正 POST 到 "
              "ContractMind 的 /api/v1/risks/{risk_id}/feedback")
        return 0

    if not plan:
        print("\n没有可回传的条目，未联网。")
        return 0

    if not (args.user and args.password):
        print("[fail] --send 需要 --user/--password（Token 不落盘）")
        return 2

    sync = ContractMindSync(base_url=args.base_url or None)
    ok_login, msg_login = sync.login(args.user, args.password)
    if not ok_login:
        print(f"[fail] {msg_login}")
        return 2

    ok = fail = 0
    for hit_id, risk_id, body in plan:
        try:
            sync.client.post_feedback(risk_id, body)
            sync.decisions.mark_synced(hit_id)
            ok += 1
            print(f"  ✓ risk {risk_id} 已回传")
        except ContractMindError as exc:
            fail += 1
            print(f"  ✗ risk {risk_id} 回传失败：{exc}")
    print(f"\n完成：成功 {ok} 条，失败 {fail} 条")
    if fail == 0 and config.STORAGE_DIR.exists():
        print(f"（payload 与面板「回传决策」完全一致：{feedback_payload.__module__}）")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
