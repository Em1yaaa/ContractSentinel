"""设置 ContractMind 安装位置（写进 storage/contractmind_root.txt）。

组件需要在对方电脑上找到 ContractMind，用来只读拉取 taxonomy / 标准条款快照、
并把合同归档到它的后端。默认会自动发现，找不到（或装在很偏的地方）时用这个脚本指定。

用法：
  .venv\\Scripts\\python.exe scripts\\set_contractmind_root.py                  # 交互式
  .venv\\Scripts\\python.exe scripts\\set_contractmind_root.py --show           # 只看当前定位
  .venv\\Scripts\\python.exe scripts\\set_contractmind_root.py --set "D:\\ContractMind"
  .venv\\Scripts\\python.exe scripts\\set_contractmind_root.py --clear          # 清除，回到自动发现
  .venv\\Scripts\\python.exe scripts\\set_contractmind_root.py --list           # 列出找到的候选

小技巧：路径可以直接把文件夹**拖进命令行窗口**，会自动带引号，本脚本会去掉引号。
**只读** ContractMind：本脚本只写自己项目里的 storage/contractmind_root.txt。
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

from sentinel import paths  # noqa: E402

OK = "\u2705"
NO = "\u274c"
WARN = "\u26a0"
MARK = "  →"


def clean(raw: str) -> str:
    return (raw or "").strip().strip('"').strip("'").strip()


def show() -> int:
    found = paths.contractmind_root()
    print("当前定位：" + paths.describe())
    if found is not None:
        app = paths.app_dir()
        print(f"  backend/app        ：{'有' if app.is_dir() else '没有'}  {app}")
        print(f"  frontend/dist      ：{'有' if paths.dist_dir().is_dir() else '没有'}  {paths.dist_dir()}")
    print(f"配置文件           ：{paths.HINT_FILE}"
          + ("（存在）" if paths.HINT_FILE.is_file() else "（不存在，走自动发现）"))
    return 0 if found is not None else 1


def candidates() -> list[Path]:
    """当前能自动发现的 ContractMind 目录（去重）。"""
    seen: list[Path] = []
    for cand in paths._candidates():          # noqa: SLF001  内部候选表，脚本自用
        if paths.looks_like_contractmind(cand) and cand not in seen:
            seen.append(cand)
    return seen


def apply(path: Path, quiet: bool = False) -> int:
    if not path.is_dir():
        print(f"{NO} 目录不存在：{path}")
        return 1
    if not paths.looks_like_contractmind(path):
        print(f"{WARN} 这个目录里没有 backend\\app，可能不是 ContractMind 根目录：{path}")
        print("   如果确实是它，请指向包含 backend、frontend 的那一层。")
        return 1
    paths.set_root(path)
    print(f"{OK} 已记住 ContractMind 位置：{path}")
    print(f"   配置文件：{paths.HINT_FILE}")
    if not quiet:
        print(f"   当前定位：{paths.describe()}")
    return 0


def interactive() -> int:
    print("=" * 72)
    print("设置 ContractMind 安装位置")
    print("=" * 72)
    print(f"当前：{paths.describe()}")
    found = candidates()
    if found:
        print("\n自动发现的候选目录：")
        for i, cand in enumerate(found, 1):
            print(f"  [{i}] {cand}")
        print("  输入序号直接选用，或输入其它完整路径；直接回车=不改动。")
    else:
        print("\n没有自动发现 ContractMind。请输入它的完整路径")
        print("（就是包含 backend、frontend 两个文件夹的那一层，例如 D:\\ContractMind）。")
    print("提示：可以把文件夹直接拖进这个窗口，路径会自动填进来。\n")

    while True:
        try:
            raw = input("ContractMind 路径 > ")
        except (EOFError, KeyboardInterrupt):
            print("\n已取消，未改动。")
            return 1
        text = clean(raw)
        if not text:
            print("未改动。")
            return 0
        if text.isdigit() and found and 1 <= int(text) <= len(found):
            return apply(found[int(text) - 1])
        return apply(Path(text))


def main() -> int:
    ap = argparse.ArgumentParser(description="设置 ContractMind 安装位置")
    ap.add_argument("--show", action="store_true", help="只看当前定位")
    ap.add_argument("--list", action="store_true", help="列出自动发现的候选目录")
    ap.add_argument("--set", dest="set_path", default=None, help="直接指定路径")
    ap.add_argument("--clear", action="store_true", help="清除配置，回到自动发现")
    ap.add_argument("--auto", action="store_true",
                    help="已定位到就直接返回，没定位到才进入交互（给安装脚本用）")
    args = ap.parse_args()

    if args.auto:
        found = paths.contractmind_root()
        if found is not None:
            print(f"{OK} 已找到 ContractMind：{paths.describe()}")
            return 0
        print(f"{WARN} 没有自动找到 ContractMind，请指定它的位置。")
        return interactive()
    if args.show:
        return show()
    if args.list:
        found = candidates()
        if not found:
            print("没找到候选；请用 --set 指定，或设环境变量 CONTRACTMIND_ROOT。")
            print("已尝试过：" + "；".join(str(p) for p in paths.tried_paths()[:8]))
            return 1
        for cand in found:
            print(cand)
        return 0
    if args.clear:
        paths.set_root(None)
        print(f"{OK} 已清除配置，改为自动发现：{paths.describe()}")
        return 0
    if args.set_path is not None:
        return apply(Path(clean(args.set_path)))
    return interactive()


if __name__ == "__main__":
    raise SystemExit(main())
