"""Index notes (``kind: index``): server-owned listing + agent enrichment.

Every wiki gets ``index.md`` with two marker-delimited regions. The listing
region is regenerated deterministically by the server (idempotent — identical
inputs produce byte-identical files and the write is skipped). The enrichment
region belongs to the librarian agents and is merged by entry key, so neither
side ever clobbers the other (spec §5.3).
"""

from __future__ import annotations

import logging
import re
import time

import yaml

from ..graph.graph import invalidate as invalidate_graph
from ..storage.repos import note_id_for

log = logging.getLogger(__name__)

LISTING_START = "<!-- synapse:listing:start -->"
LISTING_END = "<!-- synapse:listing:end -->"
ENRICH_START = "<!-- synapse:enrichment:start -->"
ENRICH_END = "<!-- synapse:enrichment:end -->"
INDEX_PATH = "index.md"
MASTER_ROLLUP_THRESHOLD = 200

_FLAG_LABELS = {
    "deleted_upstream": "deleted upstream",
    "failed": "extraction failed",
    "skipped": "skipped (binary)",
}


def _replace_region(text: str, start: str, end: str, body: str) -> str:
    """Replace the start..end region (or append it when markers are absent)."""
    block = f"{start}\n{body}\n{end}"
    if start in text and end in text:
        pattern = re.compile(re.escape(start) + r".*?" + re.escape(end), re.DOTALL)
        return pattern.sub(lambda _m: block, text, count=1)
    return text.rstrip("\n") + "\n\n" + block + "\n"


def _index_skeleton(name: str) -> str:
    title = f"{name} index"
    meta = {"title": title, "kind": "index"}
    fm = "---\n" + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True) + "---\n"
    return (
        f"{fm}\n# {title}\n\n"
        f"{LISTING_START}\n{LISTING_END}\n\n"
        f"{ENRICH_START}\n{ENRICH_END}\n"
    )


def _wikilink(rel_path: str, label: str) -> str:
    target = rel_path[:-3] if rel_path.endswith(".md") else rel_path
    return f"[[{target}|{label}]]"


def _stored_name(ctx, ref_id: str):
    """Name of the stored original (``{ref_id}__{slug}``) in the refs dir."""
    hits = sorted(ctx.refs_dir.glob(f"{ref_id}__*"))
    return hits[0].name if hits else None


def _file_flags(row) -> list[str]:
    flags: list[str] = []
    state = row["state"]
    if state in _FLAG_LABELS:
        flags.append(_FLAG_LABELS[state])
    if state == "active" and (
        row["extracted_hash"] is None or row["extracted_hash"] != row["content_hash"]
    ):
        flags.append("extraction pending")
    return flags


def _source_rows(ctx) -> list:
    return ctx.conn.execute(
        "SELECT path, content_hash, ref_id, state, extracted_hash "
        "FROM source_files ORDER BY path"
    ).fetchall()


def _concept_notes(ctx) -> list:
    return sorted(
        (
            n
            for n in ctx.repos.notes.list()
            if n.kind == "note"
            and not n.rel_path.startswith("files/")
            and n.rel_path != INDEX_PATH
        ),
        key=lambda n: n.rel_path,
    )


def _build_listing(registry, ctx) -> str:
    from .sources import file_note_path

    rows = _source_rows(ctx)
    notes = _concept_notes(ctx)
    lines: list[str] = []
    if rows:
        lines += ["## Files", ""]
        for row in rows:
            link = _wikilink(file_note_path(row["path"]), row["path"])
            stored = _stored_name(ctx, row["ref_id"])
            original = f" — [original](/files/{stored})" if stored else ""
            flags = _file_flags(row)
            flag_txt = f" _({'; '.join(flags)})_" if flags else ""
            lines.append(f"- {link}{original}{flag_txt}")
        lines.append("")
    if notes:
        lines += ["## Notes", ""]
        for n in notes:
            lines.append(f"- {_wikilink(n.rel_path, n.title or n.rel_path)}")
        lines.append("")
    file_word = "file" if len(rows) == 1 else "files"
    note_word = "note" if len(notes) == 1 else "notes"
    lines.append(f"**Counts:** {len(rows)} {file_word} · {len(notes)} {note_word}")
    rec = registry.meta.get_wiki(ctx.id) or ctx.record
    status = rec.sync_status or {}
    ts = status.get("last_sync_at")
    when = (
        time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(float(ts)))
        if ts
        else "never"
    )
    lines += ["", f"Last sync: {status.get('state', 'idle')} ({when})"]
    return "\n".join(lines)


def regenerate_index(registry, ctx) -> None:
    """Rewrite the server-owned listing region of ``index.md``.

    Idempotent: a re-run with unchanged inputs produces byte-identical output
    and skips the write (so no duplicate ``index_updated`` events). Callers
    hold ``ctx.sync_lock``. Never raises.
    """
    try:
        abs_path = ctx.vault_root / INDEX_PATH
        existed = abs_path.exists()
        if existed:
            text = abs_path.read_text(encoding="utf-8")
        else:
            rec = registry.meta.get_wiki(ctx.id) or ctx.record
            text = _index_skeleton(rec.name)
        new_text = _replace_region(
            text, LISTING_START, LISTING_END, _build_listing(registry, ctx)
        )
        if new_text != text or not existed:
            abs_path.parent.mkdir(parents=True, exist_ok=True)
            abs_path.write_text(new_text, encoding="utf-8")
            ctx.indexer.index_file(abs_path)
            ctx.indexer.rebuild_edges()
            invalidate_graph()
            registry.events.emit(
                ctx.id,
                "index_updated",
                f"index listing regenerated for {ctx.id}",
                subject=INDEX_PATH,
            )
        _enqueue_enrichment_if_needed(registry, ctx, new_text)
        mark_master_dirty()
    except Exception:  # noqa: BLE001
        log.exception("index regeneration failed for wiki %r", ctx.id)


_ENRICH_ENTRY_RE = re.compile(r"^- \*\*(.+?)\*\* — (.*)$")


def _enrichment_region(text: str) -> str:
    m = re.search(
        re.escape(ENRICH_START) + r"(.*?)" + re.escape(ENRICH_END), text, re.DOTALL
    )
    return m.group(1) if m else ""


def _enrichment_entries(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in _enrichment_region(text).splitlines():
        m = _ENRICH_ENTRY_RE.match(line.strip())
        if m:
            out[m.group(1)] = m.group(2)
    return out


def _enrichment_overview(text: str) -> str:
    for line in _enrichment_region(text).splitlines():
        s = line.strip()
        if s and not s.startswith("- **"):
            return s
    return ""


def merge_enrichment(registry, ctx, overview: str, entries: dict[str, str]) -> None:
    """Merge agent enrichment into ``index.md`` by entry key.

    Existing one-liners survive unless the agent re-supplies their key; the
    overview is replaced only when a non-empty one is given. The listing
    region is never touched. Callers hold ``ctx.sync_lock``.
    """
    abs_path = ctx.vault_root / INDEX_PATH
    if abs_path.exists():
        text = abs_path.read_text(encoding="utf-8")
    else:
        rec = registry.meta.get_wiki(ctx.id) or ctx.record
        text = _index_skeleton(rec.name)
    merged = _enrichment_entries(text)
    merged.update(entries or {})
    final_overview = (overview or "").strip() or _enrichment_overview(text)
    lines: list[str] = []
    if final_overview:
        lines += [final_overview, ""]
    lines += [f"- **{key}** — {merged[key]}" for key in sorted(merged)]
    new_text = _replace_region(text, ENRICH_START, ENRICH_END, "\n".join(lines))
    if new_text == text:
        return
    abs_path.parent.mkdir(parents=True, exist_ok=True)
    abs_path.write_text(new_text, encoding="utf-8")
    ctx.indexer.index_file(abs_path)
    invalidate_graph()
    registry.events.emit(
        ctx.id,
        "index_updated",
        f"index enrichment merged for {ctx.id}",
        subject=INDEX_PATH,
    )


def _listing_entries(ctx) -> list[dict]:
    entries = [{"key": r["path"], "title": r["path"]} for r in _source_rows(ctx)]
    entries += [
        {"key": n.rel_path, "title": n.title or n.rel_path}
        for n in _concept_notes(ctx)
    ]
    return entries


def _enqueue_enrichment_if_needed(registry, ctx, text: str) -> None:
    """Queue one ``enrich_index`` task while listing entries lack one-liners.

    Debounced by ``enqueue_if_absent`` keyed on the index note id: at most one
    open enrich_index task per wiki, re-queued only after the previous one
    completes and gaps remain. Never raises.
    """
    try:
        entries = _listing_entries(ctx)
        have = set(_enrichment_entries(text))
        missing = [e for e in entries if e["key"] not in have]
        if not missing:
            return
        from .librarian import LibrarianQueue

        queue = LibrarianQueue(
            registry.meta.conn, registry.cfg.librarian.claim_timeout_seconds
        )
        note_id = note_id_for(INDEX_PATH)
        queue.enqueue_if_absent(
            ctx.id,
            "enrich_index",
            note_id,
            {"note_id": note_id, "path": INDEX_PATH, "entries": missing},
        )
    except Exception:  # noqa: BLE001
        log.exception("enrich_index enqueue failed for wiki %r", ctx.id)


# --------------------------------------------------------------- master index
MASTER_REGEN_DEBOUNCE_SECONDS = 5.0
_master_dirty = False
_master_last_regen = 0.0


def mark_master_dirty() -> None:
    """Flag the master index for the next debounced rebuild (sync-loop tick)."""
    global _master_dirty
    _master_dirty = True


def master_regen_due() -> bool:
    return _master_dirty and (
        time.monotonic() - _master_last_regen >= MASTER_REGEN_DEBOUNCE_SECONDS
    )


def _master_catalog(registry) -> str:
    idx_id = note_id_for(INDEX_PATH)
    wikis = sorted(
        (r for r in registry.meta.list_wikis() if r.id != "master"),
        key=lambda r: r.id,
    )
    lines: list[str] = []
    total = 0
    for rec in wikis:
        ctx = registry.contexts.get(rec.id)
        if ctx is None:
            continue
        locked = ctx.sync_lock.acquire(timeout=5.0)  # read-only, one wiki at a time
        try:
            notes = [n for n in ctx.repos.notes.list() if n.kind != "index"]
        finally:
            if locked:
                ctx.sync_lock.release()
        total += len(notes)
        sc = rec.sync_config or {}
        source = sc.get("url") or sc.get("bucket") or sc.get("path") or "none"
        lines += [
            f"## {rec.name} ({rec.id})",
            "",
            f"- Source: {source}",
            f"- Sync: {(rec.sync_status or {}).get('state', 'idle')}",
            f"- Notes: {len(notes)}",
            f"- [Cluster index](/note/{idx_id}?wiki={rec.id})",
            "",
        ]
        if len(notes) > MASTER_ROLLUP_THRESHOLD:
            folders: dict[str, int] = {}
            for n in notes:
                top = n.rel_path.split("/", 1)[0] + "/" if "/" in n.rel_path else "(root)"
                folders[top] = folders.get(top, 0) + 1
            lines += [f"- {f} — {folders[f]} notes" for f in sorted(folders)]
            lines += [
                "",
                f"Full list in the [cluster index](/note/{idx_id}?wiki={rec.id}).",
            ]
        else:
            lines += [
                f"- [{n.title or n.rel_path}](/note/{n.id}?wiki={rec.id})"
                for n in sorted(notes, key=lambda x: x.rel_path)
            ]
        lines.append("")
    cluster_word = "cluster" if len(wikis) == 1 else "clusters"
    lines.append(f"**Constellation:** {len(wikis)} {cluster_word} · {total} notes")
    return "\n".join(lines)


def regenerate_master_index(registry, *, force: bool = False) -> None:
    """Rebuild the master catalog index. Debounced to one regen per 5s.

    Within the debounce window the call just marks the master dirty; the sync
    loop flushes it once ``master_regen_due()``. ``force=True`` (boot, tests)
    bypasses the debounce. Never raises.
    """
    global _master_dirty, _master_last_regen
    now = time.monotonic()
    if not force and now - _master_last_regen < MASTER_REGEN_DEBOUNCE_SECONDS:
        _master_dirty = True
        return
    mctx = registry.contexts.get("master")
    if mctx is None:
        return
    _master_dirty = False
    _master_last_regen = now
    try:
        abs_path = mctx.vault_root / INDEX_PATH
        existed = abs_path.exists()
        text = (
            abs_path.read_text(encoding="utf-8") if existed else _index_skeleton("Master")
        )
        new_text = _replace_region(
            text, LISTING_START, LISTING_END, _master_catalog(registry)
        )
        if new_text != text or not existed:
            locked = mctx.sync_lock.acquire(timeout=5.0)
            try:
                abs_path.parent.mkdir(parents=True, exist_ok=True)
                abs_path.write_text(new_text, encoding="utf-8")
                mctx.indexer.index_file(abs_path)
            finally:
                if locked:
                    mctx.sync_lock.release()
            invalidate_graph()
            registry.events.emit(
                "master", "index_updated", "master index regenerated",
                subject=INDEX_PATH,
            )
    except Exception:  # noqa: BLE001
        log.exception("master index regeneration failed")
