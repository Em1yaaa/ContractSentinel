"""把 ContractMind 的 taxonomy **只读**导出成本地快照（我们以它为准）。

为什么需要快照：组件运行时应尽量离线、且绝不能去 import 对方的包（那会耦合它的依赖）。
所以同步脚本把对方 `risk_engine/taxonomy.py` 里的 8 张表导成一个 JSON，运行时读快照；
快照缺失时组件自动退回本地内置定义（离线兜底，但仍然以对方语义为准）。

用法：
  .venv\\Scripts\\python.exe scripts\\sync_taxonomy.py            # 导出/刷新快照
  .venv\\Scripts\\python.exe scripts\\sync_taxonomy.py --show      # 只看当前快照概况
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SNAPSHOT = ROOT / "storage" / "contractmind_taxonomy.json"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from sentinel.paths import app_dir, contractmind_home  # noqa: E402

CM = contractmind_home()          # 可配置 / 自动发现，不写死路径
CM_APP = app_dir()

# 对方 taxonomy.py 里的表（实读确认；顺序无关）
TABLES = (
    "CANONICAL_RISK_NAMES",
    "RISK_TYPE_ALIASES",
    "RISK_NAME_ALIASES",
    "AGGREGATE_RISK_TYPES",
    "SYSTEMIC_IMBALANCE_TYPES",
    "RISK_EVIDENCE_SIGNALS",
    "RISK_REASON_OVERRIDES",
    "RISK_SUGGESTION_OVERRIDES",
)


def _jsonable(value):
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(v) for v in value]
    return value


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--show", action="store_true", help="只显示现有快照概况")
    parser.add_argument("--out", default=str(SNAPSHOT))
    args = parser.parse_args()

    if args.show:
        path = Path(args.out)
        if not path.exists():
            print(f"[info] 还没有快照：{path}")
            return 1
        data = json.loads(path.read_text(encoding="utf-8"))
        print(f"快照 {path}")
        print(f"  来源 {data.get('source')}  导出时间 {data.get('exported_at')}")
        for name in TABLES:
            value = data.get("tables", {}).get(name)
            size = len(value) if hasattr(value, "__len__") else "-"
            print(f"  {name:<26} {size} 项")
        return 0

    src = CM_APP / "risk_engine" / "taxonomy.py"
    if not src.exists():
        print(f"[fail] 找不到对方 taxonomy：{src}")
        return 2
    if str(CM_APP) not in sys.path:
        sys.path.insert(0, str(CM_APP))
    try:
        from risk_engine import taxonomy as cm_tax  # type: ignore
    except Exception as exc:
        print(f"[fail] 无法导入对方 taxonomy（只读）：{type(exc).__name__}: {exc}")
        return 3

    tables = {}
    for name in TABLES:
        value = getattr(cm_tax, name, None)
        if value is None:
            continue
        tables[name] = _jsonable(value)

    digest = hashlib.sha256(src.read_bytes()).hexdigest()[:16]
    payload = {
        "source": str(src),
        "source_sha256_16": digest,
        "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "note": "ContractMind 为准；本文件是只读导出的快照，组件运行时读它，不 import 对方包。",
        "tables": tables,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[ok] 已导出快照 {out}（{out.stat().st_size} 字节，源指纹 {digest}）")
    for name, value in tables.items():
        print(f"     {name:<26} {len(value)} 项")
    missing = [n for n in TABLES if n not in tables]
    if missing:
        print(f"[warn] 对方没有这些表（跳过）：{missing}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
