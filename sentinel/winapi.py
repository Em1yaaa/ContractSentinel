"""Win32 薄封装：窗口枚举、前台窗口、DWM 真实边界、进程路径、客户区屏幕坐标。

设计口径（来自 docs/02 §4.1 与 probes/probe_result.json 的实测）：
  * 边界一律取 DWM 扩展边框，而不是 GetWindowRect（后者含不可见阴影边距，
    实测同一窗口为 (-11,-11)-(3851,2099) vs 真实 (0,0)-(3840,2088)）。
  * 最小化窗口的矩形是不可信的 -32000，必须用 IsIconic 过滤。
  * 所有坐标都是**物理像素**（调用方负责先声明 DPI 感知，见 dpi.enable_per_monitor_v2）。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
from dataclasses import dataclass, asdict

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)


class RECT(ctypes.Structure):
    _fields_ = [("left", wt.LONG), ("top", wt.LONG), ("right", wt.LONG), ("bottom", wt.LONG)]


class POINT(ctypes.Structure):
    _fields_ = [("x", wt.LONG), ("y", wt.LONG)]


@dataclass(slots=True)
class WindowInfo:
    """一个顶层窗口的可观测事实（全部为物理像素）。"""

    hwnd: int
    title: str
    class_name: str
    pid: int
    process: str
    bounds: tuple[int, int, int, int]        # left, top, right, bottom（DWM 扩展边框）
    client_origin: tuple[int, int]           # 客户区左上角在屏幕上的物理坐标
    client_size: tuple[int, int]             # 客户区物理宽高
    dpi: int
    iconic: bool
    cloaked: bool
    foreground: bool

    @property
    def size(self) -> tuple[int, int]:
        return (self.bounds[2] - self.bounds[0], self.bounds[3] - self.bounds[1])

    @property
    def client_rect(self) -> tuple[int, int, int, int]:
        """客户区的屏幕物理矩形 (x, y, w, h)——采集与标注都用这个口径。"""
        return (self.client_origin[0], self.client_origin[1], self.client_size[0], self.client_size[1])

    def to_dict(self) -> dict:
        return asdict(self)


_bind_done = False


def bind() -> None:
    """统一声明 argtypes/restype，避免 64 位下句柄被截断成 32 位。"""
    global _bind_done
    if _bind_done:
        return
    user32.GetForegroundWindow.restype = wt.HWND
    user32.GetWindowTextLengthW.argtypes = [wt.HWND]
    user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.IsWindowVisible.argtypes = [wt.HWND]
    user32.IsIconic.argtypes = [wt.HWND]
    user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(RECT)]
    user32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(RECT)]
    user32.ClientToScreen.argtypes = [wt.HWND, ctypes.POINTER(POINT)]
    user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    user32.EnumWindows.argtypes = [WNDENUMPROC, wt.LPARAM]
    user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetAncestor.argtypes = [wt.HWND, ctypes.c_uint]
    user32.GetAncestor.restype = wt.HWND
    user32.WindowFromPoint.argtypes = [POINT]
    user32.WindowFromPoint.restype = wt.HWND
    user32.GetTopWindow.argtypes = [wt.HWND]
    user32.GetTopWindow.restype = wt.HWND
    user32.GetWindow.argtypes = [wt.HWND, ctypes.c_uint]
    user32.GetWindow.restype = wt.HWND
    kernel32.OpenProcess.restype = wt.HANDLE
    kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    kernel32.CreateMutexW.restype = wt.HANDLE
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
    _bind_done = True


# --------------------------------------------------------------------------- 基础查询

def window_title(hwnd: int) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def process_path(pid: int) -> str:
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        size = wt.DWORD(2048)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        kernel32.CloseHandle(handle)


def process_name(pid: int) -> str:
    return os.path.basename(process_path(pid))


def is_cloaked(hwnd: int) -> bool:
    val = ctypes.c_int(0)
    ok = dwmapi.DwmGetWindowAttribute(wt.HWND(hwnd), ctypes.c_uint(DWMWA_CLOAKED), ctypes.byref(val), ctypes.sizeof(val))
    return bool(val.value) if ok == 0 else False


def frame_bounds(hwnd: int) -> tuple[int, int, int, int]:
    """DWM 扩展边框；不可用时回退 GetWindowRect。"""
    frame = RECT()
    if dwmapi.DwmGetWindowAttribute(
        wt.HWND(hwnd), ctypes.c_uint(DWMWA_EXTENDED_FRAME_BOUNDS), ctypes.byref(frame), ctypes.sizeof(frame)
    ) == 0:
        return (frame.left, frame.top, frame.right, frame.bottom)
    raw = RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(raw))
    return (raw.left, raw.top, raw.right, raw.bottom)


def client_rect_screen(hwnd: int) -> tuple[tuple[int, int], tuple[int, int]]:
    """客户区：返回 ((屏幕 x, 屏幕 y), (宽, 高))，均为物理像素。"""
    rc = RECT()
    user32.GetClientRect(hwnd, ctypes.byref(rc))
    origin = POINT(rc.left, rc.top)
    user32.ClientToScreen(hwnd, ctypes.byref(origin))
    return (origin.x, origin.y), (rc.right - rc.left, rc.bottom - rc.top)


def foreground_hwnd() -> int:
    """当前前台窗口句柄；没有前台窗口（切会话/锁屏瞬间）时返回 0。

    注意：`GetForegroundWindow()` 在某些时刻会返回 NULL，直接 `int()` 会抛
    `TypeError: int() argument must be ... not 'NoneType'`（实测在切桌面/远程会话时反复刷屏）。
    """
    handle = user32.GetForegroundWindow()
    if not handle:
        return 0
    try:
        return int(handle)
    except (TypeError, ValueError):
        return 0


def cursor_pos() -> tuple[int, int]:
    pt = POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return (pt.x, pt.y)


def window_dpi(hwnd: int) -> int:
    try:
        return int(user32.GetDpiForWindow(wt.HWND(hwnd)))
    except Exception:
        return 96


# --------------------------------------------------------------------------- 枚举

def window_info(hwnd: int, fg: int | None = None) -> WindowInfo | None:
    if not user32.IsWindowVisible(hwnd):
        return None
    title = window_title(hwnd)
    if not title.strip():
        return None
    pid = wt.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    origin, size = client_rect_screen(hwnd)
    if fg is None:
        fg = foreground_hwnd()
    return WindowInfo(
        hwnd=int(hwnd),
        title=title,
        class_name=class_name(hwnd),
        pid=int(pid.value),
        process=process_name(pid.value),
        bounds=frame_bounds(hwnd),
        client_origin=origin,
        client_size=size,
        dpi=window_dpi(hwnd),
        iconic=bool(user32.IsIconic(hwnd)),
        cloaked=is_cloaked(hwnd),
        foreground=int(hwnd) == int(fg),
    )


def enum_windows(limit: int = 500, include_minimized: bool = False) -> list[WindowInfo]:
    """枚举可见且有标题的顶层窗口。默认过滤最小化窗口（其矩形是 -32000）。"""
    out: list[WindowInfo] = []
    fg = foreground_hwnd()

    def cb(hwnd, _lp):
        if len(out) >= limit:
            return True
        info = window_info(hwnd, fg)
        if info is None:
            return True
        if info.iconic and not include_minimized:
            return True
        out.append(info)
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return out


def foreground_info() -> WindowInfo | None:
    return window_info(foreground_hwnd())


# --------------------------------------------------------------------------- 遮挡判断

GA_ROOT = 2
GW_HWNDNEXT = 2
GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000

# 这些系统窗口虽然"可见且覆盖全屏"，但并不真正遮挡内容
# （本机实测：TabTip 的 ShellHandwritingCanvas 是 3840×2160 的全屏窗口，
#  曾导致"文档被遮挡"的误判，标注因此完全不显示）
NON_BLOCKING_PROCESSES = frozenset({
    "tabtip.exe", "textinputhost.exe", "shellexperiencehost.exe", "searchhost.exe",
    "startmenuexperiencehost.exe", "widgets.exe", "widgetservice.exe",
})
NON_BLOCKING_CLASSES = frozenset({
    "ShellHandwritingCanvas", "Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
    "Windows.UI.Core.CoreWindow", "ApplicationFrameInputSinkWindow", "MultitaskingViewFrame",
})


def is_blocking_window(hwnd: int, info: "WindowInfo | None") -> bool:
    """这个窗口是否真的会挡住下面的内容。"""
    if info is None:
        return False
    if info.process.lower() in NON_BLOCKING_PROCESSES:
        return False
    if info.class_name in NON_BLOCKING_CLASSES:
        return False
    if info.cloaked:
        return False
    try:
        ex = user32.GetWindowLongW(wt.HWND(hwnd), GWL_EXSTYLE)
        if ex & WS_EX_TRANSPARENT:
            return False
    except Exception:
        pass
    return True


def root_window(hwnd: int) -> int:
    return int(user32.GetAncestor(wt.HWND(hwnd), GA_ROOT) or hwnd)


def window_from_point(x: int, y: int) -> int:
    return int(user32.WindowFromPoint(POINT(x, y)) or 0)


def is_visible_at(hwnd: int, x: int, y: int, ignore: set[int] | frozenset[int] = frozenset()) -> bool:
    """该点最上层的**非自己的**窗口是否就是目标窗口（或其子窗口）。

    注意：不能用 `WindowFromPoint` —— 我们自己的覆盖层是全屏置顶窗口，会被它自己挡住，
    导致"永远判定为被遮挡"。这里按 z 序从上往下找第一个覆盖该点、且不属于自己的窗口。
    `ignore` 传入我们自己的窗口句柄（覆盖层、悬浮图标）。
    """
    target_root = root_window(hwnd)
    top = first_covering_window(x, y, ignore)
    if not top:
        return False
    return root_window(top) == target_root


def first_covering_window(x: int, y: int, ignore: set[int] | frozenset[int] = frozenset()) -> int:
    """按 z 序（从最上层开始）找第一个**真正遮挡**该点的窗口。"""
    hwnd = int(user32.GetTopWindow(None) or 0)
    guard = 0
    while hwnd and guard < 800:
        guard += 1
        if hwnd not in ignore and user32.IsWindowVisible(wt.HWND(hwnd)) and not user32.IsIconic(wt.HWND(hwnd)):
            info = window_info(hwnd)
            if info is not None and is_blocking_window(hwnd, info):
                l, t, r, b = info.bounds
                if l <= x < r and t <= y < b:
                    return hwnd
        hwnd = int(user32.GetWindow(wt.HWND(hwnd), GW_HWNDNEXT) or 0)
    return 0


def is_partially_visible(hwnd: int, ignore: set[int] | frozenset[int] = frozenset()) -> bool:
    """目标窗口是否**至少有一部分**露在屏幕上（采样 5 个点）。

    比"只看中心点"宽容得多：窗口被别的窗口压住一半也仍然算可见，
    只有**完全被盖住**时才返回 False（此时画标注只会飘在无关窗口上）。
    """
    (x, y), (w, h) = client_rect_screen(hwnd)
    if w <= 0 or h <= 0:
        return False
    points = [
        (x + w // 2, y + h // 2),
        (x + w // 4, y + h // 4),
        (x + w * 3 // 4, y + h // 4),
        (x + w // 4, y + h * 3 // 4),
        (x + w * 3 // 4, y + h * 3 // 4),
    ]
    target_root = root_window(hwnd)
    for px, py in points:
        top = first_covering_window(px, py, ignore)
        if top and root_window(top) == target_root:
            return True
    return False


def client_center(hwnd: int) -> tuple[int, int]:
    (x, y), (w, h) = client_rect_screen(hwnd)
    return x + w // 2, y + h // 2


# --------------------------------------------------------------------------- 系统负载

class FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wt.DWORD), ("dwHighDateTime", wt.DWORD)]


def _ft_to_int(ft: FILETIME) -> int:
    return (ft.dwHighDateTime << 32) | ft.dwLowDateTime


def cpu_load(prev: tuple[int, int, int] | None = None) -> tuple[float, tuple[int, int, int]]:
    """返回 (整机 CPU 忙碌比例 0–1, 供下次调用用的状态)。

    用途：机器已经很忙时**不要**再去抢 CPU 做 OCR——那是把用户的机器拖卡的直接原因。
    用 `GetSystemTimes` 的增量算，便宜（微秒级）、不需要 psutil。
    """
    try:
        kernel32.GetSystemTimes.argtypes = [ctypes.POINTER(FILETIME)] * 3
        idle, kern, user = FILETIME(), FILETIME(), FILETIME()
        if not kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user)):
            return 0.0, prev or (0, 0, 0)
        cur = (_ft_to_int(idle), _ft_to_int(kern), _ft_to_int(user))
        if prev is None:
            return 0.0, cur
        d_idle = cur[0] - prev[0]
        d_total = (cur[1] - prev[1]) + (cur[2] - prev[2])
        if d_total <= 0:
            return 0.0, cur
        busy = 1.0 - (d_idle / d_total)
        return max(0.0, min(1.0, busy)), cur
    except Exception:
        return 0.0, prev or (0, 0, 0)


# --------------------------------------------------------------------------- 自己的负载

class CpuSampler:
    """把"整机忙"与"是我们自己忙"分开算——闸门必须按 **others** 判断。

    为什么必须分开：组件做 OCR 会把整机 CPU 推高。若闸门看的是**整机**占用，它会被自己触发：
    实测日志里刷满了 `[throttle] 整机 CPU 97% ≥ 95%，这一轮不扫`，而组件一停整机只有 48%。
    也就是说"越该扫的时候越不扫"，用户看到的正是"打开了合同却不识别"。

    做法：同一时间窗内，整机总时间来自 `GetSystemTimes` 的 (kernel+user) 增量，
    本进程时间来自 `GetProcessTimes` 的 (kernel+user) 增量，两者单位一致（100ns），相减即得别人。
    """

    def __init__(self):
        self._sys_prev: tuple[int, int, int] | None = None
        self._proc_prev: int | None = None
        self.total = 0.0          # 整机繁忙比例
        self.self_load = 0.0      # 本进程占用（相对整机容量）
        self.others = 0.0         # 扣掉自己之后别人的占用 —— 闸门看这个

    def _proc_time(self) -> int:
        try:
            kernel32.GetProcessTimes.argtypes = [
                wt.HANDLE, ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME),
                ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME),
            ]
            creation, exit_t, kern, user = FILETIME(), FILETIME(), FILETIME(), FILETIME()
            handle = ctypes.c_void_p(kernel32.GetCurrentProcess())
            if not kernel32.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exit_t),
                                            ctypes.byref(kern), ctypes.byref(user)):
                return 0
            return _ft_to_int(kern) + _ft_to_int(user)
        except Exception:
            return 0

    def sample(self) -> "CpuSampler":
        total, cur = cpu_load(self._sys_prev)
        proc_now = self._proc_time()
        if self._sys_prev is not None and cur is not None and self._proc_prev is not None:
            d_sys = (cur[1] - self._sys_prev[1]) + (cur[2] - self._sys_prev[2])
            d_self = proc_now - self._proc_prev
            if d_sys > 0:
                self.self_load = max(0.0, min(1.0, d_self / d_sys))
        self._sys_prev = cur
        self._proc_prev = proc_now
        self.total = total
        self.others = max(0.0, total - self.self_load)
        return self

    @property
    def busy(self) -> float:
        """闸门用的数：别人占了多少。"""
        return self.others


# --------------------------------------------------------------------------- 单实例保护

_single_instance_handles: list[int] = []


class PanelWakeup:
    """A second launch opens the existing panel without starting another OCR loop."""
    name = "Local\\ContractSentinelOpenPanel"

    @staticmethod
    def _bind():
        kernel32.CreateEventW.restype = wt.HANDLE
        kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR]
        kernel32.OpenEventW.restype = wt.HANDLE
        kernel32.OpenEventW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
        kernel32.SetEvent.argtypes = [wt.HANDLE]
        kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
        kernel32.CloseHandle.argtypes = [wt.HANDLE]

    def __init__(self):
        self._bind()
        self.handle = kernel32.CreateEventW(None, False, False, self.name)

    def consume(self):
        return bool(self.handle and kernel32.WaitForSingleObject(self.handle, 0) == 0)

    @classmethod
    def request(cls):
        cls._bind()
        handle = kernel32.OpenEventW(0x0002, False, cls.name)
        if handle:
            try:
                return bool(kernel32.SetEvent(handle))
            finally:
                kernel32.CloseHandle(handle)
        return False

    def close(self):
        if self.handle:
            kernel32.CloseHandle(self.handle)
            self.handle = None


def acquire_single_instance(name: str = "ContractSentinelOverlay") -> bool:
    """占用一个命名互斥体；返回 False 表示**已经有一个实例在跑**。

    为什么需要：同时跑两个组件时，会各画一套标注、各自跟随，
    屏幕上看起来就是"标注自己在乱跳"。这里在启动阶段直接拦住第二个实例。
    """
    try:
        bind()
        ctypes.set_last_error(0)
        handle = kernel32.CreateMutexW(None, False, name)
        if not handle:
            return True                      # 拿不到互斥体时不阻塞启动
        _single_instance_handles.append(handle)
        return ctypes.get_last_error() != 183   # ERROR_ALREADY_EXISTS
    except Exception:
        return True
