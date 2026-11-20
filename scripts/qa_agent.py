"""QA：agent 化（docs/18）——共享大脑 / 策略分流 / 主循环 / 活动流 / 配置。

运行：python scripts/qa_agent.py
"""

from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from types import SimpleNamespace  # noqa: E402

from sentinel import config  # noqa: E402
from sentinel.agent import AgentLoop, SharedBrain, SyncCoordinator  # noqa: E402
from sentinel.agent.brain import BrainInfo  # noqa: E402
from sentinel.agent.policy import DecisionPolicy, Finding  # noqa: E402
from sentinel.agent.skills import SkillManager, parse_skill_md  # noqa: E402
from sentinel.decisions import DecisionStore  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


class _Handler(BaseHTTPRequestHandler):
    mode = "agree"

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length", 0))
        _body = json.loads(self.rfile.read(n) or b"{}")
        if self.mode == "agree":
            content = '{"agree": true, "adjusted_confidence": 0.9, "comment": "证据充分，同意判定"}'
        else:
            content = '{"agree": false, "adjusted_confidence": 0.5, "comment": "证据不足，建议人工复核"}'
        resp = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(resp)

    def log_message(self, *a):  # noqa: A002
        pass


def start_mock(port: int) -> HTTPServer:
    srv = HTTPServer(("127.0.0.1", port), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def make_brain(port: int, mode: str) -> SharedBrain:
    _Handler.mode = mode
    b = SharedBrain()
    b._cache = BrainInfo(
        provider="mock", model="mock-model",
        base_url=f"http://127.0.0.1:{port}/v1", api_key="k", source="cm-env",
    )
    b._cache_ts = time.time()
    return b


def main() -> int:
    port = 18931
    srv = start_mock(port)

    # ① 共享大脑：chat_text 走 OpenAI 兼容端点（mock）
    b = make_brain(port, "agree")
    ok, text, err = b.chat_text("sys", "user")
    check("① brain.chat_text 调通共享大脑", ok and "agree" in text, err)

    # ② 高置信 → 自动
    p = DecisionPolicy(b, config.AgentSettings())
    d = p.route(Finding(risk_type="liability", risk_name="责任条款", evidence="第五条……", confidence=0.9))
    check("② 策略：conf 0.9 → 自动", d.route == "auto", d.reason)

    # ③ 中档 + 二次意见同意 → 升级自动
    d = p.route(Finding(risk_type="payment", risk_name="付款条款", evidence="……", confidence=0.7))
    check("③ 策略：conf 0.7 + 二次意见同意 → 自动（升级）", d.route == "auto", d.reason)

    # ④ 中档 + 二次意见不同意 → 问
    b2 = make_brain(port, "disagree")
    p2 = DecisionPolicy(b2, config.AgentSettings())
    d = p2.route(Finding(risk_type="delivery", risk_name="交付条款", evidence="……", confidence=0.7))
    check("④ 策略：conf 0.7 + 二次意见不同意 → 问", d.route == "ask", d.reason)

    # ⑤ 低置信 → 仅标注
    d = p2.route(Finding(risk_type="data", risk_name="数据条款", evidence="……", confidence=0.4))
    check("⑤ 策略：conf 0.4 → 仅标注", d.route == "annotate", d.reason)

    # ⑥ 归档：match 达标 + 开自动归档 → 自动
    p6 = DecisionPolicy(b, config.AgentSettings(auto_archive=True))
    d = p6.route(Finding(action="archive", match_score=0.85, confidence=0.9, risk_name="采购合同"))
    check("⑥ 策略：归档 match 0.85 + 自动归档 → 自动", d.route == "auto", d.reason)

    # ⑦ 归档：match 不达标 → 问
    d = p6.route(Finding(action="archive", match_score=0.6, confidence=0.9, risk_name="采购合同"))
    check("⑦ 策略：归档 match 0.6 → 问", d.route == "ask", d.reason)

    # ⑧ 归档：未开自动归档 → 问
    p7 = DecisionPolicy(b, config.AgentSettings(auto_archive=False))
    d = p7.route(Finding(action="archive", match_score=0.9, confidence=0.9, risk_name="采购合同"))
    check("⑧ 策略：归档未开自动归档 → 问", d.route == "ask", d.reason)

    # ⑨ 大脑不可用 → 中档直接问（降级，不静默）
    b3 = SharedBrain()
    b3._cache = BrainInfo(provider="x", model="", base_url="", source="cm-env")
    b3._cache_ts = time.time()
    p3 = DecisionPolicy(b3, config.AgentSettings())
    d = p3.route(Finding(risk_type="payment", risk_name="付款条款", evidence="……", confidence=0.7))
    check("⑨ 策略：大脑不可用 + 中档 → 问（降级）", d.route == "ask", d.reason)

    # ⑩ 主循环：feed → 状态迁移 + 活动流 + 持久化
    logp = ROOT / "storage" / "qa_agent_log.json"
    if logp.exists():
        logp.unlink()
    events: list = []
    loop = AgentLoop(b, cm_sync=None, settings=config.Settings(), log_path=logp,
                     on_event=lambda a: events.append(a))
    loop.start()
    loop.feed_findings([Finding(risk_type="liability", risk_name="责任条款", evidence="第五条……", confidence=0.9)])
    time.sleep(1.2)
    loop.stop()
    check("⑩ 主循环：活动流有自动记录", any(e.action.startswith("auto") for e in events),
          str([e.action for e in events][-5:]))
    check("⑪ 主循环：活动流持久化", logp.exists())

    # ⑫ 配置：AgentSettings 往返（to_dict/from_dict）
    s = config.Settings()
    s.agent.autonomy_tier = 3
    s.agent.auto_archive = True
    d2 = config.Settings.from_dict(s.to_dict())
    check("⑫ 配置：AgentSettings 往返", d2.agent.autonomy_tier == 3 and d2.agent.auto_archive is True)

    # ⑬-⑯ 双端同步（mock CM + 真 DecisionStore）
    class _MockCM:
        def __init__(self, decisions):
            self.up = False
            self.pushed = 0
            self.decisions = decisions

        def status(self):
            return SimpleNamespace(reachable=self.up)

        def push_feedback(self):
            self.pushed += 1
            n = 0
            for dec in self.decisions.unsynced(200):
                self.decisions.mark_synced(dec.id)
                n += 1
            return n, 0, f"回传完成：成功 {n}"

        def archive_contract(self, text, review=False):
            return True, "已归档", 7

        def build_risk_map(self, cid):
            return {}

    tmpdb = ROOT / "storage" / "qa_agent_decisions.db"
    if tmpdb.exists():
        tmpdb.unlink()
    dec_store = DecisionStore(tmpdb)
    mock_cm = _MockCM(dec_store)
    coord = SyncCoordinator(mock_cm, dec_store)

    # ⑬ CM 停服：tick 不补同步
    resynced, _msg = coord.tick()
    check("⑬ 同步：CM 停服 → 不补同步", resynced is False and mock_cm.pushed == 0)

    # ⑮ agent 自动回传 → 决策记录（method=agent，CM 停服时待补同步）
    events2: list = []
    loop2 = AgentLoop(b, cm_sync=mock_cm, sync=coord, settings=config.Settings(),
                      log_path=ROOT / "storage" / "qa_agent_log2.json",
                      on_event=lambda a: events2.append(a))
    loop2.start()
    loop2.feed_findings([Finding(hit_id="h1", doc_hash="doc1", risk_type="payment",
                                 risk_name="付款条款", evidence="第六条……", confidence=0.9)])
    time.sleep(1.2)
    loop2.stop()
    ds = dec_store.list(10)
    check("⑮ 同步：agent 自动回传 → 决策记录（method=agent）",
          any(x.method == "agent" and x.risk_name == "付款条款" for x in ds),
          str([(x.method, x.risk_name) for x in ds]))
    check("⑮b 同步：CM 停服时决策未同步", dec_store.stats()["unsynced"] == 1)

    # ⑯ CM 恢复 → tick 触发补同步 → 决策 synced
    mock_cm.up = True
    resynced, msg = coord.tick()
    check("⑯ 同步：CM 恢复 → 补同步", resynced is True and mock_cm.pushed >= 1, msg)
    check("⑯b 同步：补同步后无未同步决策", dec_store.stats()["unsynced"] == 0)

    # ⑰-㉑ Skill 系统
    # ⑰ SKILL.md 解析（frontmatter + 正文 + triggers）
    sk = parse_skill_md("---\nname: t\ndisplay_name: 测试\ncategory: legal\ntriggers: 合同, 违约\n---\n正文 A")
    check("⑰ skill：SKILL.md 解析", sk is not None and sk.name == "t" and sk.triggers == ["合同", "违约"],
          str(sk))
    check("⑰b skill：无 frontmatter → None", parse_skill_md("纯正文") is None)

    # ⑱ 本地添加（目录复制）
    tmpskill = ROOT / "storage" / "qa_skill_src"
    tmpskill.mkdir(parents=True, exist_ok=True)
    (tmpskill / "SKILL.md").write_text(
        "---\nname: local-test\ndisplay_name: 本地测试\n---\n本地正文", encoding="utf-8")
    mgr = SkillManager(root=ROOT / "storage" / "qa_skills")
    got = mgr.add_local(tmpskill)
    check("⑱ skill：本地添加", got.name == "local-test" and (mgr.root / "local-test" / "SKILL.md").is_file())

    # ⑲ GitHub 添加（mock api + raw 服务）
    class _GH(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            from urllib.parse import urlparse
            p = urlparse(self.path).path
            if p == "/repos/zc/repo":
                body = b'{"default_branch": "main"}'
            elif p == "/repos/zc/repo/contents/":
                body = ('[{"name": "SKILL.md", "type": "file", "path": "SKILL.md"},'
                        '{"name": "references", "type": "dir", "path": "references"}]').encode()
            elif p == "/repos/zc/repo/contents/references":
                body = b'[{"name": "output-template.md", "type": "file", "path": "references/output-template.md"}]'
            elif p == "/zc/repo/main/SKILL.md":
                body = "---\nname: gh-test\ndisplay_name: GitHub 测试\ncategory: legal\n---\nGH 正文".encode()
            elif p == "/zc/repo/main/references/output-template.md":
                body = "模板内容".encode()
            else:
                body = b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):  # noqa: A002
            pass

    gport = 18932
    gsr = HTTPServer(("127.0.0.1", gport), _GH)
    threading.Thread(target=gsr.serve_forever, daemon=True).start()
    mgr_gh = SkillManager(root=ROOT / "storage" / "qa_skills",
                          api_base=f"http://127.0.0.1:{gport}",
                          raw_base=f"http://127.0.0.1:{gport}")
    g = mgr_gh.add_github(f"http://127.0.0.1:{gport}/zc/repo")
    check("⑲ skill：GitHub 添加（SKILL.md + references 都下载）",
          g.name == "gh-test" and (mgr_gh.root / "gh-test" / "references" / "output-template.md").is_file())

    # ⑳ 注入段：启用 skill 的正文出现；禁用不出现
    mgr_gh.set_enabled("gh-test", False)
    sec = mgr_gh.prompt_section("这是一份采购合同")
    check("⑳ skill：注入段含启用 skill、不含禁用",
          "本地正文" in sec and "GH 正文" not in sec, sec[:120])
    mgr_gh.set_enabled("gh-test", True)
    sec2 = mgr_gh.prompt_section("这是一份采购合同")
    check("⑳b skill：重新启用后注入", "GH 正文" in sec2)

    # ㉑ 删除
    check("㉑ skill：删除", mgr_gh.remove("local-test") and mgr_gh.get("local-test") is None)

    # ㉒-㉕ UI 层（面板 Agent 卡行 + 抽屉 Agent/技能区 + ControlCenter 集成）
    from PySide6.QtWidgets import QApplication  # noqa: E402
    import sentinel.panel as panel_mod  # noqa: E402

    app = QApplication.instance() or QApplication(sys.argv[:1])
    panel_mod.animations_enabled = lambda: False
    pstate = {"annotations_visible": True, "hover_cards": True, "border_alpha": 110,
              "border_width": 1.0, "hover_grace_ms": 550, "hover_pad_y": 14,
              "include_images": False, "poll_interval_ms": 400,
              "hotkey": "Ctrl+Alt+H", "rescan_hotkey": "F9", "auto_archive": True,
              "agent_tier": 2, "agent_auto_archive": False,
              "agent_auto_threshold": 85, "agent_ask_threshold": 60}
    panel = panel_mod.ControlPanel(pstate, "F8", "F9")
    panel.show()
    for _ in range(4):
        app.processEvents()

    # ㉒ Agent 卡行：set_agent_view 更新状态/大脑/活动
    panel.set_agent_view("分析中", "共享大脑：qwen3.8-flash（与 ContractMind 同一模型）", "自动回传：付款条款")
    check("㉒ 面板：Agent 卡行（状态+大脑+活动）",
          "分析中" in panel.lb_agent_state.text()
          and "qwen3.8-flash" in panel.lb_agent_state.text()
          and "自动回传" in panel.lb_agent_activity.text(),
          panel.lb_agent_state.text())

    # ㉓ 抽屉：Agent 区 + 技能区控件齐全
    check("㉓ 面板：抽屉 Agent 区（档位/自动归档/阈值）",
          panel.sl_agent_tier.value() == 2 and panel.sl_agent_auto.value() == 85
          and panel.sl_agent_ask.value() == 60 and not panel.sw_agent_archive.isChecked())
    check("㉓b 面板：抽屉技能区（输入/添加/列表）",
          panel.ed_skill_add is not None and panel.btn_skill_add is not None
          and panel._skills_rows is not None)
    skill_names = []
    for i in range(panel._skills_rows_lay.count()):
        it = panel._skills_rows_lay.itemAt(i)
        if it is not None and it.layout() is not None:
            w = it.layout().itemAt(0).widget()
            if w is not None:
                skill_names.append(w.text())
    check("㉓c 面板：技能列表含预装 skill",
          any("ai-contract-risk-review" in n or "AI合同审阅" in n for n in skill_names),
          str(skill_names))

    # ㉔ values() 带 agent 键
    vals = panel.values()
    check("㉔ 面板：values() 带 agent 键",
          vals.get("agent_tier") == 2 and abs(vals.get("agent_auto_threshold", 0) - 0.85) < 0.01
          and abs(vals.get("agent_ask_threshold", 0) - 0.60) < 0.01
          and vals.get("agent_auto_archive") is False, str({k: vals.get(k) for k in list(vals)[-4:]}))

    # ㉕ ControlCenter 集成：agent 栈 + 事件 → 面板/岛
    from sentinel import config as _cfg  # noqa: E402
    from sentinel.control import ControlCenter  # noqa: E402
    from PySide6.QtWidgets import QWidget  # noqa: E402

    class _FakeOverlay(QWidget):
        def __init__(self):
            super().__init__()
            self.border_alpha = 110
            self.hover_alpha = 200
            self.border_width = 1.0
            self.hover_grace_ms = 550
            self.hover_pad_y = 14
            self.hover_pad_x = 12
            self.hover_cards = True
            self.keyword_marks = False

        def set_enabled(self, on):
            pass

    ov = _FakeOverlay()
    ov.show()
    app.processEvents()
    settings = _cfg.Settings.load(_cfg.SETTINGS_PATH) if hasattr(_cfg.Settings, "load") else _cfg.load_settings()
    cc = ControlCenter(ov, settings, _cfg.SETTINGS_PATH)
    check("㉕ 集成：ControlCenter 起 agent 栈",
          cc.agent_loop is not None and cc.shared_brain is not None and cc.agent_skills is not None,
          f"loop={cc.agent_loop is not None} brain={cc.shared_brain is not None}")
    check("㉕b 集成：预装技能在位",
          any(s.name == "ai-contract-risk-review" for s in cc.agent_skills.list())
          and any(s.name == "legal-docs" for s in cc.agent_skills.list()),
          str([s.name for s in cc.agent_skills.list()]))

    class _Act:
        state = "ANALYZING"
        detail = "自动回传：付款条款"

    cc._apply_agent_event(_Act())
    app.processEvents()
    check("㉕c 集成：agent 事件 → 面板 Agent 卡行",
          "分析中" in cc.panel.lb_agent_state.text(), cc.panel.lb_agent_state.text())
    check("㉕d 集成：agent 事件 → 岛状态点", cc.icon.agent_state == "ANALYZING")

    # ㉕e apply()：档位/阈值 → settings.agent
    settings.agent.autonomy_tier = 1
    cc.apply({"agent_tier": 3, "agent_auto_archive": True,
              "agent_auto_threshold": 0.9, "agent_ask_threshold": 0.55}, initial=True)
    check("㉕e 集成：apply() 更新 settings.agent",
          settings.agent.autonomy_tier == 3 and settings.agent.auto_archive is True
          and abs(settings.agent.auto_threshold - 0.9) < 0.001
          and abs(settings.agent.ask_threshold - 0.55) < 0.001,
          f"tier={settings.agent.autonomy_tier} archive={settings.agent.auto_archive}")

    if cc.agent_loop is not None:
        cc.agent_loop.stop()
    panel.hide()
    ov.hide()

    # ㉖ 回归：主循环空闲存活（2026-11-10 修：超时哨兵与停止哨兵混淆 → 线程 0.5s 自杀）
    import time as _t  # noqa: E402
    loop2 = AgentLoop(b, sync=SyncCoordinator(mock_cm, DecisionStore(ROOT / "storage" / "qa_agent_decisions3.db")))
    loop2.start()
    _t.sleep(1.2)          # 空闲超过 2 个超时周期
    check("㉖ 回归：主循环空闲 1.2s 后仍存活", loop2._thread.is_alive())
    loop2.feed_findings([Finding(risk_type="T", risk_name="空闲后喂入", confidence=0.9, action="feedback")], "doc-x")
    _t.sleep(1.5)
    if not any(a.action == "auto:feedback" for a in loop2.activities):
        print("  [diag] thresholds:", loop2.policy._get("auto_threshold", None), loop2.policy._get("ask_threshold", None))
        for a in loop2.activities[-5:]:
            print("  [diag]", a.state, a.action, a.detail[:80])
    check("㉖b 回归：空闲后 feed 仍被处理", any(a.action == "auto:feedback" for a in loop2.activities))
    loop2.stop()

    srv.shutdown()
    gsr.shutdown()
    print(f"\nQA agent：{PASS} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
