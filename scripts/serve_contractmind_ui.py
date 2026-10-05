"""把 ContractMind 的前端页面托管起来（**只读**，不往它的目录里写任何东西）。

为什么不用 `npm run dev`：Vite dev server 会往 `ContractMind\\frontend\\node_modules\\.vite\\`
写依赖缓存，那又是在 ContractMind 里加文件。而它的前端默认 API 基址是**相对路径** `/api/v1`
（见 `frontend/src/api/client.ts`），所以只要在我们这边起一个"静态托管 + /api 反向代理"，
就能把已经构建好的 `frontend/dist` 完整跑起来，一个字节都不用写回它的目录。

它会做三件事：
  1. 静态托管 `ContractMind\\frontend\\dist`；
  2. `/api/**` 反向代理到后端（默认 `http://127.0.0.1:8000`），转发方法/头/包体；
  3. SPA 兜底：非 `/api` 的未知路径一律回 `index.html`（vue-router 的前端路由要靠它）。

用法：
  .venv\\Scripts\\python.exe scripts\\serve_contractmind_ui.py
  .venv\\Scripts\\python.exe scripts\\serve_contractmind_ui.py --port 5173 --backend http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import sys
import urllib.error
import urllib.request
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sentinel.paths import dist_dir  # noqa: E402

DEFAULT_DIST = dist_dir()          # 可配置 / 自动发现，不写死路径

# 这些是后端自己的非 /api 路径（接口文档等），一并反代过去
BACKEND_PATHS = ("/docs", "/redoc", "/openapi.json")


class UiHandler(SimpleHTTPRequestHandler):
    backend = "http://127.0.0.1:8000"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):        # 静音，避免刷屏
        pass

    # ---------------------------------------------------------------- 反代
    def _is_api(self, path: str) -> bool:
        return path.startswith("/api") or any(path.startswith(p) for p in BACKEND_PATHS)

    def _proxy(self, method: str) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        target = self.backend.rstrip("/") + self.path
        req = urllib.request.Request(target, data=body, method=method)
        for key in ("Content-Type", "Authorization", "Accept", "Accept-Language"):
            value = self.headers.get(key)
            if value:
                req.add_header(key, value)
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                payload = resp.read()
                status = resp.status
                ctype = resp.headers.get("Content-Type", "application/json")
        except urllib.error.HTTPError as exc:      # 4xx/5xx 也要原样回给前端
            payload = exc.read()
            status = exc.code
            ctype = exc.headers.get("Content-Type", "application/json") if exc.headers else "application/json"
        except Exception as exc:
            payload = f'{{"detail":"proxy error: {type(exc).__name__}: {exc}"}}'.encode()
            status, ctype = 502, "application/json"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):                          # noqa: N802
        path = self.path.split("?")[0]
        if self._is_api(path):
            return self._proxy("GET")
        # SPA 兜底：没有对应文件就回 index.html
        candidate = Path(self.translate_path(path))
        if not candidate.is_file():
            self.path = "/index.html"
        return SimpleHTTPRequestHandler.do_GET(self)

    def do_POST(self):                         # noqa: N802
        return self._proxy("POST") if self._is_api(self.path.split("?")[0]) else self._not_found()

    def do_PUT(self):                          # noqa: N802
        return self._proxy("PUT") if self._is_api(self.path.split("?")[0]) else self._not_found()

    def do_DELETE(self):                       # noqa: N802
        return self._proxy("DELETE") if self._is_api(self.path.split("?")[0]) else self._not_found()

    def do_OPTIONS(self):                      # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,PUT,DELETE,OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _not_found(self) -> None:
        payload = b'{"detail":"not found (ui server only serves the SPA and /api)"}'
        self.send_response(404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dist", default=str(DEFAULT_DIST))
    ap.add_argument("--port", type=int, default=5173)
    ap.add_argument("--backend", default="http://127.0.0.1:8000")
    args = ap.parse_args()

    dist = Path(args.dist)
    if not (dist / "index.html").is_file():
        print(f"[fail] 找不到构建产物：{dist}\\index.html")
        print("       先在 ContractMind\\frontend 里跑 npm run build（或改用 npm run dev）。")
        return 2

    UiHandler.backend = args.backend
    handler = partial(UiHandler, directory=str(dist))
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler)
    print(f"ContractMind 前端：http://127.0.0.1:{args.port}/")
    print(f"  静态目录：{dist}（只读，不写回 ContractMind）")
    print(f"  /api 反代：{args.backend}")
    print("  Ctrl+C 或结束进程即停。")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
