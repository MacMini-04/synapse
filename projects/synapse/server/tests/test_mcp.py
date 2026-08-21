from pathlib import Path

from synapse.activation.recall import RecallEngine
from synapse.ingest.ingestor import Ingestor
from synapse.main import _mcp_http_app
from synapse.mcp_server.server import Deps, build_mcp_server, get_tool_fn
from synapse.wikis.librarian import LibrarianQueue
from synapse.wikis.meta import connect_meta

from .conftest import FakeAnthropic


def test_fastmcp_http_app_is_asgi_callable():
    from fastmcp import FastMCP

    app = _mcp_http_app(FastMCP("test"))
    assert callable(app)


def _deps(repos, indexer, embeddings, cfg, vault, tmp_path, *, librarian=None):
    return Deps(
        cfg=cfg,
        repos=repos,
        indexer=indexer,
        recall_engine=RecallEngine(repos, embeddings, cfg),
        ingestor=Ingestor(FakeAnthropic(), "fake-model"),
        vault_root=Path(vault),
        refs_dir=tmp_path / "refs",
        librarian=librarian,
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
    queue = LibrarianQueue(connect_meta(tmp_path / "meta-mcp.db"))
    mcp = build_mcp_server(
        _deps(repos, indexer, embeddings, cfg, vault, tmp_path, librarian=queue)
    )
    ingest = get_tool_fn(mcp, "ingest_text")
    summary = ingest(filename="thoughts.txt", text="some thoughts to remember")
    assert len(summary["created"]) == 2
    assert {t["task_type"] for t in queue.list("default")} >= {"summarize", "link"}

    res = get_tool_fn(mcp, "recall")(query="idea", max_nodes=5)
    out = get_tool_fn(mcp, "reinforce")(query_id=res.query_id, outcome="success")
    assert out["outcome"] == "success"


def test_add_note_calls_librarian_immediately(repos, indexer, embeddings, cfg, vault, tmp_path):
    queue = LibrarianQueue(connect_meta(tmp_path / "meta-add-note.db"))
    mcp = build_mcp_server(
        _deps(repos, indexer, embeddings, cfg, vault, tmp_path, librarian=queue)
    )

    out = get_tool_fn(mcp, "add_note")(
        path="inbox/new.md", content="# New\nNew information for the wiki."
    )

    tasks = [t for t in queue.list("default") if t["payload"].get("note_id") == out.id]
    assert {t["task_type"] for t in tasks} == {"tag", "link"}
