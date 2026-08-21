"""Foundational identity, tenancy paths, and per-user MCP credentials.

Provider subject identifiers are the durable identity.  Email and display name are
mutable metadata and are intentionally excluded from internal ID derivation.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import stat
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Self

_USER_ID_RE: Final = re.compile(r"^usr_[a-z2-7]{32}$")
_KEY_ID_RE: Final = re.compile(r"^[A-Za-z0-9_-]{16}$")
_KEY_PREFIX: Final = "syn_api_"
_SCRYPT_N: Final = 2**14
_SCRYPT_R: Final = 8
_SCRYPT_P: Final = 1
_API_KEY_SCOPE_ORDER: Final = (
    "knowledge.read",
    "knowledge.search",
    "knowledge.file",
    "knowledge.maintain",
    "knowledge.locate",
    "onedrive.plan",
    "onedrive.approve",
    "onedrive.execute",
)
API_KEY_SCOPES: Final = frozenset(_API_KEY_SCOPE_ORDER)
_DEFAULT_API_KEY_SCOPES: Final = ("knowledge.read",)


@dataclass(frozen=True, slots=True)
class UserAccount:
    user_id: str
    provider: str
    provider_subject: str
    email: str | None
    display_name: str | None


@dataclass(frozen=True, slots=True)
class GeneratedApiKey:
    """One-time knowledge API credential; only its hash is persisted."""

    key_id: str
    token: str = field(repr=False)
    label: str | None
    scopes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ApiPrincipal:
    """Authenticated API-key identity and its immutable grants."""

    account: UserAccount
    key_id: str
    scopes: frozenset[str]


@dataclass(frozen=True, slots=True)
class ApiKeySummary:
    """Non-secret metadata suitable for account-management responses."""

    key_id: str
    label: str | None
    scopes: tuple[str, ...]
    created_at: str
    revoked_at: str | None


def internal_user_id(provider: str, provider_subject: str) -> str:
    """Derive an opaque stable ID from an immutable provider identity."""
    normalized_provider, subject = _validate_identity(provider, provider_subject)
    payload = (
        len(normalized_provider).to_bytes(4, "big")
        + normalized_provider.encode("utf-8")
        + len(subject).to_bytes(4, "big")
        + subject.encode("utf-8")
    )
    digest = hashlib.sha256(payload).digest()[:20]
    opaque = base64.b32encode(digest).decode("ascii").lower().rstrip("=")
    return f"usr_{opaque}"


def _validate_identity(provider: str, provider_subject: str) -> tuple[str, str]:
    if not isinstance(provider, str) or not provider or provider != provider.strip():
        raise ValueError("provider must be a non-empty identifier without surrounding whitespace")
    if not isinstance(provider_subject, str) or not provider_subject:
        raise ValueError("provider_subject must be a non-empty string")
    return provider.lower(), provider_subject


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


class AccountStore:
    """SQLite-backed users and revocable, per-user MCP credentials."""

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
                CREATE TABLE IF NOT EXISTS users (
                    user_id TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    provider_subject TEXT NOT NULL,
                    email TEXT,
                    display_name TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(provider, provider_subject)
                );
                CREATE TABLE IF NOT EXISTS api_keys (
                    key_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                    label TEXT,
                    secret_hash BLOB NOT NULL,
                    salt BLOB NOT NULL,
                    scopes TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    revoked_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_api_keys_user_id
                    ON api_keys(user_id);
                """
            )
            columns = {
                row["name"]
                for row in self._connection.execute("PRAGMA table_info(api_keys)")
            }
            if "scopes" not in columns:
                self._connection.execute(
                    """ALTER TABLE api_keys ADD COLUMN scopes TEXT NOT NULL
                       DEFAULT '["knowledge.read"]'"""
                )

    def upsert_user(
        self,
        provider: str,
        provider_subject: str,
        email: str | None = None,
        display_name: str | None = None,
    ) -> UserAccount:
        normalized_provider, subject = _validate_identity(provider, provider_subject)
        user_id = internal_user_id(normalized_provider, subject)
        now = _utc_now()
        with self._lock, self._connection:
            self._connection.execute(
                """
                INSERT INTO users (
                    user_id, provider, provider_subject, email, display_name, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider, provider_subject) DO UPDATE SET
                    email = excluded.email,
                    display_name = excluded.display_name,
                    updated_at = excluded.updated_at
                """,
                (user_id, normalized_provider, subject, email, display_name, now, now),
            )
        account = self.get_user(user_id)
        if account is None:  # pragma: no cover - defensive invariant
            raise RuntimeError("user upsert did not persist")
        return account

    def get_user(self, user_id: str) -> UserAccount | None:
        with self._lock:
            row = self._connection.execute(
                """SELECT user_id, provider, provider_subject, email, display_name
                   FROM users WHERE user_id = ?""",
                (user_id,),
            ).fetchone()
        return _account_from_row(row) if row is not None else None

    def create_api_key(
        self,
        user_id: str,
        label: str | None = None,
        *,
        scopes: Iterable[str] = _DEFAULT_API_KEY_SCOPES,
    ) -> GeneratedApiKey:
        if self.get_user(user_id) is None:
            raise KeyError("unknown user")
        canonical_scopes = _canonical_scopes(scopes)
        serialized_scopes = json.dumps(canonical_scopes, separators=(",", ":"))
        key_id = secrets.token_urlsafe(12)
        secret = secrets.token_urlsafe(32)
        salt = secrets.token_bytes(16)
        secret_hash = _hash_secret(secret, salt)
        with self._lock, self._connection:
            self._connection.execute(
                """INSERT INTO api_keys
                   (key_id, user_id, label, secret_hash, salt, scopes, created_at, revoked_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, NULL)""",
                (key_id, user_id, label, secret_hash, salt, serialized_scopes, _utc_now()),
            )
        return GeneratedApiKey(
            key_id, f"{_KEY_PREFIX}{key_id}.{secret}", label, canonical_scopes
        )

    def authenticate_api_key(
        self, token: str, required_scope: str | None = None
    ) -> ApiPrincipal | None:
        if required_scope is not None and required_scope not in API_KEY_SCOPES:
            raise ValueError("required_scope is not registered")
        parsed = _parse_api_token(token)
        if parsed is None:
            return None
        key_id, secret = parsed
        with self._lock:
            row = self._connection.execute(
                """SELECT user_id, secret_hash, salt, scopes, revoked_at
                   FROM api_keys WHERE key_id = ?""",
                (key_id,),
            ).fetchone()
        if row is None:
            return None

        candidate_hash = _hash_secret(secret, row["salt"])
        secret_matches = hmac.compare_digest(candidate_hash, row["secret_hash"])
        if not secret_matches or row["revoked_at"] is not None:
            return None
        scopes = _persisted_scopes(row["scopes"])
        if scopes is None or (required_scope is not None and required_scope not in scopes):
            return None
        account = self.get_user(row["user_id"])
        if account is None:  # pragma: no cover - foreign-key integrity invariant
            return None
        return ApiPrincipal(account=account, key_id=key_id, scopes=frozenset(scopes))

    def verify_api_key(
        self, token: str, *, expected_user_id: str | None = None
    ) -> UserAccount | None:
        principal = self.authenticate_api_key(token)
        if principal is None:
            return None
        if expected_user_id is not None and principal.account.user_id != expected_user_id:
            return None
        return principal.account

    def revoke_api_key(self, user_id: str, key_id: str) -> bool:
        """Revoke only when both credential and owning user match."""
        with self._lock, self._connection:
            cursor = self._connection.execute(
                """UPDATE api_keys SET revoked_at = ?
                   WHERE key_id = ? AND user_id = ? AND revoked_at IS NULL""",
                (_utc_now(), key_id, user_id),
            )
        return cursor.rowcount == 1

    def list_api_keys(self, user_id: str) -> list[ApiKeySummary]:
        """List one user's key metadata without credential material."""
        if self.get_user(user_id) is None:
            raise KeyError("unknown user")
        with self._lock:
            rows = self._connection.execute(
                """SELECT key_id, label, scopes, created_at, revoked_at
                   FROM api_keys WHERE user_id = ? ORDER BY created_at, key_id""",
                (user_id,),
            ).fetchall()
        summaries: list[ApiKeySummary] = []
        for row in rows:
            scopes = _persisted_scopes(row["scopes"])
            if scopes is None:
                continue
            summaries.append(
                ApiKeySummary(
                    key_id=row["key_id"],
                    label=row["label"],
                    scopes=scopes,
                    created_at=row["created_at"],
                    revoked_at=row["revoked_at"],
                )
            )
        return summaries


@dataclass(frozen=True, slots=True)
class UserStorage:
    """Per-user storage with unsafe path hints and safe descriptor-relative I/O.

    The ``Path`` properties and :meth:`resolve` are hints for display and APIs
    that cannot accept descriptors.  They must not be used for security-sensitive
    writes because a path can be replaced by a symlink after it is resolved.
    Production reads and writes should use :meth:`safe_open_fd` or the safe
    convenience methods, which apply ``O_NOFOLLOW`` to every path component.
    """

    root: Path

    @property
    def graph_tokens(self) -> Path:
        return self.unsafe_path_hint("graph-tokens")

    @property
    def wikis(self) -> Path:
        return self.unsafe_path_hint("wikis")

    @property
    def mem_palace(self) -> Path:
        return self.unsafe_path_hint("mem-palace")

    def resolve(self, *parts: str | Path) -> Path:
        """Compatibility alias for :meth:`unsafe_path_hint`."""
        return self.unsafe_path_hint(*parts)

    def unsafe_path_hint(self, *parts: str | Path) -> Path:
        """Return an ordinary path hint that is unsafe for authorization or writes."""
        for part in parts:
            if Path(part).is_absolute():
                raise ValueError("storage paths must be relative")
        candidate = self.root.joinpath(*parts).resolve(strict=False)
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise ValueError("path escapes user storage root") from exc
        return candidate

    @contextmanager
    def safe_open_fd(
        self,
        *parts: str | Path,
        flags: int = os.O_RDONLY,
        mode: int = 0o600,
        create_parents: bool = False,
    ) -> Iterator[int]:
        """Open a confined file descriptor without following any symlink component."""
        components = _relative_storage_components(parts)
        if not components:
            raise ValueError("a storage file path is required")
        parent_fd = _open_directory_chain(self.root, create=create_parents)
        try:
            for component in components[:-1]:
                parent_fd = _descend_directory(
                    parent_fd, component, create=create_parents
                )
            descriptor = os.open(
                components[-1],
                flags | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                mode,
                dir_fd=parent_fd,
            )
        finally:
            os.close(parent_fd)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise OSError("safe storage target is not a regular file")
            yield descriptor
        finally:
            os.close(descriptor)

    def safe_write_text(
        self,
        *parts: str | Path,
        content: str,
        encoding: str = "utf-8",
        mode: int = 0o600,
    ) -> None:
        """Create or replace a text file through the safe descriptor API."""
        data = content.encode(encoding)
        with self.safe_open_fd(
            *parts,
            flags=os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            mode=mode,
            create_parents=True,
        ) as descriptor:
            view = memoryview(data)
            while view:
                view = view[os.write(descriptor, view) :]


def _relative_storage_components(parts: tuple[str | Path, ...]) -> tuple[str, ...]:
    components: list[str] = []
    for part in parts:
        path = Path(part)
        if path.is_absolute():
            raise ValueError("storage paths must be relative")
        if any(component in {"", ".", ".."} for component in path.parts):
            raise ValueError("storage paths cannot contain traversal components")
        components.extend(path.parts)
    return tuple(components)


def _directory_open_flags() -> int:
    return (
        os.O_RDONLY
        | os.O_DIRECTORY
        | os.O_NOFOLLOW
        | getattr(os, "O_CLOEXEC", 0)
    )


def _open_directory_chain(path: Path, *, create: bool) -> int:
    absolute = path.absolute()
    descriptor = os.open(os.sep, _directory_open_flags())
    try:
        for component in absolute.parts[1:]:
            descriptor = _descend_directory(descriptor, component, create=create)
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _descend_directory(parent_fd: int, component: str, *, create: bool) -> int:
    try:
        child_fd = os.open(component, _directory_open_flags(), dir_fd=parent_fd)
    except FileNotFoundError:
        if not create:
            raise
        try:
            os.mkdir(component, mode=0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        child_fd = os.open(component, _directory_open_flags(), dir_fd=parent_fd)
    os.close(parent_fd)
    return child_fd


class UserStorageResolver:
    """Creates account-validated, per-user path resolvers under one root."""

    def __init__(self, configured_root: str | Path, accounts: AccountStore) -> None:
        self.root = Path(configured_root).expanduser().resolve(strict=False)
        self._accounts = accounts

    def for_user(self, user_id: str) -> UserStorage:
        if not _USER_ID_RE.fullmatch(user_id) or self._accounts.get_user(user_id) is None:
            raise KeyError("unknown user")
        return UserStorage(self.root / user_id)


def _parse_api_token(token: str) -> tuple[str, str] | None:
    if not isinstance(token, str) or not token.startswith(_KEY_PREFIX):
        return None
    body = token[len(_KEY_PREFIX) :]
    if body.count(".") != 1:
        return None
    key_id, secret = body.split(".", 1)
    if not _KEY_ID_RE.fullmatch(key_id) or not secret:
        return None
    return key_id, secret


def _canonical_scopes(scopes: Iterable[str]) -> tuple[str, ...]:
    try:
        requested = frozenset(scopes)
    except TypeError as exc:
        raise ValueError("scopes must be a non-empty subset of the scope registry") from exc
    if not requested or not requested <= API_KEY_SCOPES:
        raise ValueError("scopes must be a non-empty subset of the scope registry")
    return tuple(sorted(requested))


def _persisted_scopes(serialized: str) -> tuple[str, ...] | None:
    try:
        decoded = json.loads(serialized)
        if not isinstance(decoded, list):
            return None
        canonical = _canonical_scopes(decoded)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return canonical if decoded == list(canonical) else None


def _account_from_row(row: sqlite3.Row) -> UserAccount:
    return UserAccount(
        user_id=row["user_id"],
        provider=row["provider"],
        provider_subject=row["provider_subject"],
        email=row["email"],
        display_name=row["display_name"],
    )


def _hash_secret(secret: str, salt: bytes) -> bytes:
    return hashlib.scrypt(
        secret.encode("utf-8"), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P
    )
