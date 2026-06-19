"""Auto-wiring daemon: background graph self-optimization.

Continuously scans the graph for missed connections, strengthens
well-traveled pathways, prunes weak edges, and bridges structurally
similar notes. Designed to run periodically (cron or threaded).

Strategies:
  1. Co-occurrence wiring: notes frequently recalled together get learned edges
  2. Semantic bridging: notes with high embedding similarity but no edge get semantic links
  3. Tag cluster wiring: notes in same tag cluster get tag edges if missing
  4. Weak edge pruning: edges below min_weight that haven't been traversed in N days
  5. Pathway strengthening: edges on successful recall paths get boosted
"""

from __future__ import annotations

import hashlib
import struct
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

import numpy as np


def _pack_f32(a: np.ndarray) -> bytes:
    a = np.asarray(a, dtype=np.float32).ravel()
    return struct.pack(f"{a.size}f", *a.tolist())


def _unpack_f32(blob: bytes, dim: int) -> np.ndarray:
    arr = np.frombuffer(blob, dtype=np.float32)
    return arr.astype(np.float32, copy=True)[:dim]


_REPLAY_WINDOW_SECONDS = 86400 * 7  # "recent" successes = the last week
_REPLAY_MAX_QUERIES = 20            # newest successes replayed per pass


@dataclass
class WiringSummary:
    wired: int = 0
    strengthened: int = 0
    pruned: int = 0
    replayed: int = 0
    errors: List[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "wired": self.wired,
            "strengthened": self.strengthened,
            "pruned": self.pruned,
            "replayed": self.replayed,
            "errors": self.errors,
        }


class AutoWiringDaemon:
    """Runs graph optimization passes."""

    def __init__(
        self,
        repos,
        embed_provider,
        cfg,
        *,
        semantic_threshold: float = 0.72,
        cooccurrence_threshold: int = 2,
        prune_age_hours: float = 336.0,  # 2 weeks
        strengthen_success_boost: float = 0.1,
    ) -> None:
        self.repos = repos
        self.embed_provider = embed_provider
        self.cfg = cfg
        self.semantic_threshold = semantic_threshold
        self.cooccurrence_threshold = cooccurrence_threshold
        self.prune_age_hours = prune_age_hours
        self.strengthen_success_boost = strengthen_success_boost

    def run(self) -> WiringSummary:
        summary = WiringSummary()
        conn = self.repos.notes.conn

        # 1. Co-occurrence wiring: find note pairs that fire together often
        cooc_rows = conn.execute(
            """
            SELECT a.note_id AS n1, b.note_id AS n2, COUNT(*) AS c
            FROM firings a
            JOIN firings b ON a.query_id = b.query_id AND a.note_id < b.note_id
            WHERE a.step = b.step
              AND a.note_id IN (SELECT id FROM notes)
              AND b.note_id IN (SELECT id FROM notes)
            GROUP BY n1, n2
            HAVING c >= ?
            """,
            (self.cooccurrence_threshold,),
        ).fetchall()
        for row in cooc_rows:
            n1, n2, count = row["n1"], row["n2"], row["c"]
            # Check if a learned edge already exists
            existing = conn.execute(
                "SELECT weight FROM edges WHERE src=? AND dst=? AND edge_type='learned'",
                (n1, n2),
            ).fetchone()
            if existing:
                # Strengthen
                new_w = min(self.cfg.learning.max_edge_weight, existing["weight"] + 0.05 * count)
                conn.execute(
                    "UPDATE edges SET weight=? WHERE src=? AND dst=? AND edge_type='learned'",
                    (new_w, n1, n2),
                )
                summary.strengthened += 1
            else:
                # Create new learned edge
                weight = min(self.cfg.learning.max_edge_weight, 0.3 + 0.1 * count)
                conn.execute(
                    "INSERT INTO edges (src, dst, edge_type, weight) VALUES (?, ?, 'learned', ?)",
                    (n1, n2, weight),
                )
                summary.wired += 1
                # Log the auto-wiring
                conn.execute(
                    "INSERT INTO auto_wiring_log (run_at, source, target, edge_type, weight, reason) "
                    "VALUES (?, ?, ?, 'learned', ?, 'co-occurrence firing')",
                    (time.time(), n1, n2, weight),
                )

        # 2. Semantic bridging: connect each note to its top-k most-similar
        #    peers that have no edge yet. Capped per node (top-k, the same
        #    fan-out the indexer uses for semantic edges) so a tightly
        #    clustered set can't saturate into a fully-connected mesh — that
        #    floods spreading activation and destroys recall selectivity.
        notes = self.repos.notes.list()
        note_ids = [n.id for n in notes]
        if len(note_ids) >= 2:
            emb_map = self._load_embeddings(note_ids)
            ids = [nid for nid in note_ids if nid in emb_map]
            if len(ids) >= 2:
                mat = np.stack([emb_map[i] for i in ids]).astype(np.float32)
                sim = mat @ mat.T
                np.fill_diagonal(sim, -np.inf)
                top_k = max(1, int(getattr(self.cfg.edges, "semantic_top_k", 6)))
                for i, nid in enumerate(ids):
                    made = 0
                    # strongest peers first; stop at the cap or below threshold
                    for j in np.argsort(-sim[i]):
                        if made >= top_k:
                            break
                        s = float(sim[i, j])
                        if s < self.semantic_threshold:
                            break  # sorted desc -> nothing stronger remains
                        dst = ids[j]
                        # skip pairs already connected in either direction
                        existing = conn.execute(
                            "SELECT 1 FROM edges WHERE (src=? AND dst=?) OR (src=? AND dst=?)",
                            (nid, dst, dst, nid),
                        ).fetchone()
                        if existing:
                            continue
                        weight = min(self.cfg.learning.max_edge_weight, s)
                        conn.execute(
                            "INSERT INTO edges (src, dst, edge_type, weight) VALUES (?, ?, 'learned', ?) "
                            "ON CONFLICT(src, dst, edge_type) DO UPDATE SET weight=excluded.weight",
                            (nid, dst, weight),
                        )
                        summary.wired += 1
                        conn.execute(
                            "INSERT INTO auto_wiring_log (run_at, source, target, edge_type, weight, reason) "
                            "VALUES (?, ?, ?, 'learned', ?, 'semantic bridging')",
                            (time.time(), nid, dst, weight),
                        )
                        made += 1

        # 3. Pathway strengthening: edges on successful recall paths
        success_queries = conn.execute(
            "SELECT id FROM queries WHERE outcome = 'success' AND created_at > ?",
            (time.time() - 86400 * 7,),
        ).fetchall()
        for qrow in success_queries:
            qid = qrow["id"]
            # Get the firing sequence for this query
            firings = conn.execute(
                "SELECT note_id, step, activation FROM firings WHERE query_id = ? ORDER BY step",
                (qid,),
            ).fetchall()
            for i in range(len(firings) - 1):
                src = firings[i]["note_id"]
                dst = firings[i + 1]["note_id"]
                # Only LEARNED edges may be strengthened. Without the type
                # filter this clobbered the co-located semantic/tag/link edge
                # too, inflating its weight to the ceiling and destroying the
                # cosine-similarity / base-weight meaning the engine relies on.
                existing = conn.execute(
                    "SELECT weight FROM edges WHERE src=? AND dst=? AND edge_type='learned'",
                    (src, dst),
                ).fetchone()
                if existing:
                    new_w = min(
                        self.cfg.learning.max_edge_weight,
                        existing["weight"] + self.strengthen_success_boost,
                    )
                    conn.execute(
                        "UPDATE edges SET weight=? WHERE src=? AND dst=? AND edge_type='learned'",
                        (new_w, src, dst),
                    )
                    summary.strengthened += 1

        # 3b. Consolidation/replay: re-fire recent successful recalls (§5.6)
        if self.cfg.auto_wiring.replay_enabled:
            try:
                self._replay_recent_successes(summary)
            except Exception as exc:  # noqa: BLE001
                summary.errors.append(f"replay failed: {exc}")

        # 4. Weak edge pruning: learned edges below min_weight that are old
        # (not fired in any recent recall — checked via queries.created_at)
        cutoff = time.time() - self.prune_age_hours * 3600
        recent_pairs = conn.execute(
            """
            SELECT DISTINCT f.note_id || ':' || f2.note_id AS pair
            FROM firings f
            JOIN firings f2 ON f.query_id = f2.query_id AND f.note_id < f2.note_id
            JOIN queries q ON q.id = f.query_id
            WHERE q.created_at > ?
            """,
            (cutoff,),
        ).fetchall()
        recent_pair_set = {r[0] for r in recent_pairs}
        prune_candidates = conn.execute(
            "SELECT src, dst, edge_type, weight FROM edges WHERE edge_type = 'learned' AND weight < ?",
            (self.cfg.learning.min_edge_weight * 2,),
        ).fetchall()
        for row in prune_candidates:
            src, dst, etype, w = row["src"], row["dst"], row["edge_type"], row["weight"]
            pair = f"{src}:{dst}"
            if pair in recent_pair_set:
                continue
            # Only prune if edge is very weak
            if w < self.cfg.learning.min_edge_weight:
                conn.execute(
                    "DELETE FROM edges WHERE src=? AND dst=? AND edge_type=?",
                    (src, dst, etype),
                )
                summary.pruned += 1

        conn.commit()
        return summary

    # ------------------------------------------------------------- replay
    def _replay_engine(self, hebbian_lr: float):
        """Fresh GraphEngine over this wiki's graph (same construction as
        RecallEngine._get_or_build_engine), at the replay learning rate."""
        from ..graph.graph import build_graph
        from .engine_v2 import GraphEngine
        from .recall import _Edge

        notes = self.repos.notes.list()
        if not notes:
            return None
        g = build_graph(self.repos, use_cache=True)
        edges = []
        for src, dst, data in g.edges(data=True):
            types = data.get("types", {})
            for etype, ew in types.items():
                edges.append(_Edge(src, dst, ew, etype))
            if not types:
                edges.append(_Edge(src, dst, float(data.get("weight", 1.0)), "link"))
        act_cfg = self.cfg.activation
        inh = self.cfg.recall.inhibition
        return GraphEngine(
            edges=edges,
            notes=notes,
            conn=self.repos.notes.conn,
            dim=self.cfg.embeddings.dimension,
            num_heads=getattr(act_cfg, "num_heads", 4),
            refractory_steps=getattr(act_cfg, "refractory_steps", 2),
            base_decay=act_cfg.decay,
            base_leak=act_cfg.leak,
            hebbian_lr=hebbian_lr,
            weight_decay=getattr(self.cfg.learning, "weight_decay", 0.005),
            min_weight=self.cfg.learning.min_edge_weight,
            max_weight=self.cfg.learning.max_edge_weight,
            degree_threshold_factor=getattr(act_cfg, "degree_threshold_factor", 0.12),
            recency_threshold_factor=getattr(act_cfg, "recency_threshold_factor", 0.25),
            inhibition_enabled=inh.enabled,
            inhibition_top_fraction=inh.top_fraction,
            inhibition_min_winners=inh.min_winners,
            inhibition_strength=inh.strength,
        )

    def _replay_recent_successes(self, summary: WiringSummary) -> None:
        """Consolidation/replay (spec §5.6): re-fire the pathways of recent
        ``success`` recalls and re-apply their Hebbian co-firing updates at
        ``hebbian_lr * replay_lr_factor``. The graph reorganizes offline;
        unused edges keep decaying via the existing pruning pass."""
        lr = float(self.cfg.learning.hebbian_lr) * float(self.cfg.auto_wiring.replay_lr_factor)
        if lr <= 0.0:
            return
        conn = self.repos.notes.conn
        rows = conn.execute(
            "SELECT id FROM queries WHERE outcome = 'success' AND created_at > ? "
            "ORDER BY created_at DESC LIMIT ?",
            (time.time() - _REPLAY_WINDOW_SECONDS, _REPLAY_MAX_QUERIES),
        ).fetchall()
        if not rows:
            return
        engine = self._replay_engine(lr)
        if engine is None:
            return
        w_min = float(self.cfg.learning.min_edge_weight)
        w_max = float(self.cfg.learning.max_edge_weight)
        steps = getattr(self.cfg.activation, "steps", 5)
        for qrow in rows:
            firing = self.repos.queries.firing(qrow["id"])
            seeds = {nid: float(act) for nid, act, _step in firing if act > 0}
            if len(seeds) < 2:
                continue
            total = sum(seeds.values())
            seeds = {nid: val / total for nid, val in seeds.items()}
            result = engine.run(seeds, steps=steps, query_vec=None, enable_hebbian=True)
            for src, dst, delta in result.hebbian_updates:
                row = conn.execute(
                    "SELECT weight FROM edges WHERE src=? AND dst=? AND edge_type='learned'",
                    (src, dst),
                ).fetchone()
                old = float(row["weight"]) if row else 0.0
                # float(): deltas are np.float32 — sqlite3 would bind them as
                # BLOBs and silently corrupt the weight column.
                new_w = float(max(w_min, min(w_max, old + float(delta))))
                conn.execute(
                    "INSERT INTO edges (src, dst, edge_type, weight) VALUES (?, ?, 'learned', ?) "
                    "ON CONFLICT(src, dst, edge_type) DO UPDATE SET weight=excluded.weight",
                    (src, dst, new_w),
                )
                summary.replayed += 1
        conn.commit()

    def _load_embeddings(self, note_ids: list[str]) -> dict[str, np.ndarray]:
        from ..graph.indexer import _unpack_vec

        if not note_ids:
            return {}
        conn = self.repos.notes.conn
        out: dict[str, np.ndarray] = {}
        dim = self.cfg.embeddings.dimension
        CHUNK = 500
        for i in range(0, len(note_ids), CHUNK):
            chunk = note_ids[i : i + CHUNK]
            placeholders = ",".join("?" * len(chunk))
            rows = conn.execute(
                f"SELECT note_id, embedding FROM note_vec WHERE note_id IN ({placeholders})",
                tuple(chunk),
            ).fetchall()
            for r in rows:
                out[r["note_id"]] = _unpack_vec(r["embedding"], dim)
        return out


def run_auto_wiring_once(deps) -> WiringSummary:
    """Convenience: run one pass from the dependency namespace."""
    daemon = AutoWiringDaemon(
        repos=deps.repos,
        embed_provider=deps.embed_provider,
        cfg=deps.cfg,
    )
    return daemon.run()
