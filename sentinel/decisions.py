"""决策闭环：接受 / 拒绝 / 撤销 + 改写产物登记（本地 SQLite）。

对应 FR-08：每条修订都要能被接受或拒绝；接受后 10 秒内可撤销；
所有决策与产物路径都留痕，便于回看与（可选）同步到 ContractMind 反馈。
"""

from __future__ import annotations

import sqlite3
import time
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path

from . import config

UNDO_WINDOW_S = 10.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
    id TEXT PRIMARY KEY,
    hit_id TEXT,
    doc_hash TEXT,
    risk_type TEXT,
    risk_name TEXT,
    action TEXT,              -- accept | reject
    reason TEXT,
    output_path TEXT,
    backup_path TEXT,
    method TEXT,              -- word-com | docx-revision | pdf-to-docx | generated | none
    decided_at REAL,
    undo_deadline REAL,
    undone INTEGER DEFAULT 0,
    synced INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_decisions_doc ON decisions(doc_hash);
CREATE INDEX IF NOT EXISTS ix_decisions_time ON decisions(decided_at DESC);
"""


@dataclass
class Decision:
    id: str
    hit_id: str
    action: str
    doc_hash: str = ""
    risk_type: str = ""
    risk_name: str = ""
    reason: str = ""
    output_path: str = ""
    backup_path: str = ""
    method: str = "none"
    decided_at: float = 0.0
    undo_deadline: float = 0.0
    undone: bool = False
    synced: bool = False

    @property
    def undoable(self) -> bool:
        return (not self.undone) and self.action == "accept" and time.time() <= self.undo_deadline

    def to_dict(self) -> dict:
        d = asdict(self)
        d["undoable"] = self.undoable
        return d


class DecisionStore:
    def __init__(self, path: Path | None = None):
        self.path = path or (config.STORAGE_DIR / "decisions.db")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    # ------------------------------------------------------------------ 写入
    def record(
        self,
        hit_id: str,
        action: str,
        doc_hash: str = "",
        risk_type: str = "",
        risk_name: str = "",
        reason: str = "",
        output_path: str = "",
        backup_path: str = "",
        method: str = "none",
        undo_window_s: float = UNDO_WINDOW_S,
    ) -> Decision:
        if action not in ("accept", "reject"):
            raise ValueError(f"非法动作：{action}")
        now = time.time()
        decision = Decision(
            id=uuid.uuid4().hex[:12],
            hit_id=hit_id,
            action=action,
            doc_hash=doc_hash,
            risk_type=risk_type,
            risk_name=risk_name,
            reason=reason,
            output_path=output_path,
            backup_path=backup_path,
            method=method,
            decided_at=now,
            undo_deadline=now + (undo_window_s if action == "accept" else 0.0),
        )
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO decisions (id, hit_id, doc_hash, risk_type, risk_name, action, reason,"
                " output_path, backup_path, method, decided_at, undo_deadline) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    decision.id, decision.hit_id, decision.doc_hash, decision.risk_type, decision.risk_name,
                    decision.action, decision.reason, decision.output_path, decision.backup_path,
                    decision.method, decision.decided_at, decision.undo_deadline,
                ),
            )
        return decision

    def mark_undone(self, decision_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE decisions SET undone = 1 WHERE id = ? AND undone = 0 AND action = 'accept'"
                " AND undo_deadline >= ?",
                (decision_id, time.time()),
            )
            return cur.rowcount == 1

    def mark_synced(self, decision_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("UPDATE decisions SET synced = 1 WHERE id = ?", (decision_id,))
            return cur.rowcount == 1

    # ------------------------------------------------------------------ 读取
    def get(self, decision_id: str) -> Decision | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM decisions WHERE id = ?", (decision_id,)).fetchone()
        return self._row_to_decision(row) if row else None

    def last_undoable(self) -> Decision | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM decisions WHERE undone = 0 AND action = 'accept' AND undo_deadline >= ?"
                " ORDER BY decided_at DESC LIMIT 1",
                (time.time(),),
            ).fetchone()
        return self._row_to_decision(row) if row else None

    def list(self, limit: int = 50, doc_hash: str = "") -> list[Decision]:
        with self._connect() as conn:
            if doc_hash:
                rows = conn.execute(
                    "SELECT * FROM decisions WHERE doc_hash = ? ORDER BY decided_at DESC LIMIT ?",
                    (doc_hash, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM decisions ORDER BY decided_at DESC LIMIT ?", (limit,)
                ).fetchall()
        return [self._row_to_decision(r) for r in rows]

    def unsynced(self, limit: int = 200) -> list[Decision]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM decisions WHERE synced = 0 AND undone = 0 ORDER BY decided_at LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._row_to_decision(r) for r in rows]

    def clear(self) -> int:
        """清空全部决策记录（对应隐私设置里的"一键清理"）。"""
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM decisions")
            return cur.rowcount

    def stats(self) -> dict:
        with self._connect() as conn:
            total = conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
            accepted = conn.execute("SELECT COUNT(*) FROM decisions WHERE action='accept'").fetchone()[0]
            rejected = conn.execute("SELECT COUNT(*) FROM decisions WHERE action='reject'").fetchone()[0]
            undone = conn.execute("SELECT COUNT(*) FROM decisions WHERE undone=1").fetchone()[0]
            unsynced = conn.execute("SELECT COUNT(*) FROM decisions WHERE synced=0 AND undone=0").fetchone()[0]
        return {"total": total, "accepted": accepted, "rejected": rejected,
                "undone": undone, "unsynced": unsynced}

    @staticmethod
    def _row_to_decision(row) -> Decision:
        return Decision(
            id=row[0], hit_id=row[1], doc_hash=row[2], risk_type=row[3], risk_name=row[4],
            action=row[5], reason=row[6], output_path=row[7], backup_path=row[8], method=row[9],
            decided_at=row[10], undo_deadline=row[11], undone=bool(row[12]), synced=bool(row[13]),
        )
