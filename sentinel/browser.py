"""从浏览器窗口里读地址栏 URL（UIA）。

为什么需要：用户要求"组件就着系统来——与合同管理里打开的内容匹配上"。
在 ContractMind 自己的页面上，最可靠的"这是哪一份合同"就是地址栏里的
`.../contracts/8`。地址栏文字虽然也在截图里，但要看 ROI 是否恰好覆盖到它；
UIA 直接问窗口，稳得多（实测 Edge 上 `地址和搜索栏` 的 Value 就是完整 URL）。

实现约束：
  * `uiautomation` 是可选依赖，没装/读不到一律返回 None，**绝不影响框选主功能**；
  * 结果按 hwnd 缓存（TTL 默认 2 秒），避免每轮都去遍历 UIA 树（那会很慢）；
  * 只找 Edit/ComboBox 里像 URL 的值，不碰页面内容。
"""

from __future__ import annotations

import re
import time

URL_RE = re.compile(r"(?:https?://|127\.0\.0\.1|localhost)[^\s\"'<>]*", re.IGNORECASE)
ADDRESS_HINTS = ("地址和搜索栏", "地址栏", "Address and search bar", "Address")
_cache: dict[int, tuple[float, str | None]] = {}


def _walk(node, max_depth: int = 12, max_nodes: int = 400):
    """广度优先遍历 UIA 树（带节点数上限，避免超大页面拖慢）。"""
    queue = [(node, 0)]
    seen = 0
    while queue:
        cur, depth = queue.pop(0)
        seen += 1
        if seen > max_nodes:
            return
        try:
            child = cur.GetFirstChildControl()
        except Exception:
            child = None
        while child is not None:
            try:
                yield child, depth + 1
                if depth + 1 < max_depth:
                    queue.append((child, depth + 1))
                child = child.GetNextSiblingControl()
            except Exception:
                break


def _value_of(ctrl) -> str:
    for getter in ("GetValuePattern", "GetLegacyIAccessiblePattern"):
        try:
            val = getattr(ctrl, getter)().Value or ""
            if val:
                return str(val)
        except Exception:
            continue
    return ""


def _find_window(auto, hwnd: int | None, title_key: str):
    if hwnd:
        try:
            ctrl = auto.ControlFromHandle(hwnd)
            if ctrl is not None:
                return ctrl
        except Exception:
            pass
    try:
        root = auto.GetRootControl()
        for c in root.GetChildren():
            try:
                if title_key and title_key in (c.Name or ""):
                    return c
            except Exception:
                continue
    except Exception:
        pass
    return None


def browser_url(hwnd: int | None = None, title_key: str = "", ttl_s: float = 2.0) -> str | None:
    """读地址栏 URL；读不到返回 None。hwnd 给了就按 hwnd 缓存。"""
    now = time.time()
    if hwnd and hwnd in _cache and now - _cache[hwnd][0] <= ttl_s:
        return _cache[hwnd][1]

    url: str | None = None
    try:
        import uiautomation as auto

        win = _find_window(auto, hwnd, title_key)
        if win is not None:
            # 先按"地址栏"名字找（最快），找不到再退化为"任何像 URL 的 Edit"
            fallback = None
            for ctrl, _depth in _walk(win):
                try:
                    ctype = ctrl.ControlTypeName
                    if ctype not in ("EditControl", "ComboBoxControl"):
                        continue
                    name = ctrl.Name or ""
                    val = _value_of(ctrl)
                    if not val:
                        continue
                    if any(h in name for h in ADDRESS_HINTS) and URL_RE.search(val):
                        url = URL_RE.search(val).group(0)
                        break
                    if fallback is None and URL_RE.search(val):
                        fallback = URL_RE.search(val).group(0)
                except Exception:
                    continue
            if url is None:
                url = fallback
    except Exception:
        url = None

    if hwnd:
        _cache[hwnd] = (now, url)
    return url


def forget(hwnd: int | None = None) -> None:
    if hwnd is None:
        _cache.clear()
    else:
        _cache.pop(hwnd, None)
