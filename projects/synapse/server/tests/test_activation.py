import networkx as nx

from synapse.activation.engine import run_activation
from synapse.activation.recall import RecallEngine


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
