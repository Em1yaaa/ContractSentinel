"""临时校验：ContractMind 前端托管服务是否正常（页面 / SPA 兜底 / /api 反代 / 接口文档）。"""

from __future__ import annotations

import json
import os
import re
import sys

import httpx

UI = "http://127.0.0.1:5173"
# 演示账号从环境变量取，源码里不留任何口令（打包给别人时这一点必须成立）
USER = os.environ.get("CM_USER") or os.environ.get("CONTRACTMIND_USER") or "admin"
PASSWORD = os.environ.get("CM_PASSWORD") or os.environ.get("CONTRACTMIND_PASSWORD") or ""


def main() -> int:
    client = httpx.Client(timeout=15, trust_env=False)
    checks: list[tuple[str, bool, str]] = []

    root = client.get(UI + "/")
    title = re.search(r"<title>(.*?)</title>", root.text, re.S)
    checks.append(("首页可访问", root.status_code == 200 and "assets/" in root.text,
                   f"HTTP {root.status_code} title={title.group(1).strip() if title else '?'}"))
    assets = re.findall(r'src="([^"]+\.js)"', root.text)
    ok_asset = False
    if assets:
        a = client.get(UI + assets[0])
        ok_asset = a.status_code == 200 and len(a.content) > 1000
    checks.append(("构建产物可加载", ok_asset, f"{assets[:1]} → {len(a.content) if assets else 0} 字节"))

    deep = client.get(UI + "/contracts")
    checks.append(("SPA 兜底（前端路由深链）", deep.status_code == 200 and "assets/" in deep.text,
                   f"HTTP {deep.status_code}"))

    health = client.get(UI + "/api/v1/health")
    body = {}
    try:
        body = health.json()
    except Exception:
        pass
    checks.append(("反代 /api 到后端", health.status_code == 200 and body.get("status") == "UP",
                   json.dumps(body, ensure_ascii=False)[:80]))

    docs = client.get(UI + "/docs")
    checks.append(("反代接口文档 /docs", docs.status_code == 200 and "text/html" in (docs.headers.get("content-type") or ""),
                   f"HTTP {docs.status_code} {docs.headers.get('content-type')}"))

    if PASSWORD:
        login = client.post(UI + "/api/v1/auth/login", json={"username": USER, "password": PASSWORD})
        ok_login = login.status_code == 200 and "access_token" in login.text
        checks.append(("通过前端反代能登录", ok_login, f"HTTP {login.status_code}"))
    else:
        checks.append(("通过前端反代能登录", True, "跳过（未设置 CM_USER / CM_PASSWORD）"))

    client.close()
    failed = 0
    for name, ok, extra in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name} — {extra}")
        failed += 0 if ok else 1
    print(f"\n通过 {len(checks) - failed}/{len(checks)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
