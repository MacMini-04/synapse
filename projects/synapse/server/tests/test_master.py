"""Master wiki: auto-creation, reservation, structural bridges, catalog, jobs."""

from __future__ import annotations

import time

import pytest

from synapse.storage.repos import Note, note_id_for
from synapse.wikis.registry import RESERVED_IDS, WikiRegistry

from .conftest import FakeEmbeddings

INDEX_ID = note_id_for("index.md")


@pytest.fixture
def registry(cfg):
    reg = WikiRegistry(cfg, FakeEmbeddings(), None)
    reg.load()
    yield reg
    reg.stop_all()


def test_master_autocreated_on_load(registry):
    ctx = registry.get("master")
    rec = registry.meta.get_wiki("master")
    assert rec.name == "Master"
    assert rec.color == "#d4a843"
    assert rec.sync_type == "none"
    assert ctx.vault_root.exists()


def test_master_reserved_and_undeletable(registry):
    assert "master" in RESERVED_IDS
    with pytest.raises(ValueError):
        registry.create("master", "Evil Twin")
    with pytest.raises(ValueError):
        registry.delete("master")


def test_structural_bridges_created_and_pruned(registry):
    registry.create("team", "Team")
    bridges = registry.meta.list_bridges("team")
    pairs = {(b.from_wiki, b.to_wiki) for b in bridges}
    assert ("master", "team") in pairs
    assert ("team", "master") in pairs
    for b in bridges:
        assert b.from_note == INDEX_ID and b.to_note == INDEX_ID
        assert b.weight == 1.0
        assert b.granted_by == "server"
    events = registry.events.list(wiki="team", kinds=["bridge_created"])
    assert len(events) >= 1
    registry.delete("team")
    assert registry.meta.list_bridges("team") == []


def test_master_bridges_backfilled_for_existing_wikis(registry):
    # 'default' predates master creation; ensure_master backfills its bridges.
    pairs = {(b.from_wiki, b.to_wiki) for b in registry.meta.list_bridges("default")}
    assert ("master", "default") in pairs
    assert ("default", "master") in pairs


# ===================== Task 20 tests =====================

def test_master_index_written_at_load(registry):
    text = (registry.get("master").vault_root / "index.md").read_text(encoding="utf-8")
    assert "kind: index" in text
    assert "title: Master index" in text


def test_master_index_catalog(registry):
    from synapse.wikis.indexnotes import regenerate_master_index

    ctx = registry.create("team", "Team", color="#112233")
    (ctx.vault_root / "alpha.md").write_text("# Alpha\nidea", encoding="utf-8")
    ctx.indexer.index_file(ctx.vault_root / "alpha.md")
    regenerate_master_index(registry, force=True)
    mtext = (registry.get("master").vault_root / "index.md").read_text(encoding="utf-8")
    assert "## Team (team)" in mtext
    assert f"[Cluster index](/note/{INDEX_ID}?wiki=team)" in mtext
    assert f"[Alpha](/note/{note_id_for('alpha.md')}?wiki=team)" in mtext
    assert "- Sync: idle" in mtext
    assert "- Notes: 1" in mtext


def test_master_index_rollup_over_threshold(registry):
    from synapse.wikis.indexnotes import (
        MASTER_ROLLUP_THRESHOLD,
        regenerate_master_index,
    )

    ctx = registry.create("big", "Big")
    for i in range(MASTER_ROLLUP_THRESHOLD + 1):
        rel = f"docs/n{i:03d}.md"
        ctx.repos.notes.upsert(
            Note(id=note_id_for(rel), rel_path=rel, title=f"N{i}", content="x")
        )
    regenerate_master_index(registry, force=True)
    mtext = (registry.get("master").vault_root / "index.md").read_text(encoding="utf-8")
    assert f"- docs/ — {MASTER_ROLLUP_THRESHOLD + 1} notes" in mtext
    assert "Full list in the [cluster index]" in mtext
    # No per-note links for the rolled-up cluster:
    assert f"/note/{note_id_for('docs/n000.md')}?wiki=big" not in mtext


def test_master_regen_debounce_and_dirty_flag(registry, monkeypatch):
    from synapse.wikis import indexnotes

    monkeypatch.setattr(indexnotes, "_master_dirty", False)
    monkeypatch.setattr(indexnotes, "_master_last_regen", 0.0)
    indexnotes.regenerate_master_index(registry, force=True)  # stamps the clock
    assert indexnotes._master_dirty is False
    indexnotes.regenerate_master_index(registry)  # within 5s: marks dirty only
    assert indexnotes._master_dirty is True
    assert indexnotes.master_regen_due() is False
    monkeypatch.setattr(
        indexnotes,
        "_master_last_regen",
        time.monotonic() - indexnotes.MASTER_REGEN_DEBOUNCE_SECONDS - 1,
    )
    assert indexnotes.master_regen_due() is True


def test_cluster_regen_marks_master_dirty(registry, monkeypatch):
    from synapse.wikis import indexnotes

    monkeypatch.setattr(indexnotes, "_master_dirty", False)
    indexnotes.regenerate_index(registry, registry.default)
    assert indexnotes._master_dirty is True
