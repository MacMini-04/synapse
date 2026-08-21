"""User-scoped knowledge-product specification store tests."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import FrozenInstanceError

import pytest

from synapse.knowledge_products import KnowledgeProductStore
from synapse.tenancy import AccountStore


def _accounts(tmp_path):
    accounts = AccountStore(tmp_path / "accounts.db")
    alice = accounts.upsert_user("microsoft", "subject-alice", "alice@example.com")
    bob = accounts.upsert_user("microsoft", "subject-bob", "bob@example.com")
    return accounts, alice, bob


def test_create_persists_a_complete_user_scoped_specification(tmp_path):
    accounts, alice, _ = _accounts(tmp_path)
    store = KnowledgeProductStore(tmp_path / "knowledge-products.db", accounts)

    product = store.create(
        alice.user_id,
        request="Maintain active deals from my inbox",
        source_selectors={"source": "email", "folders": ["Inbox"], "query": "active deal"},
        desired_views=[{"name": "pipeline", "group_by": "stage"}],
        update_cadence="hourly",
        citation_policy="source-link-required",
    )

    assert re.fullmatch(r"kpr_[A-Za-z0-9_-]{20,}", product.product_id)
    assert re.fullmatch(r"kpw_[a-z2-7]{32}", product.destination_wiki_id)
    assert alice.user_id not in product.product_id
    assert alice.user_id not in product.destination_wiki_id
    assert product.owner_user_id == alice.user_id
    assert product.request == "Maintain active deals from my inbox"
    assert product.source_selectors == {
        "source": "email",
        "folders": ["Inbox"],
        "query": "active deal",
    }
    assert product.desired_views == [{"name": "pipeline", "group_by": "stage"}]
    assert product.update_cadence == "hourly"
    assert product.citation_policy == "source-link-required"
    assert product.status == "active"
    assert product.revision == 1
    assert product.created_at == product.updated_at
    assert store.get(alice.user_id, product.product_id) == product
    assert store.list(alice.user_id) == [product]


def test_cross_user_reads_are_denied_without_disclosing_existence(tmp_path):
    accounts, alice, bob = _accounts(tmp_path)
    store = KnowledgeProductStore(tmp_path / "knowledge-products.db", accounts)
    product = store.create(
        alice.user_id,
        request="Maintain active deals from my inbox",
        source_selectors={"source": "email"},
        desired_views=[],
        update_cadence="hourly",
        citation_policy="source-link-required",
    )

    with pytest.raises(KeyError, match="knowledge product not found"):
        store.get(bob.user_id, product.product_id)


def test_list_returns_only_products_owned_by_the_requesting_user(tmp_path):
    accounts, alice, bob = _accounts(tmp_path)
    store = KnowledgeProductStore(tmp_path / "knowledge-products.db", accounts)
    alice_product = store.create(
        alice.user_id,
        request="Alice inbox",
        source_selectors={"source": "email"},
        desired_views=[],
        update_cadence="hourly",
        citation_policy="source-link-required",
    )
    bob_product = store.create(
        bob.user_id,
        request="Bob inbox",
        source_selectors={"source": "email"},
        desired_views=[],
        update_cadence="daily",
        citation_policy="source-link-required",
    )

    assert store.list(alice.user_id) == [alice_product]
    assert store.list(bob.user_id) == [bob_product]
    assert alice_product.destination_wiki_id != bob_product.destination_wiki_id


@pytest.mark.parametrize(
    "selectors",
    [
        {"user_id": "usr_attacker"},
        {"nested": {"accountId": "other-account"}},
        {"mailbox_path": "/another/users/mail"},
        {"destination-wiki-id": "chosen-by-client"},
        {"owner": "someone-else"},
        {"tenant_id": "other-tenant"},
    ],
)
def test_source_selectors_reject_identity_and_path_overrides(tmp_path, selectors):
    accounts, alice, _ = _accounts(tmp_path)
    store = KnowledgeProductStore(tmp_path / "knowledge-products.db", accounts)

    with pytest.raises(ValueError, match="server-derived"):
        store.create(
            alice.user_id,
            request="Maintain active deals",
            source_selectors=selectors,
            desired_views=[],
            update_cadence="hourly",
            citation_policy="source-link-required",
        )


def test_update_and_cancel_append_complete_revision_history(tmp_path):
    accounts, alice, _ = _accounts(tmp_path)
    store = KnowledgeProductStore(tmp_path / "knowledge-products.db", accounts)
    created = store.create(
        alice.user_id,
        request="Active deals from my inbox",
        source_selectors={"source": "email", "folders": ["Inbox"]},
        desired_views=[{"name": "list"}],
        update_cadence="hourly",
        citation_policy="source-link-required",
    )

    updated = store.update(
        alice.user_id,
        created.product_id,
        request="Active enterprise deals from my inbox",
        source_selectors={"source": "email", "folders": ["Inbox"], "min_value": 10000},
        desired_views=[{"name": "pipeline", "group_by": "stage"}],
        update_cadence="every-30-minutes",
    )
    cancelled = store.cancel(alice.user_id, created.product_id)
    history = store.history(alice.user_id, created.product_id)

    assert updated.owner_user_id == created.owner_user_id
    assert updated.product_id == created.product_id
    assert updated.destination_wiki_id == created.destination_wiki_id
    assert updated.citation_policy == created.citation_policy
    assert updated.revision == 2
    assert cancelled.status == "cancelled"
    assert cancelled.revision == 3
    assert cancelled.created_at == created.created_at
    assert cancelled.updated_at >= created.updated_at
    assert [event.event_type for event in history] == ["created", "updated", "cancelled"]
    assert [event.revision for event in history] == [1, 2, 3]
    assert all(event.product_id == created.product_id for event in history)
    assert all(event.actor_user_id == alice.user_id for event in history)
    assert history[0].snapshot.request == created.request
    assert history[1].snapshot == updated
    assert history[1].changes == {
        "request": "Active enterprise deals from my inbox",
        "source_selectors": {
            "source": "email",
            "folders": ["Inbox"],
            "min_value": 10000,
        },
        "desired_views": [{"name": "pipeline", "group_by": "stage"}],
        "update_cadence": "every-30-minutes",
    }
    assert history[2].snapshot == cancelled
    assert history[2].changes == {"status": "cancelled"}


def test_specification_data_is_defensively_copied(tmp_path):
    accounts, alice, _ = _accounts(tmp_path)
    store = KnowledgeProductStore(tmp_path / "knowledge-products.db", accounts)
    selectors = {"source": "email", "folders": ["Inbox"]}
    views = [{"name": "list"}]

    created = store.create(
        alice.user_id,
        request="Active deals",
        source_selectors=selectors,
        desired_views=views,
        update_cadence="hourly",
        citation_policy="source-link-required",
    )
    selectors["folders"].append("Archive")
    views[0]["name"] = "mutated"

    assert created.source_selectors == {"source": "email", "folders": ["Inbox"]}
    assert created.desired_views == [{"name": "list"}]
    assert store.get(alice.user_id, created.product_id) == created
    assert store.history(alice.user_id, created.product_id)[0].snapshot == created


def test_owner_and_server_derived_identifiers_are_immutable(tmp_path):
    accounts, alice, bob = _accounts(tmp_path)
    db_path = tmp_path / "knowledge-products.db"
    store = KnowledgeProductStore(db_path, accounts)
    product = store.create(
        alice.user_id,
        request="Active deals",
        source_selectors={"source": "email"},
        desired_views=[],
        update_cadence="hourly",
        citation_policy="source-link-required",
    )

    with pytest.raises(FrozenInstanceError):
        product.owner_user_id = bob.user_id  # type: ignore[misc]
    with sqlite3.connect(db_path) as connection, pytest.raises(
        sqlite3.IntegrityError, match="immutable"
    ):
        connection.execute(
            "UPDATE knowledge_products SET owner_user_id = ? WHERE product_id = ?",
            (bob.user_id, product.product_id),
        )

    assert store.get(alice.user_id, product.product_id).owner_user_id == alice.user_id


def test_cross_user_updates_cancellation_and_history_are_denied(tmp_path):
    accounts, alice, bob = _accounts(tmp_path)
    store = KnowledgeProductStore(tmp_path / "knowledge-products.db", accounts)
    product = store.create(
        alice.user_id,
        request="Alice deals",
        source_selectors={"source": "email"},
        desired_views=[],
        update_cadence="hourly",
        citation_policy="source-link-required",
    )

    denied_operations = (
        lambda: store.update(bob.user_id, product.product_id, request="stolen"),
        lambda: store.cancel(bob.user_id, product.product_id),
        lambda: store.history(bob.user_id, product.product_id),
    )
    for operation in denied_operations:
        with pytest.raises(KeyError, match="knowledge product not found"):
            operation()

    assert store.get(alice.user_id, product.product_id) == product
    assert [event.event_type for event in store.history(alice.user_id, product.product_id)] == [
        "created"
    ]


@pytest.mark.parametrize(
    "selectors",
    [
        {"query": ("not", "a", "json", "array")},
        {"query": b"bytes"},
        {"score": float("nan")},
        {1: "non-string-key"},
    ],
)
def test_source_selectors_reject_non_json_compatible_data(tmp_path, selectors):
    accounts, alice, _ = _accounts(tmp_path)
    store = KnowledgeProductStore(tmp_path / "knowledge-products.db", accounts)

    with pytest.raises((TypeError, ValueError), match="JSON-compatible"):
        store.create(
            alice.user_id,
            request="Active deals",
            source_selectors=selectors,
            desired_views=[],
            update_cadence="hourly",
            citation_policy="source-link-required",
        )


def test_destination_wiki_ids_are_unique_within_an_owner(tmp_path):
    accounts, alice, _ = _accounts(tmp_path)
    store = KnowledgeProductStore(tmp_path / "knowledge-products.db", accounts)
    products = [
        store.create(
            alice.user_id,
            request=f"Knowledge product {index}",
            source_selectors={"source": "email"},
            desired_views=[],
            update_cadence="daily",
            citation_policy="source-link-required",
        )
        for index in range(20)
    ]

    assert len({product.product_id for product in products}) == 20
    assert len({product.destination_wiki_id for product in products}) == 20


def test_revision_events_cannot_be_changed_or_deleted(tmp_path):
    accounts, alice, _ = _accounts(tmp_path)
    db_path = tmp_path / "knowledge-products.db"
    store = KnowledgeProductStore(db_path, accounts)
    product = store.create(
        alice.user_id,
        request="Active deals",
        source_selectors={"source": "email"},
        desired_views=[],
        update_cadence="hourly",
        citation_policy="source-link-required",
    )

    for statement in (
        "UPDATE knowledge_product_events SET event_type = 'tampered'",
        "DELETE FROM knowledge_product_events",
    ):
        with sqlite3.connect(db_path) as connection, pytest.raises(
            sqlite3.IntegrityError, match="append-only"
        ):
            connection.execute(statement)

    history = store.history(alice.user_id, product.product_id)
    assert [event.event_type for event in history] == ["created"]
