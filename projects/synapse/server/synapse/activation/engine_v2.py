"""Advanced spreading-activation engine v2.

Multi-head attention over the graph, Hebbian plasticity, per-node adaptive
thresholds, refractory periods, and query-gated pathways. Pure numpy + scipy
sparse matrices for efficiency at medium scale.

Key concepts:
  - *heads*: each head is a learned attention pattern over edge types
  - *refractory*: nodes can't fire again for N steps after firing
  - *adaptive thresholds*: high-degree nodes need more activation to fire;
    recently-recalled nodes need less (priming)
  - *Hebbian plasticity*: when src and dst fire in same step, edge weight
    increases; weights are clamped and decay toward baseline over time
  - *gating*: query embedding biases which edge types are active

All learned weights are persisted to SQLite so the brain evolves.
"""

from __future__ import annotations

import logging
import math
import struct
import time
from dataclasses import dataclass, field
from typing import Dict, Hashable, List, Optional, Set, Tuple

import numpy as np
from scipy import sparse

log = logging.getLogger(__name__)

# --- learned-head persistence helpers --------------------------------


def _pack_f32(a: np.ndarray) -> bytes:
    a = np.asarray(a, dtype=np.float32).ravel()
    return struct.pack(f"{a.size}f", *a.tolist())


def _unpack_f32(blob: bytes, dim: int) -> np.ndarray:
    arr = np.frombuffer(blob, dtype=np.float32)
    return arr.astype(np.float32, copy=True)[:dim]


# ------------------------------------------------------------------ engine


def _softmax(x: np.ndarray, axis: int = -1) -> np.ndarray:
    e = np.exp(x - np.max(x, axis=axis, keepdims=True))
    return e / (np.sum(e, axis=axis, keepdims=True) + 1e-12)


@dataclass
class ActivationResult:
    final: dict[str, float]
    trace: list[dict[str, float]] = field(default_factory=list)
    fired: set[str] = field(default_factory=set)
    first_fired_step: dict[str, int] = field(default_factory=dict)
    hebbian_updates: list[Tuple[str, str, float]] = field(default_factory=list)


class GraphEngine:
    """Build once per graph, then run many activations."""

    def __init__(
        self,
        edges,
        notes,
        conn,
        *,
        dim: int = 384,
        num_heads: int = 4,
        refractory_steps: int = 2,
        base_decay: float = 0.55,
        base_leak: float = 0.88,
        hebbian_lr: float = 0.08,
        weight_decay: float = 0.005,
        min_weight: float = 0.05,
        max_weight: float = 3.5,
        degree_threshold_factor: float = 0.12,
        recency_threshold_factor: float = 0.25,
        max_refractory_discount: float = 0.6,
        inhibition_enabled: bool = True,
        inhibition_top_fraction: float = 0.2,
        inhibition_min_winners: int = 3,
        inhibition_strength: float = 0.5,
    ):
        self.conn = conn
        self.dim = dim
        self.num_heads = num_heads
        self.refractory_steps = refractory_steps
        self.base_decay = base_decay
        self.base_leak = base_leak
        self.hebbian_lr = hebbian_lr
        self.weight_decay = weight_decay
        self.min_weight = min_weight
        self.max_weight = max_weight
        self.degree_threshold_factor = degree_threshold_factor
        self.recency_threshold_factor = recency_threshold_factor
        self.max_refractory_discount = max_refractory_discount
        self.inhibition_enabled = inhibition_enabled
        self.inhibition_top_fraction = inhibition_top_fraction
        self.inhibition_min_winners = inhibition_min_winners
        self.inhibition_strength = inhibition_strength

        # --- Build node index ------------------------------------------------
        self.notes = {n.id: n for n in notes}
        self.nodes = list(self.notes.keys())
        self.n = len(self.nodes)
        if self.n == 0:
            self._empty = True
            return
        self._empty = False
        self.idx = {node: i for i, node in enumerate(self.nodes)}

        # Define edge types early (needed by _load_or_init_gate)
        self.edge_types = ["link", "tag", "semantic", "learned"]
        self.type_idx = {t: i for i, t in enumerate(self.edge_types)}

        # --- Degree map (used for adaptive thresholds) -----------------------
        out_deg: Dict[str, int] = {nid: 0 for nid in self.nodes}
        in_deg: Dict[str, int] = {nid: 0 for nid in self.nodes}
        for e in edges:
            out_deg[e.src] = out_deg.get(e.src, 0) + 1
            in_deg[e.dst] = in_deg.get(e.dst, 0) + 1
        self.degree = {nid: math.sqrt(out_deg[nid] * in_deg[nid] + 1) for nid in self.nodes}
        deg_max = max(self.degree.values()) if self.degree else 1
        self.norm_degree = {nid: self.degree[nid] / deg_max for nid in self.nodes}

        # --- Load / init learned head matrices -------------------------------
        self.head_weights = self._load_or_init_heads()
        # head_weights shape: (num_heads, n, n)  — dense for now; sparse later

        # --- Edge-type gating vector (learned per type) ----------------------
        self.type_gate = self._load_or_init_gate()
        # type_gate shape: (num_edge_types, num_heads)

        # --- Recency bias from note_meta -------------------------------------
        self.recency_bias = self._load_recency()

        # --- Build per-type adjacency matrices --------------------------------
        # Edge types outside the learned-gate vocabulary (e.g. cross-wiki
        # "bridge" edges in constellation recall) still get an adjacency
        # matrix; they spread through the default link gate via
        # type_idx.get(etype, 0) in the step loop.
        extra_types = sorted({e.edge_type for e in edges} - set(self.edge_types))
        self.adj_by_type: Dict[str, sparse.csr_matrix] = {}
        for etype in self.edge_types + extra_types:
            rows, cols, data = [], [], []
            for e in edges:
                if e.edge_type != etype:
                    continue
                if e.src not in self.idx or e.dst not in self.idx:
                    continue
                rows.append(self.idx[e.src])
                cols.append(self.idx[e.dst])
                data.append(float(e.weight))
            if rows:
                m = sparse.csr_matrix(
                    (data, (rows, cols)),
                    shape=(self.n, self.n),
                    dtype=np.float32,
                )
            else:
                m = sparse.csr_matrix((self.n, self.n), dtype=np.float32)
            self.adj_by_type[etype] = m

        from typing import cast
        self.combined_adj = cast(sparse.csr_matrix, sum(self.adj_by_type.values(), sparse.csr_matrix((self.n, self.n), dtype=np.float32)))
        # Row-normalize combined adjacency for basic spread
        row_sums = np.asarray(self.combined_adj.sum(axis=1)).ravel()
        safe = np.where(row_sums == 0, 1.0, row_sums)
        diag_inv = sparse.diags(1.0 / safe)
        self.norm_adj = diag_inv @ self.combined_adj

    # --------------------------------------------------------- persistence

    def _load_or_init_heads(self) -> np.ndarray:
        """Learned attention head matrices: each head is an n x n matrix.
        Stored in edge_learned_weights as blobs keyed by 'head_{h}'.
        """
        cur = self.conn.execute(
            "SELECT key, blob FROM edge_learned_weights WHERE key LIKE 'head_%'"
        ).fetchall()
        expected = self.n * self.n * 4  # float32 bytes per n x n matrix
        if cur and len(cur) == self.num_heads and all(len(row["blob"]) == expected for row in cur):
            mats = []
            for row in sorted(cur, key=lambda r: int(r["key"].split("_")[1])):
                mats.append(_unpack_f32(row["blob"], self.n * self.n).reshape(self.n, self.n))
            return np.stack(mats, axis=0).astype(np.float32)
        if cur:
            # Persisted heads were saved against a different graph size (notes were
            # added/removed since). The row/col ordering is meaningless now, so the
            # only safe move is a re-init.
            log.warning(
                "Discarding %d persisted head matrices (size mismatch: graph now has %d nodes)",
                len(cur), self.n,
            )
        # Initialize with identity-like + small noise per head
        mats = []
        for h in range(self.num_heads):
            eye = np.eye(self.n, dtype=np.float32) * (0.5 + 0.1 * h)
            noise = np.random.randn(self.n, self.n).astype(np.float32) * 0.02
            mats.append(eye + noise)
        self._save_heads(np.stack(mats, axis=0))
        return np.stack(mats, axis=0)

    def _save_heads(self, heads: np.ndarray) -> None:
        for h in range(self.num_heads):
            blob = _pack_f32(heads[h])
            self.conn.execute(
                "INSERT INTO edge_learned_weights (key, blob) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET blob=excluded.blob",
                (f"head_{h}", blob),
            )
        self.conn.commit()

    def _load_or_init_gate(self) -> np.ndarray:
        cur = self.conn.execute(
            "SELECT key, blob FROM edge_learned_weights WHERE key='type_gate'"
        ).fetchone()
        if cur and len(cur["blob"]) == len(self.edge_types) * self.num_heads * 4:
            return _unpack_f32(cur["blob"], len(self.edge_types) * self.num_heads).reshape(
                len(self.edge_types), self.num_heads
            )
        gate = np.random.randn(len(self.edge_types), self.num_heads).astype(np.float32) * 0.1
        gate[0, 0] = 1.0  # link type gets strong head-0 bias by default
        gate[2, 1] = 0.8  # semantic gets head-1 bias
        gate[3, 2] = 0.8  # learned gets head-2 bias
        blob = _pack_f32(gate)
        self.conn.execute(
            "INSERT INTO edge_learned_weights (key, blob) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET blob=excluded.blob",
            ("type_gate", blob),
        )
        self.conn.commit()
        return gate

    def _load_recency(self) -> Dict[str, float]:
        """Map note_id -> recency bias factor (0..1)."""
        rows = self.conn.execute(
            "SELECT note_id, created_at, last_recall_at, recall_count FROM note_meta"
        ).fetchall()
        now = time.time()
        bias: Dict[str, float] = {}
        for r in rows:
            nid = r["note_id"]
            if nid not in self.notes:
                continue
            created = r["created_at"] or 0
            last_recall = r["last_recall_at"] or 0
            count = r["recall_count"] or 0
            # Recent creation gets positive bias; stale notes get negative
            age_hours = max(0, (now - created) / 3600.0)
            recency_score = 0.5 ** (age_hours / 168.0)  # 1-week half-life
            # Highly-recalled notes get priming (lower threshold = easier to fire)
            priming = min(count / 10.0, 1.0)
            bias[nid] = 0.3 * recency_score + 0.2 * priming
            # If recalled very recently, give extra priming
            if last_recall:
                hours_since_recall = max(0, (now - last_recall) / 3600.0)
                bias[nid] += 0.15 * (0.5 ** (hours_since_recall / 24.0))
        return bias

    # --------------------------------------------------------- helpers

    def _compute_adaptive_thresholds(self) -> np.ndarray:
        """Per-node thresholds: base + degree_penalty - recency_bonus."""
        thresh = np.full(self.n, 0.15, dtype=np.float32)
        for nid, i in self.idx.items():
            deg_pen = self.norm_degree.get(nid, 0) * self.degree_threshold_factor
            rec_bonus = self.recency_bias.get(nid, 0) * self.recency_threshold_factor
            thresh[i] = max(0.05, min(0.6, 0.15 + deg_pen - rec_bonus))
        return thresh

    def _compute_refractory_mask(self, last_fired_step: np.ndarray, step: int) -> np.ndarray:
        """1 = can fire, 0 = in refractory period."""
        if self.refractory_steps <= 0:
            return np.ones(self.n, dtype=np.float32)
        steps_since = step - last_fired_step
        # Linear ramp from 0 -> 1 over refractory_steps
        mask = np.clip(steps_since / self.refractory_steps, 0.0, 1.0)
        return mask.astype(np.float32)

    def _gate_heads(self, query_vec: Optional[np.ndarray]) -> np.ndarray:
        """Return per-head weights (num_heads,) based on query gating.
        If query_vec is already a head-preference vector (num_heads,), use it directly.
        If it's a higher-dimensional vector, project it onto heads.
        If no query vector, use uniform.
        """
        if query_vec is None or self.n == 0:
            return np.ones(self.num_heads, dtype=np.float32) / self.num_heads
        qv = np.asarray(query_vec)
        # If query_vec is already a head-preference vector
        if qv.ndim == 1 and qv.shape[0] == self.num_heads:
            return _softmax(qv * 2.0)
        # If query_vec is larger (e.g., embedding dimension), project onto heads
        scores = np.zeros(self.num_heads, dtype=np.float32)
        for h in range(self.num_heads):
            diag = np.diag(self.head_weights[h])
            limit = min(self.n, qv.size)
            scores[h] = float(np.dot(qv.ravel()[:limit], diag[:limit]))
        return _softmax(scores * 2.0)

    def _attention_spread(
        self,
        A: np.ndarray,
        head_weights: np.ndarray,
        head_probs: np.ndarray,
        decay: float,
    ) -> np.ndarray:
        """Multi-head attention spread."""
        # A: (n,) current activations
        # For each head, compute attention = softmax(head_matrix @ A)
        # Then weighted sum over heads
        spreads = []
        for h in range(self.num_heads):
            attn_logits = head_weights[h] @ A
            attn = _softmax(attn_logits)
            spread = self.norm_adj.T @ (A * attn) * decay
            spreads.append(spread)
        stacked = np.stack(spreads, axis=0)  # (num_heads, n)
        out = np.sum(stacked * head_probs[:, None], axis=0)
        return out.astype(np.float32)

    # --------------------------------------------------------- public

    def run(
        self,
        seeds: dict[str, float],
        *,
        steps: int = 6,
        query_vec: Optional[np.ndarray] = None,
        enable_hebbian: bool = True,
    ) -> ActivationResult:
        """Run spreading activation with all advanced features."""
        if self._empty or self.n == 0:
            return ActivationResult(final={}, trace=[], fired=set(), first_fired_step={}, hebbian_updates=[])

        A = np.zeros(self.n, dtype=np.float32)
        for node, val in seeds.items():
            if node in self.idx:
                A[self.idx[node]] = float(val)
        A = np.clip(A, 0.0, 1.0)

        thresholds = self._compute_adaptive_thresholds()
        head_probs = self._gate_heads(query_vec)

        last_fired_step = np.full(self.n, -1000, dtype=np.int32)
        fired_mask = np.zeros(self.n, dtype=bool)
        fired: Set[str] = set()
        first_fired_step: Dict[str, int] = {}
        trace: list[dict[Hashable, float]] = []
        hebbian_updates: list[Tuple[str, str, float]] = []

        for step in range(steps):
            # 1. Refractory gating
            refractory = self._compute_refractory_mask(last_fired_step, step)

            # 2. Multi-head attention spread
            spread = self._attention_spread(A, self.head_weights, head_probs, self.base_decay)
            spread *= refractory

            # 3. Gate spread by edge type (learned)
            type_gate_active = np.zeros(self.n, dtype=np.float32)
            for etype, adj in self.adj_by_type.items():
                ti = self.type_idx.get(etype, 0)
                gate_val = float(
                    np.dot(self.type_gate[ti], head_probs)
                )  # scalar per type
                if gate_val > 0:
                    type_spread = adj.T @ A * gate_val * self.base_decay
                    type_spread *= refractory
                    type_gate_active += type_spread
            # Blend attention and type-gated spread
            blended = 0.6 * spread + 0.4 * type_gate_active

            # 4. Fire detection
            total_input = A + blended
            fire_mask = (total_input >= thresholds) & (~fired_mask | (refractory > 0.5))
            # Only allow refiring if refractory is mostly recovered
            fire_mask = fire_mask & (refractory > 0.5)

            # 5. Update activation: leak + new spread (only if fired)
            new_A = self.base_leak * A + blended * fire_mask.astype(np.float32)
            A = np.clip(new_A, 0.0, 1.0)

            # 5b. Lateral inhibition: this step's top firers suppress the rest
            # (winners = top max(min_winners, ceil(top_fraction * len(firing))));
            # non-winners scale by (1 - strength). Config: cfg.recall.inhibition.
            if self.inhibition_enabled and np.any(fire_mask):
                firing_idx = np.flatnonzero(fire_mask)
                k = max(
                    self.inhibition_min_winners,
                    math.ceil(self.inhibition_top_fraction * firing_idx.size),
                )
                if firing_idx.size > k:
                    order = np.argsort(A[firing_idx])[::-1]
                    losers = firing_idx[order[k:]]
                    A[losers] *= 1.0 - self.inhibition_strength

            # 6. Hebbian plasticity: strengthen edges between co-firing nodes
            if enable_hebbian and np.any(fire_mask):
                fired_indices = np.flatnonzero(fire_mask)
                for i in fired_indices:
                    src_nid = self.nodes[i]
                    # Look at neighbors that also fired this step
                    for j in fired_indices:
                        if i == j:
                            continue
                        dst_nid = self.nodes[j]
                        # Check if any edge exists from src -> dst
                        weight_delta = self.hebbian_lr * A[i] * A[j]
                        hebbian_updates.append((src_nid, dst_nid, weight_delta))
                        # Also update head weights for the active head
                        best_h = int(np.argmax(head_probs))
                        self.head_weights[best_h, i, j] += weight_delta * 0.1
                        self.head_weights[best_h, i, j] = np.clip(
                            self.head_weights[best_h, i, j], -2.0, 2.0
                        )

            # 7. Update fired tracking
            for i in np.flatnonzero(fire_mask):
                nid = self.nodes[i]
                fired.add(nid)
                if nid not in first_fired_step:
                    first_fired_step[nid] = step
                last_fired_step[i] = step
                fired_mask[i] = True

            trace.append({self.nodes[i]: float(A[i]) for i in range(self.n) if A[i] > 1e-6})

        # 8. Apply weight decay to learned head matrices
        self.head_weights *= (1.0 - self.weight_decay)

        # 9. Persist learned heads
        self._save_heads(self.head_weights)

        final = dict(
            sorted(
                ((self.nodes[i], float(A[i])) for i in range(self.n) if A[i] > 1e-6),
                key=lambda kv: kv[1],
                reverse=True,
            )
        )
        trace_typed = [{str(k): float(v) for k, v in step.items()} for step in trace]
        return ActivationResult(
            final={str(k): v for k, v in final.items()},
            trace=trace_typed,
            fired={str(n) for n in fired},
            first_fired_step={str(k): v for k, v in first_fired_step.items()},
            hebbian_updates=hebbian_updates,
        )


# Backward-compatible wrapper — same signature as old engine.run_activation
def run_activation(
    graph,
    seeds: dict,
    *,
    steps: int,
    decay: float,
    threshold: float,
    leak: float,
) -> ActivationResult:
    """Drop-in replacement for the old numpy engine.
    Builds a lightweight GraphEngine on the fly (no learned persistence).
    """
    # Extract edges from networkx graph
    class _FakeEdge:
        def __init__(self, src, dst, weight, edge_type="link"):
            self.src = src
            self.dst = dst
            self.weight = weight
            self.edge_type = edge_type

    edges = []
    for src, dst, data in graph.edges(data=True):
        w = float(data.get("weight", 1.0))
        types = data.get("types", {})
        # Emit one edge per type so adjacency matrices work
        for etype, ew in types.items():
            edges.append(_FakeEdge(src, dst, ew, etype))
        if not types:
            edges.append(_FakeEdge(src, dst, w, "link"))

    # Fake notes from graph nodes
    class _FakeNote:
        def __init__(self, nid, data):
            self.id = nid
            self.rel_path = data.get("rel_path", str(nid))
            self.title = data.get("title")
            self.tags = data.get("tags", [])
            self.kind = data.get("kind", "note")

    notes = [_FakeNote(nid, graph.nodes[nid]) for nid in graph.nodes()]

    # Create an in-memory sqlite for the engine to use (no persistence needed)
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE edge_learned_weights (key TEXT PRIMARY KEY, blob BLOB);
        CREATE TABLE note_meta (note_id TEXT PRIMARY KEY, created_at REAL, last_recall_at REAL, recall_count INTEGER);
        """
    )
    # Populate recency from graph node data if available
    for n in notes:
        conn.execute(
            "INSERT OR IGNORE INTO note_meta (note_id, created_at, recall_count) VALUES (?, 0, 0)",
            (n.id,),
        )
    conn.commit()

    engine = GraphEngine(
        edges=edges,
        notes=notes,
        conn=conn,
        dim=384,
        num_heads=2,  # lightweight for backward compat
        refractory_steps=0,  # no refractory in compat mode
        base_decay=decay,
        base_leak=leak,
        hebbian_lr=0.0,  # no hebbian in compat mode
        weight_decay=0.0,
    )
    return engine.run(seeds, steps=steps, query_vec=None, enable_hebbian=False)
