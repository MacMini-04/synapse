"""Durable source minting and asynchronous projection outbox.

The coordinator owns no source-system, model, MemPalace, or wiki filesystem writes.
Its synchronous boundary ends after catalog identity, evidence identity, and durable
projection jobs exist. Injected ports are invoked only by the retryable outbox runner.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol

from .catalog import CatalogUpsertResult, DocumentCatalog, ObservationEntry, SourceItem
from .memory_ledger import EvidenceBinding, MemoryLedger

_PROJECTIONS = ("search_index", "mempalace", "wiki_source_card", "librarian")


@dataclass(frozen=True, slots=True)
class ExtractedContent:
    content: bytes
    media_type: str
    method: str
    coverage: str


@dataclass(frozen=True, slots=True)
class SourceProjection:
    user_id: str
    wiki_id: str
    evidence_id: str
    document_id: str
    observation_id: str
    source_url: str
    original_name: str
    media_type: str | None
    content: bytes | None
    extraction_method: str
    extraction_coverage: str


@dataclass(frozen=True, slots=True)
class ProjectionJob:
    job_id: str
    user_id: str
    evidence_id: str
    projection: str
    status: str
    attempts: int
    reference_id: str | None
    last_error: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class SourceMintingResult:
    status: str
    observation: ObservationEntry
    evidence: EvidenceBinding
    jobs: tuple[ProjectionJob, ...]
    durable: bool = True


class ContentReader(Protocol):
    def read(self, user_id: str, item: SourceItem, *, max_bytes: int) -> bytes | None: ...


class ContentExtractor(Protocol):
    def extract(self, item: SourceItem, content: bytes) -> ExtractedContent | None: ...


class ProjectionWritePort(Protocol):
    def write(self, projection: SourceProjection) -> str: ...


class SourceMintingCoordinator:
    """Mint canonical evidence and maintain an idempotent asynchronous outbox."""

    def __init__(
        self,
        catalog: DocumentCatalog,
        ledger: MemoryLedger,
        outbox_path: str | Path,
        *,
        search_index_writer: ProjectionWritePort,
        mempalace_filer: ProjectionWritePort,
        librarian: ProjectionWritePort,
        wiki_source_writer: ProjectionWritePort | None = None,
        content_reader: ContentReader | None = None,
        extractor: ContentExtractor | None = None,
        max_content_bytes: int = 4 * 1024 * 1024,
    ) -> None:
        if (
            isinstance(max_content_bytes, bool)
            or not isinstance(max_content_bytes, int)
            or max_content_bytes <= 0
        ):
            raise ValueError("max_content_bytes must be a positive integer")
        self._catalog = catalog
        self._ledger = ledger
        self._ports = {
            "search_index": search_index_writer,
            "mempalace": mempalace_filer,
            "librarian": librarian,
        }
        if wiki_source_writer is not None:
            self._ports["wiki_source_card"] = wiki_source_writer
        self._reader = content_reader
        self._extractor = extractor
        self._max_content_bytes = max_content_bytes
        self._connection = sqlite3.connect(str(outbox_path), check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._create_schema()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def _create_schema(self) -> None:
        with self._lock, self._connection:
            self._connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS source_projection_payloads (
                    evidence_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    wiki_id TEXT NOT NULL,
                    document_id TEXT NOT NULL,
                    observation_id TEXT NOT NULL,
                    source_url TEXT NOT NULL,
                    original_name TEXT NOT NULL,
                    media_type TEXT,
                    content BLOB,
                    extraction_method TEXT NOT NULL,
                    extraction_coverage TEXT NOT NULL,
                    record_snapshot TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS source_projection_jobs (
                    job_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    evidence_id TEXT NOT NULL REFERENCES source_projection_payloads(evidence_id),
                    projection TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    reference_id TEXT,
                    last_error TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_id, evidence_id, projection)
                );
                CREATE INDEX IF NOT EXISTS idx_source_projection_jobs_pending
                    ON source_projection_jobs(user_id, status, created_at, job_id);
                """
            )

    def mint(
        self,
        user_id: str,
        wiki_id: str,
        item: SourceItem,
        *,
        content: bytes | None = None,
    ) -> SourceMintingResult:
        if content is not None and not isinstance(content, bytes):
            raise TypeError("content must be bytes or None")
        if content is not None and len(content) > self._max_content_bytes:
            raise ValueError("content exceeds content limit")

        catalog_result = self._catalog.upsert_observation(wiki_id, item)
        entry = catalog_result.entry
        evidence = self._ledger.register_evidence(
            user_id,
            entry.record.document_id,
            entry.observation_id,
            metadata={"source": "catalog", "wiki": entry.record.wiki_id},
        )
        bounded = content if content is not None else self._read_content(user_id, item)
        projection = self._projection(user_id, wiki_id, item, entry, evidence, bounded)
        jobs = self._enqueue(projection, entry)
        return SourceMintingResult(catalog_result.status, entry, evidence, jobs)

    def _read_content(self, user_id: str, item: SourceItem) -> bytes | None:
        if self._reader is None:
            return None
        try:
            content = self._reader.read(user_id, item, max_bytes=self._max_content_bytes)
        except Exception:  # noqa: BLE001 - source is still durably mintable without bytes
            return None
        if content is None:
            return None
        if not isinstance(content, bytes):
            return None
        if len(content) > self._max_content_bytes:
            return None
        return content

    def _projection(
        self,
        user_id: str,
        wiki_id: str,
        item: SourceItem,
        entry: ObservationEntry,
        evidence: EvidenceBinding,
        content: bytes | None,
    ) -> SourceProjection:
        represented = content
        media_type = item.mime_type
        method = "unavailable"
        coverage = "none"
        if content is not None:
            method = "verbatim"
            coverage = "complete"
            if self._extractor is not None:
                try:
                    extracted = self._extractor.extract(item, content)
                except Exception:  # noqa: BLE001 - preserve the lossless representation
                    extracted = None
                if isinstance(extracted, ExtractedContent):
                    represented = extracted.content
                    media_type = extracted.media_type
                    method = extracted.method
                    coverage = extracted.coverage
        return SourceProjection(
            user_id=user_id,
            wiki_id=wiki_id.strip().casefold(),
            evidence_id=evidence.evidence_id,
            document_id=entry.record.document_id,
            observation_id=entry.observation_id,
            source_url=entry.record.source_uri,
            original_name=entry.record.original_name,
            media_type=media_type,
            content=represented,
            extraction_method=method,
            extraction_coverage=coverage,
        )

    def _enqueue(
        self, projection: SourceProjection, entry: ObservationEntry
    ) -> tuple[ProjectionJob, ...]:
        encoded_record = json.dumps(asdict(entry.record), sort_keys=True, separators=(",", ":"))
        with self._lock, self._connection:
            self._connection.execute(
                """INSERT OR IGNORE INTO source_projection_payloads
                   (evidence_id, user_id, wiki_id, document_id, observation_id, source_url,
                    original_name, media_type, content, extraction_method, extraction_coverage,
                    record_snapshot)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    projection.evidence_id,
                    projection.user_id,
                    projection.wiki_id,
                    projection.document_id,
                    projection.observation_id,
                    projection.source_url,
                    projection.original_name,
                    projection.media_type,
                    projection.content,
                    projection.extraction_method,
                    projection.extraction_coverage,
                    encoded_record,
                ),
            )
            stored = self._connection.execute(
                "SELECT * FROM source_projection_payloads WHERE evidence_id=?",
                (projection.evidence_id,),
            ).fetchone()
            if stored is None:  # pragma: no cover - guarded by insert
                raise RuntimeError("projection payload did not persist")
            expected = (
                projection.user_id,
                projection.wiki_id,
                projection.document_id,
                projection.observation_id,
                projection.source_url,
                projection.original_name,
                projection.media_type,
                projection.content,
                projection.extraction_method,
                projection.extraction_coverage,
                encoded_record,
            )
            actual = tuple(
                stored[name]
                for name in (
                    "user_id",
                    "wiki_id",
                    "document_id",
                    "observation_id",
                    "source_url",
                    "original_name",
                    "media_type",
                    "content",
                    "extraction_method",
                    "extraction_coverage",
                    "record_snapshot",
                )
            )
            if actual != expected:
                raise ValueError("immutable projection payload drift")
            for name in self._ports:
                job_id = self._job_id(projection.user_id, projection.evidence_id, name)
                self._connection.execute(
                    """INSERT OR IGNORE INTO source_projection_jobs
                       (job_id, user_id, evidence_id, projection) VALUES (?, ?, ?, ?)""",
                    (job_id, projection.user_id, projection.evidence_id, name),
                )
        return tuple(self._jobs_for_evidence(projection.user_id, projection.evidence_id))

    @staticmethod
    def _job_id(user_id: str, evidence_id: str, projection: str) -> str:
        digest = hashlib.sha256(f"{user_id}\0{evidence_id}\0{projection}".encode()).hexdigest()
        return f"prj_{digest[:26]}"

    def list_jobs(self, user_id: str) -> list[ProjectionJob]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM source_projection_jobs WHERE user_id=? ORDER BY created_at, job_id",
                (user_id,),
            ).fetchall()
        return [self._job(row) for row in rows]

    def _jobs_for_evidence(self, user_id: str, evidence_id: str) -> list[ProjectionJob]:
        with self._lock:
            rows = self._connection.execute(
                """SELECT * FROM source_projection_jobs
                   WHERE user_id=? AND evidence_id=? ORDER BY created_at, job_id""",
                (user_id, evidence_id),
            ).fetchall()
        return [self._job(row) for row in rows]

    def get_projection(self, user_id: str, job_id: str) -> SourceProjection:
        with self._lock:
            row = self._connection.execute(
                """SELECT payload.* FROM source_projection_payloads AS payload
                   JOIN source_projection_jobs AS job ON job.evidence_id=payload.evidence_id
                   WHERE job.user_id=? AND job.job_id=?""",
                (user_id, job_id),
            ).fetchone()
        if row is None:
            raise KeyError(job_id)
        return self._projection_from_row(row)

    def run_projection_jobs(self, user_id: str, *, limit: int = 100) -> list[ProjectionJob]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError("limit must be a positive integer")
        with self._lock:
            rows = self._connection.execute(
                """SELECT * FROM source_projection_jobs
                   WHERE user_id=? AND status IN ('pending', 'failed')
                   ORDER BY created_at, job_id LIMIT ?""",
                (user_id, limit),
            ).fetchall()
        completed: list[ProjectionJob] = []
        for row in rows:
            projection = self.get_projection(user_id, row["job_id"])
            port = self._ports[row["projection"]]
            try:
                reference_id = port.write(projection)
                if not isinstance(reference_id, str) or not reference_id:
                    raise ValueError("projection port must return a reference ID")
                if row["projection"] == "mempalace":
                    self._ledger.bind_reference(
                        user_id, projection.evidence_id, "mempalace_drawer", reference_id
                    )
                elif row["projection"] == "wiki_source_card":
                    self._ledger.bind_reference(
                        user_id, projection.evidence_id, "wiki_note", reference_id
                    )
            except Exception as exc:  # noqa: BLE001 - durable failed jobs are explicitly retryable
                self._finish_job(row["job_id"], "failed", None, str(exc)[:500])
            else:
                self._finish_job(row["job_id"], "completed", reference_id, None)
            completed.append(self._get_job(user_id, row["job_id"]))
        return completed

    def _finish_job(
        self, job_id: str, status: str, reference_id: str | None, last_error: str | None
    ) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                """UPDATE source_projection_jobs
                   SET status=?, attempts=attempts+1, reference_id=?, last_error=?,
                       updated_at=CURRENT_TIMESTAMP WHERE job_id=?""",
                (status, reference_id, last_error, job_id),
            )

    def _get_job(self, user_id: str, job_id: str) -> ProjectionJob:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM source_projection_jobs WHERE user_id=? AND job_id=?",
                (user_id, job_id),
            ).fetchone()
        if row is None:
            raise KeyError(job_id)
        return self._job(row)

    def mark_missing(
        self, user_id: str, wiki_id: str, source_system: str, source_key: str
    ):
        entries_record = self._catalog.get_by_source(wiki_id, source_system, source_key)
        if entries_record is None:
            return None
        entries = self._catalog.list_observation_entries(entries_record.document_id)
        missing = self._catalog.mark_source_missing(wiki_id, source_system, source_key)
        if entries:
            evidence = self._ledger.register_evidence(
                user_id,
                entries[-1].record.document_id,
                entries[-1].observation_id,
                metadata={"source": "catalog", "wiki": entries[-1].record.wiki_id},
            )
            self._ledger.append_evidence_event(
                user_id,
                evidence.evidence_id,
                "source_missing",
                status="removed",
                metadata={"wiki": entries[-1].record.wiki_id},
            )
        return missing

    @staticmethod
    def _projection_from_row(row: sqlite3.Row) -> SourceProjection:
        return SourceProjection(
            user_id=row["user_id"],
            wiki_id=row["wiki_id"],
            evidence_id=row["evidence_id"],
            document_id=row["document_id"],
            observation_id=row["observation_id"],
            source_url=row["source_url"],
            original_name=row["original_name"],
            media_type=row["media_type"],
            content=row["content"],
            extraction_method=row["extraction_method"],
            extraction_coverage=row["extraction_coverage"],
        )

    @staticmethod
    def _job(row: sqlite3.Row) -> ProjectionJob:
        return ProjectionJob(
            job_id=row["job_id"],
            user_id=row["user_id"],
            evidence_id=row["evidence_id"],
            projection=row["projection"],
            status=row["status"],
            attempts=row["attempts"],
            reference_id=row["reference_id"],
            last_error=row["last_error"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


__all__ = [
    "ContentExtractor",
    "ContentReader",
    "ExtractedContent",
    "ProjectionJob",
    "ProjectionWritePort",
    "SourceMintingCoordinator",
    "SourceMintingResult",
    "SourceProjection",
]
