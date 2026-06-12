"""Persistent event log (the live feed) stored in the shared meta DB.

One append-only ``events`` table next to wikis/bridges/librarian_queue.
``emit`` never raises — a broken feed must never break the operation that
tried to log it.
"""

from __future__ import annotations

import json
import logging
import time

log = logging.getLogger(__name__)

EVENT_KINDS = (
    "file_ingested", "file_updated", "file_removed",
    "note_created", "note_updated", "note_deleted",
    "index_updated", "task_queued", "task_claimed",
    "task_completed", "task_failed", "bridge_created",
    "wiki_created", "wiki_deleted", "sync_started",
    "sync_finished", "digest_written", "curation_written",
)


def _row_to_event(row) -> dict:
    return {
        "id": row["id"],
        "ts": row["ts"],
        "wiki_id": row["wiki_id"],
        "kind": row["kind"],
        "actor": row["actor"],
        "subject": row["subject"],
        "line": row["line"],
        "meta": json.loads(row["meta"]) if row["meta"] else None,
    }


class EventLog:
    """Event feed over the meta.db connection (same conn as MetaRepo)."""

    def __init__(self, conn) -> None:
        self.conn = conn

    def emit(
        self,
        wiki_id: str,
        kind: str,
        line: str,
        *,
        actor: str = "server",
        subject: str | None = None,
        meta: dict | None = None,
    ) -> dict:
        """Append one event. Never raises: failures are logged and swallowed."""
        try:
            ts = time.time()
            cur = self.conn.execute(
                "INSERT INTO events (ts, wiki_id, kind, actor, subject, line, meta) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    ts, wiki_id, kind, actor, subject, line,
                    json.dumps(meta) if meta is not None else None,
                ),
            )
            self.conn.commit()
            return {
                "id": cur.lastrowid, "ts": ts, "wiki_id": wiki_id, "kind": kind,
                "actor": actor, "subject": subject, "line": line, "meta": meta,
            }
        except Exception:  # noqa: BLE001
            log.exception("event emit failed (%s/%s)", wiki_id, kind)
            return {}

    def list(
        self,
        *,
        wiki: str | None = None,
        kinds: list[str] | None = None,
        since_id: int = 0,
        limit: int = 100,
    ) -> list[dict]:
        """Events with id > since_id, oldest first (cursor pagination)."""
        sql = "SELECT * FROM events WHERE id > ?"
        params: list = [int(since_id)]
        if wiki:
            sql += " AND wiki_id = ?"
            params.append(wiki)
        if kinds:
            sql += f" AND kind IN ({','.join('?' * len(kinds))})"
            params.extend(kinds)
        sql += " ORDER BY id ASC LIMIT ?"
        params.append(int(limit))
        rows = self.conn.execute(sql, params).fetchall()
        return [_row_to_event(r) for r in rows]

    def prune(self, max_rows: int) -> int:
        """Delete oldest rows beyond ``max_rows``; returns rows deleted."""
        cur = self.conn.execute(
            "DELETE FROM events WHERE id NOT IN "
            "(SELECT id FROM events ORDER BY id DESC LIMIT ?)",
            (int(max_rows),),
        )
        self.conn.commit()
        return cur.rowcount
