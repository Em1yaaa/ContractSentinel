"""M3 离线自检：备份 / 带修订痕迹的 DOCX / PDF→Word 修订版 / 屏幕全文生成 / 决策闭环 / 覆盖框几何。

Word COM 的原地改写需要真实打开的文档，放在 `scripts/check_rewrite.py`（真机）验证。

用法：.venv\\Scripts\\python.exe scripts\\selftest_m3.py
"""

from __future__ import annotations

import json
import re
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from sentinel import capture, config, decisions as decisions_mod, rewrite as rewrite_mod  # noqa: E402
from sentinel.paths import contractmind_home  # noqa: E402

CONTRACTMIND = contractmind_home()      # 可配置 / 自动发现，不写死路径
RESULTS: list[tuple[str, bool, str]] = []
OK_MARK = "\u2705"
FAIL_MARK = "\u274c"
WORK = config.STORAGE_DIR / "m3_selftest"

SAMPLE_TEXT = """技术服务合同
甲方：华信科技有限公司
乙方：启明信息技术有限公司
第二条 合同价款与支付
本合同总价款为人民币 1,200,000 元。甲方于验收合格后 90 日内支付合同款项。
第四条 违约责任
乙方逾期交付的，每逾期一日应按合同总金额的 3% 向甲方支付违约金，上不封顶。
第五条 合同的解除
甲方有权随时单方解除本合同，无需提前通知乙方，亦无需承担任何责任。
"""


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"  {OK_MARK if ok else FAIL_MARK} {name}" + (f" — {detail}" if detail else ""))


def make_frame_with_band(width: int = 400, height: int = 200) -> capture.Frame:
    """白底 + 中间一条深色带，用于验证"背景采样"。"""
    rows = bytearray()
    for y in range(height):
        value = 250 if not (80 <= y < 120) else 40
        rows += bytes([value, value, value, 255]) * width
    return capture.Frame(bytes(rows), width, height, (0, 0, width, height), 0.0)


def docx_xml_text(path: Path) -> str:
    with zipfile.ZipFile(path) as zf:
        return zf.read("word/document.xml").decode("utf-8", "replace")


def main() -> int:
    config.ensure_dirs()
    WORK.mkdir(parents=True, exist_ok=True)
    started = time.time()
    print("=" * 78)
    print("ContractSentinel · M3 离线自检")
    print("=" * 78)

    # ---------------------------------------------------------------- 1. 备份
    print("\n[1] 原文件备份（绝不静默覆盖）")
    src = WORK / "原件.docx"
    src.write_bytes(b"ORIGINAL-CONTENT")
    backup = rewrite_mod.backup_file(src)
    check("备份文件已生成", backup is not None and backup.exists(), str(backup))
    check("备份内容与原件一致", backup is not None and backup.read_bytes() == b"ORIGINAL-CONTENT")
    check("备份放在原目录的 .sentinel-backup 下", backup is not None and backup.parent.name == ".sentinel-backup",
          str(backup.parent) if backup else "")
    check("原件未被改动", src.read_bytes() == b"ORIGINAL-CONTENT")
    check("不存在的文件返回 None", rewrite_mod.backup_file(WORK / "不存在.docx") is None)

    # ---------------------------------------------------------------- 2. 带修订痕迹的 DOCX
    print("\n[2] 生成带修订痕迹的 Word 修订版（w:ins / w:del）")
    edits = [
        rewrite_mod.RevisionEdit(
            original_text="乙方逾期交付的，每逾期一日应按合同总金额的 3% 向甲方支付违约金，上不封顶。",
            new_text="乙方逾期交付的，每逾期一日按合同总金额的 0.5‰ 支付违约金，累计不超过合同总金额的 10%。",
            risk_type="EXCESSIVE_LIQUIDATED_DAMAGES", risk_name="固定违约金比例过高",
            reason="日 3% 折年化远超实际损失且上不封顶。",
        ),
        rewrite_mod.RevisionEdit(
            original_text="这段原文在文档里根本不存在，用来测试兜底分支。",
            new_text="兜底建议条款。",
            risk_type="TEST", risk_name="兜底用例",
        ),
    ]
    out1 = WORK / "示例合同.修订版.docx"
    result1 = rewrite_mod.generate_revised_docx(SAMPLE_TEXT, edits, out1, title="示例合同（修订版）")
    check("生成成功", result1.ok and out1.exists(), result1.message)
    check("应用 1 条 / 待人工核对 1 条", result1.applied == 1 and result1.skipped == 1,
          f"applied={result1.applied} skipped={result1.skipped}")
    xml = docx_xml_text(out1) if out1.exists() else ""
    check("含 w:ins（插入修订）", "<w:ins" in xml)
    check("含 w:del（删除修订）", "<w:del" in xml and "<w:delText" in xml)
    check("修订标记带作者", 'w:author="ContractSentinel"' in xml)
    check("新条款文本已写入", "0.5‰" in xml)
    check("原文以删除线形式保留", "3%" in xml and "w:strike" in xml)
    check("未定位的修订被单独列出", "未能自动定位的修订" in xml)

    from docx import Document

    doc = Document(str(out1))
    check("生成的 DOCX 可被正常打开", len(doc.paragraphs) > 3, f"{len(doc.paragraphs)} 段")

    # ---------------------------------------------------------------- 3. 屏幕全文生成
    print("\n[3] 网页/图片场景：由屏幕识别全文生成整份修订合同")
    result2 = rewrite_mod.generate_from_screen(SAMPLE_TEXT, [edits[0]], name="屏幕采集合同", out_dir=WORK)
    check("生成成功且文件名含修订版", result2.ok and "修订版" in Path(result2.output_path).name,
          Path(result2.output_path).name if result2.output_path else result2.message)
    check("空文本时明确失败", not rewrite_mod.generate_from_screen("   ", [edits[0]], out_dir=WORK).ok)

    # ---------------------------------------------------------------- 4. PDF → Word 修订版（D2）
    print("\n[4] PDF 通道：不做注释式修订，重新生成 Word 修订版（D2 决策）")
    pdf_path = WORK / "示例合同.pdf"
    try:
        try:
            import pymupdf as fitz
        except Exception:
            import fitz

        pdf = fitz.open()
        page = pdf.new_page()
        # 用内置简体中文字体，否则中文画不出来（会变成空白/乱码）
        page.insert_text((72, 100), "技术服务合同", fontsize=14, fontname="china-s")
        y = 140
        for line in SAMPLE_TEXT.split("\n"):
            if line.strip():
                page.insert_text((72, y), line, fontsize=10, fontname="china-s")
                y += 16
        pdf.save(str(pdf_path))
        pdf.close()
        check("测试用 PDF 已生成", pdf_path.exists(), f"{pdf_path.stat().st_size} 字节")
    except Exception as exc:
        check("测试用 PDF 已生成", False, f"{type(exc).__name__}: {exc}")

    text = rewrite_mod.extract_pdf_text(pdf_path)
    check("PDF 全文可提取", "违约金" in text or "合同" in text, f"{len(text)} 字")
    result3 = rewrite_mod.pdf_to_revision(pdf_path, [edits[0]], out_dir=WORK)
    check("产出 Word 修订版（非 PDF 注释）", result3.ok and result3.output_path.endswith(".docx"),
          Path(result3.output_path).name if result3.output_path else result3.message)
    if result3.output_path and Path(result3.output_path).exists():
        check("PDF 生成的修订版含修订痕迹", "<w:ins" in docx_xml_text(Path(result3.output_path)))

    # ---------------------------------------------------------------- 5. 决策闭环
    print("\n[5] 接受 / 拒绝 / 撤销 决策闭环")
    store = decisions_mod.DecisionStore(config.STORAGE_DIR / "test_decisions.db")
    store.clear()
    d_accept = store.record("hit-1", "accept", doc_hash="docA", risk_type="UNLIMITED_LIABILITY",
                            risk_name="无限责任", output_path=str(out1), backup_path=str(backup), method="word-com")
    check("接受被记录且处于可撤销窗口", d_accept.undoable, f"id={d_accept.id}")
    check("最近可撤销项可查到", (store.last_undoable() or {}).id == d_accept.id if store.last_undoable() else False)
    check("撤销成功", store.mark_undone(d_accept.id))
    check("撤销后不可再撤销", store.get(d_accept.id).undone and not store.get(d_accept.id).undoable)
    d_reject = store.record("hit-2", "reject", doc_hash="docA", risk_name="验收标准由甲方主观决定")
    check("拒绝被记录且不可撤销", d_reject.action == "reject" and not d_reject.undoable)
    exceeded = store.record("hit-3", "accept", undo_window_s=0.0)
    check("超出窗口的接受不可撤销", not exceeded.undoable)
    stats = store.stats()
    check("统计正确（接受/拒绝/撤销/待同步）",
          stats["accepted"] == 2 and stats["rejected"] == 1 and stats["undone"] == 1 and stats["unsynced"] >= 2,
          str(stats))
    check("待同步列表只含未撤销项", all(not d.undone for d in store.unsynced()))

    # ---------------------------------------------------------------- 6. 红字覆盖的几何与采样
    print("\n[6] 原文红字覆盖：背景采样与溢出策略")
    from sentinel.overlay import revision_anchor_y, revision_box_size

    check("对照模式：修订画在原文下方", revision_anchor_y("contrast", 300, 24) > 300,
          f"top={revision_anchor_y('contrast', 300, 24)}")
    check("覆盖模式：修订画在原文位置", revision_anchor_y("cover", 300, 24) == 300)

    frame = make_frame_with_band()
    paper = frame.sample_region_median(10, 10, 200, 40)      # 白纸区域
    ink = frame.sample_region_median(10, 90, 200, 110)        # 深色带区域
    check("纸张底色采样为中位色（白）", paper[0] > 200 and paper[1] > 200 and paper[2] > 200, str(paper))
    check("深色区域采样正确", ink[0] < 120, str(ink))
    h1, t1 = revision_box_size(24, 30)
    check("短文本不扩展、不截断", h1 == 30 and not t1, f"box={h1} truncated={t1}")
    h2, t2 = revision_box_size(24, 200)
    check("超长文本被限制在 3 倍高度并标记截断", h2 == 72 and t2, f"box={h2} truncated={t2}")
    h3, t3 = revision_box_size(24, 24)
    check("刚好放得下时不扩展", h3 == 24 and not t3, f"box={h3}")

    # ---------------------------------------------------------------- 7. 只读纪律
    print("\n[7] 只读纪律（ContractMind）")
    # ContractMind 自己的后端在跑时，会持续往 logs/app.log 追加它自己的运行日志
    # （`core/logging.py` 里 `ROOT / "logs" / "app.log"` 写死、不可配）。那是**它自己的行为**，
    # 不是我们改了它的东西，所以单独识别出来并在结果里说明；
    # 除此之外任何文件被动过，仍然算违反只读纪律。
    own_log = re.compile(r"^logs[\\/](?:app\.log(?:\.\d+)?|backend\.(?:stdout|stderr)\.log)$")
    changed: list[str] = []
    own_logs: list[str] = []
    checked = 0
    if CONTRACTMIND.exists():
        for path in CONTRACTMIND.rglob("*"):
            try:
                if path.is_file():
                    checked += 1
                    if path.stat().st_mtime > started:
                        rel = str(path.relative_to(CONTRACTMIND))
                        (own_logs if own_log.match(rel) else changed).append(rel)
            except OSError:
                continue
    check("本次运行未改动 ContractMind", not changed,
          f"扫描 {checked} 个文件"
          + (f"，改动 {changed[:3]}" if changed else
             (f"；另有 ContractMind 自身日志在追加（{own_logs[:2]}，说明它的后端在跑）"
              if own_logs else "")))

    # ---------------------------------------------------------------- 汇总
    passed = sum(1 for _n, ok, _d in RESULTS if ok)
    failed = [n for n, ok, _d in RESULTS if not ok]
    print("\n" + "=" * 78)
    print(f"结果：{passed}/{len(RESULTS)} 通过" + (f"；失败：{failed}" if failed else "；全部通过"))
    out = config.STORAGE_DIR / "m3_selftest.json"
    out.write_text(json.dumps({
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "passed": passed, "total": len(RESULTS),
        "results": [{"name": n, "ok": ok, "detail": d} for n, ok, d in RESULTS],
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"报告：{out}")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
