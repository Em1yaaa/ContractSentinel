# 合同哨兵 ContractSentinel

> **一句话定义**：一个常驻桌面的悬浮组件。它实时识别你正在看的窗口（浏览器 / Word / PDF / 图片），发现合同内容就自动读取全文并联系前后文分析；一旦你阅读的区域出现风险条款，就在屏幕上框出该段并标注等级与类型；点击提示即可看到分析、原文红字修订与修改建议，可选择"接受 / 拒绝"，接受后由组件改写原文或生成完整修订合同，并可与 ContractMind 同步。

- **项目根目录**：`<PROJECT_ROOT>`
- **阶段**：**已实现并验证**（M0–M3 全绿 + 与 ContractMind 对齐自检全绿 + 交付包可一键安装到别人电脑）
- **与 ContractMind 的关系**：**独立进程、独立目录、独立虚拟环境**，只通过 HTTP API 对接；ContractMind 目录全程只读，见下方硬约束。
- **代码规模**：`sentinel/` 33 个模块 10514 行，`scripts/` 87 个脚本 12522 行（含自检与同步工具）。

> **给别人用**：把 `dist\ContractSentinel-<日期>.zip` 发过去即可。对方解压 → `首次安装.bat`
> →（没自动找到时）`配置ContractMind路径.bat` → 启动 ContractMind 后端 → `启动组件.bat`。
> 见 `接收方必读.md` 与本文件第 7 节。

---

## 1. 文档索引

| 文档 | 内容 | 适合谁读 |
|---|---|---|
| `docs/01-需求规格.md` | 需求编号化（FR/NFR）、用户故事、验收标准、明确不做的事、待确认决策点 | 需求方 / 评审 |
| `docs/02-总体技术方案.md` | 架构分层、技术选型与被否方案、五大关键机制、数据模型、性能预算、目录结构 | 开发 |
| `docs/03-界面与交互规范.md` | 覆盖层三种视图、等级配色、设置面板信息架构、完整交互时序 | 设计 / 前端 |
| `docs/04-与ContractMind集成方案.md` | 只读约束下的集成边界、**零改动集成映射表**、一键同步语义、可选深度集成 | 开发 / 集成 |
| `docs/05-实施计划与风险登记.md` | M0–M5 里程碑、任务拆解与工作量、待实测验证清单、风险登记册、本机实测附录 | 项目管理 |
| `docs/06-ContractMind改动需求清单.md` | D3 决策要求的"需要改 ContractMind 的地方"清单（10 条，含不改时的降级方案） | 决策 |
| `docs/07-M0验证报告.md` | **M0 实测报告**：链路是否打通、性能数字、与方案的差异修订 | 全体 |
| `docs/08-M1验证报告.md` | **M1 实测报告**：规则闭环、合同闸门、36/36 离线自检、六个真问题的修复、UIA 在 WPS 不可用的证据 | 全体 |
| `docs/09-M2验证报告.md` | **M2 实测报告**：WPS COM 读全文、条款切片与前后文、VLM 端到端与融合评分、锚点重投影、系统代理坑 | 全体 |
| `docs/10-M3验证报告.md` | **M3 实测报告**：红字覆盖、Word 原地改写与备份/回退、PDF→Word 修订版、接受拒绝撤销闭环 | 全体 |
| `docs/11-覆盖层跟随与悬停修复.md` | **交互修复**：标注跟随窗口移动、卡片改为悬停显示、边框变细、实时刷新（含真机像素级验证） | 全体 |
| `docs/演示指南.md` | 每个已实现功能的一键复现命令与预期结果 | 全体 |
| `sentinel/` | 主程序（窗口感知 / DPI 自感知 / 采集 / 覆盖层 / 配置 / 分析 / 视觉识别层） | 开发 |
| `scripts/` | 自检与演示脚本（`check_m0.py`、`demo_overlay.py`、`bench_ocr.py` 等） | 开发 |
| `probes/probe_windows.py` | 本机可行性探测脚本（纯 stdlib，可重复运行） | 开发 |
| `probes/probe_result.json` | 探测原始结果（窗口识别 / 采集耗时 / DPI） | 开发 |

---

## 2. 当前进度

| 项目 | 状态 |
|---|---|
| ContractMind 前端风格与设计系统调研 | ✅ 完成（只读，含 token / 布局 / 组件复用清单 / 依赖版本） |
| ContractMind 后端接口与数据模型调研 | ✅ 完成（53 条路由逐条核对 openapi 快照、20 张表、存储布局、扩展点） |
| ContractMind 分析能力可复用性盘点 | ✅ 完成（风险引擎 / LLM 契约 / 解析坐标能力 / 报告） |
| 本机可行性探测（窗口识别 + 采集耗时 + DPI） | ✅ 完成，见 `probes/probe_result.json` |
| 需求规格、技术方案、界面规范、集成方案、实施计划 | ✅ 本方案集（含 D1–D6 决策已落档） |
| **M0 可行性验证** | ✅ **已完成**：真实 WPS 窗口上跑通「采集 → 图像识别 → 规则命中 → 覆盖层框选 + 提示卡」，见 `docs/07-M0验证报告.md` |
| **M1 规则快路径闭环** | ✅ **已完成**：合同闸门 + 阅读区 ROI + 变化节流 + 跨行合并/重叠收敛 + 规则库（快照/内置/远端同步），离线自检 36/36，见 `docs/08-M1验证报告.md` |
| **M2 全文与上下文分析** | ✅ **已完成**：WPS COM 读全文（531 字/30 段 → 9 条款片段）、前后文窗口、VLM 端到端 + 融合评分、锚点滚动重投影，离线自检 49/49，见 `docs/09-M2验证报告.md` |
| **M3 修订与改写** | ✅ **已完成**：原文红字覆盖（含对照视图）、Word COM 原地改写（修订痕迹+备份+回退）、PDF→Word 修订版（D2）、接受/拒绝/撤销闭环，离线自检 36/36，见 `docs/10-M3验证报告.md` |
| **M4 设置前端与一键同步** | ✅ **已完成**：控制面板（ContractMind 登录 / 合同清单 / 评审状态 / 风险清单 / 拉取规则 / 归档 / 反馈 / 报告）+ 悬浮球 + 设置持久化 |
| **后台结论落到原文** | ✅ **已完成**：归档后用 ContractMind 的 `/risks` 结论替换本地判定，按原文定位框选（白/黄/红 = 低/中/高），右键展开说明 |
| **就着系统来（合同页对齐）** | ✅ **已完成**：在 ContractMind 自己的合同页面上，组件从地址栏读出合同号（`/contracts/8`，UIA 实测 0.2s）、直接采用该合同的后台结论框选原文，并把右侧结果栏排除在原文区之外；读不到地址栏时用页面正文与后台合同逐份比对（2-gram Dice）兜底，自检 `qa_system_page.py` 11/11 |
| **交付给别人能跑** | ✅ **已完成**：ContractMind 路径不写死（自动发现 / 配置文件 / 环境变量）、`首次安装.bat` 一键建环境、`qa_package_parity.py` 证明交付包与源目录结论逐条一致（13/13） |

---

## 3. 本机实测数据（决定架构的关键事实）

| 事实 | 数值 | 影响 |
|---|---|---|
| 屏幕分辨率 / DPI | 3840×2160，DPI 144（150% 缩放），单显示器 | 覆盖层必须 Per-Monitor DPI Aware v2 |
| 未声明 DPI 感知时的坐标系 | 同一块屏被报成 2560×1440（1.5× 虚拟化） | 坐标错位 1.5 倍，必须显式声明 DPI 感知 |
| GDI BitBlt 全屏采集耗时 | 中位 **60.6 ms/帧**（≈16 fps 上限） | 全屏高频轮询不可行，须用 WGC/DXGI 或区域化+降采样 |
| GDI 前台窗口 ROI 采集 | 中位 **50.3 ms**（3840×2088） | ROI 化收益有限，同样需要更快的采集通道 |
| 帧哈希变化检测 | 5 帧得到 5 个不同哈希 | 变更触发式分析可用，无需固定帧率 |
| DWM 扩展边框 vs `GetWindowRect` | 3851,2099 vs 3840,2088 | 必须用 `DwmGetWindowAttribute(DWMWA_EXTENDED_FRAME_BOUNDS)` 取真实可见边界 |
| 最小化窗口 | 大量窗口矩形为 `-32000` | 必须过滤 `IsIconic`，否则会出现幽灵框 |
| 窗口识别 | 32 个可见窗口，类名/进程名/标题全部可取（Chrome_WidgetWin_1、CabinetWClass、WinWord 等） | "识别我在看哪个窗口"没有技术障碍 |
| 可用独立 Python | `C:\Program Files\Python311\python.exe`（3.11.9）；PATH 无 python，无 py 启动器 | 新项目需自建虚拟环境（不借用 ContractMind 的 `.venv`） |
| pypi 连通性 | `pypi.org:443` 可达 | 可安装 PySide6 等依赖 |
| 联网搜索服务 | SearXNG 不可用（`fetch failed`） | 查外部资料需另想办法，方案不依赖在线检索 |

---

## 4. 硬约束（已写入工作区记忆）

1. **不得修改、添加、删除 `<ContractMind_DIR>` 下任何内容**（含 `.venv`、`storage`、`logs`、`__pycache__`、`.env`、`dist-deploy`），只允许只读查看。
2. 由此推导出的工程纪律：
   - 不启动 ContractMind 的前后端（会写 `logs/`、`storage/`、数据库）；
   - **不直接 import** ContractMind 的 Python 包：那会生成 `__pycache__`。若确需复用，必须 `python -B` / `sys.dont_write_bytecode=True`（并把 `PYTHONPYCACHEPREFIX` 指向本项目目录）后才允许，详见 `docs/02` §6.3；
   - 集成只走其**公开 HTTP API**（由你手动启动 ContractMind 服务）；
   - 新项目依赖装进自己的虚拟环境。
   - 若确需改动 ContractMind（如新增同步接口），**必须先取得你的明确同意**，见 `docs/04` §5。

---

## 5. 实际目录结构

```text
human machine collaboration/
├─ README.md                  ← 本文件
├─ 接收方必读.md               ← 交给别人时对方先看这个
├─ 首次安装.bat                ← 对方：建 .venv + 装依赖 + 环境自检
├─ 配置ContractMind路径.bat    ← 对方：ContractMind 没被自动发现时用它指定
├─ 启动组件.bat                ← 启动悬浮组件（参数原样透传）
├─ 自检.bat                    ← 六个环节的完整自检
├─ requirements.txt           ← 精确版本依赖（Python 3.11）
├─ dist/                      ← make_package.py 产出的交付包（zip + 目录）
├─ docs/                      ← 方案与验证文档集（01–17 + 演示指南）
├─ samples/                   ← 演示合同（docx / pdf / txt / html / png）
├─ sentinel/                  ← 主程序（33 个模块）
│  ├─ capture.py roi.py dpi.py winapi.py     采集 / ROI / DPI / Windows 接口
│  ├─ analyze.py rules.py taxonomy.py fuse.py 规则快路径 + 融合评分
│  ├─ docscan.py standards.py                文档级筛选（一次算好、缓存复用）
│  ├─ document.py anchor.py vision/          文档定位 / 锚点重投影 / OCR+VLM
│  ├─ overlay.py control.py mousehook.py     覆盖层 / 面板与悬浮球 / 右键交互
│  ├─ rewrite.py decisions.py                改写与接受拒绝留痕
│  ├─ contractmind.py contractmind_sync.py   对方 HTTP 客户端 + 同步门面
│  ├─ credential_store.py                    登录 token 存 DPAPI（不落明文）
│  ├─ gate.py paths.py config.py             合同闸门 / 路径解析 / 设置
│  └─ pipeline.py context.py net.py          管线 / 上下文 / 网络
├─ scripts/                   ← 运行工具与全部自检（87 个脚本）
│  ├─ demo_overlay.py                        组件入口
│  ├─ make_package.py                        生成交付包（裁剪+脱敏+审计）
│  ├─ first_run_check.py set_contractmind_root.py  环境自检 / 路径配置
│  ├─ qa_package_parity.py                   交付包与源目录结论一致性对照
│  └─ selftest_m1/m2/m3.py qa_*.py           离线自检与专项自检
├─ storage/                   ← 运行期数据（settings / 快照 / 合同库 / 决策库）
└─ logs/                      ← 组件自己的日志
```

---

## 6. 怎么跑、怎么验

```bat
首次安装.bat                  :: 只做一次：建 .venv、装依赖、跑环境自检
启动组件.bat                  :: 启动组件（先启动 ContractMind 后端）
自检.bat                      :: 六个环节：M1/M2/M3 + 文档库 + 自动归档 + CPU 闸门 + 后台链路 + 对齐
```

单独验证某项：

```bat
.venv\Scripts\python.exe scripts\first_run_check.py          :: 环境 / 位置 / 快照 / OCR 实测
.venv\Scripts\python.exe scripts\check_contractmind_fit.py   :: 与 ContractMind 对齐（只读）
.venv\Scripts\python.exe scripts\qa_package_parity.py --other dist\ContractSentinel-<日期>
```

---

## 7. 交付与打包

```bat
.venv\Scripts\python.exe scripts\make_package.py             :: 产出 dist\ContractSentinel-<日期>\ 与 .zip
```

打包器做四件事（顺序固定）：

1. **裁**：只带 `sentinel/ scripts/ docs/ samples/` 与入口文件；剔除 `.venv`（1.1 GB）、
   `logs/`、`probes/`、`__pycache__`、所有 `.db`、登录凭据、Office 锁文件与脚本备份。
2. **带行为**：`storage/` 只放**决定使用效果**的四份文件——`rules_snapshot.json`（ContractMind
   的 19 条真实规则）、`contractmind_taxonomy.json`（8 张表）、`contractmind_standards.json`、
   `settings.json`（自动归档开关等）。对方还没连上 ContractMind 时，框选结论也已经和我这边一致。
3. **脱敏**：文档里的本机绝对路径换成占位符；快照的 `source` 元数据改成 `<ContractMind>/…`；
   `settings.sync.contractmind_root` 清空。
4. **审**：全量扫一遍 API key / 口令 / 本机用户名 / 本机绝对路径，**命中任何一处就中止打包**。

`qa_package_parity.py` 负责证明"交付包和源目录结论一模一样"：在两个目录里各起一个子进程
（各自读自己的 storage），用**一次性的空合同库**做冷扫，比对规则版本与条数、8 张 taxonomy 表、
17 条标准条款、全部决定行为的设置项，以及 samples 里每份合同的逐条结论。当前 13/13 通过。

---

## 8. 下一步

实现部分已收口。后续可选方向：把"本地判定 + 后台结论"从"后台替换本地"改为按需叠加；
把缺失条款（无原文可定位）也纳入框选以外的可视化提示。
