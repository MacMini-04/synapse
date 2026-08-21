from __future__ import annotations

from dataclasses import replace

import pytest

from synapse.catalog import DocumentCatalog, SourceItem
from synapse.memory_ledger import MemoryLedger
from synapse.source_minting import (
    ExtractedContent,
    SourceMintingCoordinator,
    SourceProjection,
)
from synapse.tenancy import internal_user_id

ALICE = internal_user_id("microsoft", "alice-subject")
BOB = internal_user_id("microsoft", "bob-subject")


class RecordingPort:
    def __init__(self, prefix: str) -> None:
        self.prefix = prefix
        self.calls: list[SourceProjection] = []
        self.failures = 0

    def write(self, projection: SourceProjection) -> str:
        self.calls.append(projection)
        if self.failures:
            self.failures -= 1
            raise RuntimeError("projection unavailable")
        return f"{self.prefix}:{projection.observation_id}"


class RecordingExtractor:
    def __init__(self, result: ExtractedContent | None) -> None:
        self.result = result
        self.calls: list[tuple[SourceItem, bytes]] = []

    def extract(self, item: SourceItem, content: bytes) -> ExtractedContent | None:
        self.calls.append((item, content))
        return self.result


def source_item(*, version: int = 1, mime_type: str = "application/pdf") -> SourceItem:
    return SourceItem(
        source_system="microsoft-onedrive",
        source_key="drive/d1/item/i1",
        source_uri="https://onedrive.example/item/i1",
        original_name="Plan.pdf",
        size_bytes=11 if version == 1 else 12,
        modified_ns=version,
        mime_type=mime_type,
        metadata={"etag": f"v{version}"},
    )


def coordinator(tmp_path, *, extractor=None, include_wiki=True):
    catalog = DocumentCatalog(tmp_path / "catalog.db")
    ledger = MemoryLedger(tmp_path / "ledger.db")
    search = RecordingPort("search")
    palace = RecordingPort("drawer")
    wiki = RecordingPort("card")
    librarian = RecordingPort("curation")
    minting = SourceMintingCoordinator(
        catalog,
        ledger,
        tmp_path / "minting.db",
        search_index_writer=search,
        mempalace_filer=palace,
        wiki_source_writer=wiki if include_wiki else None,
        librarian=librarian,
        extractor=extractor,
        max_content_bytes=64,
    )
    return minting, catalog, ledger, search, palace, wiki, librarian


def test_mint_commits_catalog_evidence_and_durable_outbox_without_sync_projections(tmp_path):
    extractor = RecordingExtractor(
        ExtractedContent(b"extracted text", "text/plain", "pdf-text", "pages 1-2 of 2")
    )
    minting, catalog, ledger, search, palace, wiki, librarian = coordinator(
        tmp_path, extractor=extractor
    )
    item = source_item()

    result = minting.mint(ALICE, "project-wiki", item, content=b"pdf bytes")

    assert result.status == "created"
    assert result.durable is True
    assert result.observation.record.source_uri == item.source_uri
    assert result.evidence.document_id == result.observation.record.document_id
    assert result.evidence.observation_id == result.observation.observation_id
    assert catalog.count_documents() == 1
    assert ledger.list_evidence_bindings(ALICE) == [result.evidence]
    assert {job.projection for job in result.jobs} == {
        "search_index",
        "mempalace",
        "wiki_source_card",
        "librarian",
    }
    assert all(job.status == "pending" for job in result.jobs)
    assert search.calls == palace.calls == wiki.calls == librarian.calls == []
    assert extractor.calls == [(item, b"pdf bytes")]


def test_same_version_is_idempotent_and_changed_version_mints_new_observation(tmp_path):
    minting, catalog, ledger, *_ = coordinator(tmp_path)

    first = minting.mint(ALICE, "project-wiki", source_item(), content=b"version one")
    repeated = minting.mint(ALICE, "project-wiki", source_item(), content=b"version one")
    changed = minting.mint(ALICE, "project-wiki", source_item(version=2), content=b"version two")

    assert repeated.status == "unchanged"
    assert repeated.observation == first.observation
    assert repeated.evidence == first.evidence
    assert repeated.jobs == first.jobs
    assert changed.status == "updated"
    assert changed.observation.record.document_id == first.observation.record.document_id
    assert changed.observation.observation_id != first.observation.observation_id
    assert changed.evidence.evidence_id != first.evidence.evidence_id
    assert len(catalog.list_observation_entries(first.observation.record.document_id)) == 2
    assert len(ledger.list_evidence_bindings(ALICE)) == 2
    assert len(minting.list_jobs(ALICE)) == 8


def test_projection_failures_are_retryable_and_bind_palace_and_wiki_provenance(tmp_path):
    minting, _, ledger, search, palace, wiki, librarian = coordinator(tmp_path)
    result = minting.mint(ALICE, "project-wiki", source_item(), content=b"verbatim")
    palace.failures = 1

    first_pass = minting.run_projection_jobs(ALICE)

    by_projection = {job.projection: job for job in first_pass}
    assert by_projection["mempalace"].status == "failed"
    assert by_projection["mempalace"].attempts == 1
    assert by_projection["search_index"].status == "completed"
    assert by_projection["wiki_source_card"].status == "completed"
    assert by_projection["librarian"].status == "completed"
    assert result.durable is True

    second_pass = minting.run_projection_jobs(ALICE)

    assert len(second_pass) == 1
    assert second_pass[0].projection == "mempalace"
    assert second_pass[0].status == "completed"
    assert second_pass[0].attempts == 2
    references = ledger.list_references(ALICE, result.evidence.evidence_id)
    assert {(ref.representation, ref.reference_id) for ref in references} == {
        ("mempalace_drawer", f"drawer:{result.observation.observation_id}"),
        ("wiki_note", f"card:{result.observation.observation_id}"),
    }
    palace_projection = palace.calls[-1]
    assert palace_projection.content == b"verbatim"
    assert palace_projection.extraction_method == "verbatim"
    assert palace_projection.extraction_coverage == "complete"
    assert palace_projection.source_url == source_item().source_uri


def test_crash_after_catalog_or_evidence_is_idempotently_resumed(tmp_path, monkeypatch):
    minting, catalog, ledger, *_ = coordinator(tmp_path)
    original_register = ledger.register_evidence
    register_calls = 0

    def fail_first_registration(*args, **kwargs):
        nonlocal register_calls
        register_calls += 1
        if register_calls == 1:
            raise RuntimeError("ledger crash")
        return original_register(*args, **kwargs)

    monkeypatch.setattr(ledger, "register_evidence", fail_first_registration)
    with pytest.raises(RuntimeError, match="ledger crash"):
        minting.mint(ALICE, "project", source_item(), content=b"bytes")

    assert catalog.count_documents() == 1
    assert len(catalog.list_observation_entries()) == 1
    assert ledger.list_evidence_bindings(ALICE) == []
    assert minting.list_jobs(ALICE) == []

    resumed = minting.mint(ALICE, "project", source_item(), content=b"bytes")

    assert resumed.status == "unchanged"
    assert len(ledger.list_evidence_bindings(ALICE)) == 1
    assert len(resumed.jobs) == 4


def test_crash_after_evidence_before_outbox_is_idempotently_resumed(tmp_path, monkeypatch):
    minting, catalog, ledger, *_ = coordinator(tmp_path)
    original_enqueue = minting._enqueue
    enqueue_calls = 0

    def fail_first_enqueue(*args, **kwargs):
        nonlocal enqueue_calls
        enqueue_calls += 1
        if enqueue_calls == 1:
            raise RuntimeError("outbox crash")
        return original_enqueue(*args, **kwargs)

    monkeypatch.setattr(minting, "_enqueue", fail_first_enqueue)
    with pytest.raises(RuntimeError, match="outbox crash"):
        minting.mint(ALICE, "project", source_item(), content=b"bytes")

    assert catalog.count_documents() == 1
    assert len(ledger.list_evidence_bindings(ALICE)) == 1
    assert minting.list_jobs(ALICE) == []

    resumed = minting.mint(ALICE, "project", source_item(), content=b"bytes")

    assert resumed.status == "unchanged"
    assert len(ledger.list_evidence_bindings(ALICE)) == 1
    assert len(resumed.jobs) == 4


def test_projection_write_then_binding_crash_retries_without_losing_outbox(
    tmp_path, monkeypatch
):
    minting, _, ledger, _, palace, _, _ = coordinator(tmp_path)
    result = minting.mint(ALICE, "project", source_item(), content=b"bytes")
    original_bind = ledger.bind_reference
    bind_calls = 0

    def fail_first_palace_bind(user_id, evidence_id, representation, reference_id, **kwargs):
        nonlocal bind_calls
        if representation == "mempalace_drawer" and bind_calls == 0:
            bind_calls += 1
            raise RuntimeError("binding crash")
        return original_bind(user_id, evidence_id, representation, reference_id, **kwargs)

    monkeypatch.setattr(ledger, "bind_reference", fail_first_palace_bind)
    first = minting.run_projection_jobs(ALICE)
    palace_first = next(job for job in first if job.projection == "mempalace")

    assert palace_first.status == "failed"
    assert next(job for job in first if job.projection == "librarian").status == "completed"
    retried = minting.run_projection_jobs(ALICE)

    assert retried == [
        next(job for job in minting.list_jobs(ALICE) if job.projection == "mempalace")
    ]
    assert retried[0].status == "completed"
    assert len(palace.calls) == 2
    assert ledger.resolve_reference(
        ALICE, "mempalace_drawer", f"drawer:{result.observation.observation_id}"
    ) == [result.evidence]


def test_optional_wiki_projection_avoids_markdown_card_job(tmp_path):
    minting, _, _, _, _, wiki, _ = coordinator(tmp_path, include_wiki=False)

    result = minting.mint(ALICE, "inbox", source_item(), content=b"email body")
    minting.run_projection_jobs(ALICE)

    assert {job.projection for job in result.jobs} == {
        "search_index",
        "mempalace",
        "librarian",
    }
    assert wiki.calls == []


def test_user_and_wiki_scopes_are_isolated_without_mutating_source_item(tmp_path):
    minting, catalog, ledger, *_ = coordinator(tmp_path)
    item = source_item()
    original = replace(item)

    alice_project = minting.mint(ALICE, "project", item, content=b"same")
    bob_project = minting.mint(BOB, "project", item, content=b"same")
    alice_other = minting.mint(ALICE, "other", item, content=b"same")

    assert item == original
    assert alice_project.observation.record.document_id == bob_project.observation.record.document_id
    assert alice_project.evidence.evidence_id != bob_project.evidence.evidence_id
    assert alice_other.observation.record.document_id != alice_project.observation.record.document_id
    assert len(catalog.list_documents()) == 2
    assert {evidence.evidence_id for evidence in ledger.list_evidence_bindings(ALICE)} == {
        alice_project.evidence.evidence_id,
        alice_other.evidence.evidence_id,
    }
    assert ledger.list_evidence_bindings(BOB) == [bob_project.evidence]


def test_unsupported_content_is_preserved_verbatim_and_content_is_bounded(tmp_path):
    extractor = RecordingExtractor(None)
    minting, *_ = coordinator(tmp_path, extractor=extractor)
    item = source_item(mime_type="application/x-unknown")

    result = minting.mint(ALICE, "project", item, content=b"opaque bytes")
    minting.run_projection_jobs(ALICE)
    palace_job = next(job for job in result.jobs if job.projection == "mempalace")
    palace_projection = minting.get_projection(ALICE, palace_job.job_id)

    assert palace_projection.content == b"opaque bytes"
    assert palace_projection.extraction_method == "verbatim"
    assert palace_projection.extraction_coverage == "complete"
    with pytest.raises(ValueError, match="content limit"):
        minting.mint(ALICE, "project", source_item(version=2), content=b"x" * 65)


def test_deletion_marks_catalog_missing_and_appends_ledger_event_without_history_loss(tmp_path):
    minting, catalog, ledger, *_ = coordinator(tmp_path)
    result = minting.mint(ALICE, "project", source_item(), content=b"source")

    missing = minting.mark_missing(ALICE, "project", "microsoft-onedrive", "drive/d1/item/i1")
    repeated = minting.mark_missing(
        ALICE, "project", "microsoft-onedrive", "drive/d1/item/i1"
    )

    assert missing is not None and missing.ingest_status == "missing"
    assert repeated == missing
    assert catalog.list_observation_entries(missing.document_id) == [result.observation]
    events = ledger.list_events(ALICE, result.evidence.evidence_id)
    assert [event.event_type for event in events].count("source_missing") == 1
    assert ledger.list_evidence_bindings(ALICE) == [result.evidence]
