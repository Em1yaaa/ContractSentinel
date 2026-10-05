"""ContractMind 会话令牌的本地保管（Windows DPAPI，**只存密文、不存密码**）。

为什么需要它：原来的设计是"token 只存内存"，于是组件**每次重启都掉登录**。
而「打开合同即自动归档」必须是无人值守的——重启后不登录，这个开关就是形同虚设
（用户看到的现象就是"检测到新合同却没有自动归档"）。

安全口径（没有放松原来那条纪律）：
  * **不存账号密码**，只存对方签发的 access_token；
  * 用 Windows DPAPI（`CryptProtectData`）加密，密钥由系统按**当前用户**派生——
    换个用户账户或换台机器都解不开，磁盘上也不是明文；
  * 文件落在**本组件自己的** storage/ 目录，不写 ContractMind；
  * 提供 `clear()`，退出登录/手动清空即可删除。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from . import config

try:
    import win32crypt
except Exception:                                    # 非 Windows / 缺依赖时优雅降级
    win32crypt = None

TOKEN_PATH = config.STORAGE_DIR / "contractmind_session.bin"
_ENTROPY = b"ContractSentinel/ContractMind/session"


def available() -> bool:
    return win32crypt is not None


def save_token(base_url: str, token: str, username: str = "") -> bool:
    """把 token 用 DPAPI 加密后落盘。绝不写密码。"""
    if not available() or not token:
        return False
    payload = json.dumps({"base_url": base_url, "token": token, "username": username,
                          "saved_at": time.time()}, ensure_ascii=False).encode("utf-8")
    try:
        blob = win32crypt.CryptProtectData(payload, "ContractSentinel session", _ENTROPY, None, None, 0)
        TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        TOKEN_PATH.write_bytes(blob)
        return True
    except Exception:
        return False


def load_token(base_url: str = "") -> tuple[str, str]:
    """读回 (token, username)。解不开 / 换了 base_url → 返回空，调用方就当没登录。"""
    if not available() or not TOKEN_PATH.exists():
        return "", ""
    try:
        blob = TOKEN_PATH.read_bytes()
        _desc, data = win32crypt.CryptUnprotectData(blob, _ENTROPY, None, None, 0)
        info = json.loads(data.decode("utf-8"))
    except Exception:
        return "", ""
    if base_url and info.get("base_url") and info["base_url"] != base_url:
        return "", ""                                 # 换了后端就别拿旧 token 去试
    return str(info.get("token") or ""), str(info.get("username") or "")


def saved_info() -> dict:
    """只看"存了什么、什么时候存的"，不解密（用于面板显示）。"""
    if not TOKEN_PATH.exists():
        return {}
    try:
        return {"size": TOKEN_PATH.stat().st_size, "mtime": TOKEN_PATH.stat().st_mtime}
    except Exception:
        return {}


def clear() -> bool:
    try:
        TOKEN_PATH.unlink(missing_ok=True)
        return True
    except Exception:
        return False
