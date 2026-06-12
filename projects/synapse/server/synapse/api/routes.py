"""REST API routes for the dashboard."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import PlainTextResponse

from ..activation.constellation import constellation_recall
from ..activation.learning import apply_outcome
from ..graph.graph import build_graph, invalidate as invalidate_graph
from ..ingest.pipeline import ingest_upload
from ..storage.repos import note_id_for
from .auth import require_token
from .schemas import (
    FiringRow,
    GraphEdge,
    GraphNode,
    GraphResponse,
    IngestTextRequest,
    NoteCreateRequest,
    NoteNeighbor,
    NoteResponse,
    NoteSummary,
    NoteUpdateRequest,
    OutcomeRequest,
    RecallDetail,
    RecallHistoryItem,
    RecallHistoryResponse,
    RecallNodeModel,
    RecallRequest,
    RecallResponse,
    StatsResponse,
    UploadResponse,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api", dependencies=[Depends(require_token)])

# ------------------------------------------------------------------ helpers

_DOWNLOAD_LINK_RE = re.compile(r"\[Download original\]\(/files/([^)]+)\)")
_IMAGE_EXTS = frozenset([".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp"])


def _extract_stored_name(content: str) -> str | None:
    m = _DOWNLOAD_LINK_RE.search(content)
    return m.group(1).strip() if m else None


def _extract_original_name(title: str) -> str | None:
    prefix = "Source: "
    if title.startswith(prefix):
        return title[len(prefix):].strip()
    return None


def _is_image(filename: str) -> bool:
    return any(filename.lower().endswith(ext) for ext in _IMAGE_EXTS)


WIKI_PARAM = Query(default="default", description="wiki (cluster) id")


def _state(request: Request):
    return request.app.state


def _ctx(request: Request, wiki: str = "default"):
    """Resolve the wiki context (isolated cluster) for a request.

    Falls back to the legacy single-wiki app.state when no registry exists
    (old boots / lightweight tests)."""
    reg = getattr(request.app.state, "registry", None)
    if reg is None:
        if wiki == "default":
            return request.app.state
        raise HTTPException(status_code=404, detail=f"wiki {wiki!r} not found")
    try:
        return reg.get(wiki)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"wiki {wiki!r} not found")


def _librarian(request: Request):
    return getattr(request.app.state, "librarian", None)


def _graph_payload(repos, *, id_prefix: str = "", wiki: str | None = None) -> tuple[list, list, list[str]]:
    g = build_graph(repos, use_cache=True)
    nodes: list[GraphNode] = []
    ref_ids: list[str] = []
    for nid in g.nodes:
        kind = g.nodes[nid].get("kind", "note")
        nodes.append(
            GraphNode(
                id=f"{id_prefix}{nid}",
                label=g.nodes[nid].get("title") or g.nodes[nid].get("rel_path") or nid,
                kind=kind,
                degree=g.degree(nid),
                tags=list(g.nodes[nid].get("tags") or []),
                wiki=wiki,
                note_id=nid if id_prefix else None,
            )
        )
        if kind == "reference":
            ref_ids.append(nid)

    # Enrich reference nodes with image_url by parsing the download link in content
    for nid in ref_ids:
        note = repos.notes.get(nid)
        if note and note.content:
            stored = _extract_stored_name(note.content)
            original = _extract_original_name(note.title or "")
            if stored and _is_image(original or stored):
                for node in nodes:
                    if node.id == f"{id_prefix}{nid}":
                        node.image_url = f"/files/{stored}"
                        node.source_ref = original or stored
                        break

    edges: list[GraphEdge] = []
    for src, dst, data in g.edges(data=True):
        types = data.get("types") or {}
        etype = max(types.items(), key=lambda kv: kv[1])[0] if types else "link"
        edges.append(
            GraphEdge(
                source=f"{id_prefix}{src}", target=f"{id_prefix}{dst}",
                weight=float(data.get("weight", 1.0)), type=etype,
            )
        )
    return nodes, edges, ref_ids


@router.get("/graph", response_model=GraphResponse)
def get_graph(request: Request, wiki: str = WIKI_PARAM) -> GraphResponse:
    if wiki == "__all__":
        reg = getattr(request.app.state, "registry", None)
        if reg is None:
            nodes, edges, refs = _graph_payload(_state(request).repos)
            if refs:
                nodes.append(GraphNode(id="__index__", label="Index", kind="index", degree=len(refs), tags=[]))
                for ref in refs:
                    edges.append(GraphEdge(source="__index__", target=ref, weight=0.5, type="index"))
            return GraphResponse(nodes=nodes, edges=edges)
        all_nodes: list[GraphNode] = []
        all_edges: list[GraphEdge] = []
        all_refs: list[str] = []
        for wid, ctx in reg.contexts.items():
            nodes, edges, refs = _graph_payload(ctx.repos, id_prefix=f"{wid}:", wiki=wid)
            all_nodes.extend(nodes)
            all_edges.extend(edges)
            all_refs.extend(f"{wid}:{r}" for r in refs)
        node_ids = {n.id for n in all_nodes}
        for b in reg.meta.list_bridges():
            src, dst = f"{b.from_wiki}:{b.from_note}", f"{b.to_wiki}:{b.to_note}"
            if src in node_ids and dst in node_ids:
                all_edges.append(GraphEdge(source=src, target=dst, weight=b.weight, type="bridge"))
        if all_refs:
            all_nodes.append(GraphNode(id="__index__", label="Assembly", kind="index", degree=len(all_refs), tags=[]))
            for ref in all_refs:
                all_edges.append(GraphEdge(source="__index__", target=ref, weight=0.5, type="index"))
        return GraphResponse(nodes=all_nodes, edges=all_edges)
    repos = _ctx(request, wiki).repos
    nodes, edges, refs = _graph_payload(repos, wiki=wiki)
    if refs:
        label = f"{wiki} Index" if wiki and wiki != "default" else "Index"
        nodes.append(GraphNode(id="__index__", label=label, kind="index", degree=len(refs), tags=[]))
        for ref in refs:
            edges.append(GraphEdge(source="__index__", target=ref, weight=0.5, type="index"))
    return GraphResponse(nodes=nodes, edges=edges)


# ----------------------------------------------------------------- stats
@router.get("/stats", response_model=StatsResponse)
def get_stats(request: Request, wiki: str = WIKI_PARAM) -> StatsResponse:
    conn = _ctx(request, wiki).repos.notes.conn
    notes = conn.execute("SELECT COUNT(*) AS c FROM notes WHERE kind='note'").fetchone()["c"]
    refs = conn.execute("SELECT COUNT(*) AS c FROM notes WHERE kind='reference'").fetchone()["c"]
    edges = conn.execute("SELECT COUNT(*) AS c FROM edges").fetchone()["c"]
    queries = conn.execute("SELECT COUNT(*) AS c FROM queries").fetchone()["c"]
    return StatsResponse(notes=notes, references=refs, synapses=edges, recalls=queries)


# ---------------------------------------------------------------- events
@router.get("/events")
def list_events(
    request: Request,
    wiki: Optional[str] = Query(default=None, description="filter to one wiki (cluster)"),
    kinds: Optional[str] = Query(default=None, description="comma-separated event kinds"),
    since_id: int = Query(default=0, ge=0, description="cursor: only events with id > since_id"),
    limit: int = Query(default=100, ge=1, description="max events returned (clamped to 500)"),
) -> dict:
    """Cursor-paginated live event feed from the shared meta DB."""
    reg = getattr(request.app.state, "registry", None)
    events = getattr(reg, "events", None) if reg is not None else None
    if events is None:  # legacy single-wiki boots
        return {"events": [], "last_id": since_id}
    kind_list = [k.strip() for k in kinds.split(",") if k.strip()] if kinds else None
    rows = events.list(wiki=wiki, kinds=kind_list, since_id=since_id, limit=min(limit, 500))
    return {"events": rows, "last_id": rows[-1]["id"] if rows else since_id}


# ----------------------------------------------------------------- notes
def _neighbors(repos, note_id: str):
    out = []
    for e in repos.edges.for_note(note_id):
        out.append(NoteNeighbor(source=e.src, target=e.dst, weight=float(e.weight), type=e.edge_type))
    return out


def _note_event(request: Request, ctx, wiki: str, kind: str, rel_path: str) -> None:
    """Emit a note_* event and refresh the wiki's index listing (spec §5.3).

    No-op on legacy single-wiki boots (no registry => plain app.state ctx
    without a sync_lock). Never raises.
    """
    reg = getattr(request.app.state, "registry", None)
    if reg is None or getattr(ctx, "sync_lock", None) is None:
        return
    try:
        verb = kind.split("_", 1)[1]
        reg.events.emit(wiki, kind, f"note {verb}: {rel_path}", subject=rel_path,
                        meta={"note_id": note_id_for(rel_path)})
        from ..wikis.indexnotes import regenerate_index

        with ctx.sync_lock:
            regenerate_index(reg, ctx)
    except Exception:  # noqa: BLE001
        log.exception("note event/index refresh failed for wiki %r", wiki)


@router.get("/notes", response_model=list[NoteSummary])
def list_notes(request: Request, wiki: str = WIKI_PARAM) -> list[NoteSummary]:
    repos = _ctx(request, wiki).repos
    g = build_graph(repos, use_cache=True)
    out = []
    for n in repos.notes.list():
        out.append(
            NoteSummary(
                id=n.id, title=n.title, path=n.rel_path, kind=n.kind,
                tags=list(n.tags or []), degree=g.degree(n.id) if n.id in g else 0,
            )
        )
    return out


@router.get("/notes/{note_id}", response_model=NoteResponse)
def get_note(request: Request, note_id: str, wiki: str = WIKI_PARAM) -> NoteResponse:
    repos = _ctx(request, wiki).repos
    n = repos.notes.get(note_id)
    if n is None:
        raise HTTPException(status_code=404, detail="note not found")
    return NoteResponse(
        id=n.id, path=n.rel_path, title=n.title, tags=n.tags, kind=n.kind,
        source_ref=n.source_ref, content=n.content, neighbors=_neighbors(repos, n.id),
    )


@router.put("/notes/{note_id}", response_model=NoteResponse)
def update_note(
    request: Request, note_id: str, body: NoteUpdateRequest, wiki: str = WIKI_PARAM
) -> NoteResponse:
    st = _ctx(request, wiki)
    repos, indexer = st.repos, st.indexer
    n = repos.notes.get(note_id)
    if n is None:
        raise HTTPException(status_code=404, detail="note not found")
    abs_path = st.vault_root / n.rel_path
    abs_path.parent.mkdir(parents=True, exist_ok=True)
    abs_path.write_text(body.content, encoding="utf-8")
    indexer.index_file(abs_path)
    indexer.rebuild_edges()
    invalidate_graph()
    _note_event(request, st, wiki, "note_updated", n.rel_path)
    updated = repos.notes.get(note_id)
    return NoteResponse(
        id=updated.id, path=updated.rel_path, title=updated.title, tags=updated.tags,
        kind=updated.kind, source_ref=updated.source_ref, content=updated.content,
        neighbors=_neighbors(repos, updated.id),
    )


@router.post("/notes", response_model=NoteResponse, status_code=201)
def create_note(request: Request, body: NoteCreateRequest, wiki: str = WIKI_PARAM) -> NoteResponse:
    st = _ctx(request, wiki)
    repos, indexer = st.repos, st.indexer
    rel = body.path.lstrip("/")
    if not rel.endswith(".md"):
        rel += ".md"
    abs_path = (st.vault_root / rel).resolve()
    try:
        abs_path.relative_to(st.vault_root)
    except ValueError:
        raise HTTPException(status_code=400, detail="path escapes vault")
    if abs_path.exists():
        raise HTTPException(status_code=409, detail="note already exists")
    abs_path.parent.mkdir(parents=True, exist_ok=True)
    abs_path.write_text(body.content, encoding="utf-8")
    indexer.index_file(abs_path)
    indexer.rebuild_edges()
    invalidate_graph()
    _note_event(request, st, wiki, "note_created", rel)
    n = repos.notes.get(note_id_for(rel))
    return NoteResponse(
        id=n.id, path=n.rel_path, title=n.title, tags=n.tags, kind=n.kind,
        source_ref=n.source_ref, content=n.content, neighbors=_neighbors(repos, n.id),
    )


@router.delete("/notes/{note_id}", status_code=204)
def delete_note(request: Request, note_id: str, wiki: str = WIKI_PARAM) -> None:
    st = _ctx(request, wiki)
    repos, indexer = st.repos, st.indexer
    n = repos.notes.get(note_id)
    if n is None:
        raise HTTPException(status_code=404, detail="note not found")
    abs_path = st.vault_root / n.rel_path
    if abs_path.exists():
        try:
            abs_path.unlink()
        except OSError:
            pass
    indexer.delete_file(abs_path)
    indexer.rebuild_edges()
    invalidate_graph()
    _note_event(request, st, wiki, "note_deleted", n.rel_path)


# ----------------------------------------------------------------- upload
@router.post("/upload", response_model=UploadResponse)
async def upload(request: Request, file: UploadFile = File(...), wiki: str = WIKI_PARAM) -> UploadResponse:
    st = _ctx(request, wiki)
    data = await file.read()
    if getattr(st, "ingestor", None) is None:
        return _fallback_extract_upload(request, wiki, st, data, file.filename or "upload")
    summary = ingest_upload(
        data=data,
        filename=file.filename or "upload",
        indexer=st.indexer,
        ingestor=st.ingestor,
        repos=st.repos,
        vault_root=st.vault_root,
        refs_dir=st.refs_dir,
    )
    invalidate_graph()
    _enqueue_librarian_followups(request, wiki, summary, st.repos)
    return UploadResponse(**summary.as_dict())


def _enqueue_librarian_followups(request: Request, wiki: str, summary, repos) -> None:
    queue = _librarian(request)
    if queue is None:
        return
    from ..wikis.librarian import enqueue_after_ingest

    enqueue_after_ingest(queue, wiki, summary, repos)


_NOTE_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _upload_note_path(filename: str) -> str:
    """files/<slugified filename>.md — mirrors the source-mode file-note layout."""
    slug = _NOTE_SLUG_RE.sub("-", filename.lower()).strip("-") or "file"
    return f"files/{slug}.md"


def _media_hint(filename: str) -> str:
    from ..ingest.extract import IMAGE_EXTS, TEXT_EXTS

    ext = Path(filename).suffix.lower()
    if ext in TEXT_EXTS:
        return "text"
    if ext == ".pdf":
        return "pdf"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in (".docx", ".pptx", ".xlsx"):
        return "office"
    return "unknown"


def _fallback_extract_upload(request: Request, wiki: str, st, data: bytes, filename: str) -> UploadResponse:
    """No LLM key: store the reference and queue an ``extract`` task for an
    HTTP librarian agent instead of failing with 503 (spec §5.2)."""
    queue = _librarian(request)
    if queue is None:
        raise HTTPException(
            status_code=503,
            detail="ingestion unavailable: no LLM key and the librarian queue is disabled",
        )
    from ..ingest.pipeline import store_reference

    stored = store_reference(
        data=data, filename=filename, indexer=st.indexer,
        vault_root=st.vault_root, refs_dir=st.refs_dir,
    )
    invalidate_graph()
    hint = _media_hint(filename)
    excerpt = data.decode("utf-8", errors="replace")[:2000] if hint == "text" else ""
    queue.enqueue(
        wiki,
        "extract",
        {
            "ref_id": stored.ref_id,
            "source_path": filename,
            "download_url": f"/files/{stored.stored_name}",
            "media_hint": hint,
            "text_excerpt": excerpt,
            "note_path": _upload_note_path(filename),
            "attempts": 0,
        },
    )
    return UploadResponse(
        reference_id=stored.ref_id,
        reference_path=stored.reference_path,
        original_filename=filename,
        created=[], appended=[], errors=[],
        summary="queued for agent extraction",
    )


# ----------------------------------------------------------------- recall
def _recall_response(res) -> RecallResponse:
    return RecallResponse(
        query_id=res.query_id,
        nodes=[
            RecallNodeModel(
                id=h.id, title=h.title, path=h.path, kind=h.kind,
                activation=h.activation, step=h.step, snippet=h.snippet,
                sources=list(getattr(h, "sources", []) or []),
            )
            for h in res.nodes
        ],
        markdown=res.markdown,
        trace=res.trace,
        seeds=res.seeds,
        steps_used=getattr(res, "steps_used", 0),
        hebbian_updates=getattr(res, "hebbian_updates", 0),
        scope=getattr(res, "scope", "local"),
    )


_SCOPES = ("auto", "local", "all")


def _recall_with_scope(request: Request, wiki: str, query: str, scope: str, **kwargs):
    """Local-first recall with constellation escalation (spec §5.6).

    local -> cluster only. all -> merged constellation only. auto -> local
    first, escalating when the local result is weak (top activation below
    cfg.recall.escalation.min_confidence, or fewer than min_results nodes).
    Legacy single-wiki boots (no registry) always answer locally.
    """
    reg = getattr(request.app.state, "registry", None)
    if scope == "all" and reg is not None:
        return constellation_recall(reg, query, **kwargs)
    st = _ctx(request, wiki)
    res = st.recall_engine.run(query, vault_root=st.vault_root, **kwargs)
    if scope != "auto" or reg is None:
        return res
    esc = request.app.state.cfg.recall.escalation
    top = max((h.activation for h in res.nodes), default=0.0)
    if top < float(esc.min_confidence) or len(res.nodes) < int(esc.min_results):
        return constellation_recall(reg, query, **kwargs)
    return res


def _run_recall_or_500(request: Request, wiki: str, query: str, *, scope: str = "auto", **kwargs):
    if scope not in _SCOPES:
        raise HTTPException(status_code=400, detail="invalid scope (use auto|local|all)")
    try:
        return _recall_with_scope(request, wiki, query, scope, **kwargs)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        log.exception("recall failed for query %r", query)
        raise HTTPException(status_code=500, detail=f"recall failed: {exc}") from exc


@router.post("/recall", response_model=RecallResponse)
def run_recall(request: Request, body: RecallRequest, wiki: str = WIKI_PARAM) -> RecallResponse:
    res = _run_recall_or_500(
        request, wiki, body.query, scope=body.scope,
        max_nodes=body.max_nodes, max_tokens=body.max_tokens, recency_boost=body.recency_boost,
    )
    return _recall_response(res)


@router.get("/recall")
def get_recall(
    request: Request,
    q: str = Query(..., description="what to recall"),
    max_nodes: Optional[int] = None,
    max_tokens: Optional[int] = None,
    format: str = Query("json", description="'json' (default) or 'markdown'"),
    scope: str = Query("auto", description="'auto' (local-first), 'local', or 'all' (constellation)"),
    wiki: str = WIKI_PARAM,
):
    """Agent-friendly GET retrieval. ``?format=markdown`` returns the assembled
    knowledge as plain text, ready to drop straight into an agent's context."""
    res = _run_recall_or_500(
        request, wiki, q, scope=scope, max_nodes=max_nodes, max_tokens=max_tokens, recency_boost=True
    )
    if format == "markdown":
        return PlainTextResponse(res.markdown)
    return _recall_response(res)


# ----------------------------------------------------------------- ingest (HTTP)
@router.post("/ingest", response_model=UploadResponse)
def ingest_text(request: Request, body: IngestTextRequest, wiki: str = WIKI_PARAM) -> UploadResponse:
    """Agent-friendly text ingestion over plain HTTP (mirrors the MCP `ingest_text`)."""
    st = _ctx(request, wiki)
    if getattr(st, "ingestor", None) is None:
        return _fallback_extract_upload(
            request, wiki, st, body.text.encode("utf-8"), body.filename
        )
    summary = ingest_upload(
        data=body.text.encode("utf-8"),
        filename=body.filename,
        indexer=st.indexer,
        ingestor=st.ingestor,
        repos=st.repos,
        vault_root=st.vault_root,
        refs_dir=st.refs_dir,
    )
    invalidate_graph()
    _enqueue_librarian_followups(request, wiki, summary, st.repos)
    return UploadResponse(**summary.as_dict())


@router.get("/recalls", response_model=RecallHistoryResponse)
def list_recalls(
    request: Request, limit: int = Query(default=50, ge=1, le=500), wiki: str = WIKI_PARAM
) -> RecallHistoryResponse:
    qs = _ctx(request, wiki).repos.queries.list(limit=limit)
    return RecallHistoryResponse(
        recalls=[
            RecallHistoryItem(id=q.id, text=q.text or "", outcome=q.outcome, created_at=float(q.created_at or 0.0))
            for q in qs
        ]
    )


@router.get("/recall/{query_id}", response_model=RecallDetail)
def recall_detail(request: Request, query_id: str, wiki: str = WIKI_PARAM) -> RecallDetail:
    repos = _ctx(request, wiki).repos
    q = repos.queries.get(query_id)
    if q is None:
        raise HTTPException(status_code=404, detail="recall not found")
    firing = [
        FiringRow(note_id=nid, activation=act, step=step)
        for (nid, act, step) in repos.queries.firing(query_id)
    ]
    return RecallDetail(
        id=q.id, text=q.text or "", outcome=q.outcome,
        created_at=float(q.created_at or 0.0), firing=firing,
    )


@router.post("/recall/{query_id}/outcome")
def set_outcome(request: Request, query_id: str, body: OutcomeRequest, wiki: str = WIKI_PARAM) -> dict:
    st = _ctx(request, wiki)
    if st.repos.queries.get(query_id) is None:
        raise HTTPException(status_code=404, detail="recall not found")
    if body.outcome not in ("success", "partial", "failure"):
        raise HTTPException(status_code=400, detail="invalid outcome")
    summary = apply_outcome(st.repos, query_id, body.outcome, st.cfg)
    invalidate_graph()
    return {"outcome": body.outcome, **summary}
