"""Server-side apply layer: validation + application of agent task results."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from synapse.storage.repos import note_id_for
from synapse.wikis.librarian import LibrarianQueue
from synapse.wikis.registry import WikiRegistry
from synapse.wikis.results import (
    RESULT_CONTRACTS,
    ResultError,
    apply_result,
    upsert_section,
)

from .conftest import FakeEmbeddings


@pytest.fixture
def env(cfg):
    registry = WikiRegistry(cfg, FakeEmbeddings(), None)
    registry.load()
    queue = LibrarianQueue(registry.meta.conn, cfg.librarian.claim_timeout_seconds)
    yield SimpleNamespace(registry=registry, queue=queue, cfg=cfg, ctx=registry.default)
    registry.stop_all()


def _write_note(ctx, rel, text):
    p = ctx.vault_root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    ctx.indexer.index_file(p)
    ctx.indexer.rebuild_edges()
    return note_id_for(rel)


def _task(task_type, payload, *, agent="fake-agent"):
    return {
        "id": "t-1", "wiki_id": "default", "task_type": task_type,
        "payload": payload, "status": "claimed", "claimed_by": agent,
        "claimed_at": 0.0, "completed_at": None, "result": None,
        "error": None, "created_at": 0.0,
    }


# ---------------------------------------------------------------- contracts
def test_result_contracts_cover_all_agent_task_types():
    assert set(RESULT_CONTRACTS) == {
        "summarize", "tag", "link", "extract",
        "enrich_index", "bridge", "digest", "curate",
    }
    for name, contract in RESULT_CONTRACTS.items():
        assert set(contract) == {"payload", "result", "example"}, name
        assert isinstance(contract["payload"], dict), name
        assert isinstance(contract["result"], dict), name
        assert isinstance(contract["example"], dict), name


def test_upsert_section_appends_and_replaces():
    body = "# T\n\nhello"
    out = upsert_section(body, "Summary", "First.")
    assert out.count("## Summary") == 1 and "First." in out
    out2 = upsert_section(out, "Summary", "Second.")
    assert out2.count("## Summary") == 1 and "Second." in out2 and "First." not in out2


# ---------------------------------------------------------------- summarize
def test_apply_summarize_writes_summary_section(env):
    nid = _write_note(env.ctx, "doc.md", "# Doc\n\nLong reference text.")
    task = _task("summarize", {"note_id": nid, "path": "doc.md"})
    applied = apply_result(env.registry, env.ctx, task, {"summary": "Two sentences."})
    assert applied == {"note_id": nid, "summary": "Two sentences."}
    text = (env.ctx.vault_root / "doc.md").read_text(encoding="utf-8")
    assert "## Summary" in text and "Two sentences." in text


def test_apply_summarize_rejects_empty_summary(env):
    nid = _write_note(env.ctx, "doc.md", "# Doc\n\nText.")
    task = _task("summarize", {"note_id": nid})
    with pytest.raises(ResultError):
        apply_result(env.registry, env.ctx, task, {"summary": "   "})
    with pytest.raises(ResultError):
        apply_result(env.registry, env.ctx, task, {})


def test_apply_summarize_missing_note(env):
    task = _task("summarize", {"note_id": "nope"})
    with pytest.raises(ResultError, match="not found"):
        apply_result(env.registry, env.ctx, task, {"summary": "S."})


# ---------------------------------------------------------------- tag
def test_apply_tag_merges_tags(env):
    nid = _write_note(env.ctx, "plain.md", "---\ntags: [old]\n---\n# Plain\n\nBody.")
    task = _task("tag", {"note_id": nid, "path": "plain.md"})
    applied = apply_result(env.registry, env.ctx, task, {"tags": ["alpha", "old", "beta"]})
    assert applied == {"note_id": nid, "tags": ["old", "alpha", "beta"]}
    note = env.ctx.repos.notes.get(nid)
    assert note.tags == ["old", "alpha", "beta"]
    assert "alpha" in (env.ctx.vault_root / "plain.md").read_text(encoding="utf-8")


def test_apply_tag_rejects_non_list(env):
    nid = _write_note(env.ctx, "p.md", "# P\n\nBody.")
    task = _task("tag", {"note_id": nid})
    with pytest.raises(ResultError, match="tags"):
        apply_result(env.registry, env.ctx, task, {"tags": "alpha"})


# ---------------------------------------------------------------- link
def test_apply_link_appends_related_section_and_edges(env):
    a = _write_note(env.ctx, "a.md", "# Alpha\n\nquantum cheese physics")
    _write_note(env.ctx, "b.md", "# Beta\n\nquantum cheese physics")
    task = _task("link", {"note_id": a, "path": "a.md"})
    applied = apply_result(env.registry, env.ctx, task, {"links": ["b.md"]})
    assert applied == {"note_id": a, "links": ["b.md"]}
    text = (env.ctx.vault_root / "a.md").read_text(encoding="utf-8")
    assert "## Related" in text and "[[b]]" in text
    linked = {
        e.dst for e in env.ctx.repos.edges.for_note(a)
        if e.edge_type == "link" and e.src == a
    }
    assert note_id_for("b.md") in linked


def test_apply_link_rejects_unknown_note_path(env):
    a = _write_note(env.ctx, "a.md", "# Alpha\n\nbody")
    task = _task("link", {"note_id": a})
    with pytest.raises(ResultError, match="no note"):
        apply_result(env.registry, env.ctx, task, {"links": ["ghost.md"]})


# ------------------------------------------- master-handler schema rejections
def test_apply_bridge_rejects_bad_schema(env):
    task = _task("bridge", {"date": "2026-06-12"})
    with pytest.raises(ResultError, match="bridges"):
        apply_result(env.registry, env.ctx, task, {"anything": True})
    with pytest.raises(ResultError, match="from_wiki"):
        apply_result(env.registry, env.ctx, task, {"bridges": [{}]})


def test_apply_digest_rejects_bad_schema(env):
    task = _task("digest", {"date": "2026-06-12"})
    with pytest.raises(ResultError, match="title"):
        apply_result(env.registry, env.ctx, task, {"body": "b"})
    with pytest.raises(ResultError, match="body"):
        apply_result(env.registry, env.ctx, task, {"title": "T", "body": "   "})


def test_apply_curate_rejects_bad_schema(env):
    task = _task("curate", {"date": "2026-06-12"})
    with pytest.raises(ResultError, match="findings"):
        apply_result(env.registry, env.ctx, task, {"anything": True})
    with pytest.raises(ResultError, match="kind"):
        apply_result(env.registry, env.ctx, task, {"findings": [
            {"kind": "weird", "notes": ["a"], "explanation": "e"},
        ]})


def test_apply_enrich_index_rejects_bad_schema(env):
    task = _task("enrich_index", {})
    with pytest.raises(ResultError, match="overview"):
        apply_result(env.registry, env.ctx, task, {"anything": True})
    with pytest.raises(ResultError, match="entries"):
        apply_result(env.registry, env.ctx, task, {"overview": "ok", "entries": ["x"]})


# ---------------------------------------------------------------- legacy
def test_unknown_task_type_stores_result_verbatim(env):
    task = _task("ingest", {"note_id": "x"})
    assert apply_result(env.registry, env.ctx, task, {"freeform": 1}) == {"stored": True}


def test_non_dict_result_rejected(env):
    task = _task("summarize", {"note_id": "x"})
    with pytest.raises(ResultError, match="JSON object"):
        apply_result(env.registry, env.ctx, task, ["not", "a", "dict"])


# ---------------------------------------------------------------- extract
_SOURCE_FILES_DDL = """
CREATE TABLE IF NOT EXISTS source_files (
  path TEXT PRIMARY KEY,
  content_hash TEXT NOT NULL,
  size INTEGER NOT NULL,
  ref_id TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'active',
  extracted_hash TEXT,
  last_seen REAL NOT NULL
)"""


def test_apply_extract_writes_file_note(env):
    payload = {
        "ref_id": "abc123def456",
        "source_path": "src/main.py",
        "download_url": "/files/abc123def456__main.py",
        "media_hint": "text",
        "text_excerpt": "print('hi')",
        "note_path": "files/src/main-py.md",
    }
    task = _task("extract", payload)
    result = {
        "title": "main.py entrypoint",
        "tags": ["python"],
        "body": "# main.py\n\nPrints a greeting.",
    }
    applied = apply_result(env.registry, env.ctx, task, result)
    rel = "files/src/main-py.md"
    assert applied["note_path"] == rel
    assert applied["note_id"] == note_id_for(rel)
    text = (env.ctx.vault_root / rel).read_text(encoding="utf-8")
    assert "kind: note" in text
    assert "source: refs/abc123def456" in text
    assert "Prints a greeting." in text
    note = env.ctx.repos.notes.get_by_path(rel)
    assert note is not None
    assert note.kind == "note"
    assert note.source_ref == "refs/abc123def456"
    assert note.title == "main.py entrypoint"
    assert note.tags == ["python"]


def test_apply_extract_replaces_body_on_reextract(env):
    payload = {
        "ref_id": "abc123def456", "source_path": "src/main.py",
        "note_path": "files/src/main-py.md",
    }
    apply_result(env.registry, env.ctx, _task("extract", payload),
                 {"title": "v1", "body": "First version body."})
    apply_result(env.registry, env.ctx, _task("extract", payload),
                 {"title": "v2", "body": "Second version body."})
    text = (env.ctx.vault_root / "files/src/main-py.md").read_text(encoding="utf-8")
    assert "Second version body." in text and "First version body." not in text
    assert "title: v2" in text


def test_apply_extract_applies_concept_ops_with_backlink(env):
    payload = {
        "ref_id": "abc123def456", "source_path": "src/main.py",
        "note_path": "files/src/main-py.md",
    }
    result = {
        "title": "main.py", "body": "Body.",
        "concepts": [
            {"action": "create", "path": "concepts/startup.md", "title": "Startup",
             "tags": ["architecture"], "body": "How the app boots."},
        ],
    }
    applied = apply_result(env.registry, env.ctx, _task("extract", payload), result)
    assert applied["created"] == ["concepts/startup.md"]
    text = (env.ctx.vault_root / "concepts/startup.md").read_text(encoding="utf-8")
    assert "How the app boots." in text
    assert "[[refs/abc123def456]]" in text  # backlink enforced by apply_plan


def test_apply_extract_rejects_traversal_note_path(env):
    payload = {"ref_id": "abc123def456", "note_path": "../evil.md"}
    with pytest.raises(ResultError, match="escapes"):
        apply_result(env.registry, env.ctx, _task("extract", payload),
                     {"title": "t", "body": "b"})


def test_apply_extract_requires_title_and_body(env):
    payload = {"ref_id": "abc123def456", "note_path": "files/x.md"}
    with pytest.raises(ResultError, match="title"):
        apply_result(env.registry, env.ctx, _task("extract", payload), {"body": "b"})
    with pytest.raises(ResultError, match="body"):
        apply_result(env.registry, env.ctx, _task("extract", payload), {"title": "t"})


def test_apply_extract_rejects_bad_concepts(env):
    payload = {"ref_id": "abc123def456", "note_path": "files/x.md"}
    with pytest.raises(ResultError, match="concept"):
        apply_result(env.registry, env.ctx, _task("extract", payload),
                     {"title": "t", "body": "b", "concepts": [{"action": "create"}]})


def test_apply_extract_sets_extracted_hash_when_table_exists(env):
    env.ctx.conn.execute(_SOURCE_FILES_DDL)
    env.ctx.conn.execute(
        "INSERT INTO source_files (path, content_hash, size, ref_id, state, last_seen) "
        "VALUES ('src/main.py', 'hash-1', 11, 'abc123def456', 'active', 0)"
    )
    env.ctx.conn.commit()
    payload = {
        "ref_id": "abc123def456", "source_path": "src/main.py",
        "note_path": "files/src/main-py.md",
    }
    apply_result(env.registry, env.ctx, _task("extract", payload), {"title": "t", "body": "b"})
    row = env.ctx.conn.execute(
        "SELECT extracted_hash FROM source_files WHERE ref_id='abc123def456'"
    ).fetchone()
    assert row["extracted_hash"] == "hash-1"


def test_apply_extract_survives_missing_source_files_table(env):
    # Vault-mode wikis (and pre-source-sync installs) have no source_files table.
    payload = {"ref_id": "abc123def456", "note_path": "files/x.md"}
    applied = apply_result(env.registry, env.ctx, _task("extract", payload),
                           {"title": "t", "body": "b"})
    assert applied["note_path"] == "files/x.md"


def test_apply_extract_emits_note_created_event(env):
    # Relies on Phase 1's EventLog (registry.events per INTERFACES).
    payload = {"ref_id": "abc123def456", "note_path": "files/new.md"}
    apply_result(env.registry, env.ctx, _task("extract", payload), {"title": "t", "body": "b"})
    events = env.registry.events.list(wiki="default", kinds=["note_created"])
    assert any(e["subject"] == "files/new.md" for e in events)


# ---------------------------------------------------------------- fake agent
def test_fake_agent_canned_results_satisfy_apply_layer(env):
    """The helpers.py canned results must stay valid against the real apply layer."""
    from .helpers import _canned_result

    nid = _write_note(env.ctx, "c.md", "# C\n\nbody")
    for task_type in ("summarize", "tag"):
        task = _task(task_type, {"note_id": nid, "path": "c.md"})
        applied = apply_result(env.registry, env.ctx, task, _canned_result(task))
        assert applied["note_id"] == nid


def test_apply_tag_event_carries_note_id(env):
    nid = _write_note(env.ctx, "glow.md", "# Glow\n\nbody\n")
    apply_result(env.registry, env.ctx,
                 _task("tag", {"note_id": nid, "path": "glow.md"}),
                 {"tags": ["lit"]})
    events = env.registry.events.list(wiki="default", kinds=["note_updated"])
    assert any((e.get("meta") or {}).get("note_id") == nid for e in events)


def test_apply_extract_event_carries_note_id(env):
    payload = {"ref_id": "abc123def456", "note_path": "files/glow.md"}
    apply_result(env.registry, env.ctx, _task("extract", payload),
                 {"title": "t", "body": "b"})
    events = env.registry.events.list(wiki="default", kinds=["note_created"])
    evt = next(e for e in events if e["subject"] == "files/glow.md")
    assert evt["meta"]["note_id"] == note_id_for("files/glow.md")
