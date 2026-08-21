"""Foundational multi-user identity and account persistence tests."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from synapse.tenancy import API_KEY_SCOPES, AccountStore, ApiPrincipal, UserStorageResolver


def test_provider_subject_is_identity_while_email_is_mutable(tmp_path):
    store = AccountStore(tmp_path / "accounts.db")

    original = store.upsert_user(
        provider="microsoft", provider_subject="immutable-object-id", email="old@example.com"
    )
    updated = store.upsert_user(
        provider="microsoft", provider_subject="immutable-object-id", email="new@example.com"
    )

    assert updated.user_id == original.user_id
    assert updated.provider_subject == "immutable-object-id"
    assert updated.email == "new@example.com"
    assert store.get_user(original.user_id) == updated


def test_internal_ids_are_deterministic_opaque_and_do_not_collide(tmp_path):
    first_store = AccountStore(tmp_path / "first.db")
    second_store = AccountStore(tmp_path / "second.db")

    alice = first_store.upsert_user("microsoft", "subject-alice", "same@example.com")
    bob = first_store.upsert_user("microsoft", "subject-bob", "same@example.com")
    alice_again = second_store.upsert_user("microsoft", "subject-alice", "renamed@example.com")
    other_provider = first_store.upsert_user("google", "subject-alice", "same@example.com")

    assert alice.user_id == alice_again.user_id
    assert len({alice.user_id, bob.user_id, other_provider.user_id}) == 3
    assert "subject-alice" not in alice.user_id
    assert "same@example.com" not in alice.user_id


def test_plaintext_api_secret_is_not_stored_in_sqlite(tmp_path):
    db_path = tmp_path / "accounts.db"
    store = AccountStore(db_path)
    user = store.upsert_user("microsoft", "subject-alice", "alice@example.com")

    generated = store.create_api_key(user.user_id, label="desktop client")

    store.close()
    with sqlite3.connect(db_path) as connection:
        persisted = connection.execute(
            "SELECT secret_hash, salt FROM api_keys WHERE key_id = ?", (generated.key_id,)
        ).fetchone()
        dumped = "\n".join(connection.iterdump())

    assert generated.token.startswith(f"syn_api_{generated.key_id}.")
    assert generated.token not in dumped
    assert generated.token.rsplit(".", 1)[1] not in dumped
    assert persisted is not None
    assert persisted[0] != generated.token
    assert persisted[1]


def test_user_storage_is_isolated_and_confined_to_configured_root(tmp_path):
    store = AccountStore(tmp_path / "accounts.db")
    alice = store.upsert_user("microsoft", "subject-alice", "alice@example.com")
    bob = store.upsert_user("microsoft", "subject-bob", "bob@example.com")
    configured_root = tmp_path / "tenants"
    resolver = UserStorageResolver(configured_root, store)

    alice_storage = resolver.for_user(alice.user_id)
    bob_storage = resolver.for_user(bob.user_id)

    assert alice_storage.root == configured_root.resolve() / alice.user_id
    assert bob_storage.root == configured_root.resolve() / bob.user_id
    assert alice_storage.root != bob_storage.root
    assert alice_storage.graph_tokens == alice_storage.root / "graph-tokens"
    assert alice_storage.wikis == alice_storage.root / "wikis"
    assert alice_storage.mem_palace == alice_storage.root / "mem-palace"
    assert alice_storage.resolve("wikis", "research", "note.md").is_relative_to(
        alice_storage.root
    )

    with pytest.raises(ValueError, match="escapes user storage root"):
        alice_storage.resolve("..", bob.user_id, "wikis", "private.md")
    with pytest.raises(ValueError, match="relative"):
        alice_storage.resolve(Path("/tmp/outside"))
    with pytest.raises(KeyError, match="unknown user"):
        resolver.for_user("usr_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")


def test_storage_rejects_symlinks_that_escape_user_root(tmp_path):
    store = AccountStore(tmp_path / "accounts.db")
    alice = store.upsert_user("microsoft", "subject-alice")
    storage = UserStorageResolver(tmp_path / "tenants", store).for_user(alice.user_id)
    storage.root.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (storage.root / "escape").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="escapes user storage root"):
        storage.resolve("escape", "secret.txt")


def test_ordinary_storage_paths_are_explicitly_labeled_unsafe_hints(tmp_path):
    store = AccountStore(tmp_path / "accounts.db")
    alice = store.upsert_user("microsoft", "subject-alice")
    storage = UserStorageResolver(tmp_path / "tenants", store).for_user(alice.user_id)

    assert storage.unsafe_path_hint("wikis", "note.md") == storage.resolve(
        "wikis", "note.md"
    )


def test_safe_storage_write_rejects_symlinks_in_every_path_component(tmp_path):
    store = AccountStore(tmp_path / "accounts.db")
    alice = store.upsert_user("microsoft", "subject-alice")
    storage = UserStorageResolver(tmp_path / "tenants", store).for_user(alice.user_id)
    storage.root.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (storage.root / "escape").symlink_to(outside, target_is_directory=True)

    with pytest.raises(OSError):
        storage.safe_write_text("escape", "secret.txt", content="blocked")

    assert not (outside / "secret.txt").exists()


def test_safe_storage_write_survives_directory_symlink_swap(tmp_path, monkeypatch):
    store = AccountStore(tmp_path / "accounts.db")
    alice = store.upsert_user("microsoft", "subject-alice")
    storage = UserStorageResolver(tmp_path / "tenants", store).for_user(alice.user_id)
    notes = storage.root / "notes"
    notes.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    displaced = storage.root / "notes-original"
    real_open = os.open
    swapped = False

    def swapping_open(path, flags, mode=0o777, *, dir_fd=None):
        nonlocal swapped
        if path == "note.txt" and dir_fd is not None and not swapped:
            notes.rename(displaced)
            notes.symlink_to(outside, target_is_directory=True)
            swapped = True
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", swapping_open)

    storage.safe_write_text("notes", "note.txt", content="confined")

    assert swapped
    assert not (outside / "note.txt").exists()
    assert (displaced / "note.txt").read_text() == "confined"


def test_api_keys_are_user_scoped_constant_time_verified_and_revocable(tmp_path, monkeypatch):
    store = AccountStore(tmp_path / "accounts.db")
    alice = store.upsert_user("microsoft", "subject-alice")
    bob = store.upsert_user("microsoft", "subject-bob")
    alice_key = store.create_api_key(alice.user_id)
    bob_key = store.create_api_key(bob.user_id)

    compare_calls: list[tuple[bytes, bytes]] = []
    from synapse import tenancy

    real_compare_digest = tenancy.hmac.compare_digest

    def recording_compare_digest(left: bytes, right: bytes) -> bool:
        compare_calls.append((left, right))
        return real_compare_digest(left, right)

    monkeypatch.setattr(tenancy.hmac, "compare_digest", recording_compare_digest)

    assert store.verify_api_key(alice_key.token) == alice
    assert store.verify_api_key(alice_key.token, expected_user_id=bob.user_id) is None
    assert store.verify_api_key(bob_key.token, expected_user_id=alice.user_id) is None
    assert store.verify_api_key(alice_key.token + "wrong") is None
    assert len(compare_calls) == 4

    assert store.revoke_api_key(bob.user_id, alice_key.key_id) is False
    assert store.verify_api_key(alice_key.token) == alice
    assert store.revoke_api_key(alice.user_id, alice_key.key_id) is True
    assert store.verify_api_key(alice_key.token) is None
    assert store.verify_api_key(bob_key.token) == bob


def test_malformed_api_keys_are_rejected(tmp_path):
    store = AccountStore(tmp_path / "accounts.db")

    for token in ("", "not-a-key", "syn_api_missing-dot", "syn_api_bad!key.secret"):
        assert store.verify_api_key(token) is None


def test_api_key_scopes_are_bounded_canonical_and_returned_once(tmp_path):
    store = AccountStore(tmp_path / "accounts.db")
    user = store.upsert_user("microsoft", "subject-alice")

    generated = store.create_api_key(
        user.user_id,
        scopes={"onedrive.execute", "knowledge.read", "onedrive.approve"},
    )

    assert API_KEY_SCOPES == frozenset(
        {
            "knowledge.read",
            "knowledge.search",
            "knowledge.file",
            "knowledge.maintain",
            "knowledge.locate",
            "onedrive.plan",
            "onedrive.approve",
            "onedrive.execute",
        }
    )
    assert generated.scopes == (
        "knowledge.read",
        "onedrive.approve",
        "onedrive.execute",
    )
    principal = store.authenticate_api_key(generated.token)
    assert principal == ApiPrincipal(user, generated.key_id, frozenset(generated.scopes))
    with sqlite3.connect(tmp_path / "accounts.db") as connection:
        persisted = connection.execute(
            "SELECT scopes FROM api_keys WHERE key_id = ?", (generated.key_id,)
        ).fetchone()[0]
    assert persisted == '["knowledge.read","onedrive.approve","onedrive.execute"]'

    default_key = store.create_api_key(user.user_id)
    assert default_key.scopes == ("knowledge.read",)
    for invalid in (set(), {"unknown"}, {"knowledge.read", "unknown"}):
        with pytest.raises(ValueError, match="scopes"):
            store.create_api_key(user.user_id, scopes=invalid)


def test_scopes_are_independent_and_checked_after_secret_verification(tmp_path, monkeypatch):
    store = AccountStore(tmp_path / "accounts.db")
    user = store.upsert_user("microsoft", "subject-alice")
    read_key = store.create_api_key(user.user_id, scopes={"knowledge.read"})
    execute_key = store.create_api_key(user.user_id, scopes={"onedrive.execute"})
    approve_execute_key = store.create_api_key(
        user.user_id, scopes={"onedrive.execute", "onedrive.approve"}
    )

    assert store.authenticate_api_key(read_key.token, "knowledge.read") is not None
    assert store.authenticate_api_key(read_key.token, "onedrive.execute") is None
    assert store.authenticate_api_key(read_key.token, "knowledge.maintain") is None
    assert store.authenticate_api_key(execute_key.token, "onedrive.execute") is not None
    assert store.authenticate_api_key(execute_key.token, "onedrive.approve") is None
    assert store.authenticate_api_key(approve_execute_key.token, "onedrive.approve") is not None
    with pytest.raises(ValueError, match="required_scope"):
        store.authenticate_api_key(read_key.token, "unknown")

    from synapse import tenancy

    events: list[str] = []
    real_compare_digest = tenancy.hmac.compare_digest

    def recording_compare_digest(left: bytes, right: bytes) -> bool:
        events.append("secret")
        return real_compare_digest(left, right)

    monkeypatch.setattr(tenancy.hmac, "compare_digest", recording_compare_digest)
    assert store.authenticate_api_key(read_key.token, "onedrive.execute") is None
    assert events == ["secret"]


def test_scoped_authentication_rejects_cross_user_revoked_unknown_and_malformed(tmp_path):
    store = AccountStore(tmp_path / "accounts.db")
    alice = store.upsert_user("microsoft", "subject-alice")
    bob = store.upsert_user("microsoft", "subject-bob")
    key = store.create_api_key(alice.user_id, scopes={"knowledge.read"})

    assert store.authenticate_api_key(key.token).account == alice
    assert store.verify_api_key(key.token, expected_user_id=bob.user_id) is None
    assert store.authenticate_api_key("syn_api_aaaaaaaaaaaaaaaa.wrong") is None
    assert store.authenticate_api_key("malformed") is None
    assert store.revoke_api_key(bob.user_id, key.key_id) is False
    assert store.revoke_api_key(alice.user_id, key.key_id) is True
    assert store.authenticate_api_key(key.token) is None


def test_existing_api_keys_table_is_migrated_without_data_loss(tmp_path):
    db_path = tmp_path / "accounts.db"
    user_id = "usr_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    with sqlite3.connect(db_path) as connection:
        connection.executescript(
            """
            CREATE TABLE users (
                user_id TEXT PRIMARY KEY, provider TEXT NOT NULL,
                provider_subject TEXT NOT NULL, email TEXT, display_name TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                UNIQUE(provider, provider_subject)
            );
            CREATE TABLE api_keys (
                key_id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(user_id),
                label TEXT, secret_hash BLOB NOT NULL, salt BLOB NOT NULL,
                created_at TEXT NOT NULL, revoked_at TEXT
            );
            """
        )
        connection.execute(
            "INSERT INTO users VALUES (?, 'microsoft', 'legacy', NULL, NULL, 'now', 'now')",
            (user_id,),
        )
        connection.execute(
            "INSERT INTO api_keys VALUES ('legacy-key', ?, 'keep me', x'01', x'02', 'now', NULL)",
            (user_id,),
        )

    store = AccountStore(db_path)
    store.close()
    with sqlite3.connect(db_path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(api_keys)")}
        row = connection.execute(
            "SELECT label, secret_hash, salt, scopes FROM api_keys WHERE key_id = 'legacy-key'"
        ).fetchone()
    assert "scopes" in columns
    assert row == ("keep me", b"\x01", b"\x02", '["knowledge.read"]')
