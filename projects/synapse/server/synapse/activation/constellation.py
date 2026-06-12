"""Constellation recall: one merged activation pass across every wiki.

Spec §5.6 escalation: when a cluster-local recall is weak — or the caller asks
with ``scope=all`` — the query re-runs over the merged graph of every wiki.
Node ids are namespaced ``"{wiki_id}:{note_id}"``; bridge grants from the meta
DB join the clusters as ``bridge`` edges (spread both ways — bridges are
mutual grants). The merged engine is throwaway: in-memory learned state,
Hebbian disabled, nothing persisted to any wiki DB, and the query itself is
not recorded — outcome learning stays cluster-local.
"""

from __future__ import annotations

import sqlite3
import uuid
from typing import Dict, List, Tuple

import numpy as np

from ..graph.graph import build_graph
from .engine_v2 import GraphEngine
from .recall import NodeHit, RecallResult, _Edge, _snippet, _sources_line, resolve_sources
from .seeds import select_seeds


class _MergedNote:
    """Engine-facing note wrapper carrying the namespaced id."""

    def __init__(self, wiki_id: str, note) -> None:
        self.id = f"{wiki_id}:{note.id}"
        self.rel_path = note.rel_path
        self.title = note.title
        self.tags = list(note.tags or [])
        self.kind = note.kind


def _scratch_conn() -> sqlite3.Connection:
    """Throwaway engine state: learned heads/gates stay in RAM."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE edge_learned_weights (key TEXT PRIMARY KEY, blob BLOB);
        CREATE TABLE note_meta (note_id TEXT PRIMARY KEY, created_at REAL,
                                last_recall_at REAL, recall_count INTEGER);
        """
    )
    return conn


def constellation_recall(
    registry,
    query: str,
    *,
    max_nodes=None,
    max_tokens=None,
    recency_boost: bool = True,
) -> RecallResult:
    """One merged recall across ``registry.contexts``; scope='constellation'."""
    cfg = registry.cfg
    act_cfg = cfg.activation
    max_nodes = max_nodes or act_cfg.max_nodes
    max_tokens = max_tokens or 4000

    contexts = dict(registry.contexts)

    # --- merged graph: namespaced per-wiki edges + cross-wiki bridges -------
    notes: List[_MergedNote] = []
    lookup: Dict[str, Tuple[object, object]] = {}  # merged id -> (ctx, note)
    edges: List[_Edge] = []
    for wid, ctx in contexts.items():
        for n in ctx.repos.notes.list():
            notes.append(_MergedNote(wid, n))
            lookup[f"{wid}:{n.id}"] = (ctx, n)
        g = build_graph(ctx.repos, use_cache=True)
        for src, dst, data in g.edges(data=True):
            types = data.get("types", {})
            for etype, ew in types.items():
                edges.append(_Edge(f"{wid}:{src}", f"{wid}:{dst}", ew, etype))
            if not types:
                edges.append(
                    _Edge(f"{wid}:{src}", f"{wid}:{dst}", float(data.get("weight", 1.0)), "link")
                )
    for b in registry.meta.list_bridges():
        src, dst = f"{b.from_wiki}:{b.from_note}", f"{b.to_wiki}:{b.to_note}"
        if src in lookup and dst in lookup:
            edges.append(_Edge(src, dst, float(b.weight), "bridge"))
            edges.append(_Edge(dst, src, float(b.weight), "bridge"))

    inh = cfg.recall.inhibition
    engine = GraphEngine(
        edges=edges,
        notes=notes,
        conn=_scratch_conn(),
        dim=cfg.embeddings.dimension,
        num_heads=getattr(act_cfg, "num_heads", 4),
        refractory_steps=getattr(act_cfg, "refractory_steps", 2),
        base_decay=act_cfg.decay,
        base_leak=act_cfg.leak,
        hebbian_lr=0.0,
        weight_decay=0.0,
        min_weight=cfg.learning.min_edge_weight,
        max_weight=cfg.learning.max_edge_weight,
        degree_threshold_factor=getattr(act_cfg, "degree_threshold_factor", 0.12),
        recency_threshold_factor=getattr(act_cfg, "recency_threshold_factor", 0.25),
        inhibition_enabled=inh.enabled,
        inhibition_top_fraction=inh.top_fraction,
        inhibition_min_winners=inh.min_winners,
        inhibition_strength=inh.strength,
    )

    # --- seeds: per-wiki selection, merged + L1-renormalized ----------------
    q_vec = np.asarray(
        registry.embed_provider.embed([query])[0], dtype=np.float32
    ).reshape(-1)
    seeds: Dict[str, float] = {}
    for wid, ctx in contexts.items():
        local = select_seeds(
            repos=ctx.repos,
            query_embedding=q_vec,
            query_text=query,
            seed_count=act_cfg.seed_count,
            recency_boost=recency_boost,
        )
        for nid, val in local.items():
            seeds[f"{wid}:{nid}"] = float(val)
    total = sum(seeds.values())
    if total > 0:
        seeds = {k: v / total for k, v in seeds.items()}

    result = engine.run(
        seeds, steps=getattr(act_cfg, "steps", 5), query_vec=None, enable_hebbian=False
    )

    # --- response: snippets/sources resolved in each hit's home wiki --------
    final = sorted(result.final.items(), key=lambda kv: kv[1], reverse=True)
    hits: List[NodeHit] = []
    md_parts: List[str] = []
    char_budget = max(0, int(max_tokens) * 4)
    used = 0
    for merged_id, activation in final[:max_nodes]:
        pair = lookup.get(merged_id)
        if pair is None:
            continue
        ctx, note = pair
        sources = resolve_sources(ctx.repos, ctx.vault_root, note)
        hits.append(
            NodeHit(
                id=merged_id,  # NodeHit.id keeps the "{wiki}:{id}" form
                title=note.title,
                path=note.rel_path,
                kind=note.kind,
                activation=float(activation),
                step=result.first_fired_step.get(merged_id, -1),
                snippet=_snippet(note.content or ""),
                sources=sources,
            )
        )
        chunk = (
            f"## {note.title or note.rel_path}\n\n{note.content or ''}\n\n"
            f"{_sources_line(sources)}"
        )
        if used + len(chunk) <= char_budget:
            md_parts.append(chunk)
            used += len(chunk)
        elif used < char_budget:
            md_parts.append(chunk[: char_budget - used])
            used = char_budget

    return RecallResult(
        query_id=str(uuid.uuid4()),
        nodes=hits,
        markdown="".join(md_parts),
        trace=[{str(k): float(v) for k, v in step.items()} for step in result.trace],
        seeds={str(k): float(v) for k, v in seeds.items()},
        hebbian_updates=0,
        steps_used=len(result.trace),
        scope="constellation",
    )
