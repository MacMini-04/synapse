"""Index notes: server-generated listing region + agent enrichment region."""

from __future__ import annotations

import time

import pytest

from synapse.wikis.registry import WikiRegistry

from .conftest import FakeEmbeddings

INDEX = "index.md"


@pytest.fixture
def registry(cfg):
    reg = WikiRegistry(cfg, FakeEmbeddings(), None)
    reg.load()
    yield reg
    reg.stop_all()


def _seed_source_row(
    ctx, path, ref_id, state="active", extracted_hash=None, content_hash="h1"
):
    ctx.conn.execute(
        "INSERT OR REPLACE INTO source_files "
        "(path, content_hash, size, ref_id, state, extracted_hash, last_seen) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (path, content_hash, 10, ref_id, state, extracted_hash, time.time()),
    )
    ctx.conn.commit()


def test_regenerate_creates_index_note_with_frontmatter(registry):
    from synapse.wikis.indexnotes import regenerate_index

    ctx = registry.default
    regenerate_index(registry, ctx)
    text = (ctx.vault_root / INDEX).read_text(encoding="utf-8")
    assert "kind: index" in text
    assert "title: Main index" in text
    note = ctx.repos.notes.get_by_path(INDEX)
    assert note is not None and note.kind == "index"


def test_listing_files_flags_and_links(registry):
    from synapse.wikis.indexnotes import LISTING_END, LISTING_START, regenerate_index

    ctx = registry.default
    (ctx.refs_dir / "aaa111aaa111__main-py").write_bytes(b"print('hi')")
    _seed_source_row(ctx, "src/Main.PY", "aaa111aaa111", state="active")
    _seed_source_row(ctx, "gone.txt", "bbb222bbb222", state="deleted_upstream",
                     extracted_hash="h1")
    _seed_source_row(ctx, "bad.bin", "ccc333ccc333", state="failed")
    _seed_source_row(ctx, "blob.dat", "ddd444ddd444", state="skipped")
    regenerate_index(registry, ctx)
    text = (ctx.vault_root / INDEX).read_text(encoding="utf-8")
    listing = text.split(LISTING_START)[1].split(LISTING_END)[0]
    assert "[[files/src/main-py|src/Main.PY]]" in listing
    assert "[original](/files/aaa111aaa111__main-py)" in listing
    assert "extraction pending" in listing      # active row, extracted_hash NULL
    assert "deleted upstream" in listing
    assert "extraction failed" in listing
    assert "skipped (binary)" in listing
    assert "4 files" in listing
    assert "Last sync:" in listing


def test_notes_section_lists_concept_notes_only(registry):
    from synapse.wikis.indexnotes import regenerate_index

    ctx = registry.default
    (ctx.vault_root / "concepts").mkdir(parents=True, exist_ok=True)
    (ctx.vault_root / "concepts" / "alpha.md").write_text("# Alpha\nidea",
                                                          encoding="utf-8")
    (ctx.vault_root / "files").mkdir(parents=True, exist_ok=True)
    (ctx.vault_root / "files" / "thing.md").write_text("# Thing\nfile note",
                                                       encoding="utf-8")
    ctx.indexer.scan_vault()
    regenerate_index(registry, ctx)
    regenerate_index(registry, ctx)  # second pass: index note now exists in repo
    text = (ctx.vault_root / INDEX).read_text(encoding="utf-8")
    notes_part = text.split("## Notes")[1]
    assert "[[concepts/alpha|Alpha]]" in notes_part
    assert "[[files/thing" not in notes_part     # file notes live in Files section
    assert "[[index|" not in notes_part          # never lists itself


def test_regenerate_idempotent_byte_identical(registry):
    from synapse.wikis.indexnotes import regenerate_index

    ctx = registry.default
    _seed_source_row(ctx, "a.txt", "eee555eee555")
    regenerate_index(registry, ctx)
    first = (ctx.vault_root / INDEX).read_bytes()
    regenerate_index(registry, ctx)
    assert (ctx.vault_root / INDEX).read_bytes() == first
    events = registry.events.list(wiki="default", kinds=["index_updated"])
    assert len(events) == 1  # the no-op rerun emitted nothing


def test_index_note_not_auto_enqueued(registry):
    from types import SimpleNamespace

    from synapse.wikis.indexnotes import regenerate_index
    from synapse.wikis.librarian import LibrarianQueue, enqueue_after_ingest

    ctx = registry.default
    regenerate_index(registry, ctx)
    queue = LibrarianQueue(registry.meta.conn)
    summary = SimpleNamespace(created=[INDEX], reference_path=None)
    enqueue_after_ingest(queue, "default", summary, ctx.repos)
    # The untagged index note must NOT pick up a "tag" task.
    assert all(t["task_type"] != "tag" for t in queue.list("default"))


def test_sync_wiki_source_mode_regenerates_index(registry, tmp_path):
    from synapse.wikis import sync as sync_mod

    src = tmp_path / "src-folder"
    src.mkdir()
    (src / "notes.txt").write_text("plain text file", encoding="utf-8")
    ctx = registry.create(
        "srcwiki", "Src Wiki", sync_type="local",
        sync_config={"path": str(src), "mode": "source"},
    )
    sync_mod.sync_wiki(registry, ctx)
    text = (ctx.vault_root / INDEX).read_text(encoding="utf-8")
    assert "notes.txt" in text
