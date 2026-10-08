"""M2 离线自检：文档定位打印 / 条款切片 / 上下文窗口 / 分析缓存 / 融合评分 / VLM 端到端。

VLM 部分用进程内桩服务（`sentinel/vision/stub_server.py`）跑**真实 HTTP 客户端**，
因此"请求组装 → HTTP → JSON 容错解析 → 证据定位"这条路是被真正执行过的。

用法：.venv\\Scripts\\python.exe scripts\\selftest_m2.py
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

from sentinel import capture, config, context as ctx_mod, document as doc_mod, fuse, rules as rules_mod  # noqa: E402
from sentinel.dpi import DisplayManager  # noqa: E402
from sentinel.vision import locate  # noqa: E402
from sentinel.vision.stub_server import VlmStubServer  # noqa: E402
from sentinel.vision.vlm import VlmClient, VlmConfig  # noqa: E402
from sentinel.winapi import WindowInfo  # noqa: E402
from sentinel.paths import contractmind_home  # noqa: E402

CONTRACTMIND = contractmind_home()      # 可配置 / 自动发现，不写死路径
RESULTS: list[tuple[str, bool, str]] = []
OK_MARK = "\u2705"
FAIL_MARK = "\u274c"

SAMPLE_CONTRACT = """技术服务合同
甲方：华信科技有限公司
乙方：启明信息技术有限公司
第一条 服务内容
乙方向甲方提供企业合同智能审核系统的开发与部署服务。
第二条 合同价款与支付
本合同总价款为人民币 1,200,000 元。甲方于验收合格后 90 日内支付合同款项。
第三条 验收
验收是否合格以甲方满意为准，甲方有权决定是否组织验收。
第四条 违约责任
乙方逾期交付的，每逾期一日应按合同总金额的 3% 向甲方支付违约金，上不封顶。
因乙方原因导致甲方产生任何损失的，乙方承担全部赔偿责任。
第五条 合同的解除
甲方有权随时单方解除本合同，无需提前通知乙方，亦无需承担任何责任。
第六条 保密
乙方对甲方一切信息负有永久保密义务，无任何例外情形。
"""


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    mark = OK_MARK if ok else FAIL_MARK
    print(f"  {mark} {name}" + (f" — {detail}" if detail else ""))


def make_frame(w=1300, h=900, origin=(100, 200)) -> capture.Frame:
    data = bytes([250, 250, 250, 255]) * (w * h)
    return capture.Frame(data, w, h, (origin[0], origin[1], origin[0] + w, origin[1] + h), 0.0)


def make_window(title: str = "示例合同.docx - WPS Office", process: str = "wps.exe", hwnd: int = 1) -> WindowInfo:
    return WindowInfo(
        hwnd=hwnd, title=title, class_name="KWPSFrame", pid=1, process=process,
        bounds=(0, 0, 1920, 1080), client_origin=(0, 0), client_size=(1920, 1080),
        dpi=144, iconic=False, cloaked=False, foreground=True,
    )


def main() -> int:
    config.ensure_dirs()
    started = time.time()
    print("=" * 78)
    print("ContractSentinel · M2 离线自检")
    print("=" * 78)

    # ---------------------------------------------------------------- 1. 文档定位（离线部分）
    print("\n[1] 文档定位器")
    resolver = doc_mod.DocumentResolver()
    ref = resolver.resolve(make_window("报告.pdf - WPS Office", process="notepad.exe", hwnd=101))
    check("非文档进程 + PDF 标题 → 标题兜底", ref is not None and ref.source == "title",
          f"source={ref.source if ref else None} name={ref.name if ref else None}")
    h1 = doc_mod.text_fingerprint("甲方：A\n乙方：B")
    h2 = doc_mod.text_fingerprint("甲方：A\r\n\r\n乙方：B   ")
    check("文本指纹对换行/空白不敏感", h1 == h2, f"{h1} vs {h2}")
    ref2 = resolver.resolve(make_window("无扩展名窗口", process="notepad.exe", hwnd=102))
    check("无法识别时返回 None（不猜测）", ref2 is None)
    # 同一窗口换标题（WPS 标签页切换）不能命中旧缓存
    a = resolver.resolve(make_window("甲合同.docx - WPS Office", process="notepad.exe", hwnd=103))
    b = resolver.resolve(make_window("乙报告.pdf - WPS Office", process="notepad.exe", hwnd=103))
    check("同一 hwnd 换标题不复用旧缓存", a is not None and b is not None and a.name != b.name,
          f"{a.name if a else None} → {b.name if b else None}")

    # ---------------------------------------------------------------- 2. 条款切片
    print("\n[2] 条款切片")
    segments = ctx_mod.segment_document(SAMPLE_CONTRACT)
    check("切片数量合理（5–9 段）", 5 <= len(segments) <= 9, f"{len(segments)} 段")
    numbers = [s.clause_number for s in segments if s.clause_number]
    check("识别出条号", len(numbers) >= 4, f"{numbers}")
    check("切片覆盖全文（字符数不小于原文的 80%）",
          sum(s.length for s in segments) >= len(SAMPLE_CONTRACT) * 0.8,
          f"切片合计 {sum(s.length for s in segments)} / 原文 {len(SAMPLE_CONTRACT)}")
    check("每段都有指纹", all(s.text_hash for s in segments))

    # ---------------------------------------------------------------- 3. 上下文窗口
    print("\n[3] 上下文窗口（前后文）")
    idx = next((i for i, s in enumerate(segments) if "违约金" in s.text), 0)
    window = ctx_mod.context_for(segments, idx, depth=1, doc_name="示例合同.docx", doc_hash="abc")
    check("取到本段", bool(window.segment.text), window.segment.text[:30])
    check("带上了前文", bool(window.prev_text), f"前文 {len(window.prev_text)} 字")
    check("带上了后文", bool(window.next_text), f"后文 {len(window.next_text)} 字")
    payload = window.prompt_payload()
    check("prompt 载荷含 context_before/clause/context_after",
          all(k in payload for k in ("context_before", "clause", "context_after")))
    deep = ctx_mod.context_for(segments, 3, depth=2)
    check("depth=2 时前后文更长", len(deep.prev_text) + len(deep.next_text) >= len(window.prev_text) + len(window.next_text))

    # ---------------------------------------------------------------- 4. 分析缓存
    print("\n[4] 分析缓存")
    cache = ctx_mod.AnalysisCache(config.STORAGE_DIR / "test_cache.db")
    cache.clear()
    key = cache.make_key("doc1", "seg1", "rules1", "prompt1", "model1")
    check("未命中返回 None", cache.get(key) is None)
    cache.put(key, {"risks": [{"risk_type": "UNLIMITED_LIABILITY"}]}, doc_hash="doc1", segment_hash="seg1")
    hit = cache.get(key)
    check("写入后可读取", hit is not None and hit["risks"][0]["risk_type"] == "UNLIMITED_LIABILITY")
    check("按文档失效", cache.invalidate_document("doc1") == 1 and cache.get(key) is None)
    cache.put(cache.make_key("d", "s", "r", "p", "m"), {"ok": True}, doc_hash="d")
    stats = cache.stats()
    check("统计包含条目数与命中率", stats["entries"] >= 1 and 0.0 <= stats["hit_rate"] <= 1.0, str(stats))

    # ---------------------------------------------------------------- 5. 融合
    print("\n[5] RULE / LLM 融合")
    rule_f = fuse.Finding(
        risk_type="UNILATERAL_TERMINATION", risk_level="MEDIUM", source="RULE",
        confidence=0.86, segment_index=4, clause_number="第五条",
        evidence="甲方有权随时单方解除本合同，无需提前通知乙方", matched_rule="BUILTIN_UNILATERAL_TERMINATION",
    )
    llm_f = fuse.Finding(
        risk_type="UNILATERAL_TERMINATION", risk_level="HIGH", source="LLM",
        confidence=0.88, segment_index=4, clause_number="第五条",
        evidence="甲方有权随时单方解除本合同，无需提前通知乙方，亦无需承担任何责任",
        reason="解除权无前置条件、无通知期、无赔偿责任。",
        suggested_clause="甲方解除应提前30日书面通知，并赔偿乙方已完成部分费用。",
    )
    merged = fuse.merge_findings([rule_f, llm_f])
    check("同类型同位置 → 合并为 1 条", len(merged) == 1, f"{len(merged)} 条")
    top = merged[0] if merged else None
    check("来源标记为 HYBRID", top is not None and top.source == "HYBRID", top.source if top else "")
    check("等级取高（HIGH）", top is not None and top.risk_level == "HIGH", top.risk_level if top else "")
    check("置信度含双来源加成（0.91）", top is not None and abs(top.confidence - 0.91) < 1e-6,
          f"{top.confidence if top else None}")
    check("模型侧理由/建议覆盖规则侧", top is not None and "前置条件" in top.reason and bool(top.suggested_clause))
    other = fuse.Finding(risk_type="UNILATERAL_TERMINATION", risk_level="LOW", source="LLM",
                         confidence=0.6, segment_index=7, evidence="毫不相关的另一段文字内容")
    check("不同位置不合并", len(fuse.merge_findings([rule_f, other])) == 2)

    # ---------------------------------------------------------------- 6. 评分
    print("\n[6] 评分（ContractMind v2 口径）")
    fs = [
        fuse.Finding(risk_type="UNLIMITED_LIABILITY", risk_level="HIGH", evidence="甲", clause_number="一", confidence=0.9),
        fuse.Finding(risk_type="UNILATERAL_TERMINATION", risk_level="HIGH", evidence="乙", clause_number="二", confidence=0.9),
        fuse.Finding(risk_type="LONG_PAYMENT_TERM", risk_level="MEDIUM", evidence="丙", clause_number="三", confidence=0.9),
    ]
    s1 = fuse.score_findings(fs)
    check("15+15+8 = 38 分", s1["score"] == 38, f"score={s1['score']} grade={s1['grade']}")
    check("分档为「较低」", s1["grade"] == "较低", s1["grade"])
    same_clause = [
        fuse.Finding(risk_type="UNLIMITED_LIABILITY", risk_level="HIGH", evidence="a", clause_number="X", confidence=0.9),
        fuse.Finding(risk_type="UNILATERAL_TERMINATION", risk_level="HIGH", evidence="b", clause_number="X", confidence=0.9),
    ]
    s2 = fuse.score_findings(same_clause)
    check("同条款封顶 20 分", s2["score"] == 20, f"score={s2['score']}")
    many = [
        fuse.Finding(risk_type=f"RISK_{i}", risk_level="HIGH", evidence=f"e{i}", clause_number=f"c{i}", confidence=0.9)
        for i in range(12)
    ]
    s3 = fuse.score_findings(many)
    check("总分封顶 95", s3["score"] == 95, f"score={s3['score']}")
    s4 = fuse.score_findings([], missing=[{"name": "争议解决", "risk_level": "HIGH"},
                                          {"name": "争议解决", "risk_level": "HIGH"},
                                          {"name": "不可抗力", "risk_level": "MEDIUM"}])
    check("缺失条款计分且按名称去重（7+4=11）", s4["score"] == 11, f"score={s4['score']}")
    check("评分含 formula_version", s1["score_breakdown"]["formula_version"] == fuse.FORMULA_VERSION)

    # ---------------------------------------------------------------- 7. VLM 端到端（桩服务）
    print("\n[7] VLM 客户端端到端（进程内桩服务 + 真实 HTTP）")
    frame = make_frame()
    ocr_text = "[0] 第五条 合同的解除\n[1] 甲方有权随时单方解除本合同，无需提前通知乙方"
    with VlmStubServer() as stub:
        client = VlmClient(VlmConfig(enabled=True, base_url=stub.base_url, model="stub-vl", api_key="test-key",
                                     max_retries=0, timeout_s=10))
        check("客户端就绪判定", client.ready)
        result = client.analyze_frame(frame, ocr_numbered_text=ocr_text, window_title="示例合同.docx", app="wps.exe")
        check("请求成功且解析出 3 条风险", result.ok and len(result.risks) == 3,
              f"ok={result.ok} risks={len(result.risks)} err={result.error}")
        if not result.ok or not result.risks:
            check("风险类型归一化到 canonical", False, "上一步失败，跳过")
            check("等级解析正确", False, "上一步失败，跳过")
            check("建议条款被保留", False, "上一步失败，跳过")
            check("请求含图片分片与 Authorization", False, "上一步失败，跳过")
            check("请求 model 正确", False, "上一步失败，跳过")
            check("bbox_2d 映射到屏幕物理像素", False, "上一步失败，跳过")
            reqs = stub.requests
        else:
            types = [r.risk_type for r in result.risks]
            check("风险类型归一化到 canonical",
                  types == ["UNILATERAL_TERMINATION", "EXCESSIVE_LIQUIDATED_DAMAGES", "UNLIMITED_LIABILITY"],
                  str(types))
            check("等级解析正确", [r.risk_level for r in result.risks] == ["HIGH", "MEDIUM", "HIGH"],
                  str([r.risk_level for r in result.risks]))
            check("建议条款被保留", bool(result.risks[0].suggested_clause), result.risks[0].suggested_clause[:30])
            reqs = stub.requests
            check("请求含图片分片与 Authorization", bool(reqs) and reqs[0]["image_parts"] == 1 and reqs[0]["has_authorization"],
                  str(reqs[0] if reqs else {}))
            check("请求 model 正确", bool(reqs) and reqs[0]["model"] == "stub-vl")
            first = result.risks[0]
            if first.bbox_2d:
                rect = locate.map_normalized_bbox(first.bbox_2d, frame)
                check("bbox_2d 映射到屏幕物理像素", rect[0] >= 100 and rect[1] >= 200 and rect[2] > rect[0],
                      f"{rect}（帧原点 {frame.rect[:2]}，尺寸 {frame.width}x{frame.height}）")
            else:
                check("bbox_2d 映射到屏幕物理像素", False, "模型未返回 bbox_2d")

        # 证据反查 → OCR 行框
        hit = locate.find_evidence_regions("甲方有权随时单方解除本合同", _ocr_from_lines([
            ("第五条 合同的解除", (20, 40, 300, 70)),
            ("甲方有权随时单方解除本合同，无需提前通知乙方", (20, 80, 700, 110)),
        ]), frame)
        check("证据文本可反查到 OCR 行框", bool(hit), str(hit[0].rect) if hit else "未反查到")

        # 管线级：规则 + 模型 → 融合（真实 VlmClient + 真实 HTTP）
        from sentinel import pipeline as pipeline_mod

        ocr_obj = _ocr_from_lines([
            ("第五条 合同的解除", (20, 40, 400, 70)),
            ("甲方有权随时单方解除本合同，无需提前通知乙方", (20, 80, 900, 110)),
            ("乙方逾期交付的，每逾期一日应按合同总金额的 3% 向甲方支付违约金", (20, 120, 900, 150)),
        ])
        pipe = pipeline_mod.run_pipeline(
            frame, ocr_obj,
            # 钉死内置规则：本用例断言的是"规则 + 模型都参与"的机制，
            # 用当前生效的规则集会随环境（是否同步过 ContractMind 规则库）飘。
            rules_mod.RuleSet(rules=rules_mod.builtin_rules(), source="builtin",
                              version=rules_mod.rules_version(rules_mod.builtin_rules())),
            vlm_client=client,
            process_name="wps.exe", window_title="示例合同.docx", context_text="上下文示例文本",
        )
        check("管线：规则与模型都参与", pipe.vlm_used and pipe.rule_hits >= 2 and pipe.llm_risks >= 2, pipe.summary)
        check("管线：出现 HYBRID 融合结论", any(f.source == "HYBRID" for f in pipe.findings),
              str([f.source for f in pipe.findings]))
        check("管线：上屏命中都带有效屏幕坐标", bool(pipe.hits) and all(h.rect[2] > h.rect[0] for h in pipe.hits),
              f"{len(pipe.hits)} 条 / 融合后 {pipe.merged} 条")

    # ---------------------------------------------------------------- 8. VLM 失败路径
    print("\n[8] VLM 失败可见（不静默）")
    bad = VlmClient(VlmConfig(enabled=True, base_url="http://127.0.0.1:9/v1", model="none", max_retries=0, timeout_s=2))
    bad_result = bad.analyze_frame(frame, ocr_numbered_text="x")
    check("不可达时 ok=False 且带错误信息", (not bad_result.ok) and bool(bad_result.error), str(bad_result.error)[:60])
    unconfigured = VlmClient(VlmConfig(enabled=False))
    check("未配置时拒绝调用并说明原因", (not unconfigured.analyze_frame(frame).ok))

    # ---------------------------------------------------------------- 9. 锚点与滚动重投影
    print("\n[9] 锚点与滚动重投影")
    from sentinel import anchor as anchor_mod

    def band_frame(offset_y: int, height: int = 900, width: int = 1300) -> capture.Frame:
        """构造一帧：浅底 + 一条深色横带（模拟一段正文），可整体平移。"""
        rows = bytearray()
        for y in range(height):
            dark = 100 + offset_y <= y < 140 + offset_y
            value = 60 if dark else 245
            rows += bytes([value, value, value, 255]) * width
        return capture.Frame(bytes(rows), width, height, (0, 0, width, height), 0.0)

    f_src = band_frame(0)
    f_down = band_frame(60)          # 内容下移 60px（相当于向上滚动）
    p_src = anchor_mod.frame_profile(f_src)
    p_down = anchor_mod.frame_profile(f_down)
    dy_rows, score = anchor_mod.estimate_vertical_shift(p_src, p_down)
    row_px = 900 / p_src.shape[0]
    check("互相关估计出竖直位移", score > 0.8 and abs(dy_rows * row_px - 60) <= row_px * 1.5,
          f"dy={dy_rows:.1f} 行 = {dy_rows * row_px:.0f}px（真值 60px），score={score:.2f}")

    tracker_a = anchor_mod.AnchorTracker()
    from sentinel.overlay import Hit as _Hit

    hits_a = [_Hit(hit_id="h1", rect=(100, 300, 900, 340), level="HIGH", risk_type="X", risk_name="示例风险")]
    tracker_a.set_hits(hits_a, f_src)
    dy_px, score2 = tracker_a.reproject(f_down)
    visible, dropped = tracker_a.apply_to_hits(hits_a)
    check("锚点随滚动重投影", bool(visible) and visible[0].rect[1] > 300,
          f"y 300 → {visible[0].rect[1] if visible else None}（Δ{dy_px:+.0f}px）")
    check("重投影后仍有可见框（未误判失效）", not dropped, f"dropped={dropped} score={score2:.2f}")

    noise = capture.Frame(bytes([30, 80, 200, 255]) * (1300 * 900), 1300, 900, (0, 0, 1300, 900), 0.0)
    tracker_a.reproject(noise)
    visible2, dropped2 = tracker_a.apply_to_hits(hits_a)
    check("画面完全无关时锚点被标记失效",
          tracker_a.anchors.get("h1") is not None and tracker_a.anchors["h1"].state == "stale",
          f"states={tracker_a.stats()['states']}")
    check("默认不丢弃失效锚点（内容还在就不消失）", not dropped2 and bool(visible2),
          f"dropped={dropped2} visible={len(visible2)}")
    visible3, dropped3 = tracker_a.apply_to_hits(hits_a, drop_stale=True)
    check("显式要求时失效锚点不画", dropped3 == 1 and not visible3, f"dropped={dropped3}")

    hits_expanded = [_Hit(hit_id="h1", rect=(1, 1, 2, 2), level="HIGH", risk_type="X", risk_name="R", expanded=True)]
    tracker_b = anchor_mod.AnchorTracker()
    tracker_b.remember_ui_state(hits_expanded)
    fresh = [_Hit(hit_id="h1", rect=(5, 5, 6, 6), level="HIGH", risk_type="X", risk_name="R")]
    restored = tracker_b.restore_ui_state(fresh)
    check("重新分析后保留卡片展开状态", restored == 1 and fresh[0].expanded,
          f"restored={restored} expanded={fresh[0].expanded}")

    # 跟随规则：窗口动 → 文字动 → 框跟着动；只有观测窗(ROI)动 → 文字没动 → 框不许动
    tracker_c = anchor_mod.AnchorTracker()
    hits_move = [_Hit(hit_id="h9", rect=(100, 300, 900, 340), level="HIGH", risk_type="X", risk_name="R")]
    # 基线：观测窗原点 (0,0)、窗口客户区原点 (200,120)
    tracker_c.set_hits(hits_move, f_src, roi_origin=(0, 0), window_origin=(200, 120), hwnd=111)

    tracker_c.reproject(f_src, roi_origin=(200, 120), window_origin=(200, 120), hwnd=111)
    vis_roi, _ = tracker_c.apply_to_hits(hits_move)
    check("只有观测窗(ROI)移动 -> 框不动（文字没动）",
          bool(vis_roi) and tuple(vis_roi[0].rect) == (100, 300, 900, 340),
          f"rect={tuple(vis_roi[0].rect) if vis_roi else None}，模式={tracker_c.last_mode}")

    tracker_c.reproject(f_src, roi_origin=(200, 120), window_origin=(260, 180), hwnd=111)
    vis_win, _ = tracker_c.apply_to_hits(hits_move)
    check("窗口移动 (60,60) -> 框跟随平移",
          bool(vis_win) and tuple(vis_win[0].rect) == (160, 360, 960, 400),
          f"rect={tuple(vis_win[0].rect) if vis_win else None}，模式={tracker_c.last_mode}，"
          f"窗口Δ={tracker_c.last_window_delta}")
    tracker_c.reproject(f_src, roi_origin=(200, 120), window_origin=(260, 180), hwnd=999)
    check("切到别的窗口 -> 锚点清空（不把旧框套到新窗口）", not tracker_c.anchors)

    # ---------------------------------------------------------------- 10. 只读纪律
    print("\n[10] 只读纪律（ContractMind）")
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
    out = config.STORAGE_DIR / "m2_selftest.json"
    out.write_text(json.dumps({
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "passed": passed, "total": len(RESULTS),
        "results": [{"name": n, "ok": ok, "detail": d} for n, ok, d in RESULTS],
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"报告：{out}")
    return 0 if not failed else 1


def _ocr_from_lines(lines: list[tuple[str, tuple[int, int, int, int]]]):
    from sentinel.vision.ocr import OcrResult, TextLine

    return OcrResult(
        lines=[TextLine(text=t, confidence=0.95, bbox=b, line_index=i) for i, (t, b) in enumerate(lines)],
        width=1300, height=900, elapsed_ms=1.0,
    )


if __name__ == "__main__":
    raise SystemExit(main())
