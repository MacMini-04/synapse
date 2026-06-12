import networkx as nx

from synapse.activation.engine import run_activation
from synapse.activation.recall import RecallEngine, resolve_sources
from synapse.storage.repos import note_id_for


def test_engine_spreads_and_traces():
    g = nx.DiGraph()
    g.add_edge("a", "b", weight=1.0)
    g.add_edge("b", "c", weight=1.0)
    res = run_activation(g, {"a": 1.0}, steps=3, decay=0.8, threshold=0.05, leak=0.9)
    assert "b" in res.fired
    assert len(res.trace) == 3
    assert res.first_fired_step["b"] >= 0


def _write(vault, rel, text):
    p = vault / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def test_recall_persists_firing(vault, indexer, repos, embeddings, cfg):
    _write(vault, "a.md", "---\ntitle: Neurons\n---\nNeurons fire and wire. See [[Synapses]].")
    _write(vault, "b.md", "---\ntitle: Synapses\n---\nSynapses connect neurons.")
    indexer.scan_vault()

    engine = RecallEngine(repos, embeddings, cfg)
    res = engine.run("neurons synapses", max_nodes=10)
    assert res.query_id
    assert len(res.nodes) >= 1
    # firing persisted
    firing = repos.queries.firing(res.query_id)
    assert len(firing) >= 1
    assert res.trace  # per-step pattern captured


def test_recall_survives_graph_growth(vault, indexer, repos, embeddings, cfg):
    """Persisted head matrices are sized to the graph at save time; recall must
    re-initialize them (not crash) when notes are added afterwards."""
    _write(vault, "a.md", "---\ntitle: Neurons\n---\nNeurons fire and wire. See [[Synapses]].")
    _write(vault, "b.md", "---\ntitle: Synapses\n---\nSynapses connect neurons.")
    indexer.scan_vault()

    engine = RecallEngine(repos, embeddings, cfg)
    first = engine.run("neurons synapses", max_nodes=10)
    assert first.query_id

    # Graph grows: persisted head blobs are now the wrong size.
    _write(vault, "c.md", "---\ntitle: Axons\n---\nAxons carry signals between neurons.")
    indexer.scan_vault()
    engine._engine = None  # mimic a fresh engine build (new process / invalidation)

    second = engine.run("axons neurons", max_nodes=10)
    assert second.query_id
    assert len(second.nodes) >= 1


def test_engine_reused_between_recalls(vault, indexer, repos, embeddings, cfg):
    """The GraphEngine must survive its own Hebbian writes and only rebuild
    when something else changes the graph."""
    _write(vault, "a.md", "---\ntitle: Neurons\n---\nNeurons fire and wire. See [[Synapses]].")
    _write(vault, "b.md", "---\ntitle: Synapses\n---\nSynapses connect neurons.")
    indexer.scan_vault()

    engine = RecallEngine(repos, embeddings, cfg)
    engine.run("neurons", max_nodes=10)
    built_once = engine._engine
    assert built_once is not None
    engine.run("synapses", max_nodes=10)
    assert engine._engine is built_once  # reused, not rebuilt

    # External change (new note indexed) must trigger a rebuild.
    _write(vault, "c.md", "---\ntitle: Axons\n---\nAxons carry signals.")
    indexer.scan_vault()
    engine.run("axons", max_nodes=10)
    assert engine._engine is not built_once


def test_query_embedding_cached(vault, indexer, repos, embeddings, cfg):
    _write(vault, "a.md", "---\ntitle: Neurons\n---\nNeurons fire and wire.")
    indexer.scan_vault()
    calls = []
    orig = embeddings.embed

    def counting_embed(texts):
        calls.append(list(texts))
        return orig(texts)

    embeddings.embed = counting_embed
    engine = RecallEngine(repos, embeddings, cfg)
    engine.run("neurons", max_nodes=10)
    engine.run("neurons", max_nodes=10)
    assert sum(1 for c in calls if c == ["neurons"]) == 1


# ------------------------------------------------------------------ sources
# Reference notes in the exact formats the upload pipeline (_write_reference_node)
# and the source-mode reconciler (_write_source_reference_note) produce.
REF_ABC = """---
title: 'Source: report.pdf'
tags:
- reference
kind: reference
original: report.pdf
stored: abc123__report.pdf
---

# Source: report.pdf

Original uploaded file. [Download original](/files/abc123__report.pdf)

Notes derived from this source link back here.
"""

REF_DEF = """---
title: 'Source: data.csv'
tags:
- reference
kind: reference
original: data.csv
stored: def456__data.csv
source_path: src/data.csv
source: /tmp/shared-src
---

# Source: data.csv

Original file from `src/data.csv`. [Download original](/files/def456__data.csv)
"""


def test_resolve_sources_direct_and_one_hop(vault, indexer, repos):
    _write(vault, "refs/abc123.md", REF_ABC)
    _write(vault, "refs/def456.md", REF_DEF)
    _write(
        vault,
        "concepts/idea.md",
        "---\ntitle: Idea\nsource: refs/abc123\nkind: note\n---\n"
        "An idea. See [[refs/def456]].\n\nSource: [[refs/abc123]]\n",
    )
    indexer.scan_vault()

    note = repos.notes.get_by_path("concepts/idea.md")
    sources = resolve_sources(repos, vault, note)
    # direct source_ref first, the body hop second; [[refs/abc123]] deduped
    assert [s["ref_id"] for s in sources] == ["abc123", "def456"]
    for s in sources:
        assert set(s) == {
            "ref_id", "original_name", "source_path", "download_url", "reference_note",
        }
    direct, hop = sources
    assert direct["original_name"] == "report.pdf"
    assert direct["download_url"] == "/files/abc123__report.pdf"
    assert direct["source_path"] is None
    assert direct["reference_note"] == note_id_for("refs/abc123.md")
    assert hop["original_name"] == "data.csv"
    assert hop["source_path"] == "src/data.csv"
    assert hop["download_url"] == "/files/def456__data.csv"
    assert hop["reference_note"] == note_id_for("refs/def456.md")


def test_resolve_sources_empty_for_plain_notes(vault, indexer, repos):
    _write(vault, "plain.md", "---\ntitle: Plain\n---\nNo provenance here.")
    indexer.scan_vault()
    note = repos.notes.get_by_path("plain.md")
    assert resolve_sources(repos, vault, note) == []
    assert resolve_sources(repos, vault, None) == []


def test_recall_nodes_carry_sources_and_markdown_line(vault, indexer, repos, embeddings, cfg):
    _write(vault, "refs/abc123.md", REF_ABC)
    _write(
        vault,
        "concepts/idea.md",
        "---\ntitle: Idea\nsource: refs/abc123\nkind: note\n---\n"
        "A note about neurons and ideas.\n\nSource: [[refs/abc123]]\n",
    )
    indexer.scan_vault()

    engine = RecallEngine(repos, embeddings, cfg)
    res = engine.run("neurons ideas", max_nodes=10)
    assert res.scope == "local"
    hit = next(h for h in res.nodes if h.path == "concepts/idea.md")
    assert hit.sources
    assert hit.sources[0]["ref_id"] == "abc123"
    assert hit.sources[0]["download_url"] == "/files/abc123__report.pdf"
    # markdown: the node section ends with a Sources: line of links
    assert "Sources: [report.pdf](/files/abc123__report.pdf)" in res.markdown
