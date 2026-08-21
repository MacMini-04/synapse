"""User-owned OneDrive action planning and authorization ledger.

The ledger is intentionally control-plane only: it never calls Microsoft Graph
and cannot execute a OneDrive mutation.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self
from urllib.parse import urlparse

_USER_ID_RE = re.compile(r"^usr_[a-z2-7]{32}$")
_ACTION_TYPES = frozenset({"rename", "move", "create_folder"})
_CHECK_STATUSES = frozenset({"pending", "passed", "failed"})
_STATES = frozenset(
    {"draft", "previewed", "approved", "executing", "verified", "failed", "rolled_back"}
)
_MAX_TEXT = 512


class StaleETagError(RuntimeError):
    """The provider eTag no longer equals the reviewed plan's eTag."""


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _hash(value: object) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _require_text(value: object, field: str, *, maximum: int = _MAX_TEXT) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > maximum:
        raise ValueError(f"{field} must be a bounded non-empty string")
    return value


def _require_opaque_id(value: object, field: str) -> str:
    item = _require_text(value, field)
    if any(marker in item for marker in ("/", "\\", "://", "?", "#")):
        raise ValueError(f"{field} must be an opaque ID, not a path or URL")
    return item


def _require_user(user_id: str) -> None:
    if not isinstance(user_id, str) or _USER_ID_RE.fullmatch(user_id) is None:
        raise ValueError("invalid user_id")


def _exact_object(value: object, keys: set[str], field: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError(f"{field} must contain exactly {', '.join(sorted(keys))}")
    return value


def _bounded_string_set(
    values: object, field: str, *, allowed: frozenset[str] | None = None
) -> tuple[str, ...]:
    if not isinstance(values, (set, frozenset, list, tuple)) or not values or len(values) > 64:
        raise ValueError(f"{field} must be a bounded non-empty collection")
    normalized = tuple(sorted({_require_text(value, field) for value in values}))
    if len(normalized) != len(values):
        raise ValueError(f"{field} cannot contain duplicates")
    if allowed is not None and not set(normalized).issubset(allowed):
        raise ValueError(f"{field} contains unsupported values")
    return normalized


@dataclass(frozen=True, slots=True)
class Location:
    name: str
    parent_id: str


@dataclass(frozen=True, slots=True)
class ActionPlan:
    action_id: str
    owner_user_id: str
    requester: dict[str, str]
    action_type: str
    drive_id: str
    item_id: str
    current_etag: str
    before: Location
    after: Location
    collision_check: str
    permission_check: str
    rollback: dict[str, str]
    state: str
    revision: int
    plan_hash: str
    authorization: dict[str, Any] | None
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class StandingRule:
    rule_id: str
    owner_user_id: str
    version: int
    action_types: tuple[str, ...]
    source_parent_ids: tuple[str, ...]
    destination_parent_ids: tuple[str, ...]
    max_item_count: int
    active: bool
    created_at: str


@dataclass(frozen=True, slots=True)
class ActionEvent:
    event_id: int
    action_id: str
    owner_user_id: str
    event_type: str
    payload: dict[str, Any]
    created_at: str


@dataclass(frozen=True, slots=True)
class ActivityReceipt:
    payload: dict[str, Any]
    receipt_hash: str

    def to_dict(self) -> dict[str, Any]:
        return json.loads(_canonical({**self.payload, "receipt_hash": self.receipt_hash}))


class OneDriveActionLedger:
    """SQLite-backed action plans; every lookup is checked against its owner."""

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
                CREATE TABLE IF NOT EXISTS onedrive_action_plans (
                    action_id TEXT PRIMARY KEY,
                    owner_user_id TEXT NOT NULL,
                    plan_json TEXT NOT NULL,
                    state TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    plan_hash TEXT NOT NULL,
                    authorization_json TEXT,
                    verification_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(action_id, owner_user_id)
                );
                CREATE INDEX IF NOT EXISTS idx_onedrive_plans_owner
                    ON onedrive_action_plans(owner_user_id, created_at, action_id);
                CREATE TABLE IF NOT EXISTS onedrive_standing_rules (
                    rule_id TEXT NOT NULL,
                    owner_user_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    rule_json TEXT NOT NULL,
                    active INTEGER NOT NULL CHECK(active IN (0, 1)),
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(rule_id, version),
                    UNIQUE(rule_id, version, owner_user_id)
                );
                CREATE TABLE IF NOT EXISTS onedrive_action_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    action_id TEXT NOT NULL,
                    owner_user_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(action_id, owner_user_id)
                        REFERENCES onedrive_action_plans(action_id, owner_user_id)
                );
                CREATE TABLE IF NOT EXISTS onedrive_activity_receipts (
                    action_id TEXT PRIMARY KEY,
                    owner_user_id TEXT NOT NULL,
                    receipt_json TEXT NOT NULL,
                    receipt_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(action_id, owner_user_id)
                        REFERENCES onedrive_action_plans(action_id, owner_user_id)
                );
                CREATE TRIGGER IF NOT EXISTS no_delete_onedrive_plans
                BEFORE DELETE ON onedrive_action_plans BEGIN
                    SELECT RAISE(ABORT, 'action plans cannot be deleted'); END;
                CREATE TRIGGER IF NOT EXISTS no_delete_onedrive_rules
                BEFORE DELETE ON onedrive_standing_rules BEGIN
                    SELECT RAISE(ABORT, 'standing rules cannot be deleted'); END;
                CREATE TRIGGER IF NOT EXISTS immutable_rule_versions
                BEFORE UPDATE OF rule_id, owner_user_id, version, rule_json, created_at
                ON onedrive_standing_rules BEGIN
                    SELECT RAISE(ABORT, 'standing rule versions are immutable'); END;
                CREATE TRIGGER IF NOT EXISTS append_only_onedrive_events_update
                BEFORE UPDATE ON onedrive_action_events BEGIN
                    SELECT RAISE(ABORT, 'action events are append-only'); END;
                CREATE TRIGGER IF NOT EXISTS append_only_onedrive_events_delete
                BEFORE DELETE ON onedrive_action_events BEGIN
                    SELECT RAISE(ABORT, 'action events are append-only'); END;
                CREATE TRIGGER IF NOT EXISTS immutable_onedrive_receipts_update
                BEFORE UPDATE ON onedrive_activity_receipts BEGIN
                    SELECT RAISE(ABORT, 'activity receipts are immutable'); END;
                CREATE TRIGGER IF NOT EXISTS immutable_onedrive_receipts_delete
                BEFORE DELETE ON onedrive_activity_receipts BEGIN
                    SELECT RAISE(ABORT, 'activity receipts are immutable'); END;
                """
            )

    def create_plan(
        self,
        owner_user_id: str,
        *,
        requester: dict[str, str],
        action_type: str,
        drive_id: str,
        item_id: str,
        current_etag: str,
        before: dict[str, str],
        after: dict[str, str],
        collision_check: str,
        permission_check: str,
        rollback: dict[str, str],
    ) -> ActionPlan:
        _require_user(owner_user_id)
        body = self._validated_plan_body(
            {
                "owner_user_id": owner_user_id,
                "requester": requester,
                "action_type": action_type,
                "drive_id": drive_id,
                "item_id": item_id,
                "current_etag": current_etag,
                "before": before,
                "after": after,
                "collision_check": collision_check,
                "permission_check": permission_check,
                "rollback": rollback,
            }
        )
        action_id = f"oda_{uuid.uuid4().hex}"
        plan_hash = _hash(body)
        now = _now()
        with self._lock, self._connection:
            self._connection.execute(
                """INSERT INTO onedrive_action_plans
                   (action_id, owner_user_id, plan_json, state, revision, plan_hash,
                    authorization_json, verification_json, created_at, updated_at)
                   VALUES (?, ?, ?, 'draft', 1, ?, NULL, NULL, ?, ?)""",
                (action_id, owner_user_id, _canonical(body), plan_hash, now, now),
            )
            self._append_event(action_id, owner_user_id, "created", {"plan_hash": plan_hash}, now)
        return self._required_plan(owner_user_id, action_id)

    def get_plan(self, owner_user_id: str, action_id: str) -> ActionPlan | None:
        _require_user(owner_user_id)
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM onedrive_action_plans WHERE action_id = ?", (action_id,)
            ).fetchone()
        if row is None:
            return None
        self._assert_owner(row, owner_user_id)
        return self._plan_from_row(row)

    def list_plans(self, owner_user_id: str) -> list[ActionPlan]:
        _require_user(owner_user_id)
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM onedrive_action_plans WHERE owner_user_id = ? ORDER BY created_at, action_id",
                (owner_user_id,),
            ).fetchall()
        return [self._plan_from_row(row) for row in rows]

    def preview_plan(
        self, owner_user_id: str, action_id: str, *, expected_plan_hash: str | None = None
    ) -> ActionPlan:
        plan = self._required_plan(owner_user_id, action_id)
        if expected_plan_hash is not None and expected_plan_hash != plan.plan_hash:
            raise ValueError("plan hash does not match current immutable snapshot")
        if plan.state != "draft":
            raise ValueError("only a draft plan can be previewed")
        if plan.collision_check != "passed" or plan.permission_check != "passed":
            raise ValueError("collision and permission checks must pass before preview")
        return self._set_state(plan, "previewed", "previewed", {"plan_hash": plan.plan_hash})

    def revise_plan(
        self, owner_user_id: str, action_id: str, *, expected_plan_hash: str, **changes: object
    ) -> ActionPlan:
        plan = self._required_plan(owner_user_id, action_id)
        if plan.state in {"executing", "verified", "failed", "rolled_back"}:
            raise ValueError(f"an {plan.state} plan cannot be revised")
        if expected_plan_hash != plan.plan_hash:
            raise ValueError("plan hash does not match current immutable snapshot")
        allowed = {
            "requester",
            "action_type",
            "drive_id",
            "item_id",
            "current_etag",
            "before",
            "after",
            "collision_check",
            "permission_check",
            "rollback",
        }
        if not changes or not set(changes).issubset(allowed):
            raise ValueError("plan mutation contains unsupported or empty fields")
        body = json.loads(self._plan_row(action_id)["plan_json"])
        body.update(changes)
        body = self._validated_plan_body(body)
        new_hash = _hash(body)
        if new_hash == plan.plan_hash:
            raise ValueError("plan mutation must change the immutable snapshot")
        now = _now()
        with self._lock, self._connection:
            self._connection.execute(
                """UPDATE onedrive_action_plans SET plan_json = ?, state = 'draft',
                   revision = revision + 1, plan_hash = ?, authorization_json = NULL,
                   verification_json = NULL, updated_at = ?
                   WHERE action_id = ? AND owner_user_id = ?""",
                (_canonical(body), new_hash, now, action_id, owner_user_id),
            )
            self._append_event(
                action_id,
                owner_user_id,
                "revised",
                {
                    "prior_plan_hash": plan.plan_hash,
                    "plan_hash": new_hash,
                    "approval_invalidated": plan.authorization is not None,
                },
                now,
            )
        return self._required_plan(owner_user_id, action_id)

    def approve_with_confirmation(
        self, owner_user_id: str, action_id: str, confirmed_plan_hash: str
    ) -> ActionPlan:
        plan = self._required_plan(owner_user_id, action_id)
        if plan.state != "previewed":
            raise ValueError("only a previewed plan can be approved")
        if confirmed_plan_hash != plan.plan_hash:
            raise ValueError("confirmation plan hash does not match current immutable plan hash")
        authorization = {
            "kind": "explicit_confirmation",
            "confirmed_by": owner_user_id,
            "plan_hash": plan.plan_hash,
        }
        return self._authorize(plan, authorization)

    def create_standing_rule(
        self,
        owner_user_id: str,
        *,
        action_types: object,
        source_parent_ids: object,
        destination_parent_ids: object,
        max_item_count: int,
    ) -> StandingRule:
        _require_user(owner_user_id)
        rule_id = f"odr_{uuid.uuid4().hex}"
        return self._insert_rule(
            rule_id,
            owner_user_id,
            1,
            action_types,
            source_parent_ids,
            destination_parent_ids,
            max_item_count,
        )

    def revise_standing_rule(
        self,
        owner_user_id: str,
        rule_id: str,
        expected_version: int,
        *,
        action_types: object,
        source_parent_ids: object,
        destination_parent_ids: object,
        max_item_count: int,
    ) -> StandingRule:
        current = self._required_rule(owner_user_id, rule_id, expected_version)
        if not current.active:
            raise ValueError("inactive standing rule cannot be revised")
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE onedrive_standing_rules SET active = 0 WHERE rule_id = ? AND version = ? AND owner_user_id = ?",
                (rule_id, expected_version, owner_user_id),
            )
        return self._insert_rule(
            rule_id,
            owner_user_id,
            expected_version + 1,
            action_types,
            source_parent_ids,
            destination_parent_ids,
            max_item_count,
        )

    def revoke_standing_rule(self, owner_user_id: str, rule_id: str, version: int) -> StandingRule:
        self._required_rule(owner_user_id, rule_id, version)
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE onedrive_standing_rules SET active = 0 WHERE rule_id = ? AND version = ? AND owner_user_id = ?",
                (rule_id, version, owner_user_id),
            )
        return self._required_rule(owner_user_id, rule_id, version)

    def approve_with_standing_rule(
        self,
        owner_user_id: str,
        action_id: str,
        rule_id: str,
        rule_version: int,
        item_count: int,
    ) -> ActionPlan:
        plan = self._required_plan(owner_user_id, action_id)
        if plan.state != "previewed":
            raise ValueError("only a previewed plan can be approved")
        rule = self._required_rule(owner_user_id, rule_id, rule_version)
        if not rule.active:
            raise PermissionError("standing rule is inactive")
        if (
            not isinstance(item_count, int)
            or isinstance(item_count, bool)
            or item_count < 1
            or item_count > rule.max_item_count
        ):
            raise ValueError("item count exceeds standing rule limit")
        matches = (
            plan.action_type in rule.action_types
            and plan.before.parent_id in rule.source_parent_ids
            and plan.after.parent_id in rule.destination_parent_ids
        )
        if not matches:
            raise PermissionError("standing rule does not match this plan")
        return self._authorize(
            plan,
            {
                "kind": "standing_rule",
                "rule_id": rule_id,
                "rule_version": rule_version,
                "item_count": item_count,
                "plan_hash": plan.plan_hash,
            },
        )

    def begin_execution(
        self,
        owner_user_id: str,
        action_id: str,
        plan_hash: str,
        *,
        current_etag: str,
    ) -> ActionPlan:
        plan = self._required_plan(owner_user_id, action_id)
        if plan.state != "approved" or plan.authorization is None:
            raise PermissionError("plan is not approved")
        if plan_hash != plan.plan_hash or plan.authorization.get("plan_hash") != plan.plan_hash:
            raise ValueError("plan hash does not match approved immutable plan")
        if current_etag != plan.current_etag:
            raise StaleETagError("OneDrive item eTag changed after preview")
        return self._set_state(
            plan,
            "executing",
            "execution_started",
            {"plan_hash": plan.plan_hash, "etag": current_etag},
        )

    def record_verified(
        self, owner_user_id: str, action_id: str, *, readback: dict[str, Any]
    ) -> ActionPlan:
        plan = self._required_plan(owner_user_id, action_id)
        if plan.state != "executing":
            raise ValueError("only an executing plan can be verified")
        required = {
            "drive_id",
            "item_id",
            "etag",
            "name",
            "parent_id",
            "permissions_verified",
            "application_attribution",
        }
        value = _exact_object(readback, required, "readback")
        for key in required - {"permissions_verified", "application_attribution"}:
            _require_text(value[key], f"readback.{key}")
        if value["application_attribution"] is not None:
            _require_text(
                value["application_attribution"], "readback.application_attribution"
            )
        if value["permissions_verified"] is not True:
            raise ValueError("readback permissions must be verified")
        item_identity_matches = (
            value["item_id"] == plan.item_id
            if plan.action_type != "create_folder"
            else value["item_id"] != plan.item_id
        )
        if (
            value["drive_id"] != plan.drive_id
            or not item_identity_matches
            or value["name"] != plan.after.name
            or value["parent_id"] != plan.after.parent_id
        ):
            raise ValueError("readback does not match exact planned after state")
        now = _now()
        encoded = _canonical(value)
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE onedrive_action_plans SET state = 'verified', verification_json = ?, updated_at = ? WHERE action_id = ? AND owner_user_id = ?",
                (encoded, now, action_id, owner_user_id),
            )
            self._append_event(action_id, owner_user_id, "verified", value, now)
        return self._required_plan(owner_user_id, action_id)

    def record_failed(self, owner_user_id: str, action_id: str, *, reason: str) -> ActionPlan:
        plan = self._required_plan(owner_user_id, action_id)
        if plan.state not in {"approved", "executing"}:
            raise ValueError("plan cannot fail from its current state")
        return self._set_state(
            plan, "failed", "failed", {"reason": _require_text(reason, "reason")}
        )

    def record_rolled_back(
        self, owner_user_id: str, action_id: str, *, verification: dict[str, str]
    ) -> ActionPlan:
        plan = self._required_plan(owner_user_id, action_id)
        if plan.state not in {"failed", "verified"}:
            raise ValueError("only failed or verified plans can be rolled back")
        value = _exact_object(verification, {"etag", "name", "parent_id"}, "rollback verification")
        for key, item in value.items():
            _require_text(item, f"rollback verification.{key}")
        return self._set_state(plan, "rolled_back", "rolled_back", value)

    def create_activity_receipt(
        self,
        owner_user_id: str,
        action_id: str,
        *,
        app: dict[str, str],
        source_web_url: str,
        timestamps: dict[str, str],
        receipt_readback: dict[str, Any],
    ) -> ActivityReceipt:
        plan = self._required_plan(owner_user_id, action_id)
        row = self._plan_row(action_id)
        if plan.state != "verified" or row["verification_json"] is None:
            raise ValueError("activity receipt requires verified action readback")
        app_value = _exact_object(app, {"id", "name", "version"}, "app")
        for key, value in app_value.items():
            _require_text(value, f"app.{key}")
        time_value = _exact_object(timestamps, {"requested_at", "verified_at"}, "timestamps")
        for key, value in time_value.items():
            _require_text(value, f"timestamps.{key}")
        if (
            time_value["requested_at"] != plan.created_at
            or time_value["verified_at"] != plan.updated_at
        ):
            raise ValueError("timestamps must match the ledger's requested and verified times")
        receipt_value = _exact_object(
            receipt_readback, {"verified", "etag", "item_id"}, "receipt readback"
        )
        if receipt_value["verified"] is not True:
            raise ValueError("receipt readback must be verified")
        _require_text(receipt_value["etag"], "receipt readback.etag")
        _require_text(receipt_value["item_id"], "receipt readback.item_id")
        parsed = urlparse(source_web_url)
        if parsed.scheme != "https" or not parsed.netloc or len(source_web_url) > 2048:
            raise ValueError("source_web_url must be a bounded HTTPS URL")
        body = json.loads(row["plan_json"])
        payload = {
            "schema": "synapse.activity.onedrive-action/v1",
            "app": app_value,
            "action_id": action_id,
            "requester": plan.requester,
            "authorization": plan.authorization,
            "before": body["before"],
            "after": body["after"],
            "timestamps": time_value,
            "source_web_url": source_web_url,
            "readback_verification": json.loads(row["verification_json"]),
            "receipt_readback_verification": receipt_value,
            "rollback": plan.rollback,
        }
        receipt_hash = _hash(payload)
        encoded = _canonical(payload)
        now = _now()
        with self._lock, self._connection:
            existing = self._connection.execute(
                "SELECT * FROM onedrive_activity_receipts WHERE action_id = ?", (action_id,)
            ).fetchone()
            if existing is None:
                self._connection.execute(
                    "INSERT INTO onedrive_activity_receipts (action_id, owner_user_id, receipt_json, receipt_hash, created_at) VALUES (?, ?, ?, ?, ?)",
                    (action_id, owner_user_id, encoded, receipt_hash, now),
                )
                self._append_event(
                    action_id,
                    owner_user_id,
                    "receipt_recorded",
                    {"receipt_hash": receipt_hash},
                    now,
                )
            elif existing["receipt_hash"] != receipt_hash or existing["receipt_json"] != encoded:
                raise ValueError("activity receipt is immutable")
        return ActivityReceipt(payload, receipt_hash)

    def get_activity_receipt(self, owner_user_id: str, action_id: str) -> ActivityReceipt | None:
        self._required_plan(owner_user_id, action_id)
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM onedrive_activity_receipts WHERE action_id = ?", (action_id,)
            ).fetchone()
        if row is None:
            return None
        if row["owner_user_id"] != owner_user_id:
            raise PermissionError("activity receipt belongs to another user")
        return ActivityReceipt(json.loads(row["receipt_json"]), row["receipt_hash"])

    def store_executor_receipt(
        self,
        owner_user_id: str,
        action_id: str,
        *,
        payload: dict[str, Any],
        receipt_hash: str,
    ) -> ActivityReceipt:
        """Store an executor receipt only after the action and artifact are verified."""
        plan = self._required_plan(owner_user_id, action_id)
        if plan.state != "verified":
            raise ValueError("executor receipt requires a verified action")
        if payload.get("schema") != "synapse.activity.onedrive-action-execution/v1":
            raise ValueError("unsupported executor receipt schema")
        if payload.get("action_id") != action_id or payload.get("owner_user_id") != owner_user_id:
            raise ValueError("executor receipt identity does not match the action")
        if payload.get("rollback") != plan.rollback:
            raise ValueError("executor receipt must retain the exact rollback operation")
        if _hash(payload) != receipt_hash:
            raise ValueError("executor receipt hash does not match its canonical payload")
        encoded = _canonical(payload)
        now = _now()
        with self._lock, self._connection:
            existing = self._connection.execute(
                "SELECT * FROM onedrive_activity_receipts WHERE action_id = ?", (action_id,)
            ).fetchone()
            if existing is None:
                self._connection.execute(
                    "INSERT INTO onedrive_activity_receipts (action_id, owner_user_id, receipt_json, receipt_hash, created_at) VALUES (?, ?, ?, ?, ?)",
                    (action_id, owner_user_id, encoded, receipt_hash, now),
                )
                self._append_event(
                    action_id,
                    owner_user_id,
                    "receipt_recorded",
                    {"receipt_hash": receipt_hash},
                    now,
                )
            elif existing["receipt_hash"] != receipt_hash or existing["receipt_json"] != encoded:
                raise ValueError("activity receipt is immutable")
        return ActivityReceipt(payload, receipt_hash)

    def list_events(self, owner_user_id: str, action_id: str) -> list[ActionEvent]:
        self._required_plan(owner_user_id, action_id)
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM onedrive_action_events WHERE action_id = ? AND owner_user_id = ? ORDER BY event_id",
                (action_id, owner_user_id),
            ).fetchall()
        return [
            ActionEvent(
                row["event_id"],
                row["action_id"],
                row["owner_user_id"],
                row["event_type"],
                json.loads(row["payload_json"]),
                row["created_at"],
            )
            for row in rows
        ]

    def _validated_plan_body(self, raw: dict[str, Any]) -> dict[str, Any]:
        expected = {
            "owner_user_id",
            "requester",
            "action_type",
            "drive_id",
            "item_id",
            "current_etag",
            "before",
            "after",
            "collision_check",
            "permission_check",
            "rollback",
        }
        _exact_object(raw, expected, "plan")
        _require_user(raw["owner_user_id"])
        if raw["action_type"] not in _ACTION_TYPES:
            raise ValueError("unsupported action_type")
        if (
            raw["collision_check"] not in _CHECK_STATUSES
            or raw["permission_check"] not in _CHECK_STATUSES
        ):
            raise ValueError("invalid check status")
        before = self._location(raw["before"], "before")
        after = self._location(raw["after"], "after")
        rollback = self._rollback(raw["rollback"])
        action_type = raw["action_type"]
        if action_type == "rename":
            if before.parent_id != after.parent_id:
                raise ValueError("rename cannot change parent")
            if rollback != {
                "action_type": "rename",
                "name": before.name,
                "parent_id": before.parent_id,
            }:
                raise ValueError("rename rollback must exactly restore the before state")
        elif action_type == "move":
            if before.name != after.name:
                raise ValueError("move cannot rename an item")
            if rollback != {
                "action_type": "move",
                "name": before.name,
                "parent_id": before.parent_id,
            }:
                raise ValueError("move rollback must exactly restore the before state")
        elif rollback != {
            "action_type": "delete_created_folder",
            "name": after.name,
            "parent_id": after.parent_id,
        }:
            raise ValueError("create_folder rollback must exactly identify the created folder")
        return {
            "owner_user_id": raw["owner_user_id"],
            "requester": self._requester(raw["requester"]),
            "action_type": raw["action_type"],
            "drive_id": _require_opaque_id(raw["drive_id"], "drive_id"),
            "item_id": _require_opaque_id(raw["item_id"], "item_id"),
            "current_etag": _require_text(raw["current_etag"], "current_etag"),
            "before": {"name": before.name, "parent_id": before.parent_id},
            "after": {"name": after.name, "parent_id": after.parent_id},
            "collision_check": raw["collision_check"],
            "permission_check": raw["permission_check"],
            "rollback": rollback,
        }

    @staticmethod
    def _requester(value: object) -> dict[str, str]:
        item = _exact_object(value, {"kind", "id"}, "requester")
        return {
            "kind": _require_text(item["kind"], "requester.kind", maximum=32),
            "id": _require_text(item["id"], "requester.id"),
        }

    @staticmethod
    def _location(value: object, field: str) -> Location:
        item = _exact_object(value, {"name", "parent_id"}, field)
        name = _require_text(item["name"], f"{field}.name")
        if "/" in name or "\\" in name:
            raise ValueError(f"{field}.name must be a name, not a path")
        return Location(name, _require_opaque_id(item["parent_id"], f"{field}.parent_id"))

    @staticmethod
    def _rollback(value: object) -> dict[str, str]:
        item = _exact_object(value, {"action_type", "name", "parent_id"}, "rollback")
        if item["action_type"] not in {"rename", "move", "delete_created_folder"}:
            raise ValueError("unsupported rollback action_type")
        name = _require_text(item["name"], "rollback.name")
        if "/" in name or "\\" in name:
            raise ValueError("rollback.name must be a name, not a path")
        return {
            "action_type": item["action_type"],
            "name": name,
            "parent_id": _require_opaque_id(item["parent_id"], "rollback.parent_id"),
        }

    def _insert_rule(
        self,
        rule_id: str,
        owner_user_id: str,
        version: int,
        action_types: object,
        source_parent_ids: object,
        destination_parent_ids: object,
        max_item_count: int,
    ) -> StandingRule:
        if (
            not isinstance(max_item_count, int)
            or isinstance(max_item_count, bool)
            or not 1 <= max_item_count <= 100
        ):
            raise ValueError("max_item_count must be bounded between 1 and 100")
        body = {
            "action_types": _bounded_string_set(
                action_types, "action_types", allowed=_ACTION_TYPES
            ),
            "source_parent_ids": _bounded_string_set(source_parent_ids, "source_parent_ids"),
            "destination_parent_ids": _bounded_string_set(
                destination_parent_ids, "destination_parent_ids"
            ),
            "max_item_count": max_item_count,
        }
        now = _now()
        with self._lock, self._connection:
            self._connection.execute(
                "INSERT INTO onedrive_standing_rules (rule_id, owner_user_id, version, rule_json, active, created_at) VALUES (?, ?, ?, ?, 1, ?)",
                (rule_id, owner_user_id, version, _canonical(body), now),
            )
        return self._required_rule(owner_user_id, rule_id, version)

    def _required_rule(self, owner_user_id: str, rule_id: str, version: int) -> StandingRule:
        _require_user(owner_user_id)
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM onedrive_standing_rules WHERE rule_id = ? AND version = ?",
                (rule_id, version),
            ).fetchone()
        if row is None:
            with self._lock:
                owner = self._connection.execute(
                    "SELECT owner_user_id FROM onedrive_standing_rules WHERE rule_id = ? LIMIT 1",
                    (rule_id,),
                ).fetchone()
            if owner is not None and owner["owner_user_id"] != owner_user_id:
                raise PermissionError("standing rule belongs to another user")
            raise ValueError("standing rule version does not exist")
        self._assert_owner(row, owner_user_id)
        body = json.loads(row["rule_json"])
        return StandingRule(
            row["rule_id"],
            row["owner_user_id"],
            row["version"],
            tuple(body["action_types"]),
            tuple(body["source_parent_ids"]),
            tuple(body["destination_parent_ids"]),
            body["max_item_count"],
            bool(row["active"]),
            row["created_at"],
        )

    def _authorize(self, plan: ActionPlan, authorization: dict[str, Any]) -> ActionPlan:
        now = _now()
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE onedrive_action_plans SET state = 'approved', authorization_json = ?, updated_at = ? WHERE action_id = ? AND owner_user_id = ?",
                (_canonical(authorization), now, plan.action_id, plan.owner_user_id),
            )
            self._append_event(plan.action_id, plan.owner_user_id, "approved", authorization, now)
        return self._required_plan(plan.owner_user_id, plan.action_id)

    def _set_state(
        self, plan: ActionPlan, state: str, event_type: str, payload: dict[str, Any]
    ) -> ActionPlan:
        if state not in _STATES:
            raise ValueError("invalid action state")
        now = _now()
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE onedrive_action_plans SET state = ?, updated_at = ? WHERE action_id = ? AND owner_user_id = ?",
                (state, now, plan.action_id, plan.owner_user_id),
            )
            self._append_event(plan.action_id, plan.owner_user_id, event_type, payload, now)
        return self._required_plan(plan.owner_user_id, plan.action_id)

    def _required_plan(self, owner_user_id: str, action_id: str) -> ActionPlan:
        plan = self.get_plan(owner_user_id, action_id)
        if plan is None:
            raise KeyError("unknown action plan")
        return plan

    def _plan_row(self, action_id: str) -> sqlite3.Row:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM onedrive_action_plans WHERE action_id = ?", (action_id,)
            ).fetchone()
        if row is None:  # pragma: no cover
            raise KeyError("unknown action plan")
        return row

    @staticmethod
    def _assert_owner(row: sqlite3.Row, owner_user_id: str) -> None:
        if row["owner_user_id"] != owner_user_id:
            raise PermissionError("resource belongs to another user")

    def _append_event(
        self,
        action_id: str,
        owner_user_id: str,
        event_type: str,
        payload: dict[str, Any],
        created_at: str | None = None,
    ) -> None:
        self._connection.execute(
            "INSERT INTO onedrive_action_events (action_id, owner_user_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
            (action_id, owner_user_id, event_type, _canonical(payload), created_at or _now()),
        )

    @staticmethod
    def _plan_from_row(row: sqlite3.Row) -> ActionPlan:
        body = json.loads(row["plan_json"])
        return ActionPlan(
            row["action_id"],
            row["owner_user_id"],
            body["requester"],
            body["action_type"],
            body["drive_id"],
            body["item_id"],
            body["current_etag"],
            Location(**body["before"]),
            Location(**body["after"]),
            body["collision_check"],
            body["permission_check"],
            body["rollback"],
            row["state"],
            row["revision"],
            row["plan_hash"],
            json.loads(row["authorization_json"]) if row["authorization_json"] else None,
            row["created_at"],
            row["updated_at"],
        )
