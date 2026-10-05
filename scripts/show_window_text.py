"""诊断：某个文档窗口能不能取到正文、取到多少、以及组件为什么没框出来。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import win32gui  # noqa: E402

from sentinel import document as doc_mod, rules as R, winapi  # noqa: E402
from sentinel.docscan import DocumentScanner  # noqa: E402


def main() -> int:
    fg = winapi.foreground_info()
    print("前台窗口：", (fg.title if fg else "?"), "|", (fg.process if fg else "?"))

    targets: list[int] = []
    def cb(h, _):
        if not win32gui.IsWindowVisible(h):
            return
        t = win32gui.GetWindowText(h)
        if t and ("WPS" in t or "Word" in t or "DOCX" in t or "PDF" in t):
            targets.append(h)
    win32gui.EnumWindows(cb, None)

    resolver = doc_mod.DocumentResolver()
    for h in targets:
        info = winapi.window_info(h)
        if info is None:
            continue
        print(f"\n===== {info.title[:64]}")
        print(f"   进程={info.process} 图标化={info.iconic}")
        try:
            ref = resolver.resolve(info, force=True)
        except Exception as exc:
            print(f"   解析异常：{type(exc).__name__}: {exc}")
            continue
        if ref is None:
            print("   解析结果：None（不在文档白名单 / COM 不可用）")
            continue
        text = ref.text or ""
        norm_len = len("".join(text.split()))
        print(f"   来源={ref.name or '?'} | path={ref.path or '（无，未保存）'}")
        print(f"   正文字数={len(text)}（去空白 {norm_len}）")
        print("   正文片段：" + repr(text[:150]))
        if norm_len >= 40:
            rs = R.load_rules()
            fs = DocumentScanner(rule_set=rs).findings_for(text, title=info.title)
            print(f"   用「{rs.source} {rs.count} 条」筛出 {len(fs)} 条：")
            for f in fs:
                print(f"      {f.level:6s} {f.risk_name:22s} {(f.evidence or '')[:36]}")
        else:
            print("   → 正文不足 40 字：组件会退回「屏幕累积文本」，那份文本不一定能匹配上规则")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
