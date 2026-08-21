"""User-scoped links between immutable evidence and memory representations."""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self


@dataclass(frozen=True, slots=True)
class EvidenceBinding:
    evidence_id: str
    user_id: str
    document_id: str
    observation_id: str
    metadata: dict[str, Any]
    created_at: str


@dataclass(frozen=True, slots=True)
class RepresentationBinding:
    relationship_id: str
    evidence_id: str
    user_id: str
    representation: str
    reference_id: str
    status: str
    metadata: dict[str, Any]
    created_at: str


@dataclass(frozen=True, slots=True)
class LedgerEvent:
    event_id: int
    relationship_id: str | None
    evidence_id: str
    user_id: str
    event_type: str
    status: str
    metadata: dict[str, Any]
    created_at: str


_REPRESENTATIONS = frozenset({"mempalace_drawer", "wiki_note", "wiki_claim"})
_STATUSES = frozenset({"active", "superseded", "removed"})
_RESERVED_METADATA_KEYS = frozenset(
    {
        "user_id",
        "owner",
        "owner_user_id",
        "document_id",
        "observation_id",
        "evidence_id",
        "relationship_id",
        "representation",
        "reference_id",
        "status",
    }
)
_MAX_METADATA_DEPTH = 5
_MAX_METADATA_ITEMS = 64
_MAX_METADATA_STRING = 1024
_MAX_METADATA_BYTES = 4096
_USER_ID_RE = re.compile(r"^usr_[a-z2-7]{32}$")
_DOCUMENT_ID_RE = re.compile(r"^doc_[0-9a-f]{26}$")
_OBSERVATION_ID_RE = re.compile(r"^obs_[0-9a-f]{26}$")
_EVIDENCE_ID_RE = re.compile(r"^evd_[0-9a-f]{26}$")
_RELATIONSHIP_ID_RE = re.compile(r"^rel_[0-9a-f]{26}$")


def _stable_id(prefix: str, *parts: str) -> str:
    payload = "\0".join(parts).encode("utf-8")
    return f"{prefix}_{hashlib.sha256(payload).hexdigest()[:26]}"


def _encode_metadata(metadata: dict[str, Any] | None) -> str:
    value: object = {} if metadata is None else metadata
    item_count = 0

    def validate(item: object, depth: int) -> None:
        nonlocal item_count
        if depth > _MAX_METADATA_DEPTH:
            raise ValueError("metadata exceeds maximum depth")
        if item is None or isinstance(item, bool | int):
            return
        if isinstance(item, float):
            if not math.isfinite(item):
                raise ValueError("metadata numbers must be finite")
            return
        if isinstance(item, str):
            if len(item) > _MAX_METADATA_STRING:
                raise ValueError("metadata string is too long")
            return
        if isinstance(item, list):
            if len(item) > _MAX_METADATA_ITEMS:
                raise ValueError("metadata list has too many items")
            item_count += len(item)
            for child in item:
                validate(child, depth + 1)
            return
        if isinstance(item, dict):
            if len(item) > _MAX_METADATA_ITEMS:
                raise ValueError("metadata object has too many keys")
            item_count += len(item)
            for key, child in item.items():
                if not isinstance(key, str) or not key or len(key) > 64:
                    raise ValueError("metadata keys must be short non-empty strings")
                normalized_key = key.casefold()
                if normalized_key in _RESERVED_METADATA_KEYS or "path" in normalized_key:
                    raise ValueError("metadata cannot override identities or contain paths")
                validate(child, depth + 1)
            return
        raise ValueError("metadata must contain only JSON-compatible values")

    if not isinstance(value, dict):
        raise TypeError("metadata must be a JSON object")
    validate(value, 0)
    if item_count > _MAX_METADATA_ITEMS:
        raise ValueError("metadata has too many total items")
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if len(encoded.encode("utf-8")) > _MAX_METADATA_BYTES:
        raise ValueError("metadata exceeds maximum encoded size")
    return encoded


def _require_match(value: str, pattern: re.Pattern[str], name: str) -> None:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ValueError(f"invalid {name}")


class MemoryLedger:
    """SQLite-backed evidence identity ledger scoped by an explicit owner."""

    def __init__(self, db_path: str | Path) -> None:
        self._connection = sqlite3.connect(str(db_path), check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._create_schema()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def _create_schema(self) -> None:
        with self._lock, self._connection:
            self._connection.executescript(
                """
                PRAGMA foreign_keys = ON;
                CREATE TABLE IF NOT EXISTS evidence_bindings (
                    evidence_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    document_id TEXT NOT NULL,
                    observation_id TEXT NOT NULL,
                    metadata TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_id, document_id, observation_id),
                    UNIQUE(evidence_id, user_id)
                );
                CREATE INDEX IF NOT EXISTS idx_evidence_owner
                    ON evidence_bindings(user_id, created_at, evidence_id);
                CREATE TABLE IF NOT EXISTS representation_bindings (
                    relationship_id TEXT PRIMARY KEY,
                    evidence_id TEXT NOT NULL REFERENCES evidence_bindings(evidence_id),
                    user_id TEXT NOT NULL,
                    representation TEXT NOT NULL,
                    reference_id TEXT NOT NULL,
                    metadata TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_id, evidence_id, representation, reference_id),
                    UNIQUE(relationship_id, evidence_id, user_id),
                    FOREIGN KEY (evidence_id, user_id)
                        REFERENCES evidence_bindings(evidence_id, user_id)
                );
                CREATE INDEX IF NOT EXISTS idx_representation_reference
                    ON representation_bindings(user_id, representation, reference_id);
                CREATE TABLE IF NOT EXISTS memory_ledger_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    relationship_id TEXT REFERENCES representation_bindings(relationship_id),
                    evidence_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    metadata TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (relationship_id, evidence_id, user_id)
                        REFERENCES representation_bindings(relationship_id, evidence_id, user_id)
                );
                CREATE INDEX IF NOT EXISTS idx_ledger_events_relationship
                    ON memory_ledger_events(relationship_id, event_id);
                CREATE TRIGGER IF NOT EXISTS immutable_evidence_identity
                BEFORE UPDATE OF evidence_id, user_id, document_id, observation_id
                ON evidence_bindings
                BEGIN
                    SELECT RAISE(ABORT, 'evidence identity is immutable');
                END;
                CREATE TRIGGER IF NOT EXISTS no_delete_evidence
                BEFORE DELETE ON evidence_bindings
                BEGIN
                    SELECT RAISE(ABORT, 'evidence history is immutable');
                END;
                CREATE TRIGGER IF NOT EXISTS immutable_representation_identity
                BEFORE UPDATE ON representation_bindings
                BEGIN
                    SELECT RAISE(ABORT, 'relationship identity is immutable');
                END;
                CREATE TRIGGER IF NOT EXISTS no_delete_representation
                BEFORE DELETE ON representation_bindings
                BEGIN
                    SELECT RAISE(ABORT, 'relationship history is immutable');
                END;
                CREATE TRIGGER IF NOT EXISTS append_only_ledger_events_update
                BEFORE UPDATE ON memory_ledger_events
                BEGIN
                    SELECT RAISE(ABORT, 'ledger events are append-only');
                END;
                CREATE TRIGGER IF NOT EXISTS append_only_ledger_events_delete
                BEFORE DELETE ON memory_ledger_events
                BEGIN
                    SELECT RAISE(ABORT, 'ledger events are append-only');
                END;
                """
            )

    def register_evidence(
        self,
        user_id: str,
        document_id: str,
        observation_id: str,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> EvidenceBinding:
        _require_match(user_id, _USER_ID_RE, "user_id")
        _require_match(document_id, _DOCUMENT_ID_RE, "document_id")
        _require_match(observation_id, _OBSERVATION_ID_RE, "observation_id")
        evidence_id = _stable_id("evd", user_id, document_id, observation_id)
        encoded_metadata = _encode_metadata(metadata)
        with self._lock, self._connection:
            cursor = self._connection.execute(
                """INSERT OR IGNORE INTO evidence_bindings
                   (evidence_id, user_id, document_id, observation_id, metadata)
                   VALUES (?, ?, ?, ?, ?)""",
                (evidence_id, user_id, document_id, observation_id, encoded_metadata),
            )
            if cursor.rowcount == 1:
                self._connection.execute(
                    """INSERT INTO memory_ledger_events
                       (relationship_id, evidence_id, user_id, event_type, status, metadata)
                       VALUES (NULL, ?, ?, 'evidence_registered', 'active', ?)""",
                    (evidence_id, user_id, encoded_metadata),
                )
            row = self._connection.execute(
                "SELECT * FROM evidence_bindings WHERE evidence_id = ? AND user_id = ?",
                (evidence_id, user_id),
            ).fetchone()
        if row is None:  # pragma: no cover - guarded by deterministic insert
            raise RuntimeError("evidence registration did not persist")
        if row["metadata"] != encoded_metadata:
            raise ValueError("evidence metadata is immutable")
        return self._evidence_from_row(row)

    def list_evidence_bindings(self, user_id: str) -> list[EvidenceBinding]:
        _require_match(user_id, _USER_ID_RE, "user_id")
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM evidence_bindings WHERE user_id = ? ORDER BY created_at, evidence_id",
                (user_id,),
            ).fetchall()
        return [self._evidence_from_row(row) for row in rows]

    def bind_reference(
        self,
        user_id: str,
        evidence_id: str,
        representation: str,
        reference_id: str,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> RepresentationBinding:
        _require_match(user_id, _USER_ID_RE, "user_id")
        _require_match(evidence_id, _EVIDENCE_ID_RE, "evidence_id")
        if representation not in _REPRESENTATIONS:
            raise ValueError("unsupported representation")
        if not reference_id:
            raise ValueError("reference_id is required")
        relationship_id = _stable_id("rel", user_id, evidence_id, representation, reference_id)
        encoded_metadata = _encode_metadata(metadata)
        with self._lock, self._connection:
            evidence = self._connection.execute(
                "SELECT user_id FROM evidence_bindings WHERE evidence_id = ?", (evidence_id,)
            ).fetchone()
            if evidence is None:
                raise KeyError("unknown evidence")
            if evidence["user_id"] != user_id:
                raise PermissionError("evidence belongs to another user")
            cursor = self._connection.execute(
                """INSERT OR IGNORE INTO representation_bindings
                   (relationship_id, evidence_id, user_id, representation, reference_id, metadata)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (relationship_id, evidence_id, user_id, representation, reference_id, encoded_metadata),
            )
            if cursor.rowcount == 1:
                self._connection.execute(
                    """INSERT INTO memory_ledger_events
                       (relationship_id, evidence_id, user_id, event_type, status, metadata)
                       VALUES (?, ?, ?, 'bound', 'active', ?)""",
                    (relationship_id, evidence_id, user_id, encoded_metadata),
                )
            row = self._connection.execute(
                """SELECT relationship.*, event.status
                   FROM representation_bindings AS relationship
                   JOIN memory_ledger_events AS event ON event.event_id = (
                       SELECT MAX(latest.event_id) FROM memory_ledger_events AS latest
                       WHERE latest.relationship_id = relationship.relationship_id
                   )
                   WHERE relationship.relationship_id = ?""",
                (relationship_id,),
            ).fetchone()
        if row is None:  # pragma: no cover - guarded by insert
            raise RuntimeError("reference binding did not persist")
        if row["metadata"] != encoded_metadata:
            raise ValueError("relationship metadata is immutable")
        return self._reference_from_row(row, row["status"])

    def set_relationship_status(
        self,
        user_id: str,
        relationship_id: str,
        status: str,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> RepresentationBinding:
        _require_match(user_id, _USER_ID_RE, "user_id")
        _require_match(relationship_id, _RELATIONSHIP_ID_RE, "relationship_id")
        if status not in _STATUSES:
            raise ValueError("status must be active, superseded, or removed")
        encoded_metadata = _encode_metadata(metadata)
        with self._lock, self._connection:
            row = self._connection.execute(
                """SELECT relationship.*, event.status
                   FROM representation_bindings AS relationship
                   JOIN memory_ledger_events AS event ON event.event_id = (
                       SELECT MAX(latest.event_id) FROM memory_ledger_events AS latest
                       WHERE latest.relationship_id = relationship.relationship_id
                   )
                   WHERE relationship.relationship_id = ?""",
                (relationship_id,),
            ).fetchone()
            if row is None:
                raise KeyError("unknown relationship")
            if row["user_id"] != user_id:
                raise PermissionError("relationship belongs to another user")
            if row["status"] == status:
                return self._reference_from_row(row, status)
            self._connection.execute(
                """INSERT INTO memory_ledger_events
                   (relationship_id, evidence_id, user_id, event_type, status, metadata)
                   VALUES (?, ?, ?, 'status_changed', ?, ?)""",
                (relationship_id, row["evidence_id"], user_id, status, encoded_metadata),
            )
        return self._reference_from_row(row, status)

    def list_references(self, user_id: str, evidence_id: str) -> list[RepresentationBinding]:
        _require_match(user_id, _USER_ID_RE, "user_id")
        _require_match(evidence_id, _EVIDENCE_ID_RE, "evidence_id")
        self._require_evidence_owner(user_id, evidence_id)
        with self._lock:
            rows = self._connection.execute(
                """SELECT relationship.*, event.status
                   FROM representation_bindings AS relationship
                   JOIN memory_ledger_events AS event ON event.event_id = (
                       SELECT MAX(latest.event_id) FROM memory_ledger_events AS latest
                       WHERE latest.relationship_id = relationship.relationship_id
                   )
                   WHERE relationship.user_id = ? AND relationship.evidence_id = ?
                   ORDER BY relationship.created_at, relationship.relationship_id""",
                (user_id, evidence_id),
            ).fetchall()
        return [self._reference_from_row(row, row["status"]) for row in rows]

    def resolve_reference(
        self, user_id: str, representation: str, reference_id: str
    ) -> list[EvidenceBinding]:
        _require_match(user_id, _USER_ID_RE, "user_id")
        if representation not in _REPRESENTATIONS:
            raise ValueError("unsupported representation")
        with self._lock:
            ownership = self._connection.execute(
                """SELECT user_id FROM representation_bindings
                   WHERE representation = ? AND reference_id = ?""",
                (representation, reference_id),
            ).fetchall()
            if ownership and not any(row["user_id"] == user_id for row in ownership):
                raise PermissionError("reference belongs to another user")
            rows = self._connection.execute(
                """SELECT evidence.* FROM evidence_bindings AS evidence
                   JOIN representation_bindings AS relationship
                     ON relationship.evidence_id = evidence.evidence_id
                   JOIN memory_ledger_events AS event ON event.event_id = (
                       SELECT MAX(latest.event_id) FROM memory_ledger_events AS latest
                       WHERE latest.relationship_id = relationship.relationship_id
                   )
                   WHERE relationship.user_id = ? AND relationship.representation = ?
                     AND relationship.reference_id = ? AND event.status = 'active'
                   ORDER BY evidence.created_at, evidence.evidence_id""",
                (user_id, representation, reference_id),
            ).fetchall()
        return [self._evidence_from_row(row) for row in rows]

    def list_events(self, user_id: str, evidence_id: str) -> list[LedgerEvent]:
        _require_match(user_id, _USER_ID_RE, "user_id")
        _require_match(evidence_id, _EVIDENCE_ID_RE, "evidence_id")
        self._require_evidence_owner(user_id, evidence_id)
        with self._lock:
            rows = self._connection.execute(
                """SELECT * FROM memory_ledger_events
                   WHERE user_id = ? AND evidence_id = ? ORDER BY event_id""",
                (user_id, evidence_id),
            ).fetchall()
        return [
            LedgerEvent(
                event_id=row["event_id"],
                relationship_id=row["relationship_id"],
                evidence_id=row["evidence_id"],
                user_id=row["user_id"],
                event_type=row["event_type"],
                status=row["status"],
                metadata=json.loads(row["metadata"]),
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def append_evidence_event(
        self,
        user_id: str,
        evidence_id: str,
        event_type: str,
        *,
        status: str,
        metadata: dict[str, Any] | None = None,
    ) -> LedgerEvent:
        """Append one idempotent evidence-level lifecycle event."""
        _require_match(user_id, _USER_ID_RE, "user_id")
        _require_match(evidence_id, _EVIDENCE_ID_RE, "evidence_id")
        if not isinstance(event_type, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", event_type):
            raise ValueError("invalid event_type")
        if status not in _STATUSES:
            raise ValueError("status must be active, superseded, or removed")
        encoded_metadata = _encode_metadata(metadata)
        self._require_evidence_owner(user_id, evidence_id)
        with self._lock, self._connection:
            row = self._connection.execute(
                """SELECT * FROM memory_ledger_events
                   WHERE relationship_id IS NULL AND evidence_id=? AND user_id=?
                     AND event_type=? AND status=? AND metadata=?
                   ORDER BY event_id LIMIT 1""",
                (evidence_id, user_id, event_type, status, encoded_metadata),
            ).fetchone()
            if row is None:
                cursor = self._connection.execute(
                    """INSERT INTO memory_ledger_events
                       (relationship_id, evidence_id, user_id, event_type, status, metadata)
                       VALUES (NULL, ?, ?, ?, ?, ?)""",
                    (evidence_id, user_id, event_type, status, encoded_metadata),
                )
                row = self._connection.execute(
                    "SELECT * FROM memory_ledger_events WHERE event_id=?",
                    (cursor.lastrowid,),
                ).fetchone()
        if row is None:  # pragma: no cover - guarded by insert/read
            raise RuntimeError("evidence event did not persist")
        return LedgerEvent(
            event_id=row["event_id"],
            relationship_id=row["relationship_id"],
            evidence_id=row["evidence_id"],
            user_id=row["user_id"],
            event_type=row["event_type"],
            status=row["status"],
            metadata=json.loads(row["metadata"]),
            created_at=row["created_at"],
        )

    def _require_evidence_owner(self, user_id: str, evidence_id: str) -> None:
        with self._lock:
            row = self._connection.execute(
                "SELECT user_id FROM evidence_bindings WHERE evidence_id = ?", (evidence_id,)
            ).fetchone()
        if row is None:
            raise KeyError("unknown evidence")
        if row["user_id"] != user_id:
            raise PermissionError("evidence belongs to another user")

    @staticmethod
    def _evidence_from_row(row: sqlite3.Row) -> EvidenceBinding:
        return EvidenceBinding(
            evidence_id=row["evidence_id"],
            user_id=row["user_id"],
            document_id=row["document_id"],
            observation_id=row["observation_id"],
            metadata=json.loads(row["metadata"]),
            created_at=row["created_at"],
        )

    @staticmethod
    def _reference_from_row(row: sqlite3.Row, status: str) -> RepresentationBinding:
        return RepresentationBinding(
            relationship_id=row["relationship_id"],
            evidence_id=row["evidence_id"],
            user_id=row["user_id"],
            representation=row["representation"],
            reference_id=row["reference_id"],
            status=status,
            metadata=json.loads(row["metadata"]),
            created_at=row["created_at"],
        )
