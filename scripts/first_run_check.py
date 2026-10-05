"""首次运行环境自检：装完依赖、拿到别人电脑上之后，先跑这个。

它回答四个问题：
  ① 运行环境对不对（Python 版本 / 虚拟环境 / 依赖 / OCR 推理后端）
  ② ContractMind 在哪儿、找没找到、后端起没起
  ③ 决定"框选结论"的数据快照在不在（规则 / 类型 / 标准条款）
  ④ 能不能写 storage、有没有别的实例正在跑

用法（在本项目目录下）：
  .venv\\Scripts\\python.exe scripts\\first_run_check.py
  .venv\\Scripts\\python.exe scripts\\first_run_check.py --json     # 机器可读

**只读**：除了一行 storage 可写性探测文件（随即删除）外不改任何东西。
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

OK = "\u2705"
NO = "\u274c"
WARN = "\u26a0"
RESULTS: list[tuple[str, str, str]] = []      # (级别 ok/warn/fail, 项目, 说明)


def add(level: str, name: str, detail: str = "") -> None:
    RESULTS.append((level, name, detail))


# --------------------------------------------------------------- ① 运行环境

def check_python() -> None:
    v = sys.version_info
    if (v.major, v.minor) == (3, 11):
        add("ok", f"Python {v.major}.{v.minor}.{v.micro}", str(Path(sys.executable)))
    else:
        add("fail", f"Python {v.major}.{v.minor}.{v.micro}（需要 3.11）",
            f"当前解释器：{sys.executable}；请用 首次安装.bat 重建 .venv")
    if sys.prefix != getattr(sys, "base_prefix", sys.prefix):
        add("ok", "虚拟环境", sys.prefix)
    else:
        add("warn", "未在虚拟环境中运行", "建议用 .venv\\Scripts\\python.exe 运行")


DEP_GROUPS = (
    ("界面 (PySide6)", ("PySide6.QtWidgets", "PySide6.QtCore", "PySide6.QtGui")),
    ("截屏/图像 (mss, numpy, cv2, PIL)", ("mss", "numpy", "cv2", "PIL")),
    ("OCR (rapidocr + onnxruntime)", ("rapidocr_onnxruntime", "onnxruntime")),
    ("Windows 接口 (win32, uiautomation)", ("win32api", "win32crypt", "uiautomation")),
    ("网络 (httpx)", ("httpx",)),
    ("文档读取 (fitz, docx)", ("fitz", "docx")),
    ("几何 (shapely)", ("shapely",)),
)


def check_deps() -> list[str]:
    import importlib

    missing: list[str] = []
    for label, mods in DEP_GROUPS:
        bad = []
        for m in mods:
            try:
                importlib.import_module(m)
            except Exception as exc:                     # noqa: BLE001
                bad.append(f"{m}({type(exc).__name__})")
        if bad:
            missing.extend(bad)
            add("fail", f"依赖缺失 · {label}", "、".join(bad))
        else:
            add("ok", f"依赖可用 · {label}", "")
    return missing


def check_ort() -> None:
    try:
        import onnxruntime as ort
    except Exception as exc:                             # noqa: BLE001
        add("fail", "onnxruntime 不可用", f"{type(exc).__name__}: {exc}")
        return
    providers = ort.get_available_providers()
    add("ok", f"onnxruntime {ort.__version__}",
        "可用后端 " + "、".join(providers)
        + "（rapidocr 默认只启用 CPUExecutionProvider，除非显式开 use_dml/use_cuda；下面的实测会打实际后端）")


def _probe_image():
    """做一张带文字的测试图，用来真跑一次 OCR（不依赖任何外部文件）。"""
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGB", (760, 200), "white")
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.load_default(size=44)
    except TypeError:                                    # 老版本 Pillow
        font = ImageFont.load_default()
    draw.text((24, 40), "CONTRACT RISK TEST 2026", fill="black", font=font)
    draw.text((24, 110), "Party A shall pay within 30 days.", fill="black", font=font)
    return np.array(img)[:, :, ::-1].copy()              # RGB → BGR


def check_ocr_engine() -> None:
    """真建一次引擎、真跑一次推理：OCR 是"框在原文上"的命门，必须实测而不是只查 import。"""
    try:
        from rapidocr_onnxruntime import RapidOCR
    except Exception as exc:                             # noqa: BLE001
        add("fail", "OCR 引擎不可用", f"rapidocr 导入失败：{type(exc).__name__}: {exc}")
        return
    try:
        import time

        img = _probe_image()
        t0 = time.perf_counter()
        engine = RapidOCR(intra_op_num_threads=2)
        build_ms = (time.perf_counter() - t0) * 1000.0
        t1 = time.perf_counter()
        raw, _ = engine(img)
        run_ms = (time.perf_counter() - t1) * 1000.0
    except Exception as exc:                             # noqa: BLE001
        add("fail", "OCR 引擎不可用",
            f"{type(exc).__name__}: {exc}；可执行 .venv\\Scripts\\pip uninstall -y onnxruntime-directml 退回 CPU 再试")
        return

    used = ""
    for attr in ("text_det", "text_rec"):
        holder = getattr(engine, attr, None)
        inner = getattr(holder, "session", None)
        real = getattr(inner, "session", None)
        try:
            provs = real.get_providers()
        except Exception:                                # noqa: BLE001
            continue
        used = "、".join(provs)
        break
    hits = len(raw or [])
    add("ok", "OCR 引擎实测通过",
        f"建引擎 {build_ms:.0f} ms · 推理 {run_ms:.0f} ms · 识别到 {hits} 行"
        + (f" · 实际后端 {used}" if used else ""))
    if run_ms > 4000:
        add("warn", "OCR 推理偏慢",
            f"单帧 {run_ms / 1000:.1f} s。若想更快可试 .venv\\Scripts\\pip uninstall -y onnxruntime-directml（退回 CPU 版）")


# ------------------------------------------------------------ ② ContractMind

def check_contractmind() -> None:
    from sentinel import config, paths

    found = paths.contractmind_root()
    if found is None:
        add("fail", "ContractMind 位置", "未找到；请运行 配置ContractMind路径.bat，或设环境变量 CONTRACTMIND_ROOT")
        tried = paths.tried_paths()[:4]
        if tried:
            add("warn", "已尝试的位置", "；".join(str(p) for p in tried) + " …")
    else:
        add("ok", "ContractMind 位置", paths.describe())

    app = paths.app_dir()
    for label, p in (("backend/app", app),
                     ("taxonomy.py（类型/理由/建议来源）", app / "risk_engine" / "taxonomy.py"),
                     ("frontend/dist（前端页面）", paths.dist_dir())):
        if p.exists():
            add("ok", f"ContractMind {label}", "")
        else:
            add("warn", f"ContractMind {label} 不存在", str(p))

    base = config.Settings.load().sync.contractmind_base_url
    host, port = "127.0.0.1", 8000
    try:
        from urllib.parse import urlparse

        u = urlparse(base)
        host = u.hostname or host
        port = u.port or port
    except Exception:                                    # noqa: BLE001
        pass
    try:
        with socket.create_connection((host, port), timeout=2.0):
            add("ok", f"ContractMind 后端在线 {host}:{port}", base)
            return
    except OSError as exc:
        add("warn", f"ContractMind 后端未监听 {host}:{port}",
            f"{type(exc).__name__}；自动归档/后台结论需要它先启动（见 接收方必读.md）")


# ----------------------------------------------------------------- ③ 数据快照

SNAPSHOTS = (
    ("storage/rules_snapshot.json", "风险规则（框选结论的依据）"),
    ("storage/contractmind_taxonomy.json", "风险类型 / 理由 / 建议 / 证据信号"),
    ("storage/contractmind_standards.json", "标准条款库"),
)


def check_snapshots() -> None:
    import hashlib

    for rel, label in SNAPSHOTS:
        p = ROOT / rel
        if not p.is_file():
            add("warn", f"快照缺失 · {label}", f"{rel}（组件会用内置兜底，建议在面板里重新拉取）")
            continue
        raw = p.read_bytes()
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:                                # noqa: BLE001
            data = {}
        version = (data.get("version") or data.get("source_sha256_16") or "")
        note = f"sha256:{hashlib.sha256(raw).hexdigest()[:16]}"
        if version:
            note = f"版本 {version} · {note}"
        add("ok", f"快照 · {label}", f"{rel} · {len(raw) // 1024} KB · {note}")


# --------------------------------------------------------- ④ 可写性 / 单实例

def check_runtime() -> None:
    from sentinel import config

    try:
        config.ensure_dirs()
        with tempfile.NamedTemporaryFile(dir=config.STORAGE_DIR, prefix=".writetest", delete=True):
            pass
        add("ok", "storage 可写", str(config.STORAGE_DIR))
    except Exception as exc:                             # noqa: BLE001
        add("fail", "storage 不可写", f"{type(exc).__name__}: {exc}")

    try:
        from sentinel.winapi import acquire_single_instance

        if acquire_single_instance("ContractSentinelFirstRunCheck"):
            add("ok", "单实例锁可用", "同一时刻只会有一个覆盖层实例")
        else:
            add("warn", "单实例锁被占用", "可能已有组件在跑（这是正常的）")
    except Exception as exc:                             # noqa: BLE001
        add("warn", "单实例锁检查跳过", f"{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------- 主流程

def main() -> int:
    ap = argparse.ArgumentParser(description="ContractSentinel 首次运行环境自检")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--no-ocr", action="store_true", help="跳过 OCR 实测（更快）")
    args = ap.parse_args()

    add("ok", "项目目录", str(ROOT))
    check_python()
    missing = check_deps()
    check_ort()
    if not args.no_ocr:
        check_ocr_engine()
    check_contractmind()
    check_snapshots()
    check_runtime()

    fails = [r for r in RESULTS if r[0] == "fail"]
    warns = [r for r in RESULTS if r[0] == "warn"]

    if args.json:
        print(json.dumps({
            "project_root": str(ROOT),
            "results": [{"level": lv, "name": n, "detail": d} for lv, n, d in RESULTS],
            "fail": len(fails), "warn": len(warns), "missing_deps": missing,
        }, ensure_ascii=False, indent=2))
        return 1 if fails else 0

    print("=" * 72)
    print("ContractSentinel 首次运行环境自检")
    print("=" * 72)
    mark = {"ok": OK, "warn": WARN, "fail": NO}
    for level, name, detail in RESULTS:
        line = f" {mark.get(level, '?')} {name}"
        if detail:
            line += f" — {detail}"
        print(line)
    print("-" * 72)
    if fails:
        print(f"结论：{len(fails)} 项不通过、{len(warns)} 项提醒。先按上面的提示处理，再运行 启动组件.bat。")
        if missing:
            print("依赖缺失时执行：.venv\\Scripts\\python.exe -m pip install -r requirements.txt")
    elif warns:
        print(f"结论：核心环境就绪（{len(warns)} 项提醒，多为「ContractMind 后端还没启动」这类可后补项）。")
        print("下一步：启动 ContractMind 后端 → 运行 启动组件.bat → 在面板里登录并打开自动归档。")
    else:
        print("结论：全部通过。直接运行 启动组件.bat 即可。")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
