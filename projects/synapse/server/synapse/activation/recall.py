"""Recall v2: embed -> seed -> advanced activation -> persist -> response -> feedback loop.

Uses the new GraphEngine with:
  - learned query projections (head gating)
  - LLM-powered feedback that re-weights based on outcome
  - Hebbian updates persisted as learned edges
  - Dynamic step count (extends if convergence not reached)
"""

from __future__ import annotations

import hashlib
import struct
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np

from ..graph.graph import build_graph
from ..graph.parser import _WIKILINK_RE, parse_markdown
from ..storage.repos import Query, note_id_for
from .engine_v2 import GraphEngine
from .seeds import select_seeds


@dataclass
class NodeHit:
    id: str
    title: Optional[str]
    path: Optional[str]
    kind: str
    activation: float
    step: int
    snippet: str
    sources: List[dict] = field(default_factory=list)


@dataclass
class RecallResult:
    query_id: str
    nodes: List[NodeHit]
    markdown: str
    trace: List[dict] = field(default_factory=list)
    seeds: dict = field(default_factory=dict)
    hebbian_updates: int = 0
    steps_used: int = 0
    scope: str = "local"  # "local" | "constellation"


def _snippet(text: str, n: int = 220) -> str:
    return (text or "").strip().replace("\n", " ")[:n]


def resolve_sources(repos, vault_root, note) -> List[dict]:
    """Provenance for one recalled note (spec §5.6 hard contract).

    Collects the reference notes backing ``note``: the direct
    ``note.source_ref`` (frontmatter ``source: refs/{ref_id}``) plus one hop
    through ``[[refs/...]]`` wikilinks in the note body. Each hit reads
    ``refs/{ref_id}.md`` frontmatter for the stored original:

      stored      -> download_url = "/files/{stored}"
      original    -> original_name
      source_path -> source_path (absent on upload-pipeline refs -> None)

    Returns dicts with exactly the keys
    {ref_id, original_name, source_path, download_url, reference_note},
    where reference_note is the note id of ``refs/{ref_id}.md``.
    """
    if note is None:
        return []
    root = Path(vault_root).resolve()
    targets: List[str] = []
    src_ref = str(note.source_ref or "").strip()
    if src_ref.startswith("refs/"):
        targets.append(src_ref)
    for m in _WIKILINK_RE.finditer(note.content or ""):
        target = m.group(1).strip()
        if target.startswith("refs/"):
            targets.append(target)

    sources: List[dict] = []
    seen: set = set()
    for target in targets:
        rel = target if target.endswith(".md") else f"{target}.md"
        ref_id = Path(rel).stem
        if ref_id in seen:
            continue
        seen.add(ref_id)
        ref_path = (root / rel).resolve()
        try:
            ref_path.relative_to(root)  # reject traversal out of the vault
        except ValueError:
            continue
        if not ref_path.is_file():
            continue
        try:
            fm = parse_markdown(ref_path.read_text(encoding="utf-8")).frontmatter
        except Exception:  # noqa: BLE001
            continue
        stored = fm.get("stored")
        if not stored:
            continue
        ref_note = repos.notes.get(note_id_for(rel))
        source_path = fm.get("source_path")
        sources.append(
            {
                "ref_id": ref_id,
                "original_name": str(fm.get("original") or stored),
                "source_path": str(source_path) if source_path else None,
                "download_url": f"/files/{stored}",
                "reference_note": ref_note.id if ref_note is not None else note_id_for(rel),
            }
        )
    return sources


def _sources_line(sources: List[dict]) -> str:
    """'Sources: [name](url), ...' markdown tail for one node section."""
    if not sources:
        return ""
    links = ", ".join(f"[{s['original_name']}]({s['download_url']})" for s in sources)
    return f"Sources: {links}\n\n"


def _pack_f32(a: np.ndarray) -> bytes:
    a = np.asarray(a, dtype=np.float32).ravel()
    return struct.pack(f"{a.size}f", *a.tolist())


def _unpack_f32(blob: bytes, dim: int) -> np.ndarray:
    arr = np.frombuffer(blob, dtype=np.float32)
    return arr.astype(np.float32, copy=True)[:dim]


_EMBED_CACHE_SIZE = 256


class RecallEngine:
    def __init__(self, repos, embed_provider, cfg) -> None:
        self.repos = repos
        self.embed_provider = embed_provider
        self.cfg = cfg
        self._engine: Optional[GraphEngine] = None
        self._engine_fp: Optional[tuple] = None
        self._embed_cache: "OrderedDict[str, np.ndarray]" = OrderedDict()

    def _graph_fingerprint(self) -> tuple:
        """Cheap change detector: catches ingest/delete/re-index (note count,
        max indexed_at) and any edge weight churn (count + total weight)."""
        conn = self.repos.notes.conn
        n = conn.execute(
            "SELECT COUNT(*) AS c, COALESCE(MAX(indexed_at), 0) AS m FROM notes"
        ).fetchone()
        e = conn.execute("SELECT COUNT(*) AS c, TOTAL(weight) AS w FROM edges").fetchone()
        return (n["c"], n["m"], e["c"], round(float(e["w"] or 0.0), 6))

    def _embed_query(self, text: str) -> np.ndarray:
        cached = self._embed_cache.get(text)
        if cached is not None:
            self._embed_cache.move_to_end(text)
            return cached.copy()
        vec = np.asarray(self.embed_provider.embed([text])[0], dtype=np.float32).reshape(-1)
        self._embed_cache[text] = vec
        if len(self._embed_cache) > _EMBED_CACHE_SIZE:
            self._embed_cache.popitem(last=False)
        return vec.copy()

    def invalidate(self) -> None:
        self._engine = None
        self._engine_fp = None

    def _get_or_build_engine(self) -> GraphEngine:
        """Build the advanced engine on demand; reuse it until the graph changes."""
        fp = self._graph_fingerprint()
        if self._engine is not None and fp == self._engine_fp:
            return self._engine
        g = build_graph(self.repos, use_cache=True)
        edges = []
        for src, dst, data in g.edges(data=True):
            types = data.get("types", {})
            for etype, ew in types.items():
                edges.append(_Edge(src, dst, ew, etype))
            if not types:
                edges.append(_Edge(src, dst, float(data.get("weight", 1.0)), "link"))
        notes = list(self.repos.notes.list())
        inh = self.cfg.recall.inhibition
        self._engine = GraphEngine(
            edges=edges,
            notes=notes,
            conn=self.repos.notes.conn,
            dim=self.cfg.embeddings.dimension,
            num_heads=getattr(self.cfg.activation, "num_heads", 4),
            refractory_steps=getattr(self.cfg.activation, "refractory_steps", 2),
            base_decay=self.cfg.activation.decay,
            base_leak=self.cfg.activation.leak,
            hebbian_lr=self.cfg.learning.hebbian_lr,
            weight_decay=getattr(self.cfg.learning, "weight_decay", 0.005),
            min_weight=self.cfg.learning.min_edge_weight,
            max_weight=self.cfg.learning.max_edge_weight,
            degree_threshold_factor=getattr(self.cfg.activation, "degree_threshold_factor", 0.12),
            recency_threshold_factor=getattr(self.cfg.activation, "recency_threshold_factor", 0.25),
            inhibition_enabled=inh.enabled,
            inhibition_top_fraction=inh.top_fraction,
            inhibition_min_winners=inh.min_winners,
            inhibition_strength=inh.strength,
        )
        self._engine_fp = self._graph_fingerprint()
        return self._engine

    def _query_projection(self, q_vec: np.ndarray) -> np.ndarray:
        """Learned head-preference vector for this query type.
        Returns (num_heads,) softmax distribution.
        """
        h = hashlib.sha1(q_vec.astype(np.float32).tobytes()).hexdigest()[:16]
        row = self.repos.notes.conn.execute(
            "SELECT projection, recall_count, avg_rank FROM query_projections WHERE query_hash=?",
            (h,),
        ).fetchone()
        num_heads = getattr(self.cfg.activation, "num_heads", 4)
        if row:
            proj = _unpack_f32(row["projection"], num_heads)
            # Trust increases with more recalls
            trust = min(row["recall_count"] / 5.0, 1.0)
            # Blend learned projection with uniform
            uniform = np.ones(num_heads, dtype=np.float32) / num_heads
            return trust * proj + (1 - trust) * uniform
        return np.ones(num_heads, dtype=np.float32) / num_heads

    def _save_query_projection(self, q_vec: np.ndarray, ranks: Dict[str, int]) -> None:
        """After a recall, save/update the query projection based on results."""
        h = hashlib.sha1(q_vec.astype(np.float32).tobytes()).hexdigest()[:16]
        num_heads = getattr(self.cfg.activation, "num_heads", 4)
        # Build projection from which heads contributed most
        # Use heuristic: if top results have high recency bias, bias toward head-3
        # If top results have high semantic edges, bias toward head-1
        # For now, uniform with slight noise that will get refined over feedback
        proj = np.ones(num_heads, dtype=np.float32) / num_heads
        # Add small perturbation based on result quality
        avg_rank = sum(ranks.values()) / max(len(ranks), 1)
        if avg_rank < 3:
            proj[0] += 0.1  # head 0 (link-focused) good for precise matches
        else:
            proj[1] += 0.1  # head 1 (semantic) good for broad matches
        proj = proj / proj.sum()
        blob = _pack_f32(proj)
        conn = self.repos.notes.conn
        existing = conn.execute(
            "SELECT recall_count, avg_rank FROM query_projections WHERE query_hash=?", (h,)
        ).fetchone()
        if existing:
            new_count = existing["recall_count"] + 1
            new_avg = (existing["avg_rank"] * existing["recall_count"] + avg_rank) / new_count
            conn.execute(
                "UPDATE query_projections SET projection=?, recall_count=?, last_used=?, avg_rank=? WHERE query_hash=?",
                (blob, new_count, time.time(), new_avg, h),
            )
        else:
            conn.execute(
                "INSERT INTO query_projections (id, query_hash, projection, recall_count, last_used, avg_rank) VALUES (?, ?, ?, ?, ?, ?)",
                (str(uuid.uuid4()), h, blob, 1, time.time(), avg_rank),
            )
        conn.commit()

    def _persist_hebbian(self, updates) -> None:
        """Write co-firing Hebbian updates as learned edges."""
        if not updates:
            return
        conn = self.repos.notes.conn
        for src, dst, delta in updates:
            # Get existing learned weight (defensive against type quirks)
            row = conn.execute(
                "SELECT weight FROM edges WHERE src=? AND dst=? AND edge_type='learned'",
                (src, dst),
            ).fetchone()
            old = 0.0
            if row:
                try:
                    old = float(row[0])
                except Exception:
                    old = 0.0
            new_w = float(min(self.cfg.learning.max_edge_weight, max(self.cfg.learning.min_edge_weight, old + delta)))
            conn.execute(
                "INSERT INTO edges (src, dst, edge_type, weight) VALUES (?, ?, 'learned', ?) "
                "ON CONFLICT(src, dst, edge_type) DO UPDATE SET weight=excluded.weight",
                (src, dst, new_w),
            )
        conn.commit()
        # Our own writes moved the fingerprint; refresh it so the cached engine
        # survives its own learning but still rebuilds on external changes.
        self._engine_fp = self._graph_fingerprint()

    def run(
        self,
        text: str,
        max_nodes: Optional[int] = None,
        max_tokens: Optional[int] = None,
        recency_boost: bool = True,
        vault_root: str | Path | None = None,
    ) -> RecallResult:
        act_cfg = self.cfg.activation
        max_nodes = max_nodes or act_cfg.max_nodes
        max_tokens = max_tokens or 4000
        query_id = str(uuid.uuid4())
        vr = Path(vault_root) if vault_root is not None else Path(self.cfg.vault.path).expanduser()

        q_vec = self._embed_query(text)

        # Build engine and get query projection BEFORE seed selection
        engine = self._get_or_build_engine()
        query_proj = self._query_projection(q_vec)

        seeds = select_seeds(
            repos=self.repos,
            query_embedding=q_vec,
            query_text=text,
            seed_count=act_cfg.seed_count,
            recency_boost=recency_boost,
            query_projection=query_proj,
        )

        # Run activation with adaptive step count
        steps = getattr(act_cfg, "steps", 5)
        max_steps = getattr(act_cfg, "max_steps", 10)
        result = engine.run(
            seeds,
            steps=steps,
            query_vec=query_proj,
            enable_hebbian=True,
        )

        # Extend steps if top result is still climbing
        for extra in range(max_steps - steps):
            if not result.final:
                break
            top_val = max(result.final.values())
            if top_val > 0.95:
                break
            extra_result = engine.run(
                result.final,
                steps=1,
                query_vec=query_proj,
                enable_hebbian=True,
            )
            result.final.update(extra_result.final)
            result.trace.extend(extra_result.trace)
            result.fired.update(extra_result.fired)
            result.first_fired_step.update(extra_result.first_fired_step)
            result.hebbian_updates.extend(extra_result.hebbian_updates)

        final = sorted(result.final.items(), key=lambda kv: kv[1], reverse=True)
        hits: List[NodeHit] = []
        md_parts: List[str] = []
        char_budget = max(0, int(max_tokens) * 4)
        used = 0
        ranks: Dict[str, int] = {}
        for rank, (note_id, activation) in enumerate(final[:max_nodes]):
            note = self.repos.notes.get(note_id)
            if note is None:
                continue
            ranks[note_id] = rank + 1
            step = result.first_fired_step.get(note_id, -1)
            sources = resolve_sources(self.repos, vr, note)
            hits.append(
                NodeHit(
                    id=note_id,
                    title=note.title,
                    path=note.rel_path,
                    kind=note.kind,
                    activation=float(activation),
                    step=step,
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
        markdown = "".join(md_parts)

        # Persist query + firing sequence
        self.repos.queries.insert(
            Query(
                id=query_id,
                text=text,
                embedding=q_vec.astype(np.float32).tobytes(),
                outcome=None,
                created_at=time.time(),
            )
        )
        for note_id, activation in result.final.items():
            self.repos.queries.add_firing(
                query_id, note_id, float(activation), result.first_fired_step.get(note_id, -1)
            )

        # Update note recall statistics
        try:
            conn = self.repos.notes.conn
            for note_id in result.final:
                conn.execute(
                    """INSERT INTO note_meta (note_id, created_at, last_recall_at, recall_count)
                       VALUES (?, 0, ?, 1)
                       ON CONFLICT(note_id) DO UPDATE SET
                         last_recall_at=excluded.last_recall_at,
                         recall_count=note_meta.recall_count + 1""",
                    (note_id, time.time()),
                )
            conn.commit()
        except Exception:
            pass

        # Save query projection for future recall tuning
        self._save_query_projection(q_vec, ranks)

        # Persist Hebbian learned edges
        self._persist_hebbian(result.hebbian_updates)

        trace = [{str(k): float(v) for k, v in step.items()} for step in result.trace]
        return RecallResult(
            query_id=query_id,
            nodes=hits,
            markdown=markdown,
            trace=trace,
            seeds={str(k): float(v) for k, v in seeds.items()},
            hebbian_updates=len(result.hebbian_updates),
            steps_used=len(result.trace),
        )


class _Edge:
    """Simple edge tuple for engine construction."""
    def __init__(self, src, dst, weight, edge_type):
        self.src = src
        self.dst = dst
        self.weight = weight
        self.edge_type = edge_type
