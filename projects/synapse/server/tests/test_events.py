"""Persistent event log (meta.db): schema, KV cursors, EventLog behavior."""

from __future__ import annotations

import pytest

from synapse.wikis.events import EVENT_KINDS, EventLog
from synapse.wikis.meta import MetaRepo, connect_meta
from synapse.wikis.registry import WikiRegistry
from synapse.wikis import sync as sync_mod

from .conftest import FakeEmbeddings


@pytest.fixture
def meta_conn():
    conn = connect_meta(":memory:")
    yield conn
    conn.close()


# ------------------------------------------------------------------ schema
def test_meta_schema_has_events_and_kv_tables(meta_conn):
    names = {
        r["name"]
        for r in meta_conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'index')"
        ).fetchall()
    }
    assert {"events", "kv", "idx_events_cursor"} <= names


# ---------------------------------------------------------------------- kv
def test_meta_kv_roundtrip(meta_conn):
    repo = MetaRepo(meta_conn)
    assert repo.get_kv("master:last_digest") is None
    repo.set_kv("master:last_digest", "123.0")
    assert repo.get_kv("master:last_digest") == "123.0"
    repo.set_kv("master:last_digest", "456.0")  # upsert overwrites
    assert repo.get_kv("master:last_digest") == "456.0"


# ------------------------------------------------------------------ events
@pytest.fixture
def events(meta_conn):
    return EventLog(meta_conn)


def test_event_kinds_constant():
    assert "wiki_created" in EVENT_KINDS
    assert "sync_finished" in EVENT_KINDS
    assert len(EVENT_KINDS) == len(set(EVENT_KINDS)) == 18


def test_emit_returns_row_and_round_trips(events):
    row = events.emit(
        "default", "note_created", "note a.md created",
        subject="a.md", meta={"path": "a.md"},
    )
    assert row["id"] == 1
    assert row["wiki_id"] == "default"
    assert row["kind"] == "note_created"
    assert row["actor"] == "server"
    assert row["subject"] == "a.md"
    assert row["line"] == "note a.md created"
    assert row["meta"] == {"path": "a.md"}
    listed = events.list()
    assert listed == [row]


def test_list_cursor_pagination(events):
    ids = [events.emit("default", "note_created", f"n{i}")["id"] for i in range(5)]
    first_two = events.list(limit=2)
    assert [e["id"] for e in first_two] == ids[:2]
    rest = events.list(since_id=first_two[-1]["id"])
    assert [e["id"] for e in rest] == ids[2:]
    assert events.list(since_id=ids[-1]) == []


def test_list_filters_by_kinds_and_wiki(events):
    events.emit("alpha", "note_created", "a")
    events.emit("alpha", "note_deleted", "b")
    events.emit("beta", "note_created", "c")
    by_kind = events.list(kinds=["note_created"])
    assert [e["line"] for e in by_kind] == ["a", "c"]
    by_two_kinds = events.list(kinds=["note_created", "note_deleted"])
    assert [e["line"] for e in by_two_kinds] == ["a", "b", "c"]
    by_wiki = events.list(wiki="beta")
    assert [e["line"] for e in by_wiki] == ["c"]
    both = events.list(wiki="alpha", kinds=["note_deleted"])
    assert [e["line"] for e in both] == ["b"]


def test_prune_keeps_newest_rows(events):
    for i in range(10):
        events.emit("default", "note_created", f"n{i}")
    deleted = events.prune(4)
    assert deleted == 6
    remaining = events.list()
    assert [e["line"] for e in remaining] == ["n6", "n7", "n8", "n9"]
    assert events.prune(4) == 0


def test_emit_never_raises(meta_conn):
    elog = EventLog(meta_conn)
    meta_conn.close()  # any emit after this would raise sqlite3.ProgrammingError
    assert elog.emit("default", "note_created", "after close") == {}


# ------------------------------------------------------ registry + sync wiring
@pytest.fixture
def registry(cfg):
    reg = WikiRegistry(cfg, FakeEmbeddings(), None)
    reg.load()
    yield reg
    reg.stop_all()


def test_registry_emits_wiki_created_and_deleted(registry):
    registry.create(None, "Side Project")
    kinds = [e["kind"] for e in registry.events.list(wiki="side-project")]
    # master structural bridges are created alongside the new wiki
    assert "wiki_created" in kinds
    assert "bridge_created" in kinds
    created = [e for e in registry.events.list(wiki="side-project") if e["kind"] == "wiki_created"][0]
    assert created["subject"] == "side-project"
    assert created["actor"] == "server"
    assert "Side Project" in created["line"]

    registry.delete("side-project")
    kinds = [e["kind"] for e in registry.events.list(wiki="side-project")]
    assert "wiki_created" in kinds
    assert "wiki_deleted" in kinds


def test_sync_emits_started_and_finished(registry, tmp_path):
    src = tmp_path / "shared-notes"
    src.mkdir()
    (src / "x.md").write_text("# X\n", encoding="utf-8")
    ctx = registry.create(None, "Synced", sync_type="local", sync_config={"path": str(src)})

    sync_mod.sync_wiki(registry, ctx)

    kinds = [e["kind"] for e in registry.events.list(wiki="synced")]
    assert "wiki_created" in kinds
    assert "bridge_created" in kinds
    assert "sync_started" in kinds
    assert "sync_finished" in kinds
    finished = registry.events.list(wiki="synced", kinds=["sync_finished"])[0]
    assert finished["meta"]["state"] == "ok"
    assert finished["subject"] == "local"
