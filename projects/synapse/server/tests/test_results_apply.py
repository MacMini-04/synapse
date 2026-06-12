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


# ------------------------------------------------- not-yet-available handlers
@pytest.mark.parametrize("task_type", ["enrich_index", "bridge", "digest", "curate"])
def test_phase4_handlers_not_yet_available(env, task_type):
    task = _task(task_type, {})
    with pytest.raises(ResultError, match="not yet available"):
        apply_result(env.registry, env.ctx, task, {"anything": True})


# ---------------------------------------------------------------- legacy
def test_unknown_task_type_stores_result_verbatim(env):
    task = _task("ingest", {"note_id": "x"})
    assert apply_result(env.registry, env.ctx, task, {"freeform": 1}) == {"stored": True}


def test_non_dict_result_rejected(env):
    task = _task("summarize", {"note_id": "x"})
    with pytest.raises(ResultError, match="JSON object"):
        apply_result(env.registry, env.ctx, task, ["not", "a", "dict"])


# ---------------------------------------------------------------- fake agent
def test_fake_agent_canned_results_satisfy_apply_layer(env):
    """The helpers.py canned results must stay valid against the real apply layer."""
    from .helpers import _canned_result

    nid = _write_note(env.ctx, "c.md", "# C\n\nbody")
    for task_type in ("summarize", "tag"):
        task = _task(task_type, {"note_id": nid, "path": "c.md"})
        applied = apply_result(env.registry, env.ctx, task, _canned_result(task))
        assert applied["note_id"] == nid
