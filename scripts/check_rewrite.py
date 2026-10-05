"""M3 真机验证：通过 WPS/Word COM 在**打开的原文档上**原地改写（打开修订痕迹 + 自动备份）。

安全性：
  * 改前自动备份到同目录 `.sentinel-backup/`；
  * 默认验证完就 `Undo` 回退，使文档恢复到测试前状态（加 `--keep` 才保留修订）；
  * 全程只作用于**当前前台文档**，且只在它可写时执行。

用法：
  .venv\\Scripts\\python.exe scripts\\check_rewrite.py            # 应用 → 校验 → 回退
  .venv\\Scripts\\python.exe scripts\\check_rewrite.py --keep     # 保留修订（演示用）
"""

from __future__ import annotations

import argparse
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

from sentinel import config, document as doc_mod, rewrite as rewrite_mod, winapi  # noqa: E402

ORIGINAL = "乙方逾期交付的，每逾期一日应按合同总金额的 3% 向甲方支付违约金，上不封顶。"
REPLACEMENT = "乙方逾期交付的，每逾期一日按合同总金额的 0.5‰ 向甲方支付违约金，累计不超过合同总金额的 10%。"


def read_active_text() -> str:
    resolver = doc_mod.DocumentResolver(ttl_s=0.0)
    info = winapi.foreground_info()
    ref = resolver.resolve(info) if info else None
    return ref.text if ref else ""


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--keep", action="store_true", help="保留修订（默认校验后回退）")
    parser.add_argument("--restore", action="store_true",
                        help="只做回退：把文档里已有的新条款换回原文（用于清理上次测试留下的改动）")
    parser.add_argument("--reject-all", action="store_true",
                        help="拒绝文档里全部修订痕迹（把测试留下的 Track Changes 清干净）")
    parser.add_argument("--accept-all", action="store_true",
                        help="接受文档里全部修订痕迹（保留修订结果）")
    parser.add_argument("--text", default=ORIGINAL, help="要被替换的原文")
    parser.add_argument("--new", default=REPLACEMENT, help="替换成的新条款")
    args = parser.parse_args()

    config.ensure_dirs()
    started = time.time()
    print("=" * 78)
    print("ContractSentinel · M3 Word 原地改写（真机）")
    print("=" * 78)

    info = winapi.foreground_info()
    if info is None:
        print("[fatal] 没有前台窗口")
        return 2
    print(f"前台窗口：{info.process} | {info.title[:60]}")

    resolver = doc_mod.DocumentResolver(ttl_s=0.0)
    ref = resolver.resolve(info)
    if ref is None or not ref.path:
        print("[fail] 未能定位到文档（请先把 WPS/Word 里的合同切到前台）")
        return 3
    print(f"[1] 文档：{ref.path}")
    print(f"     只读={ref.read_only} 已保存={ref.saved} 字符={ref.char_count}")

    before_text = ref.text
    edit = rewrite_mod.RevisionEdit(
        original_text=args.text,
        new_text=args.new,
        risk_type="EXCESSIVE_LIQUIDATED_DAMAGES",
        risk_name="固定违约金比例过高",
        reason="日 3% 折年化远超实际损失，且累计无上限。",
        hit_id="live-test",
    )
    rewriter = rewrite_mod.WordComRewriter(track_changes=True)

    if args.reject_all or args.accept_all:
        app = rewriter.attach()
        if app is None:
            print("[fail] 未附着到 WPS/Word")
            return 3
        try:
            doc = app.ActiveDocument
            count = int(doc.Revisions.Count)
            if args.accept_all:
                doc.Revisions.AcceptAll()
                action = "接受"
            else:
                doc.Revisions.RejectAll()
                action = "拒绝"
            doc.TrackRevisions = False
            doc.Save()
            time.sleep(0.5)
            now = read_active_text()
            print(f"[clean] 已{action} {count} 处修订痕迹，当前文档 {len(now)} 字符")
            print(f"        仍显示修订标记：{'是' if '删除：' in now else '否'}")
            return 0
        except Exception as exc:
            print(f"[fail] 清理失败：{type(exc).__name__}: {exc}")
            return 6

    if args.restore:
        print("\n[restore] 把文档里的新条款换回原文")
        ok, msg = rewriter.reverse_edit(edit)
        time.sleep(0.5)
        text_now = read_active_text()
        restored_ok = args.text[:20] in text_now
        print(f"     ok={ok}｜{msg}")
        print(f"     原文已恢复：{'是' if restored_ok else '否'}（当前 {len(text_now)} 字符）")
        return 0 if (ok and restored_ok) else 6

    if args.text not in before_text:
        head = args.text[:24]
        if head not in before_text:
            print(f"[fail] 文档里找不到待替换原文（前 24 字：{head}）")
            return 4
        print("[warn] 原文未逐字匹配（可能有换行），仍尝试用前 60 字定位")

    print("\n[2] 应用原地改写（打开修订痕迹 + 自动备份）")
    result = rewriter.apply([edit], save=True, backup=True)
    print(f"     ok={result.ok} 通道={result.method} 应用={result.applied} 跳过={result.skipped}")
    print(f"     说明：{result.message}")
    if result.backup_path:
        print(f"     备份：{result.backup_path}")
    for detail in result.details:
        print(f"     · {detail}")
    if not result.ok:
        print("\n[结论] 原地改写未成功；真实场景会降级为生成 Word 修订版（FR-09 降级通道）")
        return 5

    print("\n[3] 重新读取文档校验")
    time.sleep(0.5)
    after_text = read_active_text()
    applied_ok = args.new[:20] in after_text
    print(f"     新条款已出现在文档中：{'是' if applied_ok else '否'}")
    print(f"     文档字符数：{len(before_text)} → {len(after_text)}")

    kept = args.keep
    undo_method = ""
    if not kept:
        print("\n[4] 回退改动（默认不留痕）")
        ok, msg = rewriter.undo(1)
        time.sleep(0.5)
        restored = read_active_text()
        back = args.new[:20] not in restored
        undo_method = "application-undo"
        print(f"     Undo：{ok}｜{msg}｜新条款已移除：{'是' if back else '否'}")
        if not back:
            # WPS 实测：Undo 会"静默成功"却不回退 —— 用反向替换兜底
            print("     Undo 未生效 → 使用反向替换兜底")
            ok2, msg2 = rewriter.reverse_edit(edit)
            time.sleep(0.5)
            restored = read_active_text()
            back = args.new[:20] not in restored and args.text[:20] in restored
            undo_method = "reverse-edit"
            print(f"     反向替换：{ok2}｜{msg2}｜原文已恢复：{'是' if back else '否'}")
    else:
        print("\n[4] 保留修订（--keep）")
        back = True
        undo_method = "kept"

    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "window": {"process": info.process, "title": info.title},
        "document": {"path": ref.path, "chars_before": len(before_text), "chars_after": len(after_text)},
        "result": result.to_dict(),
        "applied_verified": applied_ok,
        "kept": kept,
        "restored": back,
        "undo_method": undo_method,
        "elapsed_ms": round((time.time() - started) * 1000, 1),
    }
    out = config.STORAGE_DIR / "rewrite_live.json"
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n结果：{out}")
    return 0 if applied_ok else 6


if __name__ == "__main__":
    raise SystemExit(main())
