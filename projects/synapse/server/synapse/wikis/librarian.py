"""Agent librarian: a polled task ledger (TODO §6).

Agents poll ``GET /api/librarian/tasks`` to claim work and POST results back.
Synapse enqueues tasks itself after ingest (tag untagged notes, summarize
uploaded references); agents and the UI can enqueue more.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from typing import List, Optional

log = logging.getLogger(__name__)

TASK_TYPES = ("summarize", "tag", "link", "ingest", "digest")


def task_note_ids(task: dict) -> List[str]:
    """Note ids a task touches (for graph highlighting)."""
    payload = task.get("payload") or {}
    ids: List[str] = []
    v = payload.get("note_id")
    if isinstance(v, str):
        ids.append(v)
    vs = payload.get("note_ids")
    if isinstance(vs, list):
        ids.extend(x for x in vs if isinstance(x, str) and x not in ids)
    return ids


def _row_to_task(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "wiki_id": row["wiki_id"],
        "task_type": row["task_type"],
        "payload": json.loads(row["payload"] or "{}"),
        "status": row["status"],
        "claimed_by": row["claimed_by"],
        "claimed_at": row["claimed_at"],
        "completed_at": row["completed_at"],
        "result": json.loads(row["result"]) if row["result"] else None,
        "error": row["error"],
        "created_at": row["created_at"],
    }


class LibrarianQueue:
    def __init__(self, conn: sqlite3.Connection, claim_timeout_seconds: int = 600) -> None:
        self.conn = conn
        self.claim_timeout = claim_timeout_seconds
        self._wake_signals: dict[str, threading.Semaphore] = {}
        self._wake_lock = threading.Lock()

    def wake_signal(self, wiki_id: str) -> threading.Semaphore:
        """Return the signal released for every enqueue in this wiki."""
        with self._wake_lock:
            return self._wake_signals.setdefault(wiki_id, threading.Semaphore(0))

    def enqueue(self, wiki_id: str, task_type: str, payload: dict) -> dict:
        if task_type not in TASK_TYPES:
            raise ValueError(f"unknown task_type {task_type!r}")
        task_id = str(uuid.uuid4())
        self.conn.execute(
            "INSERT INTO librarian_queue (id, wiki_id, task_type, payload, status, created_at) "
            "VALUES (?, ?, ?, ?, 'pending', ?)",
            (task_id, wiki_id, task_type, json.dumps(payload), time.time()),
        )
        self.conn.commit()
        self.wake_signal(wiki_id).release()
        return self.get(task_id)

    def enqueue_if_absent(self, wiki_id: str, task_type: str, note_id: str, payload: dict) -> Optional[dict]:
        """Enqueue unless an open task of the same type already targets the note."""
        row = self.conn.execute(
            "SELECT id FROM librarian_queue WHERE wiki_id=? AND task_type=? "
            "AND status IN ('pending','claimed') AND payload LIKE ?",
            (wiki_id, task_type, f'%"note_id": "{note_id}"%'),
        ).fetchone()
        if row:
            return None
        return self.enqueue(wiki_id, task_type, payload)

    def _requeue_stale(self) -> None:
        cutoff = time.time() - self.claim_timeout
        self.conn.execute(
            "UPDATE librarian_queue SET status='pending', claimed_by=NULL, claimed_at=NULL "
            "WHERE status='claimed' AND claimed_at < ?",
            (cutoff,),
        )
        self.conn.commit()

    def claim_next(
        self, wiki_id: Optional[str] = None, agent: str = "anonymous",
        types: Optional[List[str]] = None,
    ) -> Optional[dict]:
        """Atomically claim and return the oldest pending task, or None."""
        self._requeue_stale()
        clauses, params = ["status='pending'"], []
        if wiki_id:
            clauses.append("wiki_id=?")
            params.append(wiki_id)
        if types:
            clauses.append(f"task_type IN ({','.join('?' * len(types))})")
            params.extend(types)
        cur = self.conn.execute(
            f"""
            UPDATE librarian_queue SET status='claimed', claimed_by=?, claimed_at=?
            WHERE id = (
              SELECT id FROM librarian_queue WHERE {' AND '.join(clauses)}
              ORDER BY created_at LIMIT 1
            )
            RETURNING id
            """,
            (agent, time.time(), *params),
        )
        row = cur.fetchone()
        self.conn.commit()
        return self.get(row["id"]) if row else None

    def complete(self, task_id: str, result: Optional[dict] = None, error: Optional[str] = None) -> dict:
        task = self.get(task_id)
        if task is None:
            raise KeyError(task_id)
        if task["status"] not in ("claimed", "pending"):
            raise ValueError(f"task is already {task['status']}")
        status = "failed" if error else "done"
        self.conn.execute(
            "UPDATE librarian_queue SET status=?, completed_at=?, result=?, error=? WHERE id=?",
            (status, time.time(), json.dumps(result) if result is not None else None, error, task_id),
        )
        self.conn.commit()
        return self.get(task_id)

    def get(self, task_id: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM librarian_queue WHERE id=?", (task_id,)
        ).fetchone()
        return _row_to_task(row) if row else None

    def list(self, wiki_id: Optional[str] = None, limit: int = 50) -> List[dict]:
        if wiki_id:
            rows = self.conn.execute(
                "SELECT * FROM librarian_queue WHERE wiki_id=? ORDER BY created_at DESC LIMIT ?",
                (wiki_id, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM librarian_queue ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [_row_to_task(r) for r in rows]

    def active(self) -> List[dict]:
        """Claimed, non-stale tasks — live librarian work for the dashboard."""
        cutoff = time.time() - self.claim_timeout
        rows = self.conn.execute(
            "SELECT * FROM librarian_queue WHERE status='claimed' AND claimed_at >= ? "
            "ORDER BY claimed_at",
            (cutoff,),
        ).fetchall()
        return [_row_to_task(r) for r in rows]

    def recent(self, window_seconds: float = 20.0) -> List[dict]:
        """Tasks completed in the last window — drives the fade-out afterglow."""
        cutoff = time.time() - window_seconds
        rows = self.conn.execute(
            "SELECT * FROM librarian_queue WHERE status IN ('done','failed') "
            "AND completed_at >= ? ORDER BY completed_at DESC LIMIT 100",
            (cutoff,),
        ).fetchall()
        return [_row_to_task(r) for r in rows]

    def counts(self, wiki_id: Optional[str] = None) -> dict:
        if wiki_id:
            rows = self.conn.execute(
                "SELECT status, COUNT(*) AS c FROM librarian_queue WHERE wiki_id=? GROUP BY status",
                (wiki_id,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT status, COUNT(*) AS c FROM librarian_queue GROUP BY status"
            ).fetchall()
        out = {"pending": 0, "claimed": 0, "done": 0, "failed": 0}
        for r in rows:
            out[r["status"]] = r["c"]
        return out


def enqueue_note(queue: LibrarianQueue, wiki_id: str, note) -> None:
    """Queue every applicable librarian pass for one new or changed note."""
    snippet = (note.content or "")[:280]
    payload = {"note_id": note.id, "path": note.rel_path, "content_snippet": snippet}
    if note.kind == "reference":
        queue.enqueue_if_absent(wiki_id, "summarize", note.id, payload)
    else:
        if not note.tags:
            queue.enqueue_if_absent(wiki_id, "tag", note.id, payload)
        queue.enqueue_if_absent(wiki_id, "link", note.id, payload)


def enqueue_after_ingest(queue: LibrarianQueue, wiki_id: str, summary, repos) -> None:
    """Auto-enqueue follow-up work for all notes touched by an ingest. Never raises."""
    try:
        from ..storage.repos import note_id_for

        paths = list(getattr(summary, "created", []) or [])
        paths.extend(getattr(summary, "appended", []) or [])
        ref_path = getattr(summary, "reference_path", None)
        if ref_path:
            paths.append(ref_path)
        for rel_path in dict.fromkeys(paths):
            note = repos.notes.get(note_id_for(rel_path))
            if note is None:
                continue
            enqueue_note(queue, wiki_id, note)
    except Exception:  # noqa: BLE001
        log.exception("librarian auto-enqueue failed")
