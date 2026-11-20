"""Agent 共享大脑：动态解析 ContractMind 当前在用的模型（绝不写死）。

对应 docs/18 §2。解析优先级（TTL 缓存 5 分钟）：
  1. CM 运行中：GET /api/v1/llm/status（provider/model/capabilities）
     + 读 CM 的 .env 取对应 provider 的 base_url / api_key
  2. CM 未运行：直接读 CM 的 .env（paths.contractmind_root() 自动发现）
  3. 兜底：组件自身设置 vlm_base_url / vlm_model

CM 换模型（qwen3.8-flash → 27B → 9B → DeepSeek v4.1 …）时 agent 自动跟随，
组件零改动。密钥只读进内存，不落明文设置文件（沿用 credential_store 纪律）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from .. import config
from ..net import client_for
from ..vision.vlm import VlmClient, VlmConfig, _extract_content

_TTL_S = 300.0


@dataclass(slots=True)
class BrainInfo:
    provider: str = ""        # qwen / local / mock / custom
    model: str = ""
    base_url: str = ""
    api_key: str = ""
    supports_vision: bool = False
    source: str = ""          # cm-live / cm-env / own-settings
    detail: str = ""

    @property
    def ready(self) -> bool:
        return bool(self.model and self.base_url)

    def label(self) -> str:
        if not self.model:
            return "大脑离线（规则模式）"
        if self.source == "own-settings":
            return f"大脑：{self.model}（自配 API）"
        return f"共享大脑：{self.model}（与 ContractMind 同一模型）"


def _parse_env_file(path) -> dict[str, str]:
    """解析 .env（KEY=VALUE；忽略注释/空行；剥引号）。"""
    out: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _cm_env() -> tuple[dict[str, str], str]:
    """返回 (CM 的 .env 键值, 来源描述)。找不到 CM 目录 → ({}, '')。"""
    try:
        from .. import paths

        root = paths.contractmind_root()
    except Exception:
        return {}, ""
    if not root:
        return {}, ""
    env_path = root / ".env"
    if not env_path.is_file():
        return {}, str(root)
    return _parse_env_file(env_path), str(root)


def _from_cm_env(env: dict[str, str]) -> BrainInfo | None:
    """从 CM 的 .env 读当前在用的模型（CM 运行与否都适用）。"""
    provider = env.get("LLM_PROVIDER", "")
    if provider == "qwen":
        return BrainInfo(
            provider="qwen",
            model=env.get("QWEN_MODEL", ""),
            base_url=env.get("QWEN_BASE_URL", ""),
            api_key=env.get("QWEN_API_KEY", ""),
            supports_vision=bool(env.get("QWEN_VISION_MODEL")),
            source="cm-env",
        )
    if provider == "local":
        return BrainInfo(
            provider="local",
            model=env.get("LOCAL_LLM_MODEL", ""),
            base_url=env.get("LOCAL_LLM_BASE_URL", ""),
            api_key=env.get("LOCAL_LLM_API_KEY", ""),
            supports_vision=bool(env.get("LOCAL_VISION_MODEL")),
            source="cm-env",
        )
    return None


class SharedBrain:
    """Agent 的大脑 = CM 在用的模型（动态解析 + TTL 缓存）。"""

    def __init__(self, sync=None):
        self._sync = sync
        self._cache: BrainInfo | None = None
        self._cache_ts = 0.0

    def resolve(self, force: bool = False) -> BrainInfo:
        now = time.time()
        if not force and self._cache is not None and now - self._cache_ts < _TTL_S:
            return self._cache
        info = self._resolve_live() or self._resolve_env() or self._resolve_own()
        self._cache, self._cache_ts = info, now
        return info

    # ------------------------------------------------------------------ 1. CM 运行中
    def _resolve_live(self) -> BrainInfo | None:
        env, _root = _cm_env()
        if not env:
            return None
        reachable = False
        if self._sync is not None:
            try:
                st = self._sync.status(refresh=True)
                reachable = bool(getattr(st, "reachable", False))
            except Exception:
                reachable = False
        if not reachable:
            return None
        try:
            body = self._sync.client.get("llm/status")
        except Exception:
            return None
        if not isinstance(body, dict) or body.get("status") not in ("CONNECTED", "NOT_CONFIGURED"):
            return None
        model = str(body.get("model") or "")
        provider = str(body.get("provider") or "")
        caps = body.get("capabilities")
        vision = bool(caps.get("supports_vision")) if isinstance(caps, dict) else False
        if not model:
            return None
        base_url = api_key = ""
        if provider == "qwen":
            base_url, api_key = env.get("QWEN_BASE_URL", ""), env.get("QWEN_API_KEY", "")
        elif provider == "local":
            base_url, api_key = env.get("LOCAL_LLM_BASE_URL", ""), env.get("LOCAL_LLM_API_KEY", "")
        if not base_url:
            return None
        return BrainInfo(
            provider=provider, model=model, base_url=base_url, api_key=api_key,
            supports_vision=vision, source="cm-live", detail=str(body.get("detail") or ""),
        )

    # ------------------------------------------------------------------ 2. CM 未运行
    def _resolve_env(self) -> BrainInfo | None:
        env, _root = _cm_env()
        if not env:
            return None
        return _from_cm_env(env)

    # ------------------------------------------------------------------ 3. 兜底
    def _resolve_own(self) -> BrainInfo | None:
        s = config.Settings.load().analysis
        if s.vlm_enabled and s.vlm_base_url and s.vlm_model:
            return BrainInfo(
                provider="custom", model=s.vlm_model, base_url=s.vlm_base_url,
                source="own-settings",
            )
        return None

    # ------------------------------------------------------------------ 文本对话
    def chat_text(
        self,
        system: str,
        user: str,
        force: bool = False,
        max_tokens: int = 1024,
        temperature: float = 0.1,
        timeout_s: float = 60.0,
    ) -> tuple[bool, str, str]:
        """纯文本 chat（二次意见 / 技能路由用；不发图，省 token、兼容纯文本模型）。

        返回 (ok, 文本, 错误)。大脑未解析出模型时 ok=False。
        """
        info = self.resolve(force=force)
        if not info.ready:
            return False, "", "大脑未解析出可用模型"
        url = info.base_url.rstrip("/") + "/chat/completions"
        payload = {
            "model": info.model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        headers = {"Content-Type": "application/json"}
        if info.api_key:
            headers["Authorization"] = f"Bearer {info.api_key}"
        try:
            with client_for(url, timeout=timeout_s) as client:
                resp = client.post(url, json=payload, headers=headers)
            if resp.status_code >= 400:
                return False, "", f"HTTP {resp.status_code}: {resp.text[:200]}"
            return True, _extract_content(resp.json()), ""
        except Exception as exc:
            return False, "", f"{type(exc).__name__}: {exc}"

    # ------------------------------------------------------------------ 客户端
    def client(self, force: bool = False) -> VlmClient:
        """OpenAI 兼容客户端（复用 VlmClient）；大脑未解析出模型时 ready=False。"""
        info = self.resolve(force=force)
        return VlmClient(VlmConfig(
            enabled=info.ready,
            base_url=info.base_url,
            api_key=info.api_key,
            model=info.model,
            provider_label=info.source,
        ))

    def label(self) -> str:
        return self.resolve().label()
