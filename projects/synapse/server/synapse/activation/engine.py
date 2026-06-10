"""Spreading-activation engine over a directed weighted graph.

Models neurons firing: seed neurons start activated, activation propagates
across weighted synapses each step (scaled by ``decay``), neurons whose total
incoming + resident activation crosses ``threshold`` fire, and existing
activation is retained per step (scaled by ``leak``). Pure numpy + networkx;
dense matrix, fine for graphs up to a few thousand nodes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Hashable

import networkx as nx
import numpy as np


@dataclass
class ActivationResult:
    final: dict[Hashable, float]
    trace: list[dict[Hashable, float]] = field(default_factory=list)
    fired: set[Hashable] = field(default_factory=set)
    # note_id -> the step index at which it first fired
    first_fired_step: dict[Hashable, int] = field(default_factory=dict)


def _row_normalize(W: np.ndarray) -> np.ndarray:
    row_sums = W.sum(axis=1, keepdims=True)
    safe = np.where(row_sums == 0, 1.0, row_sums)
    return W / safe


def run_activation(
    graph: nx.DiGraph,
    seeds: dict[Hashable, float],
    *,
    steps: int,
    decay: float,
    threshold: float,
    leak: float,
) -> ActivationResult:
    """Run spreading activation. Returns final activations, per-step trace, and
    the set of neurons that fired (with the step each first fired)."""
    nodes = list(graph.nodes())
    n = len(nodes)
    idx = {node: i for i, node in enumerate(nodes)}

    if n == 0:
        return ActivationResult(final={}, trace=[], fired=set(), first_fired_step={})

    W = np.zeros((n, n), dtype=float)
    for u, v, data in graph.edges(data=True):
        W[idx[u], idx[v]] = float(data.get("weight", 1.0))
    W = _row_normalize(W)

    A = np.zeros(n, dtype=float)
    for node, value in seeds.items():
        if node in idx:
            A[idx[node]] = float(value)
    A = np.clip(A, 0.0, 1.0)

    trace: list[dict[Hashable, float]] = []
    fired: set[Hashable] = set()
    first_fired_step: dict[Hashable, int] = {}

    Wt = W.T
    for step in range(steps):
        spread = Wt @ A * decay
        fired_mask = (A + spread) >= threshold
        A = leak * A + spread * fired_mask.astype(float)
        A = np.clip(A, 0.0, 1.0)

        trace.append({nodes[i]: float(A[i]) for i in range(n) if A[i] > 0})
        for i in np.flatnonzero(fired_mask):
            node = nodes[i]
            fired.add(node)
            if node not in first_fired_step:
                first_fired_step[node] = step

    final = dict(
        sorted(
            ((nodes[i], float(A[i])) for i in range(n) if A[i] > 0),
            key=lambda kv: kv[1],
            reverse=True,
        )
    )
    return ActivationResult(
        final=final, trace=trace, fired=fired, first_fired_step=first_fired_step
    )
