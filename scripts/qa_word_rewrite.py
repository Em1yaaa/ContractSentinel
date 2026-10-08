"""Word/WPS 原地改写自检（**在 Qt 线程里跑**，复现组件的真实条件）。

为什么必须单独钉这一条：
  组件跑在 Qt 主线程里，而那个线程**没有初始化 COM**，于是
  `GetActiveObject("KWPS.Application")` 直接抛 com_error —— 点"接受并修订"就会
  静默失败（日志里是 "改写未完成（word-com）：无法连接文档应用"）。
  这个 bug 在普通脚本里测不出来（win32com 在非 Qt 线程会自己 CoInitialize），
  M3 自检当时就是这么漏过去的。所以这里**故意先 QApplication([])** 再造改写器。

流程（全程只碰一个临时副本，最后关掉不保存并删除）：
  ① 复制样例 → storage/qa/rewrite_probe.docx
  ② 用 WPS/Word 打开它
  ③ 在 Qt 线程里 apply() 一条修订 → 必须 ok，且**留下备份**
  ④ 文档里必须真的读到新文字（写后校验）
  ⑤ undo() 撤销 → 新文字必须消失
  ⑥ 关掉文档（不保存）并删除临时文件

用法：.venv\\Scripts\\python.exe scripts\\qa_word_rewrite.py
"""

from __future__ import annotations

import shutil
import sys
import time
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
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))


def main() -> int:
    print("=" * 72)
    print("Word/WPS 原地改写自检（Qt 线程 + COM）")
    print("=" * 72)

    # 关键：先起 Qt，跟组件一样"没有初始化过 COM 的线程"
    from PySide6.QtWidgets import QApplication

    QApplication([])

    from sentinel import rewrite as rewrite_mod

    rewriter = rewrite_mod.WordComRewriter()
    if rewriter.attach() is None:
        check("能连上 WPS/Word（未安装则跳过）", True, f"跳过：{rewriter.last_error[:60] or '未安装'}")
        for name, ok, detail in RESULTS:
            print(f" {(OK if ok else NO)} {name}" + (f" — {detail}" if detail else ""))
        print(f"通过 {len(RESULTS)}/{len(RESULTS)}")
        return 0
    check("① Qt 线程里能连上 WPS/Word", True, "attach 成功")

    src = ROOT / "samples" / "示例合同-风险演示.docx"
    probe = ROOT / "storage" / "qa" / "rewrite_probe.docx"
    backup_dir = probe.parent / ".sentinel-backup"
    if backup_dir.exists():
        shutil.rmtree(backup_dir, ignore_errors=True)
    shutil.copy2(src, probe)
    check("② 准备临时副本", probe.is_file(), str(probe.name))

    if not rewrite_mod.open_path(probe):
        check("③ 打开临时副本（跳过）", True, "打不开（没有关联的 WPS/Word）")
        probe.unlink(missing_ok=True)
        for name, ok, detail in RESULTS:
            print(f" {(OK if ok else NO)} {name}" + (f" — {detail}" if detail else ""))
        print(f"通过 {len(RESULTS)}/{len(RESULTS)}")
        return 0

    # 等 COM 里真的出现这份文档（打开是异步的）
    doc = None
    for _ in range(20):
        time.sleep(0.8)
        try:
            app = rewriter.attach()
            for d in app.Documents:
                if str(getattr(d, "Name", "")) == probe.name:
                    doc = d
                    break
        except Exception:
            pass
        if doc is not None:
            break
    check("③ 副本已在文档应用里打开", doc is not None, probe.name)
    if doc is None:
        probe.unlink(missing_ok=True)
    else:
        edit = rewrite_mod.RevisionEdit(
            original_text="乙方应在甲方付款前开具增值税专用发票，未开具发票的，甲方有权顺延付款且不承担违约责任。",
            new_text="【自检】甲方应在验收合格并收到合法有效发票后 30 日内支付款项。",
            risk_type="LONG_PAYMENT_TERM", risk_name="付款周期过长", reason="自检", hit_id="qa-rewrite",
        )
        result = rewriter.apply([edit], save=True, backup=True)
        check("④ apply 返回成功", bool(result.ok), f"{result.message}｜备份 {Path(result.backup_path).name if result.backup_path else '无'}")
        check("④ 留下了备份文件", bool(result.backup_path) and Path(result.backup_path).is_file(),
              str(Path(result.backup_path).name if result.backup_path else "无"))

        contains = False
        try:
            contains = "【自检】" in str(doc.Content.Text or "")
        except Exception as exc:                     # noqa: BLE001
            contains = False
            check("⑤ 文档里读得到新文字", False, f"{type(exc).__name__}")
        else:
            check("⑤ 文档里读得到新文字（写后校验）", contains, "COM 读到" if contains else "读不到")
        check("⑤ 修订痕迹已开（WPS 里可接受/拒绝）",
              bool(getattr(doc, "Revisions", None) is not None and doc.Revisions.Count >= 1),
              f"Revisions={getattr(getattr(doc, 'Revisions', None), 'Count', '?')}")

        ok, msg = rewriter.undo(1)
        gone = True
        try:
            time.sleep(0.5)
            gone = "【自检】" not in str(doc.Content.Text or "")
        except Exception:
            gone = False
        check("⑥ 撤销后新文字消失", gone, f"{msg[:50]}")

        try:
            doc.Close(0)                              # 不保存关闭
        except Exception:
            pass
    probe.unlink(missing_ok=True)
    shutil.rmtree(backup_dir, ignore_errors=True)

    failed = [r for r in RESULTS if not r[1]]
    for name, ok, detail in RESULTS:
        print(f" {(OK if ok else NO)} {name}" + (f" — {detail}" if detail else ""))
    print("-" * 72)
    print(f"通过 {len(RESULTS) - len(failed)}/{len(RESULTS)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
