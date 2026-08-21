from __future__ import annotations

import math
import sqlite3
from pathlib import Path

import pytest

from synapse.memory_ledger import MemoryLedger

ALICE = "usr_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
BOB = "usr_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
DOCUMENT = "doc_0123456789abcdef0123456789"
OBSERVATION = "obs_0123456789abcdef0123456789"


def test_registers_an_immutable_evidence_identity_without_copying_content(tmp_path):
    ledger = MemoryLedger(tmp_path / "memory-ledger.db")

    first = ledger.register_evidence(ALICE, DOCUMENT, OBSERVATION, metadata={"source": "catalog"})
    second = ledger.register_evidence(ALICE, DOCUMENT, OBSERVATION, metadata={"source": "catalog"})

    assert first == second
    assert first.evidence_id.startswith("evd_")
    assert first.user_id == ALICE
    assert first.document_id == DOCUMENT
    assert first.observation_id == OBSERVATION
    assert first.metadata == {"source": "catalog"}
    assert ledger.list_evidence_bindings(ALICE) == [first]
    assert not hasattr(first, "content")


def test_evidence_registration_is_an_idempotent_append_only_event(tmp_path):
    ledger = MemoryLedger(tmp_path / "memory-ledger.db")

    evidence = ledger.register_evidence(ALICE, DOCUMENT, OBSERVATION)
    ledger.register_evidence(ALICE, DOCUMENT, OBSERVATION)

    events = ledger.list_events(ALICE, evidence.evidence_id)
    assert [(event.event_type, event.relationship_id) for event in events] == [
        ("evidence_registered", None)
    ]


def test_binds_many_representation_ids_idempotently_and_resolves_them(tmp_path):
    ledger = MemoryLedger(tmp_path / "memory-ledger.db")
    evidence = ledger.register_evidence(ALICE, DOCUMENT, OBSERVATION)

    drawer = ledger.bind_reference(ALICE, evidence.evidence_id, "mempalace_drawer", "drawer-17")
    assert ledger.bind_reference(
        ALICE, evidence.evidence_id, "mempalace_drawer", "drawer-17"
    ) == drawer
    ledger.bind_reference(ALICE, evidence.evidence_id, "wiki_note", "note:operating-model")
    ledger.bind_reference(ALICE, evidence.evidence_id, "wiki_claim", "claim:42")

    assert drawer.relationship_id.startswith("rel_")
    assert {relationship.reference_id for relationship in ledger.list_references(
        ALICE, evidence.evidence_id
    )} == {"drawer-17", "note:operating-model", "claim:42"}
    assert ledger.resolve_reference(ALICE, "mempalace_drawer", "drawer-17") == [evidence]
    assert ledger.resolve_reference(ALICE, "wiki_note", "note:operating-model") == [evidence]
    assert ledger.resolve_reference(ALICE, "wiki_claim", "claim:42") == [evidence]
    assert len(ledger.list_events(ALICE, evidence.evidence_id)) == 4


def test_status_changes_append_events_and_preserve_relationship_history(tmp_path):
    ledger = MemoryLedger(tmp_path / "memory-ledger.db")
    evidence = ledger.register_evidence(ALICE, DOCUMENT, OBSERVATION)
    relationship = ledger.bind_reference(
        ALICE, evidence.evidence_id, "mempalace_drawer", "drawer-17"
    )

    superseded = ledger.set_relationship_status(ALICE, relationship.relationship_id, "superseded")
    unchanged = ledger.set_relationship_status(ALICE, relationship.relationship_id, "superseded")
    removed = ledger.set_relationship_status(ALICE, relationship.relationship_id, "removed")

    assert superseded.status == "superseded"
    assert unchanged == superseded
    assert removed.status == "removed"
    assert [
        (event.event_type, event.status)
        for event in ledger.list_events(ALICE, evidence.evidence_id)
    ] == [
        ("evidence_registered", "active"),
        ("bound", "active"),
        ("status_changed", "superseded"),
        ("status_changed", "removed"),
    ]
    assert ledger.list_references(ALICE, evidence.evidence_id) == [removed]
    assert ledger.resolve_reference(ALICE, "mempalace_drawer", "drawer-17") == []


def test_cross_user_reads_and_writes_are_denied(tmp_path):
    ledger = MemoryLedger(tmp_path / "memory-ledger.db")
    evidence = ledger.register_evidence(ALICE, DOCUMENT, OBSERVATION)
    relationship = ledger.bind_reference(
        ALICE, evidence.evidence_id, "wiki_note", "note:private"
    )

    with pytest.raises(PermissionError):
        ledger.bind_reference(BOB, evidence.evidence_id, "wiki_claim", "claim:intrusion")
    with pytest.raises(PermissionError):
        ledger.list_references(BOB, evidence.evidence_id)
    with pytest.raises(PermissionError):
        ledger.list_events(BOB, evidence.evidence_id)
    with pytest.raises(PermissionError):
        ledger.set_relationship_status(BOB, relationship.relationship_id, "removed")
    with pytest.raises(PermissionError):
        ledger.resolve_reference(BOB, "wiki_note", "note:private")

    assert ledger.list_evidence_bindings(BOB) == []
    assert ledger.resolve_reference(ALICE, "wiki_note", "note:private") == [evidence]


@pytest.mark.parametrize(
    "metadata",
    [
        {"user_id": BOB},
        {"nested": {"document_id": "replacement"}},
        {"source_path": "/tmp/private"},
        {"filePath": "/tmp/private"},
        {"value": Path("relative/file")},
        {"value": {"not", "json"}},
        {"value": math.nan},
        {"value": [[[[[["too deep"]]]]]]},
        {"value": "x" * 1025},
        {f"key-{index}": index for index in range(65)},
    ],
)
def test_metadata_rejects_identity_overrides_paths_and_unbounded_non_json_values(
    tmp_path, metadata
):
    ledger = MemoryLedger(tmp_path / "memory-ledger.db")

    with pytest.raises(ValueError, match="metadata"):
        ledger.register_evidence(ALICE, DOCUMENT, OBSERVATION, metadata=metadata)

    assert ledger.list_evidence_bindings(ALICE) == []


def test_metadata_is_validated_for_relationships_and_copied_defensively(tmp_path):
    ledger = MemoryLedger(tmp_path / "memory-ledger.db")
    source_metadata = {"labels": ["reviewed"], "confidence": 0.9}
    evidence = ledger.register_evidence(
        ALICE, DOCUMENT, OBSERVATION, metadata=source_metadata
    )
    source_metadata["labels"].append("mutated")

    relationship = ledger.bind_reference(
        ALICE,
        evidence.evidence_id,
        "wiki_claim",
        "claim:42",
        metadata={"agent": "librarian"},
    )
    with pytest.raises(ValueError, match="metadata"):
        ledger.set_relationship_status(
            ALICE, relationship.relationship_id, "removed", metadata={"owner_user_id": BOB}
        )

    assert ledger.list_evidence_bindings(ALICE)[0].metadata == {
        "labels": ["reviewed"],
        "confidence": 0.9,
    }
    assert ledger.list_references(ALICE, evidence.evidence_id)[0].status == "active"


def test_database_enforces_immutable_identity_and_append_only_events(tmp_path):
    database = tmp_path / "memory-ledger.db"
    ledger = MemoryLedger(database)
    evidence = ledger.register_evidence(ALICE, DOCUMENT, OBSERVATION)
    ledger.bind_reference(ALICE, evidence.evidence_id, "wiki_note", "note:immutable")
    ledger.close()

    with sqlite3.connect(database) as connection:
        for statement in (
            "UPDATE evidence_bindings SET user_id = 'attacker'",
            "UPDATE evidence_bindings SET document_id = 'doc_rewritten'",
            "UPDATE evidence_bindings SET observation_id = 'obs_rewritten'",
            "UPDATE memory_ledger_events SET status = 'removed'",
            "DELETE FROM memory_ledger_events",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(statement)
            connection.rollback()

        identity = connection.execute(
            "SELECT user_id, document_id, observation_id FROM evidence_bindings"
        ).fetchone()
        event_count = connection.execute("SELECT COUNT(*) FROM memory_ledger_events").fetchone()[0]

    assert identity == (ALICE, DOCUMENT, OBSERVATION)
    assert event_count == 2


def test_database_rejects_cross_owner_relationship_rows(tmp_path):
    database = tmp_path / "memory-ledger.db"
    ledger = MemoryLedger(database)
    evidence = ledger.register_evidence(ALICE, DOCUMENT, OBSERVATION)
    ledger.close()

    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                """INSERT INTO representation_bindings
                   (relationship_id, evidence_id, user_id, representation, reference_id, metadata)
                   VALUES (?, ?, ?, 'wiki_note', 'note:intrusion', '{}')""",
                ("rel_" + "0" * 26, evidence.evidence_id, BOB),
            )


def test_identity_inputs_are_validated_and_stable_across_reopen(tmp_path):
    database = tmp_path / "memory-ledger.db"
    first_ledger = MemoryLedger(database)
    first = first_ledger.register_evidence(ALICE, DOCUMENT, OBSERVATION)
    relationship = first_ledger.bind_reference(
        ALICE, first.evidence_id, "mempalace_drawer", "drawer-17"
    )
    first_ledger.close()

    second_ledger = MemoryLedger(database)
    second = second_ledger.register_evidence(ALICE, DOCUMENT, OBSERVATION)
    rebound = second_ledger.bind_reference(
        ALICE, second.evidence_id, "mempalace_drawer", "drawer-17"
    )

    assert second.evidence_id == first.evidence_id
    assert rebound.relationship_id == relationship.relationship_id
    for user_id, document_id, observation_id in (
        ("alice", DOCUMENT, OBSERVATION),
        (ALICE, "document-1", OBSERVATION),
        (ALICE, DOCUMENT, "observation-1"),
    ):
        with pytest.raises(ValueError):
            second_ledger.register_evidence(user_id, document_id, observation_id)
