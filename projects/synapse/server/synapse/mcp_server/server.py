"""FastMCP server exposing Synapse tools to coding agents.

The headline tool is ``recall`` — an agent describes the information it needs,
Synapse fires the relevant neurons via spreading activation, and returns the
assembled knowledge plus a ``query_id``. The agent can later call ``reinforce``
to teach the network which recalls were useful (Hebbian learning).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Optional

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field

from ..activation.constellation import constellation_recall
from ..activation.learning import apply_outcome
from ..ingest.pipeline import ingest_upload
from ..storage.repos import Note, note_id_for


@dataclass
class Deps:
    cfg: Any
    repos: Any
    indexer: Any
    recall_engine: Any
    ingestor: Any  # may be None if no LLM key configured
    vault_root: Path
    refs_dir: Path
    registry: Any = None  # WikiRegistry; None in legacy single-wiki setups


def _wiki_ctx(deps: Deps, wiki: str):
    """Resolve the isolated cluster for `wiki` (falls back to legacy deps)."""
    if deps.registry is not None:
        try:
            return deps.registry.get(wiki)
        except KeyError:
            raise ValueError(f"wiki {wiki!r} not found")
    if wiki != "default":
        raise ValueError(f"wiki {wiki!r} not found")
    return deps


class RecallNode(BaseModel):
    id: str
    title: Optional[str] = None
    path: Optional[str] = None
    kind: str = "note"
    activation: float
    step: int
    snippet: str
    # [{ref_id, original_name, source_path, download_url, reference_note}]
    sources: List[dict] = Field(default_factory=list)


class RecallOutput(BaseModel):
    query_id: str
    nodes: List[RecallNode]
    markdown: str
    scope: str = "local"  # "local" | "constellation"


class NoteOutput(BaseModel):
    id: str
    rel_path: str
    title: Optional[str] = None
    tags: List[str] = Field(default_factory=list)
    kind: str = "note"
    content: str = ""


def get_tool_fn(mcp: FastMCP, name: str):
    """Test helper: return the raw Python callable backing a registered tool."""
    tool = mcp._tool_manager.get_tool(name)
    if tool is None:
        raise KeyError(f"no tool named {name!r}")
    return tool.fn


def build_mcp_server(deps: Deps) -> FastMCP:
    mcp = FastMCP("synapse")

    @mcp.tool()
    def recall(
        query: str,
        max_nodes: int = 12,
        max_tokens: int = 4000,
        wiki: str = "default",
        scope: str = "auto",
    ) -> RecallOutput:
        """Fire the network for `query` via spreading activation; return what lit up.

        scope: 'local' = this wiki only; 'all' = the merged constellation across
        every wiki (bridges included); 'auto' = local first, escalating to the
        constellation when the local result is weak (spec §5.6).
        """
        if scope not in ("auto", "local", "all"):
            raise ValueError("scope must be one of: auto, local, all")
        ctx = _wiki_ctx(deps, wiki)
        if scope == "all" and deps.registry is not None:
            res = constellation_recall(
                deps.registry, query,
                max_nodes=max_nodes, max_tokens=max_tokens, recency_boost=True,
            )
        else:
            res = ctx.recall_engine.run(
                query, max_nodes=max_nodes, max_tokens=max_tokens, vault_root=ctx.vault_root
            )
            if scope == "auto" and deps.registry is not None:
                esc = deps.cfg.recall.escalation
                top = max((h.activation for h in res.nodes), default=0.0)
                if top < float(esc.min_confidence) or len(res.nodes) < int(esc.min_results):
                    res = constellation_recall(
                        deps.registry, query,
                        max_nodes=max_nodes, max_tokens=max_tokens, recency_boost=True,
                    )
        return RecallOutput(
            query_id=res.query_id,
            nodes=[
                RecallNode(
                    id=h.id, title=h.title, path=h.path, kind=h.kind,
                    activation=h.activation, step=h.step, snippet=h.snippet,
                    sources=list(getattr(h, "sources", []) or []),
                )
                for h in res.nodes
            ],
            markdown=res.markdown,
            scope=getattr(res, "scope", "local"),
        )

    @mcp.tool()
    def reinforce(query_id: str, outcome: str, wiki: str = "default") -> dict:
        """Teach the network: outcome in {success, partial, failure}. Hebbian update."""
        ctx = _wiki_ctx(deps, wiki)
        summary = apply_outcome(ctx.repos, query_id, outcome, deps.cfg)
        return {"query_id": query_id, "outcome": outcome, **summary}

    @mcp.tool()
    def get_note(
        id: Optional[str] = None, path: Optional[str] = None, wiki: str = "default"
    ) -> NoteOutput:
        """Fetch a note by id or vault-relative path."""
        repos = _wiki_ctx(deps, wiki).repos
        note: Optional[Note] = None
        if id:
            note = repos.notes.get(id)
        if note is None and path:
            note = repos.notes.get_by_path(path)
        if note is None:
            raise ValueError("note not found")
        return NoteOutput(
            id=note.id, rel_path=note.rel_path, title=note.title,
            tags=list(note.tags or []), kind=note.kind, content=note.content or "",
        )

    @mcp.tool()
    def add_note(path: str, content: str, wiki: str = "default") -> NoteOutput:
        """Write markdown directly into the vault and index it as a neuron."""
        ctx = _wiki_ctx(deps, wiki)
        root = ctx.vault_root
        rel = path.lstrip("/")
        if not rel.endswith(".md"):
            rel += ".md"
        abs_path = (root / rel).resolve()
        abs_path.relative_to(root)
        abs_path.parent.mkdir(parents=True, exist_ok=True)
        abs_path.write_text(content, encoding="utf-8")
        note = ctx.indexer.index_file(abs_path) or ctx.repos.notes.get(note_id_for(rel))
        ctx.indexer.rebuild_edges()
        return NoteOutput(
            id=note.id, rel_path=note.rel_path, title=note.title,
            tags=list(note.tags or []), kind=note.kind, content=note.content or "",
        )

    @mcp.tool()
    def ingest_text(filename: str, text: str, wiki: str = "default") -> dict:
        """Ingest a chunk of text through the LLM pipeline (create/merge notes + links)."""
        ctx = _wiki_ctx(deps, wiki)
        if ctx.ingestor is None:
            raise ValueError("ingestion unavailable: no LLM API key configured")
        summary = ingest_upload(
            data=text.encode("utf-8"),
            filename=filename,
            indexer=ctx.indexer,
            ingestor=ctx.ingestor,
            repos=ctx.repos,
            vault_root=ctx.vault_root,
            refs_dir=ctx.refs_dir,
        )
        return summary.as_dict()

    @mcp.tool()
    def list_wikis() -> list[dict]:
        """List the isolated wiki clusters available on this Synapse instance."""
        if deps.registry is None:
            return [{"id": "default", "name": "Main"}]
        return [deps.registry.wiki_json(ctx) for ctx in deps.registry.contexts.values()]

    @mcp.tool()
    def stats(wiki: str = "default") -> dict:
        """Counts of neurons, synapses, reference files, and recalls."""
        conn = _wiki_ctx(deps, wiki).repos.notes.conn
        notes = conn.execute("SELECT COUNT(*) AS c FROM notes WHERE kind='note'").fetchone()["c"]
        refs = conn.execute("SELECT COUNT(*) AS c FROM notes WHERE kind='reference'").fetchone()["c"]
        edges = conn.execute("SELECT COUNT(*) AS c FROM edges").fetchone()["c"]
        queries = conn.execute("SELECT COUNT(*) AS c FROM queries").fetchone()["c"]
        return {"notes": notes, "references": refs, "synapses": edges, "recalls": queries}

    return mcp
