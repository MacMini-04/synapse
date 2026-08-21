"""Secure short-lived desktop user-session persistence tests."""

from __future__ import annotations

import sqlite3
import threading
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta

import pytest

from synapse.tenancy import AccountStore
from synapse.user_sessions import SESSION_SCOPES, SessionPrincipal, SessionStore


class FakeClock:
    def __init__(self, value: datetime | None = None) -> None:
        self.value = value or datetime(2026, 8, 21, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.value

    def advance(self, **kwargs: float) -> None:
        self.value += timedelta(**kwargs)


def test_session_token_is_returned_once_and_never_persisted_or_represented(tmp_path):
    db_path = tmp_path / "accounts.db"
    accounts = AccountStore(db_path)
    user = accounts.upsert_user("microsoft", "subject-alice", "alice@example.com")
    sessions = SessionStore(db_path, clock=FakeClock())

    generated = sessions.login(user.user_id)

    assert generated.token.startswith(f"syn_session_{generated.session_id}.")
    assert generated.token not in repr(generated)
    with sqlite3.connect(db_path) as connection:
        row = connection.execute(
            "SELECT secret_hash, salt FROM user_sessions WHERE session_id = ?",
            (generated.session_id,),
        ).fetchone()
        dumped = "\n".join(connection.iterdump())
    assert row is not None and row[0] and row[1]
    assert generated.token not in dumped
    assert generated.token.rsplit(".", 1)[1] not in dumped
    assert SESSION_SCOPES.isdisjoint({"knowledge.read", "onedrive.execute"})


def test_authentication_returns_immutable_principal_and_advances_last_seen(tmp_path):
    db_path = tmp_path / "accounts.db"
    accounts = AccountStore(db_path)
    user = accounts.upsert_user("microsoft", "subject-alice")
    clock = FakeClock()
    sessions = SessionStore(
        db_path,
        clock=clock,
        absolute_ttl=timedelta(hours=8),
        idle_ttl=timedelta(minutes=30),
    )
    generated = sessions.login(user.user_id)
    created_at = clock.value

    clock.advance(minutes=10)
    principal = sessions.authenticate(generated.token, required_scope="account.read")

    assert principal == SessionPrincipal(
        account=user,
        session_id=generated.session_id,
        scopes=SESSION_SCOPES,
        created_at=created_at,
        expires_at=created_at + timedelta(hours=8),
        last_seen_at=clock.value,
    )
    with pytest.raises(FrozenInstanceError):
        principal.last_seen_at = created_at  # type: ignore[misc]


def test_login_rotates_prior_sessions_for_only_that_user(tmp_path):
    db_path = tmp_path / "accounts.db"
    accounts = AccountStore(db_path)
    alice = accounts.upsert_user("microsoft", "alice")
    bob = accounts.upsert_user("microsoft", "bob")
    sessions = SessionStore(db_path, clock=FakeClock())
    old_alice = sessions.login(alice.user_id)
    bob_session = sessions.login(bob.user_id)

    new_alice = sessions.login(alice.user_id)

    assert sessions.authenticate(old_alice.token) is None
    assert sessions.authenticate(new_alice.token).account == alice
    assert sessions.authenticate(bob_session.token).account == bob


def test_revoke_single_and_all_deny_cross_user_revocation(tmp_path):
    db_path = tmp_path / "accounts.db"
    accounts = AccountStore(db_path)
    alice = accounts.upsert_user("microsoft", "alice")
    bob = accounts.upsert_user("microsoft", "bob")
    sessions = SessionStore(db_path, clock=FakeClock())
    alice_session = sessions.login(alice.user_id)
    bob_session = sessions.login(bob.user_id)

    assert sessions.revoke(bob.user_id, alice_session.session_id) is False
    assert sessions.authenticate(alice_session.token) is not None
    assert sessions.revoke(alice.user_id, alice_session.session_id) is True
    assert sessions.revoke(alice.user_id, alice_session.session_id) is False
    assert sessions.authenticate(alice_session.token) is None
    assert sessions.authenticate(bob_session.token) is not None

    assert sessions.revoke_all(alice.user_id) == 0
    assert sessions.revoke_all(bob.user_id) == 1
    assert sessions.authenticate(bob_session.token) is None


def test_absolute_expiry_is_fixed_even_when_session_stays_active(tmp_path):
    db_path = tmp_path / "accounts.db"
    accounts = AccountStore(db_path)
    user = accounts.upsert_user("microsoft", "alice")
    clock = FakeClock()
    sessions = SessionStore(
        db_path, clock=clock, absolute_ttl=timedelta(hours=2), idle_ttl=timedelta(minutes=30)
    )
    generated = sessions.login(user.user_id)
    fixed_expiry = clock.value + timedelta(hours=2)

    for _ in range(4):
        clock.advance(minutes=29)
        principal = sessions.authenticate(generated.token)
        assert principal is not None and principal.expires_at == fixed_expiry
    clock.value = fixed_expiry
    assert sessions.authenticate(generated.token) is None


def test_idle_expiry_is_bounded_and_uses_last_successful_activity(tmp_path):
    db_path = tmp_path / "accounts.db"
    accounts = AccountStore(db_path)
    user = accounts.upsert_user("microsoft", "alice")
    clock = FakeClock()
    sessions = SessionStore(
        db_path, clock=clock, absolute_ttl=timedelta(hours=8), idle_ttl=timedelta(minutes=30)
    )
    generated = sessions.login(user.user_id)

    clock.advance(minutes=29)
    assert sessions.authenticate(generated.token) is not None
    clock.advance(minutes=30)
    assert sessions.authenticate(generated.token) is None


def test_secret_check_is_constant_time_and_session_scopes_reject_api_scopes(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "accounts.db"
    accounts = AccountStore(db_path)
    user = accounts.upsert_user("microsoft", "alice")
    sessions = SessionStore(db_path, clock=FakeClock())
    generated = sessions.login(user.user_id)
    from synapse import user_sessions

    calls = []
    real_compare = user_sessions.hmac.compare_digest

    def recording_compare(left: bytes, right: bytes) -> bool:
        calls.append((left, right))
        return real_compare(left, right)

    monkeypatch.setattr(user_sessions.hmac, "compare_digest", recording_compare)

    assert sessions.authenticate(generated.token + "wrong") is None
    assert len(calls) == 1
    with pytest.raises(ValueError, match="desktop sessions"):
        sessions.authenticate(generated.token, required_scope="knowledge.read")
    assert sessions.authenticate("malformed") is None


def test_concurrent_authentication_updates_last_seen_without_lost_writes(tmp_path):
    db_path = tmp_path / "accounts.db"
    accounts = AccountStore(db_path)
    user = accounts.upsert_user("microsoft", "alice")
    origin = FakeClock()
    creator = SessionStore(db_path, clock=origin)
    generated = creator.login(user.user_id)
    clocks = [FakeClock(origin.value + timedelta(seconds=offset)) for offset in range(1, 9)]
    stores = [SessionStore(db_path, clock=clock) for clock in clocks]
    barrier = threading.Barrier(len(stores))
    results: list[SessionPrincipal | None] = []
    errors: list[BaseException] = []

    def authenticate(store: SessionStore) -> None:
        try:
            barrier.wait()
            results.append(store.authenticate(generated.token))
        except Exception as exc:  # noqa: BLE001 - surface worker failures to parent
            errors.append(exc)

    threads = [threading.Thread(target=authenticate, args=(store,)) for store in stores]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(results) == len(stores) and all(result is not None for result in results)
    with sqlite3.connect(db_path) as connection:
        last_seen = connection.execute(
            "SELECT last_seen_at FROM user_sessions WHERE session_id = ?",
            (generated.session_id,),
        ).fetchone()[0]
    assert datetime.fromisoformat(last_seen) == max(clock.value for clock in clocks)


def test_schema_creation_is_idempotent_on_existing_account_database(tmp_path):
    db_path = tmp_path / "accounts.db"
    accounts = AccountStore(db_path)
    user = accounts.upsert_user("microsoft", "alice")
    first = SessionStore(db_path, clock=FakeClock())
    generated = first.login(user.user_id)
    first.close()

    reopened = SessionStore(db_path, clock=FakeClock())

    assert reopened.authenticate(generated.token) is not None
    with sqlite3.connect(db_path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(user_sessions)")}
    assert columns == {
        "session_id",
        "user_id",
        "secret_hash",
        "salt",
        "scopes",
        "created_at",
        "expires_at",
        "last_seen_at",
        "revoked_at",
    }
