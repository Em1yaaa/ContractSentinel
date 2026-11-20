"""Skill 系统（docs/18 §6）：SKILL.md 标准格式，兼容 DSH / Claude Code / Anthropic skills。

- 一个目录 = 一个 skill：SKILL.md（YAML frontmatter + 正文）+ 可选 references/
- 添加（设置里）：本地路径（目录复制）或 GitHub URL（raw 下载，只取文件不执行代码）
- 注入：大脑提示词 = 基础 system prompt + 触发 skill 正文 + CM 规则快照 + 文档上下文
  （prompt_section() 产出注入段；触发 = 启用 + frontmatter triggers 关键词匹配，
   无 triggers 字段的启用 skill 恒注入）
"""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

import httpx

from .. import paths
from ..net import client_for

_GITHUB_API = "https://api.github.com"
_GITHUB_RAW = "https://raw.githubusercontent.com"


def _get(url: str, timeout: float = 20.0, **params) -> httpx.Response:
    """GET：先按环境代理（client_for 默认）；代理挂了/超时 → 直连重试一次。"""
    try:
        with client_for(url, timeout=timeout) as c:
            return c.get(url, params=params or None)
    except (httpx.TimeoutException, httpx.ConnectError):
        with client_for(url, timeout=timeout, trust_env=False) as c:
            return c.get(url, params=params or None)


@dataclass(slots=True)
class Skill:
    name: str
    display_name: str = ""
    description: str = ""
    category: str = ""
    version: str = ""
    author: str = ""
    triggers: list[str] = None        # frontmatter 可选：关键词/类别触发词
    body: str = ""
    path: str = ""
    source: str = ""                  # local | github:<url>
    enabled: bool = True


def parse_skill_md(text: str, source: str = "local") -> Skill | None:
    """解析 SKILL.md（YAML frontmatter 子集 + 正文）。无 frontmatter → None。"""
    t = (text or "").lstrip("\ufeff")
    if not t.startswith("---"):
        return None
    end = t.find("\n---", 3)
    if end < 0:
        return None
    head = t[3:end].strip()
    body = t[end + 4:].strip()
    meta: dict[str, object] = {}
    for line in head.splitlines():
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k == "triggers":
            meta[k] = [x.strip().strip('"').strip("'") for x in v.split(",") if x.strip()]
        else:
            meta[k] = v
    name = str(meta.get("name") or "")
    if not name:
        return None
    return Skill(
        name=name,
        display_name=str(meta.get("display_name") or name),
        description=str(meta.get("description") or ""),
        category=str(meta.get("category") or ""),
        version=str(meta.get("version") or ""),
        author=str(meta.get("author") or ""),
        triggers=list(meta.get("triggers") or []),
        body=body,
        source=source,
    )


class SkillManager:
    """skills/ 目录的管理：列表 / 添加（本地、GitHub）/ 启停 / 删除 / 注入段。"""

    def __init__(self, root: Path | None = None, api_base: str = _GITHUB_API, raw_base: str = _GITHUB_RAW):
        self.root = Path(root) if root else (paths.PROJECT_ROOT / "skills")
        self.api_base = api_base
        self.raw_base = raw_base
        self._state_path = self.root / ".state.json"

    # ------------------------------------------------------------------ 状态
    def _load_state(self) -> dict:
        try:
            return json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_state(self, state: dict) -> None:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            self._state_path.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass

    # ------------------------------------------------------------------ 列表
    def list(self) -> list[Skill]:
        out: list[Skill] = []
        if not self.root.is_dir():
            return out
        state = self._load_state()
        for d in sorted(self.root.iterdir()):
            md = d / "SKILL.md"
            if not d.is_dir() or not md.is_file():
                continue
            try:
                sk = parse_skill_md(md.read_text(encoding="utf-8"))
            except OSError:
                continue
            if sk is None:
                continue
            sk.path = str(d)
            meta = state.get(sk.name, {})
            sk.source = str(meta.get("source") or "local")
            sk.enabled = bool(meta.get("enabled", True))
            out.append(sk)
        return out

    def get(self, name: str) -> Skill | None:
        for sk in self.list():
            if sk.name == name:
                return sk
        return None

    # ------------------------------------------------------------------ 添加
    def add_local(self, path: Path | str) -> Skill:
        """本地目录（含 SKILL.md）复制进 skills/。"""
        src = Path(path)
        md = src / "SKILL.md"
        if not md.is_file():
            raise ValueError(f"不是 skill 目录（缺 SKILL.md）：{src}")
        sk = parse_skill_md(md.read_text(encoding="utf-8"))
        if sk is None:
            raise ValueError("SKILL.md 无有效 frontmatter（name 必填）")
        dst = self.root / sk.name
        if dst.exists():
            shutil.rmtree(dst)
        self.root.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, dst)
        state = self._load_state()
        state[sk.name] = {"source": "local", "enabled": True}
        self._save_state(state)
        sk.path = str(dst)
        sk.source = "local"
        return sk

    def add_github(self, url: str) -> Skill:
        """GitHub URL（https://github.com/user/repo[/tree/branch/sub/path]）→ 下载 SKILL.md + 子文件。

        只下载文件（SKILL.md 与 references/ 等），不执行任何代码。
        """
        m = re.match(r"https?://[^/]+/([^/]+)/([^/#?]+?)(?:/(?:tree|blob)/[^/]+/?(.*))?$", url)
        if not m:
            raise ValueError(f"不是仓库 URL（需要 user/repo 形式）：{url}")
        user, repo = m.group(1), m.group(2)
        sub = (m.group(3) or "").strip("/")
        r = _get(f"{self.api_base}/repos/{user}/{repo}", timeout=15)
        if r.status_code != 200:
            raise ValueError(f"GitHub 仓库不可达（HTTP {r.status_code}）")
        branch = str(r.json().get("default_branch") or "main")

        files: list[str] = []

        def walk(prefix: str, depth: int) -> None:
            if depth > 2:
                return
            rr = _get(f"{self.api_base}/repos/{user}/{repo}/contents/{prefix}", timeout=15, ref=branch)
            if rr.status_code != 200:
                return
            for item in rr.json():
                p = f"{prefix}/{item['name']}" if prefix else str(item["name"])
                if item.get("type") == "file":
                    files.append(p)
                elif item.get("type") == "dir":
                    walk(p, depth + 1)

        walk(sub, 0)
        skill_md = next((f for f in files if f.rsplit("/", 1)[-1] == "SKILL.md"), None)
        if skill_md is None:
            raise ValueError("该目录里没有 SKILL.md")
        first = _get(f"{self.raw_base}/{user}/{repo}/{branch}/{skill_md}", timeout=20)
        sk = parse_skill_md(first.text, source=f"github:{url}")
        if sk is None:
            raise ValueError("SKILL.md 无有效 frontmatter（name 必填）")
        dst = self.root / sk.name
        if dst.exists():
            shutil.rmtree(dst)
        dst.mkdir(parents=True, exist_ok=True)
        for f in files:
            rel = f[len(sub) + 1:] if sub and f.startswith(sub) else f
            target = dst / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            rr = _get(f"{self.raw_base}/{user}/{repo}/{branch}/{f}", timeout=20)
            if rr.status_code == 200:
                target.write_text(rr.text, encoding="utf-8")
        state = self._load_state()
        state[sk.name] = {"source": f"github:{url}", "enabled": True}
        self._save_state(state)
        sk.path = str(dst)
        return sk

    # ------------------------------------------------------------------ 启停 / 删除
    def set_enabled(self, name: str, enabled: bool) -> bool:
        sk = self.get(name)
        if sk is None:
            return False
        state = self._load_state()
        meta = state.get(name, {})
        meta["enabled"] = bool(enabled)
        state[name] = meta
        self._save_state(state)
        return True

    def remove(self, name: str) -> bool:
        sk = self.get(name)
        if sk is None:
            return False
        shutil.rmtree(sk.path, ignore_errors=True)
        state = self._load_state()
        state.pop(name, None)
        self._save_state(state)
        return True

    # ------------------------------------------------------------------ 注入
    def prompt_section(self, context_text: str = "") -> str:
        """产出注入大脑提示词的 skill 段（启用 + 触发匹配；无 triggers 恒注入）。"""
        parts: list[str] = []
        for sk in self.list():
            if not sk.enabled:
                continue
            if sk.triggers:
                hit = any(t and t in context_text for t in sk.triggers)
                if not hit:
                    continue
            parts.append(f"## 技能：{sk.display_name}\n{sk.body}")
        return "\n\n".join(parts)
