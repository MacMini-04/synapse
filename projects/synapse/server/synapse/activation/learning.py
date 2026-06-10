"""Hebbian learning: "neurons that fire together, wire together."

Given a recall's outcome, strengthen (success) or weaken (failure) the
``learned`` synapses between the neurons that co-fired for that query. Weights
are clamped to ``cfg.learning.{min,max}_edge_weight``.
"""

from __future__ import annotations

from typing import Literal

Outcome = Literal["success", "partial", "failure"]

_TOP_N = 10


def _existing_learned_weight(conn, src: str, dst: str) -> float | None:
    row = conn.execute(
        "SELECT weight FROM edges WHERE src = ? AND dst = ? AND edge_type = 'learned'",
        (src, dst),
    ).fetchone()
    if not row:
        return None
    try:
        return float(row[0])
    except Exception:
        return None


def apply_outcome(repos, query_id: str, outcome: Outcome, cfg) -> dict:
    if outcome not in ("success", "partial", "failure"):
        raise ValueError(f"unknown outcome: {outcome!r}")

    lr = float(cfg.learning.hebbian_lr)
    penalty = float(cfg.learning.failure_penalty)
    w_min = float(cfg.learning.min_edge_weight)
    w_max = float(cfg.learning.max_edge_weight)

    rows = [(nid, a) for (nid, a, _step) in repos.queries.firing(query_id) if a > 0][:_TOP_N]
    if len(rows) < 2:
        repos.queries.set_outcome(query_id, outcome)
        return {"edges_updated": 0, "edges_created": 0}

    conn = repos.notes.conn
    created = updated = 0
    for i in range(len(rows)):
        nid_i, a_i = rows[i]
        for j in range(len(rows)):
            if i == j:
                continue
            nid_j, a_j = rows[j]
            product = float(a_i) * float(a_j)
            if outcome == "success":
                delta = lr * product
            elif outcome == "partial":
                delta = (lr * product) / 2.0
            else:
                delta = -penalty * product

            existing = _existing_learned_weight(conn, nid_i, nid_j)
            if existing is None:
                new_w = 1.0 + delta
                created += 1
            else:
                new_w = existing + delta
                updated += 1
            new_w = max(w_min, min(w_max, new_w))
            conn.execute(
                """
                INSERT INTO edges (src, dst, edge_type, weight) VALUES (?, ?, 'learned', ?)
                ON CONFLICT(src, dst, edge_type) DO UPDATE SET weight = excluded.weight
                """,
                (nid_i, nid_j, new_w),
            )
    conn.commit()
    repos.queries.set_outcome(query_id, outcome)
    return {"edges_updated": updated, "edges_created": created}
