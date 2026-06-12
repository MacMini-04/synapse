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


# ===================== Task 21 tests =====================

def _claim(registry, wiki, ttype, payload):
    from synapse.wikis.librarian import LibrarianQueue

    queue = LibrarianQueue(registry.meta.conn)
    queue.enqueue(wiki, ttype, payload)
    return queue.claim_next(wiki_id=wiki, agent="test-agent", types=[ttype])


def test_apply_bridge_result(registry):
    from synapse.wikis.results import ResultError, apply_result

    a = registry.default
    b = registry.create("team", "Team")
    (a.vault_root / "left.md").write_text("# Left\nshared topic", encoding="utf-8")
    (b.vault_root / "right.md").write_text("# Right\nshared topic", encoding="utf-8")
    a.indexer.index_file(a.vault_root / "left.md")
    b.indexer.index_file(b.vault_root / "right.md")
    mctx = registry.get("master")
    left, right = note_id_for("left.md"), note_id_for("right.md")
    task = _claim(registry, "master", "bridge",
                  {"note_id": "master:bridge", "date": "2026-06-12"})

    # Unknown note in the from-wiki -> rejected, nothing created.
    with pytest.raises(ResultError):
        apply_result(registry, mctx, task, {"bridges": [
            {"from_wiki": "default", "from_note": "missing",
             "to_wiki": "team", "to_note": right},
        ]})

    applied = apply_result(registry, mctx, task, {"bridges": [
        {"from_wiki": "default", "from_note": left, "to_wiki": "team",
         "to_note": right, "weight": 0.8, "reason": "same topic"},
    ]})
    assert applied["bridges_created"] == 1
    quads = {
        (x.from_wiki, x.to_wiki, x.from_note, x.to_note)
        for x in registry.meta.list_bridges("team")
    }
    assert ("default", "team", left, right) in quads
    events = registry.events.list(wiki="master", kinds=["bridge_created"])
    assert any("same topic" in e["line"] for e in events)


def test_apply_digest_result(registry):
    from synapse.wikis.results import ResultError, apply_result

    mctx = registry.get("master")
    task = _claim(registry, "master", "digest",
                  {"note_id": "x", "date": "2026-06-12"})
    with pytest.raises(ResultError):
        apply_result(registry, mctx, task, {"title": "", "body": "b"})
    applied = apply_result(
        registry, mctx, task, {"title": "Week 24", "body": "Quiet week."}
    )
    assert applied["path"] == "digests/2026-06-12.md"
    text = (mctx.vault_root / "digests" / "2026-06-12.md").read_text(encoding="utf-8")
    assert "title: Week 24" in text
    assert "Quiet week." in text
    assert mctx.repos.notes.get_by_path("digests/2026-06-12.md") is not None
    assert len(registry.events.list(wiki="master", kinds=["digest_written"])) == 1


def test_apply_curate_result(registry):
    from synapse.wikis.results import ResultError, apply_result

    mctx = registry.get("master")
    task = _claim(registry, "master", "curate",
                  {"note_id": "y", "date": "2026-06-12"})
    with pytest.raises(ResultError):
        apply_result(registry, mctx, task, {"findings": [
            {"kind": "weird", "notes": ["a"], "explanation": "e"},
        ]})
    applied = apply_result(registry, mctx, task, {"findings": [
        {"kind": "duplicate", "notes": ["default:left.md", "team:right.md"],
         "explanation": "Same note twice."},
    ]})
    assert applied["path"] == "reports/curation-2026-06-12.md"
    text = (mctx.vault_root / "reports" / "curation-2026-06-12.md").read_text(
        encoding="utf-8"
    )
    assert "## duplicate" in text
    assert "Same note twice." in text
    assert len(registry.events.list(wiki="master", kinds=["curation_written"])) == 1


# ===================== Task 22 tests =====================

def test_schedule_master_digest_with_frozen_kv(registry):
    from synapse.wikis import sync as sync_mod
    from synapse.wikis.librarian import LibrarianQueue

    registry.meta.set_kv("master:last_digest", "0")               # long overdue
    registry.meta.set_kv("master:last_curate", str(time.time()))  # curate not due
    registry.meta.set_kv("master:notes_cursor", str(time.time()))  # no new notes
    sync_mod.schedule_master_jobs(registry)
    queue = LibrarianQueue(registry.meta.conn)
    tasks = queue.list("master")
    digests = [t for t in tasks if t["task_type"] == "digest"]
    assert len(digests) == 1
    payload = digests[0]["payload"]
    assert payload["date"] == time.strftime("%Y-%m-%d", time.gmtime())
    assert "events" in payload and "new_notes" in payload
    assert [t for t in tasks if t["task_type"] in ("bridge", "curate")] == []
    assert float(registry.meta.get_kv("master:last_digest")) > 0
    # Second tick: cursor is fresh and the open task dedupes -> still one.
    sync_mod.schedule_master_jobs(registry)
    assert len([t for t in queue.list("master") if t["task_type"] == "digest"]) == 1


def test_schedule_bridge_and_curate_when_new_notes(registry, cfg):
    from synapse.wikis import sync as sync_mod
    from synapse.wikis.librarian import LibrarianQueue

    cfg.librarian.master.bridge_curate_min_new_notes = 1
    a = registry.default
    b = registry.create("team", "Team")
    (a.vault_root / "topic.md").write_text(
        "# Topic\nspreading activation memory", encoding="utf-8"
    )
    (b.vault_root / "topic2.md").write_text(
        "# Topic Two\nspreading activation memory", encoding="utf-8"
    )
    a.indexer.index_file(a.vault_root / "topic.md")
    b.indexer.index_file(b.vault_root / "topic2.md")

    registry.meta.set_kv("master:last_digest", str(time.time()))  # digest not due
    registry.meta.set_kv("master:last_curate", str(time.time()))  # interval not due
    registry.meta.set_kv("master:notes_cursor", "0")              # everything new
    sync_mod.schedule_master_jobs(registry)

    queue = LibrarianQueue(registry.meta.conn)
    tasks = {t["task_type"]: t for t in queue.list("master")}
    assert "bridge" in tasks and "curate" in tasks
    bp = tasks["bridge"]["payload"]
    assert bp["date"] == time.strftime("%Y-%m-%d", time.gmtime())
    assert any(n["path"] == "topic.md" for n in bp["new_notes"])
    # The shared-token notes form a cross-wiki embedding candidate pair.
    assert any(
        {c["from_wiki"], c["to_wiki"]} == {"default", "team"}
        for c in bp["candidates"]
    )
    assert "candidates" in tasks["curate"]["payload"]
    # Cursors advanced.
    assert float(registry.meta.get_kv("master:notes_cursor")) > 0
    assert float(registry.meta.get_kv("master:last_curate")) > 0


def test_schedule_noop_when_nothing_due(registry):
    from synapse.wikis import sync as sync_mod
    from synapse.wikis.librarian import LibrarianQueue

    now = str(time.time())
    registry.meta.set_kv("master:last_digest", now)
    registry.meta.set_kv("master:last_curate", now)
    registry.meta.set_kv("master:notes_cursor", now)
    sync_mod.schedule_master_jobs(registry)
    assert LibrarianQueue(registry.meta.conn).list("master") == []


def test_sync_thread_first_tick_respects_interval(registry):
    """The loop body must not fire at startup — only after a full interval.

    The test config relies on a huge interval meaning "no background churn":
    if the first tick ran immediately, master scheduling would enqueue tasks
    and write kv on the shared meta connection mid-test.
    """
    from synapse.wikis import sync as sync_mod
    from synapse.wikis.librarian import LibrarianQueue

    state = sync_mod.start_sync_thread(registry, 999999)
    try:
        deadline = time.time() + 0.5
        while time.time() < deadline:
            assert LibrarianQueue(registry.meta.conn).list("master") == []
            time.sleep(0.05)
    finally:
        state["running"] = False


def test_sync_tick_prunes_events_to_max_rows(registry, cfg):
    from synapse.wikis import sync as sync_mod

    cfg.events.max_rows = 5
    for i in range(12):
        registry.events.emit("default", "note_updated", f"event {i}", subject=f"n{i}")
    sync_mod.prune_events(registry)
    remaining = registry.events.list(limit=100)
    assert len(remaining) == 5            # trimmed to cfg.events.max_rows
    lines = [e["line"] for e in remaining]
    assert "event 11" in lines            # newest rows kept
    assert "event 0" not in lines         # oldest rows pruned first
