"""DPI / 缩放自感知与坐标换算。

为什么必须做（实测证据，见 probes/probe_result.json）：
  本机屏幕真实为 3840×2160 @ DPI 144（150%）。若进程不声明 DPI 感知，
  同一块屏会被系统报成 2560×1440 —— 1.5 倍系统性误差，是标注框错位的头号原因。

设计口径（对应 docs/01 §8「屏幕自感知」）：
  * 默认自感知：声明 Per-Monitor DPI Aware v2，逐显示器读取真实 DPI 与物理像素。
  * 可手动覆盖：设置中关闭自感知后，由用户指定缩放比与分辨率；
    此时仍然以"用户给出的物理像素"为内部口径，只是不再向系统查询。
  * 内部统一使用**物理像素**，逻辑像素只在需要与外部输入对齐时出现。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
from dataclasses import dataclass, asdict

from . import winapi

user32 = ctypes.WinDLL("user32", use_last_error=True)
try:
    shcore = ctypes.WinDLL("shcore", use_last_error=True)
except OSError:  # pragma: no cover - 老系统
    shcore = None

MDT_EFFECTIVE_DPI = 0
DWMWA_EXTENDED_FRAME_BOUNDS = winapi.DWMWA_EXTENDED_FRAME_BOUNDS


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("rcMonitor", winapi.RECT),
        ("rcWork", winapi.RECT),
        ("dwFlags", wt.DWORD),
        ("szDevice", ctypes.c_wchar * 32),
    ]


MONITORENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HMONITOR, wt.HDC, ctypes.POINTER(winapi.RECT), wt.LPARAM)


@dataclass(slots=True)
class MonitorInfo:
    device: str
    bounds: tuple[int, int, int, int]     # 物理像素 (l, t, r, b)
    work: tuple[int, int, int, int]
    dpi: int
    primary: bool

    @property
    def scale(self) -> float:
        return round(self.dpi / 96.0, 4)

    @property
    def size(self) -> tuple[int, int]:
        return (self.bounds[2] - self.bounds[0], self.bounds[3] - self.bounds[1])

    def to_dict(self) -> dict:
        d = asdict(self)
        d["scale"] = self.scale
        d["size"] = self.size
        return d


@dataclass(slots=True)
class DpiSettings:
    """DPI 相关设置（持久化在 storage/settings.json）。"""

    autosense: bool = True
    manual_scale: float = 1.0
    manual_resolution: tuple[int, int] | None = None      # (宽, 高) 物理像素
    manual_origin: tuple[int, int] = (0, 0)


def enable_per_monitor_v2() -> str:
    """声明 Per-Monitor DPI Aware v2。返回实际生效的方式，用于诊断。"""
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return "per-monitor-v2"
    except Exception:
        pass
    try:
        if shcore is not None and shcore.SetProcessDpiAwareness(2) == 0:
            return "per-monitor"
    except Exception:
        pass
    try:
        if user32.SetProcessDPIAware():
            return "system-aware"
    except Exception:
        pass
    return "unaware"


def system_dpi() -> int:
    try:
        return int(user32.GetDpiForSystem())
    except Exception:
        return 96


def monitor_dpi(hmonitor) -> int:
    if shcore is not None:
        try:
            x, y = wt.UINT(0), wt.UINT(0)
            if shcore.GetDpiForMonitor(wt.HMONITOR(hmonitor), MDT_EFFECTIVE_DPI, ctypes.byref(x), ctypes.byref(y)) == 0:
                return int(x.value)
        except Exception:
            pass
    return system_dpi()


def monitors() -> list[MonitorInfo]:
    """枚举所有显示器（物理像素 + 各自 DPI）。"""
    out: list[MonitorInfo] = []

    def cb(hmon, _hdc, _lprc, _lp):
        mi = MONITORINFOEXW()
        mi.cbSize = ctypes.sizeof(MONITORINFOEXW)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            r, w = mi.rcMonitor, mi.rcWork
            out.append(
                MonitorInfo(
                    device=mi.szDevice,
                    bounds=(r.left, r.top, r.right, r.bottom),
                    work=(w.left, w.top, w.right, w.bottom),
                    dpi=monitor_dpi(hmon),
                    primary=bool(mi.dwFlags & 1),  # MONITORINFOF_PRIMARY
                )
            )
        return True

    user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(cb), 0)
    if not out:  # 兜底：至少给出主屏
        w = user32.GetSystemMetrics(0)
        h = user32.GetSystemMetrics(1)
        out.append(MonitorInfo("\\\\.\\DISPLAY1", (0, 0, w, h), (0, 0, w, h), system_dpi(), True))
    return out


class DisplayManager:
    """坐标空间的唯一权威：把"屏幕物理像素"作为内部口径，并支持手动覆盖。"""

    def __init__(self, settings: DpiSettings | None = None):
        self.settings = settings or DpiSettings()
        self.awareness = enable_per_monitor_v2()
        self.monitors: list[MonitorInfo] = []
        self.refresh()

    def refresh(self) -> None:
        self.monitors = monitors()

    # ---------------------------------------------------------------- 查询
    @property
    def primary(self) -> MonitorInfo:
        for m in self.monitors:
            if m.primary:
                return m
        return self.monitors[0]

    def virtual_bounds(self) -> tuple[int, int, int, int]:
        """所有显示器的并集（物理像素），覆盖负坐标副屏。"""
        if self.settings.autosense:
            left = min(m.bounds[0] for m in self.monitors)
            top = min(m.bounds[1] for m in self.monitors)
            right = max(m.bounds[2] for m in self.monitors)
            bottom = max(m.bounds[3] for m in self.monitors)
            return (left, top, right, bottom)
        ox, oy = self.settings.manual_origin
        w, h = self.settings.manual_resolution or self.primary.size
        return (ox, oy, ox + w, oy + h)

    def monitor_at(self, x: int, y: int) -> MonitorInfo:
        for m in self.monitors:
            l, t, r, b = m.bounds
            if l <= x < r and t <= y < b:
                return m
        return self.primary

    def scale_at(self, x: int = 0, y: int = 0) -> float:
        if not self.settings.autosense:
            return float(self.settings.manual_scale)
        return self.monitor_at(x, y).scale

    def dpi_at(self, x: int = 0, y: int = 0) -> int:
        if not self.settings.autosense:
            return int(round(96 * self.settings.manual_scale))
        return self.monitor_at(x, y).dpi

    # ---------------------------------------------------------------- 换算
    def logical_to_physical(self, x: float, y: float) -> tuple[int, int]:
        """仅在"拿到了逻辑像素坐标"时使用（例如某些未声明感知的第三方接口）。"""
        s = self.scale_at(int(x), int(y))
        return (int(round(x * s)), int(round(y * s)))

    def physical_to_logical(self, x: float, y: float) -> tuple[int, int]:
        s = self.scale_at(int(x), int(y))
        if s <= 0:
            return (int(x), int(y))
        return (int(round(x / s)), int(round(y / s)))

    def clamp_to_virtual(self, rect: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
        """把矩形裁到虚拟桌面范围内，避免覆盖层画到屏幕外。"""
        vl, vt, vr, vb = self.virtual_bounds()
        l, t, r, b = rect
        return (max(l, vl), max(t, vt), min(r, vr), min(b, vb))

    # ---------------------------------------------------------------- 诊断
    def describe(self) -> dict:
        return {
            "autosense": self.settings.autosense,
            "awareness": self.awareness,
            "system_dpi": system_dpi(),
            "monitors": [m.to_dict() for m in self.monitors],
            "virtual_bounds": self.virtual_bounds(),
            "manual": {
                "scale": self.settings.manual_scale,
                "resolution": self.settings.manual_resolution,
                "origin": self.settings.manual_origin,
            },
        }
