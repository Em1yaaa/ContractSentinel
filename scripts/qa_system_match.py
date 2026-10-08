"""按正文认领合同的自检：WPS/PDF/网页里打开的合同，指纹对不上也要跟着系统走。

用户要求："组件就着系统来"——合同是在 ContractMind 网页里上传的，之后在本地打开同一份文件，
组件不该自己按规则再猜一遍，而应采用那份合同在后台的评审结论。

钉五件事：
  ① 空合同库 + 真实正文 → 能认领到后台合同，并采用它的结论（source=contractmind）；
  ② 认领到的合同，其风险条数/名字与后台一致；
  ③ 与任何合同都不像的正文 → 不安"硬凑"，退回本地结论（source=scan），不误用别人的结论；
  ④ 同一个指纹不会反复请求后台（代价控制）；
  ⑤ 后台不可达/未登录时安静退回本地（不影响框选主功能）。

用法：.venv\\Scripts\\python.exe scripts\\qa_system_match.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from sentinel import config, rules as rules_mod  # noqa: E402
from sentinel.contractmind_sync import ContractMindSync  # noqa: E402
from sentinel.docscan import DocumentScanner, FindingLibrary  # noqa: E402
from sentinel.document import DocumentResolver  # noqa: E402

OK = "\u2705"
NO = "\u274c"
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))


UNRELATED = (
    "本文件是办公室设备采购清单：打印机两台、硒鼓十支、A4 纸若干箱，"
    "送货地址为三楼行政部，联系人小张，电话分机 8021，付款走月结。"
    "另附：会议室投影仪灯泡需更换，请供应商一并报价；茶水间净水器滤芯按季度更换，"
    "工位照明如需改造请先报行政部审批，办公家具保修期内由供应商免费上门维修。"
) * 4


def new_scanner(text: str, sync: ContractMindSync, tmp: Path) -> DocumentScanner:
    lib = FindingLibrary(tmp / f"lib_{abs(hash(text)) % 10000}.db")
    sc = DocumentScanner(rules_mod.load_rules(), library=lib)
    sc.remote_resolver = lambda cid: sync.findings_for_contract(int(cid))
    sc.contract_matcher = lambda t: sync.match_contract_by_text(t)
    return sc


def main() -> int:
    print("=" * 72)
    print("按正文认领合同 · 自检")
    print("=" * 72)

    sync = ContractMindSync()
    st = sync.status()
    if not st.reachable:
        check("后台可达（未启动，跳过）", True, "ContractMind 后端未监听")
        for name, ok, detail in RESULTS:
            print(f" {(OK if ok else NO)} {name}" + (f" — {detail}" if detail else ""))
        print(f"通过 {len(RESULTS)}/{len(RESULTS)}")
        return 0
    if not st.logged_in:
        sync.restore_session()
        st = sync.status(refresh=True)
    if not st.logged_in:
        check("已登录（未登录，跳过）", True, "先在看板里登录一次")
        for name, ok, detail in RESULTS:
            print(f" {(OK if ok else NO)} {name}" + (f" — {detail}" if detail else ""))
        print(f"通过 {len(RESULTS)}/{len(RESULTS)}")
        return 0
    check("后台可达且已登录", True, f"{st.contracts} 份合同")

    # 找一份有风险的合同作为基准，并取它的正文（条款文本）
    contracts = sync.contracts_overview()
    target = None
    for c in contracts:
        if (c.get("risk_count") or 0) >= 1:
            target = c
            break
    if target is None:
        check("存在有风险的合同（跳过）", True, "后台没有带风险的合同")
        print("通过 1/1")
        return 0
    cid = int(target.get("id"))
    risks = sync.contract_risks(cid)
    corpus = sync.clause_corpus(refresh=True)
    body = corpus.get(cid, "")
    check(f"拿到合同 #{cid} 的正文用于比对", len(body) >= 80, f"{len(body)} 字")

    with tempfile.TemporaryDirectory(prefix="matchtest-") as td:
        tmp = Path(td)

        # ① 空库 + 真实正文 → 认领并采用后台结论
        sc = new_scanner(body, sync, tmp)
        got = sc.findings_for(body, title=f"#{cid}", path="", persist=False)
        check("① 按正文认领到合同并采用其后台结论", sc.last_source == "contractmind",
              f"source={sc.last_source} 条数={len(got)}｜{sc.last_match_note}")
        check("① 认领到的就是那一号合同", sc.last_remote_contract == cid,
              f"认领={sc.last_remote_contract} 期望={cid}")

        # ② 条数与名字与后台一致
        want = {(str(r.get("risk_name") or ""), str(r.get("risk_level") or "").upper())
                for r in risks if str(r.get("evidence") or "").strip()}
        have = {(f.risk_name, f.level) for f in got}
        check("② 结论与后台逐条一致", have == want,
              f"后台 {len(want)} 类 / 组件 {len(have)} 类" + ("" if have == want else f"：{have ^ want}"))

        # ③ 不相干的正文不硬凑
        sc2 = new_scanner(UNRELATED, sync, tmp)
        got2 = sc2.findings_for(UNRELATED, title="采购清单", path="", persist=False)
        check("③ 不相干的正文退回本地、不误用他人结论",
              sc2.last_source != "contractmind" and sc2.last_remote_contract == 0,
              f"source={sc2.last_source} 认领={sc2.last_remote_contract} 本地条数={len(got2)}")

        # ④ 同一指纹不重复请求
        calls = {"n": 0}
        sc3 = new_scanner(UNRELATED, sync, tmp)
        sc3.contract_matcher = lambda t: (calls.__setitem__("n", calls["n"] + 1), (None, 0.0, "计次"))[1]
        for _ in range(5):
            sc3.findings_for(UNRELATED, title="采购清单", path="", persist=False)
        check("④ 同一指纹只试一次（5 轮只调用 1 次）", calls["n"] == 1, f"调用 {calls['n']} 次")

        # ⑤ 后台故障时安静退回本地
        def boom(_t):
            raise RuntimeError("后端挂了")

        sc4 = new_scanner(body, sync, tmp)
        sc4.contract_matcher = boom
        got4 = sc4.findings_for(body, title="坏后端", path="", persist=False)
        check("⑤ 后台异常时退回本地不报错", sc4.last_source in ("scan", "library"),
              f"source={sc4.last_source} 条数={len(got4)}")

    failed = [r for r in RESULTS if not r[1]]
    for name, ok, detail in RESULTS:
        print(f" {(OK if ok else NO)} {name}" + (f" — {detail}" if detail else ""))
    print("-" * 72)
    print(f"通过 {len(RESULTS) - len(failed)}/{len(RESULTS)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
