from __future__ import annotations

import json
import os

from synapse.catalog import (
    CatalogUpsertResult,
    DocumentCatalog,
    HashMode,
    ObservationEntry,
    SourceItem,
    emit_wiki_scaffold,
    mint_document_id,
)


def test_mint_document_id_is_stable_and_namespaced():
    first = mint_document_id("sharepoint", "tenant/site/drive/item-123")
    second = mint_document_id("sharepoint", "tenant/site/drive/item-123")
    other = mint_document_id("local", "tenant/site/drive/item-123")

    assert first == second
    assert first.startswith("doc_")
    assert len(first) == 30
    assert first != other


def test_catalog_upserts_source_item_idempotently(tmp_path):
    catalog = DocumentCatalog(tmp_path / "catalog.db")
    item = SourceItem(
        source_system="sharepoint",
        source_key="tenant/site/drive/item-123",
        source_uri="https://example.sharepoint.com/item-123",
        original_name="Board Minutes.pdf",
        size_bytes=42,
        modified_ns=123,
        mime_type="application/pdf",
        metadata={"etag": "v1"},
    )

    first = catalog.upsert("governance", item)
    second = catalog.upsert("governance", item)

    assert first.document_id == second.document_id
    assert catalog.count_documents() == 1
    assert first.rename_status == "not_proposed"
    assert first.ingest_status == "inventoried"
    assert first.original_name == "Board Minutes.pdf"
    assert first.metadata == {"etag": "v1"}
    observations = catalog.list_observations(first.document_id)
    assert len(observations) == 1
    assert observations[0].document_id == first.document_id


def test_public_observation_upsert_returns_identity_record_and_status(tmp_path):
    catalog = DocumentCatalog(tmp_path / "catalog.db")
    item = SourceItem(
        "sharepoint", "tenant/site/item-1", "https://example/item-1", "one.txt", 3, 1
    )

    created = catalog.upsert_observation("governance", item)
    unchanged = catalog.upsert_observation("governance", item)
    updated = catalog.upsert_observation(
        "governance",
        SourceItem(
            "sharepoint", "tenant/site/item-1", "https://example/item-1", "one.txt", 7, 2
        ),
    )

    assert isinstance(created, CatalogUpsertResult)
    assert isinstance(created.entry, ObservationEntry)
    assert created.status == "created"
    assert unchanged.status == "unchanged"
    assert unchanged.entry == created.entry
    assert updated.status == "updated"
    assert updated.entry.record.document_id == created.entry.record.document_id
    assert updated.entry.observation_id != created.entry.observation_id
    assert catalog.list_observation_entries(created.entry.record.document_id) == [
        created.entry,
        updated.entry,
    ]


def test_public_missing_api_preserves_observation_history(tmp_path):
    catalog = DocumentCatalog(tmp_path / "catalog.db")
    created = catalog.upsert_observation(
        "governance",
        SourceItem("sharepoint", "item-1", "https://example/item-1", "one.txt", 3, 1),
    )

    missing = catalog.mark_source_missing("governance", "sharepoint", "item-1")
    repeated = catalog.mark_source_missing("governance", "sharepoint", "item-1")

    assert missing is not None
    assert missing.ingest_status == "missing"
    assert repeated == missing
    assert catalog.list_observation_entries(missing.document_id) == [created.entry]
    assert [event["event_type"] for event in catalog.list_events(missing.document_id)] == [
        "inventory_created",
        "inventory_missing",
    ]


def test_same_source_locator_is_isolated_across_wikis(tmp_path):
    catalog = DocumentCatalog(tmp_path / "catalog.db")
    item = SourceItem("sharepoint", "tenant/site/drive/item-123", "https://example/item", "x.pdf", 1, 1)

    first = catalog.upsert("hip", item)
    second = catalog.upsert("hog", item)

    assert first.document_id != second.document_id
    assert catalog.count_documents() == 2


def test_source_identity_is_canonicalized_before_lookup(tmp_path):
    catalog = DocumentCatalog(tmp_path / "catalog.db")
    first = catalog.upsert(
        "documents",
        SourceItem(" SharePoint ", " item-123 ", "https://example/item", "x.pdf", 1, 1),
    )
    second = catalog.upsert(
        "documents",
        SourceItem("sharepoint", "item-123", "https://example/item", "x.pdf", 1, 1),
    )

    assert first.document_id == second.document_id
    assert catalog.count_documents() == 1


def test_local_inventory_is_resumable_and_does_not_follow_symlinks(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    (root / "a.txt").write_text("alpha", encoding="utf-8")
    nested = root / "nested"
    nested.mkdir()
    (nested / "b.txt").write_text("beta", encoding="utf-8")
    (root / "linked.txt").symlink_to(root / "a.txt")

    catalog = DocumentCatalog(tmp_path / "catalog.db")
    first = catalog.inventory_local(root, wiki_id="documents", hash_mode=HashMode.NONE)
    second = catalog.inventory_local(root, wiki_id="documents", hash_mode=HashMode.NONE)

    assert first.discovered == 2
    assert first.created == 2
    assert first.skipped_symlinks == 1
    assert second.discovered == 2
    assert second.created == 0
    assert second.unchanged == 2
    assert catalog.count_documents() == 2
    assert all(record.sha256 is None for record in catalog.list_documents())


def test_inventory_marks_disappeared_source_missing_and_restores_it(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    source = root / "a.txt"
    source.write_text("alpha", encoding="utf-8")
    catalog = DocumentCatalog(tmp_path / "catalog.db")
    catalog.inventory_local(root, wiki_id="documents", hash_mode=HashMode.FULL)
    record = catalog.list_documents()[0]

    source.unlink()
    missing_result = catalog.inventory_local(root, wiki_id="documents")
    missing = catalog.get(record.document_id)

    assert missing_result.missing == 1
    assert missing.ingest_status == "missing"
    assert len(catalog.list_observations(record.document_id)) == 1
    assert catalog.list_events(record.document_id)[-1]["event_type"] == "inventory_missing"

    source.write_text("alpha", encoding="utf-8")
    restored_result = catalog.inventory_local(root, wiki_id="documents", hash_mode=HashMode.FULL)
    restored = catalog.get(record.document_id)

    assert restored_result.updated == 1
    assert restored.ingest_status == "inventoried"


def test_full_hash_groups_duplicate_content_without_renaming_sources(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    (root / "first.txt").write_text("same bytes", encoding="utf-8")
    (root / "second.txt").write_text("same bytes", encoding="utf-8")

    catalog = DocumentCatalog(tmp_path / "catalog.db")
    result = catalog.inventory_local(root, wiki_id="documents", hash_mode=HashMode.FULL)
    records = catalog.list_documents()

    assert result.discovered == 2
    assert len({record.sha256 for record in records}) == 1
    assert records[0].sha256
    assert records[0].duplicate_group == records[1].duplicate_group
    assert {p.name for p in root.iterdir()} == {"first.txt", "second.txt"}


def test_metadata_only_rescan_preserves_hash_for_unchanged_version(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    (root / "a.txt").write_text("same bytes", encoding="utf-8")
    catalog = DocumentCatalog(tmp_path / "catalog.db")
    catalog.inventory_local(root, wiki_id="documents", hash_mode=HashMode.FULL)
    before = catalog.list_documents()[0]

    catalog.inventory_local(root, wiki_id="documents", hash_mode=HashMode.NONE)
    after = catalog.list_documents()[0]

    assert after.sha256 == before.sha256
    assert after.duplicate_group == before.duplicate_group


def test_quick_rescan_clears_stale_full_hash_when_bytes_change(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    source = root / "a.txt"
    source.write_text("aaaa", encoding="utf-8")
    catalog = DocumentCatalog(tmp_path / "catalog.db")
    catalog.inventory_local(root, wiki_id="documents", hash_mode=HashMode.FULL)
    before = catalog.list_documents()[0]
    original_stat = source.stat()

    source.write_text("bbbb", encoding="utf-8")
    source.touch()
    os.utime(source, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    catalog.inventory_local(root, wiki_id="documents", hash_mode=HashMode.QUICK)
    after = catalog.list_documents()[0]

    assert before.sha256
    assert before.quick_fingerprint
    assert after.sha256 is None
    assert after.quick_fingerprint != before.quick_fingerprint
    assert after.duplicate_group == f"quick:{after.quick_fingerprint}"


def test_inventory_rejects_file_that_changes_during_hash(tmp_path, monkeypatch):
    import synapse.catalog as catalog_module

    root = tmp_path / "source"
    root.mkdir()
    source = root / "changing.txt"
    source.write_text("before", encoding="utf-8")
    original_hash = catalog_module._full_hash

    def hash_then_change(path):
        digest = original_hash(path)
        path.write_text("after and different size", encoding="utf-8")
        return digest

    monkeypatch.setattr(catalog_module, "_full_hash", hash_then_change)
    catalog = DocumentCatalog(tmp_path / "catalog.db")
    result = catalog.inventory_local(root, wiki_id="documents", hash_mode=HashMode.FULL)

    assert catalog.count_documents() == 0
    assert len(result.errors) == 1
    assert "changed while hashing" in result.errors[0]


def test_manifest_and_wiki_scaffold_are_deterministic_and_provenanced(tmp_path):
    catalog = DocumentCatalog(tmp_path / "catalog.db")
    catalog.upsert(
        "governance",
        SourceItem(
            source_system="sharepoint",
            source_key="tenant/site/drive/item-123",
            source_uri="https://example.sharepoint.com/item-123",
            original_name="Board Minutes.pdf",
            size_bytes=42,
            modified_ns=123,
            mime_type="application/pdf",
            sha256="a" * 64,
        ),
    )

    manifest = tmp_path / "manifest.jsonl"
    catalog.export_manifest(manifest)
    rows = [json.loads(line) for line in manifest.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["schema_version"] == "1.0"
    assert rows[0]["source_key"] == "tenant/site/drive/item-123"
    assert rows[0]["original_name"] == "Board Minutes.pdf"

    wiki = tmp_path / "wiki"
    written = emit_wiki_scaffold(wiki, catalog.list_documents(), domain="Enterprise documents")
    cards = list((wiki / "raw" / "sources" / rows[0]["document_id"]).glob("*.md"))
    assert len(cards) == 1
    card = cards[0]

    assert wiki / "SCHEMA.md" in written
    assert wiki / "index.md" in written
    assert wiki / "log.md" in written
    assert card in written
    card_text = card.read_text(encoding="utf-8")
    assert "source_uri: https://example.sharepoint.com/item-123" in card_text
    assert f"sha256: {'a' * 64}" in card_text
    assert "immutable source pointer" in card_text.lower()


def test_wiki_source_cards_are_versioned_and_log_is_append_only(tmp_path):
    catalog = DocumentCatalog(tmp_path / "catalog.db")
    content_hash = "a" * 64
    first = catalog.upsert(
        "documents",
        SourceItem(
            "local", "root/a.txt", "file:///root/a.txt", "a.txt", 1, 1,
            sha256=content_hash,
        ),
    )
    wiki = tmp_path / "wiki"
    emit_wiki_scaffold(wiki, [first], domain="Documents")
    first_cards = list((wiki / "raw" / "sources" / first.document_id).glob("*.md"))
    log = wiki / "log.md"
    log.write_text(log.read_text(encoding="utf-8") + "\nmanual-review-entry\n", encoding="utf-8")
    index = wiki / "index.md"
    index.write_text(
        index.read_text(encoding="utf-8").replace(
            "## Entities\n", "## Entities\n\n- [[entities/company|Company]] — curated knowledge\n"
        ),
        encoding="utf-8",
    )

    updated = catalog.upsert(
        "documents",
        SourceItem(
            "local", "root/a.txt", "file:///root/renamed.txt", "renamed.txt", 1, 2,
            sha256=content_hash,
        ),
    )
    emit_wiki_scaffold(wiki, [updated], domain="Documents")
    all_cards = list((wiki / "raw" / "sources" / first.document_id).glob("*.md"))

    assert len(first_cards) == 1
    assert len(all_cards) == 2
    assert first_cards[0].read_text(encoding="utf-8")
    assert "manual-review-entry" in log.read_text(encoding="utf-8")
    assert "[[entities/company|Company]]" in index.read_text(encoding="utf-8")

    rebuilt = tmp_path / "rebuilt-wiki"
    observations = catalog.list_observations(first.document_id)
    emit_wiki_scaffold(rebuilt, observations, domain="Documents")
    rebuilt_cards = list((rebuilt / "raw" / "sources" / first.document_id).glob("*.md"))
    assert len(observations) == 2
    assert len(rebuilt_cards) == 2


def test_wiki_scaffold_migrates_legacy_index_without_losing_curated_prefix(tmp_path):
    catalog = DocumentCatalog(tmp_path / "catalog.db")
    record = catalog.upsert(
        "documents",
        SourceItem("local", "root/a.txt", "file:///root/a.txt", "a.txt", 1, 1),
    )
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    index = wiki / "index.md"
    index.write_text(
        "# Company Knowledge\n\n"
        "Human-authored operating overview.\n\n"
        "## Navigation\n\n- [[queries/open-items]]\n\n"
        "## Entities\n\n- [[entities/company]]\n",
        encoding="utf-8",
    )

    emit_wiki_scaffold(wiki, [record], domain="Documents")
    migrated = index.read_text(encoding="utf-8")

    assert "# Company Knowledge" in migrated
    assert "Human-authored operating overview." in migrated
    assert "## Navigation" in migrated
    assert "[[queries/open-items]]" in migrated
    assert "[[entities/company]]" in migrated
    assert "<!-- synapse:raw-sources:start -->" in migrated


def test_rename_proposals_are_audited_but_never_applied(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    original = root / "bad name.pdf"
    original.write_bytes(b"pdf")
    catalog = DocumentCatalog(tmp_path / "catalog.db")
    catalog.inventory_local(root, wiki_id="documents")
    record = catalog.list_documents()[0]

    proposed = catalog.propose_rename(
        record.document_id,
        "2026-08-21-board-minutes.pdf",
        rationale="Normalized date and document type",
        confidence="medium",
    )

    assert proposed.proposed_name == "2026-08-21-board-minutes.pdf"
    assert proposed.rename_status == "proposed"
    assert original.exists()
    assert not (root / "2026-08-21-board-minutes.pdf").exists()
    events = catalog.list_events(record.document_id)
    assert events[-1]["event_type"] == "rename_proposed"
    assert events[-1]["detail"]["confidence"] == "medium"


def test_rename_proposal_rejects_paths_and_control_characters(tmp_path):
    catalog = DocumentCatalog(tmp_path / "catalog.db")
    record = catalog.upsert(
        "documents",
        SourceItem("local", "root/a.txt", "file:///root/a.txt", "a.txt", 1, 1),
    )

    for unsafe in ("../escape.txt", "folder/name.txt", "bad\\name.txt", "bad\nname.txt", ""):
        try:
            catalog.propose_rename(record.document_id, unsafe, rationale="x", confidence="low")
        except ValueError:
            pass
        else:
            raise AssertionError(f"unsafe proposed name accepted: {unsafe!r}")


def test_catalog_cli_runs_read_only_inventory_pilot(tmp_path, capsys):
    from synapse.catalog.cli import main

    source = tmp_path / "source"
    source.mkdir()
    (source / "memo.txt").write_text("memo", encoding="utf-8")
    catalog_path = tmp_path / "catalog.db"
    manifest = tmp_path / "manifest.jsonl"
    wiki = tmp_path / "wiki"

    exit_code = main(
        [
            "inventory-local",
            str(source),
            "--catalog",
            str(catalog_path),
            "--wiki-id",
            "enterprise-documents",
            "--hash-mode",
            "quick",
            "--manifest",
            str(manifest),
            "--wiki-path",
            str(wiki),
        ]
    )

    output = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert output["created"] == 1
    assert output["mutated_sources"] is False
    assert manifest.exists()
    assert (wiki / "SCHEMA.md").exists()
    assert (source / "memo.txt").read_text(encoding="utf-8") == "memo"


def test_catalog_cli_rebuilds_all_provenance_cards_from_catalog(tmp_path, capsys):
    from synapse.catalog.cli import main

    source = tmp_path / "source"
    source.mkdir()
    document = source / "memo.txt"
    document.write_text("version one", encoding="utf-8")
    catalog_path = tmp_path / "catalog.db"
    common = [
        "inventory-local",
        str(source),
        "--catalog",
        str(catalog_path),
        "--wiki-id",
        "documents",
        "--hash-mode",
        "full",
    ]
    assert main(common) == 0
    capsys.readouterr()

    document.write_text("version two", encoding="utf-8")
    rebuilt = tmp_path / "rebuilt-wiki"
    assert main([*common, "--wiki-path", str(rebuilt)]) == 0
    capsys.readouterr()

    document_id = mint_document_id("local", f"{source.resolve().as_uri()}/memo.txt", "documents")
    cards = list((rebuilt / "raw" / "sources" / document_id).glob("*.md"))
    assert len(cards) == 2


def test_catalog_cli_rejects_state_paths_inside_source(tmp_path):
    from synapse.catalog.cli import main

    source = tmp_path / "source"
    source.mkdir()
    (source / "memo.txt").write_text("memo", encoding="utf-8")

    try:
        main(
            [
                "inventory-local",
                str(source),
                "--catalog",
                str(source / "catalog.db"),
                "--wiki-id",
                "documents",
            ]
        )
    except ValueError as exc:
        assert "outside the source root" in str(exc)
        assert not (source / "catalog.db").exists()
    else:
        raise AssertionError("catalog state inside source root was accepted")


def test_direct_inventory_rejects_catalog_inside_source_before_writing(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    catalog_path = source / "catalog.db"
    catalog = DocumentCatalog(catalog_path)

    try:
        catalog.inventory_local(source, wiki_id="documents")
    except ValueError as exc:
        assert "outside the source root" in str(exc)
    else:
        raise AssertionError("catalog state inside source root was accepted")
    assert not catalog_path.exists()


def test_unchanged_rescan_keeps_manifest_byte_stable(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    (root / "memo.txt").write_text("memo", encoding="utf-8")
    catalog = DocumentCatalog(tmp_path / "catalog.db")
    catalog.inventory_local(root, wiki_id="documents")
    first = catalog.export_manifest(tmp_path / "first.jsonl").read_bytes()

    catalog.inventory_local(root, wiki_id="documents")
    second = catalog.export_manifest(tmp_path / "second.jsonl").read_bytes()

    assert second == first
