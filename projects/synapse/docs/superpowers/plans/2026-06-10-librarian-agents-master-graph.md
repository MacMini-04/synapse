# Per-Cluster Librarian Agents + Master Constellation Graph — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Built-in librarian worker threads (one per wiki) that drain the existing librarian queue, a live activity API, a "constellation" master-graph mode rendering every cluster with bridges and librarian-activity overlays, and cross-wiki note click-through.

**Architecture:** Backend follows the existing daemon-thread pattern (auto-wiring/sync): a `LibrarianWorkerManager` reconciles one `LibrarianWorker` thread per wiki; workers claim tasks from the existing `LibrarianQueue` and mutate notes through each wiki's `Indexer` under `ctx.sync_lock`. Activity is served by `GET /api/librarian/activity` (derived from the queue table + manager snapshot, so external agents visualize identically). Frontend adds a scope toggle on the Graph page; `SynapseGraph3D` gains a clustered layout (one Fibonacci sphere per wiki on a ring), wiki-colored nodes, cluster labels, and librarian focus/afterglow/mote effects driven by 2s polling.

**Tech Stack:** FastAPI + SQLite (server, pytest offline fakes), React + TypeScript + React Three Fiber (web), python-frontmatter, numpy.

**Spec:** `docs/superpowers/specs/2026-06-10-librarian-agents-master-graph-design.md`

**Repo note:** `~/projects/synapse` is tracked by the **home-directory git repo** (`/Users/huntmm04`); run git commands from anywhere inside it — paths in commits are `projects/synapse/...`.

**Run tests:** `cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q` (offline; uses FakeEmbeddings/FakeAnthropic from `tests/conftest.py`).

---

### Task 1: Config — worker settings

**Files:**
- Modify: `server/synapse/config.py:101-104` (LibrarianConfig)
- Modify: `server/config.example.yaml` (librarian section)
- Modify: `server/tests/conftest.py:139-150` (cfg fixture)
- Test: `server/tests/test_librarian_worker.py` (new file, first test)

- [ ] **Step 1: Write the failing test**

Create `server/tests/test_librarian_worker.py`:

```python
"""Built-in per-wiki librarian workers: execution, manager, activity endpoint."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import synapse.main as main
from synapse.config import SynapseConfig
from synapse.storage.repos import note_id_for
from synapse.wikis.librarian import LibrarianQueue, task_note_ids
from synapse.wikis.registry import WikiRegistry
from synapse.wikis.worker import (
    LibrarianWorker,
    LibrarianWorkerManager,
    upsert_section,
)

from .conftest import FakeEmbeddings

AUTH = {"Authorization": "Bearer change-me-local-token"}


def test_worker_config_defaults():
    c = SynapseConfig()
    assert c.librarian.workers_enabled is True
    assert c.librarian.worker_poll_seconds == 4.0
    assert c.librarian.worker_cooldown_seconds == 2.0
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_librarian_worker.py::test_worker_config_defaults -q`
Expected: FAIL (ImportError: no module `synapse.wikis.worker` / no `task_note_ids`). That's fine — the import errors prove the surface doesn't exist yet.

- [ ] **Step 3: Implement config fields**

In `server/synapse/config.py`, replace the `LibrarianConfig` class:

```python
class LibrarianConfig(BaseModel):
    enabled: bool = True
    # Claimed tasks older than this are handed out again on the next poll.
    claim_timeout_seconds: int = 600
    # Built-in worker threads (one librarian per wiki) drain the queue.
    workers_enabled: bool = True
    # Idle poll cadence and the pause between completed tasks.
    worker_poll_seconds: float = 4.0
    worker_cooldown_seconds: float = 2.0
```

In `server/config.example.yaml`, replace the `librarian:` block:

```yaml
librarian:
  enabled: true
  claim_timeout_seconds: 600
  workers_enabled: true       # built-in per-wiki librarian threads
  worker_poll_seconds: 4.0
  worker_cooldown_seconds: 2.0
```

In `server/tests/conftest.py` `cfg` fixture, add before `return c`:

```python
    c.librarian.workers_enabled = False  # API tests don't want background threads
    c.librarian.worker_poll_seconds = 0.05
    c.librarian.worker_cooldown_seconds = 0.0
```

- [ ] **Step 4: Stub the worker module so the import resolves** (full implementation lands in Task 3; the stub keeps this task's test green and honest)

Create `server/synapse/wikis/worker.py` with just module docstring + the names the test imports (they will be filled in Task 3 — define empty classes `LibrarianWorker`, `LibrarianWorkerManager` and function `upsert_section` raising `NotImplementedError`). Also add `task_note_ids` to `librarian.py` (Task 2 implements it for real — for now stub it there too if you want this test green first; otherwise do Tasks 1–3 then run).

**Simpler:** implement Tasks 1–3 back-to-back, then run the whole file. The config test alone can run as soon as the imports exist.

- [ ] **Step 5: Run test to verify it passes**

Run: `.venv/bin/pytest tests/test_librarian_worker.py::test_worker_config_defaults -q`
Expected: PASS

- [ ] **Step 6: Commit**

```bash
git add -A projects/synapse/server && git commit -m "feat(synapse): librarian worker config fields"
```

---

### Task 2: Queue helpers — `active()`, `recent()`, `task_note_ids()`

**Files:**
- Modify: `server/synapse/wikis/librarian.py`
- Test: `server/tests/test_librarian_worker.py`

- [ ] **Step 1: Write the failing tests** (append to `test_librarian_worker.py`)

```python
def test_task_note_ids():
    assert task_note_ids({"payload": {"note_id": "a"}}) == ["a"]
    assert task_note_ids({"payload": {"note_ids": ["a", "b"], "note_id": "a"}}) == ["a", "b"]
    assert task_note_ids({"payload": {}}) == []
    assert task_note_ids({}) == []


@pytest.fixture
def env(cfg):
    registry = WikiRegistry(cfg, FakeEmbeddings(), None)
    registry.load()
    queue = LibrarianQueue(registry.meta.conn, cfg.librarian.claim_timeout_seconds)
    yield SimpleNamespace(registry=registry, queue=queue, cfg=cfg)
    registry.stop_all()


def test_queue_active_and_recent(env):
    t = env.queue.enqueue("default", "tag", {"note_id": "n1"})
    assert env.queue.active() == [] and env.queue.recent() == []
    claimed = env.queue.claim_next(wiki_id="default", agent="x")
    assert [a["id"] for a in env.queue.active()] == [claimed["id"]]
    env.queue.complete(claimed["id"], result={})
    assert env.queue.active() == []
    assert [r["id"] for r in env.queue.recent()] == [t["id"]]
    assert env.queue.recent(window_seconds=0.0) == []
```

- [ ] **Step 2: Run to verify failure**

Run: `.venv/bin/pytest tests/test_librarian_worker.py -q -k "note_ids or active_and_recent"`
Expected: FAIL (AttributeError / ImportError)

- [ ] **Step 3: Implement** — append to `server/synapse/wikis/librarian.py` (inside `LibrarianQueue`):

```python
    def active(self) -> List[dict]:
        """Claimed, non-stale tasks — live librarian work for the dashboard."""
        cutoff = time.time() - self.claim_timeout
        rows = self.conn.execute(
            "SELECT * FROM librarian_queue WHERE status='claimed' AND claimed_at >= ? "
            "ORDER BY claimed_at",
            (cutoff,),
        ).fetchall()
        return [_row_to_task(r) for r in rows]

    def recent(self, window_seconds: float = 20.0) -> List[dict]:
        """Tasks completed in the last window — drives the fade-out afterglow."""
        cutoff = time.time() - window_seconds
        rows = self.conn.execute(
            "SELECT * FROM librarian_queue WHERE status IN ('done','failed') "
            "AND completed_at >= ? ORDER BY completed_at DESC LIMIT 100",
            (cutoff,),
        ).fetchall()
        return [_row_to_task(r) for r in rows]
```

And at module level (below `_row_to_task`):

```python
def task_note_ids(task: dict) -> List[str]:
    """Note ids a task touches (for graph highlighting)."""
    payload = task.get("payload") or {}
    ids: List[str] = []
    v = payload.get("note_id")
    if isinstance(v, str):
        ids.append(v)
    vs = payload.get("note_ids")
    if isinstance(vs, list):
        ids.extend(x for x in vs if isinstance(x, str) and x not in ids)
    return ids
```

Note: `recent(window_seconds=0.0)` must exclude rows completed "now" — `completed_at >= time.time()` is false a microsecond later; if flaky on fast machines use `window_seconds=-1.0` in the test instead.

- [ ] **Step 4: Run to verify pass**, then **commit**:

```bash
git add -A projects/synapse/server && git commit -m "feat(synapse): librarian queue active/recent helpers + task_note_ids"
```

---

### Task 3: `LibrarianBrain` + `LibrarianWorker` (summarize / tag / link)

**Files:**
- Create: `server/synapse/wikis/worker.py` (replaces Task 1 stub)
- Test: `server/tests/test_librarian_worker.py`

- [ ] **Step 1: Write the failing tests** (append):

```python
class FakeBrain:
    def summarize(self, title, text):
        return f"Summary of {title}."

    def suggest_tags(self, title, text):
        return ["alpha", "beta"]

    def filter_links(self, title, text, candidates):
        return [c["path"] for c in candidates]


def _write_note(ctx, rel, text):
    p = ctx.vault_root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    ctx.indexer.index_file(p)
    ctx.indexer.rebuild_edges()
    return note_id_for(rel)


def test_upsert_section_appends_and_replaces():
    body = "# T\n\nhello"
    out = upsert_section(body, "Summary", "First.")
    assert out.count("## Summary") == 1 and "First." in out
    out2 = upsert_section(out, "Summary", "Second.")
    assert out2.count("## Summary") == 1 and "Second." in out2 and "First." not in out2


def test_tag_task_updates_note(env):
    ctx = env.registry.default
    nid = _write_note(ctx, "plain.md", "# Plain\n\nNo tags here.")
    env.queue.enqueue("default", "tag", {"note_id": nid})
    worker = LibrarianWorker(ctx, env.queue, FakeBrain(), env.cfg)
    assert worker.run_once() is True
    note = ctx.repos.notes.get(nid)
    assert note.tags == ["alpha", "beta"]
    assert env.queue.list("default")[0]["status"] == "done"
    assert "alpha" in (ctx.vault_root / "plain.md").read_text()


def test_summarize_task_adds_summary_section(env):
    ctx = env.registry.default
    nid = _write_note(ctx, "doc.md", "# Doc\n\nLong reference text.")
    env.queue.enqueue("default", "summarize", {"note_id": nid})
    worker = LibrarianWorker(ctx, env.queue, FakeBrain(), env.cfg)
    assert worker.run_once() is True
    text = (ctx.vault_root / "doc.md").read_text()
    assert "## Summary" in text and "Summary of Doc." in text
    assert env.queue.list("default")[0]["status"] == "done"


def test_link_task_appends_related(env):
    ctx = env.registry.default
    a = _write_note(ctx, "a.md", "# Alpha\n\nquantum cheese physics dairy")
    _write_note(ctx, "b.md", "# Beta\n\nquantum cheese physics dairy")
    env.queue.enqueue("default", "link", {"note_id": a})
    worker = LibrarianWorker(ctx, env.queue, None, env.cfg)  # embeddings only
    assert worker.run_once() is True
    text = (ctx.vault_root / "a.md").read_text()
    assert "## Related" in text and "[[b]]" in text
    note = ctx.repos.notes.get(a)
    linked = {e.dst for e in ctx.repos.edges.for_note(a) if e.edge_type == "link" and e.src == a}
    assert note_id_for("b.md") in linked


def test_no_llm_worker_skips_llm_tasks(env):
    ctx = env.registry.default
    nid = _write_note(ctx, "x.md", "# X\n\nbody")
    env.queue.enqueue("default", "tag", {"note_id": nid})
    worker = LibrarianWorker(ctx, env.queue, None, env.cfg)
    assert worker.supported_types == ["link"]
    assert worker.run_once() is False
    assert env.queue.counts("default")["pending"] == 1


def test_failed_task_records_error(env):
    env.queue.enqueue("default", "tag", {"note_id": "missing"})
    worker = LibrarianWorker(env.registry.default, env.queue, FakeBrain(), env.cfg)
    assert worker.run_once() is True
    t = env.queue.list("default")[0]
    assert t["status"] == "failed" and "not found" in t["error"]


def test_worker_snapshot_shape(env):
    worker = LibrarianWorker(env.registry.default, env.queue, None, env.cfg)
    snap = worker.snapshot()
    assert snap == {"wiki_id": "default", "agent": "librarian:default", "state": "idle", "task": None}
```

The `vault` fixture in conftest pre-seeds notes; `_write_note` notes are additional. The link test relies on `FakeEmbeddings` (bag-of-words): near-identical bodies ⇒ cosine ≥ `edges.semantic_threshold` (0.78).

- [ ] **Step 2: Run to verify failure** — `.venv/bin/pytest tests/test_librarian_worker.py -q` → FAIL/ERROR on missing implementation.

- [ ] **Step 3: Implement `server/synapse/wikis/worker.py` in full:**

```python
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
            "tags": {"type": "array", "items": {"type": "string"},
                     "description": "2-5 short lowercase tags"}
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
            "paths": {"type": "array", "items": {"type": "string"},
                      "description": "vault-relative paths of candidates to keep"}
        },
        "required": ["paths"],
    },
}


class LibrarianBrain:
    """Tool-forced LLM calls for librarian tasks (mirrors the Ingestor)."""

    def __init__(self, client: Any, model: str, provider: str = "anthropic",
                 max_tokens: int = 1024) -> None:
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
        import json as _json

        resp = self.client.chat.completions.create(
            model=self.model,
            max_tokens=self.max_tokens,
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": user}],
            tools=[{"type": "function", "function": {
                "name": tool["name"], "description": tool["description"],
                "parameters": tool["input_schema"]}}],
            tool_choice={"type": "function", "function": {"name": tool["name"]}},
        )
        tc = resp.choices[0].message.tool_calls[0]
        return _json.loads(tc.function.arguments)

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
        tags = [re.sub(r"[^a-z0-9_\-/]", "", str(t).strip().lower().lstrip("#"))
                for t in out.get("tags", [])]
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
    return LibrarianBrain(client, cfg.llm.model, provider=cfg.llm.provider)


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
            } if task else None,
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
            keep = set(self.brain.filter_links(
                note.title or note.rel_path, note.content, candidates))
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
```

(`LibrarianWorkerManager` comes in Task 4 — same file; if you stubbed it in Task 1, leave the stub until then.)

- [ ] **Step 4: Run** `.venv/bin/pytest tests/test_librarian_worker.py -q` — manager tests still failing is fine; all Task-3 tests PASS.

- [ ] **Step 5: Commit**

```bash
git add -A projects/synapse/server && git commit -m "feat(synapse): LibrarianBrain + per-wiki LibrarianWorker (summarize/tag/link)"
```

---

### Task 4: `LibrarianWorkerManager` — thread per wiki, reconcile

**Files:**
- Modify: `server/synapse/wikis/worker.py` (append)
- Test: `server/tests/test_librarian_worker.py`

- [ ] **Step 1: Write the failing tests** (append):

```python
def test_manager_reconciles_wikis(env):
    mgr = LibrarianWorkerManager(env.registry, env.queue, env.cfg, brain=None)
    try:
        mgr.reconcile()
        assert set(mgr.workers) == set(env.registry.contexts)
        env.registry.create(None, "Side Project")
        mgr.reconcile()
        assert "side-project" in mgr.workers
        env.registry.delete("side-project")
        mgr.reconcile()
        assert "side-project" not in mgr.workers
        assert all(s["agent"].startswith("librarian:") for s in mgr.snapshot())
    finally:
        mgr.stop()


def test_manager_thread_processes_task(env):
    import time as _time

    ctx = env.registry.default
    a = _write_note(ctx, "m1.md", "# M1\n\nshared words everywhere")
    _write_note(ctx, "m2.md", "# M2\n\nshared words everywhere")
    env.queue.enqueue("default", "link", {"note_id": a})
    mgr = LibrarianWorkerManager(env.registry, env.queue, env.cfg, brain=None)
    try:
        mgr.start()
        deadline = _time.time() + 5.0
        while _time.time() < deadline:
            if env.queue.counts("default")["done"] >= 1:
                break
            _time.sleep(0.05)
        assert env.queue.counts("default")["done"] >= 1
    finally:
        mgr.stop()
```

- [ ] **Step 2: Run to verify failure** — `-k manager` → FAIL.

- [ ] **Step 3: Implement** — append to `worker.py`:

```python
# -------------------------------------------------------------------- manager
class LibrarianWorkerManager:
    """Owns one LibrarianWorker thread per wiki; reconciles with the registry."""

    def __init__(self, registry, queue, cfg,
                 brain: Optional[LibrarianBrain] = None) -> None:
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
            target=self._loop, args=(worker,), daemon=True,
            name=f"librarian-{ctx.id}",
        ).start()

    def _loop(self, worker: LibrarianWorker) -> None:
        poll = max(0.05, self.cfg.librarian.worker_poll_seconds)
        cooldown = max(0.0, self.cfg.librarian.worker_cooldown_seconds)
        while not self._stop.is_set() and self.workers.get(worker.ctx.id) is worker:
            try:
                worked = worker.run_once()
            except Exception:  # noqa: BLE001
                log.exception("librarian[%s]: loop error", worker.ctx.id)
                worked = False
            self._stop.wait(cooldown if worked else poll)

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
```

- [ ] **Step 4: Run** `-k manager` → PASS. Run full file → all PASS.

- [ ] **Step 5: Commit**

```bash
git add -A projects/synapse/server && git commit -m "feat(synapse): LibrarianWorkerManager — one librarian thread per wiki"
```

---

### Task 5: Activity endpoint + lifespan wiring

**Files:**
- Modify: `server/synapse/api/librarian_routes.py` (new route)
- Modify: `server/synapse/main.py` (lifespan: start/stop manager; `app.state.librarian_manager`)
- Test: `server/tests/test_librarian_worker.py`

- [ ] **Step 1: Write the failing tests** (append):

```python
@pytest.fixture
def client(cfg, monkeypatch):
    monkeypatch.setattr(main, "get_provider", lambda _c: FakeEmbeddings())
    monkeypatch.setattr(main, "_build_ingestor", lambda _c: None)
    app = main.create_app(cfg)
    with TestClient(app) as c:
        yield c


def test_activity_endpoint_active_and_recent(client):
    r = client.post("/api/librarian/tasks", headers=AUTH,
                    json={"task_type": "tag", "payload": {"note_id": "n1"}})
    assert r.status_code == 201
    a = client.get("/api/librarian/activity", headers=AUTH).json()
    assert a["active"] == [] and a["recent"] == [] and a["workers"] == []

    claimed = client.get("/api/librarian/tasks?agent=ext", headers=AUTH).json()["task"]
    a = client.get("/api/librarian/activity", headers=AUTH).json()
    assert [t["task_id"] for t in a["active"]] == [claimed["id"]]
    assert a["active"][0]["note_ids"] == ["n1"]
    assert a["active"][0]["agent"] == "ext"

    client.post(f"/api/librarian/complete/{claimed['id']}", headers=AUTH,
                json={"result": {}})
    a = client.get("/api/librarian/activity", headers=AUTH).json()
    assert a["active"] == []
    assert [t["task_id"] for t in a["recent"]] == [claimed["id"]]
    assert a["recent"][0]["status"] == "done"


def test_activity_when_librarian_disabled(cfg, monkeypatch):
    cfg.librarian.enabled = False
    monkeypatch.setattr(main, "get_provider", lambda _c: FakeEmbeddings())
    monkeypatch.setattr(main, "_build_ingestor", lambda _c: None)
    with TestClient(main.create_app(cfg)) as c:
        a = c.get("/api/librarian/activity", headers=AUTH).json()
        assert a == {"workers": [], "active": [], "recent": []}


def test_workers_start_via_lifespan(cfg, monkeypatch):
    cfg.librarian.workers_enabled = True
    monkeypatch.setattr(main, "get_provider", lambda _c: FakeEmbeddings())
    monkeypatch.setattr(main, "_build_ingestor", lambda _c: None)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    app = main.create_app(cfg)
    with TestClient(app) as c:
        a = c.get("/api/librarian/activity", headers=AUTH).json()
        assert [w["wiki_id"] for w in a["workers"]] == ["default"]
        assert a["workers"][0]["agent"] == "librarian:default"
```

- [ ] **Step 2: Run to verify failure** — `-k activity or lifespan` → FAIL (404 on /activity).

- [ ] **Step 3: Implement the route** — append to `librarian_routes.py` (add `import time` is NOT needed; queue handles cutoffs):

```python
@router.get("/activity")
def activity(request: Request) -> dict:
    """Live librarian work: per-wiki worker states + claimed/recent tasks."""
    from ..wikis.librarian import task_note_ids

    q = getattr(request.app.state, "librarian", None)
    if q is None:
        return {"workers": [], "active": [], "recent": []}
    mgr = getattr(request.app.state, "librarian_manager", None)
    active = [
        {
            "task_id": t["id"], "wiki_id": t["wiki_id"], "task_type": t["task_type"],
            "agent": t["claimed_by"], "note_ids": task_note_ids(t),
            "claimed_at": t["claimed_at"],
        }
        for t in q.active()
    ]
    recent = [
        {
            "task_id": t["id"], "wiki_id": t["wiki_id"], "task_type": t["task_type"],
            "note_ids": task_note_ids(t), "status": t["status"],
            "completed_at": t["completed_at"],
        }
        for t in q.recent()
    ]
    return {"workers": mgr.snapshot() if mgr else [], "active": active, "recent": recent}
```

- [ ] **Step 4: Wire the lifespan** — in `server/synapse/main.py` `_make_lifespan`, after the `app.state.sync_state = sync_state` line insert:

```python
        # Built-in librarian workers: one thread per wiki cluster.
        librarian_manager = None
        try:
            if deps.librarian is not None and cfg.librarian.workers_enabled:
                from .wikis.worker import LibrarianWorkerManager, build_brain

                librarian_manager = LibrarianWorkerManager(
                    deps.registry, deps.librarian, cfg, brain=build_brain(cfg)
                )
                librarian_manager.start()
        except Exception:  # noqa: BLE001
            log.exception("librarian workers start failed")
        app.state.librarian_manager = librarian_manager
```

And in the `finally:` block, before `deps.registry.stop_all()`:

```python
            if librarian_manager is not None:
                librarian_manager.stop()
```

- [ ] **Step 5: Run the whole backend suite** — `.venv/bin/pytest -q` → ALL PASS (existing 25 + new).

- [ ] **Step 6: Commit**

```bash
git add -A projects/synapse/server && git commit -m "feat(synapse): /api/librarian/activity + lifespan-managed workers"
```

---

### Task 6: Frontend API client — activity types, wiki-aware `note()`

**Files:**
- Modify: `web/src/lib/api.ts`

- [ ] **Step 1: Add types** after the `LibrarianQueue` interface (~line 102):

```ts
export interface LibrarianWorkerInfo {
  wiki_id: string;
  agent: string;
  state: 'idle' | 'working';
  task: { id: string; task_type: string; note_ids: string[]; claimed_at: number } | null;
}
export interface LibrarianActiveTask {
  task_id: string; wiki_id: string; task_type: string; agent: string;
  note_ids: string[]; claimed_at: number;
}
export interface LibrarianRecentTask {
  task_id: string; wiki_id: string; task_type: string;
  note_ids: string[]; status: 'done' | 'failed'; completed_at: number;
}
export interface LibrarianActivity {
  workers: LibrarianWorkerInfo[];
  active: LibrarianActiveTask[];
  recent: LibrarianRecentTask[];
}
```

- [ ] **Step 2: Update API object** — replace the `note:` entry and add `librarianActivity` next to `librarianQueue`:

```ts
  note: (id: string, wiki?: string) =>
    api.get<Note>(`/api/notes/${id}`, wiki ? { params: { wiki } } : undefined).then((r) => r.data),
```

```ts
  librarianActivity: () =>
    api.get<LibrarianActivity>('/api/librarian/activity').then((r) => r.data),
```

(The axios interceptor only injects `?wiki=` when `params.wiki == null`, and `/api/librarian` is WIKI_EXEMPT — both behaviors are what we want.)

- [ ] **Step 3: Typecheck** — `cd /Users/huntmm04/projects/synapse/web && npx tsc --noEmit` → clean.

- [ ] **Step 4: Commit**

```bash
git add -A projects/synapse/web && git commit -m "feat(synapse-web): librarian activity API client + wiki-aware note fetch"
```

---

### Task 7: `SynapseGraph3D` — clustered layout, wiki colors, bridge edges

**Files:**
- Modify: `web/src/components/SynapseGraph3D.tsx`

- [ ] **Step 1: Parametrize `fibonacciSphere` and fix the N=1 NaN**

Replace the existing `fibonacciSphere` (lines 11–31) with:

```ts
function fibonacciSphere(nodes: GraphNode[], R = 22) {
  const pos: Record<string, THREE.Vector3> = {};
  const N = nodes.length;
  const phi = Math.PI * (3 - Math.sqrt(5)); // golden angle

  for (let i = 0; i < N; i++) {
    const y = N === 1 ? 0 : 1 - (i / (N - 1)) * 2;
    const radius = Math.sqrt(Math.max(0, 1 - y * y));
    const theta = phi * i;
    const x = Math.cos(theta) * radius;
    const z = Math.sin(theta) * radius;
    const jitter = 0.08;
    pos[nodes[i].id] = new THREE.Vector3(
      (x + (Math.random() - 0.5) * jitter) * R,
      (y + (Math.random() - 0.5) * jitter) * R,
      (z + (Math.random() - 0.5) * jitter) * R,
    );
  }
  return pos;
}
```

- [ ] **Step 2: Add the cluster layout + shared layout builder** (below `fibonacciSphere`):

```ts
export interface ClusterPlacement { id: string; center: THREE.Vector3; radius: number; count: number }
export interface GraphLayout { pos: Record<string, THREE.Vector3>; clusters: ClusterPlacement[]; sceneRadius: number }

function buildLayout(data: GraphData, clustered: boolean): GraphLayout {
  if (!clustered) {
    return { pos: fibonacciSphere(data.nodes, 22), clusters: [], sceneRadius: 22 };
  }
  const groups = new Map<string, GraphNode[]>();
  for (const n of data.nodes) {
    const gid = n.wiki || 'default';
    const arr = groups.get(gid);
    if (arr) arr.push(n);
    else groups.set(gid, [n]);
  }
  const K = groups.size;
  const radii = new Map<string, number>();
  let maxR = 0;
  groups.forEach((ns, gid) => {
    const r = Math.min(16, 6 + Math.sqrt(ns.length) * 1.8);
    radii.set(gid, r);
    maxR = Math.max(maxR, r);
  });
  const ringR = K <= 1 ? 0 : Math.max(maxR * 2.2, (K * maxR * 2.4) / (2 * Math.PI));
  const pos: Record<string, THREE.Vector3> = {};
  const clusters: ClusterPlacement[] = [];
  let gi = 0;
  groups.forEach((ns, gid) => {
    const ang = (gi / Math.max(1, K)) * Math.PI * 2;
    const center = new THREE.Vector3(
      Math.cos(ang) * ringR,
      (gi % 2 === 0 ? 1 : -1) * maxR * 0.3,
      Math.sin(ang) * ringR,
    );
    const sub = fibonacciSphere(ns, radii.get(gid)!);
    for (const n of ns) pos[n.id] = sub[n.id].add(center);
    clusters.push({ id: gid, center, radius: radii.get(gid)!, count: ns.length });
    gi += 1;
  });
  return { pos, clusters, sceneRadius: ringR + maxR };
}
```

- [ ] **Step 3: Bridge edge color** — add to `C`: `bridge: new THREE.Color('#ffd96e'),` and a case in `edgeColor`: `case 'bridge': return C.bridge;`

- [ ] **Step 4: Lift the layout out of `GraphScene`**

- `GraphScene` props gain `layout: GraphLayout` (and stop computing `layout` internally — delete the `const layout = useMemo(... fibonacciSphere ...)` line; add `const pos = layout.pos;` and replace every `layout[` with `pos[`).
- In the default export, compute layout + camera scale and pass everything down:

```ts
export default function SynapseGraph3D({
  data, activations, onSelect, clustered = false,
  wikiColors, clusterMeta, librarianFocus, librarianRecent,
}: {
  data: GraphData;
  activations?: Record<string, number>;
  onSelect?: (id: string) => void;
  clustered?: boolean;
  wikiColors?: Record<string, string>;
  clusterMeta?: Record<string, { name: string; color: string; status?: string }>;
  librarianFocus?: Record<string, number>;
  librarianRecent?: Record<string, number>;
}) {
  const layout = useMemo(() => buildLayout(data, clustered), [data, clustered]);
  const camDist = Math.max(40, layout.sceneRadius * 2.3);
  return (
    <div className="graph-wrap" style={{ width: '100%', height: '100%' }}>
      <div className="graph" style={{ width: '100%', height: '100%' }}>
        <Canvas
          camera={{ position: [0, layout.sceneRadius * 0.35, camDist], fov: 50, near: 0.1, far: Math.max(200, camDist * 3) }}
          gl={{ antialias: true, alpha: true }}
          style={{ background: 'transparent' }}
        >
          <color attach="background" args={['#07080a']} />
          <fog attach="fog" args={['#07080a', camDist * 1.25, camDist * 2.75]} />
          <ambientLight intensity={0.6} />
          <pointLight position={[10, 10, 10]} intensity={0.8} color="#d4a843" />
          <pointLight position={[-10, -8, -6]} intensity={0.5} color="#3dbaaa" />
          <GraphScene
            data={data}
            layout={layout}
            activations={activations}
            onSelect={onSelect}
            wikiColors={wikiColors}
            clusterMeta={clusterMeta}
            librarianFocus={librarianFocus}
            librarianRecent={librarianRecent}
          />
          <OrbitControls
            enablePan enableZoom enableRotate autoRotate={false}
            minDistance={15} maxDistance={Math.max(80, camDist * 1.6)}
            dampingFactor={0.06} enableDamping
          />
          <EffectComposer>
            <Bloom intensity={0.5} luminanceThreshold={0.2} luminanceSmoothing={0.65} mipmapBlur />
          </EffectComposer>
        </Canvas>
      </div>
    </div>
  );
}
```

Also pass a wider star field: `<PointsField count={600} spread={Math.max(60, layout.sceneRadius * 2.7)} reducedMotion={reducedMotion} />` and update `PointsField` to accept `spread = 60` and use it instead of the literal `60`.

- [ ] **Step 5: Wiki-colored nodes** — inside `GraphScene` add:

```ts
const baseColors = useMemo(
  () => data.nodes.map((n) => {
    if (wikiColors && n.wiki && wikiColors[n.wiki]) {
      const c = new THREE.Color(wikiColors[n.wiki]);
      if (n.kind === 'reference') c.lerp(new THREE.Color('#ffffff'), 0.3);
      return c;
    }
    return n.kind === 'reference' ? C.ref : C.note;
  }),
  [data.nodes, wikiColors],
);
```

In the frame loop replace `dummyColor.copy(n.kind === 'reference' ? C.ref : C.note);` with `dummyColor.copy(baseColors[i]);`

- [ ] **Step 6: Cluster name labels** — in `GraphScene`'s returned `<group>`, after the instancedMesh block add:

```tsx
{layout.clusters.length > 1 && layout.clusters.map((cl) => {
  const meta = clusterMeta?.[cl.id];
  return (
    <Html
      key={`cl-${cl.id}`}
      position={[cl.center.x, cl.center.y + cl.radius + 2.4, cl.center.z]}
      center
      style={{ pointerEvents: 'none' }}
      zIndexRange={[30, 5]}
    >
      <div style={{ textAlign: 'center', whiteSpace: 'nowrap' }}>
        <div style={{
          fontFamily: "var(--font-mono, 'JetBrains Mono', monospace)",
          fontSize: 11, letterSpacing: '0.16em', textTransform: 'uppercase',
          color: meta?.color || '#7a8290', textShadow: '0 0 12px rgba(0,0,0,0.9)',
        }}>
          {meta?.name || cl.id}
        </div>
        {meta?.status && (
          <div style={{
            fontFamily: "var(--font-mono, 'JetBrains Mono', monospace)",
            fontSize: 10, color: '#ffd96e', marginTop: 2, opacity: 0.9,
          }}>
            ✦ {meta.status}
          </div>
        )}
      </div>
    </Html>
  );
})}
```

- [ ] **Step 7: Typecheck** — `npx tsc --noEmit` → clean. The graph page must still compile (Graph.tsx passes no new props yet — they're all optional).

- [ ] **Step 8: Commit**

```bash
git add -A projects/synapse/web && git commit -m "feat(synapse-web): constellation layout, wiki colors, bridges, cluster labels"
```

---

### Task 8: `SynapseGraph3D` — librarian focus, afterglow, orbiting mote

**Files:**
- Modify: `web/src/components/SynapseGraph3D.tsx`

- [ ] **Step 1: Index the focus/recent props** — in `GraphScene`:

```ts
const focusIdx = useMemo(() => {
  const m = new Map<number, number>();
  if (librarianFocus) {
    for (const [nid, t0] of Object.entries(librarianFocus)) {
      const i = topo.index.get(nid);
      if (i !== undefined) m.set(i, t0);
    }
  }
  return m;
}, [librarianFocus, topo]);

const recentIdx = useMemo(() => {
  const m = new Map<number, number>();
  if (librarianRecent) {
    for (const [nid, t0] of Object.entries(librarianRecent)) {
      const i = topo.index.get(nid);
      if (i !== undefined) m.set(i, t0);
    }
  }
  return m;
}, [librarianRecent, topo]);
```

- [ ] **Step 2: Color + scale + halo in the frame loop**

In the non-firing color branch (after the heartbeat line), add:

```ts
const lf = focusIdx.get(i);
if (lf !== undefined) {
  // librarian at work: warm pulsing emphasis
  dummyColor.lerp(C.fire, 0.5 + 0.25 * Math.sin(time * 3.2 + i));
} else {
  const rf = recentIdx.get(i);
  if (rf !== undefined) {
    const fade = Math.max(0, 1 - (Date.now() - rf) / 8000);
    if (fade > 0) dummyColor.lerp(C.gold, 0.45 * fade);
  }
}
```

In the scale section, inside the `else if (!firing)` branch add after the pulse line:

```ts
if (focusIdx.has(i)) s *= 1.28 + 0.07 * Math.sin(time * 3.2 + i);
```

In the halo section, add a branch BEFORE `else if (isHi && !firing)`:

```ts
} else if (!firing && focusIdx.has(i)) {
  const ringS = baseS * (2.5 + 0.35 * Math.sin(time * 2.6 + i));
  halo.scale.set(ringS, ringS, ringS);
  haloMat.opacity = 0.5 + 0.15 * Math.sin(time * 3.2 + i);
  halo.visible = true;
```

- [ ] **Step 3: Orbiting mote component** (top level of the file, near `PointsField`):

```tsx
function LibrarianMote({ center }: { center: THREE.Vector3 }) {
  const ref = useRef<THREE.Mesh>(null);
  const phase = useMemo(() => Math.random() * Math.PI * 2, []);
  useFrame(({ clock }) => {
    if (!ref.current) return;
    const t = clock.elapsedTime * 2.2 + phase;
    ref.current.position.set(
      center.x + Math.cos(t) * 1.5,
      center.y + Math.sin(t * 1.7) * 0.6,
      center.z + Math.sin(t) * 1.5,
    );
  });
  return (
    <mesh ref={ref}>
      <sphereGeometry args={[0.22, 12, 12]} />
      <meshBasicMaterial
        color="#ffd96e" transparent opacity={0.95}
        blending={THREE.AdditiveBlending} depthWrite={false}
      />
    </mesh>
  );
}
```

Render inside `GraphScene`'s `<group>` (after the halos block):

```tsx
{Array.from(focusIdx.keys()).map((i) => {
  const n = data.nodes[i];
  const p = n ? pos[n.id] : undefined;
  return p ? <LibrarianMote key={`mote-${n.id}`} center={p} /> : null;
})}
```

- [ ] **Step 4: Typecheck + commit**

```bash
cd /Users/huntmm04/projects/synapse/web && npx tsc --noEmit
git add -A projects/synapse/web && git commit -m "feat(synapse-web): librarian focus halo, afterglow, orbiting mote"
```

---

### Task 9: Graph page — scope toggle, activity wiring, cross-wiki open

**Files:**
- Modify: `web/src/pages/Graph.tsx` (full rewrite below)
- Modify: `web/src/index.css` (toggle + chip styles)

- [ ] **Step 1: Rewrite `web/src/pages/Graph.tsx`:**

```tsx
import { useMemo, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { API, type LibrarianActivity, type Wiki } from '../lib/api';
import { useWiki } from '../lib/wiki';
import SynapseGraph3D from '../components/SynapseGraph3D';
import { GraphSkeleton } from '../components/Skeletons';

const SCOPE_KEY = 'synapse_graph_scope';
type Scope = 'cluster' | 'constellation';

function getStoredScope(): Scope {
  try {
    return localStorage.getItem(SCOPE_KEY) === 'constellation' ? 'constellation' : 'cluster';
  } catch {
    return 'cluster';
  }
}

const VERBS: Record<string, string> = {
  summarize: 'summarizing', tag: 'tagging', link: 'linking',
  ingest: 'ingesting', digest: 'digesting',
};

function deriveActivity(
  activity: LibrarianActivity | undefined,
  constellation: boolean,
  wiki: string,
  seen: Map<string, number>,
  wikis?: Wiki[],
) {
  const focus: Record<string, number> = {};
  const recent: Record<string, number> = {};
  const statusByWiki: Record<string, string> = {};
  let chip: string | null = null;
  if (!activity) return { focus, recent, statusByWiki, chip };
  const toNode = (w: string, n: string) => (constellation ? `${w}:${n}` : n);
  for (const t of activity.active) {
    statusByWiki[t.wiki_id] = `${VERBS[t.task_type] || t.task_type}…`;
    if (!constellation && t.wiki_id !== wiki) continue;
    for (const nid of t.note_ids) focus[toNode(t.wiki_id, nid)] = t.claimed_at;
    if (!chip) {
      const wName = wikis?.find((w) => w.id === t.wiki_id)?.name || t.wiki_id;
      chip = `librarian ${VERBS[t.task_type] || t.task_type} in ${wName}`;
    }
  }
  const now = Date.now();
  for (const t of activity.recent) {
    if (!constellation && t.wiki_id !== wiki) continue;
    if (!seen.has(t.task_id)) seen.set(t.task_id, now);
    const t0 = seen.get(t.task_id)!;
    if (now - t0 > 9000) continue;
    for (const nid of t.note_ids) recent[toNode(t.wiki_id, nid)] = t0;
  }
  if (seen.size > 500) seen.clear();
  return { focus, recent, statusByWiki, chip };
}

export default function GraphPage() {
  const navigate = useNavigate();
  const wiki = useWiki();
  const [scope, setScopeState] = useState<Scope>(getStoredScope);
  const constellation = scope === 'constellation';
  const setScope = (s: Scope) => {
    setScopeState(s);
    try { localStorage.setItem(SCOPE_KEY, s); } catch { /* private mode */ }
  };

  const { data, isLoading } = useQuery({
    queryKey: ['graph', scope, constellation ? '__all__' : wiki],
    queryFn: () => API.graph(constellation ? '__all__' : undefined),
    refetchInterval: 8000,
  });
  const { data: wikis } = useQuery({ queryKey: ['wikis'], queryFn: API.wikis, refetchInterval: 12000 });
  const { data: activity } = useQuery({
    queryKey: ['librarian-activity'],
    queryFn: API.librarianActivity,
    refetchInterval: 2000,
  });

  const seenRecent = useRef(new Map<string, number>());
  const { focus, recent, statusByWiki, chip } = useMemo(
    () => deriveActivity(activity, constellation, wiki, seenRecent.current, wikis),
    [activity, constellation, wiki, wikis],
  );

  const wikiColors = useMemo(() => {
    const m: Record<string, string> = {};
    wikis?.forEach((w) => { m[w.id] = w.color; });
    return m;
  }, [wikis]);

  const clusterMeta = useMemo(() => {
    const m: Record<string, { name: string; color: string; status?: string }> = {};
    wikis?.forEach((w) => { m[w.id] = { name: w.name, color: w.color, status: statusByWiki[w.id] }; });
    return m;
  }, [wikis, statusByWiki]);

  const handleSelect = (id: string) => {
    if (constellation) {
      const n = data?.nodes.find((nn) => nn.id === id);
      if (n?.note_id && n.wiki) navigate(`/note/${n.note_id}?wiki=${encodeURIComponent(n.wiki)}`);
    } else {
      navigate(`/note/${id}`);
    }
  };

  return (
    <div className="col" style={{ height: '100%' }}>
      <div className="row graph-head" style={{ alignItems: 'flex-end', justifyContent: 'space-between', flexShrink: 0 }}>
        <div className="hero rise" style={{ animationDelay: '0.05s' }}>
          {constellation ? <>the constellation, <em>every cluster</em></> : <>the network, <em>at rest</em></>}
        </div>
        <div className="row rise" style={{ alignItems: 'center', gap: 12, animationDelay: '0.15s' }}>
          {chip && (
            <span className="librarian-chip" title="a librarian is working">
              <i className="pulse-dot" /> {chip}
            </span>
          )}
          <div className="scope-toggle" role="tablist" aria-label="graph scope">
            <button role="tab" aria-selected={!constellation} className={!constellation ? 'on' : ''} onClick={() => setScope('cluster')}>
              cluster
            </button>
            <button role="tab" aria-selected={constellation} className={constellation ? 'on' : ''} onClick={() => setScope('constellation')}>
              constellation
            </button>
          </div>
          <div className="legend">
            {constellation ? (
              <>
                <span><i className="dot" style={{ background: '#c9d0d8', boxShadow: '0 0 0 1.5px #7a8290' }} /> neuron</span>
                <span><i className="bar" style={{ borderColor: '#ffd96e', borderTopWidth: 3 }} /> bridge</span>
                <span><i className="dot" style={{ background: '#ffd96e', boxShadow: '0 0 6px #ffd96e' }} /> librarian</span>
              </>
            ) : (
              <>
                <span><i className="dot" style={{ background: '#c9d0d8', boxShadow: '0 0 0 1.5px #7a8290' }} /> neuron</span>
                <span><i className="dot" style={{ background: '#9b7fd4', boxShadow: '0 0 0 1.5px #7b62b0', borderRadius: 3 }} /> reference</span>
                <span><i className="bar" style={{ borderColor: '#3a4452' }} /> link</span>
                <span><i className="bar" style={{ borderColor: '#3dbaaa', borderTopStyle: 'dashed' }} /> tag</span>
                <span><i className="bar" style={{ borderColor: '#6a7a5a' }} /> semantic</span>
                <span><i className="bar" style={{ borderColor: '#d4a843', borderTopWidth: 3 }} /> learned</span>
              </>
            )}
          </div>
        </div>
      </div>
      {isLoading || !data ? (
        <div className="rise graph-stage" style={{ flex: 1, minHeight: 0, animationDelay: '0.15s' }}>
          <GraphSkeleton label={constellation ? 'charting the constellation…' : 'calibrating the instrument…'} />
        </div>
      ) : (
        <div className="rise graph-stage" style={{ flex: 1, minHeight: 0, animationDelay: '0.25s' }}>
          <SynapseGraph3D
            key={scope}
            data={data}
            onSelect={handleSelect}
            clustered={constellation}
            wikiColors={constellation ? wikiColors : undefined}
            clusterMeta={constellation ? clusterMeta : undefined}
            librarianFocus={focus}
            librarianRecent={recent}
          />
        </div>
      )}
    </div>
  );
}
```

- [ ] **Step 2: Styles** — append to `web/src/index.css`:

```css
/* graph scope toggle + librarian chip */
.scope-toggle { display: inline-flex; gap: 2px; padding: 3px; border: 1px solid var(--border); border-radius: 8px; background: var(--panel); }
.scope-toggle button { font-family: var(--font-mono); font-size: 11px; letter-spacing: 0.08em; text-transform: uppercase; padding: 4px 10px; border: 0; border-radius: 6px; background: transparent; color: var(--muted); cursor: pointer; transition: color 0.2s ease, background 0.2s ease; }
.scope-toggle button.on { background: rgba(212, 168, 67, 0.14); color: var(--gold); }
.librarian-chip { display: inline-flex; align-items: center; gap: 7px; font-family: var(--font-mono); font-size: 11px; letter-spacing: 0.04em; color: var(--gold); border: 1px solid rgba(212, 168, 67, 0.35); padding: 4px 11px; border-radius: 999px; background: rgba(212, 168, 67, 0.08); white-space: nowrap; }
.librarian-chip .pulse-dot { width: 6px; height: 6px; border-radius: 50%; background: var(--fire); animation: chipPulse 1.6s ease-in-out infinite; }
@keyframes chipPulse { 0%, 100% { opacity: 0.4; transform: scale(0.85); } 50% { opacity: 1; transform: scale(1.15); } }
```

- [ ] **Step 3: Typecheck + commit**

```bash
cd /Users/huntmm04/projects/synapse/web && npx tsc --noEmit
git add -A projects/synapse/web && git commit -m "feat(synapse-web): constellation scope toggle, librarian chip, cross-wiki open"
```

---

### Task 10: Note page — `?wiki=` param; Settings — librarian roster

**Files:**
- Modify: `web/src/pages/Note.tsx`
- Modify: `web/src/pages/Settings.tsx` (librarian card, ~line 290+)

- [ ] **Step 1: Note.tsx** — change the imports/query (lines 1, 99–102):

```tsx
import { useParams, useNavigate, useSearchParams } from 'react-router-dom';
```

```tsx
export default function NotePage() {
  const { id } = useParams<{ id: string }>();
  const [search] = useSearchParams();
  const wikiParam = search.get('wiki') || undefined;
  const navigate = useNavigate();
  const { data: note, isLoading } = useQuery({
    queryKey: ['note', id, wikiParam],
    queryFn: () => API.note(id!, wikiParam),
    enabled: !!id,
  });
```

And in the header pills (`<div className="controls">`), first child:

```tsx
{wikiParam && <span className="pill" style={{ color: 'var(--teal)' }}>{wikiParam}</span>}
```

- [ ] **Step 2: Settings.tsx** — in the librarian card (find the `librarian-queue` query around line 295), add an activity query next to it:

```tsx
const { data: librarianActivity } = useQuery({
  queryKey: ['librarian-activity'],
  queryFn: API.librarianActivity,
  refetchInterval: 4000,
});
```

Then inside the librarian card's JSX, after the queue counts row, insert:

```tsx
{librarianActivity && librarianActivity.workers.length > 0 && (
  <div style={{ marginTop: 12 }}>
    <div className="mono muted" style={{ fontSize: 10, textTransform: 'uppercase', letterSpacing: '0.1em', marginBottom: 6 }}>
      librarians
    </div>
    {librarianActivity.workers.map((w) => (
      <div key={w.wiki_id} className="row" style={{ alignItems: 'center', gap: 8, padding: '4px 0' }}>
        <span style={{
          width: 7, height: 7, borderRadius: '50%',
          background: w.state === 'working' ? 'var(--gold)' : 'var(--muted)',
          boxShadow: w.state === 'working' ? '0 0 8px var(--gold)' : 'none',
        }} />
        <span className="mono" style={{ fontSize: 12 }}>{w.wiki_id}</span>
        <span className="mono muted" style={{ fontSize: 11 }}>
          {w.state === 'working' && w.task ? `${w.task.task_type}…` : 'idle'}
        </span>
      </div>
    ))}
  </div>
)}
```

(Adjust placement to the actual card structure when editing; keep the existing copy-curl examples block untouched.)

- [ ] **Step 3: Typecheck + commit**

```bash
cd /Users/huntmm04/projects/synapse/web && npx tsc --noEmit
git add -A projects/synapse/web && git commit -m "feat(synapse-web): cross-wiki note page + librarian roster in settings"
```

---

### Task 11: Full verification — tests, build, live E2E

**Files:** none (verification only)

- [ ] **Step 1: Backend suite** — `cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q` → all pass.
- [ ] **Step 2: Frontend** — `cd /Users/huntmm04/projects/synapse/web && npx tsc --noEmit && npm run build` → clean.
- [ ] **Step 3: Restart the backend** so the new code serves:
  - Find it: `lsof -nP -iTCP:8765 -sTCP:LISTEN` → note PID; `ps -p <PID> -o command=` to capture how it was launched (expected: `server/.venv/bin/synapse --config …`).
  - Kill it, relaunch the same way in the background, confirm `curl -s -H "Authorization: Bearer change-me-local-token" localhost:8765/api/librarian/activity` returns workers for every wiki.
- [ ] **Step 4: Live E2E with Playwright** against `http://localhost:5174/graph`:
  1. Toggle to **constellation** → screenshot: every wiki rendered as its own sphere with name label; bridges visible if any.
  2. Enqueue a task (`POST /api/librarian/tasks` with a real `note_id` payload for a tag/summarize/link) → within ~6s the focus halo + chip appear; screenshot.
  3. Wait for completion → afterglow fades; queue shows `done`.
  4. Click a node in a non-default wiki → pinned card → `open ↗` → note page loads with `?wiki=` and shows the wiki pill.
- [ ] **Step 5: Commit anything outstanding; update memory file** `project_synapse.md` with the new subsystem.
