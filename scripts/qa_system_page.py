"""ContractMind 合同页对齐自检（用户要求："组件就着系统来，与合同管理里打开的内容匹配上"）。

钉五件事：
  ① 页面识别：ContractMind 审核结果页的文字能被认出来，普通网页不会被误判；
  ② 合同号提取：地址栏 URL（127.0.0.1:5173/contracts/8 这类）能取出 8；
  ③ 原文区划分：右侧结果栏的列头能作为边界，把"原文区"圈出来（右边面板也引用证据原文，
     不划边界框就可能落在引用上）；
  ④ 后台结论：该合同的后台风险条数与名字，能与页面上的原文证据对上（逐条可定位）；
  ⑤ 不崩：非浏览器窗口读 URL、读不到 URL 时都返回 None，不影响主功能。

用法：.venv\\Scripts\\python.exe scripts\\qa_system_page.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from sentinel import browser, syspage  # noqa: E402
from sentinel.contractmind_sync import ContractMindSync  # noqa: E402

OK = "\u2705"
NO = "\u274c"
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))


# 一个"像 ContractMind 审核结果页"的文本（界面词 + 原文 + 右侧面板）
PAGE_TEXT = """合同原文 Word逻辑分页
智能审核结果 v1 · 3 项风险
审核概览 关键要素 风险条款 条款比对 印章签名 AI助手
按风险等级排序 · 点击证据定位原文
技术服务合同（风险演示用示例）
甲方：华信科技有限公司
乙方：启明信息技术有限公司
第二条 合同价款与支付
乙方应在甲方付款前开具增值税专用发票，未开具发票的，甲方有权顺延付款且不承担违约责任。
第三条 验收
乙方完成开发后提交验收申请，验收是否合格以甲方满意为准，甲方有权决定是否组织验收。
第五条 合同的解除
甲方有权随时单方解除本合同，无需提前通知乙方，亦无需承担任何责任。
原文证据 “乙方完成开发后提交验收申请，验收是否合格以甲方满意为准，甲方有
潜在影响 可能增加履约、争议处理或赔偿成本
证据定位基于当前解析版本
"""

NORMAL_PAGE = """百度一下，你就知道
新闻 hao123 地图 贴吧 视频 图片 网盘
登录 注册 购物车 朋友圈
今日推荐：某科技公司发布新品
"""


def main() -> int:
    print("=" * 72)
    print("ContractMind 合同页对齐自检")
    print("=" * 72)

    # ① 页面识别
    check("① 认得出 ContractMind 审核结果页", syspage.looks_like_contractmind_page(PAGE_TEXT))
    check("① 普通网页不会误判", not syspage.looks_like_contractmind_page(NORMAL_PAGE))

    # ② 合同号提取
    cases = {
        "127.0.0.1:5173/contracts/8": 8,
        "http://127.0.0.1:5173/contracts/12": 12,
        "http://127.0.0.1:5173/contracts/8/risks": 8,
        "localhost:5173/#/contracts/3": 3,
    }
    bad = [t for t, want in cases.items() if syspage.contract_id_from_text(t) != want]
    check("② 从地址栏 URL 取合同号", not bad, "、".join(cases) if not bad else f"不对：{bad}")
    check("② 没有 URL 时返回 None", syspage.contract_id_from_text(PAGE_TEXT) is None)
    check("② 正文里的 contracts/8 不当路由", syspage.contract_id_from_text("本合同见 contracts/8 附件") is None)

    # ③ 原文区划分
    boundary = syspage.original_panel_boundary([
        ("合同原文 Word逻辑分页", (2110.0, 1070.0, 2385.0, 1095.0)),
        ("技术服务合同（风险演示用示例）", (2166.0, 1373.0, 2483.0, 1398.0)),
        ("智能审核结果", (3300.0, 1070.0, 3400.0, 1095.0)),
        ("原文证据", (3320.0, 2400.0, 3400.0, 2425.0)),
    ])
    check("③ 原文区右边界落在右侧面板左侧", boundary is not None and 3200 < boundary < 3300,
          f"boundary={boundary}")

    # ④ 后台结论与页面原文对齐
    sync = ContractMindSync()
    st = sync.status()
    if not st.reachable:
        # 后端没起（例如刚解压的新副本）时不算失败：这部分依赖系统在线，跳过并说明。
        check("④ 后台可达（未启动，跳过系统侧比对）", True, "ContractMind 后端未监听")
    else:
        if not st.logged_in:
            sync.restore_session()
            st = sync.status(refresh=True)
    if st.reachable and not st.logged_in:
        check("④ 已登录（尚未登录，跳过系统侧比对）", True,
              "新副本还没登录过——在面板里登录一次即可")
    elif st.reachable:
        contracts = sync.contracts_overview()
        check("④ 取到合同清单", bool(contracts), f"{len(contracts)} 份")
        target = None
        for c in contracts:
            if "风险演示" in str(c.get("title") or "") or (c.get("risk_count") == 3):
                target = c.get("id")
                break
        if target is None and contracts:
            target = contracts[0].get("id")
        risks = sync.contract_risks(target) if target else []
        check(f"④ 合同 #{target} 的后台风险条数", len(risks) >= 1, f"{len(risks)} 条")
        page_lines = PAGE_TEXT.splitlines()
        missing = []
        for r in risks:
            ev = str(r.get("evidence") or "").strip()
            if not ev:
                continue
            if not any(ev[:14] in ln for ln in page_lines):
                missing.append(f"{r.get('risk_name')}（证据不在页面上）")
        check("④ 每条后台风险的证据都能在页面原文里找到", not missing,
              "逐条可定位" if not missing else "；".join(missing))
        # 右侧面板的引用不该被当成原文区：原文行 x=2166 要在界内，右侧 x=3320 要在界外
        boundary2 = syspage.original_panel_boundary([
            ("原文证据", (3320.0, 2400.0, 3400.0, 2425.0)),
            ("技术服务合同", (2166.0, 1373.0, 2483.0, 1398.0)),
        ])
        check("④ 右侧「原文证据」引用被划在原文区之外",
              boundary2 is not None and 2166.0 < boundary2 <= 3320.0, f"boundary={boundary2}")

    # ⑤ 不崩
    try:
        url = browser.browser_url(1, "")          # 随便给个无效 hwnd
        check("⑤ 无效窗口读 URL 不崩", url is None, repr(url))
    except Exception as exc:                       # noqa: BLE001
        check("⑤ 无效窗口读 URL 不崩", False, f"{type(exc).__name__}: {exc}")
    browser.forget()

    failed = [r for r in RESULTS if not r[1]]
    for name, ok, detail in RESULTS:
        print(f" {(OK if ok else NO)} {name}" + (f" — {detail}" if detail else ""))
    print("-" * 72)
    print(f"通过 {len(RESULTS) - len(failed)}/{len(RESULTS)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
