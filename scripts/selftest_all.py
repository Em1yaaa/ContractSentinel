"""一次跑完三组自检并汇总（供 自检.bat 调用，中文由 Python 打印）。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def main() -> int:
    print("=" * 60)
    print("  ContractSentinel 自检：M1 / M2 / M3")
    print("=" * 60)
    failed = 0
    for name in ("selftest_m1.py", "selftest_m2.py", "selftest_m3.py"):
        script = ROOT / "scripts" / name
        print(f"\n---- {name} ----")
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", str(script)],
            cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        tail = [ln for ln in (proc.stdout or "").splitlines() if ln.startswith("结果：")]
        print(tail[-1] if tail else (proc.stdout or "")[-400:])
        if proc.returncode != 0 or not tail or "全部通过" not in tail[-1]:
            failed += 1
    print("\n" + "=" * 60)
    print("  全部通过 ✓" if failed == 0 else f"  有 {failed} 组未通过 ✗")
    print("=" * 60)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
