"""Graph builder: assemble a NetworkX DiGraph from SQLite-backed notes/edges.

This is the synaptic network: nodes are neurons (notes / reference files),
edges are synapses with summed weights and a per-type breakdown.
"""

from __future__ import annotations

from dataclasses import dataclass

import networkx as nx

from ..storage.repos import EdgeRepo, NoteRepo


@dataclass
class _CacheEntry:
    fingerprint: tuple
    graph: nx.DiGraph


_CACHE: dict[int, _CacheEntry] = {}


def _fingerprint(notes_repo: NoteRepo) -> tuple:
    conn = notes_repo.conn
    n = conn.execute(
        "SELECT COUNT(*) AS c, COALESCE(MAX(indexed_at), 0) AS m FROM notes"
    ).fetchone()
    e = conn.execute("SELECT COUNT(*) AS c, TOTAL(weight) AS w FROM edges").fetchone()
    return (n["c"], n["m"], e["c"], round(float(e["w"] or 0.0), 6))


def build_graph(repos, *, use_cache: bool = False) -> nx.DiGraph:
    """Build the directed weighted graph of all notes + edges.

    Multiple edge types between the same (src, dst) pair are summed into a
    single ``weight`` with a ``types`` breakdown preserved for display.
    """
    notes_repo: NoteRepo = repos.notes
    edges_repo: EdgeRepo = repos.edges

    cache_key = id(notes_repo.conn)  # one cached graph per wiki connection
    if use_cache:
        fp = _fingerprint(notes_repo)
        cached = _CACHE.get(cache_key)
        if cached and cached.fingerprint == fp:
            return cached.graph

    g: nx.DiGraph = nx.DiGraph()
    notes = notes_repo.list()
    note_ids = {n.id for n in notes}
    for n in notes:
        g.add_node(
            n.id,
            rel_path=n.rel_path,
            title=n.title,
            tags=list(n.tags or []),
            kind=n.kind,
        )

    for e in edges_repo.all():
        if e.src not in note_ids or e.dst not in note_ids:
            continue
        if g.has_edge(e.src, e.dst):
            data = g[e.src][e.dst]
            data["weight"] = float(data.get("weight", 0.0)) + float(e.weight)
            types = data.setdefault("types", {})
            types[e.edge_type] = float(types.get(e.edge_type, 0.0)) + float(e.weight)
        else:
            g.add_edge(
                e.src, e.dst, weight=float(e.weight), types={e.edge_type: float(e.weight)}
            )

    if use_cache:
        _CACHE[cache_key] = _CacheEntry(fingerprint=_fingerprint(notes_repo), graph=g)
    return g


def invalidate() -> None:
    _CACHE.clear()
