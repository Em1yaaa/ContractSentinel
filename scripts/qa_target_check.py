"""检查"标注现在到底能不能被看到"：目标窗口几何 + 每个框中心处最上层是不是目标窗口。

用法：.venv\\Scripts\\python.exe scripts\\qa_target_check.py [--hits storage/qa/last_hits.json]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from sentinel import winapi  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hits", default="storage/qa/last_hits.json")
    parser.add_argument("--title", default="示例合同", help="目标窗口标题片段")
    args = parser.parse_args()

    fg = winapi.foreground_info()
    print(f"当前前台：{fg.process if fg else '无'} | {(fg.title if fg else '')[:40]}")

    target = next(
        (w for w in winapi.enum_windows(include_minimized=True) if args.title in w.title), None
    )
    if target is None:
        print(f"[fail] 找不到标题含「{args.title}」的窗口")
        return 2
    print(f"目标窗口：{target.process} | {target.title[:40]}")
    print(f"  客户区原点 {target.client_origin} 尺寸 {target.client_size} 最小化={target.iconic}")

    hits_path = ROOT / args.hits
    if not hits_path.exists():
        print(f"[warn] 没有 {hits_path}")
        return 1
    # 排除我们自己的窗口（覆盖层、悬浮图标），否则会误判"被遮挡"
    ignore = {
        w.hwnd for w in winapi.enum_windows(include_minimized=True)
        if w.process.lower().startswith("python") and w.class_name.startswith("Qt")
    }
    print(f"排除自己的窗口 {len(ignore)} 个（覆盖层/悬浮图标）")

    hits = json.loads(hits_path.read_text(encoding="utf-8")).get("hits", [])
    visible = 0
    for hit in hits:
        x0, y0, x1, y1 = hit["rect"]
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        ok = winapi.is_visible_at(target.hwnd, cx, cy, ignore)
        visible += 1 if ok else 0
        top = winapi.first_covering_window(cx, cy, ignore)
        top_info = winapi.window_info(top) if top else None
        print(
            f"  {'✅' if ok else '❌'} {hit.get('risk_name', '')[:14]:<14} 框中心 ({cx},{cy}) "
            f"最上层={top_info.process if top_info else '无'}"
        )
    whole = winapi.is_partially_visible(target.hwnd, ignore)
    print(f"\n{visible}/{len(hits)} 个框位置可见 | 目标窗口是否露在屏幕上（采样5点）：{whole}")
    return 0 if visible else 1


if __name__ == "__main__":
    raise SystemExit(main())
