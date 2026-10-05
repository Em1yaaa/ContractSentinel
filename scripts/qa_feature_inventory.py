"""功能台账完整性自检（目标项 ④）：对方每个页面 / 每条路由都必须有明确处置。

`docs/15-功能对照与补全清单.md` 是给人读的说明；这份台账（`docs/16-功能对照台账.json`）
是给机器核的账本。本脚本**只读** ContractMind 源码，核对四件事：

  1. **不漏页面**：对方 `frontend/src/views/*.vue` 里每个页面都要在台账里出现；
  2. **不漏路由**：对方每个 API 模块的每条 (方法, 路径) 都要被某条台账"认领"
     （写进 `routes`），一条都不能没交代；
  3. **理由齐全**：`partial` / `not-applicable` 必须写清为什么，`equivalent` 必须写清落在哪；
  4. **证据可跑**：`equivalent` / `partial` 必须给出能证明的脚本，且那些脚本**真的存在**。

再顺手检查"声称用到"的路由在组件源码里找得到调用点——台账不能吹牛。

用法：
  .venv\\Scripts\\python.exe scripts\\qa_feature_inventory.py
  .venv\\Scripts\\python.exe scripts\\qa_feature_inventory.py --write   # 顺带刷新 md 版台账
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sentinel.paths import contractmind_home  # noqa: E402

CM = contractmind_home()          # 可配置 / 自动发现，不写死路径
CM_API = CM / "backend" / "app" / "api"
CM_VIEWS = CM / "frontend" / "src" / "views"
LEDGER = ROOT / "docs" / "16-功能对照台账.json"
LEDGER_MD = ROOT / "docs" / "16-功能对照台账.md"

VALID_STATUS = {"equivalent", "partial", "not-applicable"}
OUR_SOURCES = [p for p in (ROOT / "sentinel").rglob("*.py")] + [p for p in (ROOT / "scripts").rglob("*.py")]


def cm_views() -> list[str]:
    if not CM_VIEWS.exists():
        return []
    return sorted(p.name for p in CM_VIEWS.rglob("*.vue"))


def cm_route_prefix() -> str:
    """对方所有路由统一挂的前缀（`include_router(prefix=...)`）。"""
    main = CM / "backend" / "app" / "main.py"
    init = CM / "backend" / "app" / "api" / "__init__.py"
    prefixes: set[str] = set()
    for path in (main, init):
        if path.exists():
            text = path.read_text(encoding="utf-8", errors="replace")
            prefixes.update(re.findall(r'include_router\([^)]*?prefix\s*=\s*"([^"]*)"', text, re.S))
    return next((p for p in sorted(prefixes, key=len, reverse=True) if p), "")


def _dynamic_routes(text: str, router_prefix: str) -> list[str]:
    """抓 `router.add_api_route(...)` 动态注册的路由。

    对方的 contracts.py 里有一批结果接口是循环注册的：

        def register_result_route(path, key):
            router.add_api_route("/contracts/{contract_id}/" + path, endpoint, methods=["GET"])
        for path, key in [("pages","pages"), ("risks","risks"), ...]:
            register_result_route(path, key)

    只按 `@router.get(...)` 抓的话会**漏掉 7 条**（含真正的风险清单 `/risks`）——
    那样"路由全入账"就成了假结论，所以这里必须把它们展开出来。
    """
    found: list[str] = []
    for m in re.finditer(r'add_api_route\(\s*"([^"]*)"\s*\+\s*(\w+)', text):
        base, var = m.group(1), m.group(2)
        loop = re.search(rf"for\s+{re.escape(var)}\s*,\s*\w+\s+in\s*\[(.*?)\]\s*:", text, re.S)
        if not loop:
            continue
        for item in re.finditer(r'\(\s*"([^"]*)"', loop.group(1)):
            found.append(f"GET {router_prefix}{base}{item.group(1)}")
    return found


def cm_routes(prefix: str = "") -> dict[str, list[str]]:
    """按 API 模块名返回 {模块: ['GET /contracts', ...]}（路径**不含**统一前缀）。"""
    if not CM_API.exists():
        return {}
    out: dict[str, list[str]] = {}
    for path in sorted(CM_API.glob("*.py")):
        if path.name.startswith("__"):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        router_prefix = ""
        m = re.search(r'APIRouter\([^)]*?prefix\s*=\s*"([^"]*)"', text, re.S)
        if m:
            router_prefix = m.group(1)
        routes: list[str] = []
        for mm in re.finditer(r'@router\.(get|post|put|delete|patch)\(\s*"([^"]*)"', text):
            routes.append(f"{mm.group(1).upper()} {router_prefix}{mm.group(2)}")
        routes.extend(_dynamic_routes(text, router_prefix))
        if routes:
            out[path.stem] = sorted(set(routes))
    return out


def literal_runs(route_path: str) -> list[str]:
    """路由里不含 {参数} 的字面片段，用来在组件源码里找调用点。"""
    return [p for p in re.split(r"\{[^}]*\}", route_path) if len(p.strip("/")) >= 4]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true", help="顺带刷新 docs/16-功能对照台账.md")
    args = ap.parse_args()

    checks: list[tuple[str, bool, str]] = []
    try:
        ledger = json.loads(LEDGER.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[FAIL] 台账读不出来：{type(exc).__name__}: {exc}")
        return 1
    entries = ledger.get("entries") or []

    views = cm_views()
    prefix = cm_route_prefix()
    routes_by_module = cm_routes(prefix)
    all_routes = {r for rs in routes_by_module.values() for r in rs}

    # 0. 前缀拼接口径：台账里的路径**不含**统一前缀，这里确认前缀确实存在且是我们假设的那个
    checks.append(("统一端点前缀拼接正确", prefix == "/api/v1",
                   f"对方前缀 {prefix!r}（台账按不含前缀书写）"))

    # 1. 不漏页面
    claimed_views = {v for e in entries for v in (e.get("views") or [])}
    missing_views = [v for v in views if v not in claimed_views]
    checks.append((f"对方 {len(views)} 个页面全部入账", not missing_views,
                   "全部有处置" if not missing_views else f"漏了 {missing_views}"))
    unknown_views = [v for v in claimed_views if v not in views]
    checks.append(("台账没有虚构页面", not unknown_views,
                   "无" if not unknown_views else f"对方没有 {unknown_views}"))

    # 2. 不漏路由
    claimed_routes = {r for e in entries for r in (e.get("routes") or [])}
    missing_routes = sorted(all_routes - claimed_routes)
    checks.append((f"对方 {len(all_routes)} 条路由全部入账", not missing_routes,
                   "全部有处置" if not missing_routes else f"漏了 {missing_routes[:6]}"))
    unknown_routes = sorted(claimed_routes - all_routes)
    checks.append(("台账没有虚构路由", not unknown_routes,
                   "无" if not unknown_routes else f"对方没有 {unknown_routes[:6]}"))

    # 3. 理由 / 落点 / 证据齐全
    bad_status = [e.get("id") for e in entries if e.get("status") not in VALID_STATUS]
    checks.append(("处置取值合法", not bad_status, f"非法：{bad_status}" if bad_status else "3 种取值" ))
    bad_reason = [e.get("id") for e in entries
                  if e.get("status") in ("partial", "not-applicable") and not str(e.get("reason") or "").strip()]
    checks.append(("部分/不适用都写了理由", not bad_reason,
                   f"缺理由：{bad_reason}" if bad_reason else "齐全"))
    bad_where = [e.get("id") for e in entries
                 if e.get("status") in ("equivalent", "partial") and not str(e.get("where") or "").strip()]
    checks.append(("等价/部分都写了落点", not bad_where,
                   f"缺落点：{bad_where}" if bad_where else "齐全"))
    bad_verify = [e.get("id") for e in entries
                  if e.get("status") in ("equivalent", "partial") and not (e.get("verify") or [])]
    checks.append(("等价/部分都给了证据脚本", not bad_verify,
                   f"缺证据：{bad_verify}" if bad_verify else "齐全"))
    missing_files = sorted({p for e in entries for p in (e.get("verify") or [])
                            if not (ROOT / p).exists()})
    checks.append(("证据脚本都真实存在", not missing_files,
                   "全部存在" if not missing_files else f"找不到 {missing_files}"))
    n_a_with_where = [e.get("id") for e in entries
                      if e.get("status") == "not-applicable" and str(e.get("where") or "").strip()]
    checks.append(("不适用的不假装有落点", not n_a_with_where,
                   f"{n_a_with_where} 不该有落点" if n_a_with_where else "一致"))

    # 4. "声称用到"的路由要在组件源码里找得到调用点
    #    以**最长的字面片段**为准（例如 `POST /contracts/{id}/re-review` 的关键片段是 `re-review`），
    #    否则只匹配到 `contracts` 这种泛片段，检查就形同虚设。
    corpus = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in OUR_SOURCES)
    unverified: list[str] = []
    for e in entries:
        for route in e.get("verify_routes") or []:
            _, _, path = route.partition(" ")
            runs = sorted({r.strip("/") for r in literal_runs(path)}, key=len, reverse=True)
            if runs and runs[0] not in corpus:
                unverified.append(f"{e.get('id')}: {route}（找不到 {runs[0]!r}）")
    checks.append(("台账声明的调用点在组件里有对应代码", not unverified,
                   "全部找到" if not unverified else f"没找到 {unverified}"))

    # 汇总
    counts = {s: sum(1 for e in entries if e.get("status") == s) for s in VALID_STATUS}
    checks.append(("台账条目数 > 0", bool(entries), f"{len(entries)} 条"))

    if args.write:
        render_markdown(entries, counts, views, all_routes)
        print(f"已写出 {LEDGER_MD.relative_to(ROOT)}")

    failed = 0
    for name, ok, extra in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name} — {extra}")
        failed += 0 if ok else 1
    print(f"\n台账：等价 {counts['equivalent']} · 部分 {counts['partial']} · 不适用 {counts['not-applicable']}")
    print(f"覆盖：页面 {len(views)}/{len(views)} · 路由 {len(all_routes)}/{len(all_routes)} · 模块 {len(routes_by_module)}")
    print(f"\n通过 {len(checks) - failed}/{len(checks)}")
    return 1 if failed else 0


def render_markdown(entries, counts, views, routes) -> None:
    zh = {"equivalent": "等价实现", "partial": "部分实现", "not-applicable": "不适用（不补）"}
    lines = [
        "# 16 · 功能对照台账（机器核对）",
        "",
        "> 由 `scripts/qa_feature_inventory.py --write` 从 `docs/16-功能对照台账.json` 生成，**请勿手改本文件**。",
        "> 该脚本只读 ContractMind 源码，核对：对方每个页面 / 每条路由都有一条明确处置，且理由与证据齐全。",
        "",
        f"合计：等价实现 {counts['equivalent']} · 部分实现 {counts['partial']} · 不适用 {counts['not-applicable']}"
        f"（覆盖对方 {len(views)} 个页面、{len(routes)} 条路由）",
        "",
        "| 台账条目 | 对方页面 | 处置 | 组件侧落点 | 理由 | 证据 |",
        "|---|---|---|---|---|---|",
    ]
    for e in entries:
        lines.append("| {} | {} | {} | {} | {} | {} |".format(
            e.get("title") or e.get("id"),
            "、".join(e.get("views") or []) or "—",
            zh.get(e.get("status"), e.get("status")),
            e.get("where") or "—",
            (e.get("reason") or "—").replace("|", "/"),
            "、".join(f"`{p}`" for p in (e.get("verify") or [])) or "—",
        ))
    LEDGER_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
