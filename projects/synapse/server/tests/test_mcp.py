from pathlib import Path

from synapse.activation.recall import RecallEngine
from synapse.ingest.ingestor import Ingestor
from synapse.mcp_server.server import Deps, build_mcp_server, get_tool_fn

from .conftest import FakeAnthropic


def _deps(repos, indexer, embeddings, cfg, vault, tmp_path):
    return Deps(
        cfg=cfg,
        repos=repos,
        indexer=indexer,
        recall_engine=RecallEngine(repos, embeddings, cfg),
        ingestor=Ingestor(FakeAnthropic(), "fake-model"),
        vault_root=Path(vault),
        refs_dir=tmp_path / "refs",
    )


def test_add_note_recall_stats(repos, indexer, embeddings, cfg, vault, tmp_path):
    mcp = build_mcp_server(_deps(repos, indexer, embeddings, cfg, vault, tmp_path))
    add = get_tool_fn(mcp, "add_note")
    out = add(path="ideas/neurons.md", content="# Neurons\nNeurons fire together.")
    assert out.rel_path == "ideas/neurons.md"

    recall = get_tool_fn(mcp, "recall")
    res = recall(query="neurons", max_nodes=5)
    assert res.query_id and len(res.nodes) >= 1

    stats = get_tool_fn(mcp, "stats")()
    assert stats["notes"] >= 1


def test_ingest_text_and_reinforce(repos, indexer, embeddings, cfg, vault, tmp_path):
    mcp = build_mcp_server(_deps(repos, indexer, embeddings, cfg, vault, tmp_path))
    ingest = get_tool_fn(mcp, "ingest_text")
    summary = ingest(filename="thoughts.txt", text="some thoughts to remember")
    assert len(summary["created"]) == 2

    res = get_tool_fn(mcp, "recall")(query="idea", max_nodes=5)
    out = get_tool_fn(mcp, "reinforce")(query_id=res.query_id, outcome="success")
    assert out["outcome"] == "success"
