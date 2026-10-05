"""从 ContractMind 拉取规则库/标准条款，落盘为本地快照（只读、显式执行）。

为什么要这个脚本：ContractSentinel 在 ContractMind 未启动时要能独立工作，
因此规则以"本地快照 + 内置兜底"的方式提供；本脚本负责在 ContractMind 运行时把
它的真实规则库同步下来。

**实现只有一处**：真正的拉取逻辑在 `sentinel/contractmind_sync.py::ContractMindSync.pull_rules`
（面板上的「拉取规则」按钮走的是同一个函数）。本文件只负责命令行交互与打印，
不再自己重写"什么算可用规则 / 怎么写快照"。

安全与纪律：
  * 只调用公开 HTTP 接口（GET /risk-rules、GET /standard-clauses、GET /system/status）；
  * 不修改、不新增、不删除 ContractMind 的任何文件；
  * 账号密码只从命令行/环境变量读取，不打印、不落盘；
  * `/auth/login` 会更新其数据库里的 last_login_at，这是它自身的正常行为。

用法：
  # 1) 先看它的服务是否在跑
  .venv\\Scripts\\python.exe scripts\\sync_rules.py --check
  # 2) 拉取规则（推荐用只读权限的账号）
  .venv\\Scripts\\python.exe scripts\\sync_rules.py --username admin --password "***"
  #    或读环境变量，避免命令历史泄露
  $env:CM_USER="admin"; $env:CM_PASSWORD="***"; .venv\\Scripts\\python.exe scripts\\sync_rules.py --from-env
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from sentinel import config, rules as rules_mod  # noqa: E402
from sentinel.contractmind_sync import ContractMindSync  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="同步 ContractMind 规则库到本地快照")
    parser.add_argument("--base-url", default=None, help="默认取设置里的 sync.contractmind_base_url")
    parser.add_argument("--username", default=None)
    parser.add_argument("--password", default=None)
    parser.add_argument("--from-env", action="store_true", help="从 CM_USER / CM_PASSWORD 读取凭据")
    parser.add_argument("--check", action="store_true", help="只检查连通性，不拉取")
    parser.add_argument("--out", default=None, help="快照输出路径（默认 storage/rules_snapshot.json）")
    args = parser.parse_args()

    config.ensure_dirs()
    sync = ContractMindSync(base_url=args.base_url or None)

    print(f"[1/3] 检查服务：{sync.base_url}/health")
    health = sync.client.health()
    print("      →", json.dumps(health, ensure_ascii=False)[:200])
    if not health.get("ok"):
        print("\n[结论] ContractMind 当前不可达。")
        print("        组件会继续使用本地快照/内置规则（这不会影响框选功能）。")
        print("        需要同步时，请先启动 ContractMind 再运行本脚本。")
        return 3
    if args.check:
        print("\n[结论] 服务可达。加 --username/--password（或 --from-env）即可拉取规则。")
        return 0

    username = os.environ.get("CM_USER") if args.from_env else args.username
    password = os.environ.get("CM_PASSWORD") if args.from_env else args.password
    if not username:
        username = input("ContractMind 用户名: ").strip()
    if not password:
        password = getpass.getpass("ContractMind 密码（不回显）: ")

    print(f"[2/3] 登录并拉取规则（账号 {username}）")
    out = Path(args.out) if args.out else rules_mod.SNAPSHOT_PATH
    ok, msg = sync.pull_rules(username, password, snapshot_path=out)
    print(f"      → {msg}")
    if not ok:
        print("\n[结论] 未写入快照（远端不可用时不覆盖旧快照，这是有意的）。")
        return 4

    snapshot = rules_mod.load_snapshot(out)
    meta = getattr(snapshot, "snapshot_meta", {}) if snapshot else {}
    if snapshot:
        print(f"      规则 {snapshot.count} 条 | 标准条款 {meta.get('standard_clause_count', 0)} 条")
        status = meta.get("system_status") or {}
        print(f"      模型：{status.get('llm', {}) if isinstance(status, dict) else status}")
    print("[3/3] 写入快照")
    print(f"      → {out}")
    print(f"      版本 {rules_mod.rules_version(snapshot.rules) if snapshot else '?'}")
    print("\n[完成] 组件下次启动会优先使用该快照。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
