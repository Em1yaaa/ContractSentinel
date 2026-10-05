"""网络小工具：本地地址不走代理。

本机实测踩到的坑：Windows 系统代理开着（`127.0.0.1:7892`），httpx 默认
`trust_env=True` 会读取它，于是**连 127.0.0.1 的服务也被送进代理** ——
桩服务、ContractMind 后端、本地 VLM 全部超时。

因此所有"经 HTTP 访问"的代码统一走 `client_for()`：目标主机是本机地址时
强制 `trust_env=False`，其余情况保留环境代理（访问云端模型仍然需要代理）。
"""

from __future__ import annotations

from urllib.parse import urlparse

import httpx

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0", "[::1]"}


def is_local_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    if not host:
        return False
    return host in LOCAL_HOSTS or host.startswith("127.")


def client_for(url: str, timeout: float = 15.0, trust_env: bool | None = None, **kwargs) -> httpx.Client:
    """按目标地址决定是否使用环境代理。"""
    local = is_local_url(url)
    use_env = (not local) if trust_env is None else trust_env
    return httpx.Client(timeout=timeout, trust_env=use_env, **kwargs)
