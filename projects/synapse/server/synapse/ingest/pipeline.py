"""End-to-end ingestion: original file -> reference node -> Claude plan -> notes.

Steps:
  1. Persist the original upload verbatim under refs_dir (the reference material).
  2. Create a markdown *reference node* in the vault that the new notes link back
     to (so the neural network always traces knowledge to its source file).
  3. Extract the file's content for the LLM.
  4. Ask Claude for an ingestion plan (create/append notes + links).
  5. Apply the plan, then rebuild the synaptic graph.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

import yaml

from ..graph.graph import invalidate as invalidate_graph
from .apply import apply_plan
from .extract import extract
from .ingestor import Ingestor

log = logging.getLogger(__name__)

_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_name(name: str) -> str:
    base = _SAFE_RE.sub("-", name.strip()).strip("-._")
    return base or "upload"


@dataclass
class IngestSummary:
    reference_id: str
    reference_path: str  # vault rel path of the reference node
    original_filename: str
    created: List[str] = field(default_factory=list)
    appended: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    summary: str = ""

    def as_dict(self) -> dict:
        return {
            "reference_id": self.reference_id,
            "reference_path": self.reference_path,
            "original_filename": self.original_filename,
            "created": self.created,
            "appended": self.appended,
            "errors": self.errors,
            "summary": self.summary,
        }


def _write_reference_node(vault_root: Path, ref_id: str, filename: str, stored_name: str) -> str:
    """Create refs/<id>.md describing the original file. Returns its rel path."""
    rel = f"refs/{ref_id}.md"
    abs_path = (vault_root / rel)
    abs_path.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "title": f"Source: {filename}",
        "tags": ["reference"],
        "kind": "reference",
        "original": filename,
        "stored": stored_name,
    }
    body = (
        f"# Source: {filename}\n\n"
        f"Original uploaded file. [Download original](/files/{stored_name})\n\n"
        f"Notes derived from this source link back here.\n"
    )
    abs_path.write_text(
        "---\n" + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True) + "---\n\n" + body,
        encoding="utf-8",
    )
    return rel


@dataclass
class StoredReference:
    """The non-LLM half of an ingest: original persisted + reference node indexed."""

    ref_id: str
    stored_name: str
    stored_path: Path
    reference_path: str       # vault rel path of refs/{ref_id}.md
    reference_wikilink: str   # "refs/{ref_id}"


def store_reference(
    *,
    data: bytes,
    filename: str,
    indexer,
    vault_root: str | Path,
    refs_dir: str | Path,
) -> StoredReference:
    """Persist the original upload + write/index the reference node.

    Shared by the synchronous LLM pipeline (ingest_upload) and the no-LLM
    upload fallback, which enqueues an ``extract`` task instead of planning."""
    vault_root = Path(vault_root).expanduser().resolve()
    refs_dir = Path(refs_dir).expanduser().resolve()
    refs_dir.mkdir(parents=True, exist_ok=True)

    ref_id = uuid.uuid4().hex[:12]
    stored_name = f"{ref_id}__{_safe_name(filename)}"
    stored_path = refs_dir / stored_name
    stored_path.write_bytes(data)

    # reference node (a neuron standing in for the source file)
    ref_rel = _write_reference_node(vault_root, ref_id, filename, stored_name)
    indexer.index_file(vault_root / ref_rel)
    return StoredReference(
        ref_id=ref_id,
        stored_name=stored_name,
        stored_path=stored_path,
        reference_path=ref_rel,
        reference_wikilink=ref_rel[:-3],  # drop .md -> "refs/<id>"
    )


def ingest_upload(
    *,
    data: bytes,
    filename: str,
    indexer,
    ingestor: Ingestor,
    repos,
    vault_root: str | Path,
    refs_dir: str | Path,
) -> IngestSummary:
    vault_root = Path(vault_root).expanduser().resolve()
    stored = store_reference(
        data=data, filename=filename, indexer=indexer,
        vault_root=vault_root, refs_dir=refs_dir,
    )

    # 3. extract content for the LLM
    extracted = extract(stored.stored_path, filename=filename)

    # 4. plan via Claude
    plan = ingestor.plan(extracted, repos.notes.list(), stored.reference_wikilink)

    # 5. apply + rebuild graph
    applied = apply_plan(plan, indexer, vault_root, stored.reference_wikilink)
    invalidate_graph()

    return IngestSummary(
        reference_id=stored.ref_id,
        reference_path=stored.reference_path,
        original_filename=filename,
        created=applied.created,
        appended=applied.appended,
        errors=applied.errors,
        summary=plan.summary,
    )
