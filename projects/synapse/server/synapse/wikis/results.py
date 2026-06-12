"""Server-side apply layer for librarian task results (spec §5.2).

External HTTP agents claim tasks and POST results back; this module validates
each result against its task type's contract and applies it to the wiki —
file writes via ``ctx.indexer`` + ``rebuild_edges()`` under ``ctx.sync_lock``,
events via ``registry.events``. The mutation bodies for summarize/tag/link
were ported verbatim from the retired built-in worker (``wikis/worker.py``).

Validation is hand-rolled dict checks (no new deps). Invalid results raise
``ResultError`` — the complete route turns that into HTTP 422 and the task
STAYS claimed so the agent can fix its result and re-post.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from pathlib import Path

import frontmatter
import yaml

from ..graph.graph import invalidate as invalidate_graph
from ..ingest.apply import _ensure_backlink, _safe_abs, apply_plan
from ..ingest.ingestor import IngestPlan
from ..storage.repos import note_id_for

log = logging.getLogger(__name__)

SUMMARY_HEADING = "Summary"
RELATED_HEADING = "Related"


class ResultError(Exception):
    """Invalid agent result; ``.message`` becomes the HTTP 422 detail."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


# ------------------------------------------------------------------ contracts
# Plain-dict docs served verbatim by GET /api/librarian/help. One entry per
# agent-facing task type ("ingest" is a legacy enqueue type, stored verbatim).
RESULT_CONTRACTS: dict = {
    "summarize": {
        "payload": {
            "note_id": "id of the note to summarize",
            "path": "vault-relative path of the note",
            "content_snippet": "first ~280 chars of the note body",
        },
        "result": {
            "summary": "string, required — 2-4 sentence summary; written into a '## Summary' section",
        },
        "example": {
            "summary": "This note explains how spreading activation ranks related notes."
        },
    },
    "tag": {
        "payload": {
            "note_id": "id of the note to tag",
            "path": "vault-relative path of the note",
            "content_snippet": "first ~280 chars of the note body",
        },
        "result": {
            "tags": "array of short lowercase strings, required — merged into frontmatter tags",
        },
        "example": {"tags": ["neuroscience", "retrieval"]},
    },
    "link": {
        "payload": {
            "note_id": "id of the note to wire",
            "path": "vault-relative path of the note",
            "candidates": "array of {path, title, score} — embedding nearest-neighbours preselected by the server",
        },
        "result": {
            "links": "array of vault-relative note paths to keep, required — appended as a '## Related' wikilink list; every path must be an existing note",
        },
        "example": {"links": ["concepts/spreading-activation.md"]},
    },
    "extract": {
        "payload": {
            "ref_id": "server id of the stored original file",
            "source_path": "path/filename of the original within its source",
            "download_url": "GET this URL (with auth) to fetch the original bytes",
            "media_hint": "one of: text | pdf | image | office | unknown",
            "text_excerpt": "first chunk of the file when it is text, else empty",
            "note_path": "vault-relative path of the file note the server will write (server-owned)",
            "attempts": "int — failed attempts so far (server-managed)",
        },
        "result": {
            "title": "string, required — title for the file note",
            "tags": "array of short lowercase strings, optional",
            "body": "string, required — full markdown body describing the file's contents (replaces any previous body)",
            "concepts": "optional array of {action: 'create'|'append', path, title?, tags?, body} — extra concept notes; backlinks to the reference note are enforced",
        },
        "example": {
            "title": "main.py — entrypoint",
            "tags": ["python", "cli"],
            "body": "# main.py\n\nParses CLI args and starts the server...",
            "concepts": [
                {
                    "action": "create",
                    "path": "concepts/startup-flow.md",
                    "title": "Startup flow",
                    "tags": ["architecture"],
                    "body": "The server boots by loading config, then...",
                }
            ],
        },
    },
    "enrich_index": {
        "payload": {
            "entries": "array of {key, path, title} — index entries lacking a one-liner",
        },
        "result": {
            "overview": "string, required — 1-2 paragraph overview of the cluster",
            "entries": "object mapping entry key -> one-line description, required",
        },
        "example": {
            "overview": "This cluster holds the parser subsystem: tokenizer, grammar, AST.",
            "entries": {"files/src/main-py.md": "CLI entrypoint that boots the server."},
        },
    },
    "bridge": {
        "payload": {
            "new_notes": "new/changed notes across wikis since the last run",
            "candidates": "candidate cross-wiki note pairs with similarity scores",
            "date": "YYYY-MM-DD server-stamped",
        },
        "result": {
            "bridges": "array of {from_wiki, from_note, to_wiki, to_note, weight?, reason}, required — both notes must exist",
        },
        "example": {
            "bridges": [
                {
                    "from_wiki": "alpha",
                    "from_note": "<note-id>",
                    "to_wiki": "beta",
                    "to_note": "<note-id>",
                    "weight": 0.8,
                    "reason": "Both describe the deployment pipeline.",
                }
            ]
        },
    },
    "digest": {
        "payload": {
            "date": "YYYY-MM-DD server-stamped",
            "events": "window of events since the last digest",
            "new_notes": "notes created since the last digest",
        },
        "result": {
            "title": "string, required",
            "body": "string, required — markdown digest written to digests/{date}.md in the master wiki",
        },
        "example": {
            "title": "Weekly digest 2026-06-12",
            "body": "## What changed\n\n12 new notes across 3 clusters...",
        },
    },
    "curate": {
        "payload": {
            "date": "YYYY-MM-DD server-stamped",
            "candidates": "candidate duplicate/similar note pairs across wikis",
        },
        "result": {
            "findings": "array of {kind: 'duplicate'|'contradiction', notes, explanation}, required — written to reports/curation-{date}.md",
        },
        "example": {
            "findings": [
                {
                    "kind": "duplicate",
                    "notes": ["alpha:files/readme-md.md", "beta:files/readme-md.md"],
                    "explanation": "The same README was ingested into two clusters.",
                }
            ]
        },
    },
}


# -------------------------------------------------------------------- helpers
def upsert_section(body: str, heading: str, text: str) -> str:
    """Insert or replace a ``## {heading}`` section at the end of the body."""
    block = f"\n## {heading}\n\n{text.strip()}\n"
    pat = re.compile(rf"\n## {re.escape(heading)}\n.*?(?=\n## |\Z)", re.DOTALL)
    if pat.search(body):
        return pat.sub(block, body)
    return body.rstrip() + "\n" + block


def _emit(registry, wiki_id, kind, line, *, actor="server", subject=None, meta=None):
    """Emit an event if the registry has an EventLog (Phase 1); never raises."""
    events = getattr(registry, "events", None)
    if events is None:
        return
    try:
        events.emit(wiki_id, kind, line, actor=actor, subject=subject, meta=meta)
    except Exception:  # noqa: BLE001
        log.exception("event emit failed")


def _actor(task: dict) -> str:
    return f"agent:{task.get('claimed_by') or 'anonymous'}"


def _load_note(ctx, payload: dict):
    note_id = payload.get("note_id")
    note = ctx.repos.notes.get(note_id) if note_id else None
    if note is None:
        raise ResultError(f"note {note_id!r} not found")
    abs_path = ctx.vault_root / note.rel_path
    if not abs_path.exists():
        raise ResultError(f"file missing for note {note.rel_path!r}")
    return note, abs_path


def _save(ctx, abs_path, post) -> None:
    abs_path.write_text(frontmatter.dumps(post), encoding="utf-8")
    ctx.indexer.index_file(abs_path)
    ctx.indexer.rebuild_edges()
    invalidate_graph()


def _require_str(result: dict, key: str) -> str:
    val = result.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ResultError(f"result.{key} must be a non-empty string")
    return val.strip()


def _require_str_list(result: dict, key: str) -> list:
    val = result.get(key)
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        raise ResultError(f"result.{key} must be an array of strings")
    return [x.strip() for x in val if x.strip()]


# ------------------------------------------------------------------- handlers
def _apply_summarize(registry, ctx, task: dict, result: dict) -> dict:
    summary = _require_str(result, "summary")
    note, abs_path = _load_note(ctx, task.get("payload") or {})
    post = frontmatter.loads(abs_path.read_text(encoding="utf-8"))
    post.content = upsert_section(post.content, SUMMARY_HEADING, summary)
    _save(ctx, abs_path, post)
    _emit(registry, ctx.id, "note_updated", f"summary written for {note.rel_path}",
          actor=_actor(task), subject=note.rel_path, meta={"note_id": note.id})
    return {"note_id": note.id, "summary": summary}


def _apply_tag(registry, ctx, task: dict, result: dict) -> dict:
    tags = _require_str_list(result, "tags")
    if not tags:
        raise ResultError("result.tags must contain at least one tag")
    note, abs_path = _load_note(ctx, task.get("payload") or {})
    post = frontmatter.loads(abs_path.read_text(encoding="utf-8"))
    existing = list(note.tags or [])
    merged = existing + [t for t in tags if t not in existing]
    post.metadata["tags"] = merged
    _save(ctx, abs_path, post)
    _emit(registry, ctx.id, "note_updated", f"tags updated for {note.rel_path}",
          actor=_actor(task), subject=note.rel_path, meta={"note_id": note.id})
    return {"note_id": note.id, "tags": merged}


def _apply_link(registry, ctx, task: dict, result: dict) -> dict:
    links = _require_str_list(result, "links")
    note, abs_path = _load_note(ctx, task.get("payload") or {})
    for path in links:
        if ctx.repos.notes.get_by_path(path) is None:
            raise ResultError(f"result.links: no note at {path!r}")
    if not links:
        return {"note_id": note.id, "links": []}
    post = frontmatter.loads(abs_path.read_text(encoding="utf-8"))
    lines = "\n".join(
        f"- [[{p[:-3] if p.endswith('.md') else p}]]" for p in links
    )
    post.content = upsert_section(post.content, RELATED_HEADING, lines)
    _save(ctx, abs_path, post)
    _emit(registry, ctx.id, "note_updated", f"related links added to {note.rel_path}",
          actor=_actor(task), subject=note.rel_path, meta={"note_id": note.id})
    return {"note_id": note.id, "links": links}


def _apply_extract(registry, ctx, task: dict, result: dict) -> dict:
    """Write/replace the file note at the task's server-owned note_path.

    Frontmatter is server-owned: ``kind: note`` and ``source: refs/{ref_id}``
    (the indexer maps the ``source`` key to Note.source_ref) are fixed;
    title/tags come from the agent result. The body is replaced wholesale.
    Optional concept ops reuse the ingest apply_plan machinery (backlinks
    enforced, paths guarded). ``source_files.extracted_hash`` is set when the
    table exists — it arrives with source-mode sync (Phase 3), so the update
    is guarded to keep vault-mode wikis green.
    """
    payload = task.get("payload") or {}
    note_path = payload.get("note_path")
    if not isinstance(note_path, str) or not note_path.strip():
        raise ResultError("task payload has no note_path")
    ref_id = payload.get("ref_id")
    if not isinstance(ref_id, str) or not ref_id.strip():
        raise ResultError("task payload has no ref_id")
    title = _require_str(result, "title")
    body = _require_str(result, "body")
    tags = _require_str_list(result, "tags") if "tags" in result else []
    concepts = result.get("concepts") or []
    if not isinstance(concepts, list):
        raise ResultError("result.concepts must be an array")

    root = Path(ctx.vault_root).expanduser().resolve()
    try:
        abs_path = _safe_abs(note_path, root)
    except ValueError:
        raise ResultError(f"note_path escapes vault: {note_path!r}")

    reference_wikilink = f"refs/{ref_id.strip()}"
    existed = abs_path.exists()
    meta = {"title": title, "tags": tags, "kind": "note", "source": reference_wikilink}
    file_body = _ensure_backlink(body, reference_wikilink)
    abs_path.parent.mkdir(parents=True, exist_ok=True)
    abs_path.write_text(
        "---\n" + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True)
        + "---\n\n" + file_body.rstrip() + "\n",
        encoding="utf-8",
    )
    ctx.indexer.index_file(abs_path)

    created, appended, errors = [], [], []
    if concepts:
        ops = []
        for c in concepts:
            if not isinstance(c, dict) or not isinstance(c.get("path"), str):
                raise ResultError("each concept needs a string 'path'")
            if c.get("action") not in (None, "create", "append"):
                raise ResultError("concept action must be 'create' or 'append'")
            if not isinstance(c.get("body"), str) or not c["body"].strip():
                raise ResultError("each concept needs a non-empty string 'body'")
            ops.append({
                "action": c.get("action") or "create",
                "path": c["path"],
                "title": c.get("title"),
                "tags": [str(t) for t in (c.get("tags") or [])],
                "markdown": c["body"],  # apply_plan's op key is 'markdown'
            })
        applied = apply_plan(IngestPlan(operations=ops, summary=""), ctx.indexer,
                             root, reference_wikilink)
        created, appended, errors = applied.created, applied.appended, applied.errors
    else:
        ctx.indexer.rebuild_edges()
    invalidate_graph()

    # Mark the source row as extracted (table arrives with source-mode sync).
    try:
        ctx.conn.execute(
            "UPDATE source_files SET extracted_hash = content_hash WHERE ref_id = ?",
            (ref_id.strip(),),
        )
        ctx.conn.commit()
    except sqlite3.OperationalError:
        pass  # no source_files table yet (vault-mode wiki / pre-Phase-3)

    rel = str(abs_path.relative_to(root))
    kind_event = "note_updated" if existed else "note_created"
    _emit(registry, ctx.id, kind_event,
          f"file note {'updated' if existed else 'created'}: {rel}",
          actor=_actor(task), subject=rel,
          meta={"ref_id": ref_id.strip(), "note_id": note_id_for(rel),
                "concepts": len(created) + len(appended)})
    return {
        "note_id": note_id_for(rel), "note_path": rel,
        "created": created, "appended": appended, "errors": errors,
    }


def _apply_enrich_index(registry, ctx, task: dict, result: dict) -> dict:
    overview = result.get("overview")
    entries = result.get("entries")
    if not isinstance(overview, str):
        raise ResultError("enrich_index result needs a string 'overview'")
    if not isinstance(entries, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in entries.items()
    ):
        raise ResultError(
            "enrich_index result needs 'entries' mapping entry key -> one-liner"
        )
    from .indexnotes import merge_enrichment

    merge_enrichment(registry, ctx, overview, entries)
    return {"entries_merged": len(entries)}


def _apply_bridge(registry, ctx, task: dict, result: dict) -> dict:
    bridges = result.get("bridges")
    if not isinstance(bridges, list) or not bridges:
        raise ResultError("bridge result needs a non-empty 'bridges' list")
    # Validate everything before creating anything (422 must leave no
    # half-applied state — the task stays claimed and the agent re-posts).
    for spec in bridges:
        if not isinstance(spec, dict):
            raise ResultError("each bridge must be an object")
        for key in ("from_wiki", "from_note", "to_wiki", "to_note"):
            if not isinstance(spec.get(key), str) or not spec[key]:
                raise ResultError(f"bridge needs a string {key!r}")
        if not isinstance(spec.get("weight", 1.0), (int, float)):
            raise ResultError("bridge weight must be a number")
        for wkey, nkey in (("from_wiki", "from_note"), ("to_wiki", "to_note")):
            try:
                wctx = registry.get(spec[wkey])
            except KeyError:
                raise ResultError(f"unknown wiki {spec[wkey]!r}")
            if wctx.repos.notes.get(spec[nkey]) is None:
                raise ResultError(
                    f"note {spec[nkey]!r} not found in wiki {spec[wkey]!r}"
                )
    actor = f"agent:{task.get('claimed_by') or 'anonymous'}"
    ids: list[str] = []
    for spec in bridges:
        bridge = registry.meta.add_bridge(
            spec["from_wiki"], spec["from_note"], spec["to_wiki"], spec["to_note"],
            weight=float(spec.get("weight", 1.0)), granted_by=actor,
        )
        ids.append(bridge.id)
        registry.events.emit(
            "master",
            "bridge_created",
            f"bridge {spec['from_wiki']} -> {spec['to_wiki']}: "
            f"{spec.get('reason') or 'agent bridge'}",
            actor=actor,
            subject=bridge.id,
            meta={"from_wiki": spec["from_wiki"], "to_wiki": spec["to_wiki"]},
        )
    invalidate_graph()
    from .indexnotes import mark_master_dirty

    mark_master_dirty()
    return {"bridges_created": len(ids), "bridge_ids": ids}


def _apply_digest(registry, ctx, task: dict, result: dict) -> dict:
    title = result.get("title")
    body = result.get("body")
    if not isinstance(title, str) or not title.strip():
        raise ResultError("digest result needs a non-empty string 'title'")
    if not isinstance(body, str) or not body.strip():
        raise ResultError("digest result needs a non-empty string 'body'")
    date = _task_date(task)
    rel = f"digests/{date}.md"
    abs_path = _safe_abs(rel, ctx.vault_root)
    meta = {"title": title.strip(), "tags": ["digest"], "kind": "note"}
    text = (
        "---\n" + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True) + "---\n\n"
        + body.strip() + "\n"
    )
    abs_path.parent.mkdir(parents=True, exist_ok=True)
    abs_path.write_text(text, encoding="utf-8")
    ctx.indexer.index_file(abs_path)
    ctx.indexer.rebuild_edges()
    invalidate_graph()
    actor = f"agent:{task.get('claimed_by') or 'anonymous'}"
    registry.events.emit(
        "master", "digest_written", f"digest written: {title.strip()}",
        actor=actor, subject=rel,
    )
    from .indexnotes import regenerate_index

    regenerate_index(registry, ctx)  # master's own index; also marks master dirty
    return {"path": rel}


def _apply_curate(registry, ctx, task: dict, result: dict) -> dict:
    findings = result.get("findings")
    if not isinstance(findings, list):
        raise ResultError("curate result needs a 'findings' list")
    for finding in findings:
        if not isinstance(finding, dict):
            raise ResultError("each finding must be an object")
        if finding.get("kind") not in ("duplicate", "contradiction"):
            raise ResultError("finding kind must be 'duplicate' or 'contradiction'")
        if not isinstance(finding.get("notes"), list) or not finding["notes"]:
            raise ResultError("finding needs a non-empty 'notes' list")
        explanation = finding.get("explanation")
        if not isinstance(explanation, str) or not explanation.strip():
            raise ResultError("finding needs a non-empty 'explanation'")
    date = _task_date(task)
    rel = f"reports/curation-{date}.md"
    abs_path = _safe_abs(rel, ctx.vault_root)
    lines = [f"# Curation report — {date}", ""]
    if not findings:
        lines.append("No duplicates or contradictions found.")
    for finding in findings:
        notes_txt = ", ".join(str(n) for n in finding["notes"])
        lines += [
            f"## {finding['kind']}: {notes_txt}",
            "",
            finding["explanation"].strip(),
            "",
        ]
    meta = {"title": f"Curation report {date}", "tags": ["curation"], "kind": "note"}
    text = (
        "---\n" + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True) + "---\n\n"
        + "\n".join(lines).strip() + "\n"
    )
    abs_path.parent.mkdir(parents=True, exist_ok=True)
    abs_path.write_text(text, encoding="utf-8")
    ctx.indexer.index_file(abs_path)
    ctx.indexer.rebuild_edges()
    invalidate_graph()
    actor = f"agent:{task.get('claimed_by') or 'anonymous'}"
    registry.events.emit(
        "master",
        "curation_written",
        f"curation report written: {len(findings)} finding(s)",
        actor=actor,
        subject=rel,
    )
    from .indexnotes import regenerate_index

    regenerate_index(registry, ctx)  # master's own index; also marks master dirty
    return {"path": rel, "findings": len(findings)}


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _task_date(task: dict) -> str:
    """Server-stamped date from the task payload (scheduler supplies it)."""
    date = str((task.get("payload") or {}).get("date") or "").strip()
    if not date:
        date = time.strftime("%Y-%m-%d", time.gmtime())
    if not _DATE_RE.match(date):
        raise ResultError(f"invalid date {date!r} in task payload")
    return date


# Applies that mutate notes refresh the wiki's index listing (spec §5.3).
_INDEX_REFRESH_TYPES = frozenset({"summarize", "tag", "link", "extract"})

_HANDLERS = {
    "summarize": _apply_summarize,
    "tag": _apply_tag,
    "link": _apply_link,
    "extract": _apply_extract,
    "enrich_index": _apply_enrich_index,
    "bridge": _apply_bridge,
    "digest": _apply_digest,
    "curate": _apply_curate,
}


def apply_result(registry, ctx, task: dict, result: dict) -> dict:
    """Validate + apply a completed task's result. Returns apply summary dict.

    Raises ResultError on invalid result. Holds ctx.sync_lock while writing.
    Emits events. Handlers for: summarize, tag, link, extract, enrich_index,
    bridge, digest, curate. Unknown task types: store result verbatim (legacy).
    """
    if not isinstance(result, dict):
        raise ResultError("result must be a JSON object")
    handler = _HANDLERS.get(task.get("task_type"))
    if handler is None:
        # Legacy/unknown task types (e.g. "ingest"): store the result verbatim.
        return {"stored": True}
    with ctx.sync_lock:
        applied = handler(registry, ctx, task, result)
        if task.get("task_type") in _INDEX_REFRESH_TYPES:
            from .indexnotes import regenerate_index

            regenerate_index(registry, ctx)
    return applied
