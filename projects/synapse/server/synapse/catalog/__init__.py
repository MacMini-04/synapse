"""Durable, source-preserving document catalog for Synapse.

The catalog inventories source systems without moving or renaming originals. It
mints stable document IDs, records provenance, supports resumable scans, and can
emit Karpathy-style wiki source cards for downstream librarian workers.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import sqlite3
import stat
import time
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any, Self

import yaml

SCHEMA_VERSION = "1.0"
_CHUNK_BYTES = 1024 * 1024


class HashMode(str, Enum):
    NONE = "none"
    QUICK = "quick"
    FULL = "full"


@dataclass(frozen=True)
class SourceItem:
    source_system: str
    source_key: str
    source_uri: str
    original_name: str
    size_bytes: int
    modified_ns: int
    mime_type: str | None = None
    sha256: str | None = None
    quick_fingerprint: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DocumentRecord:
    schema_version: str
    document_id: str
    wiki_id: str
    source_system: str
    source_key: str
    source_uri: str
    original_name: str
    size_bytes: int
    modified_ns: int
    mime_type: str | None
    sha256: str | None
    quick_fingerprint: str | None
    duplicate_group: str | None
    proposed_name: str | None
    rename_status: str
    ingest_status: str
    metadata: dict[str, Any]
    first_seen_at: float
    last_seen_at: float


@dataclass(frozen=True, slots=True)
class ObservationEntry:
    observation_id: str
    record: DocumentRecord


@dataclass(frozen=True, slots=True)
class CatalogUpsertResult:
    entry: ObservationEntry
    status: str


@dataclass(frozen=True)
class InventoryResult:
    run_id: str
    discovered: int = 0
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    missing: int = 0
    skipped_symlinks: int = 0
    errors: tuple[str, ...] = ()


def mint_document_id(source_system: str, source_key: str, wiki_id: str = "global") -> str:
    """Mint a deterministic, wiki-isolated ID without exposing the locator."""
    namespace = source_system.strip().casefold()
    locator = source_key.strip()
    wiki = wiki_id.strip().casefold()
    if not namespace or not locator or not wiki:
        raise ValueError("source_system, source_key, and wiki_id are required")
    digest = hashlib.sha256(f"{wiki}\0{namespace}\0{locator}".encode()).hexdigest()
    return f"doc_{digest[:26]}"


def _full_hash(path: Path) -> str:
    digest = hashlib.sha256()
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise OSError(f"not a regular file: {path}")
    with os.fdopen(descriptor, "rb") as handle:
        while chunk := handle.read(_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def _quick_hash(path: Path, size: int) -> str:
    digest = hashlib.sha256()
    digest.update(str(size).encode("ascii"))
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise OSError(f"not a regular file: {path}")
    with os.fdopen(descriptor, "rb") as handle:
        digest.update(handle.read(_CHUNK_BYTES))
        if size > _CHUNK_BYTES:
            handle.seek(max(0, size - _CHUNK_BYTES))
            digest.update(handle.read(_CHUNK_BYTES))
    return digest.hexdigest()


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(content, encoding="utf-8")
    os.replace(temporary, path)


def _immutable_write(path: Path, content: str) -> None:
    if path.exists():
        if path.read_text(encoding="utf-8") != content:
            raise RuntimeError(f"immutable wiki source card drift: {path}")
        return
    _atomic_write(path, content)


def _observation_id(record: DocumentRecord) -> str:
    """Identify one immutable observation, not merely its byte content."""
    snapshot = {
        "document_id": record.document_id,
        "source_system": record.source_system,
        "source_key": record.source_key,
        "source_uri": record.source_uri,
        "original_name": record.original_name,
        "size_bytes": record.size_bytes,
        "modified_ns": record.modified_ns,
        "mime_type": record.mime_type,
        "sha256": record.sha256,
        "quick_fingerprint": record.quick_fingerprint,
        "metadata": record.metadata,
    }
    encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"obs_{hashlib.sha256(encoded).hexdigest()[:26]}"


class DocumentCatalog:
    """SQLite-backed inventory ledger. Source files are read-only inputs."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._conn: sqlite3.Connection | None = None

    @property
    def conn(self) -> sqlite3.Connection:
        """Open catalog storage on first use so validation can precede writes."""
        if self._conn is None:
            self._conn = self._connect()
        return self._conn

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS documents (
              document_id TEXT PRIMARY KEY,
              schema_version TEXT NOT NULL,
              wiki_id TEXT NOT NULL,
              source_system TEXT NOT NULL,
              source_key TEXT NOT NULL,
              source_uri TEXT NOT NULL,
              original_name TEXT NOT NULL,
              size_bytes INTEGER NOT NULL,
              modified_ns INTEGER NOT NULL,
              mime_type TEXT,
              sha256 TEXT,
              quick_fingerprint TEXT,
              duplicate_group TEXT,
              proposed_name TEXT,
              rename_status TEXT NOT NULL DEFAULT 'not_proposed',
              ingest_status TEXT NOT NULL DEFAULT 'inventoried',
              metadata TEXT NOT NULL DEFAULT '{}',
              first_seen_at REAL NOT NULL,
              last_seen_at REAL NOT NULL,
              UNIQUE (wiki_id, source_system, source_key)
            );
            CREATE INDEX IF NOT EXISTS idx_documents_source
              ON documents (wiki_id, source_system, source_key);
            CREATE INDEX IF NOT EXISTS idx_documents_sha256 ON documents (sha256);
            CREATE INDEX IF NOT EXISTS idx_documents_quick ON documents (quick_fingerprint);
            CREATE TABLE IF NOT EXISTS inventory_runs (
              run_id TEXT PRIMARY KEY,
              wiki_id TEXT NOT NULL,
              source_system TEXT NOT NULL,
              source_root TEXT NOT NULL,
              hash_mode TEXT NOT NULL,
              started_at REAL NOT NULL,
              completed_at REAL,
              summary TEXT
            );
            CREATE TABLE IF NOT EXISTS document_events (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              document_id TEXT NOT NULL,
              event_type TEXT NOT NULL,
              detail TEXT NOT NULL DEFAULT '{}',
              created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS document_observations (
              observation_id TEXT PRIMARY KEY,
              document_id TEXT NOT NULL,
              wiki_id TEXT NOT NULL,
              snapshot TEXT NOT NULL,
              observed_at REAL NOT NULL,
              UNIQUE (document_id, observation_id)
            );
            CREATE INDEX IF NOT EXISTS idx_observations_document
              ON document_observations (document_id, observed_at);
            CREATE INDEX IF NOT EXISTS idx_observations_wiki
              ON document_observations (wiki_id, observed_at);
            """
        )
        rows = conn.execute("SELECT * FROM documents").fetchall()
        for row in rows:
            record = self._row(row)
            observation_id = _observation_id(record)
            conn.execute(
                "INSERT OR IGNORE INTO document_observations "
                "(observation_id, document_id, wiki_id, snapshot, observed_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    observation_id,
                    record.document_id,
                    record.wiki_id,
                    json.dumps(asdict(record), sort_keys=True),
                    record.last_seen_at,
                ),
            )
        conn.commit()
        return conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    @staticmethod
    def _row(row: sqlite3.Row) -> DocumentRecord:
        data = dict(row)
        data["metadata"] = json.loads(data.get("metadata") or "{}")
        return DocumentRecord(**data)

    def get(self, document_id: str) -> DocumentRecord | None:
        row = self.conn.execute(
            "SELECT * FROM documents WHERE document_id=?", (document_id,)
        ).fetchone()
        return self._row(row) if row else None

    def _get_by_source(self, wiki_id: str, item: SourceItem) -> DocumentRecord | None:
        row = self.conn.execute(
            "SELECT * FROM documents WHERE wiki_id=? AND source_system=? AND source_key=?",
            (wiki_id, item.source_system, item.source_key),
        ).fetchone()
        return self._row(row) if row else None

    def get_by_source(
        self, wiki_id: str, source_system: str, source_key: str
    ) -> DocumentRecord | None:
        """Resolve a source occurrence through the catalog's canonical identity rules."""
        row = self.conn.execute(
            "SELECT * FROM documents WHERE wiki_id=? AND source_system=? AND source_key=?",
            (wiki_id.strip().casefold(), source_system.strip().casefold(), source_key.strip()),
        ).fetchone()
        return self._row(row) if row else None

    @staticmethod
    def _matches(record: DocumentRecord, item: SourceItem) -> bool:
        return (
            record.source_uri == item.source_uri
            and record.original_name == item.original_name
            and record.size_bytes == item.size_bytes
            and record.modified_ns == item.modified_ns
            and record.mime_type == item.mime_type
            and record.sha256 == item.sha256
            and record.quick_fingerprint == item.quick_fingerprint
            and record.metadata == item.metadata
        )

    def _upsert(self, wiki_id: str, item: SourceItem) -> tuple[DocumentRecord, str]:
        wiki_id = wiki_id.strip().casefold()
        item = replace(
            item,
            source_system=item.source_system.strip().casefold(),
            source_key=item.source_key.strip(),
            source_uri=item.source_uri.strip(),
        )
        existing = self._get_by_source(wiki_id, item)
        same_metadata_version = bool(
            existing
            and existing.size_bytes == item.size_bytes
            and existing.modified_ns == item.modified_ns
            and existing.metadata == item.metadata
        )
        if item.sha256 is not None:
            same_version = bool(
                same_metadata_version and existing and existing.sha256 == item.sha256
            )
        elif item.quick_fingerprint is not None:
            same_version = bool(
                same_metadata_version
                and existing
                and existing.quick_fingerprint == item.quick_fingerprint
            )
        else:
            same_version = same_metadata_version
        if same_version and existing is not None:
            item = replace(
                item,
                sha256=item.sha256 or existing.sha256,
                quick_fingerprint=item.quick_fingerprint or existing.quick_fingerprint,
            )
        now = time.time()
        document_id = mint_document_id(item.source_system, item.source_key, wiki_id)
        duplicate_group = item.sha256 or (
            f"quick:{item.quick_fingerprint}" if item.quick_fingerprint else None
        )
        if existing and existing.ingest_status == "inventoried" and self._matches(existing, item):
            return existing, "unchanged"

        if existing:
            self.conn.execute(
                """
                UPDATE documents SET source_uri=?, original_name=?, size_bytes=?, modified_ns=?,
                  mime_type=?, sha256=?, quick_fingerprint=?, duplicate_group=?, metadata=?,
                  last_seen_at=?, ingest_status='inventoried'
                WHERE document_id=?
                """,
                (
                    item.source_uri,
                    item.original_name,
                    item.size_bytes,
                    item.modified_ns,
                    item.mime_type,
                    item.sha256,
                    item.quick_fingerprint,
                    duplicate_group,
                    json.dumps(item.metadata, sort_keys=True),
                    now,
                    existing.document_id,
                ),
            )
            status = "updated"
            document_id = existing.document_id
        else:
            self.conn.execute(
                """
                INSERT INTO documents (
                  document_id, schema_version, wiki_id, source_system, source_key, source_uri,
                  original_name, size_bytes, modified_ns, mime_type, sha256, quick_fingerprint,
                  duplicate_group, proposed_name, rename_status, ingest_status, metadata,
                  first_seen_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL,
                          'not_proposed', 'inventoried', ?, ?, ?)
                """,
                (
                    document_id,
                    SCHEMA_VERSION,
                    wiki_id,
                    item.source_system,
                    item.source_key,
                    item.source_uri,
                    item.original_name,
                    item.size_bytes,
                    item.modified_ns,
                    item.mime_type,
                    item.sha256,
                    item.quick_fingerprint,
                    duplicate_group,
                    json.dumps(item.metadata, sort_keys=True),
                    now,
                    now,
                ),
            )
            status = "created"
        record = self.get(document_id)
        if record is None:  # pragma: no cover - guarded by the preceding write
            raise RuntimeError(f"catalog write lost document {document_id}")
        observation_id = _observation_id(record)
        self.conn.execute(
            "INSERT OR IGNORE INTO document_observations "
            "(observation_id, document_id, wiki_id, snapshot, observed_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                observation_id,
                document_id,
                wiki_id,
                json.dumps(asdict(record), sort_keys=True),
                now,
            ),
        )
        self.conn.execute(
            "INSERT INTO document_events (document_id, event_type, detail, created_at) "
            "VALUES (?, ?, ?, ?)",
            (document_id, f"inventory_{status}", "{}", now),
        )
        self.conn.commit()
        return record, status

    def upsert_observation(self, wiki_id: str, item: SourceItem) -> CatalogUpsertResult:
        """Catalog one source version and return its immutable observation identity."""
        record, status = self._upsert(wiki_id, item)
        return CatalogUpsertResult(ObservationEntry(_observation_id(record), record), status)

    def upsert(self, wiki_id: str, item: SourceItem) -> DocumentRecord:
        return self.upsert_observation(wiki_id, item).entry.record

    def _mark_missing(self, records: Iterable[DocumentRecord], seen: set[str], now: float) -> int:
        missing = 0
        for record in records:
            if record.document_id in seen or record.ingest_status == "missing":
                continue
            self.conn.execute(
                "UPDATE documents SET ingest_status='missing' WHERE document_id=?",
                (record.document_id,),
            )
            self.conn.execute(
                "INSERT INTO document_events (document_id, event_type, detail, created_at) "
                "VALUES (?, 'inventory_missing', '{}', ?)",
                (record.document_id, now),
            )
            missing += 1
        if missing:
            self.conn.commit()
        return missing

    def mark_source_missing(
        self, wiki_id: str, source_system: str, source_key: str
    ) -> DocumentRecord | None:
        """Mark one known source missing without deleting its document or observations."""
        record = self.get_by_source(wiki_id, source_system, source_key)
        if record is None or record.ingest_status == "missing":
            return record
        self._mark_missing((record,), set(), time.time())
        return self.get(record.document_id)

    def propose_rename(
        self,
        document_id: str,
        proposed_name: str,
        *,
        rationale: str,
        confidence: str,
    ) -> DocumentRecord:
        """Record a reviewable proposal. This method never touches the source."""
        name = proposed_name.strip()
        if (
            not name
            or Path(name).name != name
            or "/" in name
            or "\\" in name
            or any(ord(character) < 32 for character in name)
        ):
            raise ValueError("proposed_name must be one plain filename")
        if confidence not in {"low", "medium", "high"}:
            raise ValueError("confidence must be low, medium, or high")
        if not rationale.strip():
            raise ValueError("rationale is required")
        if self.get(document_id) is None:
            raise KeyError(document_id)
        now = time.time()
        detail = {
            "proposed_name": name,
            "rationale": rationale.strip(),
            "confidence": confidence,
        }
        self.conn.execute(
            "UPDATE documents SET proposed_name=?, rename_status='proposed' WHERE document_id=?",
            (name, document_id),
        )
        self.conn.execute(
            "INSERT INTO document_events (document_id, event_type, detail, created_at) "
            "VALUES (?, 'rename_proposed', ?, ?)",
            (document_id, json.dumps(detail, sort_keys=True), now),
        )
        self.conn.commit()
        return self.get(document_id)  # type: ignore[return-value]

    def list_events(self, document_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT event_type, detail, created_at FROM document_events "
            "WHERE document_id=? ORDER BY id",
            (document_id,),
        ).fetchall()
        return [
            {
                "event_type": row["event_type"],
                "detail": json.loads(row["detail"] or "{}"),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def count_documents(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])

    def list_documents(self, wiki_id: str | None = None) -> list[DocumentRecord]:
        if wiki_id:
            wiki_id = wiki_id.strip().casefold()
            rows = self.conn.execute(
                "SELECT * FROM documents WHERE wiki_id=? ORDER BY document_id", (wiki_id,)
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM documents ORDER BY document_id").fetchall()
        return [self._row(row) for row in rows]

    def list_observations(
        self,
        document_id: str | None = None,
        *,
        wiki_id: str | None = None,
    ) -> list[DocumentRecord]:
        """Return immutable source snapshots in deterministic observation order."""
        clauses: list[str] = []
        values: list[str] = []
        if document_id is not None:
            clauses.append("document_id=?")
            values.append(document_id)
        if wiki_id is not None:
            clauses.append("wiki_id=?")
            values.append(wiki_id.strip().casefold())
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            "SELECT snapshot FROM document_observations"
            + where
            + " ORDER BY observed_at, observation_id",
            tuple(values),
        ).fetchall()
        return [DocumentRecord(**json.loads(row["snapshot"])) for row in rows]

    def list_observation_entries(
        self,
        document_id: str | None = None,
        *,
        wiki_id: str | None = None,
    ) -> list[ObservationEntry]:
        """Return public observation IDs paired with immutable source snapshots."""
        clauses: list[str] = []
        values: list[str] = []
        if document_id is not None:
            clauses.append("document_id=?")
            values.append(document_id)
        if wiki_id is not None:
            clauses.append("wiki_id=?")
            values.append(wiki_id.strip().casefold())
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            "SELECT observation_id, snapshot FROM document_observations"
            + where
            + " ORDER BY observed_at, observation_id",
            tuple(values),
        ).fetchall()
        return [
            ObservationEntry(
                observation_id=row["observation_id"],
                record=DocumentRecord(**json.loads(row["snapshot"])),
            )
            for row in rows
        ]

    def inventory_local(
        self,
        root: str | Path,
        *,
        wiki_id: str,
        hash_mode: HashMode = HashMode.NONE,
        source_authority: str | None = None,
    ) -> InventoryResult:
        root_path = Path(root).expanduser().resolve()
        if not root_path.is_dir():
            raise ValueError(f"inventory root is not a directory: {root_path}")
        catalog_path = self.path.expanduser().resolve()
        if catalog_path == root_path or root_path in catalog_path.parents:
            raise ValueError("catalog path must be outside the source root")
        authority = source_authority or root_path.as_uri()
        scope_records = [
            record
            for record in self.list_documents(wiki_id)
            if record.source_system == "local" and record.metadata.get("authority") == authority
        ]
        started = time.time()
        run_key = f"{wiki_id}\0{authority}\0{started}".encode()
        run_id = f"run_{hashlib.sha256(run_key).hexdigest()[:20]}"
        self.conn.execute(
            "INSERT INTO inventory_runs VALUES (?, ?, 'local', ?, ?, ?, NULL, NULL)",
            (run_id, wiki_id, str(root_path), hash_mode.value, started),
        )
        self.conn.commit()

        discovered = created = updated = unchanged = missing = skipped = 0
        seen: set[str] = set()
        errors: list[str] = []
        stack = [root_path]
        while stack:
            directory = stack.pop()
            try:
                entries = sorted(os.scandir(directory), key=lambda entry: entry.name.casefold())
            except OSError as exc:
                errors.append(f"{directory}: {exc}")
                continue
            for entry in entries:
                path = Path(entry.path)
                try:
                    if entry.is_symlink():
                        skipped += 1
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(path)
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    stat_result = entry.stat(follow_symlinks=False)
                    discovered += 1
                    sha256 = None
                    quick = None
                    if hash_mode is HashMode.FULL:
                        sha256 = _full_hash(path)
                        quick = _quick_hash(path, stat_result.st_size)
                    elif hash_mode is HashMode.QUICK:
                        quick = _quick_hash(path, stat_result.st_size)
                    if hash_mode is not HashMode.NONE:
                        after_hash = path.stat(follow_symlinks=False)
                        identity_before = (
                            stat_result.st_dev,
                            stat_result.st_ino,
                            stat_result.st_size,
                            stat_result.st_mtime_ns,
                        )
                        identity_after = (
                            after_hash.st_dev,
                            after_hash.st_ino,
                            after_hash.st_size,
                            after_hash.st_mtime_ns,
                        )
                        if not stat.S_ISREG(after_hash.st_mode) or identity_before != identity_after:
                            raise OSError(f"file changed while hashing: {path}")
                    relative = path.relative_to(root_path).as_posix()
                    item = SourceItem(
                        source_system="local",
                        source_key=f"{authority}/{relative}",
                        source_uri=path.as_uri(),
                        original_name=path.name,
                        size_bytes=stat_result.st_size,
                        modified_ns=stat_result.st_mtime_ns,
                        mime_type=mimetypes.guess_type(path.name)[0],
                        sha256=sha256,
                        quick_fingerprint=quick,
                        metadata={"relative_path": relative, "authority": authority},
                    )
                    record, status = self._upsert(wiki_id, item)
                    seen.add(record.document_id)
                    if status == "created":
                        created += 1
                    elif status == "updated":
                        updated += 1
                    else:
                        unchanged += 1
                except OSError as exc:
                    errors.append(f"{path}: {exc}")
        if not errors:
            missing = self._mark_missing(scope_records, seen, time.time())
        summary = {
            "discovered": discovered,
            "created": created,
            "updated": updated,
            "unchanged": unchanged,
            "missing": missing,
            "skipped_symlinks": skipped,
            "errors": errors,
        }
        self.conn.execute(
            "UPDATE inventory_runs SET completed_at=?, summary=? WHERE run_id=?",
            (time.time(), json.dumps(summary, sort_keys=True), run_id),
        )
        self.conn.commit()
        return InventoryResult(
            run_id=run_id,
            discovered=discovered,
            created=created,
            updated=updated,
            unchanged=unchanged,
            missing=missing,
            skipped_symlinks=skipped,
            errors=tuple(errors),
        )

    def export_manifest(self, path: str | Path, wiki_id: str | None = None) -> Path:
        destination = Path(path)
        lines = [json.dumps(asdict(record), sort_keys=True) for record in self.list_documents(wiki_id)]
        _atomic_write(destination, "\n".join(lines) + ("\n" if lines else ""))
        return destination


def _frontmatter(data: dict[str, Any], body: str) -> str:
    return "---\n" + yaml.safe_dump(data, sort_keys=False, allow_unicode=True) + "---\n\n" + body


def emit_wiki_scaffold(
    root: str | Path,
    records: Iterable[DocumentRecord],
    *,
    domain: str,
) -> list[Path]:
    """Emit source cards and a minimal Karpathy-style wiki navigation layer."""
    wiki = Path(root)
    wiki.mkdir(parents=True, exist_ok=True)
    records = sorted(records, key=lambda record: record.document_id)
    written: list[Path] = []

    schema = wiki / "SCHEMA.md"
    schema_text = f"""# Wiki Schema

## Domain
{domain}

## Safety invariants
- Original sources are immutable and remain in their source system.
- `raw/sources/` contains provenance cards, not copied originals.
- Rename and move operations are proposals until separately approved.
- Every derived page cites one or more `raw/sources/<document-id>` cards.
- Stable document IDs never derive from a proposed filename.

## Layers
- Layer 1: `raw/sources/` immutable source pointers and fingerprints.
- Layer 2: `entities/`, `concepts/`, `comparisons/`, and `queries/`.
- Layer 3: this schema and its controlled taxonomy.
"""
    _immutable_write(schema, schema_text)
    written.append(schema)

    cards: list[tuple[DocumentRecord, Path]] = []
    for record in records:
        observation_id = _observation_id(record)
        card = wiki / "raw" / "sources" / record.document_id / f"{observation_id}.md"
        data = {
            "document_id": record.document_id,
            "observation_id": observation_id,
            "schema_version": record.schema_version,
            "source_system": record.source_system,
            "source_key": record.source_key,
            "source_uri": record.source_uri,
            "original_name": record.original_name,
            "size_bytes": record.size_bytes,
            "modified_ns": record.modified_ns,
            "mime_type": record.mime_type or "",
            "sha256": record.sha256 or "",
            "quick_fingerprint": record.quick_fingerprint or "",
            "metadata": record.metadata,
            "immutable": True,
        }
        body = (
            f"# Source: {record.original_name}\n\n"
            "This is an immutable source pointer. The original remains unchanged in its "
            "source system. Derived knowledge pages must cite this card.\n"
        )
        _immutable_write(card, _frontmatter(data, body))
        written.append(card)
        cards.append((record, card))

    index = wiki / "index.md"
    rows = [
        f"- [[{card.relative_to(wiki).with_suffix('').as_posix()}|{record.original_name}]] — "
        f"{record.source_system} source ({record.size_bytes} bytes)"
        for record, card in cards
    ]
    start_marker = "<!-- synapse:raw-sources:start -->"
    end_marker = "<!-- synapse:raw-sources:end -->"
    managed = (
        f"{start_marker}\n"
        "## Raw Sources\n\n"
        + ("\n".join(rows) if rows else "_No sources inventoried._")
        + f"\n{end_marker}"
    )
    header = "# Wiki Index\n\n" f"> Domain: {domain} | Total source cards: {len(cards)}\n\n"
    if index.exists():
        existing_index = index.read_text(encoding="utf-8")
        if start_marker in existing_index and end_marker in existing_index:
            before, remainder = existing_index.split(start_marker, 1)
            _, after = remainder.split(end_marker, 1)
            before_lines = before.splitlines()
            before_lines = [
                f"> Domain: {domain} | Total source cards: {len(cards)}"
                if line.startswith("> Domain:")
                else line
                for line in before_lines
            ]
            index_text = "\n".join(before_lines).rstrip() + "\n\n" + managed + after
        elif "## Entities" in existing_index:
            prefix, suffix = existing_index.split("## Entities", 1)
            prefix_lines = [
                f"> Domain: {domain} | Total source cards: {len(cards)}"
                if line.startswith("> Domain:")
                else line
                for line in prefix.splitlines()
            ]
            index_text = (
                "\n".join(prefix_lines).rstrip()
                + "\n\n"
                + managed
                + "\n\n## Entities"
                + suffix
            )
        else:
            index_text = existing_index.rstrip() + "\n\n" + managed + "\n"
    else:
        index_text = (
            header
            + managed
            + "\n\n## Entities\n\n## Concepts\n\n## Comparisons\n\n## Queries\n"
        )
    _atomic_write(index, index_text)
    written.append(index)

    log = wiki / "log.md"
    if log.exists():
        log_text = log.read_text(encoding="utf-8")
    else:
        log_text = "# Wiki Log\n\n> Append-only record of catalog and synthesis actions.\n"
    timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    entry = (
        f"\n## [{timestamp}] catalog | {len(cards)} source cards emitted\n"
        "- Originals were not moved, renamed, or copied.\n"
    )
    _atomic_write(log, log_text.rstrip() + "\n" + entry)
    written.append(log)
    return written


__all__ = [
    "SCHEMA_VERSION",
    "CatalogUpsertResult",
    "DocumentCatalog",
    "DocumentRecord",
    "HashMode",
    "InventoryResult",
    "ObservationEntry",
    "SourceItem",
    "emit_wiki_scaffold",
    "mint_document_id",
]
