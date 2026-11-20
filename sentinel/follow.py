"""零延迟跟随：subclass 目标窗口的 wndproc，窗口一移动就同步移动 overlay 窗口。

原理（2026-11-15 Option B）：
  * 用户拖动窗口时，Windows 对拖动的每一帧都会向该窗口的 wndproc 派发
    WM_WINDOWPOSCHANGING（带新位置/尺寸的 WINDOWPOS 结构）。
  * 我们钩住 WPS 的 wndproc：收到 WM_WINDOWPOSCHANGING 时，在**同一次消息派发**里
    立即 MoveWindow 把 overlay 挪到 WPS 的新客户区原点——overlay 与 WPS 的位移
    发生在同一个消息循环内，零轮询、零延迟（对比旧 16ms 轮询的 30-50ms 滞后）。
  * 滚动/缩放（窗口不动、内容动）由引擎的内容重锚处理，与本模块无关。
  * mover 回调跑在目标窗口（WPS）的线程上，只允许纯 Win32 调用（勿碰 Qt）。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import threading

user32 = ctypes.WinDLL("user32", use_last_error=True)

WM_WINDOWPOSCHANGING = 0x0046
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
GWLP_WNDPROC = -4
GCLP_WNDPROC = -14  # 2026-11-15：WPS 的窗口级 wndproc 槽是 0（用类级 proc），且 Qt 会周期性
                  # 把窗口槽重置回 0 → hook 必须装在类级（SetClassLongPtrW），按 hwnd 过滤。


class WINDOWPOS(ctypes.Structure):
    _fields_ = [
        ("hwnd", wt.HWND),
        ("hwndInsertAfter", wt.HWND),
        ("x", wt.LONG),
        ("y", wt.LONG),
        ("cx", wt.LONG),
        ("cy", wt.LONG),
        ("flags", wt.UINT),
    ]


# 64 位：LRESULT = LONG_PTR（c_ssize_t）；WPARAM=UINT，LPARAM=LONG_PTR
WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.WPARAM, wt.LPARAM)

_lock = threading.Lock()
# target_hwnd -> (WndProc 实例, mover)。实例必须保活（ctypes 回调被 GC 会崩）。
_state: dict[int, tuple[object, object]] = {}


def _proc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
    key = int(hwnd)
    with _lock:
        st = _state.get(key)
    if st is not None and msg == WM_WINDOWPOSCHANGING:
        old_proc, mover = st
        try:
            wp = ctypes.cast(lparam, ctypes.POINTER(WINDOWPOS)).contents
            if not (wp.flags & SWP_NOMOVE):
                mover(wp.x, wp.y, wp.cx, wp.cy, bool(wp.flags & SWP_NOSIZE))
        except Exception:
            pass  # 跟随失败不影响目标窗口本身
    return old_proc(hwnd, msg, wparam, lparam)


def install(target_hwnd: int, mover) -> bool:
    """在 target_hwnd 所属窗口类的 wndproc 上安装跟随钩子（类级，稳定不被 Qt 重置）。

    幂等：同一 hwnd 重复安装是 no-op。mover(x, y, cx, cy, no_size) 在目标窗口
    线程上被调用（x,y 是窗口原点，物理像素）。返回 True 表示处于已安装状态。
    """
    target_hwnd = int(target_hwnd)
    with _lock:
        if target_hwnd in _state:
            return True
        proc = WNDPROC(_proc)
        old = user32.SetClassLongPtrW(target_hwnd, GCLP_WNDPROC, proc)
        if not old:
            return False
        _state[target_hwnd] = (proc, mover)
    return True


def uninstall(target_hwnd: int) -> None:
    """移除跟随钩子，恢复原类级 wndproc。"""
    target_hwnd = int(target_hwnd)
    with _lock:
        st = _state.pop(target_hwnd, None)
    if st is not None:
        proc, _ = st
        user32.SetClassLongPtrW(target_hwnd, GCLP_WNDPROC, proc)


def is_installed(target_hwnd: int) -> bool:
    target_hwnd = int(target_hwnd)
    with _lock:
        return target_hwnd in _state
