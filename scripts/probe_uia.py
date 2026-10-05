"""P3 探测：UI Automation 能否取到前台窗口的文本与屏幕矩形（增强路径，非主路径）。

主路径是"图像识别"（docs/02 §4.3 P1/P2）；UIA 只作为增强，用于更细的字符框与滚动跟随。
本脚本回答三个问题：
  1. 该应用是否暴露无障碍树？控件类型分布如何？
  2. 能否拿到成段文本？文本范围能否给出屏幕矩形？（V3）
  3. 返回的坐标是逻辑像素还是物理像素？（V4 的关键）

用法：.venv\\Scripts\\python.exe scripts\\probe_uia.py [--seconds 3] [--max-depth 8]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from sentinel import config, winapi  # noqa: E402
from sentinel.dpi import DisplayManager  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=float, default=0.0, help="延迟后探测（便于先切到目标窗口）")
    parser.add_argument("--max-depth", type=int, default=8)
    args = parser.parse_args()

    if args.seconds > 0:
        print(f"请切到目标窗口（如 WPS），{args.seconds}s 后开始探测…")
        time.sleep(args.seconds)

    try:
        import uiautomation as auto
    except Exception as exc:
        print(f"[fatal] uiautomation 不可用：{exc}")
        return 2

    display = DisplayManager()
    info = winapi.foreground_info()
    if info is None:
        print("[fatal] 没有前台窗口")
        return 2

    print(f"目标窗口：{info.process} | {info.title[:50]}")
    print(f"窗口边界(物理)：{info.bounds}  客户区：{info.client_origin} {info.client_size}  DPI={info.dpi} scale={display.scale_at(*info.client_origin)}")

    start = time.perf_counter()
    root = auto.ControlFromHandle(info.hwnd)
    if root is None:
        print("[fail] ControlFromHandle 返回 None")
        return 1

    types: Counter[str] = Counter()
    text_controls: list[dict] = []
    nodes = 0

    def walk(ctrl, depth: int) -> None:
        nonlocal nodes
        nodes += 1
        if depth > args.max_depth:
            return
        try:
            children = ctrl.GetChildren()
        except Exception:
            return
        for child in children:
            try:
                ctype = child.ControlTypeName
                types[ctype] += 1
                if ctype in ("DocumentControl", "TextControl", "EditControl") and len(text_controls) < 40:
                    entry = {
                        "type": ctype,
                        "name": (child.Name or "")[:60],
                        "rect": _rect(child),
                    }
                    text = _text_of(child)
                    if text:
                        entry["text_len"] = len(text)
                        entry["text_head"] = text[:80].replace("\n", " ")
                        entry["rects"] = _text_rects(child)
                    text_controls.append(entry)
            except Exception:
                continue
            walk(child, depth + 1)

    def _rect(ctrl):
        try:
            r = ctrl.BoundingRectangle
            return [r.left, r.top, r.right, r.bottom]
        except Exception:
            return None

    def _text_of(ctrl) -> str:
        for getter in ("GetTextPattern", "GetValuePattern"):
            try:
                pattern = getattr(ctrl, getter)()
                if pattern is None:
                    continue
                if getter == "GetTextPattern":
                    return pattern.DocumentRange.GetText(2000)
                return pattern.Value or ""
            except Exception:
                continue
        return ""

    def _text_rects(ctrl):
        try:
            pattern = ctrl.GetTextPattern()
            ranges = pattern.DocumentRange.GetBoundingRectangles()
            return [[round(v, 1) for v in r] for r in list(ranges)[:3]]
        except Exception:
            return None

    walk(root, 0)
    elapsed = (time.perf_counter() - start) * 1000.0

    report = {
        "window": {"process": info.process, "title": info.title, "hwnd": info.hwnd},
        "dpi": {"window_dpi": info.dpi, "scale": display.scale_at(*info.client_origin)},
        "uia_ok": nodes > 1,
        "elapsed_ms": round(elapsed, 1),
        "node_count": nodes,
        "control_types": dict(types.most_common(12)),
        "text_controls": text_controls[:15],
    }

    print(f"\nUIA 节点 {nodes} 个，耗时 {elapsed:.1f}ms")
    print("控件类型 TOP：", dict(types.most_common(8)))
    docs = [c for c in text_controls if c.get("text_len")]
    if docs:
        print(f"可取到文本的控件 {len(docs)} 个：")
        for c in docs[:5]:
            print(f"  · {c['type']:<16} len={c.get('text_len')} rect={c.get('rect')}")
            print(f"      rects={c.get('rects')}")
            print(f"      {c.get('text_head')}")
    else:
        print("⚠️ 没有从无障碍树取到文本（该应用未暴露，需走 OCR 主路径）")

    out = config.STORAGE_DIR / "uia_probe.json"
    config.ensure_dirs()
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n详细结果：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
