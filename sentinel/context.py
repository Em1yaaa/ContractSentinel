"""上下文层：条款切片 + 前后文窗口 + 分析缓存（FR-04「不能光看一段」）。

设计要点：
  * **切片**：把全文按"第 N 条 / 第 N 章 / 数字编号 / 空行块"切成条款级片段；
  * **前后文**：每次分析一个片段时，带上前后各 N 段（默认 1），以及合同级元信息；
  * **缓存**：键 = (文档指纹, 片段指纹, 规则版本, prompt 版本, 模型)，
    保证"滚动时不重复分析"——这是延迟可控的关键（docs/02 §5.2）。
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path

from . import config

CLAUSE_HEADING = re.compile(
    r"^\s*(第\s*[一二三四五六七八九十百零〇\d]+\s*[条章节]|"
    r"[一二三四五六七八九十]+\s*[、.]|"
    r"\d{1,2}\s*[、.]\s*\S)"
)
MIN_SEGMENT_CHARS = 8
MAX_SEGMENT_CHARS = 1200


@dataclass
class Segment:
    """一个条款级片段。"""

    index: int
    text: str
    clause_number: str = ""
    title: str = ""
    char_start: int = 0
    char_end: int = 0
    text_hash: str = ""

    @property
    def length(self) -> int:
        return len(self.text)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["length"] = self.length
        return d


def _hash(text: str) -> str:
    import hashlib

    return hashlib.sha256(re.sub(r"\s+", "", text).encode("utf-8")).hexdigest()[:16]


def segment_document(text: str, max_chars: int = MAX_SEGMENT_CHARS) -> list[Segment]:
    """把文档正文切成条款级片段。

    策略：先按行切段，遇到"条/章/编号"开头的行就起一个新片段；没有标题的文档
    退化为"按空行分块"；超长块按 max_chars 再切。
    """
    if not text or not text.strip():
        return []
    lines = [ln.rstrip() for ln in text.replace("\r", "\n").split("\n")]

    blocks: list[list[str]] = []
    current: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            if current:
                blocks.append(current)
                current = []
            continue
        if CLAUSE_HEADING.match(stripped) and current:
            blocks.append(current)
            current = []
        current.append(stripped)
    if current:
        blocks.append(current)

    segments: list[Segment] = []
    cursor = 0
    for block in blocks:
        merged = "\n".join(block)
        if not merged:
            continue
        pieces = [merged]
        if len(merged) > max_chars:
            pieces = [merged[i : i + max_chars] for i in range(0, len(merged), max_chars)]
        for piece in pieces:
            if len(piece) < MIN_SEGMENT_CHARS:
                # 太短的块并入上一段，避免产生噪声片段
                if segments:
                    segments[-1].text += "\n" + piece
                    segments[-1].char_end = cursor + len(piece)
                    segments[-1].text_hash = _hash(segments[-1].text)
                    cursor += len(piece)
                    continue
            heading = piece.split("\n", 1)[0]
            number = ""
            m = re.match(r"^\s*(第\s*[一二三四五六七八九十百零〇\d]+\s*[条章节])", heading)
            if m:
                number = m.group(1).replace(" ", "")
            segments.append(
                Segment(
                    index=len(segments),
                    text=piece,
                    clause_number=number,
                    title=heading[:40],
                    char_start=cursor,
                    char_end=cursor + len(piece),
                    text_hash=_hash(piece),
                )
            )
            cursor += len(piece)
    return segments


@dataclass
class ContextWindow:
    """送分析的上下文包（本段 + 前后文 + 文档级信息）。"""

    segment: Segment
    prev_text: str = ""
    next_text: str = ""
    doc_name: str = ""
    doc_hash: str = ""
    depth: int = 1

    def prompt_payload(self) -> dict:
        return {
            "doc": self.doc_name,
            "clause_number": self.segment.clause_number,
            "context_before": self.prev_text,
            "clause": self.segment.text,
            "context_after": self.next_text,
        }

    def to_dict(self) -> dict:
        return {
            "segment_index": self.segment.index,
            "clause_number": self.segment.clause_number,
            "text": self.segment.text[:200],
            "prev_chars": len(self.prev_text),
            "next_chars": len(self.next_text),
        }


def context_for(segments: list[Segment], index: int, depth: int = 1, doc_name: str = "", doc_hash: str = "") -> ContextWindow:
    """取第 index 段的上下文窗口（前后各 depth 段）。"""
    if not segments:
        raise ValueError("segments 为空")
    index = max(0, min(index, len(segments) - 1))
    prev_parts = [segments[i].text for i in range(max(0, index - depth), index)]
    next_parts = [segments[i].text for i in range(index + 1, min(len(segments), index + 1 + depth))]
    return ContextWindow(
        segment=segments[index],
        prev_text="\n".join(prev_parts),
        next_text="\n".join(next_parts),
        doc_name=doc_name,
        doc_hash=doc_hash,
        depth=depth,
    )


# --------------------------------------------------------------------------- 分析缓存

SCHEMA = """
CREATE TABLE IF NOT EXISTS analysis_cache (
    key TEXT PRIMARY KEY,
    doc_hash TEXT,
    segment_hash TEXT,
    rules_version TEXT,
    prompt_version TEXT,
    model TEXT,
    payload TEXT,
    created_at REAL
);
CREATE INDEX IF NOT EXISTS ix_cache_doc ON analysis_cache(doc_hash);
"""


class AnalysisCache:
    """SQLite 缓存：同一片段在同一规则/Prompt/模型下只分析一次。"""

    def __init__(self, path: Path | None = None):
        self.path = path or (config.STORAGE_DIR / "analysis_cache.db")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA)
        self.hits = 0
        self.misses = 0

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    @staticmethod
    def make_key(doc_hash: str, segment_hash: str, rules_version: str, prompt_version: str, model: str) -> str:
        return f"{doc_hash}|{segment_hash}|{rules_version}|{prompt_version}|{model}"

    def get(self, key: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute("SELECT payload FROM analysis_cache WHERE key = ?", (key,)).fetchone()
        if row is None:
            self.misses += 1
            return None
        self.hits += 1
        try:
            return json.loads(row[0])
        except json.JSONDecodeError:
            return None

    def put(self, key: str, payload: dict, doc_hash: str = "", segment_hash: str = "",
            rules_version: str = "", prompt_version: str = "", model: str = "") -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO analysis_cache"
                " (key, doc_hash, segment_hash, rules_version, prompt_version, model, payload, created_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (key, doc_hash, segment_hash, rules_version, prompt_version, model,
                 json.dumps(payload, ensure_ascii=False), time.time()),
            )

    def invalidate_document(self, doc_hash: str) -> int:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM analysis_cache WHERE doc_hash = ?", (doc_hash,))
            return cur.rowcount

    def clear(self) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM analysis_cache")

    def stats(self) -> dict:
        with self._connect() as conn:
            total = conn.execute("SELECT COUNT(*) FROM analysis_cache").fetchone()[0]
        return {"entries": total, "hits": self.hits, "misses": self.misses,
                "hit_rate": round(self.hits / max(1, self.hits + self.misses), 3)}
