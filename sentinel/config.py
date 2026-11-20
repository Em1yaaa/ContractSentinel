"""设置：持久化到 storage/settings.json（对应 docs/03 §4.2 的设置项结构）。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, asdict
from pathlib import Path

from .dpi import DpiSettings

PROJECT_ROOT = Path(__file__).resolve().parent.parent
STORAGE_DIR = PROJECT_ROOT / "storage"
LOGS_DIR = PROJECT_ROOT / "logs"
SETTINGS_PATH = STORAGE_DIR / "settings.json"

# 默认监控目标（D5 决策）：WPS / Office / 浏览器 / PDF 阅读器；图片查看器默认不勾选。
DEFAULT_MONITORED: list[str] = [
    # WPS Office（本机实测唯一在装：12.1.0.28505）
    "wps.exe", "et.exe", "wpp.exe", "wpspdf.exe", "wpscloudsvr.exe",
    # Microsoft Office（本机未安装，保留以便换机使用）
    "winword.exe", "excel.exe", "powerpnt.exe",
    # 浏览器
    "msedge.exe", "chrome.exe", "firefox.exe",
    # PDF 阅读器
    "acrobat.exe", "acrord32.exe", "foxitpdfreader.exe", "foxitreader.exe", "sumatrapdf.exe",
]

# 默认**不**监控（隐私）：图片/相册类
DEFAULT_EXCLUDED: list[str] = ["photos.exe", "Microsoft.Photos.exe", "dllhost.exe"]

# 图片查看器：默认不监控，设置里打开"同时监控图片查看器"才纳入
IMAGE_VIEWER_PROCESSES: set[str] = {
    "photos.exe", "mspaint.exe", "honeyview.exe", "imageglass.exe",
    "jpegview.exe", "xnview.exe", "acdsee.exe", "irfanview.exe",
}


@dataclass
class MonitorSettings:
    enabled: bool = True
    monitored_processes: list[str] = field(default_factory=lambda: list(DEFAULT_MONITORED))
    excluded_processes: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDED))
    include_images: bool = False                 # D5：图片查看器默认不勾选
    pause_on_password_field: bool = True
    # 轮询间隔：采集一帧只要 ~13ms，因此可以高频刷新"标注跟随窗口移动"；
    # 真正的分析由 ChangeTracker（变化 + 停顿）节流，不受这个值影响。
    poll_interval_ms: int = 400
    change_threshold: float = 0.02               # 帧指纹平均绝对差低于此值视为"没变"
    # 文档类应用的顶部工具栏/功能区占比：阅读区不得侵入该带，否则 OCR 会去识别
    # 图标与菜单文字（本机实测：侵入后行数 21 → 50，OCR 耗时 ~1.4s → ~9s）
    toolbar_band_ratio: float = 0.12
    toolbar_band_max_px: int = 280
    toolbar_band_min_px: int = 60


@dataclass
class AnalysisSettings:
    ocr_min_confidence: float = 0.4
    ocr_max_width: int = 1600                    # 送 VLM 前缩放上限（省 token）
    # 推理线程数：本机 6 核高负载下，2 线程比默认全核快约 3 倍（见 docs/07）
    ocr_intra_threads: int = 2
    vlm_enabled: bool = False                    # D4：默认走 ContractMind 已配置模型，可在设置里添加 API
    vlm_base_url: str = ""
    vlm_model: str = ""
    vlm_send_crop_only: bool = True               # 隐私：默认只发候选段落裁图
    cache_enabled: bool = True


@dataclass
class AppearanceSettings:
    high_contrast: bool = False                  # D1：低风险高对比模式
    show_status_chip: bool = True
    max_cards: int = 3
    animations: bool = True
    revision_color: str = "#B42332"              # 原文红字覆盖色（= ContractMind --danger）
    revision_mode: str = "cover"                 # cover=红字覆盖原文；contrast=原文加删除线+下方对照
    exclude_from_capture: bool = True            # 覆盖层不进入自己的截图，防止自我污染
    # 远程桌面/串流场景：如果通过远程画面看这台机器，被排除的窗口在远程画面里也看不到，
    # 这时需要允许被捕获。**默认开启**——本机用户 2026-08 确认是远程/串流观看；
    # 本机直接看屏幕时可关掉（更省、也少一层自污染风险）。自污染由 mask_regions +
    # last_drawn_rects 屏蔽解决（见 docs/11 §7）。
    allow_capture: bool = True
    border_width: float = 1.0                    # 框线宽度
    border_alpha: int = 110                      # 常态框线不透明度（0-255，越小越不显眼）
    hover_alpha: int = 235                       # 悬停时框线不透明度
    hover_grace_ms: int = 150                    # 鼠标移开后弹窗保留多久（很短，避免挡视线）
    hover_pad_x: int = 12                        # 悬停判定区左右外扩（逻辑像素）
    hover_pad_y: int = 14                        # 悬停判定区上下外扩
    # 悬浮图标（豆包式入口）与显示开关
    annotations_visible: bool = True             # 是否在页面上显示标注
    keyword_marks: bool = False                  # 是否就地把风险关键词标红（用户要求默认关）
    hover_cards: bool = True                     # 提示卡只在悬停时出现
    hide_hotkey: str = "Ctrl+Alt+H"              # 临时关闭本次显示的快捷键（支持单键或组合键）
    # 「立即重新框选」的快捷键：漏框/忘框时按一下强制重扫当前画面（默认 F9）
    rescan_hotkey: str = "F9"
    icon_pos: tuple[int, int] | None = None      # 悬浮图标位置（可拖动，记忆）
    # 实验性功能（2026-11-11）：总开关 + 面板控件配置（可添加/移除/拖动/右键配置，随时回退）
    experimental_enabled: bool = False           # 实验性功能总开关（默认关，关掉即还原）
    panel_widgets: dict = field(default_factory=dict)  # {widget_id: {"enabled": bool, "order": int}}


@dataclass
class SyncSettings:
    enabled: bool = False                        # D5：同步默认关闭
    contractmind_base_url: str = "http://127.0.0.1:8000/api/v1"
    contractmind_root: str = ""                  # ContractMind 安装位置；留空=自动发现（见 sentinel/paths.py）
    pull_rules: bool = True
    report_results: bool = False
    archive_contracts: bool = False


@dataclass
class AgentSettings:
    """Agent 化设置（docs/18）：默认二档半自主。"""
    enabled: bool = True
    autonomy_tier: int = 2            # 1=纯副驾 2=半自主 3=全自主
    auto_archive: bool = False        # 写侧：自动归档（需 match 分达标）
    auto_threshold: float = 0.85      # conf ≥ 此值 → 自动执行
    ask_threshold: float = 0.60       # conf ≥ 此值 → 问大脑二次意见 / 进决策队列
    archive_match_min: float = 0.80   # 自动归档的最低合同匹配分
    second_opinion: bool = True       # 中档置信度先问大脑二次意见
    skills_enabled: bool = True       # Skill 系统（docs/18 §6）


@dataclass
class Settings:
    dpi: DpiSettings = field(default_factory=DpiSettings)
    monitor: MonitorSettings = field(default_factory=MonitorSettings)
    analysis: AnalysisSettings = field(default_factory=AnalysisSettings)
    appearance: AppearanceSettings = field(default_factory=AppearanceSettings)
    sync: SyncSettings = field(default_factory=SyncSettings)
    agent: AgentSettings = field(default_factory=AgentSettings)
    version: int = 1

    # ------------------------------------------------------------------ 持久化
    def to_dict(self) -> dict:
        data = asdict(self)
        data["dpi"]["manual_resolution"] = list(self.dpi.manual_resolution) if self.dpi.manual_resolution else None
        data["dpi"]["manual_origin"] = list(self.dpi.manual_origin)
        return data

    def save(self, path: Path | None = None) -> Path:
        target = path or SETTINGS_PATH
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        return target

    @classmethod
    def load(cls, path: Path | None = None) -> "Settings":
        target = path or SETTINGS_PATH
        if not target.exists():
            return cls()
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return cls()
        return cls.from_dict(raw)

    @classmethod
    def from_dict(cls, raw: dict) -> "Settings":
        dpi_raw = dict(raw.get("dpi") or {})
        if dpi_raw.get("manual_resolution"):
            dpi_raw["manual_resolution"] = tuple(dpi_raw["manual_resolution"])
        if dpi_raw.get("manual_origin"):
            dpi_raw["manual_origin"] = tuple(dpi_raw["manual_origin"])
        dpi = DpiSettings(**{k: v for k, v in dpi_raw.items() if k in DpiSettings.__dataclass_fields__})
        return cls(
            dpi=dpi,
            monitor=_build(MonitorSettings, raw.get("monitor")),
            analysis=_build(AnalysisSettings, raw.get("analysis")),
            appearance=_build(AppearanceSettings, raw.get("appearance")),
            sync=_build(SyncSettings, raw.get("sync")),
            agent=_build(AgentSettings, raw.get("agent")),
            version=int(raw.get("version", 1)),
        )

    def is_monitored(self, process_name: str) -> bool:
        name = (process_name or "").lower()
        if not name:
            return False
        if name in {p.lower() for p in self.monitor.excluded_processes}:
            return False
        if self.monitor.include_images and name in IMAGE_VIEWER_PROCESSES:
            return True
        return name in {p.lower() for p in self.monitor.monitored_processes}


def _build(klass, raw: dict | None):
    data = raw or {}
    return klass(**{k: v for k, v in data.items() if k in klass.__dataclass_fields__})


def ensure_dirs() -> None:
    for d in (STORAGE_DIR, LOGS_DIR):
        d.mkdir(parents=True, exist_ok=True)
