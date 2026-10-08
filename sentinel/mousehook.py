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
WM_MOUSEHWHEEL = 0x020E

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
        on_scroll: Callable[[int, int], None] | None = None,
    ):
        self.on_right_down = on_right_down
        self.on_left_down = on_left_down
        self.on_scroll = on_scroll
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
        try:
            if n_code >= 0:
                info = ctypes.cast(l_param, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                x, y = int(info.pt.x), int(info.pt.y)
                self.events += 1
                if w_param in (WM_MOUSEWHEEL, WM_MOUSEHWHEEL) and self.on_scroll is not None:
                    self.on_scroll(x, y)  # Observe only; never consume document scrolling.
                elif w_param == WM_RBUTTONDOWN and self.on_right_down is not None:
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
