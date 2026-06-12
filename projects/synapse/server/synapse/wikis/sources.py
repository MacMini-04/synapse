"""Source-mode sync: reconcile raw files from a synced source into references.

A wiki whose sync_config has ``mode: "source"`` treats the pulled tree as raw
*source material*, not a markdown vault: every file becomes a stored original
in ``ctx.refs_dir`` plus a ``refs/{ref_id}.md`` reference note, and the
librarian queue gets an ``extract`` task so an agent can write the file note.
The per-wiki ``source_files`` table is the reconcile ledger.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from fnmatch import fnmatch
from pathlib import Path
from typing import List, Optional

import yaml

from ..graph.graph import invalidate as invalidate_graph
from ..ingest.extract import IMAGE_EXTS, TEXT_EXTS, has_extractor
from ..ingest.pipeline import _safe_name
from ..storage.repos import SourceFile
from .librarian import LibrarianQueue

log = logging.getLogger(__name__)

# Dirs/files always skipped regardless of user config.
DEFAULT_EXCLUDES = {
    ".git", ".svn", ".hg", "node_modules", "__pycache__", ".pytest_cache",
    ".venv", "venv", "dist", "build", ".idea", ".vscode", ".DS_Store",
}

_HIDDEN_RE = re.compile(r"(^|/)\.[^/]+")


def ref_id_for(wiki_id: str, rel_path: str) -> str:
    """Deterministic 12-char ref id for a (wiki, path) pair."""
    return hashlib.sha1(f"ref:{wiki_id}:{rel_path}".encode("utf-8")).hexdigest()[:12]


def file_note_path(rel_path: str) -> str:
    """Vault-relative path for the file note derived from a source file.

    Slugifies every path part: ``src/Main.PY`` → ``files/src/main-py.md``.
    """
    parts = Path(rel_path).parts
    slugged = [re.sub(r"[^a-z0-9]+", "-", p.lower()).strip("-") or "file" for p in parts]
    return "files/" + "/".join(slugged) + ".md"


def parse_gitignore(text: str) -> List[str]:
    """Return the non-negated glob patterns from a ``.gitignore`` string.

    Empty lines, comments, and ``!``-negation lines are dropped. Trailing
    slashes are stripped so the pattern works as both a dir and a prefix match.
    """
    patterns: List[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("!"):
            continue
        patterns.append(line.strip("/"))
    return patterns


def is_excluded(
    rel_path: str,
    *,
    exclude: Optional[List[str]] = None,
    gitignore: Optional[List[str]] = None,
    include: Optional[List[str]] = None,
) -> bool:
    """Whether a source-relative path should be skipped during reconcile.

    Exclusion order:
    1. Hidden files/dirs (``.git``, ``.github/...``, ``src/.hidden.py``).
    2. Default blocked directories (``node_modules``, ``__pycache__``, ...).
    3. Explicit ``exclude`` globs / ``gitignore`` patterns.
    4. If ``include`` is non-empty, the path must match at least one pattern.
    """
    # 1. hidden / 2. default excludes
    if _HIDDEN_RE.search(rel_path):
        return True
    parts = Path(rel_path).parts
    if any(p in DEFAULT_EXCLUDES for p in parts):
        return True

    # 3. explicit globs
    for pat in (exclude or []) + (gitignore or []):
        # Full-path match or any part match
        if fnmatch(rel_path, pat) or any(fnmatch(p, pat) for p in parts):
            return True

    # 4. include filter
    if include:
        return not any(fnmatch(rel_path, pat) for pat in include)

    return False


# --------------------------------------------------------------- constants
MAX_FILE_BYTES = 25 * 1024 * 1024  # per-file cap; larger files become state='skipped'
BATCH_CAP = 500  # max NEW files ingested per reconcile pass; remainder deferred


# ----------------------------------------------------------- scan targets
def staging_dir(cfg, wiki_id: str) -> Path:
    """Pull target / scan dir for git and s3 source-mode wikis."""
    return Path(cfg.wikis.root).expanduser().resolve() / wiki_id / "source"


def scan_dir_for(registry, ctx) -> Path:
    """The directory reconcile_source scans: the configured folder for local
    sources (no copy is ever made), the staging dir for git/s3."""
    rec = registry.meta.get_wiki(ctx.id) or ctx.record
    if rec.sync_type == "local":
        return Path((rec.sync_config or {}).get("path", "")).expanduser().resolve()
    return staging_dir(registry.cfg, ctx.id)


# ------------------------------------------------------------- internals
def _media_hint(name: str) -> str:
    """Extension-based hint for the extract agent — one of
    text | pdf | image | office | unknown (the RESULT_CONTRACTS vocabulary).
    Deterministic; an extensionless-but-textual file is hinted 'unknown' yet
    still extractable — has_extractor decides extractability, this is
    advisory only."""
    ext = Path(name).suffix.lower()
    if ext in TEXT_EXTS:
        return "text"
    if ext == ".pdf":
        return "pdf"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in (".docx", ".pptx", ".xlsx"):
        return "office"
    return "unknown"


def _source_label(rec) -> str:
    """Human-readable origin recorded in reference-note frontmatter."""
    sc = rec.sync_config or {}
    if rec.sync_type == "git":
        return sc.get("url", "")
    if rec.sync_type == "s3":
        bucket = (sc.get("bucket") or "").replace("s3://", "").strip("/")
        prefix = (sc.get("prefix") or "").strip("/")
        return f"s3://{bucket}/{prefix}".rstrip("/")
    return sc.get("path", "")


def _write_source_reference_note(
    vault_root: Path, ref_id: str, filename: str, stored_name: str,
    source_path: str, source: str,
) -> str:
    """refs/{ref_id}.md in the ingest/pipeline._write_reference_node format,
    plus source_path + source extra frontmatter. Returns the vault rel path."""
    rel = f"refs/{ref_id}.md"
    abs_path = vault_root / rel
    abs_path.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "title": f"Source: {filename}",
        "tags": ["reference"],
        "kind": "reference",
        "original": filename,
        "stored": stored_name,
        "source_path": source_path,
        "source": source,
    }
    body = (
        f"# Source: {filename}\n\n"
        f"Original file from `{source_path}`. [Download original](/files/{stored_name})\n\n"
        f"Notes derived from this source link back here.\n"
    )
    abs_path.write_text(
        "---\n" + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True) + "---\n\n" + body,
        encoding="utf-8",
    )
    return rel


def _enqueue_extract(queue, wiki_id: str, ref_id: str, source_path: str,
                     stored_name: str, data: bytes) -> None:
    """Queue an extract task. Never raises — sync must keep going."""
    hint = _media_hint(source_path)
    excerpt = ""
    if hint == "text":
        excerpt = data.decode("utf-8", errors="replace")[:4000]
    try:
        queue.enqueue(wiki_id, "extract", {
            "ref_id": ref_id,
            "source_path": source_path,
            "download_url": f"/files/{stored_name}",
            "media_hint": hint,
            "text_excerpt": excerpt,
            "note_path": file_note_path(source_path),
            "attempts": 0,
        })
    except Exception:  # noqa: BLE001
        log.exception("extract enqueue failed for %s", source_path)


# -------------------------------------------------------------- reconcile
def reconcile_source(registry, ctx) -> dict:
    """Diff the scan dir against the source_files ledger and apply changes.

    Caller must already hold ctx.sync_lock. Returns
    {"new": int, "changed": int, "removed": int, "skipped": int}; "skipped"
    counts files newly marked state='skipped' (size cap / no extractor).
    Filter-excluded paths are never tracked at all. At most BATCH_CAP brand
    new files are ingested per pass; the remainder is deferred to the next
    sync tick and announced with a sync_finished event.
    """
    rec = registry.meta.get_wiki(ctx.id) or ctx.record
    sc = rec.sync_config or {}
    stats = {"new": 0, "changed": 0, "removed": 0, "skipped": 0}
    scan_dir = scan_dir_for(registry, ctx)
    if not scan_dir.is_dir():
        return stats

    gitignore: List[str] = []
    if rec.sync_type == "git":
        gi = scan_dir / ".gitignore"
        if gi.is_file():
            gitignore = parse_gitignore(gi.read_text(encoding="utf-8", errors="replace"))
    include = list(sc.get("include") or [])
    exclude = list(sc.get("exclude") or [])

    candidates: dict = {}
    for p in sorted(scan_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(scan_dir).as_posix()
        if is_excluded(rel, include=include, exclude=exclude, gitignore=gitignore):
            continue
        candidates[rel] = p

    queue = LibrarianQueue(registry.meta.conn, registry.cfg.librarian.claim_timeout_seconds)
    known = {sf.path: sf for sf in ctx.repos.sources.list()}
    now = time.time()
    source = _source_label(rec)
    new_budget = BATCH_CAP
    deferred = 0
    indexed_any = False

    for rel, abs_path in candidates.items():
        row = known.get(rel)
        size = abs_path.stat().st_size

        if size > MAX_FILE_BYTES:
            if row is None or row.state != "skipped":
                ctx.repos.sources.upsert(SourceFile(
                    path=rel,
                    content_hash=row.content_hash if row else "",
                    size=size,
                    ref_id=row.ref_id if row else ref_id_for(ctx.id, rel),
                    state="skipped",
                    extracted_hash=row.extracted_hash if row else None,
                    last_seen=now,
                ))
                stats["skipped"] += 1
                registry.events.emit(
                    ctx.id, "file_ingested", f"skipped {rel} (over size cap)",
                    subject=rel, meta={"state": "skipped", "reason": "too_large", "size": size},
                )
            else:
                ctx.repos.sources.touch(rel, now)
            continue

        data = abs_path.read_bytes()
        content_hash = hashlib.sha256(data).hexdigest()
        ref_id = row.ref_id if row else ref_id_for(ctx.id, rel)
        stored_name = f"{ref_id}__{_safe_name(Path(rel).name)}"

        if row is None or row.state == "deleted_upstream":
            # brand new (or reappeared after deletion upstream)
            if row is None and new_budget <= 0:
                deferred += 1
                continue
            extractable = has_extractor(abs_path)
            (ctx.refs_dir / stored_name).write_bytes(data)
            ref_rel = _write_source_reference_note(
                ctx.vault_root, ref_id, Path(rel).name, stored_name, rel, source,
            )
            ctx.indexer.index_file(ctx.vault_root / ref_rel)
            indexed_any = True
            state = "active" if extractable else "skipped"
            ctx.repos.sources.upsert(SourceFile(
                path=rel, content_hash=content_hash, size=size, ref_id=ref_id,
                state=state,
                extracted_hash=row.extracted_hash if row else None,
                last_seen=now,
            ))
            if extractable and (row is None or row.extracted_hash != content_hash):
                _enqueue_extract(queue, ctx.id, ref_id, rel, stored_name, data)
            if row is None:
                new_budget -= 1
            if extractable:
                stats["new"] += 1
            else:
                stats["skipped"] += 1
            registry.events.emit(
                ctx.id, "file_ingested", f"ingested {rel}", subject=rel,
                meta={"ref_id": ref_id, "state": state},
            )
        elif row.content_hash != content_hash:
            # changed upstream: refresh bytes; file note is now stale
            (ctx.refs_dir / stored_name).write_bytes(data)
            extractable = has_extractor(abs_path)
            ctx.repos.sources.upsert(SourceFile(
                path=rel, content_hash=content_hash, size=size, ref_id=ref_id,
                state="active" if extractable else "skipped",
                extracted_hash=row.extracted_hash, last_seen=now,
            ))
            if extractable:
                _enqueue_extract(queue, ctx.id, ref_id, rel, stored_name, data)
            stats["changed"] += 1
            registry.events.emit(
                ctx.id, "file_updated", f"updated {rel}", subject=rel,
                meta={"ref_id": ref_id},
            )
        else:
            ctx.repos.sources.touch(rel, now)

    # gone upstream: flag, never destroy
    for rel, row in known.items():
        if rel in candidates or row.state == "deleted_upstream":
            continue
        ctx.repos.sources.set_state(rel, "deleted_upstream")
        stats["removed"] += 1
        registry.events.emit(
            ctx.id, "file_removed", f"{rel} removed upstream (reference kept)",
            subject=rel, meta={"ref_id": row.ref_id},
        )

    if deferred:
        registry.events.emit(
            ctx.id, "sync_finished",
            f"batch cap hit: {BATCH_CAP} new files processed, {deferred} deferred to next sync",
            meta={"deferred": deferred, "batch_cap": BATCH_CAP},
        )
    if indexed_any:
        try:
            ctx.indexer.rebuild_edges()
            invalidate_graph()
        except Exception:  # noqa: BLE001
            log.exception("post-reconcile edge rebuild failed for wiki %r", ctx.id)
    from . import indexnotes

    indexnotes.regenerate_index(registry, ctx)
    return stats
