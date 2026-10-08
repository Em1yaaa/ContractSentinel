"""自检：**改写之后必须重新定位**（用户要求"修改内容后，定位框也要重新定位"）。

改一条条款会改变行数与换行，旧的框坐标立刻失真；被改掉的那条原文已经不存在，它的框该消失。
所以"接受/替换/撤销"成功之后要做三件事：

  ① 丢掉与旧原文绑定的一切缓存（文档结论缓存、定位锚点、累积屏幕文本、分析签名）；
  ② 跳过冷却，下一轮立刻重扫（不然用户改完要盯着一个不成立的框好几秒）；
  ③ 归属不变——这份文档还是原来那个合同，新指纹要重新绑回该合同，
     以便继续用后台结论按**新原文**框选；但换了窗口/文件就必须失效。

这个脚本不碰屏幕、不碰 Word，只验证上面这套清场与归属逻辑（可直接重复运行）。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication  # noqa: E402

from sentinel import config  # noqa: E402
from sentinel import rules as rules_mod  # noqa: E402
from sentinel.dpi import DisplayManager  # noqa: E402
from sentinel.overlay import Hit  # noqa: E402
from scripts.demo_overlay import DemoEngine  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f" {'✅' if ok else '❌'} {name}" + (f" — {detail}" if detail else ""))


class FakeInfo:
    def __init__(self, hwnd: int = 4242, title: str = "示例合同-风险演示"):
        self.hwnd = hwnd
        self.title = title
        self.process = "wps.exe"


class FakeRef:
    def __init__(self, path: str = "samples/示例合同-风险演示.docx"):
        self.path = path
        self.hwnd = 4242


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv[:1])
    settings = config.Settings.load()
    rule_set = rules_mod.load_rules()
    engine = DemoEngine(settings, DisplayManager(settings.dpi), rule_set,
                        any_window=True, overlay_hwnd=0)

    # 造一点"改写前"的状态：有缓存、有锚点、有命中、有累积文本、还在冷却里
    engine.docscan._cache_key = "oldfingerprint"
    engine.docscan._cache = [object()]
    engine.docscan.last_remote_id = "oldfingerprint"
    engine.tracker._last_analyzed_signature = (1, 2, 3)
    engine._screen_text[4242] = ["旧原文第一行", "旧原文第二行"]
    engine._next_scan_allowed = 1e9                      # 相当于"冷却中"
    engine._set_hits([Hit(hit_id="h1", rect=(10, 10, 100, 30), level="HIGH",
                          risk_type="LONG_PAYMENT_TERM", risk_name="付款周期过长")])
    engine.anchors.remember_ui_state(engine._current_hits())

    # ① 只是请求重新定位：这一层只置标志，不动状态（可能从钩子/GUI 线程调用）
    engine.last_document_ref = FakeRef()
    engine._force_rescan_after_edit(9, reason="已写入「付款周期过长」的修订",
                                    hwnd=4242, doc_path=FakeRef().path)
    check("① 置了「要重新定位」的标志", engine._edit_dirty is True, "")
    check("① 缓存这时还没被动（线程分工）", engine.docscan._cache_key == "oldfingerprint", "")

    # ② 采集线程消费这个标志：缓存/锚点/命中全清，并且跳过冷却
    did = engine._consume_edit_dirty()
    check("② 消费标志返回 True（确实做了清场）", did is True, "")
    check("② 文档结论缓存已作废", engine.docscan._cache_key == "" and not engine.docscan._cache, "")
    check("② 定位锚点已丢弃（旧框不沿用）", not engine.anchors.anchors, "")
    check("② 累积的屏幕文本已清空（那是旧原文）", not engine._screen_text.get(4242), "")
    check("② 旧的命中列表已清空", engine._current_hits() == [], "")
    check("② 跳过冷却、立刻重扫", engine._next_scan_allowed == 0.0,
          f"_next_scan_allowed={engine._next_scan_allowed}")
    check("② 变化检测把这一帧当新画面", engine.tracker._last_analyzed_signature is None, "")
    check("② 同一标志只会消费一次（不会每轮清场）", engine._consume_edit_dirty() is False, "")

    # ③ 归属不变：还是那份被改过的文档 → 继续用合同 #9 的后台结论
    cid = engine._forced_contract_cid(FakeInfo(), str(FakeRef().path))
    check("③ 改写后这份文档仍绑在合同 #9 上（新指纹继续用它的结论）", cid == 9, f"cid={cid}")

    # ④ 归属失效的边界：**换文件必须失效**（否则会把 A 合同的框框到 B 合同上）；
    #    同一份文件换个窗口打开仍是同一个合同（磁盘路径优先）；路径拿不到时按窗口判定。
    check("④ 换了一份文件就不再绑定（防串台）",
          engine._forced_contract_cid(FakeInfo(), "samples/别的合同.docx") is None, "")
    check("④ 同一份文件换个窗口打开仍是同一合同（路径优先）",
          engine._forced_contract_cid(FakeInfo(hwnd=999), str(FakeRef().path)) == 9, "")
    engine._forced_contract = (4242, 9, "")          # 拿不到路径时退回窗口判定
    check("④ 没有路径时按窗口判定（换窗口就不绑定）",
          engine._forced_contract_cid(FakeInfo(hwnd=999), "") is None, "")
    check("④ 没有路径但窗口一致 → 仍然绑定",
          engine._forced_contract_cid(FakeInfo(hwnd=4242), "") == 9, "")
    engine._forced_contract = (4242, 9, FakeRef().path)

    # ⑤ 又改了**另一份**文档时，绑定要被新的那份取代（否则会把旧合同的结论框到新文档上）
    engine._force_rescan_after_edit(11, reason="改了另一份",
                                    doc_path="samples/别的合同.docx")
    check("⑤ 新改的那份文档成为当前绑定",
          engine._forced_contract_cid(FakeInfo(), "samples/别的合同.docx") == 11, "")
    check("⑤ 原来那份文档不再被绑定",
          engine._forced_contract_cid(FakeInfo(), str(FakeRef().path)) is None, "")
    # 目标窗口短暂变化（用户切到别的应用）**不该**把绑定丢掉
    engine._force_rescan_after_edit(9, reason="回到示例合同", doc_path=str(FakeRef().path))
    engine._doc_changed = True
    check("⑤ 只是窗口变了、文件没变 → 绑定仍然有效（否则会重复归档成新合同）",
          engine._forced_contract_cid(FakeInfo(hwnd=777), str(FakeRef().path)) == 9, "")

    # ⑥ 重新定位会换出新的 Hit 对象，但"已接受"必须跟过去（否则"已接受 · 撤销"会凭空消失）
    engine._hit_decisions["CM8:26"] = "accept"
    check("⑥ 重新定位后仍知道这条已被接受", engine._decision_for("CM8:26") == "accept", "")
    check("⑥ 没处理过的结论仍然没有决策", engine._decision_for("CM8:99") is None, "")
    engine._hit_decisions.pop("CM8:26", None)
    check("⑥ 撤销后决策状态清掉", engine._decision_for("CM8:26") is None, "")

    # ⑦ AI 按修改方向写好的条款要能跨画面刷新保留（用户等来的结果不能丢）
    class FakeFinding:
        contract_id = 8
        risk_id = 26
        evidence = "甲方有权随时单方解除本合同"

    f = FakeFinding()
    check("⑦ 一开始没有 AI 条款", engine._ai_variant_for(f) == "", "")
    engine.remember_ai_clause(f, "任何一方解除本合同，应提前三十日书面通知对方。")
    check("⑦ 记住之后能取回", engine._ai_variant_for(f).startswith("任何一方解除"), "")
    engine.remember_ai_clause(f, "任何一方解除本合同，应提前三十日书面通知对方。")
    check("⑦ 同一条不会重复记", len(engine._ai_variants[engine._ai_clause_key(f)]) == 1, "")
    variants = engine._variants_for(f)
    check("⑦ 重新定位后 AI 条款仍在方案里（标为 AI 助手）",
          any(v.get("label", "").startswith("AI 助手") for v in variants),
          str([v.get("label") for v in variants]))

    # ⑧ 改写会改指纹，自动归档按指纹去重 → 不能因此把同一个文件再上传成"新合同"。
    #    改写后要把新指纹登记到原合同号上（用临时库，不碰组件真实合同库）。
    import tempfile

    from sentinel.docscan import FindingLibrary

    tmp = Path(tempfile.mkdtemp(prefix="sentinel-qa-lib-")) / "lib.db"
    old_lib = engine.docscan.library
    try:
        engine.docscan.library = FindingLibrary(tmp)
        engine.docscan.last_fingerprint = "newfingerprint-after-edit"
        check("⑧ 改写后的新指纹一开始没被登记为已归档",
              not engine.docscan.library.archived_id("newfingerprint-after-edit",
                                                     str(engine.docscan.version or "")), "")
        engine._bind_edited_fingerprint(7, "示例合同-风险演示", str(FakeRef().path))
        got = engine.docscan.library.archived_id("newfingerprint-after-edit",
                                                 str(engine.docscan.version or ""))
        check("⑧ 登记后按新指纹能查到原合同号（不会重复归档）", got == 7, f"archived_id={got}")
        # 之前被误归档成别的号（实测：改完冒出 #10）→ 再次调用要对齐回真正在用的合同号
        engine.docscan.library.mark_archived("newfingerprint-after-edit",
                                             str(engine.docscan.version or ""), 10)
        engine._bind_edited_fingerprint(7, "示例合同-风险演示", str(FakeRef().path))
        got2 = engine.docscan.library.archived_id("newfingerprint-after-edit",
                                                  str(engine.docscan.version or ""))
        check("⑧ 已被误记为别的合同时会对齐回来", got2 == 7, f"archived_id={got2}")
        engine.docscan.library.close()
    finally:
        engine.docscan.library = old_lib

    failed = [x for x in RESULTS if not x[1]]
    print("-" * 72)
    print(f"通过 {len(RESULTS) - len(failed)}/{len(RESULTS)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
