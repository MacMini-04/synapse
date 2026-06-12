"""Thin DAO repositories over the SQLite schema (single global graph)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Iterable, List, Optional


def note_id_for(rel_path: str) -> str:
    """Stable note id derived from its vault-relative path."""
    return hashlib.sha1(f"note:{rel_path}".encode("utf-8")).hexdigest()


@dataclass
class Note:
    id: str
    rel_path: str
    title: Optional[str] = None
    tags: List[str] = field(default_factory=list)
    content: str = ""
    content_hash: Optional[str] = None
    kind: str = "note"  # "note" | "reference"
    source_ref: Optional[str] = None
    mtime: Optional[float] = None
    indexed_at: Optional[float] = None


@dataclass
class Edge:
    src: str
    dst: str
    edge_type: str
    weight: float = 1.0


@dataclass
class Query:
    id: str
    text: str
    embedding: Optional[bytes] = None
    outcome: Optional[str] = None
    created_at: float = field(default_factory=time.time)


class NoteRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    @staticmethod
    def _row_to_note(row: sqlite3.Row) -> Note:
        tags = json.loads(row["tags"]) if row["tags"] else []
        return Note(
            id=row["id"],
            rel_path=row["rel_path"],
            title=row["title"],
            tags=tags,
            content=row["content"] or "",
            content_hash=row["content_hash"],
            kind=row["kind"] or "note",
            source_ref=row["source_ref"],
            mtime=row["mtime"],
            indexed_at=row["indexed_at"],
        )

    def upsert(self, note: Note) -> None:
        if note.indexed_at is None:
            note.indexed_at = time.time()
        if note.content_hash is None and note.content is not None:
            note.content_hash = hashlib.sha1(note.content.encode("utf-8")).hexdigest()
        self.conn.execute(
            """
            INSERT INTO notes (id, rel_path, title, tags, content, content_hash,
                               kind, source_ref, mtime, indexed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
              rel_path=excluded.rel_path,
              title=excluded.title,
              tags=excluded.tags,
              content=excluded.content,
              content_hash=excluded.content_hash,
              kind=excluded.kind,
              source_ref=excluded.source_ref,
              mtime=excluded.mtime,
              indexed_at=excluded.indexed_at
            """,
            (
                note.id,
                note.rel_path,
                note.title,
                json.dumps(note.tags),
                note.content,
                note.content_hash,
                note.kind,
                note.source_ref,
                note.mtime,
                note.indexed_at,
            ),
        )
        self.conn.commit()

    def get(self, note_id: str) -> Optional[Note]:
        row = self.conn.execute("SELECT * FROM notes WHERE id = ?", (note_id,)).fetchone()
        return self._row_to_note(row) if row else None

    def get_by_path(self, rel_path: str) -> Optional[Note]:
        row = self.conn.execute(
            "SELECT * FROM notes WHERE rel_path = ?", (rel_path,)
        ).fetchone()
        return self._row_to_note(row) if row else None

    def list(self) -> List[Note]:
        rows = self.conn.execute("SELECT * FROM notes ORDER BY rel_path").fetchall()
        return [self._row_to_note(r) for r in rows]

    def delete(self, note_id: str) -> None:
        self.conn.execute("DELETE FROM notes WHERE id = ?", (note_id,))
        self.conn.commit()


class EdgeRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def upsert(self, edge: Edge) -> None:
        self.conn.execute(
            """
            INSERT INTO edges (src, dst, edge_type, weight) VALUES (?, ?, ?, ?)
            ON CONFLICT(src, dst, edge_type) DO UPDATE SET weight=excluded.weight
            """,
            (edge.src, edge.dst, edge.edge_type, edge.weight),
        )
        self.conn.commit()

    def upsert_many(self, edges: Iterable[Edge]) -> None:
        rows = [(e.src, e.dst, e.edge_type, e.weight) for e in edges]
        if not rows:
            return
        self.conn.executemany(
            """
            INSERT INTO edges (src, dst, edge_type, weight) VALUES (?, ?, ?, ?)
            ON CONFLICT(src, dst, edge_type) DO UPDATE SET weight=excluded.weight
            """,
            rows,
        )
        self.conn.commit()

    def all(self) -> List[Edge]:
        rows = self.conn.execute(
            "SELECT src, dst, edge_type, weight FROM edges"
        ).fetchall()
        return [
            Edge(src=r["src"], dst=r["dst"], edge_type=r["edge_type"], weight=r["weight"])
            for r in rows
        ]

    def for_note(self, note_id: str) -> List[Edge]:
        rows = self.conn.execute(
            "SELECT src, dst, edge_type, weight FROM edges WHERE src = ? OR dst = ?",
            (note_id, note_id),
        ).fetchall()
        return [
            Edge(src=r["src"], dst=r["dst"], edge_type=r["edge_type"], weight=r["weight"])
            for r in rows
        ]


class QueryRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def insert(self, query: Query) -> None:
        self.conn.execute(
            """
            INSERT INTO queries (id, text, embedding, outcome, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (query.id, query.text, query.embedding, query.outcome, query.created_at),
        )
        self.conn.commit()

    def set_outcome(self, query_id: str, outcome: str) -> None:
        self.conn.execute("UPDATE queries SET outcome = ? WHERE id = ?", (outcome, query_id))
        self.conn.commit()

    def get(self, query_id: str) -> Optional[Query]:
        row = self.conn.execute(
            "SELECT id, text, embedding, outcome, created_at FROM queries WHERE id = ?",
            (query_id,),
        ).fetchone()
        if not row:
            return None
        return Query(
            id=row["id"],
            text=row["text"],
            embedding=row["embedding"],
            outcome=row["outcome"],
            created_at=row["created_at"],
        )

    def list(self, limit: int = 50) -> List[Query]:
        rows = self.conn.execute(
            "SELECT id, text, embedding, outcome, created_at "
            "FROM queries ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            Query(
                id=r["id"],
                text=r["text"],
                embedding=r["embedding"],
                outcome=r["outcome"],
                created_at=r["created_at"],
            )
            for r in rows
        ]

    def add_firing(self, query_id: str, note_id: str, activation: float, step: int) -> None:
        self.conn.execute(
            """
            INSERT INTO firings (query_id, note_id, activation, step) VALUES (?, ?, ?, ?)
            ON CONFLICT(query_id, note_id) DO UPDATE SET
              activation=excluded.activation, step=excluded.step
            """,
            (query_id, note_id, activation, step),
        )
        self.conn.commit()

    def firing(self, query_id: str) -> List[tuple[str, float, int]]:
        rows = self.conn.execute(
            "SELECT note_id, activation, step FROM firings WHERE query_id = ? "
            "ORDER BY activation DESC",
            (query_id,),
        ).fetchall()
        return [(r["note_id"], r["activation"], r["step"]) for r in rows]


# ------------------------------------------------------------------ source-mode sync
@dataclass
class SourceFile:
    """One raw file tracked by source-mode sync (see wikis/sources.py)."""

    path: str  # source-relative posix path
    content_hash: str  # sha256 of bytes ("" when skipped unread, e.g. over size cap)
    size: int
    ref_id: str  # deterministic — wikis/sources.ref_id_for(wiki_id, path)
    state: str = "active"  # active | deleted_upstream | skipped | failed
    extracted_hash: Optional[str] = None  # content_hash the current file note reflects
    last_seen: float = field(default_factory=time.time)


class SourceFileRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    @staticmethod
    def _row(row: sqlite3.Row) -> SourceFile:
        return SourceFile(
            path=row["path"],
            content_hash=row["content_hash"],
            size=row["size"],
            ref_id=row["ref_id"],
            state=row["state"],
            extracted_hash=row["extracted_hash"],
            last_seen=row["last_seen"],
        )

    def upsert(self, sf: SourceFile) -> None:
        self.conn.execute(
            """
            INSERT INTO source_files (path, content_hash, size, ref_id, state,
                                      extracted_hash, last_seen)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
              content_hash=excluded.content_hash,
              size=excluded.size,
              ref_id=excluded.ref_id,
              state=excluded.state,
              extracted_hash=excluded.extracted_hash,
              last_seen=excluded.last_seen
            """,
            (sf.path, sf.content_hash, sf.size, sf.ref_id, sf.state,
             sf.extracted_hash, sf.last_seen),
        )
        self.conn.commit()

    def get(self, path: str) -> Optional[SourceFile]:
        row = self.conn.execute(
            "SELECT * FROM source_files WHERE path=?", (path,)
        ).fetchone()
        return self._row(row) if row else None

    def list(self, state: Optional[str] = None, limit: int = 500) -> List[SourceFile]:
        if state:
            rows = self.conn.execute(
                "SELECT * FROM source_files WHERE state=? ORDER BY last_seen DESC LIMIT ?",
                (state, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM source_files ORDER BY last_seen DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._row(r) for r in rows]

    def set_state(self, path: str, state: str) -> None:
        self.conn.execute(
            "UPDATE source_files SET state=? WHERE path=?", (state, path)
        )
        self.conn.commit()

    def set_extracted_hash(self, path: str, h: Optional[str]) -> None:
        self.conn.execute(
            "UPDATE source_files SET extracted_hash=? WHERE path=?", (h, path)
        )
        self.conn.commit()

    def touch(self, path: str, t: float) -> None:
        self.conn.execute(
            "UPDATE source_files SET last_seen=? WHERE path=?", (t, path)
        )
        self.conn.commit()
