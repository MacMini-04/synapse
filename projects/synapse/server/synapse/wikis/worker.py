"""Built-in librarian workers: one daemon thread per wiki cluster.

Each worker polls the shared librarian queue for its own wiki and executes
``summarize`` / ``tag`` (LLM-backed) and ``link`` (embedding-backed) tasks.
``ingest`` and ``digest`` stay in the queue for external agents. The dashboard
reads live activity from ``GET /api/librarian/activity``.
"""

from __future__ import annotations

import logging
import re
import threading
from typing import Any, List, Optional

import frontmatter
import numpy as np

from ..graph.graph import invalidate as invalidate_graph
from .librarian import task_note_ids

log = logging.getLogger(__name__)

SUMMARY_HEADING = "Summary"
RELATED_HEADING = "Related"
MAX_LINKS = 3


# ---------------------------------------------------------------------- brain
SUMMARIZE_TOOL = {
    "name": "emit_summary",
    "description": "Return a concise summary of the document.",
    "input_schema": {
        "type": "object",
        "properties": {"summary": {"type": "string", "description": "2-4 sentence summary"}},
        "required": ["summary"],
    },
}

TAG_TOOL = {
    "name": "emit_tags",
    "description": "Return short lowercase topic tags for the note.",
    "input_schema": {
        "type": "object",
        "properties": {
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "2-5 short lowercase tags",
            }
        },
        "required": ["tags"],
    },
}

LINKS_TOOL = {
    "name": "emit_links",
    "description": "Pick which candidate notes are meaningfully related.",
    "input_schema": {
        "type": "object",
        "properties": {
            "paths": {
                "type": "array",
                "items": {"type": "string"},
                "description": "vault-relative paths of candidates to keep",
            }
        },
        "required": ["paths"],
    },
}


class LibrarianBrain:
    """Tool-forced LLM calls for librarian tasks (mirrors the Ingestor)."""

    def __init__(
        self, client: Any, model: str, provider: str = "anthropic", max_tokens: int = 1024
    ) -> None:
        self.client = client
        self.model = model
        self.provider = provider
        self.max_tokens = max_tokens

    def _call(self, tool: dict, system: str, user: str) -> dict:
        if self.provider == "anthropic":
            resp = self.client.messages.create(
                model=self.model,
                max_tokens=self.max_tokens,
                system=system,
                messages=[{"role": "user", "content": [{"type": "text", "text": user}]}],
                tools=[tool],
                tool_choice={"type": "tool", "name": tool["name"]},
            )
            for block in resp.content:
                if getattr(block, "type", None) == "tool_use" and block.name == tool["name"]:
                    return dict(block.input)
            raise RuntimeError(f"no {tool['name']} tool_use block in LLM response")

        # OpenAI-compatible servers (Ollama, LM Studio): small local models are
        # unreliable with forced tool_choice (Ollama returns empty content), so
        # ask for bare JSON and parse it out of the reply. Thinking models also
        # need the full max_tokens budget or reasoning eats the whole response.
        import json as _json

        resp = self.client.chat.completions.create(
            model=self.model,
            max_tokens=self.max_tokens,
            messages=[
                {
                    "role": "system",
                    "content": system
                    + " Reply with ONLY a JSON object matching this schema, no prose: "
                    + _json.dumps(tool["input_schema"]),
                },
                {"role": "user", "content": user},
            ],
        )
        msg = resp.choices[0].message
        if getattr(msg, "tool_calls", None):
            return _json.loads(msg.tool_calls[0].function.arguments)
        m = re.search(r"\{.*\}", msg.content or "", re.DOTALL)
        if not m:
            raise RuntimeError("LLM returned no JSON object")
        return _json.loads(m.group(0))

    def summarize(self, title: str, text: str) -> str:
        out = self._call(
            SUMMARIZE_TOOL,
            "You are a meticulous librarian. Summarize documents faithfully and concisely.",
            f"Summarize this document titled {title!r} in 2-4 sentences:\n\n{text[:6000]}",
        )
        return str(out.get("summary", "")).strip()

    def suggest_tags(self, title: str, text: str) -> List[str]:
        out = self._call(
            TAG_TOOL,
            "You are a meticulous librarian. Produce short lowercase topic tags.",
            f"Suggest 2-5 tags for the note titled {title!r}:\n\n{text[:4000]}",
        )
        tags = [
            re.sub(r"[^a-z0-9_\-/]", "", str(t).strip().lower().lstrip("#"))
            for t in out.get("tags", [])
        ]
        return [t for t in tags if t][:5]

    def filter_links(self, title: str, text: str, candidates: List[dict]) -> List[str]:
        menu = "\n".join(
            f"- {c['path']} — {c.get('title') or ''} (similarity {c['score']:.2f})"
            for c in candidates
        )
        out = self._call(
            LINKS_TOOL,
            "You are a meticulous librarian wiring a knowledge graph. "
            "Keep only genuinely related notes.",
            f"Note {title!r}:\n\n{text[:3000]}\n\nCandidates:\n{menu}",
        )
        allowed = {c["path"] for c in candidates}
        return [p for p in out.get("paths", []) if p in allowed]


def build_brain(cfg) -> Optional[LibrarianBrain]:
    """Return a LibrarianBrain from cfg.llm, or None when no client is usable."""
    from ..ingest.ingestor import build_anthropic_client, build_openai_client

    try:
        if cfg.llm.provider == "anthropic":
            client = build_anthropic_client(cfg)
        else:
            client = build_openai_client(cfg)
    except Exception as exc:  # noqa: BLE001
        log.warning("librarian brain disabled: %s", exc)
        return None
    return LibrarianBrain(
        client, cfg.llm.model, provider=cfg.llm.provider, max_tokens=cfg.llm.max_tokens
    )


# -------------------------------------------------------------------- helpers
def upsert_section(body: str, heading: str, text: str) -> str:
    """Insert or replace a ``## {heading}`` section at the end of the body."""
    block = f"\n## {heading}\n\n{text.strip()}\n"
    pat = re.compile(rf"\n## {re.escape(heading)}\n.*?(?=\n## |\Z)", re.DOTALL)
    if pat.search(body):
        return pat.sub(block, body)
    return body.rstrip() + "\n" + block


# --------------------------------------------------------------------- worker
class LibrarianWorker:
    """Executes queue tasks for a single wiki. One instance per cluster."""

    LLM_TYPES = ("summarize", "tag", "link")
    NO_LLM_TYPES = ("link",)

    def __init__(self, ctx, queue, brain: Optional[LibrarianBrain], cfg) -> None:
        self.ctx = ctx
        self.queue = queue
        self.brain = brain
        self.cfg = cfg
        self.agent = f"librarian:{ctx.id}"
        self.state = "idle"  # idle | working
        self.current: Optional[dict] = None

    @property
    def supported_types(self) -> List[str]:
        return list(self.LLM_TYPES if self.brain else self.NO_LLM_TYPES)

    def snapshot(self) -> dict:
        task = self.current
        return {
            "wiki_id": self.ctx.id,
            "agent": self.agent,
            "state": self.state,
            "task": {
                "id": task["id"],
                "task_type": task["task_type"],
                "note_ids": task_note_ids(task),
                "claimed_at": task["claimed_at"],
            }
            if task
            else None,
        }

    def run_once(self) -> bool:
        """Claim and execute one task. Returns True when work was attempted."""
        task = self.queue.claim_next(
            wiki_id=self.ctx.id, agent=self.agent, types=self.supported_types
        )
        if task is None:
            return False
        self.state, self.current = "working", task
        try:
            with self.ctx.sync_lock:
                result = self._execute(task)
            self.queue.complete(task["id"], result=result)
        except Exception as exc:  # noqa: BLE001 — a bad task must not kill the worker
            log.exception("librarian[%s]: task %s failed", self.ctx.id, task["id"])
            try:
                self.queue.complete(task["id"], error=str(exc))
            except Exception:  # noqa: BLE001
                log.exception("librarian[%s]: could not record failure", self.ctx.id)
        finally:
            self.state, self.current = "idle", None
        return True

    # ---------------------------------------------------------- task handlers
    def _execute(self, task: dict) -> dict:
        handlers = {"summarize": self._summarize, "tag": self._tag, "link": self._link}
        handler = handlers.get(task["task_type"])
        if handler is None:
            raise ValueError(f"unsupported task type {task['task_type']!r}")
        return handler(task["payload"] or {})

    def _load(self, payload: dict):
        note_id = payload.get("note_id")
        note = self.ctx.repos.notes.get(note_id) if note_id else None
        if note is None:
            raise ValueError(f"note {note_id!r} not found")
        abs_path = self.ctx.vault_root / note.rel_path
        if not abs_path.exists():
            raise ValueError(f"file missing for note {note.rel_path!r}")
        return note, abs_path

    def _save(self, abs_path, post) -> None:
        abs_path.write_text(frontmatter.dumps(post), encoding="utf-8")
        self.ctx.indexer.index_file(abs_path)
        self.ctx.indexer.rebuild_edges()
        invalidate_graph()

    def _summarize(self, payload: dict) -> dict:
        if self.brain is None:
            raise RuntimeError("summarize requires an LLM")
        note, abs_path = self._load(payload)
        post = frontmatter.loads(abs_path.read_text(encoding="utf-8"))
        summary = self.brain.summarize(note.title or note.rel_path, post.content)
        if not summary:
            raise RuntimeError("empty summary from LLM")
        post.content = upsert_section(post.content, SUMMARY_HEADING, summary)
        self._save(abs_path, post)
        return {"note_id": note.id, "summary": summary}

    def _tag(self, payload: dict) -> dict:
        if self.brain is None:
            raise RuntimeError("tag requires an LLM")
        note, abs_path = self._load(payload)
        post = frontmatter.loads(abs_path.read_text(encoding="utf-8"))
        tags = self.brain.suggest_tags(note.title or note.rel_path, post.content)
        if not tags:
            raise RuntimeError("no tags from LLM")
        existing = list(note.tags or [])
        merged = existing + [t for t in tags if t not in existing]
        post.metadata["tags"] = merged
        self._save(abs_path, post)
        return {"note_id": note.id, "tags": merged}

    def _link(self, payload: dict) -> dict:
        note, abs_path = self._load(payload)
        candidates = self._link_candidates(note)
        if self.brain is not None and candidates:
            keep = set(
                self.brain.filter_links(note.title or note.rel_path, note.content, candidates)
            )
            candidates = [c for c in candidates if c["path"] in keep]
        if not candidates:
            return {"note_id": note.id, "links": []}
        post = frontmatter.loads(abs_path.read_text(encoding="utf-8"))
        lines = "\n".join(
            f"- [[{c['path'][:-3] if c['path'].endswith('.md') else c['path']}]]"
            for c in candidates
        )
        post.content = upsert_section(post.content, RELATED_HEADING, lines)
        self._save(abs_path, post)
        return {"note_id": note.id, "links": [c["path"] for c in candidates]}

    def _link_candidates(self, note) -> List[dict]:
        """Embedding nearest-neighbours not already wikilinked to the note."""
        notes = [n for n in self.ctx.repos.notes.list() if n.kind == "note"]
        emb = self.ctx.indexer._load_embeddings([n.id for n in notes] + [note.id])
        if note.id not in emb:
            return []
        linked = set()
        for e in self.ctx.repos.edges.for_note(note.id):
            if e.edge_type == "link":
                linked.add(e.dst)
                linked.add(e.src)
        me = emb[note.id]
        scored = []
        for n in notes:
            if n.id == note.id or n.id in linked or n.id not in emb:
                continue
            score = float(np.dot(me, emb[n.id]))
            if score >= self.cfg.edges.semantic_threshold:
                scored.append({"path": n.rel_path, "title": n.title, "score": score})
        scored.sort(key=lambda c: -c["score"])
        return scored[:MAX_LINKS]


# -------------------------------------------------------------------- manager
class LibrarianWorkerManager:
    """Owns one LibrarianWorker thread per wiki; reconciles with the registry."""

    def __init__(
        self, registry, queue, cfg, brain: Optional[LibrarianBrain] = None
    ) -> None:
        self.registry = registry
        self.queue = queue
        self.cfg = cfg
        self.brain = brain
        self.workers: dict[str, LibrarianWorker] = {}
        self._stop = threading.Event()
        self._lock = threading.Lock()

    def reconcile(self) -> None:
        """Start workers for new wikis, drop workers for deleted ones."""
        with self._lock:
            live = set(self.registry.contexts)
            for wid in live - set(self.workers):
                self._spawn(self.registry.contexts[wid])
            for wid in set(self.workers) - live:
                self.workers.pop(wid, None)  # its loop exits on the next tick

    def _spawn(self, ctx) -> None:
        worker = LibrarianWorker(ctx, self.queue, self.brain, self.cfg)
        self.workers[ctx.id] = worker
        threading.Thread(
            target=self._loop, args=(worker,), daemon=True, name=f"librarian-{ctx.id}"
        ).start()

    def _loop(self, worker: LibrarianWorker) -> None:
        poll = max(0.05, self.cfg.librarian.worker_poll_seconds)
        cooldown = max(0.0, self.cfg.librarian.worker_cooldown_seconds)
        wake = self.queue.wake_signal(worker.ctx.id)
        while not self._stop.is_set() and self.workers.get(worker.ctx.id) is worker:
            try:
                worked = worker.run_once()
            except Exception:  # noqa: BLE001
                log.exception("librarian[%s]: loop error", worker.ctx.id)
                worked = False
            if worked:
                self._stop.wait(cooldown)
            else:
                wake.acquire(timeout=poll)

    def start(self) -> None:
        self.reconcile()
        threading.Thread(
            target=self._reconcile_loop, daemon=True, name="librarian-manager"
        ).start()

    def _reconcile_loop(self) -> None:
        while not self._stop.is_set():
            self._stop.wait(5.0)
            if self._stop.is_set():
                return
            try:
                self.reconcile()
            except Exception:  # noqa: BLE001
                log.exception("librarian manager reconcile failed")

    def stop(self) -> None:
        self._stop.set()

    def snapshot(self) -> List[dict]:
        with self._lock:
            return [w.snapshot() for w in self.workers.values()]
