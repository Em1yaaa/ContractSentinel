"""全局低级鼠标钩子（WH_MOUSE_LL）。

为什么需要它：覆盖层平时**完全鼠标穿透**（这样不会挡住你在 WPS 里的点击、选词、拖拽）。
但"右键点框 → 弹出提示卡"这个操作必须能收到鼠标事件，所以用一个全局低级钩子**只观察**：

  * 右键按在某个框上   → 回调返回 True（**吞掉**这次右键，WPS 不会弹它自己的右键菜单）；
  * 右键按在别处       → 返回 False，一切照旧；
  * 左键按下           → 只通知，从不吞掉（左键要照常落到 WPS 上）。

约束：低级钩子的回调必须**极快**返回（系统默认 300ms 超时，超时会被静默摘掉），
所以回调里只做"命中判定 + 开关卡片"这种微秒级操作，绝不采集、绝不 OCR。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import threading
import time
from typing import Callable

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WH_MOUSE_LL = 14
WM_LBUTTONDOWN = 0x0201
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MOUSEWHEEL = 0x020A

# 2026-11-20 01:37：只关心这几类消息；其余（移动/抬起/滚轮）在回调里零成本放行。
_WANTED_MSGS = frozenset({WM_RBUTTONDOWN, WM_RBUTTONUP, WM_LBUTTONDOWN})

LRESULT = ctypes.c_ssize_t


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wt.POINT),
        ("mouseData", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.POINTER(wt.ULONG)),
    ]


HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wt.WPARAM, wt.LPARAM)

_bind_done = False


def _bind() -> None:
    global _bind_done
    if _bind_done:
        return
    user32.SetWindowsHookExW.restype = wt.HHOOK
    user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD]
    user32.UnhookWindowsHookEx.argtypes = [wt.HHOOK]
    user32.CallNextHookEx.restype = LRESULT
    user32.CallNextHookEx.argtypes = [wt.HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM]
    kernel32.GetModuleHandleW.restype = wt.HMODULE
    kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
    _bind_done = True


class MouseHook:
    """安装一个低级鼠标钩子，把"右键/左键按下"转成回调。"""

    def __init__(
        self,
        on_right_down: Callable[[int, int], bool] | None = None,
        on_left_down: Callable[[int, int], bool] | None = None,
        on_wheel: Callable[[int, int, int], None] | None = None,
    ):
        self.on_right_down = on_right_down
        self.on_left_down = on_left_down
        # 2026-11-19：滚轮观察（只通知、绝不吞）——给"跟着滚轮同步翻滚"用，
        # 回调里只做点命中+累加，微秒级返回，不违反低级钩子的时效约束。
        self.on_wheel = on_wheel
        self._hook: int = 0
        self._proc = None                 # 必须持有引用，否则回调会被 GC 掉
        self._watchdog = None
        self._stop = threading.Event()
        self.reinstalls = 0               # 体检重装次数（>0 说明钩子确实被系统摘掉过）
        self.events = 0                   # 收到的事件数（用于自检）
        self.swallowed = 0
        self._swallow_right_up = False    # 刚吞了右键按下 → 把随之而来的抬起也吞掉（浏览器菜单在抬起时弹）
        self.last_error = 0

    # ------------------------------------------------------------------ 回调
    def _callback(self, n_code: int, w_param: int, l_param: int) -> int:
        # 2026-11-20 01:37：**快路径**——低级钩子回调会阻塞全系统输入分发，
        # 每多 1µs 鼠标手感就差一分。先按消息号过滤，无关事件直接放行（不解析结构体）。
        if n_code < 0 or w_param not in _WANTED_MSGS:
            return int(user32.CallNextHookEx(None, n_code, w_param, l_param))
        try:
            if n_code >= 0:
                info = ctypes.cast(l_param, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                x, y = int(info.pt.x), int(info.pt.y)
                self.events += 1
                if w_param == WM_RBUTTONDOWN and self.on_right_down is not None:
                    if self.on_right_down(x, y):
                        self.swallowed += 1
                        # 光吞 DOWN 不够：**浏览器/Electron 是在 UP 上弹右键菜单的**
                        # （Windows 由 RBUTTONUP 派生 WM_CONTEXTMENU），所以记个标记，
                        # 把紧随其后的 UP 一起吞掉——否则 Edge 上点框会同时弹出网页菜单。
                        self._swallow_right_up = True
                        return 1                  # 吞掉：不要弹右键菜单
                    self._swallow_right_up = False
                elif w_param == WM_RBUTTONUP:
                    if self._swallow_right_up:
                        self._swallow_right_up = False
                        self.swallowed += 1
                        return 1
                elif w_param == WM_LBUTTONDOWN and self.on_left_down is not None:
                    self._swallow_right_up = False
                    if self.on_left_down(x, y):
                        self.swallowed += 1
                        return 1
                # 2026-11-20 01:37：滚轮观察已移除（零收益、却让每个滚轮事件进 Python 回调）。
        except Exception:
            pass                                  # 钩子里绝不抛异常
        return int(user32.CallNextHookEx(None, n_code, w_param, l_param))

    # ------------------------------------------------------------------ 生命周期
    def install(self) -> bool:
        _bind()
        if self._hook:
            return True
        self._proc = HOOKPROC(self._callback)
        hmod = kernel32.GetModuleHandleW(None)
        self._hook = int(user32.SetWindowsHookExW(WH_MOUSE_LL, self._proc, hmod, 0) or 0)
        self.last_error = ctypes.get_last_error()
        if self._hook:
            # 注意：低级钩子必须在**有消息循环的线程**上安装，否则"装上了也收不到事件"。
            # 因此这里**不能**从自己的体检线程重装（踩过：加了体检线程后右键全哑）。
            # 需要自动重装时，应由 GUI 线程的定时器调用 reinstall_on_gui_thread()。
            self._reinstall_needed = False
        return bool(self._hook)

    def reinstall_on_gui_thread(self) -> bool:
        """在**调用方线程**（必须是 GUI/有消息循环的那个）重装钩子。"""
        self.uninstall()
        _bind()
        self._proc = HOOKPROC(self._callback)
        hmod = kernel32.GetModuleHandleW(None)
        self._hook = int(user32.SetWindowsHookExW(WH_MOUSE_LL, self._proc, hmod, 0) or 0)
        self.last_error = ctypes.get_last_error()
        self.reinstalls += 1
        return bool(self._hook)

    # ---------------------------------------------------------------- 钩子体检
    def _start_watchdog(self, interval: float = 15.0) -> None:
        """后台体检线程：低级钩子被系统**静默摘掉**时自动重装。

        什么时候会被摘掉：回调超过默认 300ms 超时、系统繁忙、或会话切换。
        症状就是"右键突然再也不响应了"（实测高负载机器上会这样）。
        重装只是两个 API 调用，代价可以忽略；没被摘掉时不做任何事。
        """
        if getattr(self, "_watchdog", None) is not None:
            return

        def loop() -> None:
            seen = self.events
            while not self._stop.is_set():
                time.sleep(interval)
                if self._stop.is_set():
                    return
                try:
                    if not self.installed or self.events == seen:
                        self._reinstall_needed = True     # 只置位，重装交给 GUI 线程
                    seen = self.events
                except Exception:
                    pass

        self._stop = threading.Event()
        self._watchdog = threading.Thread(target=loop, name="mousehook-watchdog", daemon=True)
        self._watchdog.start()

    def _reinstall(self, why: str) -> None:
        self.uninstall()
        _bind()
        self._proc = HOOKPROC(self._callback)
        hmod = kernel32.GetModuleHandleW(None)
        self._hook = int(user32.SetWindowsHookExW(WH_MOUSE_LL, self._proc, hmod, 0) or 0)
        self.last_error = ctypes.get_last_error()
        self.reinstalls += 1
        print(f"[hook] 鼠标钩子已重装（{why}，第 {self.reinstalls} 次）", flush=True)

    def uninstall(self) -> None:
        if self._hook:
            try:
                user32.UnhookWindowsHookEx(wt.HHOOK(self._hook))
            except Exception:
                pass
            self._hook = 0
        self._proc = None

    @property
    def installed(self) -> bool:
        return bool(self._hook)

    def __enter__(self) -> "MouseHook":
        self.install()
        return self

    def __exit__(self, *exc) -> None:
        self.uninstall()


class MousePoll:
    """2026-11-20 方案 B：不装全局钩子，改用 GetAsyncKeyState 轮询（~16ms）。

    为什么：低级钩子（WH_MOUSE_LL）回调阻塞全系统输入分发，鼠标发滞。
    轮询不进系统输入链，鼠标手感正常。

    代价（方案 B 固有限制）：
      * **不能吞掉** WPS 自己的右键菜单 → 右键弹卡片时 WPS 菜单也会同时出现；
      * 左键点击无法被拦截 → 卡片上按钮的点击会穿透到 WPS（卡片只可看、不可点）。
    需要"能吞掉"请改用方案 C（覆盖层按框区域接收点击）。

    用法与 MouseHook 一致：on_right_down(x, y) / on_left_down(x, y)，
    返回值被忽略（轮询无法吞事件）。
    """

    VK_LBUTTON = 0x01
    VK_RBUTTON = 0x02

    def __init__(
        self,
        on_right_down: Callable[[int, int], bool] | None = None,
        on_left_down: Callable[[int, int], bool] | None = None,
        interval: float = 0.016,
    ):
        self.on_right_down = on_right_down
        self.on_left_down = on_left_down
        self.interval = interval
        self.events = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return True
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="mouse-poll", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()

    def _cursor(self):
        try:
            pt = wt.POINT()
            if not user32.GetCursorPos(ctypes.byref(pt)):
                return None
            return int(pt.x), int(pt.y)
        except Exception:
            return None

    def _is_down(self, vk: int) -> bool:
        try:
            return bool(user32.GetAsyncKeyState(vk) & 0x8000)
        except Exception:
            return False

    def _loop(self) -> None:
        prev_r = self._is_down(self.VK_RBUTTON)
        prev_l = self._is_down(self.VK_LBUTTON)
        while not self._stop.is_set():
            try:
                r = self._is_down(self.VK_RBUTTON)
                l = self._is_down(self.VK_LBUTTON)
                if r and not prev_r:
                    c = self._cursor()
                    if c is not None:
                        self.events += 1
                        try:
                            if self.on_right_down is not None:
                                self.on_right_down(c[0], c[1])
                        except Exception:
                            pass
                if l and not prev_l:
                    c = self._cursor()
                    if c is not None:
                        try:
                            if self.on_left_down is not None:
                                self.on_left_down(c[0], c[1])
                        except Exception:
                            pass
                prev_r, prev_l = r, l
            except Exception:
                pass
            time.sleep(self.interval)
