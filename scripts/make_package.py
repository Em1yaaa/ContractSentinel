"""把本项目打包成"可以直接交给别人"的副本。

它做四件事，顺序不能换：

  1. **裁**：只带源码 / 文档 / 脚本 / 示例；剔除 .venv、storage 里的个人数据、
     logs、probes、__pycache__、登录凭据、所有 .db —— 这些要么是 1GB 的机器相关文件，
     要么是只属于我这台机器的数据。
  2. **带行为**：storage 里只放"决定使用效果"的四份文件（规则 / 类型 / 标准条款快照
     + 清洗过的设置），这样对方装上之后**框选结论、自动归档开关、外观都和我现在一致**，
     不依赖他有没有先连上 ContractMind。
  3. **脱敏**：把文档里我这台机器的绝对路径换成占位符；源码不用改（已经走
     sentinel/paths.py 自动定位）。
  4. **审**：整个成品再扫一遍敏感串（API key / 口令 / 我的用户名 / 本机绝对路径），
     发现任何一处就**中止打包**，绝不"带着密钥发出去"。

用法：
  .venv\\Scripts\\python.exe scripts\\make_package.py                 # 打到 dist\\ 并压 zip
  .venv\\Scripts\\python.exe scripts\\make_package.py --no-zip
  .venv\\Scripts\\python.exe scripts\\make_package.py --out D:\\handoff --name ContractSentinel
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

OK = "\u2705"
NO = "\u274c"
WARN = "\u26a0"

# ------------------------------------------------------------------ 打包清单

INCLUDE_DIRS = ("sentinel", "scripts", "docs", "samples")
INCLUDE_FILES = (
    "README.md",
    "接收方必读.md",
    "requirements.txt",
    "首次安装.bat",
    "配置ContractMind路径.bat",
    "启动组件.bat",
    "自检.bat",
)

EXCLUDE_DIR_NAMES = {
    "__pycache__", ".venv", "venv", ".git", ".github", ".idea", ".vscode",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules",
    "storage", "logs", "probes", "dist", "_pkgtest", "build", "tmp",
    ".sentinel-backup",          # 原地改写的备份目录（属于我这边的运行期数据）
}
EXCLUDE_SUFFIXES = {
    ".pyc", ".pyo", ".pyd", ".log", ".tmp", ".bak", ".orig", ".rej", ".swp",
    ".db", ".db-shm", ".db-wal", ".sqlite", ".sqlite3", ".bin", ".zip",
}
EXCLUDE_NAMES = {"boxes", ".DS_Store", "Thumbs.db", "desktop.ini", ".gitignore"}
# 杂物：Office/WPS 打开文档时生成的锁文件、脚本留下的 .<日期>-<时间> 备份
EXCLUDE_NAME_PREFIXES = ("~$",)
EXCLUDE_NAME_RE = re.compile(r"\.\d{8}-\d{6}\.")

# storage 里只带这四份（决定行为），其余全是本机数据
STORAGE_KEEP = (
    "rules_snapshot.json",            # ContractMind 19 条规则 → 框选结论一致
    "contractmind_taxonomy.json",     # 类型 / 理由 / 建议 / 证据信号
    "contractmind_standards.json",    # 标准条款库
    "settings.json",                  # 自动归档开关、外观、监控范围（不含任何个人数据）
)

# 文档脱敏：把本机绝对路径换成占位符（先长后短，别让短串吃掉长串）
TEXT_REDACT = (
    (r"F:\\fwwb\\ContractMind", "<ContractMind 安装目录>"),
    (r"F:/fwwb/ContractMind", "<ContractMind 安装目录>"),
    (r"F:\\fwwb\\human machine collaboration", "<本项目目录>"),
    (r"F:/fwwb/human machine collaboration", "<本项目目录>"),
    (r"F:\\fwwb", "<工作目录>"),
    (r"F:/fwwb", "<工作目录>"),
)
REDACT_SUFFIXES = {".md", ".txt"}

# 审计：任何一条命中就中止打包
SECRET_PATTERNS = (
    ("API Key 疑似泄漏", re.compile(r"sk-[A-Za-z0-9_\-]{12,}")),
    ("演示口令泄漏", re.compile(r"Demo@2026!")),
    ("明文口令赋值", re.compile(r"(?i)\bpassword\s*[:=]\s*[\"'][^\"'\s]{4,}[\"']")),
    ("本机用户名", re.compile(r"Zz200")),
    ("本机绝对路径（文档/源码里残留）", re.compile(r"[Ff]:[\\/]{1,2}fwwb")),
    ("他人机器绝对路径", re.compile(r"C:[\\/]{1,2}Users[\\/]{1,2}[A-Za-z0-9_.\-]+")),
)
SECRET_SCAN_SUFFIXES = {".py", ".md", ".txt", ".json", ".bat", ".cmd", ".ps1", ".html", ".yaml", ".yml", ".toml", ".cfg", ".ini"}
# 审计器自己必然包含上面这些模式的正则字面量，扫自己一定会误报；只豁免这一个文件。
AUDIT_EXEMPT = {"scripts/make_package.py"}


# ---------------------------------------------------------------------- 工具

def iter_files(base: Path):
    for p in sorted(base.rglob("*")):
        if p.is_dir():
            continue
        if any(part in EXCLUDE_DIR_NAMES for part in p.relative_to(base).parts[:-1]):
            continue
        if p.name in EXCLUDE_NAMES or p.suffix.lower() in EXCLUDE_SUFFIXES:
            continue
        if p.name.startswith(EXCLUDE_NAME_PREFIXES) or EXCLUDE_NAME_RE.search(p.name):
            continue
        yield p


def copy_tree(src: Path, dst: Path, log: list[str]) -> int:
    n = 0
    for p in iter_files(src):
        rel = p.relative_to(src)
        out = dst / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        if p.suffix.lower() in REDACT_SUFFIXES:
            text = p.read_text(encoding="utf-8", errors="replace")
            new = text
            for pat, rep in TEXT_REDACT:
                new = re.sub(pat, rep, new)
            if new != text:
                log.append(f"脱敏 {rel}")
            out.write_bytes(new.encode("utf-8"))
        else:
            shutil.copy2(p, out)
        n += 1
    return n


def copy_snapshot(src: Path, dst: Path) -> None:
    """复制快照，并把 `source` 里我这台机器的绝对路径改成 <ContractMind>/ 相对路径。

    代码只依赖 `source_sha256_16`（快照新旧判定），`source` 纯属说明性元数据，
    所以这里改写不会影响行为——但能避免把我的目录结构带给别人。
    """
    data = json.loads(src.read_text(encoding="utf-8"))
    source = str(data.get("source") or "")
    m = re.search(r"[Cc]ontract[Mm]ind[\\/](.+)$", source)
    if m:
        data["source"] = "<ContractMind>/" + m.group(1).replace("\\", "/")
        data["note"] = (str(data.get("note") or "") +
                        "（本快照在交付方机器上导出，source 已改为占位路径；连上你自己的 ContractMind 后可重新拉取）").strip()
    dst.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def sha16(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def audit(base: Path) -> tuple[list[str], list[str]]:
    """返回 (问题, 概览)。问题非空 → 中止。"""
    problems: list[str] = []
    stats: list[str] = []

    for p in base.rglob("*"):
        rel = p.relative_to(base)
        if p.is_dir():
            if p.name in {"__pycache__", ".venv", "logs", "probes"}:
                problems.append(f"不该出现的目录：{rel}")
            continue
        if p.name in {"contractmind_session.bin"} or p.suffix.lower() in {".db", ".db-wal", ".db-shm", ".pyc"}:
            problems.append(f"不该出现的文件：{rel}")
        if p.stat().st_size > 8 * 1024 * 1024:
            problems.append(f"异常大的文件（{p.stat().st_size // 1024 // 1024} MB）：{rel}")
        if p.suffix.lower() in SECRET_SCAN_SUFFIXES:
            if str(rel).replace("\\", "/") in AUDIT_EXEMPT:
                continue
            text = p.read_text(encoding="utf-8", errors="replace")
            for label, pat in SECRET_PATTERNS:
                m = pat.search(text)
                if m:
                    line = text[:m.start()].count("\n") + 1
                    problems.append(f"{label}：{rel} 第 {line} 行 → {m.group(0)[:60]}")

    files = [p for p in base.rglob("*") if p.is_file()]
    total = sum(p.stat().st_size for p in files)
    stats.append(f"文件 {len(files)} 个，合计 {total / 1024 / 1024:.2f} MB")
    for sub in sorted({p.relative_to(base).parts[0] for p in files}):
        if (base / sub).is_dir():
            sfiles = [p for p in (base / sub).rglob("*") if p.is_file()]
            size = sum(p.stat().st_size for p in sfiles)
            stats.append(f"  {sub}/ ：{len(sfiles)} 个文件，{size / 1024:.0f} KB")
    return problems, stats


def write_manifest(base: Path, name: str, redacted: list[str], stats: list[str], zip_path: Path | None) -> None:
    lines = [
        "ContractSentinel 交付包 · 打包信息",
        "=" * 60,
        f"包名      ：{name}",
        f"打包时间  ：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"打包来源  ：（本机项目目录，路径已刻意不写入本文件）",
        f"运行环境  ：Python 3.11.9 · Windows x64（依赖版本见 requirements.txt）",
        "",
        "【包含】",
        "  sentinel/   组件源码（覆盖层 / 文档级筛选 / 定位 / 面板 / 同步门面）",
        "  scripts/    命令行工具与全部自检脚本（自检.bat 会依次跑它们）",
        "  docs/       设计与验证文档（已把本机绝对路径替换为占位符）",
        "  samples/    演示用示例合同（docx / pdf / txt / html / png）",
        "  storage/    只放决定使用效果的四份文件：",
    ]
    for f in STORAGE_KEEP:
        p = base / "storage" / f
        if p.is_file():
            note = ""
            if f.endswith(".json") and f != "settings.json":
                try:
                    d = json.loads(p.read_text(encoding="utf-8"))
                    note = f" · 版本 {d.get('version') or d.get('source_sha256_16') or '—'}"
                except Exception:                       # noqa: BLE001
                    note = ""
            lines.append(f"      storage/{f}  （{p.stat().st_size // 1024} KB，sha256:{sha16(p)}{note}）")
    lines += [
        "",
        "【刻意不带】",
        "  .venv/                     1.1 GB 本机环境，对方用 首次安装.bat 重建",
        "  storage 的其余文件          合同库 / 决策库 / 缓存 / 测试报告 = 只属于我这台机器",
        "  storage/contractmind_session.bin  登录凭据（DPAPI 加密且绑定本机账号），对方自己登录",
        "  logs/ probes/ boxes       本机运行日志与探针产物",
        "  __pycache__ / *.pyc       编译缓存",
        "",
        "【关键差异说明】",
        "  * 组件里的 ContractMind 路径**不写死**：自动发现 → storage/contractmind_root.txt",
        "    → storage/settings.json 的 sync.contractmind_root → 环境变量 CONTRACTMIND_ROOT。",
        "  * storage/settings.json 里的悬浮球坐标会在载入时夹回对方屏幕内（clamp_to_screen），",
        "    所以即使屏幕尺寸不同也不会跑到看不见的地方。",
        "  * ContractMind 的 .env、数据库、账号一概不带；对方连自己的那套。",
        "",
        "【本次脱敏】",
    ]
    lines += [f"  {x}" for x in redacted] or ["  （无需脱敏）"]
    lines += ["", "【成品构成】"]
    lines += [f"  {x}" for x in stats]
    if zip_path is not None:
        lines += ["", f"【压缩包】{zip_path.name}（{zip_path.stat().st_size / 1024 / 1024:.2f} MB，UTF-8 文件名）"]
    lines += [
        "",
        "【对方怎么用】",
        "  1) 解压到任意目录（不要放在 ContractMind 目录里面）",
        "  2) 双击 首次安装.bat      —— 建 .venv 并装依赖（需要已安装 Python 3.11）",
        "  3) 双击 配置ContractMind路径.bat  —— 若第 2 步没自动找到 ContractMind",
        "  4) 启动 ContractMind 后端，再双击 启动组件.bat",
        "  详见 接收方必读.md。",
    ]
    (base / "打包信息.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def make_zip(base: Path, zip_path: Path) -> None:
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for p in sorted(base.rglob("*")):
            if p.is_file():
                zf.write(p, arcname=str(Path(base.name) / p.relative_to(base)))


# ---------------------------------------------------------------------- 主流程

def main() -> int:
    ap = argparse.ArgumentParser(description="打包 ContractSentinel 交付副本")
    ap.add_argument("--out", default=str(ROOT / "dist"), help="输出目录，默认 dist\\")
    ap.add_argument("--name", default=None, help="包名，默认 ContractSentinel-<日期>")
    ap.add_argument("--no-zip", action="store_true", help="只生成目录，不压缩")
    ap.add_argument("--force", action="store_true", help="覆盖同名成品目录")
    args = ap.parse_args()

    name = args.name or f"ContractSentinel-{time.strftime('%Y%m%d')}"
    out_root = Path(args.out)
    base = out_root / name
    if base.exists():
        if not args.force:
            print(f"{NO} 已存在：{base}（要覆盖请加 --force）")
            return 1
        shutil.rmtree(base)
    base.mkdir(parents=True)

    print("=" * 72)
    print(f"打包 {name}")
    print("=" * 72)

    redacted: list[str] = []
    copied = 0
    for d in INCLUDE_DIRS:
        src = ROOT / d
        if not src.is_dir():
            print(f"{WARN} 缺少目录，跳过：{d}")
            continue
        n = copy_tree(src, base / d, redacted)
        copied += n
        print(f"  {d + '/':<12} {n:4} 个文件")
    for f in INCLUDE_FILES:
        src = ROOT / f
        if not src.is_file():
            print(f"{WARN} 缺少文件，跳过：{f}")
            continue
        text = src.read_text(encoding="utf-8", errors="replace")
        new = text
        for pat, rep in TEXT_REDACT:
            new = re.sub(pat, rep, new)
        if new != text:
            redacted.append(f)
        (base / f).write_text(new, encoding="utf-8")
        copied += 1
        print(f"  {f:<28} 已放入")

    # storage：只放决定行为的四份
    (base / "storage").mkdir(exist_ok=True)
    for f in STORAGE_KEEP:
        src = ROOT / "storage" / f
        if not src.is_file():
            print(f"{NO} 缺少必要文件 storage/{f}，打包中止")
            return 1
        if f.endswith(".json") and f not in ("settings.json", "rules_snapshot.json"):
            copy_snapshot(src, base / "storage" / f)
        else:
            shutil.copy2(src, base / "storage" / f)
    settings = json.loads((base / "storage" / "settings.json").read_text(encoding="utf-8"))
    settings.setdefault("sync", {})["contractmind_root"] = ""      # 绝不带我的路径
    (base / "storage" / "settings.json").write_text(
        json.dumps(settings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"  storage/     {len(STORAGE_KEEP)} 个文件（含自动归档开关与快照）")

    problems, stats = audit(base)
    write_manifest(base, name, redacted, stats, None)
    problems2, stats = audit(base)                 # 打包信息写完再审一次
    problems += [p for p in problems2 if p not in problems]
    if problems:
        print(f"\n{NO} 审计未通过，已中止打包：")
        for p in sorted(set(problems)):
            print("   - " + p)
        return 2
    print(f"\n{OK} 审计通过：无凭据、无个人数据、无本机绝对路径残留")

    zip_path = None
    if not args.no_zip:
        zip_path = out_root / f"{name}.zip"
        make_zip(base, zip_path)
        write_manifest(base, name, redacted, stats, zip_path)
        print(f"{OK} 压缩包：{zip_path}（{zip_path.stat().st_size / 1024 / 1024:.2f} MB）")

    print(f"{OK} 成品目录：{base}")
    for line in stats:
        print("   " + line)
    print(f"\n下一步：把 {'压缩包' if zip_path else '成品目录'} 交给对方，"
          f"对方按 首次安装.bat → 配置ContractMind路径.bat → 启动组件.bat 走。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
