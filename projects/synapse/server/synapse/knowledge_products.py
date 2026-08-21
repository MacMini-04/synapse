"""Persistent, user-scoped specifications for maintained knowledge products."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import secrets
import sqlite3
import threading
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

from synapse.tenancy import AccountStore

JsonValue = None | bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"]


@dataclass(frozen=True, slots=True)
class KnowledgeProduct:
    product_id: str
    owner_user_id: str
    destination_wiki_id: str
    request: str
    source_selectors: dict[str, JsonValue]
    desired_views: list[JsonValue]
    update_cadence: str
    citation_policy: str
    status: str
    revision: int
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class KnowledgeProductEvent:
    event_id: str
    product_id: str
    actor_user_id: str
    revision: int
    event_type: str
    occurred_at: str
    changes: dict[str, JsonValue]
    snapshot: KnowledgeProduct


class KnowledgeProductStore:
    """SQLite-backed specifications whose operations require the owning user ID."""

    def __init__(self, db_path: str | Path, accounts: AccountStore) -> None:
        self._accounts = accounts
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
                CREATE TABLE IF NOT EXISTS knowledge_products (
                    product_id TEXT PRIMARY KEY,
                    owner_user_id TEXT NOT NULL,
                    destination_wiki_id TEXT NOT NULL,
                    request TEXT NOT NULL,
                    source_selectors_json TEXT NOT NULL,
                    desired_views_json TEXT NOT NULL,
                    update_cadence TEXT NOT NULL,
                    citation_policy TEXT NOT NULL,
                    status TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(owner_user_id, destination_wiki_id)
                );
                CREATE INDEX IF NOT EXISTS idx_knowledge_products_owner
                    ON knowledge_products(owner_user_id, created_at, product_id);
                CREATE TRIGGER IF NOT EXISTS knowledge_products_immutable_identity
                BEFORE UPDATE OF product_id, owner_user_id, destination_wiki_id
                    ON knowledge_products
                BEGIN
                    SELECT RAISE(ABORT, 'knowledge product identity is immutable');
                END;
                CREATE TABLE IF NOT EXISTS knowledge_product_events (
                    event_id TEXT PRIMARY KEY,
                    product_id TEXT NOT NULL REFERENCES knowledge_products(product_id),
                    owner_user_id TEXT NOT NULL,
                    actor_user_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    event_type TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    changes_json TEXT NOT NULL,
                    snapshot_json TEXT NOT NULL,
                    UNIQUE(product_id, revision)
                );
                CREATE INDEX IF NOT EXISTS idx_knowledge_product_events_owner_product
                    ON knowledge_product_events(owner_user_id, product_id, revision);
                CREATE TRIGGER IF NOT EXISTS knowledge_product_events_no_update
                BEFORE UPDATE ON knowledge_product_events
                BEGIN
                    SELECT RAISE(ABORT, 'knowledge product events are append-only');
                END;
                CREATE TRIGGER IF NOT EXISTS knowledge_product_events_no_delete
                BEFORE DELETE ON knowledge_product_events
                BEGIN
                    SELECT RAISE(ABORT, 'knowledge product events are append-only');
                END;
                """
            )

    def create(
        self,
        owner_user_id: str,
        *,
        request: str,
        source_selectors: dict[str, JsonValue],
        desired_views: list[JsonValue],
        update_cadence: str,
        citation_policy: str,
    ) -> KnowledgeProduct:
        self._require_user(owner_user_id)
        _validate_source_selectors(source_selectors)
        source_selectors = _json_clone(source_selectors)
        if not isinstance(desired_views, list):
            raise TypeError("desired views must be a JSON array")
        desired_views = _json_clone(desired_views)
        product_id = f"kpr_{secrets.token_urlsafe(18)}"
        destination_wiki_id = _destination_wiki_id(owner_user_id, product_id)
        now = datetime.now(UTC).isoformat()
        product = KnowledgeProduct(
            product_id=product_id,
            owner_user_id=owner_user_id,
            destination_wiki_id=destination_wiki_id,
            request=request,
            source_selectors=source_selectors,
            desired_views=desired_views,
            update_cadence=update_cadence,
            citation_policy=citation_policy,
            status="active",
            revision=1,
            created_at=now,
            updated_at=now,
        )
        with self._lock, self._connection:
            self._connection.execute(
                """INSERT INTO knowledge_products (
                       product_id, owner_user_id, destination_wiki_id, request,
                       source_selectors_json, desired_views_json, update_cadence,
                       citation_policy, status, revision, created_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', 1, ?, ?)""",
                (
                    product_id,
                    owner_user_id,
                    destination_wiki_id,
                    request,
                    json.dumps(source_selectors),
                    json.dumps(desired_views),
                    update_cadence,
                    citation_policy,
                    now,
                    now,
                ),
            )
            self._append_event(product, "created", _specification_fields(product))
        return product

    def get(self, owner_user_id: str, product_id: str) -> KnowledgeProduct:
        self._require_user(owner_user_id)
        with self._lock:
            row = self._connection.execute(
                """SELECT * FROM knowledge_products
                   WHERE owner_user_id = ? AND product_id = ?""",
                (owner_user_id, product_id),
            ).fetchone()
        if row is None:
            raise KeyError("knowledge product not found")
        return _product_from_row(row)

    def list(self, owner_user_id: str) -> list[KnowledgeProduct]:
        self._require_user(owner_user_id)
        with self._lock:
            rows = self._connection.execute(
                """SELECT * FROM knowledge_products WHERE owner_user_id = ?
                   ORDER BY created_at, product_id""",
                (owner_user_id,),
            ).fetchall()
        return [_product_from_row(row) for row in rows]

    def update(
        self,
        owner_user_id: str,
        product_id: str,
        *,
        request: str | None = None,
        source_selectors: dict[str, JsonValue] | None = None,
        desired_views: list[JsonValue] | None = None,
        update_cadence: str | None = None,
        citation_policy: str | None = None,
    ) -> KnowledgeProduct:
        current = self.get(owner_user_id, product_id)
        if current.status != "active":
            raise ValueError("cancelled knowledge products cannot be updated")
        if source_selectors is not None:
            _validate_source_selectors(source_selectors)
            source_selectors = _json_clone(source_selectors)
        if desired_views is not None:
            if not isinstance(desired_views, list):
                raise TypeError("desired views must be a JSON array")
            desired_views = _json_clone(desired_views)

        changes: dict[str, JsonValue] = {}
        supplied = {
            "request": request,
            "source_selectors": source_selectors,
            "desired_views": desired_views,
            "update_cadence": update_cadence,
            "citation_policy": citation_policy,
        }
        for name, value in supplied.items():
            if value is not None and value != getattr(current, name):
                changes[name] = value  # type: ignore[assignment]
        if not changes:
            return current

        values = _specification_fields(current)
        values.update(changes)
        now = datetime.now(UTC).isoformat()
        updated = KnowledgeProduct(
            product_id=current.product_id,
            owner_user_id=current.owner_user_id,
            destination_wiki_id=current.destination_wiki_id,
            request=values["request"],  # type: ignore[arg-type]
            source_selectors=values["source_selectors"],  # type: ignore[arg-type]
            desired_views=values["desired_views"],  # type: ignore[arg-type]
            update_cadence=values["update_cadence"],  # type: ignore[arg-type]
            citation_policy=values["citation_policy"],  # type: ignore[arg-type]
            status=current.status,
            revision=current.revision + 1,
            created_at=current.created_at,
            updated_at=now,
        )
        with self._lock, self._connection:
            cursor = self._connection.execute(
                """UPDATE knowledge_products SET
                       request = ?, source_selectors_json = ?, desired_views_json = ?,
                       update_cadence = ?, citation_policy = ?, revision = ?, updated_at = ?
                   WHERE owner_user_id = ? AND product_id = ? AND revision = ? AND status = 'active'""",
                (
                    updated.request,
                    json.dumps(updated.source_selectors),
                    json.dumps(updated.desired_views),
                    updated.update_cadence,
                    updated.citation_policy,
                    updated.revision,
                    updated.updated_at,
                    owner_user_id,
                    product_id,
                    current.revision,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("knowledge product changed concurrently")
            self._append_event(updated, "updated", changes)
        return updated

    def cancel(self, owner_user_id: str, product_id: str) -> KnowledgeProduct:
        current = self.get(owner_user_id, product_id)
        if current.status == "cancelled":
            return current
        now = datetime.now(UTC).isoformat()
        cancelled = KnowledgeProduct(
            product_id=current.product_id,
            owner_user_id=current.owner_user_id,
            destination_wiki_id=current.destination_wiki_id,
            request=current.request,
            source_selectors=current.source_selectors,
            desired_views=current.desired_views,
            update_cadence=current.update_cadence,
            citation_policy=current.citation_policy,
            status="cancelled",
            revision=current.revision + 1,
            created_at=current.created_at,
            updated_at=now,
        )
        with self._lock, self._connection:
            cursor = self._connection.execute(
                """UPDATE knowledge_products SET status = 'cancelled', revision = ?, updated_at = ?
                   WHERE owner_user_id = ? AND product_id = ? AND revision = ? AND status = 'active'""",
                (cancelled.revision, now, owner_user_id, product_id, current.revision),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("knowledge product changed concurrently")
            self._append_event(cancelled, "cancelled", {"status": "cancelled"})
        return cancelled

    def history(self, owner_user_id: str, product_id: str) -> list[KnowledgeProductEvent]:
        self.get(owner_user_id, product_id)
        with self._lock:
            rows = self._connection.execute(
                """SELECT * FROM knowledge_product_events
                   WHERE owner_user_id = ? AND product_id = ? ORDER BY revision""",
                (owner_user_id, product_id),
            ).fetchall()
        return [_event_from_row(row) for row in rows]

    def _append_event(
        self, product: KnowledgeProduct, event_type: str, changes: dict[str, JsonValue]
    ) -> None:
        self._connection.execute(
            """INSERT INTO knowledge_product_events (
                   event_id, product_id, owner_user_id, actor_user_id, revision,
                   event_type, occurred_at, changes_json, snapshot_json
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                f"kpe_{secrets.token_urlsafe(18)}",
                product.product_id,
                product.owner_user_id,
                product.owner_user_id,
                product.revision,
                event_type,
                product.updated_at,
                json.dumps(changes),
                json.dumps(asdict(product)),
            ),
        )

    def _require_user(self, user_id: str) -> None:
        if self._accounts.get_user(user_id) is None:
            raise KeyError("unknown user")


def _destination_wiki_id(owner_user_id: str, product_id: str) -> str:
    digest = hashlib.sha256(f"{owner_user_id}\0{product_id}".encode()).digest()[:20]
    opaque = base64.b32encode(digest).decode("ascii").lower().rstrip("=")
    return f"kpw_{opaque}"


def _validate_source_selectors(selectors: object) -> None:
    forbidden_key_parts = {"user", "account", "path", "owner", "tenant", "destination"}

    _validate_json_compatible(selectors, label="source selectors")

    def visit(value: object) -> None:
        if isinstance(value, dict):
            for key, nested in value.items():
                separated = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key)
                parts = {part for part in re.split(r"[^a-z0-9]+", separated.lower()) if part}
                if parts & forbidden_key_parts:
                    raise ValueError(
                        f"selector key {key!r} attempts to override server-derived identity or path"
                    )
                visit(nested)
        elif isinstance(value, list):
            for nested in value:
                visit(nested)

    if not isinstance(selectors, dict):
        raise TypeError("source selectors must be a JSON object")
    visit(selectors)


def _validate_json_compatible(value: object, *, label: str) -> None:
    if isinstance(value, dict):
        for key, nested in value.items():
            if not isinstance(key, str):
                raise TypeError(f"{label} must contain only JSON-compatible data")
            _validate_json_compatible(nested, label=label)
    elif isinstance(value, list):
        for nested in value:
            _validate_json_compatible(nested, label=label)
    elif value is None or isinstance(value, (str, bool, int)) or (
        isinstance(value, float) and math.isfinite(value)
    ):
        return
    elif isinstance(value, float):
        raise ValueError(f"{label} must contain only JSON-compatible data")
    else:
        raise TypeError(f"{label} must contain only JSON-compatible data")


def _json_clone(value: Any) -> Any:
    _validate_json_compatible(value, label="structured specification data")
    return json.loads(json.dumps(value, allow_nan=False))


def _specification_fields(product: KnowledgeProduct) -> dict[str, JsonValue]:
    return {
        "request": product.request,
        "source_selectors": product.source_selectors,
        "desired_views": product.desired_views,
        "update_cadence": product.update_cadence,
        "citation_policy": product.citation_policy,
    }


def _event_from_row(row: sqlite3.Row) -> KnowledgeProductEvent:
    snapshot_data = json.loads(row["snapshot_json"])
    return KnowledgeProductEvent(
        event_id=row["event_id"],
        product_id=row["product_id"],
        actor_user_id=row["actor_user_id"],
        revision=row["revision"],
        event_type=row["event_type"],
        occurred_at=row["occurred_at"],
        changes=json.loads(row["changes_json"]),
        snapshot=KnowledgeProduct(**snapshot_data),
    )


def _product_from_row(row: sqlite3.Row) -> KnowledgeProduct:
    return KnowledgeProduct(
        product_id=row["product_id"],
        owner_user_id=row["owner_user_id"],
        destination_wiki_id=row["destination_wiki_id"],
        request=row["request"],
        source_selectors=json.loads(row["source_selectors_json"]),
        desired_views=json.loads(row["desired_views_json"]),
        update_cadence=row["update_cadence"],
        citation_policy=row["citation_policy"],
        status=row["status"],
        revision=row["revision"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )
