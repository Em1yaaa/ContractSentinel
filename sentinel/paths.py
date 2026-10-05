"""ContractMind 位置解析。

打包给别人之后，对方的 ContractMind 不一定和我这台机器一个路径，所以组件里
所有"要去读对方 ContractMind 文件"的地方都必须走这里，而不是写死路径。

解析顺序（先到先用，都要通过 ContractMind 目录特征校验）：

1. 环境变量 ``CONTRACTMIND_ROOT``（也有 ``CONTRACTMIND_HOME`` 别名）
2. ``storage/contractmind_root.txt``（安装时由"配置ContractMind路径.bat"写入，最直观）
3. ``storage/settings.json`` 的 ``sync.contractmind_root``
4. 自动发现：项目同级 / 项目上级 / 桌面 / 用户目录 / 各盘根目录下的 ``ContractMind``

找不到时 ``contractmind_root()`` 返回 ``None``；调用方要么提示用户配置，
要么用 ``contractmind_home()`` 拿一个"猜测位置"（可能不存在）来做 exists() 判断。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
HINT_FILE = PROJECT_ROOT / "storage" / "contractmind_root.txt"

ENV_KEYS = ("CONTRACTMIND_ROOT", "CONTRACTMIND_HOME", "CONTRACTMIND_PATH")

# 自动发现时穷举的子路径（相对某个搜索基点）
SEARCH_SUFFIXES = (
    ("ContractMind",),
    ("fwwb", "ContractMind"),
    ("projects", "ContractMind"),
    ("code", "ContractMind"),
    ("work", "ContractMind"),
    ("Documents", "ContractMind"),
    ("Downloads", "ContractMind"),
)

_UNSET = object()
_cache: dict = {"value": _UNSET, "tried": ()}


# --------------------------------------------------------------------- 校验

def looks_like_contractmind(path: Path | str | None) -> bool:
    """目录特征校验：像 ContractMind 才算数，避免误认同名空目录。"""
    if not path:
        return False
    try:
        p = Path(path)
    except (TypeError, ValueError):
        return False
    if not p.is_dir():
        return False
    if (p / "backend" / "app" / "main.py").is_file():
        return True
    if (p / "backend" / "app").is_dir():
        return True
    return (p / "backend").is_dir() and (p / "frontend").is_dir()


# --------------------------------------------------------------- 显式配置项

def _from_env() -> Path | None:
    for key in ENV_KEYS:
        raw = (os.environ.get(key) or "").strip().strip('"')
        if raw:
            return Path(raw).expanduser()
    return None


def _from_hint_file() -> Path | None:
    try:
        if not HINT_FILE.is_file():
            return None
    except OSError:
        return None
    try:
        text = HINT_FILE.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        line = line.strip().strip('"')
        if line and not line.startswith("#"):
            return Path(line).expanduser()
    return None


def _from_settings() -> Path | None:
    try:
        from . import config  # 延迟导入，避免和 config 互相 import
    except Exception:
        return None
    try:
        settings = config.Settings.load()
    except Exception:
        return None
    raw = (getattr(settings.sync, "contractmind_root", "") or "").strip()
    return Path(raw).expanduser() if raw else None


def configured_root() -> Path | None:
    """只取显式配置（环境变量 / 配置文件 / settings.json），不做存在性校验。"""
    return _from_env() or _from_hint_file() or _from_settings()


# ----------------------------------------------------------------- 自动发现

def _desktop_dir() -> Path | None:
    try:  # 桌面可能被重定向（本机就在 F:\），必须问系统而不是猜
        import ctypes

        buf = ctypes.create_unicode_buffer(260)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x0010, None, 0, buf) == 0 and buf.value:
            return Path(buf.value)
    except Exception:
        pass
    home = Path.home()
    for name in ("Desktop", "桌面"):
        if (home / name).is_dir():
            return home / name
    return None


def _local_drive_roots() -> list[Path]:
    """本地固定/可移动盘根目录。

    刻意跳过网络盘（GetDriveTypeW == 4）：对方机器上若有已断开的映射盘，
    对它做 is_dir() 会卡住好几秒，启动时不该出现这种情况。
    """
    try:
        import ctypes

        mask = ctypes.windll.kernel32.GetLogicalDrives()
        get_type = ctypes.windll.kernel32.GetDriveTypeW
        get_type.argtypes = [ctypes.c_wchar_p]
        get_type.restype = ctypes.c_uint
        out: list[Path] = []
        for i in range(26):
            if not (mask & (1 << i)):
                continue
            root = f"{chr(65 + i)}:\\"
            if get_type(root) in (2, 3):          # 2=可移动 3=固定
                out.append(Path(root))
        if out:
            return out
    except Exception:
        pass
    fallback: list[Path] = []
    for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        try:
            drive = Path(f"{letter}:\\")
            if drive.is_dir():
                fallback.append(drive)
        except OSError:
            continue
    return fallback


def _search_bases() -> list[Path]:
    """搜索基点，去重且保持顺序。"""
    bases: list[Path] = [PROJECT_ROOT, PROJECT_ROOT.parent]
    desktop = _desktop_dir()
    if desktop:
        bases.append(desktop)
        bases.append(desktop.parent)
    bases.append(Path.home())
    bases.append(Path.cwd())
    bases.extend(_local_drive_roots())

    seen: set[str] = set()
    out: list[Path] = []
    for base in bases:
        try:
            key = str(base.resolve()).lower()
        except OSError:
            key = str(base).lower()
        if key not in seen:
            seen.add(key)
            out.append(base)
    return out


def _candidates() -> list[Path]:
    cands: list[Path] = []
    bases = _search_bases()
    for base in bases:
        for suffix in SEARCH_SUFFIXES:
            cands.append(base.joinpath(*suffix))
    # 兜底：对方可能把 ContractMind 放在某个盘根下的任意一层目录里（例如 D:\我的项目\ContractMind）。
    # 只扫盘根的直接子目录，深度固定为 2，控制在几十次 stat 之内。
    for base in bases:
        if not _is_drive_root(base):
            continue
        try:
            children = [c for c in base.iterdir() if c.is_dir()]
        except OSError:
            continue
        for child in children:
            cands.append(child / "ContractMind")
    return cands


def _is_drive_root(path: Path) -> bool:
    return bool(re.fullmatch(r"[A-Za-z]:\\?", str(path)))


# ------------------------------------------------------------------- 对外 API

def contractmind_root(refresh: bool = False) -> Path | None:
    """定位 ContractMind 根目录；找不到返回 None。结果会缓存。"""
    if not refresh and _cache["value"] is not _UNSET:
        return _cache["value"]  # type: ignore[return-value]

    tried: list[Path] = []
    found: Path | None = None

    explicit = configured_root()
    if explicit is not None:
        tried.append(explicit)
        if looks_like_contractmind(explicit):
            found = explicit

    # 显式配置了但目录不像 ContractMind（多半是打错字）：不硬用，继续自动发现，
    # 但在 describe() 里把这件事说出来。
    explicit_invalid = explicit is not None and found is None
    if found is None:
        for cand in _candidates():
            tried.append(cand)
            if looks_like_contractmind(cand):
                found = cand
                break

    _cache["value"] = found
    _cache["explicit"] = explicit
    _cache["explicit_invalid"] = explicit_invalid
    _cache["tried"] = tuple(tried)
    return found


def contractmind_home() -> Path:
    """永远返回一个 Path：定位到了就是它，否则是"项目同级的 ContractMind"猜测位置。

    给那些只需要 ``.exists()`` 判断、不希望处理 None 的老代码用。
    """
    found = contractmind_root()
    if found is not None:
        return found
    return PROJECT_ROOT.parent / "ContractMind"


def app_dir() -> Path:
    """ContractMind 的 ``backend/app`` 目录（只读用途：taxonomy.py 等）。"""
    return contractmind_home() / "backend" / "app"


def backend_dir() -> Path:
    return contractmind_home() / "backend"


def dist_dir() -> Path:
    return contractmind_home() / "frontend" / "dist"


def tried_paths() -> tuple[Path, ...]:
    """上次定位时依次尝试过的位置（诊断用）。"""
    contractmind_root()
    return tuple(_cache["tried"])  # type: ignore[arg-type]


def set_root(path: Path | str | None) -> Path:
    """把 ContractMind 位置写进 storage/contractmind_root.txt 并刷新缓存。"""
    if path is None or not str(path).strip():
        if HINT_FILE.exists():
            HINT_FILE.unlink()
    else:
        clean = str(path).strip().strip('"').strip("'")
        HINT_FILE.parent.mkdir(parents=True, exist_ok=True)
        HINT_FILE.write_text(
            "# ContractMind 根目录；本文件由 配置ContractMind路径.bat 生成，也可手工编辑。\n"
            "# 每行一个路径，以 # 开头的行为注释。\n"
            f"{clean}\n",
            encoding="utf-8",
        )
    reset_cache()
    return contractmind_home()


def reset_cache() -> None:
    _cache["value"] = _UNSET
    _cache["tried"] = ()
    _cache.pop("explicit", None)
    _cache.pop("explicit_invalid", None)


def describe() -> str:
    """一句话说明当前定位结果，给面板/日志用。"""
    found = contractmind_root()
    if found is None:
        return "未找到 ContractMind（请运行 配置ContractMind路径.bat）"
    src = "环境变量" if _from_env() else ("配置文件" if _from_hint_file() else ("设置" if _from_settings() else "自动发现"))
    if _cache.get("explicit_invalid"):
        return f"{found}（{src}；⚠ 配置的路径无效已忽略）"
    return f"{found}（{src}）"
