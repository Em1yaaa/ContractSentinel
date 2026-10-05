"""打印最近一次分析/跟随的命中表（QA 用，避免在 PowerShell 里拼多行 Python）。

用法：.venv\\Scripts\\python.exe scripts\\qa_dump_hits.py [--follow]
"""

from __future__ import annotations

import argparse
import json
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


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--follow", action="store_true", help="读 last_follow.json（跟随后的位置）")
    parser.add_argument("--file", default="")
    args = parser.parse_args()

    path = Path(args.file) if args.file else (
        ROOT / "storage" / "qa" / ("last_follow.json" if args.follow else "last_hits.json")
    )
    if not path.exists():
        print(f"[fatal] 没有 {path}")
        return 2
    data = json.loads(path.read_text(encoding="utf-8"))
    print(f"{path.name} | 模式 {data.get('mode', 'analysis')} | 命中 {len(data.get('hits', []))} 条")
    if data.get("shift"):
        print(f"  位移信息：{data['shift']}")
    for hit in data.get("hits", []):
        flags = []
        if hit.get("expanded"):
            flags.append("已展开")
        if hit.get("has_suggested_clause"):
            flags.append("有建议条款")
        if hit.get("decision"):
            flags.append(f"决策={hit['decision']}")
        print(
            f"  {hit.get('level', ''):<6} {hit.get('risk_name', '')[:16]:<16} "
            f"rect={hit.get('rect')} {' '.join(flags)}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
