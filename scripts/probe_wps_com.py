"""探测 WPS 的 COM 接口能否拿到"正在编辑的文档"（只读，不修改文档内容）。

这是 M2 文档定位器（找文件、读全文）的关键未知项。要点：
  * 优先 `GetActiveObject`（附着到已在运行的实例），**绝不 Dispatch**——那会另起一个实例；
  * 只读属性：Documents.Count / ActiveDocument.FullName / Content.Text / Saved；
  * 任何写操作（保存、编辑）都不做。

用法：.venv\\Scripts\\python.exe scripts\\probe_wps_com.py
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from sentinel import config  # noqa: E402

PROG_IDS = ["KWPS.Application", "Word.Application", "WPS.Application"]


def probe(prog_id: str) -> dict:
    import win32com.client

    result: dict = {"prog_id": prog_id, "ok": False}
    start = time.perf_counter()
    try:
        app = win32com.client.GetActiveObject(prog_id)
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
        result["elapsed_ms"] = round((time.perf_counter() - start) * 1000, 1)
        return result

    try:
        result["app_name"] = str(getattr(app, "Name", ""))
        result["app_version"] = str(getattr(app, "Version", ""))
        docs = app.Documents
        result["document_count"] = int(docs.Count)
        active = app.ActiveDocument
        result["active_name"] = str(getattr(active, "Name", ""))
        result["active_fullpath"] = str(getattr(active, "FullName", ""))
        result["saved"] = bool(getattr(active, "Saved", True))
        result["read_only"] = bool(getattr(active, "ReadOnly", False))
        result["paragraph_count"] = int(getattr(active, "Paragraphs", None).Count) if getattr(active, "Paragraphs", None) else None
        try:
            text = str(active.Content.Text)
        except Exception as exc:
            text = ""
            result["content_error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
        result["content_chars"] = len(text)
        result["content_head"] = text[:200].replace("\r", "\\r").replace("\x07", "")
        result["ok"] = bool(result.get("active_fullpath") or text)
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
    result["elapsed_ms"] = round((time.perf_counter() - start) * 1000, 1)
    return result


def main() -> int:
    config.ensure_dirs()
    print("=" * 74)
    print("WPS / Word COM 只读探测")
    print("=" * 74)
    results = []
    for prog_id in PROG_IDS:
        r = probe(prog_id)
        results.append(r)
        status = "OK" if r.get("ok") else "失败"
        print(f"\n[{status}] {prog_id}  ({r.get('elapsed_ms')}ms)")
        if r.get("ok"):
            print(f"  应用：{r.get('app_name')} {r.get('app_version')}")
            print(f"  文档数：{r.get('document_count')}  当前：{r.get('active_name')}")
            print(f"  完整路径：{r.get('active_fullpath')}")
            print(f"  只读={r.get('read_only')} 已保存={r.get('saved')} 段落={r.get('paragraph_count')} 正文字符={r.get('content_chars')}")
            print(f"  正文开头：{r.get('content_head')}")
        else:
            print(f"  错误：{r.get('error')}")

    out = config.STORAGE_DIR / "wps_com_probe.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n结果：{out}")
    ok_any = any(r.get("ok") for r in results)
    print("结论：" + ("可用的 COM 通道存在，M2 文档定位器可基于它读全文" if ok_any
                     else "COM 不可用，文档定位器需改用其他路径（标题解析/最近文件）"))
    return 0 if ok_any else 1


if __name__ == "__main__":
    raise SystemExit(main())
