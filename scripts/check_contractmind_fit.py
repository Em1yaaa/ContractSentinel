"""向 ContractMind 对齐的核对脚本（**只读**，绝不修改对方任何文件）。

ContractMind 是唯一事实来源，本项目只是它的一个组件；本脚本核对四条契约：

  ① 风险类型：对方 `risk_engine/taxonomy.py::CANONICAL_RISK_NAMES` ↔ 我们 `sentinel/taxonomy.py`
  ② 评分口径：对方 `risk_engine/scoring.py` 的主权重 / 缺失权重 / 各封顶 ↔ 我们的常
  ③ 同步端点：我们调用的接口是否真存在于对方的路由表（按 `include_router(prefix=...)` 拼全路径）
  ④ 额外对齐面：对方的证据信号 / 理由覆盖 / 建议覆盖三张表 + 按前缀归纳的功能清单

用法：.venv\\Scripts\\python.exe scripts\\check_contractmind_fit.py
"""

from __future__ import annotations

import re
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

from sentinel.paths import app_dir, contractmind_home  # noqa: E402

CM = contractmind_home()          # 可配置 / 自动发现，不写死路径
CM_APP = app_dir()

from sentinel import taxonomy  # noqa: E402

# 我们需要对方提供的接口（路径以对方路由表为准，2026-10 实读源码确认）：
#   (我们应调用的真实路径, 说明, 匹配后缀)
ENDPOINTS: list[tuple[str, str, str]] = [
    ("/api/v1/health", "健康检查", "/health"),
    ("/api/v1/auth/login", "登录换 JWT", "/auth/login"),
    ("/api/v1/risk-rules", "规则库快照（GET 列表）", "/risk-rules"),
    ("/api/v1/contracts", "合同档案（GET 列表）", "/contracts"),
    ("/api/v1/contracts/upload", "合同归档上传", "/contracts/upload"),
    ("/api/v1/contracts/{contract_id}/review", "触发评审", "/review"),
    ("/api/v1/contracts/{contract_id}/review-status", "评审进度", "/review-status"),
    ("/api/v1/contracts/{contract_id}/report/pdf", "评审报告导出", "/report/pdf"),
    ("/api/v1/risks/{risk_id}", "风险详情", "/risks/"),
    ("/api/v1/risks/{risk_id}/feedback", "评审反馈回传", "/feedback"),
]


def _load(name: str):
    """按需 import 对方的纯定义模块（只读源码，不起服务、不连库）。"""
    if str(CM_APP) not in sys.path:
        sys.path.insert(0, str(CM_APP))
    mod = __import__(f"risk_engine.{name}", fromlist=["*"])
    return mod


def cm_risk_types() -> dict[str, str]:
    try:
        cm_tax = _load("taxonomy")
    except Exception as exc:
        print(f"    （risk_engine.taxonomy 导入失败：{type(exc).__name__}: {exc}）")
        return {}
    for attr in ("CANONICAL_RISK_NAMES", "RISK_TYPES"):
        d = dict(getattr(cm_tax, attr, {}) or {})
        if d:
            return {str(k): str(v) for k, v in d.items()}
    return {}


def cm_taxonomy_tables() -> dict[str, int]:
    """对方 taxonomy 里的其它对齐面：别名/聚合/系统性失衡/证据信号/理由与建议覆盖。"""
    out: dict[str, int] = {}
    try:
        cm_tax = _load("taxonomy")
    except Exception:
        return out
    for attr in ("RISK_TYPE_ALIASES", "RISK_NAME_ALIASES", "AGGREGATE_RISK_TYPES",
                 "SYSTEMIC_IMBALANCE_TYPES", "RISK_EVIDENCE_SIGNALS",
                 "RISK_REASON_OVERRIDES", "RISK_SUGGESTION_OVERRIDES"):
        val = getattr(cm_tax, attr, None)
        if val is not None:
            try:
                out[attr] = len(val)
            except TypeError:
                out[attr] = -1
    return out


def cm_scoring() -> dict[str, object]:
    """不写死常量名：扫描所有"三键字典"取主/缺失权重（按 HIGH 大小区分），封顶按 `*CAP*` 抓。"""
    path = CM_APP / "risk_engine" / "scoring.py"
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8", errors="replace")
    dicts: list[tuple[str, dict[str, int]]] = []
    for m in re.finditer(r"([A-Z_]+)\s*[:=]\s*\{([^}]*)\}", text):
        d = {k: int(v) for k, v in re.findall(r"(HIGH|MEDIUM|LOW)\W+(\d+)", m.group(2))}
        if len(d) == 3:
            dicts.append((m.group(1), d))
    dicts.sort(key=lambda item: item[1]["HIGH"], reverse=True)
    caps = {n: int(v) for n, v in re.findall(r"([A-Z_]*CAP[A-Z_]*)\s*[:=]\s*(\d+)", text)}
    return {
        "weights": dicts[0][1] if dicts else {},
        "weights_name": dicts[0][0] if dicts else "",
        "missing": dicts[1][1] if len(dicts) > 1 else {},
        "missing_name": dicts[1][0] if len(dicts) > 1 else "",
        "caps": caps,
        "all_dicts": [n for n, _ in dicts],
    }


def cm_routes() -> list[tuple[str, str]]:
    """返回 [(完整路径, 方法)]；前缀来自 `include_router(prefix=...)` 与 APIRouter(prefix=...)。"""
    prefixes = {""}
    entries: list[tuple[str, str]] = []
    for path in CM_APP.rglob("*.py"):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        prefixes.update(re.findall(r'include_router\([^)]*?prefix\s*=\s*"([^"]+)"', text, re.S))
        prefixes.update(re.findall(r'APIRouter\([^)]*?prefix\s*=\s*"([^"]+)"', text, re.S))
        for m in re.finditer(r'@router\.(get|post|put|patch|delete)\(\s*"([^"]*)"', text):
            entries.append((m.group(2), m.group(1).upper()))
    full: list[tuple[str, str]] = []
    for suffix, method in entries:
        for pre in prefixes:
            full.append(((pre.rstrip("/") + "/" + suffix.lstrip("/")).replace("//", "/"), method))
    # 去重（同一条路由可能被多个前缀组合命中）
    seen: set[tuple[str, str]] = set()
    out: list[tuple[str, str]] = []
    for item in full:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def main() -> int:
    ok = True
    print("=" * 68)
    print("  向 ContractMind 对齐核对（只读；ContractMind 为准）")
    print("=" * 68)

    # ① 风险类型
    theirs = cm_risk_types()
    mine = dict(taxonomy.RISK_TYPES)
    same = bool(theirs) and set(theirs) == set(mine) and all(theirs[k] == mine.get(k) for k in theirs)
    ok &= same
    print(f"\n① 风险类型：对方 {len(theirs)} 类 / 我们 {len(mine)} 类 → {'一致 ✓' if same else '不一致 ✗'}")
    for k in sorted(set(theirs) | set(mine)):
        if theirs.get(k) != mine.get(k):
            print(f"    差异 {k}: 对方={theirs.get(k)!r} 我们={mine.get(k)!r}")

    # ② 评分口径
    sc = cm_scoring()
    tw = sc.get("weights") or {}
    tm = sc.get("missing") or {}
    mine_w = dict(taxonomy.SCORE_WEIGHTS)
    mine_m = dict(taxonomy.MISSING_WEIGHTS)
    caps = sc.get("caps") or {}
    weights_ok = bool(tw) and all(tw.get(k) == v for k, v in mine_w.items())
    missing_ok = bool(tm) and all(tm.get(k) == v for k, v in mine_m.items())
    caps_ok = (taxonomy.CLAUSE_CAP in caps.values()) and (taxonomy.TOTAL_CAP in caps.values())
    ok &= weights_ok and missing_ok and caps_ok
    print(f"\n② 评分口径（对方常量：{sc.get('weights_name')} / {sc.get('missing_name')} / {list(caps)}）")
    print(f"   主权重   对方={tw} 我们={mine_w} → {'一致 ✓' if weights_ok else '不一致 ✗'}")
    print(f"   缺失权重 对方={tm} 我们={mine_m} → {'一致 ✓' if missing_ok else '不一致 ✗'}")
    print(f"   封顶     对方={caps} 我们={{'CLAUSE_CAP': {taxonomy.CLAUSE_CAP}, "
          f"'TOTAL_CAP': {taxonomy.TOTAL_CAP}}} → {'一致 ✓' if caps_ok else '不一致 ✗'}")

    # ③ 同步端点
    routes = cm_routes()

    def _norm(path: str) -> str:
        """把 {param} 统一成 *，便于按"形状"比对。"""
        return re.sub(r"\{[^}]+\}", "*", path)

    def _match(suffix: str) -> list[tuple[str, str]]:
        want = _norm(suffix if suffix.endswith("/") else suffix)
        hits = []
        for path, method in routes:
            p = _norm(path)
            if want.endswith("/") or want.endswith("*"):
                ok = p.startswith(want) or p.startswith(want.rstrip("/"))
            else:
                ok = p == want or p.endswith(want)
            if ok:
                hits.append((path, method))
        hits.sort(key=lambda item: (len(item[0]), item[1]), reverse=True)   # 最长/最具体优先
        return hits

    print(f"\n③ 同步端点（对方路由表：{len(routes)} 条 (路径, 方法) 组合；前缀 /api/v1）")
    ep_ok = True
    for wanted, label, suffix in ENDPOINTS:
        hits = _match(suffix)
        ep_ok &= bool(hits)
        show = ", ".join(f"{p} [{m}]" for p, m in hits[:2]) if hits else "（未找到）"
        print(f"    {'✓' if hits else '✗'} {label:<22} {wanted:<42} → {show}")
    ok &= ep_ok

    # ④ 额外对齐面 + 功能清单
    tables = cm_taxonomy_tables()
    print(f"\n④ 对方 taxonomy 的其它对齐面：")
    for name, size in tables.items():
        print(f"    {name:<26} {size} 项")
    groups: dict[str, int] = {}
    for path, _m in routes:
        parts = [p for p in path.split("/") if p]
        key = f"/{parts[1]}" if len(parts) > 1 else "/"
        groups[key] = groups.get(key, 0) + 1
    print("\n   对方功能面（按一级路径归纳，供逐项补全我们缺失的功能）：")
    for key, count in sorted(groups.items(), key=lambda kv: -kv[1]):
        print(f"     {key:<18} {count} 条接口")

    print("\n结论：" + ("①②③ 全部对齐 ✓" if ok else "仍有差异，见上 ✗"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
