"""Vault scanner + indexer.

Walks markdown files under the vault root, upserts notes + embeddings, and
rebuilds the non-learned synapses (link / tag / semantic). The ``learned``
edges produced by Hebbian feedback are never touched here.
"""

from __future__ import annotations

import hashlib
import logging
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Sequence

import numpy as np

from ..embeddings.base import EmbeddingProvider
from ..storage.repos import Edge, EdgeRepo, Note, NoteRepo, note_id_for
from .parser import parse_markdown

log = logging.getLogger(__name__)

REBUILDABLE_EDGE_TYPES = ("link", "tag", "semantic")
LEARNED_EDGE_TYPE = "learned"


@dataclass
class IndexStats:
    scanned: int = 0
    indexed: int = 0
    skipped: int = 0
    deleted: int = 0
    edges_link: int = 0
    edges_tag: int = 0
    edges_semantic: int = 0
    errors: List[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "scanned": self.scanned,
            "indexed": self.indexed,
            "skipped": self.skipped,
            "deleted": self.deleted,
            "edges_link": self.edges_link,
            "edges_tag": self.edges_tag,
            "edges_semantic": self.edges_semantic,
            "errors": list(self.errors),
        }


def _sha1(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


def _pack_vec(vec: np.ndarray) -> bytes:
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    return struct.pack(f"{arr.shape[0]}f", *arr.tolist())


def _unpack_vec(blob: bytes, dim: int) -> np.ndarray:
    arr = np.frombuffer(blob, dtype=np.float32)
    return arr.astype(np.float32, copy=True)


class Indexer:
    """Indexes notes + edges for the single global graph."""

    def __init__(
        self,
        notes: NoteRepo,
        edges: EdgeRepo,
        embeddings: EmbeddingProvider,
        vault_root: str | Path,
        *,
        semantic_threshold: float = 0.78,
        semantic_top_k: int = 6,
        tag_edge_weight: float = 0.3,
        link_edge_weight: float = 1.0,
    ) -> None:
        self.notes = notes
        self.edges = edges
        self.embeddings = embeddings
        self.vault_root = Path(vault_root).expanduser().resolve()
        self.semantic_threshold = semantic_threshold
        self.semantic_top_k = semantic_top_k
        self.tag_edge_weight = tag_edge_weight
        self.link_edge_weight = link_edge_weight

    # ------------------------------------------------------------------ utils
    def _conn(self):
        return self.notes.conn

    def _rel_path(self, abs_path: Path) -> str:
        return str(abs_path.resolve().relative_to(self.vault_root)).replace("\\", "/")

    # ----------------------------------------------------------- embed storage
    def _store_embedding(self, note_id: str, vec: np.ndarray) -> None:
        blob = _pack_vec(vec)
        conn = self._conn()
        conn.execute("DELETE FROM note_vec WHERE note_id = ?", (note_id,))
        conn.execute(
            "INSERT INTO note_vec (note_id, embedding) VALUES (?, ?)", (note_id, blob)
        )
        conn.commit()

    def _delete_embedding(self, note_id: str) -> None:
        conn = self._conn()
        conn.execute("DELETE FROM note_vec WHERE note_id = ?", (note_id,))
        conn.commit()

    def _load_embeddings(self, note_ids: Sequence[str]) -> dict[str, np.ndarray]:
        if not note_ids:
            return {}
        conn = self._conn()
        out: dict[str, np.ndarray] = {}
        dim = self.embeddings.dimension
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

    # ----------------------------------------------------------- single file
    def index_file(self, abs_path: str | Path) -> Optional[Note]:
        """Index one markdown file under the vault root. Returns the note or None."""
        p = Path(abs_path).resolve()
        if not p.exists() or not p.is_file():
            log.warning("index_file: path does not exist: %s", p)
            return None
        try:
            rel = self._rel_path(p)
        except ValueError:
            log.warning("index_file: %s not under vault root %s", p, self.vault_root)
            return None

        text = p.read_text(encoding="utf-8")
        parsed = parse_markdown(text, fallback_title=p.stem)
        content_hash = _sha1(text)
        note_id = note_id_for(rel)

        existing = self.notes.get(note_id)
        kind = parsed.frontmatter.get("kind") or (existing.kind if existing else "note")
        source_ref = parsed.frontmatter.get("source") or (
            existing.source_ref if existing else None
        )

        if existing and existing.content_hash == content_hash:
            return existing

        note = Note(
            id=note_id,
            rel_path=rel,
            title=parsed.title,
            tags=parsed.tags,
            content=parsed.body,
            content_hash=content_hash,
            kind=str(kind),
            source_ref=str(source_ref) if source_ref else None,
            mtime=p.stat().st_mtime,
            indexed_at=time.time(),
        )
        self.notes.upsert(note)

        # Track note creation time for recency-weighted recall
        conn = self._conn()
        conn.execute(
            "INSERT OR IGNORE INTO note_meta (note_id, created_at, recall_count) VALUES (?, ?, 0)",
            (note_id, time.time()),
        )
        conn.commit()

        embed_text = (parsed.title + "\n\n" + parsed.body).strip() or parsed.title or rel
        vec = self.embeddings.embed([embed_text])[0]
        self._store_embedding(note_id, vec)
        return note

    def delete_file(self, abs_path: str | Path) -> bool:
        p = Path(abs_path)
        try:
            rel = self._rel_path(p)
        except ValueError:
            return False
        note_id = note_id_for(rel)
        if self.notes.get(note_id) is None:
            return False
        conn = self._conn()
        # Remove ALL edges for this note, learned included — keeping learned
        # edges here would orphan them, leaving them pointing at a note that
        # no longer exists (they survive content edits, not deletion).
        conn.execute(
            "DELETE FROM edges WHERE src = ? OR dst = ?",
            (note_id, note_id),
        )
        conn.commit()
        self._delete_embedding(note_id)
        self.notes.delete(note_id)
        return True

    # ----------------------------------------------------------- whole vault
    def scan_vault(self) -> IndexStats:
        stats = IndexStats()
        if not self.vault_root.exists():
            self.vault_root.mkdir(parents=True, exist_ok=True)
            return stats

        seen_rel: set[str] = set()
        for md_path in sorted(self.vault_root.rglob("*.md")):
            if not md_path.is_file():
                continue
            stats.scanned += 1
            try:
                rel = self._rel_path(md_path)
            except ValueError:
                continue
            seen_rel.add(rel)
            note_id = note_id_for(rel)
            existing = self.notes.get(note_id)
            try:
                text = md_path.read_text(encoding="utf-8")
            except Exception as exc:  # noqa: BLE001
                stats.errors.append(f"read {rel}: {exc}")
                continue
            if existing and existing.content_hash == _sha1(text):
                stats.skipped += 1
                continue
            try:
                self.index_file(md_path)
                stats.indexed += 1
            except Exception as exc:  # noqa: BLE001
                stats.errors.append(f"index {rel}: {exc}")

        for n in self.notes.list():
            if n.rel_path not in seen_rel:
                conn = self._conn()
                # learned edges included — a vanished note must not leave orphans
                conn.execute(
                    "DELETE FROM edges WHERE src = ? OR dst = ?",
                    (n.id, n.id),
                )
                conn.commit()
                self._delete_embedding(n.id)
                self.notes.delete(n.id)
                stats.deleted += 1

        counts = self.rebuild_edges()
        stats.edges_link = counts["link"]
        stats.edges_tag = counts["tag"]
        stats.edges_semantic = counts["semantic"]
        return stats

    # ----------------------------------------------------------- edge rebuild
    def _wipe_rebuildable_edges(self) -> None:
        conn = self._conn()
        placeholders = ",".join("?" * len(REBUILDABLE_EDGE_TYPES))
        conn.execute(
            f"DELETE FROM edges WHERE edge_type IN ({placeholders})",
            REBUILDABLE_EDGE_TYPES,
        )
        conn.commit()

    def rebuild_edges(self) -> dict[str, int]:
        """Rebuild link/tag/semantic synapses for the whole graph."""
        self._wipe_rebuildable_edges()
        notes = self.notes.list()
        if not notes:
            return {"link": 0, "tag": 0, "semantic": 0}

        new_edges: List[Edge] = []
        counts = {"link": 0, "tag": 0, "semantic": 0}

        # --- Link edges (explicit [[wikilinks]] / md links) -----------------
        by_rel: dict[str, str] = {}
        by_title: dict[str, str] = {}
        by_stem: dict[str, str] = {}
        for n in notes:
            rel = n.rel_path
            by_rel[rel.lower()] = n.id
            rel_noext = rel[:-3] if rel.endswith(".md") else rel
            by_rel[rel_noext.lower()] = n.id
            if n.title:
                by_title.setdefault(n.title.strip().lower(), n.id)
            by_stem.setdefault(Path(rel).stem.lower(), n.id)

        def _resolve(link: str, source_rel: str) -> Optional[str]:
            key = link.strip()
            if "#" in key:
                key = key.split("#", 1)[0]
            key = key.strip()
            if not key:
                return None
            kl = key.lower()
            if kl in by_rel:
                return by_rel[kl]
            if kl.endswith(".md") and kl[:-3] in by_rel:
                return by_rel[kl[:-3]]
            src_dir = Path(source_rel).parent
            cand = str((src_dir / key).as_posix()).lower()
            if cand in by_rel:
                return by_rel[cand]
            if cand.endswith(".md") and cand[:-3] in by_rel:
                return by_rel[cand[:-3]]
            if kl in by_title:
                return by_title[kl]
            if kl in by_stem:
                return by_stem[kl]
            return None

        for n in notes:
            parsed = parse_markdown(n.content or "", fallback_title=Path(n.rel_path).stem)
            seen_links: set[str] = set()
            for link in parsed.links:
                dst = _resolve(link, n.rel_path)
                if dst is None or dst == n.id or dst in seen_links:
                    continue
                seen_links.add(dst)
                new_edges.append(
                    Edge(src=n.id, dst=dst, edge_type="link", weight=self.link_edge_weight)
                )
                counts["link"] += 1

        # --- Tag edges (notes sharing a tag) --------------------------------
        tag_to_notes: dict[str, List[str]] = {}
        for n in notes:
            for t in n.tags or []:
                tag_to_notes.setdefault(t, []).append(n.id)
        tag_pairs: set[tuple[str, str]] = set()
        for ids in tag_to_notes.values():
            if len(ids) < 2:
                continue
            for i in range(len(ids)):
                for j in range(len(ids)):
                    if i != j:
                        tag_pairs.add((ids[i], ids[j]))
        for src, dst in tag_pairs:
            new_edges.append(Edge(src=src, dst=dst, edge_type="tag", weight=self.tag_edge_weight))
            counts["tag"] += 1

        # --- Semantic edges (embedding cosine top-k) ------------------------
        emb_map = self._load_embeddings([n.id for n in notes])
        ids = [n.id for n in notes if n.id in emb_map]
        if len(ids) >= 2:
            mat = np.stack([emb_map[i] for i in ids]).astype(np.float32)
            sim = mat @ mat.T  # provider L2-normalizes, so dot == cosine
            np.fill_diagonal(sim, -np.inf)
            k = min(self.semantic_top_k, sim.shape[1] - 1)
            for row_idx, nid in enumerate(ids):
                row = sim[row_idx]
                top_idx = np.argpartition(-row, kth=min(k, len(row) - 1))[:k]
                for j in top_idx:
                    s = float(row[j])
                    if s < self.semantic_threshold:
                        continue
                    dst_id = ids[j]
                    if dst_id == nid:
                        continue
                    new_edges.append(Edge(src=nid, dst=dst_id, edge_type="semantic", weight=s))
                    counts["semantic"] += 1

        self.edges.upsert_many(new_edges)
        return counts
