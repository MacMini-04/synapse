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
