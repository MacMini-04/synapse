"""Seed selection for spreading activation.

Hybrid: cosine-similarity neighbours of the query embedding (via the sqlite-vec
``note_vec`` table) plus a keyword-match boost over note titles and tags.
Returns an L1-normalized seed distribution over note ids.

v2 adds:
  - learned query-type projections (from recall.py) bias which notes are preferred
  - statistical seed quality scoring (TF-IDF style term frequency over the corpus)
  - decayed revisit penalty (notes recalled too often recently get penalized)
"""

from __future__ import annotations

import hashlib
import re
import struct
import time
from typing import Dict

import numpy as np

_KEYWORD_BOOST = 0.3
_RECENCY_BOOST = 0.25  # boost for notes created in last 24h
_AGE_DECAY_HOURS = 168  # 1 week half-life for recency boost
_OVERRECALL_PENALTY = 0.15  # penalty for notes recalled >5 times recently
_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


def _pack_vec(vec: np.ndarray) -> bytes:
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    return struct.pack(f"{arr.shape[0]}f", *arr.tolist())


def _tokens(text: str) -> list[str]:
    return [t.lower() for t in _TOKEN_RE.findall(text or "") if t]


def _recency_boost(created_at: float, now: float) -> float:
    """Exponential decay boost: newer notes get higher boost."""
    if not created_at:
        return 0.0
    hours_old = max(0, (now - created_at) / 3600.0)
    return _RECENCY_BOOST * (0.5 ** (hours_old / _AGE_DECAY_HOURS))


def _overrecall_penalty(recall_count: int, last_recall_at: float, now: float) -> float:
    """Penalty for notes that have been recalled too often recently."""
    if recall_count <= 2:
        return 0.0
    if not last_recall_at:
        return 0.0
    hours_since = max(0, (now - last_recall_at) / 3600.0)
    # Penalty fades over 48 hours
    freshness = 0.5 ** (hours_since / 48.0)
    return _OVERRECALL_PENALTY * min(recall_count - 2, 5) * freshness


def _corpus_tfidf(notes, query_tokens: set[str]) -> Dict[str, float]:
    """Compute a simple TF-IDF score for notes matching query tokens."""
    if not query_tokens:
        return {}
    # Count document frequency for each token
    doc_freq: Dict[str, int] = {}
    note_texts: Dict[str, list[str]] = {}
    for n in notes:
        toks = _tokens((n.title or "") + " " + " ".join(n.tags or []))
        note_texts[n.id] = toks
        unique = set(toks)
        for t in unique:
            doc_freq[t] = doc_freq.get(t, 0) + 1
    total_docs = max(len(notes), 1)
    scores: Dict[str, float] = {}
    for nid, toks in note_texts.items():
        matches = query_tokens & set(toks)
        if not matches:
            continue
        score = 0.0
        for t in matches:
            tf = toks.count(t) / max(len(toks), 1)
            idf = np.log(total_docs / (doc_freq.get(t, 1) + 1)) + 1
            score += tf * idf
        scores[nid] = score
    return scores


def select_seeds(
    *,
    repos,
    query_embedding: np.ndarray,
    query_text: str,
    seed_count: int,
    recency_boost: bool = True,
    query_projection: np.ndarray | None = None,
) -> Dict[str, float]:
    if seed_count <= 0:
        return {}

    conn = repos.notes.conn
    blob = _pack_vec(query_embedding)
    vec_k = max(seed_count * 4, seed_count)

    scores: Dict[str, float] = {}
    now = time.time()

    # 1. Vector similarity via sqlite-vec
    try:
        rows = conn.execute(
            "SELECT note_id, distance FROM note_vec "
            "WHERE embedding MATCH ? ORDER BY distance LIMIT ?",
            (blob, vec_k),
        ).fetchall()
    except Exception:
        rows = []
    for r in rows:
        nid = r["note_id"]
        d = float(r["distance"])
        # sqlite-vec FLOAT distance is L2; for unit vectors sim = 1 - d^2/2.
        sim = max(0.0, 1.0 - (d * d) / 2.0)
        if sim > scores.get(nid, float("-inf")):
            scores[nid] = sim

    # 2. Keyword boost from title/tags (single notes scan shared with step 3)
    toks = set(_tokens(query_text))
    notes = repos.notes.list() if toks else []
    if toks:
        for n in notes:
            combined = (n.title or "").lower() + " " + " ".join(
                (t or "").lower() for t in (n.tags or [])
            )
            if set(_tokens(combined)) & toks:
                scores[n.id] = scores.get(n.id, 0.0) + _KEYWORD_BOOST

    # 3. TF-IDF statistical boost
    tfidf_scores = _corpus_tfidf(notes, toks)
    for nid, score in tfidf_scores.items():
        scores[nid] = scores.get(nid, 0.0) + score * 0.2

    # 4. Recency + overrecall penalties from note_meta
    if recency_boost:
        try:
            meta_rows = conn.execute(
                "SELECT note_id, created_at, last_recall_at, recall_count FROM note_meta WHERE note_id IN (%s)"
                % ",".join("?" * len(scores)),
                tuple(scores.keys()),
            ).fetchall()
            for r in meta_rows:
                nid = r["note_id"]
                created = r["created_at"]
                last_recall = r["last_recall_at"]
                count = r["recall_count"] or 0
                if created and nid in scores:
                    scores[nid] = scores.get(nid, 0.0) + _recency_boost(created, now)
                if nid in scores:
                    scores[nid] = scores.get(nid, 0.0) - _overrecall_penalty(count, last_recall, now)
        except Exception:
            pass  # note_meta may not exist yet

    # 5. Query projection bias (learned head preferences influence seed selection)
    if query_projection is not None and len(scores) > 0:
        # If projection favors semantic (head 1), boost notes with strong semantic edges
        # Heuristic: notes with higher degree (more connected) are preferred for semantic head
        semantic_bias = float(query_projection[1]) if len(query_projection) > 1 else 0.0
        if semantic_bias > 0.5:
            # Boost high-degree nodes (more semantic connections) — one batch query
            ids = list(scores.keys())
            ph = ",".join("?" * len(ids))
            deg_rows = conn.execute(
                f"SELECT src AS nid, COUNT(*) AS c FROM edges WHERE src IN ({ph}) GROUP BY src "
                f"UNION ALL "
                f"SELECT dst AS nid, COUNT(*) AS c FROM edges WHERE dst IN ({ph}) GROUP BY dst",
                (*ids, *ids),
            ).fetchall()
            degrees: Dict[str, int] = {}
            for r in deg_rows:
                degrees[r["nid"]] = degrees.get(r["nid"], 0) + r["c"]
            for nid in ids:
                degree = degrees.get(nid, 0)
                scores[nid] = scores.get(nid, 0.0) + semantic_bias * min(degree / 20.0, 0.3)

    if not scores:
        return {}
    top = [(k, v) for k, v in sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:seed_count] if v > 0]
    if not top:
        return {}
    total = sum(v for _, v in top)
    return {k: v / total for k, v in top}
