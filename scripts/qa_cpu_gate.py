"""CPU 闸门 / 换文档立即扫 / 应用界面误报——三处回归钉子。

背景（都是真实发生过的）：
  * 组件做 OCR 把整机推到 ≥95%，而闸门看的正是整机占用 → **自己把自己锁住**，
    日志刷满 `[throttle] 整机 CPU 97%…这一轮不扫`；组件一停整机只有 48%。
    修法：闸门改看**扣掉本进程之后的别人占用**（`CpuSampler.others`）。
  * 打开一份合同最多要等一整个冷却周期（耗时×2，实测 5–10 秒）才看到框，观感是"没反应"。
    修法：目标文档变了（换窗口/换标题）就跳过冷却立刻扫一次。
  * 组件在我起的 ContractMind「风险规则库」页面上画了 3 个框（无限责任/单方解除权/自动续约）——
    那页面满屏合同词汇，任何按关键词的判定都会中招。修法：界面词命中 ≥3 个就判为应用界面。
"""

from __future__ import annotations

import inspect
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sentinel import gate, winapi  # noqa: E402

SAMPLE = ROOT / "samples" / "示例合同-风险演示.txt"
UI_PAGE = ("风险规则库 规则名称 规则编码 添加规则 编辑规则 删除规则 合同档案 上传合同 开始审核 "
           "风险等级 风险类型 标准条款 提示词 模型配置 系统设置 看板 统计 反馈列表 导出 刷新 "
           "搜索 筛选 违约 保密 解除 甲方 乙方 合同金额")


def main() -> int:
    checks: list[tuple[str, bool, str]] = []

    # ---------------- 1. CPU 采样：把自己的负载从整机里扣出去 ----------------
    sampler = winapi.CpuSampler()
    sampler.sample()
    time.sleep(0.6)
    sampler.sample()
    checks.append(("采样器给出 整机/自己/别人 三个数",
                   sampler.total >= 0.0 and sampler.self_load >= 0.0 and sampler.others >= 0.0,
                   f"整机 {sampler.total:.0%} 自己 {sampler.self_load:.0%} 别人 {sampler.others:.0%}"))
    checks.append(("别人 = 整机 − 自己（不为负）",
                   abs(sampler.others - max(0.0, sampler.total - sampler.self_load)) < 1e-9,
                   f"{sampler.others:.4f} == {max(0.0, sampler.total - sampler.self_load):.4f}"))
    checks.append(("busy 取的是别人那一项（不是整机）",
                   abs(sampler.busy - sampler.others) < 1e-9,
                   f"busy={sampler.busy:.4f} others={sampler.others:.4f}"))

    # 自己很忙时不应该把 others 顶上去：单线程 spin 一会儿再采样
    busy = winapi.CpuSampler()
    busy.sample()
    end = time.time() + 0.7
    while time.time() < end:
        pass
    busy.sample()
    checks.append(("本进程忙 → self_load 上升，others 不被自己顶满",
                   busy.self_load > 0.0 and busy.others <= busy.total + 1e-9,
                   f"整机 {busy.total:.0%} 自己 {busy.self_load:.0%} 别人 {busy.others:.0%}"))

    # ---------------- 2. 闸门接线 ----------------
    import scripts.demo_overlay as app_mod  # noqa: E402

    src = inspect.getsource(app_mod.DemoEngine._cycle)
    checks.append(("闸门改用 CpuSampler.others",
                   "self.cpu_sampler.sample()" in src and "load = sampler.others" in src,
                   "load = sampler.others"))
    checks.append(("闸门不再看整机占用",
                   "winapi.cpu_load(self._cpu_state)" not in src,
                   "已移除整机占用调用"))
    init_src = inspect.getsource(app_mod.DemoEngine.__init__)
    checks.append(("极忙要连续多帧确认（单帧尖峰不打断）",
                   "self._busy_streak >= self.busy_streak_required" in src
                   and "self.busy_streak_required" in init_src and "self._busy_streak = 0" in init_src,
                   "busy_streak_required 已在 __init__ 初始化"))
    checks.append(("换文档 → 跳过冷却立即扫",
                   "self._doc_changed" in src and "self._next_scan_allowed = 0.0" in src
                   and "target_now != self._last_target" in src,
                   "按 (hwnd, title) 判断文档是否变了"))
    checks.append(("换文档的大窗标记要挂起到真正扫描那一轮",
                   "self._pending_wide_roi" in src
                   and "self._pending_wide_roi = False" in src,
                   "本轮被空文档/节流吃掉也不会退回鼠标小窗"))

    # ---------------- 3. 应用界面误报 ----------------
    text = SAMPLE.read_text(encoding="utf-8")
    r_contract = gate.evaluate("示例合同-风险演示.docx - WPS Office", text)
    checks.append(("真合同仍判为合同", r_contract.is_contract,
                   f"score={r_contract.score:.2f}｜{r_contract.reason[:40]}"))
    r_ui = gate.evaluate("风险规则库 · SmartContractReview", UI_PAGE)
    checks.append(("ContractMind 应用界面被排除", not r_ui.is_contract,
                   f"score={r_ui.score:.2f}｜{r_ui.reason[:52]}"))
    r_one = gate.evaluate("合同.docx", text + "统计数据")
    checks.append(("正文里出现单个界面词不误伤", r_one.is_contract,
                   f"score={r_one.score:.2f}｜{r_one.reason[:40]}"))
    r_two = gate.evaluate("合同.docx", text + "统计数据 导出")
    checks.append(("两个界面词仍不误伤（阈值是 3）", r_two.is_contract,
                   f"命中 2 个 → is_contract={r_two.is_contract}"))
    checks.append(("界面阈值常量存在且 >= 2", gate.UI_HINT_MIN >= 2, f"UI_HINT_MIN={gate.UI_HINT_MIN}"))

    failed = 0
    for name, ok, extra in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name} — {extra}")
        failed += 0 if ok else 1
    print(f"\n通过 {len(checks) - failed}/{len(checks)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
