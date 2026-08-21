"""Short-lived desktop account sessions, separate from agent API keys.

Session bearer tokens are disclosed only by :meth:`SessionStore.login`. SQLite
stores an independently salted password hash, never the bearer secret.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Self

from synapse.tenancy import UserAccount

_SESSION_PREFIX: Final = "syn_session_"
_SESSION_ID_RE: Final = re.compile(r"^[A-Za-z0-9_-]{16}$")
_SCRYPT_N: Final = 2**14
_SCRYPT_R: Final = 8
_SCRYPT_P: Final = 1
SESSION_SCOPES: Final = frozenset(
    {"account.read", "account.manage", "session.revoke"}
)


@dataclass(frozen=True, slots=True)
class SessionPrincipal:
    """Immutable authenticated desktop-account identity and session metadata."""

    account: UserAccount
    session_id: str
    scopes: frozenset[str]
    created_at: datetime
    expires_at: datetime
    last_seen_at: datetime


@dataclass(frozen=True, slots=True)
class GeneratedSession:
    """One-time session credential. Its representation deliberately redacts the token."""

    session_id: str
    token: str = field(repr=False)


class SessionStore:
    """SQLite-backed desktop user sessions."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        clock: Callable[[], datetime] | None = None,
        absolute_ttl: timedelta = timedelta(hours=8),
        idle_ttl: timedelta = timedelta(minutes=30),
    ) -> None:
        if absolute_ttl <= timedelta(0) or idle_ttl <= timedelta(0):
            raise ValueError("session expiry durations must be positive")
        if idle_ttl > absolute_ttl:
            raise ValueError("idle expiry cannot exceed absolute expiry")
        self._connection = sqlite3.connect(str(db_path), check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._clock = clock or (lambda: datetime.now(UTC))
        self._absolute_ttl = absolute_ttl
        self._idle_ttl = idle_ttl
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
                CREATE TABLE IF NOT EXISTS user_sessions (
                    session_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                    secret_hash BLOB NOT NULL,
                    salt BLOB NOT NULL,
                    scopes TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    revoked_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_user_sessions_user_id
                    ON user_sessions(user_id);
                """
            )

    def login(self, user_id: str) -> GeneratedSession:
        now = self._now()
        session_id = secrets.token_urlsafe(12)
        secret = secrets.token_urlsafe(32)
        salt = secrets.token_bytes(16)
        secret_hash = _hash_secret(secret, salt)
        with self._lock, self._connection:
            exists = self._connection.execute(
                "SELECT 1 FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            if exists is None:
                raise KeyError("unknown user")
            self._connection.execute(
                """UPDATE user_sessions SET revoked_at = ?
                   WHERE user_id = ? AND revoked_at IS NULL""",
                (now.isoformat(), user_id),
            )
            self._connection.execute(
                """INSERT INTO user_sessions
                   (session_id, user_id, secret_hash, salt, scopes, created_at,
                    expires_at, last_seen_at, revoked_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)""",
                (
                    session_id,
                    user_id,
                    secret_hash,
                    salt,
                    '["account.manage","account.read","session.revoke"]',
                    now.isoformat(),
                    (now + self._absolute_ttl).isoformat(),
                    now.isoformat(),
                ),
            )
        return GeneratedSession(session_id, f"{_SESSION_PREFIX}{session_id}.{secret}")

    def authenticate(
        self, token: str, *, required_scope: str | None = None
    ) -> SessionPrincipal | None:
        if required_scope is not None and required_scope not in SESSION_SCOPES:
            raise ValueError("required_scope is not registered for desktop sessions")
        parsed = _parse_token(token)
        if parsed is None:
            return None
        session_id, secret = parsed
        now = self._now()
        with self._lock:
            try:
                self._connection.execute("BEGIN IMMEDIATE")
                row = self._connection.execute(
                    """SELECT s.user_id, s.secret_hash, s.salt, s.scopes,
                              s.created_at, s.expires_at, s.last_seen_at, s.revoked_at,
                              u.provider, u.provider_subject, u.email, u.display_name
                       FROM user_sessions AS s
                       JOIN users AS u ON u.user_id = s.user_id
                       WHERE s.session_id = ?""",
                    (session_id,),
                ).fetchone()
                if row is None:
                    self._connection.commit()
                    return None
                candidate_hash = _hash_secret(secret, row["salt"])
                if not hmac.compare_digest(candidate_hash, row["secret_hash"]):
                    self._connection.commit()
                    return None
                scopes = _decode_scopes(row["scopes"])
                created_at = datetime.fromisoformat(row["created_at"])
                expires_at = datetime.fromisoformat(row["expires_at"])
                previous_seen = datetime.fromisoformat(row["last_seen_at"])
                expired = now >= expires_at or now >= previous_seen + self._idle_ttl
                if (
                    row["revoked_at"] is not None
                    or scopes is None
                    or expired
                    or (required_scope is not None and required_scope not in scopes)
                ):
                    self._connection.commit()
                    return None
                effective_seen = max(now, previous_seen)
                cursor = self._connection.execute(
                    """UPDATE user_sessions SET last_seen_at = ?
                       WHERE session_id = ? AND last_seen_at = ? AND revoked_at IS NULL""",
                    (effective_seen.isoformat(), session_id, row["last_seen_at"]),
                )
                if cursor.rowcount != 1:  # pragma: no cover - transaction invariant
                    self._connection.rollback()
                    return None
                self._connection.commit()
            except BaseException:
                self._connection.rollback()
                raise
        return SessionPrincipal(
            account=UserAccount(
                user_id=row["user_id"],
                provider=row["provider"],
                provider_subject=row["provider_subject"],
                email=row["email"],
                display_name=row["display_name"],
            ),
            session_id=session_id,
            scopes=scopes,
            created_at=created_at,
            expires_at=expires_at,
            last_seen_at=effective_seen,
        )

    def revoke(self, user_id: str, session_id: str) -> bool:
        """Revoke one session only when the supplied user owns it."""
        with self._lock, self._connection:
            cursor = self._connection.execute(
                """UPDATE user_sessions SET revoked_at = ?
                   WHERE session_id = ? AND user_id = ? AND revoked_at IS NULL""",
                (self._now().isoformat(), session_id, user_id),
            )
        return cursor.rowcount == 1

    def revoke_all(self, user_id: str) -> int:
        """Revoke every active session owned by one user."""
        with self._lock, self._connection:
            cursor = self._connection.execute(
                """UPDATE user_sessions SET revoked_at = ?
                   WHERE user_id = ? AND revoked_at IS NULL""",
                (self._now().isoformat(), user_id),
            )
        return cursor.rowcount

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("session clock must return a timezone-aware datetime")
        return now.astimezone(UTC)


def _parse_token(token: str) -> tuple[str, str] | None:
    if not isinstance(token, str) or not token.startswith(_SESSION_PREFIX):
        return None
    body = token[len(_SESSION_PREFIX) :]
    if body.count(".") != 1:
        return None
    session_id, secret = body.split(".", 1)
    if not _SESSION_ID_RE.fullmatch(session_id) or not secret:
        return None
    return session_id, secret


def _decode_scopes(serialized: str) -> frozenset[str] | None:
    try:
        decoded = json.loads(serialized)
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(decoded, list) or any(not isinstance(scope, str) for scope in decoded):
        return None
    scopes = frozenset(decoded)
    if not scopes or not scopes <= SESSION_SCOPES or decoded != sorted(scopes):
        return None
    return scopes


def _hash_secret(secret: str, salt: bytes) -> bytes:
    return hashlib.scrypt(
        secret.encode("utf-8"), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P
    )
