"""M1 离线自检：规则语义 / 跨行合并 / 重叠收敛 / 阅读区 ROI / 分析节流 / 合同闸门 / 类型归一化。

这些都是确定性逻辑，必须先在离线环境下全部通过，再上真机演示。
同时复用 V7 检查：ContractMind 目录不得被改动。

用法：.venv\\Scripts\\python.exe scripts\\selftest_m1.py
"""

from __future__ import annotations

import json
import re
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

from sentinel import capture, config, gate as gate_mod, roi as roi_mod, rules as rules_mod  # noqa: E402
from sentinel.taxonomy import RISK_TYPES, canonical_risk_type, normalize_level, systemic_assessment  # noqa: E402
from sentinel.vision.ocr import OcrResult, TextLine  # noqa: E402
from sentinel.winapi import WindowInfo  # noqa: E402
from sentinel.paths import contractmind_home  # noqa: E402

CONTRACTMIND = contractmind_home()      # 可配置 / 自动发现，不写死路径
RESULTS: list[tuple[str, bool, str]] = []
OK_MARK = "\u2705"
FAIL_MARK = "\u274c"


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    mark = OK_MARK if ok else FAIL_MARK
    print(f"  {mark} {name}" + (f" — {detail}" if detail else ""))


def make_frame(w: int = 800, h: int = 600, origin=(100, 200), fill: int = 250) -> capture.Frame:
    data = bytes([fill, fill, fill, 255]) * (w * h)
    return capture.Frame(data, w, h, (origin[0], origin[1], origin[0] + w, origin[1] + h), 0.0)


def make_ocr(lines: list[tuple[str, float, tuple[int, int, int, int]]]) -> OcrResult:
    out = [
        TextLine(text=text, confidence=conf, bbox=bbox, line_index=idx)
        for idx, (text, conf, bbox) in enumerate(lines)
    ]
    return OcrResult(lines=out, width=800, height=600, elapsed_ms=1.0)


def make_window(x=0, y=0, w=3840, h=2000) -> WindowInfo:
    return WindowInfo(
        hwnd=12345,
        title="示例合同-风险演示.docx - WPS Office",
        class_name="KWPSFrame",
        pid=4242,
        process="wps.exe",
        bounds=(x, y, x + w, y + h),
        client_origin=(x, y),
        client_size=(w, h),
        dpi=144,
        iconic=False,
        cloaked=False,
        foreground=True,
    )


def main() -> int:
    config.ensure_dirs()
    started = time.time()
    print("=" * 78)
    print("ContractSentinel · M1 离线自检")
    print("=" * 78)

    # ---------------------------------------------------------------- 1. 规则装载
    print("\n[1] 规则装载")
    # 这一段测的是**匹配语义与管线机制**，断言用的都是内置规则的示例文本，
    # 所以必须钉死在内置规则上——否则一旦同步了 ContractMind 的真实规则库
    # （storage/rules_snapshot.json，关键词/正则都不一样），这些用例会随环境飘。
    # "快照优先"这条策略单独在下面测。
    rule_set = rules_mod.RuleSet(rules=rules_mod.builtin_rules(), source="builtin",
                                 version=rules_mod.rules_version(rules_mod.builtin_rules()))
    check("规则可装载", rule_set.count > 0,
          f"来源={rule_set.source} 版本={rule_set.version} 条数={rule_set.count}")
    check("内置规则 >= 10 条", len(rules_mod.builtin_rules()) >= 10, f"{len(rules_mod.builtin_rules())} 条")
    ambient = rules_mod.load_rules()
    check("load_rules() 存在快照时以快照为准（ContractMind 优先）",
          (ambient.source == "snapshot") if (config.STORAGE_DIR / "rules_snapshot.json").exists()
          else (ambient.source == "builtin"),
          f"当前来源={ambient.source} 条数={ambient.count}")

    # ---------------------------------------------------------------- 2. 匹配语义
    print("\n[2] 规则匹配语义（含否定护栏）")
    termination = next((r for r in rule_set.rules if r.risk_type == "UNILATERAL_TERMINATION"), None)
    if termination is None:
        check("找到单方解除规则", False, "规则库里没有 UNILATERAL_TERMINATION")
    else:
        hit_pos, token = termination.match("甲方有权随时单方解除本合同，无需承担任何责任")
        check("正向表述命中", hit_pos, f"命中片段「{token}」")
        neg_pos, _ = termination.match("乙方不得单方解除本合同")
        check("否定护栏生效（不得单方解除 -> 不命中）", not neg_pos)

    liability = next((r for r in rule_set.rules if r.risk_type == "UNLIMITED_LIABILITY"), None)
    if liability:
        ok_reg, token = liability.match("因乙方原因导致甲方产生任何损失的，乙方承担全部赔偿责任，上不封顶")
        check("无限责任命中", ok_reg, f"命中片段「{token}」")

    damages = next((r for r in rule_set.rules if r.risk_type == "EXCESSIVE_LIQUIDATED_DAMAGES"), None)
    if damages:
        ok_reg, token = damages.match("每逾期一日应按合同总金额的 3% 向甲方支付违约金，上不封顶")
        check("高额违约金命中（正则）", ok_reg, f"命中片段「{token}」")

    # ---------------------------------------------------------------- 3. 合并与收敛
    print("\n[3] 跨行合并 + 重叠收敛（一个条款只出一个框）")
    from sentinel.analyze import analyze

    frame = make_frame()
    ocr = make_ocr(
        [
            ("第四条 违约责任", 0.97, (20, 20, 300, 50)),
            ("乙方逾期交付的，每逾期一日应按合同总金额的 3% 向甲方支付违约金，", 0.96, (20, 60, 780, 90)),
            ("违约金累计不超过合同总金额的 50%，甲方有权从应付款中直接扣除。", 0.95, (20, 100, 780, 130)),
            ("因乙方原因导致甲方产生任何损失的，乙方承担全部赔偿责任。", 0.96, (20, 140, 780, 170)),
        ]
    )
    outcome = analyze(frame, ocr, rule_set, process_name="wps.exe")
    check("跨行合并后框数 < 命中行数", len(outcome.hits) < len(outcome.matched_lines),
          f"{len(outcome.matched_lines)} 行命中 -> {len(outcome.hits)} 个框"
          f"（{outcome.merged_groups} 组，各组行数 {outcome.group_sizes}，重叠合并 {outcome.overlaps_merged}）")
    check("存在 >=2 行合并成的一个框", max(outcome.group_sizes, default=0) >= 2,
          f"各组行数 {outcome.group_sizes}")
    merged_hit = next(
        (h for h in outcome.hits if "每逾期一日" in h.evidence and "违约金累计不超过" in h.evidence), None
    )
    check("合并框的证据跨行拼接完整", merged_hit is not None,
          (merged_hit.evidence[:70] if merged_hit else "未找到跨行证据"))
    box = next((h for h in outcome.hits if h.rect == (120, 260, 880, 330)), None)
    check("框坐标 = ROI 原点 + 行框并集（屏幕物理像素）", box is not None,
          f"期望 (120,260,880,330)，实际 {[h.rect for h in outcome.hits]}")

    overlap_ocr = make_ocr(
        [("因乙方原因导致甲方产生任何损失的，乙方承担全部赔偿责任，上不封顶。", 0.96, (20, 200, 780, 230))]
    )
    overlap_outcome = analyze(frame, overlap_ocr, rule_set, process_name="wps.exe")
    check("同一行多规则命中 -> 合并为一个框",
          len(overlap_outcome.hits) == 1 and overlap_outcome.overlaps_merged >= 1,
          f"{len(overlap_outcome.matched_lines)} 条规则命中 -> {len(overlap_outcome.hits)} 个框"
          f"（重叠合并 {overlap_outcome.overlaps_merged} 次）")
    if overlap_outcome.hits:
        top = overlap_outcome.hits[0]
        check("合并后仍保留等级与类型", bool(top.level and top.risk_name), f"{top.level} / {top.risk_name}")
        check("合并后理由里记录被并入的风险", "同一处还命中" in top.reason, top.reason[-40:])

    # 关键词红字标注：每个命中都要能给出"错在哪几个字"的像素位置
    marked = [h for h in outcome.hits if h.marks]
    check("命中带关键词红字标注位置", len(marked) == len(outcome.hits),
          f"{len(marked)}/{len(outcome.hits)} 条有标注")
    if marked:
        hit0 = marked[0]
        inside = all(
            hit0.rect[0] - 2 <= m["rect"][0] and m["rect"][2] <= hit0.rect[2] + 2
            and hit0.rect[1] - 2 <= m["rect"][1] and m["rect"][3] <= hit0.rect[3] + 2
            for m in hit0.marks
        )
        check("标注位置落在该命中框内（不整段覆盖）", inside,
              f"标注 {[ (m['text'], m['rect']) for m in hit0.marks[:2] ]}")
        check("标注文本是原文关键词", all(m["text"] and len(m["text"]) <= 30 for m in hit0.marks),
              str([m["text"] for m in hit0.marks[:3]]))

    # ---------------------------------------------------------------- 4. 阅读区 ROI
    print("\n[4] 阅读区 ROI")
    win = make_window()
    r_cursor = roi_mod.compute_reading_roi(win, (1900, 1000))
    check("光标在窗口内 -> 以光标为中心", r_cursor.reason == "cursor" and r_cursor.cursor_inside,
          f"rect={r_cursor.rect}")
    check("ROI 不超过最大尺寸",
          r_cursor.rect[2] <= roi_mod.DEFAULT_MAX_SIZE[0] and r_cursor.rect[3] <= roi_mod.DEFAULT_MAX_SIZE[1],
          f"{r_cursor.rect[2]}x{r_cursor.rect[3]}")
    r_out = roi_mod.compute_reading_roi(win, (5000, 5000))
    check("光标在窗口外 -> 退回视口中心", r_out.reason == "center", f"rect={r_out.rect}")
    band = roi_mod.toolbar_band_px(win, ratio=0.12, max_px=280, min_px=60)
    r_band = roi_mod.compute_reading_roi(win, (1900, 100), toolbar_band=band)
    check("工具栏带内的光标 -> ROI 被推离功能区", r_band.rect[1] >= band,
          f"带高 {band}px，ROI y={r_band.rect[1]}")
    check("ROI 始终在窗口客户区内",
          r_out.rect[0] >= 0 and r_out.rect[1] >= 0
          and r_out.rect[0] + r_out.rect[2] <= 3840 and r_out.rect[1] + r_out.rect[3] <= 2000)

    # ---------------------------------------------------------------- 5. 分析节流
    print("\n[5] 分析节流（变化 + 停顿）")
    tracker = roi_mod.ChangeTracker(change_threshold=0.02, stable_ms=300.0, min_interval_ms=200.0)
    f1 = make_frame(fill=250)
    s1 = tracker.update(f1, 1)
    check("首次：窗口切换视为变化", s1.changed and s1.window_changed)
    check("首次：尚未稳定 -> 不分析", not s1.should_analyze, s1.reason)
    time.sleep(0.35)
    s2 = tracker.update(f1, 1)
    check("同一画面停稳后 -> 应分析", s2.should_analyze, s2.reason)
    tracker.mark_analyzed(s2)
    s3 = tracker.update(f1, 1)
    check("与上次分析的画面相同 -> 不再重复分析", not s3.should_analyze, s3.reason)
    f2 = make_frame(fill=10)
    s4 = tracker.update(f2, 1)
    check("画面变化 -> 标记为变化", s4.changed and s4.distance > 0.5, f"distance={s4.distance:.3f}")
    time.sleep(0.35)
    s5 = tracker.update(f2, 1)
    check("变化停稳后 -> 再次分析", s5.should_analyze, s5.reason)

    # ---------------------------------------------------------------- 6. 合同闸门
    print("\n[6] 合同闸门（非合同内容不该报风险）")
    contract_text = (
        "技术服务合同 甲方：华信科技有限公司 乙方：启明信息技术有限公司 "
        "本合同总价款为人民币 1,200,000 元。甲方于验收合格后 90 日内支付合同款项。"
        "乙方逾期交付的，应按合同总金额的 3% 支付违约金。双方争议提交仲裁委员会解决。"
    )
    g1 = gate_mod.evaluate("示例合同-风险演示.docx - WPS Office", contract_text)
    check("合同标题+要素 -> 判定为合同", g1.is_contract, g1.reason[:60])

    chat_text = "欢迎使用即时通讯 群聊 张工：那个违约金条款我看了，明天发你。李工：好的，收到。"
    g2 = gate_mod.evaluate("微信", chat_text)
    check("聊天窗口 -> 判定为非合同", not g2.is_contract, g2.reason[:60])

    code_text = "def evaluate(risk):\n    # 解除合同相关的校验\n    import json\n    return json.dumps(risk)"
    g3 = gate_mod.evaluate("visual studio code", code_text)
    check("代码窗口 -> 判定为非合同", not g3.is_contract, g3.reason[:60])

    short = gate_mod.evaluate("", "违约金")
    check("文本过短 -> 不判定为合同", not short.is_contract, short.reason)

    # ---------------------------------------------------------------- 7. 类型与等级
    print("\n[7] 风险类型与等级归一化")
    check("别名归一化", canonical_risk_type("one_sided_termination") == "UNILATERAL_TERMINATION")
    check("中文名归一化", canonical_risk_type("", "无限责任") == "UNLIMITED_LIABILITY")
    check("未知类型返回空", canonical_risk_type("SOMETHING_ELSE") == "")
    check("等级归一化（中文）", normalize_level("高风险") == "HIGH")
    check("等级归一化（小写）", normalize_level("medium") == "MEDIUM")
    check("canonical 类型共 14 类", len(RISK_TYPES) == 14, f"{len(RISK_TYPES)} 类")
    note = systemic_assessment(["UNLIMITED_LIABILITY", "UNILATERAL_TERMINATION", "ASYMMETRIC_LIABILITY"])
    check(">=3 类系统性失衡给出整体提示", bool(note), note[:40])

    # ---------------------------------------------------------------- 8. 只读纪律
    print("\n[8] 只读纪律（ContractMind）")
    # ContractMind 自己的后端在跑时会持续往 logs/app.log 追加它自己的日志
    # （`core/logging.py` 里 `ROOT / "logs" / "app.log"` 写死、不可配）。那**不是我们改了它的东西**，
    # 单独识别 app.log 和已观察到的后端 stdout/stderr 运行日志；其他文件仍检查。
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

    out = config.STORAGE_DIR / "m1_selftest.json"
    out.write_text(
        json.dumps(
            {
                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "passed": passed,
                "total": len(RESULTS),
                "results": [{"name": n, "ok": ok, "detail": d} for n, ok, d in RESULTS],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"报告：{out}")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
