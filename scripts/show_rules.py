"""列出当前规则快照的关键词/正则，方便写"能被筛出来"的测试文档。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from sentinel import config  # noqa: E402


def main() -> int:
    data = json.loads((config.STORAGE_DIR / "rules_snapshot.json").read_text(encoding="utf-8"))
    print(f"快照 {data['version']}　共 {len(data['rules'])} 条\n")
    for r in data["rules"]:
        print(f"{r['code']:32s} {r['default_level']:6s} {r['name']}")
        if r.get("keywords"):
            print(f"      关键词：{'、'.join(r['keywords'])}")
        if r.get("regex_pattern"):
            print(f"      正则  ：{r['regex_pattern'][:100]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
