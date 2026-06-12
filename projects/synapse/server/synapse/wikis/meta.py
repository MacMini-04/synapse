"""Shared meta store: the wiki registry, cross-wiki bridges, librarian queue.

Every wiki is an isolated cluster (own SQLite DB + vault dir); this small DB is
the only shared state between them.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

META_SCHEMA = """
CREATE TABLE IF NOT EXISTS wikis (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  color TEXT DEFAULT '#3dbaaa',
  sync_type TEXT DEFAULT 'none',
  sync_config TEXT DEFAULT '{}',
  sync_status TEXT DEFAULT '{}',
  created_at REAL
);

CREATE TABLE IF NOT EXISTS bridges (
  id TEXT PRIMARY KEY,
  from_wiki TEXT NOT NULL,
  from_note TEXT NOT NULL,
  to_wiki TEXT NOT NULL,
  to_note TEXT NOT NULL,
  weight REAL DEFAULT 1.0,
  granted_by TEXT,
  granted_at REAL,
  UNIQUE (from_wiki, from_note, to_wiki, to_note)
);

CREATE TABLE IF NOT EXISTS librarian_queue (
  id TEXT PRIMARY KEY,
  wiki_id TEXT NOT NULL DEFAULT 'default',
  task_type TEXT NOT NULL,
  payload TEXT NOT NULL,
  status TEXT DEFAULT 'pending',
  claimed_by TEXT,
  claimed_at REAL,
  completed_at REAL,
  result TEXT,
  error TEXT,
  created_at REAL DEFAULT (unixepoch())
);
CREATE INDEX IF NOT EXISTS idx_librarian_poll
  ON librarian_queue (status, wiki_id, created_at);

CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  wiki_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  actor TEXT NOT NULL DEFAULT 'server',
  subject TEXT,
  line TEXT NOT NULL,
  meta TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_cursor ON events (id, wiki_id, kind);

CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
"""


def connect_meta(db_path: str | Path) -> sqlite3.Connection:
    if str(db_path) != ":memory:":
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(META_SCHEMA)
    return conn


@dataclass
class WikiRecord:
    id: str
    name: str
    color: str = "#3dbaaa"
    sync_type: str = "none"  # none | local | git | s3
    sync_config: dict = field(default_factory=dict)
    sync_status: dict = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)


@dataclass
class Bridge:
    id: str
    from_wiki: str
    from_note: str
    to_wiki: str
    to_note: str
    weight: float = 1.0
    granted_by: Optional[str] = None
    granted_at: Optional[float] = None


def _row_to_wiki(row: sqlite3.Row) -> WikiRecord:
    return WikiRecord(
        id=row["id"],
        name=row["name"],
        color=row["color"] or "#3dbaaa",
        sync_type=row["sync_type"] or "none",
        sync_config=json.loads(row["sync_config"] or "{}"),
        sync_status=json.loads(row["sync_status"] or "{}"),
        created_at=row["created_at"] or 0.0,
    )


def _row_to_bridge(row: sqlite3.Row) -> Bridge:
    return Bridge(
        id=row["id"],
        from_wiki=row["from_wiki"],
        from_note=row["from_note"],
        to_wiki=row["to_wiki"],
        to_note=row["to_note"],
        weight=float(row["weight"] or 1.0),
        granted_by=row["granted_by"],
        granted_at=row["granted_at"],
    )


class MetaRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    # ------------------------------------------------------------- wikis
    def list_wikis(self) -> List[WikiRecord]:
        rows = self.conn.execute("SELECT * FROM wikis ORDER BY created_at").fetchall()
        return [_row_to_wiki(r) for r in rows]

    def get_wiki(self, wiki_id: str) -> Optional[WikiRecord]:
        row = self.conn.execute("SELECT * FROM wikis WHERE id=?", (wiki_id,)).fetchone()
        return _row_to_wiki(row) if row else None

    def upsert_wiki(self, rec: WikiRecord) -> None:
        self.conn.execute(
            """
            INSERT INTO wikis (id, name, color, sync_type, sync_config, sync_status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
              name=excluded.name, color=excluded.color, sync_type=excluded.sync_type,
              sync_config=excluded.sync_config, sync_status=excluded.sync_status
            """,
            (
                rec.id, rec.name, rec.color, rec.sync_type,
                json.dumps(rec.sync_config), json.dumps(rec.sync_status), rec.created_at,
            ),
        )
        self.conn.commit()

    def set_sync_status(self, wiki_id: str, status: dict) -> None:
        self.conn.execute(
            "UPDATE wikis SET sync_status=? WHERE id=?", (json.dumps(status), wiki_id)
        )
        self.conn.commit()

    def delete_wiki(self, wiki_id: str) -> None:
        self.conn.execute("DELETE FROM bridges WHERE from_wiki=? OR to_wiki=?", (wiki_id, wiki_id))
        self.conn.execute("DELETE FROM librarian_queue WHERE wiki_id=?", (wiki_id,))
        self.conn.execute("DELETE FROM wikis WHERE id=?", (wiki_id,))
        self.conn.commit()

    # ----------------------------------------------------------- bridges
    def list_bridges(self, wiki_id: Optional[str] = None) -> List[Bridge]:
        if wiki_id:
            rows = self.conn.execute(
                "SELECT * FROM bridges WHERE from_wiki=? OR to_wiki=? ORDER BY granted_at",
                (wiki_id, wiki_id),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM bridges ORDER BY granted_at").fetchall()
        return [_row_to_bridge(r) for r in rows]

    def get_bridge(self, bridge_id: str) -> Optional[Bridge]:
        row = self.conn.execute("SELECT * FROM bridges WHERE id=?", (bridge_id,)).fetchone()
        return _row_to_bridge(row) if row else None

    def add_bridge(
        self, from_wiki: str, from_note: str, to_wiki: str, to_note: str,
        weight: float = 1.0, granted_by: str = "token",
    ) -> Bridge:
        b = Bridge(
            id=str(uuid.uuid4()), from_wiki=from_wiki, from_note=from_note,
            to_wiki=to_wiki, to_note=to_note, weight=weight,
            granted_by=granted_by, granted_at=time.time(),
        )
        self.conn.execute(
            """
            INSERT INTO bridges (id, from_wiki, from_note, to_wiki, to_note, weight, granted_by, granted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(from_wiki, from_note, to_wiki, to_note) DO UPDATE SET
              weight=excluded.weight
            """,
            (b.id, b.from_wiki, b.from_note, b.to_wiki, b.to_note, b.weight, b.granted_by, b.granted_at),
        )
        self.conn.commit()
        # On conflict the original row (and id) survives — return what's stored.
        row = self.conn.execute(
            "SELECT * FROM bridges WHERE from_wiki=? AND from_note=? AND to_wiki=? AND to_note=?",
            (from_wiki, from_note, to_wiki, to_note),
        ).fetchone()
        return _row_to_bridge(row)

    def delete_bridge(self, bridge_id: str) -> bool:
        cur = self.conn.execute("DELETE FROM bridges WHERE id=?", (bridge_id,))
        self.conn.commit()
        return cur.rowcount > 0

    # ---------------------------------------------------------------- kv
    def get_kv(self, key: str) -> Optional[str]:
        row = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_kv(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO kv (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        self.conn.commit()
