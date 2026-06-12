# Cluster Sources, HTTP-Only Librarian, Indexes & Master Wiki — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Clusters formed from a GitHub repo, S3 bucket, or local path live-sync their raw files as references; an HTTP-only librarian queue lets external agents claim extraction/curation jobs and post typed results the server applies; every cluster gets a server-generated index note (the glowing orb), a reserved master wiki at the constellation center catalogs everything, a persistent events table feeds a live activity panel, and recall gains source-document provenance, lateral inhibition, constellation escalation, and replay consolidation.

**Architecture:** Extends the existing wiki/sync machinery (approach 1 of the spec): source-mode sync reconciles raw files against a per-wiki manifest and enqueues `extract` jobs; built-in LLM workers are deleted and replaced by a server-side typed apply layer behind `POST /api/librarian/complete`; index/master-index notes are deterministic two-region markdown regenerated on change; events live in the shared meta DB. Spec: `docs/superpowers/specs/2026-06-12-cluster-sources-http-librarian-design.md`.

**Tech Stack:** Python 3 / FastAPI / FastMCP / Pydantic v2 / SQLite (+sqlite-vec) / sentence-transformers (offline tests via FakeEmbeddings); React + TypeScript + Vite + React-Three-Fiber on the web side.

**Phases (tasks are globally numbered and strictly sequential):**

| Phase | Tasks | Delivers |
|---|---|---|
| 1 — Foundations | 1–4 | events table + EventLog + kv store, all new config sections, registry/sync event emission, `GET /api/events` |
| 2 — HTTP-only librarian | 5–11 | worker deletion, `results.py` typed apply layer (summarize/tag/link/extract), complete-route 422 semantics, `wait` long-poll, `/api/librarian/help`, no-LLM upload fallback |
| 3 — Source-mode sync | 12–16 | `source_files` manifest, filters (.gitignore/globs/caps), `reconcile_source`, SyncSpec `mode`/`include`/`exclude`, sync-loop integration (pull-only) |
| 4 — Indexes & master | 17–22 | two-region index notes, enrichment merge, master wiki + structural bridges, master index w/ rollups, bridge/digest/curate handlers, master job scheduler + events pruning |
| 5 — Recall | 23–26 | `sources[]` provenance + markdown Sources lines + MCP parity, lateral inhibition, `constellation.py` + scope escalation, replay consolidation |
| 6 — Web UI + polish | 27–31 | ActivityPanel + event-keyed glow, index/master orbs, recall source chips + scope badge, Settings source-mode + agent-contract card, README/final verification |

**Conventions:** run tests with `cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest`; web build check with `cd /Users/huntmm04/projects/synapse/web && npm run build`. The git repo root is the home directory (`/Users/huntmm04`). Conventional commits, one per task minimum. The suite must be green after every task.

---


# Synapse — Phase 1: Foundations (Tasks 1–4)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Persistent event log in the shared meta DB (`events` + `kv` tables, `EventLog`, `MetaRepo.get_kv/set_kv`), the new Phase-1 config surface (events / recall / master-librarian; built-in worker config removed), event emission wired into wiki create/delete and the sync loop, and a cursor-paginated `GET /api/events` route.

**Spec:** `docs/superpowers/specs/2026-06-12-cluster-sources-http-librarian-design.md` (§5.5 events, §6 API surface).
**Binding contract:** `/tmp/synapse-plan/INTERFACES.md` — never rename or reshape anything defined there.

**Environment facts (verified):**
- Executor cwd: `/Users/huntmm04/projects/synapse`. The git repo root is `/Users/huntmm04` (the home dir) — `git add server/...` from the project dir works because git resolves cwd-relative paths.
- Run tests: `cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest` (offline; `FakeEmbeddings`/`FakeAnthropic` from `server/tests/conftest.py`). Baseline before this phase: **56 passed**.
- Pydantic is **v2.13.4**: assigning an attribute that is not a declared field raises `ValueError: "X" object has no field "..."` — this is why Task 2 must fix `conftest.py` and `test_librarian_worker.py` in the same task as the config-field removal.
- `app.state` wiring (verified in `server/synapse/main.py` lifespan, lines 116–127): `app.state.cfg`, `app.state.registry` (the `WikiRegistry`), `app.state.librarian` (the `LibrarianQueue`) are set at startup. Routes reach the registry via `getattr(request.app.state, "registry", None)` (see `_ctx` in `server/synapse/api/routes.py:73-86`). The events route in Task 4 uses exactly this pattern: `request.app.state.registry.events`.
- `connect_meta` (`server/synapse/wikis/meta.py:58-65`) runs `conn.executescript(META_SCHEMA)` with `CREATE TABLE IF NOT EXISTS` on every connect, so adding tables to `META_SCHEMA` migrates existing meta DBs automatically. Row factory is `sqlite3.Row`.

---

### Task 1: `events.py` EventLog + meta-DB DDL (events + kv) + `MetaRepo.get_kv/set_kv`

**Files:**
- Modify: `server/synapse/wikis/meta.py:40-55` (extend `META_SCHEMA`), `server/synapse/wikis/meta.py:198-201` (append KV methods after `delete_bridge`)
- Create: `server/synapse/wikis/events.py`
- Test: `server/tests/test_events.py` (new file)

- [ ] **Step 1: Write the failing tests for the schema + KV store**

Create `server/tests/test_events.py` with exactly:

```python
"""Persistent event log (meta.db): schema, KV cursors, EventLog behavior."""

from __future__ import annotations

import pytest

from synapse.wikis.meta import MetaRepo, connect_meta


@pytest.fixture
def meta_conn():
    conn = connect_meta(":memory:")
    yield conn
    conn.close()


# ------------------------------------------------------------------ schema
def test_meta_schema_has_events_and_kv_tables(meta_conn):
    names = {
        r["name"]
        for r in meta_conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'index')"
        ).fetchall()
    }
    assert {"events", "kv", "idx_events_cursor"} <= names


# ---------------------------------------------------------------------- kv
def test_meta_kv_roundtrip(meta_conn):
    repo = MetaRepo(meta_conn)
    assert repo.get_kv("master:last_digest") is None
    repo.set_kv("master:last_digest", "123.0")
    assert repo.get_kv("master:last_digest") == "123.0"
    repo.set_kv("master:last_digest", "456.0")  # upsert overwrites
    assert repo.get_kv("master:last_digest") == "456.0"
```

- [ ] **Step 2: Run the tests — verify they fail**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_events.py -v
```

Expected: 2 failures —
- `test_meta_schema_has_events_and_kv_tables` fails with `AssertionError` (set-inclusion check: `events`/`kv`/`idx_events_cursor` missing from `sqlite_master`).
- `test_meta_kv_roundtrip` fails with `AttributeError: 'MetaRepo' object has no attribute 'get_kv'`.

- [ ] **Step 3: Extend `META_SCHEMA` and add the KV methods**

In `server/synapse/wikis/meta.py`, the schema string currently ends (lines 40–55):

```python
CREATE TABLE IF NOT EXISTS librarian_queue (
  id TEXT PRIMARY KEY,
  wiki_id TEXT NOT NULL DEFAULT 'default',
  task_type TEXT NOT NULL,
  payload TEXT NOT NULL,
  status TEXT DEFAULT 'pending',
  claimed_by TEXT,
  claimed_at REAL,
  completed_at REAL,
  result TEXT,
  error TEXT,
  created_at REAL DEFAULT (unixepoch())
);
CREATE INDEX IF NOT EXISTS idx_librarian_poll
  ON librarian_queue (status, wiki_id, created_at);
"""
```

Replace with (DDL is verbatim from INTERFACES.md):

```python
CREATE TABLE IF NOT EXISTS librarian_queue (
  id TEXT PRIMARY KEY,
  wiki_id TEXT NOT NULL DEFAULT 'default',
  task_type TEXT NOT NULL,
  payload TEXT NOT NULL,
  status TEXT DEFAULT 'pending',
  claimed_by TEXT,
  claimed_at REAL,
  completed_at REAL,
  result TEXT,
  error TEXT,
  created_at REAL DEFAULT (unixepoch())
);
CREATE INDEX IF NOT EXISTS idx_librarian_poll
  ON librarian_queue (status, wiki_id, created_at);

CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  wiki_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  actor TEXT NOT NULL DEFAULT 'server',
  subject TEXT,
  line TEXT NOT NULL,
  meta TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_cursor ON events (id, wiki_id, kind);

CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
"""
```

Then in the `MetaRepo` class, after the last method `delete_bridge` (lines 198–201):

```python
    def delete_bridge(self, bridge_id: str) -> bool:
        cur = self.conn.execute("DELETE FROM bridges WHERE id=?", (bridge_id,))
        self.conn.commit()
        return cur.rowcount > 0
```

append (same class, same indentation):

```python
    # ---------------------------------------------------------------- kv
    def get_kv(self, key: str) -> Optional[str]:
        row = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_kv(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO kv (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        self.conn.commit()
```

(`Optional` is already imported at `meta.py:15` — `from typing import List, Optional`.)

- [ ] **Step 4: Run the tests — verify they pass**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_events.py -v
```

Expected: `2 passed`.

- [ ] **Step 5: Write the failing EventLog tests**

Append to `server/tests/test_events.py` (and add the import at the top of the file, directly under the existing `from synapse.wikis.meta import ...` line):

```python
from synapse.wikis.events import EVENT_KINDS, EventLog
```

Then append at the end of the file:

```python
# ------------------------------------------------------------------ events
@pytest.fixture
def events(meta_conn):
    return EventLog(meta_conn)


def test_event_kinds_constant():
    assert "wiki_created" in EVENT_KINDS
    assert "sync_finished" in EVENT_KINDS
    assert len(EVENT_KINDS) == len(set(EVENT_KINDS)) == 18


def test_emit_returns_row_and_round_trips(events):
    row = events.emit(
        "default", "note_created", "note a.md created",
        subject="a.md", meta={"path": "a.md"},
    )
    assert row["id"] == 1
    assert row["wiki_id"] == "default"
    assert row["kind"] == "note_created"
    assert row["actor"] == "server"
    assert row["subject"] == "a.md"
    assert row["line"] == "note a.md created"
    assert row["meta"] == {"path": "a.md"}
    listed = events.list()
    assert listed == [row]


def test_list_cursor_pagination(events):
    ids = [events.emit("default", "note_created", f"n{i}")["id"] for i in range(5)]
    first_two = events.list(limit=2)
    assert [e["id"] for e in first_two] == ids[:2]
    rest = events.list(since_id=first_two[-1]["id"])
    assert [e["id"] for e in rest] == ids[2:]
    assert events.list(since_id=ids[-1]) == []


def test_list_filters_by_kinds_and_wiki(events):
    events.emit("alpha", "note_created", "a")
    events.emit("alpha", "note_deleted", "b")
    events.emit("beta", "note_created", "c")
    by_kind = events.list(kinds=["note_created"])
    assert [e["line"] for e in by_kind] == ["a", "c"]
    by_two_kinds = events.list(kinds=["note_created", "note_deleted"])
    assert [e["line"] for e in by_two_kinds] == ["a", "b", "c"]
    by_wiki = events.list(wiki="beta")
    assert [e["line"] for e in by_wiki] == ["c"]
    both = events.list(wiki="alpha", kinds=["note_deleted"])
    assert [e["line"] for e in both] == ["b"]


def test_prune_keeps_newest_rows(events):
    for i in range(10):
        events.emit("default", "note_created", f"n{i}")
    deleted = events.prune(4)
    assert deleted == 6
    remaining = events.list()
    assert [e["line"] for e in remaining] == ["n6", "n7", "n8", "n9"]
    assert events.prune(4) == 0


def test_emit_never_raises(meta_conn):
    elog = EventLog(meta_conn)
    meta_conn.close()  # any emit after this would raise sqlite3.ProgrammingError
    assert elog.emit("default", "note_created", "after close") == {}
```

- [ ] **Step 6: Run the tests — verify the new ones fail on import**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_events.py -v
```

Expected: collection error — `ImportError while importing test module ... ModuleNotFoundError: No module named 'synapse.wikis.events'`.

- [ ] **Step 7: Create `server/synapse/wikis/events.py`**

Full file (signatures verbatim from INTERFACES.md):

```python
"""Persistent event log (the live feed) stored in the shared meta DB.

One append-only ``events`` table next to wikis/bridges/librarian_queue.
``emit`` never raises — a broken feed must never break the operation that
tried to log it.
"""

from __future__ import annotations

import json
import logging
import time

log = logging.getLogger(__name__)

EVENT_KINDS = (
    "file_ingested", "file_updated", "file_removed",
    "note_created", "note_updated", "note_deleted",
    "index_updated", "task_queued", "task_claimed",
    "task_completed", "task_failed", "bridge_created",
    "wiki_created", "wiki_deleted", "sync_started",
    "sync_finished", "digest_written", "curation_written",
)


def _row_to_event(row) -> dict:
    return {
        "id": row["id"],
        "ts": row["ts"],
        "wiki_id": row["wiki_id"],
        "kind": row["kind"],
        "actor": row["actor"],
        "subject": row["subject"],
        "line": row["line"],
        "meta": json.loads(row["meta"]) if row["meta"] else None,
    }


class EventLog:
    """Event feed over the meta.db connection (same conn as MetaRepo)."""

    def __init__(self, conn) -> None:
        self.conn = conn

    def emit(
        self,
        wiki_id: str,
        kind: str,
        line: str,
        *,
        actor: str = "server",
        subject: str | None = None,
        meta: dict | None = None,
    ) -> dict:
        """Append one event. Never raises: failures are logged and swallowed."""
        try:
            ts = time.time()
            cur = self.conn.execute(
                "INSERT INTO events (ts, wiki_id, kind, actor, subject, line, meta) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    ts, wiki_id, kind, actor, subject, line,
                    json.dumps(meta) if meta is not None else None,
                ),
            )
            self.conn.commit()
            return {
                "id": cur.lastrowid, "ts": ts, "wiki_id": wiki_id, "kind": kind,
                "actor": actor, "subject": subject, "line": line, "meta": meta,
            }
        except Exception:  # noqa: BLE001
            log.exception("event emit failed (%s/%s)", wiki_id, kind)
            return {}

    def list(
        self,
        *,
        wiki: str | None = None,
        kinds: list[str] | None = None,
        since_id: int = 0,
        limit: int = 100,
    ) -> list[dict]:
        """Events with id > since_id, oldest first (cursor pagination)."""
        sql = "SELECT * FROM events WHERE id > ?"
        params: list = [int(since_id)]
        if wiki:
            sql += " AND wiki_id = ?"
            params.append(wiki)
        if kinds:
            sql += f" AND kind IN ({','.join('?' * len(kinds))})"
            params.extend(kinds)
        sql += " ORDER BY id ASC LIMIT ?"
        params.append(int(limit))
        rows = self.conn.execute(sql, params).fetchall()
        return [_row_to_event(r) for r in rows]

    def prune(self, max_rows: int) -> int:
        """Delete oldest rows beyond ``max_rows``; returns rows deleted."""
        cur = self.conn.execute(
            "DELETE FROM events WHERE id NOT IN "
            "(SELECT id FROM events ORDER BY id DESC LIMIT ?)",
            (int(max_rows),),
        )
        self.conn.commit()
        return cur.rowcount
```

- [ ] **Step 8: Run the test file — verify all pass**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_events.py -v
```

Expected: `8 passed`.

- [ ] **Step 9: Run the full suite**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
```

Expected: `64 passed` (56 baseline + 8 new).

- [ ] **Step 10: Commit**

```bash
cd /Users/huntmm04/projects/synapse && git add server/synapse/wikis/events.py server/synapse/wikis/meta.py server/tests/test_events.py && git commit -m "feat(synapse): persistent event log + meta kv store"
```

---

### Task 2: Config additions (events / recall / master) + remove `workers_*` config

**Files:**
- Create: `server/tests/test_config.py`
- Modify: `server/synapse/config.py:74-80` (AutoWiringConfig), `server/synapse/config.py:101-109` (LibrarianConfig — replaced, new classes added around it), `server/synapse/config.py:112-123` (SynapseConfig)
- Modify: `server/synapse/main.py:155` (workers_enabled reference)
- Modify: `server/synapse/wikis/worker.py:370-371` (worker_poll/cooldown references)
- Modify: `server/tests/conftest.py:150-152` (cfg fixture)
- Modify: `server/tests/test_librarian_worker.py:11,26-32,272-281` (two tests + one import removed)
- Modify: `server/config.yaml`, `server/config.example.yaml`, `docker/config.docker.yaml`

**Scope note:** worker *startup* stays in `main.py` (its removal is Task 5, Phase 2). This task only removes the three config fields and patches every direct `cfg.librarian.workers_*` reference so the suite stays green.

- [ ] **Step 1: Audit every `workers_*` reference**

```bash
grep -rn "workers_enabled\|worker_poll_seconds\|worker_cooldown_seconds" /Users/huntmm04/projects/synapse/server /Users/huntmm04/projects/synapse/docker --include="*.py" --include="*.yaml"
```

Expected hits (verified — this is the complete list; if anything else shows up, patch it the same way):
- `server/synapse/config.py:106,108,109` — the field definitions (removed below)
- `server/synapse/main.py:155` — lifespan guard (patched to `getattr`)
- `server/synapse/wikis/worker.py:370-371` — worker loop cadence (patched to `getattr` with old defaults)
- `server/tests/conftest.py:150-152` — cfg fixture assignments (deleted; pydantic v2 raises on assigning removed fields)
- `server/tests/test_librarian_worker.py:29-31,273` — two tests that assert/assign the removed fields (deleted; the whole file dies in Phase 2 anyway)
- `server/config.example.yaml:55-57` — yaml keys (removed)

- [ ] **Step 2: Write the failing config test**

Create `server/tests/test_config.py` with exactly:

```python
"""Config defaults for the events / recall / master-librarian additions."""

from __future__ import annotations

from pathlib import Path

from synapse.config import LibrarianConfig, SynapseConfig, load_config


def test_events_config_defaults():
    c = SynapseConfig()
    assert c.events.max_rows == 20000


def test_recall_config_defaults():
    c = SynapseConfig()
    assert c.recall.inhibition.enabled is True
    assert c.recall.inhibition.top_fraction == 0.2
    assert c.recall.inhibition.min_winners == 3
    assert c.recall.inhibition.strength == 0.5
    assert c.recall.escalation.min_confidence == 0.3
    assert c.recall.escalation.min_results == 3


def test_master_librarian_defaults():
    c = SynapseConfig()
    assert c.librarian.master.digest_interval_days == 7
    assert c.librarian.master.bridge_curate_min_new_notes == 25
    assert c.librarian.master.bridge_curate_max_interval_hours == 24


def test_auto_wiring_replay_defaults():
    c = SynapseConfig()
    assert c.auto_wiring.replay_enabled is True
    assert c.auto_wiring.replay_lr_factor == 0.25


def test_librarian_worker_fields_removed():
    fields = set(LibrarianConfig.model_fields)
    assert "workers_enabled" not in fields
    assert "worker_poll_seconds" not in fields
    assert "worker_cooldown_seconds" not in fields
    assert {"enabled", "claim_timeout_seconds", "master"} <= fields


def test_shipped_yaml_files_parse_with_new_sections():
    server_dir = Path(__file__).resolve().parents[1]
    project_dir = server_dir.parent
    for yaml_path in (
        server_dir / "config.yaml",
        server_dir / "config.example.yaml",
        project_dir / "docker" / "config.docker.yaml",
    ):
        c = load_config(yaml_path)
        assert c.events.max_rows == 20000, yaml_path
        assert c.recall.inhibition.enabled is True, yaml_path
        assert c.librarian.master.digest_interval_days == 7, yaml_path
        assert c.auto_wiring.replay_lr_factor == 0.25, yaml_path
```

- [ ] **Step 3: Run it — verify it fails**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_config.py -v
```

Expected: all 6 fail — `test_events_config_defaults` with `AttributeError: 'SynapseConfig' object has no attribute 'events'`, `test_librarian_worker_fields_removed` with `AssertionError` (the workers fields are still declared), etc.

- [ ] **Step 4: Edit `server/synapse/config.py`**

(a) `AutoWiringConfig` (lines 74–80) — old:

```python
class AutoWiringConfig(BaseModel):
    enabled: bool = True
    interval_seconds: int = 3600  # run every hour
    semantic_threshold: float = 0.72
    cooccurrence_threshold: int = 2
    prune_age_hours: float = 336.0
    strengthen_success_boost: float = 0.1
```

new:

```python
class AutoWiringConfig(BaseModel):
    enabled: bool = True
    interval_seconds: int = 3600  # run every hour
    semantic_threshold: float = 0.72
    cooccurrence_threshold: int = 2
    prune_age_hours: float = 336.0
    strengthen_success_boost: float = 0.1
    # Consolidation/replay: re-fire recent successful recall pathways and apply
    # Hebbian updates at hebbian_lr * replay_lr_factor.
    replay_enabled: bool = True
    replay_lr_factor: float = 0.25
```

(b) `LibrarianConfig` (lines 101–109) — old:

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

new (replaces the old class; `EventsConfig`/`MasterLibrarianConfig` go right before it, `InhibitionConfig`/`EscalationConfig`/`RecallConfig` right after):

```python
class EventsConfig(BaseModel):
    # Event feed retention: pruned to this many rows, oldest first.
    max_rows: int = 20000


class MasterLibrarianConfig(BaseModel):
    # Cadence for server-enqueued master-wiki jobs (digest / bridge / curate).
    digest_interval_days: int = 7
    bridge_curate_min_new_notes: int = 25
    bridge_curate_max_interval_hours: int = 24


class LibrarianConfig(BaseModel):
    enabled: bool = True
    # Claimed tasks older than this are handed out again on the next poll.
    claim_timeout_seconds: int = 600
    master: MasterLibrarianConfig = Field(default_factory=MasterLibrarianConfig)


class InhibitionConfig(BaseModel):
    # Lateral inhibition: each step's top firers suppress the non-winners.
    enabled: bool = True
    top_fraction: float = 0.2
    min_winners: int = 3
    strength: float = 0.5


class EscalationConfig(BaseModel):
    # Local-first recall escalates to the constellation when results are weak.
    min_confidence: float = 0.3
    min_results: int = 3


class RecallConfig(BaseModel):
    inhibition: InhibitionConfig = Field(default_factory=InhibitionConfig)
    escalation: EscalationConfig = Field(default_factory=EscalationConfig)
```

(c) `SynapseConfig` (lines 112–123) — old:

```python
class SynapseConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    vault: VaultConfig = Field(default_factory=VaultConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    embeddings: EmbeddingsConfig = Field(default_factory=EmbeddingsConfig)
    activation: ActivationConfig = Field(default_factory=ActivationConfig)
    learning: LearningConfig = Field(default_factory=LearningConfig)
    auto_wiring: AutoWiringConfig = Field(default_factory=AutoWiringConfig)
    edges: EdgesConfig = Field(default_factory=EdgesConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    wikis: WikisConfig = Field(default_factory=WikisConfig)
    librarian: LibrarianConfig = Field(default_factory=LibrarianConfig)
```

new:

```python
class SynapseConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    vault: VaultConfig = Field(default_factory=VaultConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    embeddings: EmbeddingsConfig = Field(default_factory=EmbeddingsConfig)
    activation: ActivationConfig = Field(default_factory=ActivationConfig)
    learning: LearningConfig = Field(default_factory=LearningConfig)
    auto_wiring: AutoWiringConfig = Field(default_factory=AutoWiringConfig)
    edges: EdgesConfig = Field(default_factory=EdgesConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    wikis: WikisConfig = Field(default_factory=WikisConfig)
    librarian: LibrarianConfig = Field(default_factory=LibrarianConfig)
    events: EventsConfig = Field(default_factory=EventsConfig)
    recall: RecallConfig = Field(default_factory=RecallConfig)
```

- [ ] **Step 5: Run the config tests — verify they pass**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_config.py -v
```

Expected: `6 passed` (the yaml-parse test passes already because absent sections fall back to model defaults; the yaml files are still updated in Step 7 so the shipped files document the new knobs and drop the dead ones).

- [ ] **Step 6: Patch every remaining `workers_*` reference (suite is red until this is done)**

(a) `server/synapse/main.py:155` — old:

```python
            if deps.librarian is not None and cfg.librarian.workers_enabled:
```

new (worker startup block itself stays — Phase 2 Task 5 deletes it):

```python
            if deps.librarian is not None and getattr(cfg.librarian, "workers_enabled", False):
```

(b) `server/synapse/wikis/worker.py:370-371` — old:

```python
        poll = max(0.05, self.cfg.librarian.worker_poll_seconds)
        cooldown = max(0.0, self.cfg.librarian.worker_cooldown_seconds)
```

new (defaults preserved; the manager tests in `test_librarian_worker.py` still pass because `_loop` calls `run_once()` immediately before its first wait):

```python
        poll = max(0.05, getattr(self.cfg.librarian, "worker_poll_seconds", 4.0))
        cooldown = max(0.0, getattr(self.cfg.librarian, "worker_cooldown_seconds", 2.0))
```

(c) `server/tests/conftest.py:148-153` — old end of the `cfg` fixture:

```python
    c.wikis.sync_interval_seconds = 999999  # no background sync churn in tests
    c.activation.threshold = 0.05  # easier firing for the tiny test graphs
    c.librarian.workers_enabled = False  # API tests don't want background threads
    c.librarian.worker_poll_seconds = 0.05
    c.librarian.worker_cooldown_seconds = 0.0
    return c
```

new:

```python
    c.wikis.sync_interval_seconds = 999999  # no background sync churn in tests
    c.activation.threshold = 0.05  # easier firing for the tiny test graphs
    return c
```

(d) `server/tests/test_librarian_worker.py` — three deletions:

Delete the import at line 11 (`SynapseConfig` becomes unused):

```python
from synapse.config import SynapseConfig
```

Delete lines 26–32 (banner + test):

```python
# ------------------------------------------------------------------ config
def test_worker_config_defaults():
    c = SynapseConfig()
    assert c.librarian.workers_enabled is True
    assert c.librarian.worker_poll_seconds == 4.0
    assert c.librarian.worker_cooldown_seconds == 2.0
```

Delete lines 272–281 (workers can no longer be switched on via config; the lifespan path is removed wholesale in Phase 2):

```python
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

- [ ] **Step 7: Update the three YAML files**

(a) `server/config.yaml` — the `auto_wiring` block (lines 41–47) gains two keys; old:

```yaml
auto_wiring:
  enabled: true
  interval_seconds: 3600
  semantic_threshold: 0.72
  cooccurrence_threshold: 2
  prune_age_hours: 336.0
  strengthen_success_boost: 0.1
```

new:

```yaml
auto_wiring:
  enabled: true
  interval_seconds: 3600
  semantic_threshold: 0.72
  cooccurrence_threshold: 2
  prune_age_hours: 336.0
  strengthen_success_boost: 0.1
  replay_enabled: true
  replay_lr_factor: 0.25
```

and the `librarian` block at the end of the file (lines 61–63); old:

```yaml
librarian:
  enabled: true
  claim_timeout_seconds: 600
```

new (events + recall appended after it):

```yaml
librarian:
  enabled: true
  claim_timeout_seconds: 600
  master:
    digest_interval_days: 7
    bridge_curate_min_new_notes: 25
    bridge_curate_max_interval_hours: 24

events:
  max_rows: 20000

recall:
  inhibition:
    enabled: true
    top_fraction: 0.2
    min_winners: 3
    strength: 0.5
  escalation:
    min_confidence: 0.3
    min_results: 3
```

(b) `server/config.example.yaml` — the `librarian` block (lines 50–57); old:

```yaml
librarian:
  enabled: true
  # Claimed tasks older than this are handed out again on the next poll.
  claim_timeout_seconds: 600
  # Built-in per-wiki librarian threads (summarize/tag via the LLM, link via embeddings).
  workers_enabled: true
  worker_poll_seconds: 4.0
  worker_cooldown_seconds: 2.0
```

new (replaces the block and appends the new top-level sections at the end of the file; this file has no `auto_wiring` block today, so one is added with just the new knobs — the rest keep their model defaults):

```yaml
librarian:
  enabled: true
  # Claimed tasks older than this are handed out again on the next poll.
  claim_timeout_seconds: 600
  # Server-enqueued master-wiki job cadence (digest / bridge / curate).
  master:
    digest_interval_days: 7
    bridge_curate_min_new_notes: 25
    bridge_curate_max_interval_hours: 24

auto_wiring:
  # Consolidation/replay of recent successful recalls (fraction of hebbian_lr).
  replay_enabled: true
  replay_lr_factor: 0.25

events:
  # Live-feed retention: pruned to this many rows, oldest first.
  max_rows: 20000

recall:
  inhibition:
    enabled: true
    top_fraction: 0.2
    min_winners: 3
    strength: 0.5
  escalation:
    min_confidence: 0.3
    min_results: 3
```

(c) `docker/config.docker.yaml` — the `librarian` block (lines 47–49); old:

```yaml
librarian:
  enabled: true
  claim_timeout_seconds: 600
```

new (appended sections, same shape as above):

```yaml
librarian:
  enabled: true
  claim_timeout_seconds: 600
  master:
    digest_interval_days: 7
    bridge_curate_min_new_notes: 25
    bridge_curate_max_interval_hours: 24

auto_wiring:
  replay_enabled: true
  replay_lr_factor: 0.25

events:
  max_rows: 20000

recall:
  inhibition:
    enabled: true
    top_fraction: 0.2
    min_winners: 3
    strength: 0.5
  escalation:
    min_confidence: 0.3
    min_results: 3
```

- [ ] **Step 8: Run the full suite — verify green**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
```

Expected: `68 passed` (64 from Task 1, minus the 2 deleted worker-config tests, plus 6 new config tests).

- [ ] **Step 9: Commit**

```bash
cd /Users/huntmm04/projects/synapse && git add server/synapse/config.py server/synapse/main.py server/synapse/wikis/worker.py server/tests/conftest.py server/tests/test_librarian_worker.py server/tests/test_config.py server/config.yaml server/config.example.yaml docker/config.docker.yaml && git commit -m "feat(synapse): events/recall/master-librarian config; drop built-in worker config"
```

---

### Task 3: EventLog wired into WikiRegistry + sync events

**Files:**
- Modify: `server/synapse/wikis/registry.py:25` (import), `server/synapse/wikis/registry.py:61-66` (`__init__`), `server/synapse/wikis/registry.py:230-234` (`create` tail), `server/synapse/wikis/registry.py:250-251` (`delete` tail)
- Modify: `server/synapse/wikis/sync.py:140-169` (`sync_wiki`)
- Test: `server/tests/test_events.py` (append)

- [ ] **Step 1: Write the failing wiring tests**

Append to the imports at the top of `server/tests/test_events.py` (after the `synapse.wikis.meta` import):

```python
from synapse.wikis import sync as sync_mod
from synapse.wikis.registry import WikiRegistry

from .conftest import FakeEmbeddings
```

Append at the end of the file:

```python
# ------------------------------------------------------ registry + sync wiring
@pytest.fixture
def registry(cfg):
    reg = WikiRegistry(cfg, FakeEmbeddings(), None)
    reg.load()
    yield reg
    reg.stop_all()


def test_registry_emits_wiki_created_and_deleted(registry):
    registry.create(None, "Side Project")
    assert [e["kind"] for e in registry.events.list(wiki="side-project")] == ["wiki_created"]
    created = registry.events.list(wiki="side-project")[0]
    assert created["subject"] == "side-project"
    assert created["actor"] == "server"
    assert "Side Project" in created["line"]

    registry.delete("side-project")
    kinds = [e["kind"] for e in registry.events.list(wiki="side-project")]
    assert kinds == ["wiki_created", "wiki_deleted"]


def test_sync_emits_started_and_finished(registry, tmp_path):
    src = tmp_path / "shared-notes"
    src.mkdir()
    (src / "x.md").write_text("# X\n", encoding="utf-8")
    ctx = registry.create(None, "Synced", sync_type="local", sync_config={"path": str(src)})

    sync_mod.sync_wiki(registry, ctx)

    kinds = [e["kind"] for e in registry.events.list(wiki="synced")]
    assert kinds == ["wiki_created", "sync_started", "sync_finished"]
    finished = registry.events.list(wiki="synced", kinds=["sync_finished"])[0]
    assert finished["meta"]["state"] == "ok"
    assert finished["subject"] == "local"
```

(The `cfg` fixture comes from `server/tests/conftest.py:139` and uses a per-test `tmp_path` meta DB; `FakeEmbeddings` keeps everything offline. `registry.create(None, "Side Project")` slugifies to `side-project` — same call the existing `test_manager_reconciles_wikis` makes.)

- [ ] **Step 2: Run them — verify they fail**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest "tests/test_events.py::test_registry_emits_wiki_created_and_deleted" "tests/test_events.py::test_sync_emits_started_and_finished" -v
```

Expected: 2 failures with `AttributeError: 'WikiRegistry' object has no attribute 'events'`.

- [ ] **Step 3: Wire EventLog into `WikiRegistry`**

In `server/synapse/wikis/registry.py`:

(a) Import (line 25) — old:

```python
from .meta import MetaRepo, WikiRecord, connect_meta
```

new:

```python
from .events import EventLog
from .meta import MetaRepo, WikiRecord, connect_meta
```

(b) `__init__` (lines 61–66) — old:

```python
    def __init__(self, cfg: SynapseConfig, embed_provider, ingestor) -> None:
        self.cfg = cfg
        self.embed_provider = embed_provider
        self.ingestor = ingestor
        self.meta = MetaRepo(connect_meta(cfg.wikis.meta_db_path))
        self.contexts: Dict[str, WikiContext] = {}
```

new:

```python
    def __init__(self, cfg: SynapseConfig, embed_provider, ingestor) -> None:
        self.cfg = cfg
        self.embed_provider = embed_provider
        self.ingestor = ingestor
        self.meta = MetaRepo(connect_meta(cfg.wikis.meta_db_path))
        self.events = EventLog(self.meta.conn)
        self.contexts: Dict[str, WikiContext] = {}
```

(c) tail of `create()` (lines 230–234) — old:

```python
        ctx = self._build_context(rec)
        self.contexts[wid] = ctx
        if self.cfg.vault.watch:
            self.start_watchers()
        return ctx
```

new:

```python
        ctx = self._build_context(rec)
        self.contexts[wid] = ctx
        if self.cfg.vault.watch:
            self.start_watchers()
        self.events.emit(wid, "wiki_created", f"wiki '{rec.name}' created", subject=wid)
        return ctx
```

(d) tail of `delete()` (lines 250–251) — old:

```python
        self.meta.delete_wiki(wiki_id)
        # The wiki's data directory is intentionally left on disk for safety.
```

new:

```python
        self.meta.delete_wiki(wiki_id)
        self.events.emit(wiki_id, "wiki_deleted", f"wiki '{wiki_id}' deleted", subject=wiki_id)
        # The wiki's data directory is intentionally left on disk for safety.
```

- [ ] **Step 4: Emit sync events from `sync_wiki` (vault mode only for now)**

In `server/synapse/wikis/sync.py`, `sync_wiki` (lines 140–169) — old:

```python
def sync_wiki(registry, ctx) -> dict:
    """Full sync cycle for one wiki: pull -> rescan -> optional push."""
    rec = registry.meta.get_wiki(ctx.id) or ctx.record
    if rec.sync_type == "none":
        return rec.sync_status or {"state": "idle"}
    if not ctx.sync_lock.acquire(blocking=False):
        return {**(rec.sync_status or {}), "state": "syncing"}
    try:
        registry.meta.set_sync_status(ctx.id, {**(rec.sync_status or {}), "state": "syncing"})
        status = pull(rec, ctx.vault_root)
        try:
            ctx.indexer.scan_vault()
            invalidate_graph()
        except Exception as exc:  # noqa: BLE001
            log.exception("post-sync rescan failed for wiki %r", ctx.id)
            status = _err(f"rescan failed: {exc}")
        if status.get("state") == "ok" and rec.sync_config.get("push"):
            try:
                if rec.sync_type == "git":
                    status = _ok(_git_push(rec, ctx.vault_root))
                elif rec.sync_type == "s3":
                    _s3_transfer(str(ctx.vault_root), _s3_uri(rec))
                    status = _ok("synced both ways")
            except Exception as exc:  # noqa: BLE001
                log.exception("sync push failed for wiki %r", ctx.id)
                status = _err(f"push failed: {exc}")
        registry.meta.set_sync_status(ctx.id, status)
        return status
    finally:
        ctx.sync_lock.release()
```

new:

```python
def sync_wiki(registry, ctx) -> dict:
    """Full sync cycle for one wiki: pull -> rescan -> optional push."""
    rec = registry.meta.get_wiki(ctx.id) or ctx.record
    if rec.sync_type == "none":
        return rec.sync_status or {"state": "idle"}
    if not ctx.sync_lock.acquire(blocking=False):
        return {**(rec.sync_status or {}), "state": "syncing"}
    events = getattr(registry, "events", None)
    try:
        registry.meta.set_sync_status(ctx.id, {**(rec.sync_status or {}), "state": "syncing"})
        if events is not None:
            events.emit(
                ctx.id, "sync_started",
                f"sync started ({rec.sync_type})", subject=rec.sync_type,
            )
        status = pull(rec, ctx.vault_root)
        try:
            ctx.indexer.scan_vault()
            invalidate_graph()
        except Exception as exc:  # noqa: BLE001
            log.exception("post-sync rescan failed for wiki %r", ctx.id)
            status = _err(f"rescan failed: {exc}")
        if status.get("state") == "ok" and rec.sync_config.get("push"):
            try:
                if rec.sync_type == "git":
                    status = _ok(_git_push(rec, ctx.vault_root))
                elif rec.sync_type == "s3":
                    _s3_transfer(str(ctx.vault_root), _s3_uri(rec))
                    status = _ok("synced both ways")
            except Exception as exc:  # noqa: BLE001
                log.exception("sync push failed for wiki %r", ctx.id)
                status = _err(f"push failed: {exc}")
        registry.meta.set_sync_status(ctx.id, status)
        if events is not None:
            line = (
                f"sync finished: {status.get('state', 'unknown')} "
                f"{status.get('detail', '')}"
            ).strip()
            events.emit(ctx.id, "sync_finished", line, subject=rec.sync_type, meta=status)
        return status
    finally:
        ctx.sync_lock.release()
```

(The `getattr` guard keeps `sync_wiki` usable with bare test doubles; emission covers ok and error paths alike because `status` always reaches the tail. Source-mode reconcile hooks in here in a later phase.)

- [ ] **Step 5: Run the wiring tests — verify they pass**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_events.py -v
```

Expected: `10 passed`.

- [ ] **Step 6: Run the full suite (registry create/delete and sync are exercised by `test_wikis.py` / `test_librarian_worker.py` — verify nothing regressed)**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
```

Expected: `70 passed`.

- [ ] **Step 7: Commit**

```bash
cd /Users/huntmm04/projects/synapse && git add server/synapse/wikis/registry.py server/synapse/wikis/sync.py server/tests/test_events.py && git commit -m "feat(synapse): emit wiki and sync lifecycle events"
```

---

### Task 4: `GET /api/events` route

**Files:**
- Modify: `server/synapse/api/routes.py:179-189` (insert the events route between `get_stats` and the `# --- notes` banner)
- Test: `server/tests/test_api.py` (append)

**Pattern note (verified):** `main.py` lifespan sets `app.state.registry` (line 117 area: `app.state.registry = deps.registry`); existing routes reach it with `getattr(request.app.state, "registry", None)` (`routes.py:142`, `_ctx` at `routes.py:79`). The events route follows the same pattern and reads `registry.events` (created in Task 3). `Query`, `Request`, and `Optional` are already imported at the top of `routes.py`.

- [ ] **Step 1: Write the failing API tests**

Append to `server/tests/test_api.py`:

```python
# ------------------------------------------------------------------ events
def test_events_empty_feed(client):
    r = client.get("/api/events", headers=AUTH)
    assert r.status_code == 200
    assert r.json() == {"events": [], "last_id": 0}


def test_events_feed_cursor_and_filters(client):
    assert client.post("/api/wikis", headers=AUTH, json={"name": "Feed One"}).status_code == 201
    assert client.post("/api/wikis", headers=AUTH, json={"name": "Feed Two"}).status_code == 201

    body = client.get("/api/events", headers=AUTH).json()
    assert [e["kind"] for e in body["events"]] == ["wiki_created", "wiki_created"]
    assert body["last_id"] == body["events"][-1]["id"]

    # cursor: nothing newer than last_id yet
    again = client.get(f"/api/events?since_id={body['last_id']}", headers=AUTH).json()
    assert again == {"events": [], "last_id": body["last_id"]}

    # a new event lands after the cursor
    assert client.delete("/api/wikis/feed-two", headers=AUTH).status_code == 204
    after = client.get(f"/api/events?since_id={body['last_id']}", headers=AUTH).json()
    assert [e["kind"] for e in after["events"]] == ["wiki_deleted"]
    assert after["last_id"] == after["events"][-1]["id"]

    # kinds filter (comma-separated) and wiki filter
    only_created = client.get("/api/events?kinds=wiki_created", headers=AUTH).json()
    assert {e["kind"] for e in only_created["events"]} == {"wiki_created"}
    one_wiki = client.get("/api/events?wiki=feed-one", headers=AUTH).json()
    assert len(one_wiki["events"]) == 1
    assert one_wiki["events"][0]["wiki_id"] == "feed-one"


def test_events_limit_clamped_and_auth_required(client):
    assert client.get("/api/events").status_code == 401
    r = client.get("/api/events?limit=99999", headers=AUTH)
    assert r.status_code == 200  # clamped to 500 server-side, not a 422
    assert len(r.json()["events"]) <= 500
```

(`client` and `AUTH` already exist at the top of `test_api.py`; wiki names slugify to `feed-one` / `feed-two`; the only Phase-1 emitters reachable through this client are wiki create/delete and sync, so the event sequence is deterministic.)

- [ ] **Step 2: Run them — verify they fail**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest "tests/test_api.py::test_events_empty_feed" "tests/test_api.py::test_events_feed_cursor_and_filters" "tests/test_api.py::test_events_limit_clamped_and_auth_required" -v
```

Expected: 3 failures, all because no route matches `/api/events` yet (FastAPI answers `404 Not Found` before auth is evaluated) —
- `test_events_empty_feed` fails on `assert r.status_code == 200` (got 404),
- `test_events_feed_cursor_and_filters` fails on the kinds-list assertion (the 404 body is `{"detail": "Not Found"}`),
- `test_events_limit_clamped_and_auth_required` fails on `assert client.get("/api/events").status_code == 401` (got 404).

- [ ] **Step 3: Add the route**

In `server/synapse/api/routes.py`, the stats route currently ends (lines 179–189):

```python
@router.get("/stats", response_model=StatsResponse)
def get_stats(request: Request, wiki: str = WIKI_PARAM) -> StatsResponse:
    conn = _ctx(request, wiki).repos.notes.conn
    notes = conn.execute("SELECT COUNT(*) AS c FROM notes WHERE kind='note'").fetchone()["c"]
    refs = conn.execute("SELECT COUNT(*) AS c FROM notes WHERE kind='reference'").fetchone()["c"]
    edges = conn.execute("SELECT COUNT(*) AS c FROM edges").fetchone()["c"]
    queries = conn.execute("SELECT COUNT(*) AS c FROM queries").fetchone()["c"]
    return StatsResponse(notes=notes, references=refs, synapses=edges, recalls=queries)


# ----------------------------------------------------------------- notes
```

Insert the new route between the stats route and the `# --- notes` banner:

```python
@router.get("/stats", response_model=StatsResponse)
def get_stats(request: Request, wiki: str = WIKI_PARAM) -> StatsResponse:
    conn = _ctx(request, wiki).repos.notes.conn
    notes = conn.execute("SELECT COUNT(*) AS c FROM notes WHERE kind='note'").fetchone()["c"]
    refs = conn.execute("SELECT COUNT(*) AS c FROM notes WHERE kind='reference'").fetchone()["c"]
    edges = conn.execute("SELECT COUNT(*) AS c FROM edges").fetchone()["c"]
    queries = conn.execute("SELECT COUNT(*) AS c FROM queries").fetchone()["c"]
    return StatsResponse(notes=notes, references=refs, synapses=edges, recalls=queries)


# ---------------------------------------------------------------- events
@router.get("/events")
def list_events(
    request: Request,
    wiki: Optional[str] = Query(default=None, description="filter to one wiki (cluster)"),
    kinds: Optional[str] = Query(default=None, description="comma-separated event kinds"),
    since_id: int = Query(default=0, ge=0, description="cursor: only events with id > since_id"),
    limit: int = Query(default=100, ge=1, description="max events returned (clamped to 500)"),
) -> dict:
    """Cursor-paginated live event feed from the shared meta DB."""
    reg = getattr(request.app.state, "registry", None)
    events = getattr(reg, "events", None) if reg is not None else None
    if events is None:  # legacy single-wiki boots
        return {"events": [], "last_id": since_id}
    kind_list = [k.strip() for k in kinds.split(",") if k.strip()] if kinds else None
    rows = events.list(wiki=wiki, kinds=kind_list, since_id=since_id, limit=min(limit, 500))
    return {"events": rows, "last_id": rows[-1]["id"] if rows else since_id}


# ----------------------------------------------------------------- notes
```

(The router already carries `dependencies=[Depends(require_token)]` at `routes.py:42`, so the 401 path needs no extra code. `limit` is validated `ge=1` and clamped — never a 422 — per INTERFACES.)

- [ ] **Step 4: Run the API tests — verify they pass**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_api.py -v
```

Expected: all tests in the file pass, including the 3 new ones.

- [ ] **Step 5: Run the full suite**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
```

Expected: `73 passed`.

- [ ] **Step 6: Commit**

```bash
cd /Users/huntmm04/projects/synapse && git add server/synapse/api/routes.py server/tests/test_api.py && git commit -m "feat(synapse): GET /api/events cursor-paginated feed"
```

---

**Phase exit state:** `events` + `kv` tables live in meta.db; `EventLog` emits/lists/prunes and never raises; `MetaRepo.get_kv/set_kv` ready for the Phase-2 master-job cursors; config exposes `cfg.events`, `cfg.recall.inhibition/escalation`, `cfg.librarian.master`, `cfg.auto_wiring.replay_*` and no `workers_*`; wiki create/delete and every sync tick land in the feed; `GET /api/events` serves it with cursor pagination, kind/wiki filters, and a 500-row clamp. The built-in worker *threads* still exist behind a now-always-false `getattr` guard — Phase 2 Task 5 deletes `worker.py`, the lifespan block, and `test_librarian_worker.py`.


# Phase 2 — HTTP-Only Librarian (Tasks 5–11)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Retire the built-in LLM librarian workers entirely. External HTTP agents claim tasks (`GET /api/librarian/tasks`, now with long-poll `wait`), post results back (`POST /api/librarian/complete/{id}`), and the **server** validates and applies each result (file writes + reindex under `ctx.sync_lock`, events). `GET /api/librarian/help` serves a machine-readable contract. Uploads with no LLM key store a reference and enqueue an `extract` task instead of returning 503.

**Spec:** `docs/superpowers/specs/2026-06-12-cluster-sources-http-librarian-design.md` §5.2, §6, §8.
**Binding contract:** `/tmp/synapse-plan/INTERFACES.md` — never rename anything defined there.

**Run tests:** `cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest` (offline; `FakeEmbeddings`/`FakeAnthropic` from `server/tests/conftest.py`). Baseline before this phase (plus whatever Phase 1 added): 56 passing.

**Git:** repo root is `/Users/huntmm04` (the home dir). All `git` commands below are run from `/Users/huntmm04/projects/synapse`, so pathspecs like `server/synapse/...` resolve correctly. Conventional commits.

**Phase boundaries (read before starting):**
- **Phase 1 (already merged)** added `server/synapse/wikis/events.py` (`EventLog`) and `registry.events` per INTERFACES. This phase emits events through it — always via a `getattr` guard so nothing crashes if events are absent.
- **Phase 3 (later)** creates the per-wiki `source_files` table. Task 7 writes `extracted_hash` **guarded by `try/except sqlite3.OperationalError`** so this phase stays green without the table.
- **Phase 4 (later)** implements the `enrich_index` / `bridge` / `digest` / `curate` apply handlers and the master job scheduling. In this phase those four handlers raise `ResultError("handler not yet available")`. The config surface is already final: **Phase 1 Task 2** removed the three `workers_*` fields and added `master: MasterLibrarianConfig` to `LibrarianConfig`, fixed `conftest.py`, updated all three YAML files, and pinned it with `tests/test_config.py` (`test_master_librarian_defaults`, `test_librarian_worker_fields_removed`, `test_shipped_yaml_files_parse_with_new_sections`). This phase does **not** touch `LibrarianConfig`, `conftest.py`, or the YAML files.
- The web-side rename (`activity.workers` → `activity.agents` consumers, agent-contract card) belongs to the web phase. The current `web/src/pages/Graph.tsx` `deriveActivity()` already guards shapes (`Array.isArray(activity.active)`), so the server-side rename in Task 5 does not crash the UI.

---

### Task 5: Delete the built-in worker; activity serves `agents`

The retired worker's `_summarize`/`_tag`/`_link` mutation logic is **preserved verbatim in Task 6** below (section "Ported worker logic"). Verify that quote against the real file before deleting anything.

**Files:**
- Delete: `server/synapse/wikis/worker.py` (entire file: `LibrarianBrain`, `build_brain`, `upsert_section`, `LibrarianWorker`, `LibrarianWorkerManager`)
- Delete: `server/tests/test_librarian_worker.py` (its still-relevant tests are moved into `server/tests/test_wikis.py` in this task)
- Modify: `server/synapse/main.py:152-164` (worker startup) and `server/synapse/main.py:202-203` (worker shutdown)
- Modify: `server/synapse/api/librarian_routes.py:74-99` (`activity` route — `workers` → `agents`)
- Test: `server/tests/test_wikis.py` (new "librarian: HTTP-only" tests + moved tests)

Config, `conftest.py`, and the YAML files need **no** edits: Phase 1 Task 2 already removed the `workers_*` fields, added `librarian.master`, and pinned all of it in `tests/test_config.py` (`test_librarian_worker_fields_removed` asserts the field set is exactly `{enabled, claim_timeout_seconds, master}`). Leave `LibrarianConfig` exactly as Phase 1 left it.

- [ ] **Step 1: Verify the ported-code quote (2 min).** Open `server/synapse/wikis/worker.py` and confirm lines 179–186 (`upsert_section`), 254–268 (`_load`/`_save`) and 270–313 (`_summarize`/`_tag`/`_link`) match the "Ported worker logic" block quoted in Task 6 of this plan. If they differ, fix the Task 6 quote first — that logic is the only copy that survives deletion.

- [ ] **Step 2: Write the failing tests.** In `server/tests/test_wikis.py`, extend the imports at the top of the file. Current imports (lines 3–16):

```python
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import synapse.main as main
from synapse.ingest.ingestor import Ingestor

from .conftest import FakeAnthropic, FakeEmbeddings

AUTH = {"Authorization": "Bearer change-me-local-token"}
```

New imports (replace that block with):

```python
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import synapse.main as main
from synapse.ingest.ingestor import Ingestor
from synapse.wikis.librarian import LibrarianQueue, task_note_ids
from synapse.wikis.meta import connect_meta

from .conftest import FakeAnthropic, FakeEmbeddings

AUTH = {"Authorization": "Bearer change-me-local-token"}
```

Then append this whole block at the end of `server/tests/test_wikis.py`:

```python
# ------------------------------------------------- librarian: HTTP-only
@pytest.fixture
def queue(cfg):
    conn = connect_meta(cfg.wikis.meta_db_path)
    yield LibrarianQueue(conn, cfg.librarian.claim_timeout_seconds)
    conn.close()


def test_worker_module_removed():
    """The built-in worker is gone for good — HTTP agents only (spec §5.2)."""
    with pytest.raises(ModuleNotFoundError):
        import synapse.wikis.worker  # noqa: F401


def test_task_note_ids():
    assert task_note_ids({"payload": {"note_id": "a"}}) == ["a"]
    assert task_note_ids({"payload": {"note_ids": ["a", "b"], "note_id": "a"}}) == ["a", "b"]
    assert task_note_ids({"payload": {}}) == []
    assert task_note_ids({}) == []


def test_queue_active_and_recent(queue):
    t = queue.enqueue("default", "tag", {"note_id": "n1"})
    assert queue.active() == [] and queue.recent() == []
    claimed = queue.claim_next(wiki_id="default", agent="x")
    assert [a["id"] for a in queue.active()] == [claimed["id"]]
    queue.complete(claimed["id"], result={})
    assert queue.active() == []
    assert [r["id"] for r in queue.recent()] == [t["id"]]
    assert queue.recent(window_seconds=-1.0) == []


def test_activity_agents_derived_from_claims(client):
    note = client.post(
        "/api/notes", headers=AUTH, json={"path": "act.md", "content": "# Act\n\nbody"}
    ).json()
    client.post(
        "/api/librarian/tasks", headers=AUTH,
        json={"task_type": "tag", "payload": {"note_id": note["id"], "path": "act.md"}},
    )
    a = client.get("/api/librarian/activity", headers=AUTH).json()
    assert a["agents"] == [] and "workers" not in a

    claimed = client.get("/api/librarian/tasks?agent=ext", headers=AUTH).json()["task"]
    a = client.get("/api/librarian/activity", headers=AUTH).json()
    assert a["agents"] == [
        {
            "agent": "ext",
            "wiki_id": "default",
            "task_type": "tag",
            "task_id": claimed["id"],
            "claimed_at": claimed["claimed_at"],
        }
    ]
    assert [t["task_id"] for t in a["active"]] == [claimed["id"]]

    client.post(
        f"/api/librarian/complete/{claimed['id']}", headers=AUTH,
        json={"result": {"tags": ["seen"]}},
    )
    a = client.get("/api/librarian/activity", headers=AUTH).json()
    assert a["agents"] == []
    assert [t["task_id"] for t in a["recent"]] == [claimed["id"]]


def test_activity_when_librarian_disabled(cfg, monkeypatch):
    cfg.librarian.enabled = False
    monkeypatch.setattr(main, "get_provider", lambda _c: FakeEmbeddings())
    monkeypatch.setattr(main, "_build_ingestor", lambda _c: None)
    with TestClient(main.create_app(cfg)) as c:
        a = c.get("/api/librarian/activity", headers=AUTH).json()
        assert a == {"agents": [], "active": [], "recent": []}


def test_unknown_api_path_is_404_not_spa_fallback(client):
    """The SPA fallback must never answer /api/* — it poisons browser caches."""
    r = client.get("/api/definitely-not-an-endpoint", headers=AUTH)
    assert r.status_code == 404
    assert "text/html" not in (r.headers.get("content-type") or "")
```

(No config test here — Phase 1's `tests/test_config.py::test_librarian_worker_fields_removed` already pins the `LibrarianConfig` field set.)

- [ ] **Step 3: Run the new tests — expect failure.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest "tests/test_wikis.py::test_worker_module_removed" "tests/test_wikis.py::test_activity_agents_derived_from_claims" "tests/test_wikis.py::test_activity_when_librarian_disabled" -v
```

Expected: 3 FAILED —
- `test_worker_module_removed` → `Failed: DID NOT RAISE <class 'ModuleNotFoundError'>`
- `test_activity_agents_derived_from_claims` → `KeyError: 'agents'`
- `test_activity_when_librarian_disabled` → `AssertionError` (response has `"workers"` key)

- [ ] **Step 4: Delete the worker and its test file.**

```bash
cd /Users/huntmm04/projects/synapse && git rm server/synapse/wikis/worker.py server/tests/test_librarian_worker.py
```

- [ ] **Step 5: Remove worker startup/shutdown from `server/synapse/main.py`.** Phase 1 Task 2 rewrote the guard on line 155 to `getattr(cfg.librarian, "workers_enabled", False)` (always false now), so the block reads as quoted below. Delete it (lines 152–164):

```python
        # Built-in librarian workers: one thread per wiki cluster.
        librarian_manager = None
        try:
            if deps.librarian is not None and getattr(cfg.librarian, "workers_enabled", False):
                from .wikis.worker import LibrarianWorkerManager, build_brain

                librarian_manager = LibrarianWorkerManager(
                    deps.registry, deps.librarian, cfg, brain=build_brain(cfg)
                )
                librarian_manager.start()
        except Exception:  # noqa: BLE001
            log.exception("librarian workers start failed")
        app.state.librarian_manager = librarian_manager
```

and in the `finally:` block delete (lines 202–203):

```python
            if librarian_manager is not None:
                librarian_manager.stop()
```

Nothing replaces them — agents are external processes now.

- [ ] **Step 6: Rewire the activity route.** In `server/synapse/api/librarian_routes.py`, replace the whole `activity` function (lines 74–99). Old code:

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

New code:

```python
@router.get("/activity")
def activity(request: Request) -> dict:
    """Live librarian work: active agents (derived from claims) + claimed/recent tasks."""
    from ..wikis.librarian import task_note_ids

    q = getattr(request.app.state, "librarian", None)
    if q is None:
        return {"agents": [], "active": [], "recent": []}
    active_tasks = q.active()
    agents = [
        {
            "agent": t["claimed_by"], "wiki_id": t["wiki_id"],
            "task_type": t["task_type"], "task_id": t["id"],
            "claimed_at": t["claimed_at"],
        }
        for t in active_tasks
    ]
    active = [
        {
            "task_id": t["id"], "wiki_id": t["wiki_id"], "task_type": t["task_type"],
            "agent": t["claimed_by"], "note_ids": task_note_ids(t),
            "claimed_at": t["claimed_at"],
        }
        for t in active_tasks
    ]
    recent = [
        {
            "task_id": t["id"], "wiki_id": t["wiki_id"], "task_type": t["task_type"],
            "note_ids": task_note_ids(t), "status": t["status"],
            "completed_at": t["completed_at"],
        }
        for t in q.recent()
    ]
    return {"agents": agents, "active": active, "recent": recent}
```

- [ ] **Step 7: Run the full suite — expect PASS.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
```

Expected: 0 failures. (Relative to this phase's baseline: 16 worker tests deleted — Phase 1 Task 2 already removed 2 of the original 18 from `test_librarian_worker.py` — and 6 added/moved here.)

- [ ] **Step 8: Commit.**

```bash
cd /Users/huntmm04/projects/synapse && git add \
  server/synapse/wikis/worker.py server/tests/test_librarian_worker.py \
  server/synapse/main.py server/synapse/api/librarian_routes.py \
  server/tests/test_wikis.py \
  && git commit -m "refactor(synapse)!: retire built-in librarian workers; activity serves agents"
```

---

### Task 6: `results.py` — `ResultError`, `RESULT_CONTRACTS`, `apply_result` + summarize/tag/link handlers

**Files:**
- Create: `server/synapse/wikis/results.py`
- Create: `server/tests/helpers.py` (fake HTTP agent)
- Test: `server/tests/test_results_apply.py` (new file)

**Ported worker logic (reference — verbatim from the deleted `server/synapse/wikis/worker.py`).** This is the file-mutation behavior the new handlers must reproduce, with the LLM call replaced by the agent-supplied result:

```python
# worker.py:179-185
def upsert_section(body: str, heading: str, text: str) -> str:
    """Insert or replace a ``## {heading}`` section at the end of the body."""
    block = f"\n## {heading}\n\n{text.strip()}\n"
    pat = re.compile(rf"\n## {re.escape(heading)}\n.*?(?=\n## |\Z)", re.DOTALL)
    if pat.search(body):
        return pat.sub(block, body)
    return body.rstrip() + "\n" + block

# worker.py:254-268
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

# worker.py:270-313 (LLM calls marked; everything else is the mutation logic to keep)
    def _summarize(self, payload: dict) -> dict:
        ...
        note, abs_path = self._load(payload)
        post = frontmatter.loads(abs_path.read_text(encoding="utf-8"))
        summary = self.brain.summarize(note.title or note.rel_path, post.content)  # LLM -> agent result
        if not summary:
            raise RuntimeError("empty summary from LLM")
        post.content = upsert_section(post.content, SUMMARY_HEADING, summary)
        self._save(abs_path, post)
        return {"note_id": note.id, "summary": summary}

    def _tag(self, payload: dict) -> dict:
        ...
        note, abs_path = self._load(payload)
        post = frontmatter.loads(abs_path.read_text(encoding="utf-8"))
        tags = self.brain.suggest_tags(note.title or note.rel_path, post.content)  # LLM -> agent result
        if not tags:
            raise RuntimeError("no tags from LLM")
        existing = list(note.tags or [])
        merged = existing + [t for t in tags if t not in existing]
        post.metadata["tags"] = merged
        self._save(abs_path, post)
        return {"note_id": note.id, "tags": merged}

    def _link(self, payload: dict) -> dict:
        note, abs_path = self._load(payload)
        candidates = self._link_candidates(note)              # embeddings -> now server payload/agent result
        ...                                                    # brain.filter_links -> agent decides
        post = frontmatter.loads(abs_path.read_text(encoding="utf-8"))
        lines = "\n".join(
            f"- [[{c['path'][:-3] if c['path'].endswith('.md') else c['path']}]]"
            for c in candidates
        )
        post.content = upsert_section(post.content, RELATED_HEADING, lines)
        self._save(abs_path, post)
        return {"note_id": note.id, "links": [c["path"] for c in candidates]}
```

- [ ] **Step 1: Write the failing tests.** Create `server/tests/test_results_apply.py`:

```python
"""Server-side apply layer: validation + application of agent task results."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from synapse.storage.repos import note_id_for
from synapse.wikis.librarian import LibrarianQueue
from synapse.wikis.registry import WikiRegistry
from synapse.wikis.results import (
    RESULT_CONTRACTS,
    ResultError,
    apply_result,
    upsert_section,
)

from .conftest import FakeEmbeddings


@pytest.fixture
def env(cfg):
    registry = WikiRegistry(cfg, FakeEmbeddings(), None)
    registry.load()
    queue = LibrarianQueue(registry.meta.conn, cfg.librarian.claim_timeout_seconds)
    yield SimpleNamespace(registry=registry, queue=queue, cfg=cfg, ctx=registry.default)
    registry.stop_all()


def _write_note(ctx, rel, text):
    p = ctx.vault_root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    ctx.indexer.index_file(p)
    ctx.indexer.rebuild_edges()
    return note_id_for(rel)


def _task(task_type, payload, *, agent="fake-agent"):
    return {
        "id": "t-1", "wiki_id": "default", "task_type": task_type,
        "payload": payload, "status": "claimed", "claimed_by": agent,
        "claimed_at": 0.0, "completed_at": None, "result": None,
        "error": None, "created_at": 0.0,
    }


# ---------------------------------------------------------------- contracts
def test_result_contracts_cover_all_agent_task_types():
    assert set(RESULT_CONTRACTS) == {
        "summarize", "tag", "link", "extract",
        "enrich_index", "bridge", "digest", "curate",
    }
    for name, contract in RESULT_CONTRACTS.items():
        assert set(contract) == {"payload", "result", "example"}, name
        assert isinstance(contract["payload"], dict), name
        assert isinstance(contract["result"], dict), name
        assert isinstance(contract["example"], dict), name


def test_upsert_section_appends_and_replaces():
    body = "# T\n\nhello"
    out = upsert_section(body, "Summary", "First.")
    assert out.count("## Summary") == 1 and "First." in out
    out2 = upsert_section(out, "Summary", "Second.")
    assert out2.count("## Summary") == 1 and "Second." in out2 and "First." not in out2


# ---------------------------------------------------------------- summarize
def test_apply_summarize_writes_summary_section(env):
    nid = _write_note(env.ctx, "doc.md", "# Doc\n\nLong reference text.")
    task = _task("summarize", {"note_id": nid, "path": "doc.md"})
    applied = apply_result(env.registry, env.ctx, task, {"summary": "Two sentences."})
    assert applied == {"note_id": nid, "summary": "Two sentences."}
    text = (env.ctx.vault_root / "doc.md").read_text(encoding="utf-8")
    assert "## Summary" in text and "Two sentences." in text


def test_apply_summarize_rejects_empty_summary(env):
    nid = _write_note(env.ctx, "doc.md", "# Doc\n\nText.")
    task = _task("summarize", {"note_id": nid})
    with pytest.raises(ResultError):
        apply_result(env.registry, env.ctx, task, {"summary": "   "})
    with pytest.raises(ResultError):
        apply_result(env.registry, env.ctx, task, {})


def test_apply_summarize_missing_note(env):
    task = _task("summarize", {"note_id": "nope"})
    with pytest.raises(ResultError, match="not found"):
        apply_result(env.registry, env.ctx, task, {"summary": "S."})


# ---------------------------------------------------------------- tag
def test_apply_tag_merges_tags(env):
    nid = _write_note(env.ctx, "plain.md", "---\ntags: [old]\n---\n# Plain\n\nBody.")
    task = _task("tag", {"note_id": nid, "path": "plain.md"})
    applied = apply_result(env.registry, env.ctx, task, {"tags": ["alpha", "old", "beta"]})
    assert applied == {"note_id": nid, "tags": ["old", "alpha", "beta"]}
    note = env.ctx.repos.notes.get(nid)
    assert note.tags == ["old", "alpha", "beta"]
    assert "alpha" in (env.ctx.vault_root / "plain.md").read_text(encoding="utf-8")


def test_apply_tag_rejects_non_list(env):
    nid = _write_note(env.ctx, "p.md", "# P\n\nBody.")
    task = _task("tag", {"note_id": nid})
    with pytest.raises(ResultError, match="tags"):
        apply_result(env.registry, env.ctx, task, {"tags": "alpha"})


# ---------------------------------------------------------------- link
def test_apply_link_appends_related_section_and_edges(env):
    a = _write_note(env.ctx, "a.md", "# Alpha\n\nquantum cheese physics")
    _write_note(env.ctx, "b.md", "# Beta\n\nquantum cheese physics")
    task = _task("link", {"note_id": a, "path": "a.md"})
    applied = apply_result(env.registry, env.ctx, task, {"links": ["b.md"]})
    assert applied == {"note_id": a, "links": ["b.md"]}
    text = (env.ctx.vault_root / "a.md").read_text(encoding="utf-8")
    assert "## Related" in text and "[[b]]" in text
    linked = {
        e.dst for e in env.ctx.repos.edges.for_note(a)
        if e.edge_type == "link" and e.src == a
    }
    assert note_id_for("b.md") in linked


def test_apply_link_rejects_unknown_note_path(env):
    a = _write_note(env.ctx, "a.md", "# Alpha\n\nbody")
    task = _task("link", {"note_id": a})
    with pytest.raises(ResultError, match="no note"):
        apply_result(env.registry, env.ctx, task, {"links": ["ghost.md"]})


# ------------------------------------------------- not-yet-available handlers
@pytest.mark.parametrize("task_type", ["enrich_index", "bridge", "digest", "curate"])
def test_phase4_handlers_not_yet_available(env, task_type):
    task = _task(task_type, {})
    with pytest.raises(ResultError, match="not yet available"):
        apply_result(env.registry, env.ctx, task, {"anything": True})


# ---------------------------------------------------------------- legacy
def test_unknown_task_type_stores_result_verbatim(env):
    task = _task("ingest", {"note_id": "x"})
    assert apply_result(env.registry, env.ctx, task, {"freeform": 1}) == {"stored": True}


def test_non_dict_result_rejected(env):
    task = _task("summarize", {"note_id": "x"})
    with pytest.raises(ResultError, match="JSON object"):
        apply_result(env.registry, env.ctx, task, ["not", "a", "dict"])


# ---------------------------------------------------------------- fake agent
def test_fake_agent_canned_results_satisfy_apply_layer(env):
    """The helpers.py canned results must stay valid against the real apply layer."""
    from .helpers import _canned_result

    nid = _write_note(env.ctx, "c.md", "# C\n\nbody")
    for task_type in ("summarize", "tag"):
        task = _task(task_type, {"note_id": nid, "path": "c.md"})
        applied = apply_result(env.registry, env.ctx, task, _canned_result(task))
        assert applied["note_id"] == nid
```

- [ ] **Step 2: Run — expect import failure.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_results_apply.py -v
```

Expected: collection error — `ModuleNotFoundError: No module named 'synapse.wikis.results'`.

- [ ] **Step 3: Create `server/synapse/wikis/results.py`** (full file):

```python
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

import frontmatter

from ..graph.graph import invalidate as invalidate_graph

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
          actor=_actor(task), subject=note.rel_path)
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
          actor=_actor(task), subject=note.rel_path)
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
          actor=_actor(task), subject=note.rel_path)
    return {"note_id": note.id, "links": links}


def _not_yet_available(task_type: str):
    """Placeholder until the master-librarian phase lands these handlers."""

    def handler(registry, ctx, task, result):  # noqa: ARG001
        raise ResultError("handler not yet available")

    return handler


_HANDLERS = {
    "summarize": _apply_summarize,
    "tag": _apply_tag,
    "link": _apply_link,
    # Master-librarian handlers arrive in a later phase (Phase 4):
    "enrich_index": _not_yet_available("enrich_index"),
    "bridge": _not_yet_available("bridge"),
    "digest": _not_yet_available("digest"),
    "curate": _not_yet_available("curate"),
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
        return handler(registry, ctx, task, result)
```

- [ ] **Step 4: Create `server/tests/helpers.py`** (full file — the fake-agent helper per INTERFACES; the route only starts *applying* results in Task 8, but the helper is defined here and exercised end-to-end from Task 8 on):

```python
"""Test helpers: a fake HTTP librarian agent driving the real claim/complete cycle."""

from __future__ import annotations

AUTH = {"Authorization": "Bearer change-me-local-token"}


def _canned_result(task: dict) -> dict:
    """A valid result for each agent-facing task type (matches RESULT_CONTRACTS)."""
    payload = task.get("payload") or {}
    t = task["task_type"]
    if t == "summarize":
        target = payload.get("path") or payload.get("note_id") or "note"
        return {"summary": f"Canned summary of {target}."}
    if t == "tag":
        return {"tags": ["canned", "fake-agent"]}
    if t == "link":
        return {"links": [c["path"] for c in payload.get("candidates") or []]}
    if t == "extract":
        name = payload.get("source_path") or "file"
        return {
            "title": f"File: {name}",
            "tags": ["extracted"],
            "body": f"# {name}\n\nContents described by the fake agent.\n",
        }
    if t == "enrich_index":
        entries = payload.get("entries") or []
        keys = [e.get("key") or e.get("path") for e in entries if isinstance(e, dict)]
        return {"overview": "A canned overview.", "entries": {k: "One-liner." for k in keys if k}}
    if t == "bridge":
        return {"bridges": []}
    if t == "digest":
        return {"title": f"Digest {payload.get('date', '')}".strip(), "body": "## Canned digest\n\nNothing happened.\n"}
    if t == "curate":
        return {"findings": []}
    return {}


def fake_agent(client, *, wiki=None, types=None, agent="fake-agent", results=None, max_tasks=20):
    """Drive the real HTTP claim/complete cycle with canned per-type results.

    Claims via GET /api/librarian/tasks (wait=0 — tests never sleep) and
    completes via POST /api/librarian/complete/{id}. ``results`` optionally
    overrides the canned result per task type: a dict mapping task_type to
    either a result dict or a callable(task) -> result dict.
    Returns the JSON bodies of the completion responses, in claim order.
    """
    completed = []
    for _ in range(max_tasks):
        params = {"agent": agent, "wait": 0}
        if wiki:
            params["wiki"] = wiki
        if types:
            params["types"] = ",".join(types)
        task = client.get("/api/librarian/tasks", headers=AUTH, params=params).json()["task"]
        if task is None:
            break
        override = (results or {}).get(task["task_type"])
        result = override(task) if callable(override) else (override or _canned_result(task))
        r = client.post(
            f"/api/librarian/complete/{task['id']}", headers=AUTH, json={"result": result}
        )
        r.raise_for_status()
        completed.append(r.json())
    return completed
```

- [ ] **Step 5: Run — expect PASS.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_results_apply.py -v
```

Expected: 16 passed (the parametrized phase-4 test counts as 4).

- [ ] **Step 6: Full suite, then commit.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
cd /Users/huntmm04/projects/synapse && git add \
  server/synapse/wikis/results.py server/tests/test_results_apply.py server/tests/helpers.py \
  && git commit -m "feat(synapse): server-side apply layer (summarize/tag/link) + result contracts"
```

---

### Task 7: `extract` handler — file notes, concept ops, `extracted_hash`

**Files:**
- Modify: `server/synapse/wikis/results.py` (imports; new `_apply_extract`; `_HANDLERS` entry)
- Test: `server/tests/test_results_apply.py` (extract tests appended)

Background you must know (verified against the real sources):
- `server/synapse/ingest/apply.py:28-34` — `_safe_abs(path, vault_root)` strips leading `/`, forces `.md`, resolves, and raises `ValueError` on vault escape. `apply.py:42-46` — `_ensure_backlink(markdown, reference_wikilink)` appends `\n\nSource: [[{ref}]]\n` if missing. `apply.py:49-94` — `apply_plan(plan, indexer, vault_root, reference_wikilink)` consumes ops with keys `action`/`path`/`title`/`tags`/**`markdown`** (NOT `body` — the spec's concept ops use `body`, so we map `body` → `markdown`), enforces backlinks, indexes each touched file, calls `indexer.rebuild_edges()`, and returns `ApplyResult(created, appended, errors)`.
- `server/synapse/ingest/ingestor.py:77-80` — `IngestPlan(operations: List[dict], summary: str)`.
- `server/synapse/graph/indexer.py:151-154` — the indexer maps the frontmatter key **`source`** to `Note.source_ref`. So "server-owned `source_ref`" is written as `source: refs/{ref_id}` in frontmatter.
- `server/synapse/storage/repos.py:13-15` — `note_id_for(rel_path)`.
- `ctx.conn` is the per-wiki sqlite3 connection with `sqlite3.Row` row factory (`storage/db.py:23`).

- [ ] **Step 1: Write the failing tests.** Append to `server/tests/test_results_apply.py`:

```python
# ---------------------------------------------------------------- extract
_SOURCE_FILES_DDL = """
CREATE TABLE IF NOT EXISTS source_files (
  path TEXT PRIMARY KEY,
  content_hash TEXT NOT NULL,
  size INTEGER NOT NULL,
  ref_id TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'active',
  extracted_hash TEXT,
  last_seen REAL NOT NULL
)"""


def test_apply_extract_writes_file_note(env):
    payload = {
        "ref_id": "abc123def456",
        "source_path": "src/main.py",
        "download_url": "/files/abc123def456__main.py",
        "media_hint": "text",
        "text_excerpt": "print('hi')",
        "note_path": "files/src/main-py.md",
    }
    task = _task("extract", payload)
    result = {
        "title": "main.py entrypoint",
        "tags": ["python"],
        "body": "# main.py\n\nPrints a greeting.",
    }
    applied = apply_result(env.registry, env.ctx, task, result)
    rel = "files/src/main-py.md"
    assert applied["note_path"] == rel
    assert applied["note_id"] == note_id_for(rel)
    text = (env.ctx.vault_root / rel).read_text(encoding="utf-8")
    assert "kind: note" in text
    assert "source: refs/abc123def456" in text
    assert "Prints a greeting." in text
    note = env.ctx.repos.notes.get_by_path(rel)
    assert note is not None
    assert note.kind == "note"
    assert note.source_ref == "refs/abc123def456"
    assert note.title == "main.py entrypoint"
    assert note.tags == ["python"]


def test_apply_extract_replaces_body_on_reextract(env):
    payload = {
        "ref_id": "abc123def456", "source_path": "src/main.py",
        "note_path": "files/src/main-py.md",
    }
    apply_result(env.registry, env.ctx, _task("extract", payload),
                 {"title": "v1", "body": "First version body."})
    apply_result(env.registry, env.ctx, _task("extract", payload),
                 {"title": "v2", "body": "Second version body."})
    text = (env.ctx.vault_root / "files/src/main-py.md").read_text(encoding="utf-8")
    assert "Second version body." in text and "First version body." not in text
    assert "title: v2" in text


def test_apply_extract_applies_concept_ops_with_backlink(env):
    payload = {
        "ref_id": "abc123def456", "source_path": "src/main.py",
        "note_path": "files/src/main-py.md",
    }
    result = {
        "title": "main.py", "body": "Body.",
        "concepts": [
            {"action": "create", "path": "concepts/startup.md", "title": "Startup",
             "tags": ["architecture"], "body": "How the app boots."},
        ],
    }
    applied = apply_result(env.registry, env.ctx, _task("extract", payload), result)
    assert applied["created"] == ["concepts/startup.md"]
    text = (env.ctx.vault_root / "concepts/startup.md").read_text(encoding="utf-8")
    assert "How the app boots." in text
    assert "[[refs/abc123def456]]" in text  # backlink enforced by apply_plan


def test_apply_extract_rejects_traversal_note_path(env):
    payload = {"ref_id": "abc123def456", "note_path": "../evil.md"}
    with pytest.raises(ResultError, match="escapes"):
        apply_result(env.registry, env.ctx, _task("extract", payload),
                     {"title": "t", "body": "b"})


def test_apply_extract_requires_title_and_body(env):
    payload = {"ref_id": "abc123def456", "note_path": "files/x.md"}
    with pytest.raises(ResultError, match="title"):
        apply_result(env.registry, env.ctx, _task("extract", payload), {"body": "b"})
    with pytest.raises(ResultError, match="body"):
        apply_result(env.registry, env.ctx, _task("extract", payload), {"title": "t"})


def test_apply_extract_rejects_bad_concepts(env):
    payload = {"ref_id": "abc123def456", "note_path": "files/x.md"}
    with pytest.raises(ResultError, match="concept"):
        apply_result(env.registry, env.ctx, _task("extract", payload),
                     {"title": "t", "body": "b", "concepts": [{"action": "create"}]})


def test_apply_extract_sets_extracted_hash_when_table_exists(env):
    env.ctx.conn.execute(_SOURCE_FILES_DDL)
    env.ctx.conn.execute(
        "INSERT INTO source_files (path, content_hash, size, ref_id, state, last_seen) "
        "VALUES ('src/main.py', 'hash-1', 11, 'abc123def456', 'active', 0)"
    )
    env.ctx.conn.commit()
    payload = {
        "ref_id": "abc123def456", "source_path": "src/main.py",
        "note_path": "files/src/main-py.md",
    }
    apply_result(env.registry, env.ctx, _task("extract", payload), {"title": "t", "body": "b"})
    row = env.ctx.conn.execute(
        "SELECT extracted_hash FROM source_files WHERE ref_id='abc123def456'"
    ).fetchone()
    assert row["extracted_hash"] == "hash-1"


def test_apply_extract_survives_missing_source_files_table(env):
    # Vault-mode wikis (and pre-source-sync installs) have no source_files table.
    payload = {"ref_id": "abc123def456", "note_path": "files/x.md"}
    applied = apply_result(env.registry, env.ctx, _task("extract", payload),
                           {"title": "t", "body": "b"})
    assert applied["note_path"] == "files/x.md"


def test_apply_extract_emits_note_created_event(env):
    # Relies on Phase 1's EventLog (registry.events per INTERFACES).
    payload = {"ref_id": "abc123def456", "note_path": "files/new.md"}
    apply_result(env.registry, env.ctx, _task("extract", payload), {"title": "t", "body": "b"})
    events = env.registry.events.list(wiki="default", kinds=["note_created"])
    assert any(e["subject"] == "files/new.md" for e in events)
```

- [ ] **Step 2: Run — expect failure.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_results_apply.py -k extract -v
```

Expected: 9 FAILED. `extract` is not in `_HANDLERS`, so `apply_result` returns `{"stored": True}` → the first test fails with `KeyError: 'note_path'`; the `pytest.raises(ResultError)` tests fail with `Failed: DID NOT RAISE`.

- [ ] **Step 3: Implement.** In `server/synapse/wikis/results.py`:

(a) Extend the imports. Old:

```python
from __future__ import annotations

import logging
import re

import frontmatter

from ..graph.graph import invalidate as invalidate_graph
```

New:

```python
from __future__ import annotations

import logging
import re
import sqlite3
from pathlib import Path

import frontmatter
import yaml

from ..graph.graph import invalidate as invalidate_graph
from ..ingest.apply import _ensure_backlink, _safe_abs, apply_plan
from ..ingest.ingestor import IngestPlan
from ..storage.repos import note_id_for
```

(b) Add `_apply_extract` immediately after `_apply_link`:

```python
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
          meta={"ref_id": ref_id.strip(), "concepts": len(created) + len(appended)})
    return {
        "note_id": note_id_for(rel), "note_path": rel,
        "created": created, "appended": appended, "errors": errors,
    }
```

(c) Register it — in `_HANDLERS`, old:

```python
_HANDLERS = {
    "summarize": _apply_summarize,
    "tag": _apply_tag,
    "link": _apply_link,
```

new:

```python
_HANDLERS = {
    "summarize": _apply_summarize,
    "tag": _apply_tag,
    "link": _apply_link,
    "extract": _apply_extract,
```

- [ ] **Step 4: Run — expect PASS.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_results_apply.py -v
```

Expected: 25 passed.

- [ ] **Step 5: Full suite, then commit.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
cd /Users/huntmm04/projects/synapse && git add \
  server/synapse/wikis/results.py server/tests/test_results_apply.py \
  && git commit -m "feat(synapse): extract handler writes file notes, concept ops, extracted_hash"
```

---

### Task 8: Complete-route rewiring — 404/409/422 + apply + `requeue_extract`

**Files:**
- Modify: `server/synapse/wikis/librarian.py:19` (`TASK_TYPES`), `:56-66` (`LibrarianQueue.enqueue` — emit `task_queued`), and append `requeue_extract` after `enqueue_after_ingest` (end of file, after line 209)
- Modify: `server/synapse/api/librarian_routes.py:7-17` (imports), `:53-60` (`complete_task`)
- Test: `server/tests/test_wikis.py` (update `test_librarian_claim_and_complete` at lines 190–220 and `test_librarian_failure_and_filters` at lines 223–248; new tests appended)

- [ ] **Step 1: Write/update the failing tests.** In `server/tests/test_wikis.py`:

(a) Replace `test_librarian_claim_and_complete` (lines 190–220). Old code ends with:

```python
    done = client.post(
        f"/api/librarian/complete/{task_id}", headers=AUTH,
        json={"result": {"summary": "done"}},
    ).json()
    assert done["status"] == "done"
    assert done["result"] == {"summary": "done"}

    # Completing twice conflicts; unknown task 404s.
    assert (
        client.post(f"/api/librarian/complete/{task_id}", headers=AUTH, json={}).status_code == 409
    )
    assert client.post("/api/librarian/complete/nope", headers=AUTH, json={}).status_code == 404

    counts = client.get("/api/librarian/queue", headers=AUTH).json()["counts"]
    assert counts["done"] == 1
```

New full test (the result is now *applied* server-side, so the task must target a real note):

```python
def test_librarian_claim_and_complete(client):
    note = client.post(
        "/api/notes", headers=AUTH, json={"path": "n1.md", "content": "# N1\n\nBody text."}
    ).json()
    r = client.post(
        "/api/librarian/tasks", headers=AUTH,
        json={"task_type": "summarize", "payload": {"note_id": note["id"], "path": "n1.md"}},
    )
    assert r.status_code == 201, r.text
    task_id = r.json()["id"]

    claimed = client.get("/api/librarian/tasks?agent=test-agent", headers=AUTH).json()["task"]
    assert claimed["id"] == task_id
    assert claimed["status"] == "claimed"
    assert claimed["claimed_by"] == "test-agent"

    # Queue is empty for the next poller while the task is claimed.
    assert client.get("/api/librarian/tasks", headers=AUTH).json()["task"] is None

    r = client.post(
        f"/api/librarian/complete/{task_id}", headers=AUTH,
        json={"result": {"summary": "done"}},
    )
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["task"]["status"] == "done"
    assert out["task"]["result"] == {"summary": "done"}
    assert out["applied"] == {"note_id": note["id"], "summary": "done"}
    # The apply layer wrote the Summary section into the note file.
    content = client.get(f"/api/notes/{note['id']}", headers=AUTH).json()["content"]
    assert "## Summary" in content and "done" in content

    # Completing twice conflicts; unknown task 404s.
    assert (
        client.post(f"/api/librarian/complete/{task_id}", headers=AUTH, json={}).status_code == 409
    )
    assert client.post("/api/librarian/complete/nope", headers=AUTH, json={}).status_code == 404

    counts = client.get("/api/librarian/queue", headers=AUTH).json()["counts"]
    assert counts["done"] == 1
```

(b) In `test_librarian_failure_and_filters` (lines 223–248), the error-path response is now `{"task": ..., "applied": None}`. Old:

```python
    failed = client.post(
        f"/api/librarian/complete/{t['id']}", headers=AUTH, json={"error": "boom"}
    ).json()
    assert failed["status"] == "failed" and failed["error"] == "boom"
```

New:

```python
    failed = client.post(
        f"/api/librarian/complete/{t['id']}", headers=AUTH, json={"error": "boom"}
    ).json()
    assert failed["task"]["status"] == "failed" and failed["task"]["error"] == "boom"
    assert failed["applied"] is None
```

(c) Append these new tests at the end of the file:

```python
def test_task_types_match_interfaces():
    from synapse.wikis.librarian import TASK_TYPES

    assert TASK_TYPES == (
        "summarize", "tag", "link", "extract", "enrich_index",
        "bridge", "digest", "curate", "ingest",
    )


def test_requeue_extract_increments_then_gives_up(queue):
    from synapse.wikis.librarian import requeue_extract

    task = {"wiki_id": "default", "task_type": "extract",
            "payload": {"ref_id": "r1", "note_path": "files/x.md"}}
    t1 = requeue_extract(queue, task)
    assert t1["payload"]["attempts"] == 1 and t1["status"] == "pending"
    t2 = requeue_extract(queue, t1)
    assert t2["payload"]["attempts"] == 2
    t3 = requeue_extract(queue, t2)
    assert t3["payload"]["attempts"] == 3
    assert requeue_extract(queue, t3) is None


def test_complete_invalid_result_keeps_task_claimed(client):
    """422 regression: a bad result must NOT fail or requeue the task."""
    note = client.post(
        "/api/notes", headers=AUTH, json={"path": "t.md", "content": "# T\n\nbody"}
    ).json()
    client.post(
        "/api/librarian/tasks", headers=AUTH,
        json={"task_type": "tag", "payload": {"note_id": note["id"], "path": "t.md"}},
    )
    claimed = client.get("/api/librarian/tasks?agent=a1", headers=AUTH).json()["task"]

    # Empty body: neither result nor error -> 422, still claimed.
    assert client.post(
        f"/api/librarian/complete/{claimed['id']}", headers=AUTH, json={}
    ).status_code == 422

    # Schema-invalid result -> 422 with reason, still claimed by a1.
    r = client.post(
        f"/api/librarian/complete/{claimed['id']}", headers=AUTH,
        json={"result": {"tags": "not-a-list"}},
    )
    assert r.status_code == 422
    assert "tags" in r.json()["detail"]
    tasks = client.get("/api/librarian/queue", headers=AUTH).json()["tasks"]
    row = next(t for t in tasks if t["id"] == claimed["id"])
    assert row["status"] == "claimed" and row["claimed_by"] == "a1"

    # The agent fixes the result and re-posts successfully.
    r = client.post(
        f"/api/librarian/complete/{claimed['id']}", headers=AUTH,
        json={"result": {"tags": ["fixed"]}},
    )
    assert r.status_code == 200
    assert r.json()["task"]["status"] == "done"
    assert "fixed" in client.get(f"/api/notes/{note['id']}", headers=AUTH).json()["tags"]


def test_extract_error_requeues_then_gives_up(client):
    client.post(
        "/api/librarian/tasks", headers=AUTH,
        json={"task_type": "extract",
              "payload": {"ref_id": "abc123", "note_path": "files/x.md"}},
    )
    attempts_seen = []
    for _ in range(4):
        t = client.get("/api/librarian/tasks?types=extract&agent=e1", headers=AUTH).json()["task"]
        assert t is not None, "extract task should have been requeued"
        attempts_seen.append(t["payload"].get("attempts", 0))
        r = client.post(f"/api/librarian/complete/{t['id']}", headers=AUTH, json={"error": "boom"})
        assert r.status_code == 200
        assert r.json()["task"]["status"] == "failed"
    assert attempts_seen == [0, 1, 2, 3]
    # Fourth failure (attempts=3) is final: nothing left to claim.
    assert client.get("/api/librarian/tasks?types=extract", headers=AUTH).json()["task"] is None


def test_complete_emits_task_events(client):
    """task_completed / task_failed events (relies on Phase 1's EventLog)."""
    note = client.post(
        "/api/notes", headers=AUTH, json={"path": "ev.md", "content": "# Ev\n\nbody"}
    ).json()
    client.post(
        "/api/librarian/tasks", headers=AUTH,
        json={"task_type": "tag", "payload": {"note_id": note["id"], "path": "ev.md"}},
    )
    t = client.get("/api/librarian/tasks?agent=evt", headers=AUTH).json()["task"]
    client.post(f"/api/librarian/complete/{t['id']}", headers=AUTH,
                json={"result": {"tags": ["x"]}})
    events = client.app.state.registry.events.list(wiki="default", kinds=["task_completed"])
    assert any(e["subject"] == t["id"] for e in events)

    client.post("/api/librarian/tasks", headers=AUTH,
                json={"task_type": "digest", "payload": {}})
    t2 = client.get("/api/librarian/tasks?types=digest&agent=evt", headers=AUTH).json()["task"]
    client.post(f"/api/librarian/complete/{t2['id']}", headers=AUTH, json={"error": "nope"})
    events = client.app.state.registry.events.list(wiki="default", kinds=["task_failed"])
    assert any(e["subject"] == t2["id"] for e in events)


def test_enqueue_emits_task_queued_event(client):
    """Every enqueue lands a task_queued event in the feed (Phase 1 EventLog)."""
    r = client.post("/api/librarian/tasks", headers=AUTH,
                    json={"task_type": "digest", "payload": {}})
    assert r.status_code == 201
    task_id = r.json()["id"]
    feed = client.get("/api/events?kinds=task_queued", headers=AUTH).json()["events"]
    hit = next(e for e in feed if e["subject"] == task_id)
    assert hit["wiki_id"] == "default"
    assert hit["line"] == "queued digest for default"
```

- [ ] **Step 2: Run — expect failure.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_wikis.py -k "librarian or complete or extract_error or task_types or requeue or task_queued" -v
```

Expected failures:
- `test_task_types_match_interfaces` → `AssertionError` (tuple is the old 5-type one)
- `test_requeue_extract_increments_then_gives_up` → `ImportError: cannot import name 'requeue_extract'`
- `test_librarian_claim_and_complete` → `KeyError: 'task'` (old route returns the bare task dict)
- `test_librarian_failure_and_filters` → `KeyError: 'task'`
- `test_complete_invalid_result_keeps_task_claimed` → `assert 200 == 422`
- `test_extract_error_requeues_then_gives_up` → `400` on enqueue (`unknown task_type 'extract'`) then `assert t is not None` fails
- `test_complete_emits_task_events` → no `task_completed` events / `AssertionError`
- `test_enqueue_emits_task_queued_event` → `StopIteration` (nothing emits `task_queued` yet, so the filtered feed is empty)

- [ ] **Step 3: Update `server/synapse/wikis/librarian.py`.**

(a) Line 19, old:

```python
TASK_TYPES = ("summarize", "tag", "link", "ingest", "digest")
```

new (per INTERFACES — "ingest" kept for legacy enqueues):

```python
TASK_TYPES = ("summarize", "tag", "link", "extract", "enrich_index",
              "bridge", "digest", "curate", "ingest")   # "ingest" kept for legacy enqueues
```

(b) Append at the end of the file (after `enqueue_after_ingest`, line 209):

```python
def requeue_extract(queue: LibrarianQueue, task: dict) -> Optional[dict]:
    """Re-enqueue a failed extract task with attempts+1; None once attempts hit 3.

    The attempt counter lives in the payload so HTTP agents can see it and the
    queue table needs no new columns (spec §8: up to 3 re-queues, then the
    source-mode reconciler marks the file failed)."""
    payload = dict(task.get("payload") or {})
    attempts = payload.get("attempts", 0)
    if not isinstance(attempts, int):
        attempts = 0
    if attempts >= 3:
        return None
    payload["attempts"] = attempts + 1
    return queue.enqueue(task["wiki_id"], "extract", payload)
```

(c) Emit `task_queued` from `enqueue` — the queue table lives in meta.db right next to Phase 1's `events` table, so the feed entry rides the queue's own connection (`main.py` builds the queue on `registry.meta.conn`, the same connection `registry.events` uses). Replace the `enqueue` method (lines 56–66). Old:

```python
    def enqueue(self, wiki_id: str, task_type: str, payload: dict) -> dict:
        if task_type not in TASK_TYPES:
            raise ValueError(f"unknown task_type {task_type!r}")
        task_id = str(uuid.uuid4())
        self.conn.execute(
            "INSERT INTO librarian_queue (id, wiki_id, task_type, payload, status, created_at) "
            "VALUES (?, ?, ?, ?, 'pending', ?)",
            (task_id, wiki_id, task_type, json.dumps(payload), time.time()),
        )
        self.conn.commit()
        return self.get(task_id)
```

New:

```python
    def enqueue(self, wiki_id: str, task_type: str, payload: dict) -> dict:
        if task_type not in TASK_TYPES:
            raise ValueError(f"unknown task_type {task_type!r}")
        task_id = str(uuid.uuid4())
        self.conn.execute(
            "INSERT INTO librarian_queue (id, wiki_id, task_type, payload, status, created_at) "
            "VALUES (?, ?, ?, ?, 'pending', ?)",
            (task_id, wiki_id, task_type, json.dumps(payload), time.time()),
        )
        self.conn.commit()
        # Feed entry on the same meta.db connection. Local import keeps the
        # librarian<->events module edge lazy; EventLog.emit never raises
        # (Phase 1), so a broken feed cannot break an enqueue.
        from .events import EventLog

        EventLog(self.conn).emit(
            wiki_id, "task_queued", f"queued {task_type} for {wiki_id}", subject=task_id
        )
        return self.get(task_id)
```

- [ ] **Step 4: Rewire the complete route.** In `server/synapse/api/librarian_routes.py`:

(a) Imports — old (lines 7–17):

```python
from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from .auth import require_token

log = logging.getLogger(__name__)
```

new:

```python
from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from ..wikis.librarian import requeue_extract
from ..wikis.results import ResultError, apply_result
from .auth import require_token

log = logging.getLogger(__name__)
```

(b) Add this helper right after the existing `_queue` helper (after line 26):

```python
def _emit_event(request: Request, wiki_id: str, kind: str, line: str, *,
                actor: str = "server", subject=None, meta=None) -> None:
    """Emit an event if the registry has an EventLog (Phase 1); never raises."""
    reg = getattr(request.app.state, "registry", None)
    events = getattr(reg, "events", None)
    if events is None:
        return
    try:
        events.emit(wiki_id, kind, line, actor=actor, subject=subject, meta=meta)
    except Exception:  # noqa: BLE001
        log.exception("event emit failed")
```

(c) Replace `complete_task` (lines 53–60). Old:

```python
@router.post("/complete/{task_id}")
def complete_task(request: Request, task_id: str, body: CompleteRequest) -> dict:
    try:
        return _queue(request).complete(task_id, result=body.result, error=body.error)
    except KeyError:
        raise HTTPException(status_code=404, detail="task not found")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
```

New:

```python
@router.post("/complete/{task_id}")
def complete_task(request: Request, task_id: str, body: CompleteRequest) -> dict:
    """Apply an agent's result server-side, or record its failure.

    404 unknown task; 409 task not claimed (or already finished); 422 invalid
    result — the task STAYS claimed so the agent can fix and re-post (or time
    out back to pending). Errors complete the task as failed; failed extract
    tasks are re-enqueued up to 3 attempts.
    """
    queue = _queue(request)
    task = queue.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    actor = f"agent:{task.get('claimed_by') or 'anonymous'}"

    if body.error:
        try:
            done = queue.complete(task_id, error=body.error)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        requeued = None
        if task["task_type"] == "extract":
            requeued = requeue_extract(queue, task)
        _emit_event(
            request, task["wiki_id"], "task_failed",
            f"{task['task_type']} task failed: {body.error}"[:200],
            actor=actor, subject=task_id,
            meta={"requeued": requeued["id"] if requeued else None},
        )
        return {"task": done, "applied": None}

    if task["status"] != "claimed":
        raise HTTPException(
            status_code=409, detail=f"task is not claimed (status: {task['status']})"
        )
    if body.result is None:
        # Stays claimed: the agent must send a result or an error.
        raise HTTPException(status_code=422, detail="provide result or error")

    reg = getattr(request.app.state, "registry", None)
    if reg is None:
        raise HTTPException(status_code=503, detail="wiki registry unavailable")
    try:
        ctx = reg.get(task["wiki_id"])
    except KeyError:
        raise HTTPException(status_code=404, detail=f"wiki {task['wiki_id']!r} not found")

    try:
        applied = apply_result(reg, ctx, task, body.result)
    except ResultError as exc:
        # Task stays claimed; the agent can fix the result and re-post.
        raise HTTPException(status_code=422, detail=str(exc))
    done = queue.complete(task_id, result=body.result)
    _emit_event(
        request, task["wiki_id"], "task_completed",
        f"{task['task_type']} task completed", actor=actor, subject=task_id,
    )
    return {"task": done, "applied": applied}
```

- [ ] **Step 5: Run — expect PASS.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_wikis.py -v
```

Expected: all pass (the Task 5 activity test still passes — its `{"result": {"tags": ["seen"]}}` completion now also applies cleanly against the real note).

- [ ] **Step 6: Full suite, then commit.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
cd /Users/huntmm04/projects/synapse && git add \
  server/synapse/wikis/librarian.py server/synapse/api/librarian_routes.py \
  server/tests/test_wikis.py \
  && git commit -m "feat(synapse): typed complete route with 404/409/422 + extract requeue"
```

---

### Task 9: Long-poll `wait` param on `GET /api/librarian/tasks`

**Files:**
- Modify: `server/synapse/api/librarian_routes.py:40-50` (`poll_task` — becomes async; `wait` param) and the module imports
- Test: `server/tests/test_wikis.py` (poll tests appended)

Tests always use `wait=0` (the default) so the suite never sleeps — except the single 1-second timeout test below, which is the point of the feature.

- [ ] **Step 1: Write the failing tests.** Append to `server/tests/test_wikis.py` (also add `import time` to the file's imports, after `import subprocess`):

```python
def test_poll_wait_returns_task_without_sleeping(client):
    client.post("/api/librarian/tasks", headers=AUTH,
                json={"task_type": "digest", "payload": {}})
    t0 = time.monotonic()
    r = client.get("/api/librarian/tasks?wait=60", headers=AUTH)
    assert r.json()["task"] is not None
    assert time.monotonic() - t0 < 0.5  # no sleep when a task is waiting


def test_poll_wait_times_out_after_wait_seconds(client):
    t0 = time.monotonic()
    r = client.get("/api/librarian/tasks?wait=1", headers=AUTH)
    assert r.json() == {"task": None}
    assert time.monotonic() - t0 >= 0.9  # held the request ~1s


def test_poll_wait_rejects_negative(client):
    assert client.get("/api/librarian/tasks?wait=-1", headers=AUTH).status_code == 422


def test_claim_emits_task_claimed_event(client):
    client.post("/api/librarian/tasks", headers=AUTH,
                json={"task_type": "digest", "payload": {}})
    t = client.get("/api/librarian/tasks?agent=evt2", headers=AUTH).json()["task"]
    events = client.app.state.registry.events.list(wiki="default", kinds=["task_claimed"])
    assert any(e["subject"] == t["id"] for e in events)
```

- [ ] **Step 2: Run — expect failure.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_wikis.py -k "poll_wait or task_claimed_event" -v
```

Expected: `test_poll_wait_times_out_after_wait_seconds` FAILED (`assert ... >= 0.9` — the old route ignores `wait` and returns immediately); `test_poll_wait_rejects_negative` FAILED (`assert 200 == 422`); `test_claim_emits_task_claimed_event` FAILED (no events). `test_poll_wait_returns_task_without_sleeping` may already pass — that is fine; it pins the no-sleep fast path.

- [ ] **Step 3: Implement.** In `server/synapse/api/librarian_routes.py`:

(a) Add to the imports (below `import logging`):

```python
import asyncio
import time
```

(b) Replace `poll_task`. Old (lines 40–50):

```python
@router.get("/tasks")
def poll_task(
    request: Request,
    wiki: Optional[str] = Query(default=None, description="restrict to one wiki"),
    agent: str = Query(default="anonymous", description="agent identifier"),
    types: Optional[str] = Query(default=None, description="comma-separated task types"),
) -> dict:
    """Claim and return the next pending task (oldest first), or ``{"task": null}``."""
    type_list = [t.strip() for t in types.split(",") if t.strip()] if types else None
    task = _queue(request).claim_next(wiki_id=wiki, agent=agent, types=type_list)
    return {"task": task}
```

New:

```python
@router.get("/tasks")
async def poll_task(
    request: Request,
    wiki: Optional[str] = Query(default=None, description="restrict to one wiki"),
    agent: str = Query(default="anonymous", description="agent identifier"),
    types: Optional[str] = Query(default=None, description="comma-separated task types"),
    wait: int = Query(default=0, ge=0,
                      description="long-poll seconds (clamped to 60); 0 returns immediately"),
) -> dict:
    """Claim and return the next pending task (oldest first), or ``{"task": null}``.

    With ``wait > 0`` the request is held for up to ``wait`` seconds (max 60),
    re-checking the queue once per second, so agents do not hammer the server.
    Tests use ``wait=0`` (the default) — the suite never sleeps here.
    """
    type_list = [t.strip() for t in types.split(",") if t.strip()] if types else None
    queue = _queue(request)
    deadline = time.monotonic() + min(wait, 60)
    task = queue.claim_next(wiki_id=wiki, agent=agent, types=type_list)
    while task is None and time.monotonic() < deadline:
        await asyncio.sleep(1.0)
        task = queue.claim_next(wiki_id=wiki, agent=agent, types=type_list)
    if task is not None:
        _emit_event(
            request, task["wiki_id"], "task_claimed",
            f"{task['task_type']} task claimed by {agent}",
            actor=f"agent:{agent}", subject=task["id"],
        )
    return {"task": task}
```

- [ ] **Step 4: Run — expect PASS** (the timeout test takes ~1s by design).

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_wikis.py -k "poll_wait or task_claimed_event" -v
```

- [ ] **Step 5: Full suite, then commit.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
cd /Users/huntmm04/projects/synapse && git add \
  server/synapse/api/librarian_routes.py server/tests/test_wikis.py \
  && git commit -m "feat(synapse): long-poll wait param for librarian task claims"
```

---

### Task 10: `GET /api/librarian/help` — machine-readable agent contract

**Files:**
- Modify: `server/synapse/api/librarian_routes.py` (imports; new route after `view_queue`)
- Test: `server/tests/test_wikis.py` (help test appended)

- [ ] **Step 1: Write the failing test.** Append to `server/tests/test_wikis.py`:

```python
def test_help_documents_every_task_type(client):
    from synapse.wikis.librarian import TASK_TYPES

    r = client.get("/api/librarian/help", headers=AUTH)
    assert r.status_code == 200
    data = r.json()
    # Every claimable type except the legacy "ingest" is documented.
    assert set(data["task_types"]) == set(TASK_TYPES) - {"ingest"}
    for name, contract in data["task_types"].items():
        assert {"payload", "result", "example"} <= set(contract), name
    assert data["auth"]["header"].startswith("Authorization")
    assert "claim" in data["endpoints"] and "complete" in data["endpoints"]
```

- [ ] **Step 2: Run — expect failure.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_wikis.py::test_help_documents_every_task_type -v
```

Expected: FAILED — `assert 404 == 200` (route does not exist; `/api/*` is never SPA-fallbacked).

- [ ] **Step 3: Implement.** In `server/synapse/api/librarian_routes.py`:

(a) Extend the results import. Old:

```python
from ..wikis.results import ResultError, apply_result
```

new:

```python
from ..wikis.results import RESULT_CONTRACTS, ResultError, apply_result
```

(b) Append after `view_queue` (end of file):

```python
@router.get("/help")
def agent_help(request: Request) -> dict:
    """Machine-readable agent contract: a cold agent needs nothing out-of-band.

    Poll, read, work: every task type's payload shape, result schema, and a
    worked example, plus auth and endpoint notes (spec §5.2).
    """
    return {
        "task_types": RESULT_CONTRACTS,
        "auth": {
            "header": "Authorization: Bearer <token>",
            "alternatives": ["X-Synapse-Token: <token>", "?token=<token>"],
            "note": "Use the server's configured auth token; auth is disabled "
                    "when the configured token is empty.",
        },
        "endpoints": {
            "claim": "GET /api/librarian/tasks?wiki=&agent=<name>&types=<csv>&wait=<seconds, max 60>",
            "complete": 'POST /api/librarian/complete/{task_id} with JSON '
                        '{"result": {...}} or {"error": "..."} — 422 means fix '
                        "the result and re-post (the task stays claimed)",
            "enqueue": 'POST /api/librarian/tasks with JSON {"wiki_id", "task_type", "payload"}',
            "queue": "GET /api/librarian/queue?wiki=&limit=",
            "activity": "GET /api/librarian/activity",
            "help": "GET /api/librarian/help",
        },
    }
```

- [ ] **Step 4: Run — expect PASS**, then full suite, then commit.

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_wikis.py::test_help_documents_every_task_type -v
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
cd /Users/huntmm04/projects/synapse && git add \
  server/synapse/api/librarian_routes.py server/tests/test_wikis.py \
  && git commit -m "feat(synapse): GET /api/librarian/help serves the agent contract"
```

---

### Task 11: Upload/ingest no-LLM fallback — reference + `extract` task instead of 503

**Files:**
- Modify: `server/synapse/ingest/pipeline.py:84-127` (split `ingest_upload` into `store_reference()` + LLM half; `ingest_upload` signature unchanged)
- Modify: `server/synapse/api/routes.py:291-321` (upload) and `:379-400` (ingest_text) + new helpers
- Test: `server/tests/test_ingest.py` (store_reference unit test), `server/tests/test_wikis.py` (fallback + e2e tests)

- [ ] **Step 1: Write the failing tests.**

(a) Append to `server/tests/test_ingest.py`:

```python
def test_store_reference_writes_original_and_reference_note(indexer, vault, tmp_path):
    from synapse.ingest.pipeline import store_reference

    refs_dir = tmp_path / "refs-unit"
    stored = store_reference(
        data=b"hello bytes", filename="My Doc.txt",
        indexer=indexer, vault_root=vault, refs_dir=refs_dir,
    )
    assert stored.stored_path.read_bytes() == b"hello bytes"
    assert stored.stored_name == f"{stored.ref_id}__My-Doc.txt"
    assert stored.reference_path == f"refs/{stored.ref_id}.md"
    assert stored.reference_wikilink == f"refs/{stored.ref_id}"
    text = (vault / stored.reference_path).read_text(encoding="utf-8")
    assert "kind: reference" in text
    assert f"/files/{stored.stored_name}" in text
```

(b) Append to `server/tests/test_wikis.py`:

```python
# ------------------------------------------------- upload: no-LLM fallback
@pytest.fixture
def no_llm_client(cfg, monkeypatch):
    monkeypatch.setattr(main, "get_provider", lambda _c: FakeEmbeddings())
    monkeypatch.setattr(main, "_build_ingestor", lambda _c: None)
    app = main.create_app(cfg)
    with TestClient(app) as c:
        yield c


def test_upload_without_llm_queues_extract(no_llm_client):
    files = {"file": ("My Report.txt", b"plain text about gears", "text/plain")}
    r = no_llm_client.post("/api/upload", headers=AUTH, files=files)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["summary"] == "queued for agent extraction"
    assert body["reference_id"]
    assert body["created"] == [] and body["errors"] == []
    # The reference note exists in the vault.
    notes = no_llm_client.get("/api/notes", headers=AUTH).json()
    assert any(n["path"] == body["reference_path"] for n in notes)
    # An extract task is pending, carrying the agent-contract payload.
    q = no_llm_client.get("/api/librarian/queue", headers=AUTH).json()
    extract_tasks = [t for t in q["tasks"] if t["task_type"] == "extract"]
    assert len(extract_tasks) == 1
    p = extract_tasks[0]["payload"]
    assert p["ref_id"] == body["reference_id"]
    assert p["note_path"] == "files/my-report-txt.md"
    assert p["media_hint"] == "text"
    assert "gears" in p["text_excerpt"]
    assert p["download_url"].startswith("/files/")
    assert p["source_path"] == "My Report.txt"
    assert p["attempts"] == 0


def test_ingest_text_without_llm_queues_extract(no_llm_client):
    r = no_llm_client.post(
        "/api/ingest", headers=AUTH, json={"filename": "memo.txt", "text": "memo body"}
    )
    assert r.status_code == 200, r.text
    assert r.json()["summary"] == "queued for agent extraction"
    q = no_llm_client.get("/api/librarian/queue", headers=AUTH).json()
    assert any(t["task_type"] == "extract" for t in q["tasks"])


def test_upload_extract_e2e_with_fake_agent(no_llm_client):
    """Full loop: upload (no LLM) -> extract queued -> fake agent claims and
    completes over real HTTP -> server applies the file note."""
    from .helpers import fake_agent

    files = {"file": ("notes.txt", b"text content", "text/plain")}
    r = no_llm_client.post("/api/upload", headers=AUTH, files=files)
    assert r.status_code == 200, r.text
    completed = fake_agent(no_llm_client, types=["extract"])
    assert len(completed) == 1
    assert completed[0]["task"]["status"] == "done"
    note_path = completed[0]["applied"]["note_path"]
    assert note_path == "files/notes-txt.md"
    notes = no_llm_client.get("/api/notes", headers=AUTH).json()
    hit = next(n for n in notes if n["path"] == note_path)
    assert hit["kind"] == "note"
```

- [ ] **Step 2: Run — expect failure.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_ingest.py::test_store_reference_writes_original_and_reference_note "tests/test_wikis.py::test_upload_without_llm_queues_extract" "tests/test_wikis.py::test_ingest_text_without_llm_queues_extract" "tests/test_wikis.py::test_upload_extract_e2e_with_fake_agent" -v
```

Expected: 4 FAILED — `ImportError: cannot import name 'store_reference'`; the three route tests get `assert 503 == 200` (`ingestion unavailable: no LLM API key configured ...`).

- [ ] **Step 3: Refactor the pipeline.** In `server/synapse/ingest/pipeline.py`, replace `ingest_upload` (lines 84–127) with the split below. Old:

```python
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
    refs_dir = Path(refs_dir).expanduser().resolve()
    refs_dir.mkdir(parents=True, exist_ok=True)

    ref_id = uuid.uuid4().hex[:12]
    stored_name = f"{ref_id}__{_safe_name(filename)}"
    stored_path = refs_dir / stored_name
    stored_path.write_bytes(data)

    # 2. reference node (a neuron standing in for the source file)
    ref_rel = _write_reference_node(vault_root, ref_id, filename, stored_name)
    indexer.index_file(vault_root / ref_rel)
    reference_wikilink = ref_rel[:-3]  # drop .md -> "refs/<id>"

    # 3. extract content for the LLM
    extracted = extract(stored_path, filename=filename)

    # 4. plan via Claude
    plan = ingestor.plan(extracted, repos.notes.list(), reference_wikilink)

    # 5. apply + rebuild graph
    applied = apply_plan(plan, indexer, vault_root, reference_wikilink)
    invalidate_graph()

    return IngestSummary(
        reference_id=ref_id,
        reference_path=ref_rel,
        original_filename=filename,
        created=applied.created,
        appended=applied.appended,
        errors=applied.errors,
        summary=plan.summary,
    )
```

New (also keep the existing `@dataclass`-style imports — `dataclass, field` are already imported at the top of the file):

```python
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
```

- [ ] **Step 4: Wire the fallback into the routes.** In `server/synapse/api/routes.py`:

(a) Add these helpers right after `_enqueue_librarian_followups` (after line 321; `re` and `Path` are already imported at the top of the file):

```python
_NOTE_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _upload_note_path(filename: str) -> str:
    """files/<slugified filename>.md — mirrors the source-mode file-note layout."""
    slug = _NOTE_SLUG_RE.sub("-", filename.lower()).strip("-") or "file"
    return f"files/{slug}.md"


def _media_hint(filename: str) -> str:
    from ..ingest.extract import IMAGE_EXTS, TEXT_EXTS

    ext = Path(filename).suffix.lower()
    if ext in TEXT_EXTS:
        return "text"
    if ext == ".pdf":
        return "pdf"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in (".docx", ".pptx", ".xlsx"):
        return "office"
    return "unknown"


def _fallback_extract_upload(request: Request, wiki: str, st, data: bytes, filename: str) -> UploadResponse:
    """No LLM key: store the reference and queue an ``extract`` task for an
    HTTP librarian agent instead of failing with 503 (spec §5.2)."""
    queue = _librarian(request)
    if queue is None:
        raise HTTPException(
            status_code=503,
            detail="ingestion unavailable: no LLM key and the librarian queue is disabled",
        )
    from ..ingest.pipeline import store_reference

    stored = store_reference(
        data=data, filename=filename, indexer=st.indexer,
        vault_root=st.vault_root, refs_dir=st.refs_dir,
    )
    invalidate_graph()
    hint = _media_hint(filename)
    excerpt = data.decode("utf-8", errors="replace")[:2000] if hint == "text" else ""
    queue.enqueue(
        wiki,
        "extract",
        {
            "ref_id": stored.ref_id,
            "source_path": filename,
            "download_url": f"/files/{stored.stored_name}",
            "media_hint": hint,
            "text_excerpt": excerpt,
            "note_path": _upload_note_path(filename),
            "attempts": 0,
        },
    )
    return UploadResponse(
        reference_id=stored.ref_id,
        reference_path=stored.reference_path,
        original_filename=filename,
        created=[], appended=[], errors=[],
        summary="queued for agent extraction",
    )
```

(b) Update `upload` (lines 292–312). Old beginning:

```python
@router.post("/upload", response_model=UploadResponse)
async def upload(request: Request, file: UploadFile = File(...), wiki: str = WIKI_PARAM) -> UploadResponse:
    st = _ctx(request, wiki)
    if getattr(st, "ingestor", None) is None:
        raise HTTPException(
            status_code=503,
            detail="ingestion unavailable: no LLM API key configured (set ANTHROPIC_API_KEY or OPENAI_API_KEY)",
        )
    data = await file.read()
    summary = ingest_upload(
```

New beginning:

```python
@router.post("/upload", response_model=UploadResponse)
async def upload(request: Request, file: UploadFile = File(...), wiki: str = WIKI_PARAM) -> UploadResponse:
    st = _ctx(request, wiki)
    data = await file.read()
    if getattr(st, "ingestor", None) is None:
        return _fallback_extract_upload(request, wiki, st, data, file.filename or "upload")
    summary = ingest_upload(
```

(rest of the function unchanged).

(c) Update `ingest_text` (lines 380–400). Old beginning:

```python
@router.post("/ingest", response_model=UploadResponse)
def ingest_text(request: Request, body: IngestTextRequest, wiki: str = WIKI_PARAM) -> UploadResponse:
    """Agent-friendly text ingestion over plain HTTP (mirrors the MCP `ingest_text`)."""
    st = _ctx(request, wiki)
    if getattr(st, "ingestor", None) is None:
        raise HTTPException(
            status_code=503,
            detail="ingestion unavailable: no LLM API key configured (set ANTHROPIC_API_KEY or OPENAI_API_KEY)",
        )
    summary = ingest_upload(
```

New beginning:

```python
@router.post("/ingest", response_model=UploadResponse)
def ingest_text(request: Request, body: IngestTextRequest, wiki: str = WIKI_PARAM) -> UploadResponse:
    """Agent-friendly text ingestion over plain HTTP (mirrors the MCP `ingest_text`)."""
    st = _ctx(request, wiki)
    if getattr(st, "ingestor", None) is None:
        return _fallback_extract_upload(
            request, wiki, st, body.text.encode("utf-8"), body.filename
        )
    summary = ingest_upload(
```

(rest of the function unchanged).

- [ ] **Step 5: Run — expect PASS.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_ingest.py::test_store_reference_writes_original_and_reference_note "tests/test_wikis.py::test_upload_without_llm_queues_extract" "tests/test_wikis.py::test_ingest_text_without_llm_queues_extract" "tests/test_wikis.py::test_upload_extract_e2e_with_fake_agent" -v
```

Expected: 4 passed.

- [ ] **Step 6: Full suite, then commit.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
cd /Users/huntmm04/projects/synapse && git add \
  server/synapse/ingest/pipeline.py server/synapse/api/routes.py \
  server/tests/test_ingest.py server/tests/test_wikis.py \
  && git commit -m "feat(synapse): no-LLM uploads store reference + enqueue extract instead of 503"
```

---

## Phase 2 exit criteria

- `server/synapse/wikis/worker.py` and `tests/test_librarian_worker.py` no longer exist; nothing imports them; `LibrarianConfig` has no `worker*` fields.
- `GET /api/librarian/activity` returns `{"agents": [...], "active": [...], "recent": [...]}` — agents derived from `queue.active()`.
- `POST /api/librarian/complete/{id}`: 404 unknown / 409 not-claimed / 422 invalid-result-stays-claimed; success applies server-side and returns `{"task", "applied"}`; failed extract tasks requeue up to 3 attempts; `task_queued` (on every enqueue) / `task_claimed` / `task_completed` / `task_failed` events emitted.
- `apply_result` handles summarize/tag/link/extract; `enrich_index`/`bridge`/`digest`/`curate` raise `ResultError("handler not yet available")` (Phase 4 replaces them); unknown types store verbatim.
- `GET /api/librarian/tasks` long-polls via `wait` (clamp 60, 1s interval); `GET /api/librarian/help` documents every non-legacy task type.
- Uploads/ingest without an LLM key store the reference and enqueue `extract` with the contract payload; `ingest_upload`'s signature is unchanged and `store_reference()` is reusable by Phase 3's reconciler.
- Full suite green: `cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q`.


# Phase 3 — Source-mode sync (Tasks 12–16)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Wikis whose sync spec has `mode: "source"` treat the pulled tree as raw source material, not a markdown vault. Every raw file is diffed against a per-wiki `source_files` ledger; new/changed files get a stored original in `ctx.refs_dir`, a `refs/{ref_id}.md` reference note, and an `extract` task on the librarian queue; upstream deletions are flagged, never destroyed. The vault stays separate from the synced tree, and push is disabled in source mode.

**Spec:** `docs/superpowers/specs/2026-06-12-cluster-sources-http-librarian-design.md` §5.1.
**Contract:** `/tmp/synapse-plan/INTERFACES.md` (binding — `sources.py`, per-wiki `source_files` DDL, `SyncSpec`, sync staging rules).

**Prerequisites (from Phases 1–2, already merged when this phase starts):**
- `registry.events` is an `EventLog` (`server/synapse/wikis/events.py`) with `emit(wiki_id, kind, line, *, actor="server", subject=None, meta=None)` and `list(*, wiki=None, kinds=None, since_id=0, limit=100)`. `emit()` never raises.
- `TASK_TYPES` in `server/synapse/wikis/librarian.py` includes `"extract"`.
- The built-in worker manager is gone; `server/tests/conftest.py` no longer sets `workers_*` config fields.

**Explicit handoff to Phase 4:** this phase does NOT create or call `regenerate_index` (`wikis/indexnotes.py` does not exist yet). Task 16 leaves a marked insertion point in `sync_wiki`'s source branch (`# Phase 4 (wikis/indexnotes.py) adds here: regenerate_index(registry, ctx)`); Phase 4's index-notes task is responsible for adding that call (and the one after the create-flow reconcile if it wants one). Do not add any `try/ImportError` shims here.

**Run tests:** `cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest` (offline; FakeEmbeddings/FakeAnthropic from `server/tests/conftest.py`).
**Executor cwd:** `/Users/huntmm04/projects/synapse` (the git repo root is the home dir `/Users/huntmm04`, so `git add server/...` from this cwd works).

---

### Task 12: `source_files` ledger table + `SourceFileRepo`

**Design choice (stated per instructions):** the codebase accesses every per-wiki table through a thin DAO in `server/synapse/storage/repos.py` (`NoteRepo`, `EdgeRepo`, `QueryRepo`), bundled into `ctx.repos` by `_build_repos()` in `server/synapse/wikis/registry.py`. We follow that pattern: a `SourceFile` dataclass + `SourceFileRepo` in `repos.py`, wired in as `ctx.repos.sources`. Raw SQL inside `sources.py` would be the only table in the codebase bypassing the DAO layer — rejected.

**Files:**
- Modify: `server/synapse/storage/schema.py:14` (SCHEMA_VERSION), `:18-100` (CORE_SCHEMA), `:138-158` (migrate steps)
- Modify: `server/synapse/storage/repos.py` (append after `QueryRepo`, line 239 / end of file)
- Modify: `server/synapse/wikis/registry.py:24` (import), `:54-57` (`_build_repos`)
- Test: `server/tests/test_sources.py` (new file)

- [ ] **Step 1: Write the failing tests.** Create `server/tests/test_sources.py`:

```python
"""Source-mode sync: source_files ledger, filters, reconcile, API + sync_wiki."""

from __future__ import annotations

from synapse.storage.db import connect
from synapse.storage.repos import SourceFile, SourceFileRepo

_DIM = 16


# --------------------------------------------------- Task 12: ledger + repo
def test_source_files_table_and_repo_roundtrip():
    conn = connect(":memory:", dimension=_DIM)
    repo = SourceFileRepo(conn)
    assert repo.list() == []

    repo.upsert(SourceFile(path="src/a.py", content_hash="h1", size=10, ref_id="abc123def456"))
    sf = repo.get("src/a.py")
    assert sf is not None
    assert sf.state == "active" and sf.extracted_hash is None and sf.size == 10

    # upsert on the same path updates in place
    repo.upsert(SourceFile(path="src/a.py", content_hash="h2", size=11, ref_id="abc123def456"))
    assert repo.get("src/a.py").content_hash == "h2"
    assert len(repo.list()) == 1

    repo.set_state("src/a.py", "deleted_upstream")
    assert repo.get("src/a.py").state == "deleted_upstream"
    repo.set_extracted_hash("src/a.py", "h2")
    assert repo.get("src/a.py").extracted_hash == "h2"
    repo.touch("src/a.py", 123.5)
    assert repo.get("src/a.py").last_seen == 123.5
    conn.close()


def test_migration_adds_source_files_to_existing_db(tmp_path):
    db = tmp_path / "old.db"
    c = connect(db, dimension=_DIM)
    c.execute("DROP TABLE source_files")  # simulate a pre-v4 database
    c.execute("PRAGMA user_version = 3")
    c.commit()
    c.close()
    c2 = connect(db, dimension=_DIM)  # migrate() runs the v3 -> v4 step
    row = c2.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='source_files'"
    ).fetchone()
    assert row is not None
    assert c2.execute("PRAGMA user_version").fetchone()[0] == 4
    c2.close()


def test_registry_repos_include_sources():
    from synapse.wikis.registry import _build_repos

    conn = connect(":memory:", dimension=_DIM)
    repos = _build_repos(conn)
    assert hasattr(repos, "sources")
    repos.sources.upsert(SourceFile(path="x.txt", content_hash="h", size=1, ref_id="r" * 12))
    assert repos.sources.get("x.txt").ref_id == "r" * 12
    conn.close()
```

- [ ] **Step 2: Run it — expect import failure.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_sources.py -v
```

Expected: collection error — `ImportError: cannot import name 'SourceFile' from 'synapse.storage.repos'`.

- [ ] **Step 3: Schema.** In `server/synapse/storage/schema.py`:

Change line 14:

```python
# OLD
SCHEMA_VERSION = 3
# NEW
SCHEMA_VERSION = 4
```

Append to `CORE_SCHEMA` (insert just before the `CREATE INDEX IF NOT EXISTS idx_edges_src` line at line 94):

```sql
-- Source-mode sync ledger: one row per raw file in the wiki's sync source.
CREATE TABLE IF NOT EXISTS source_files (
  path TEXT PRIMARY KEY,
  content_hash TEXT NOT NULL,
  size INTEGER NOT NULL,
  ref_id TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'active',  -- active|deleted_upstream|skipped|failed
  extracted_hash TEXT,
  last_seen REAL NOT NULL
);
```

Add a migration step in `migrate()`, after the `v2 -> v3` block (after `current = 3` at line 158, before `conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")`):

```python
    # v3 -> v4: source_files ledger for source-mode sync
    if current < 4:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS source_files ("
            "path TEXT PRIMARY KEY, content_hash TEXT NOT NULL, "
            "size INTEGER NOT NULL, ref_id TEXT NOT NULL, "
            "state TEXT NOT NULL DEFAULT 'active', extracted_hash TEXT, "
            "last_seen REAL NOT NULL)"
        )
        current = 4
```

- [ ] **Step 4: Repo.** Append to `server/synapse/storage/repos.py` (after `QueryRepo`, end of file; `dataclass`, `field`, `time`, `sqlite3`, `List`, `Optional` are already imported at the top of this file):

```python
@dataclass
class SourceFile:
    """One raw file tracked by source-mode sync (see wikis/sources.py)."""

    path: str  # source-relative posix path
    content_hash: str  # sha256 of bytes ("" when skipped unread, e.g. over size cap)
    size: int
    ref_id: str  # deterministic — wikis/sources.ref_id_for(wiki_id, path)
    state: str = "active"  # active | deleted_upstream | skipped | failed
    extracted_hash: Optional[str] = None  # content_hash the current file note reflects
    last_seen: float = field(default_factory=time.time)


class SourceFileRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    @staticmethod
    def _row(row: sqlite3.Row) -> SourceFile:
        return SourceFile(
            path=row["path"],
            content_hash=row["content_hash"],
            size=row["size"],
            ref_id=row["ref_id"],
            state=row["state"],
            extracted_hash=row["extracted_hash"],
            last_seen=row["last_seen"],
        )

    def upsert(self, sf: SourceFile) -> None:
        self.conn.execute(
            """
            INSERT INTO source_files (path, content_hash, size, ref_id, state,
                                      extracted_hash, last_seen)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
              content_hash=excluded.content_hash,
              size=excluded.size,
              ref_id=excluded.ref_id,
              state=excluded.state,
              extracted_hash=excluded.extracted_hash,
              last_seen=excluded.last_seen
            """,
            (sf.path, sf.content_hash, sf.size, sf.ref_id, sf.state,
             sf.extracted_hash, sf.last_seen),
        )
        self.conn.commit()

    def get(self, path: str) -> Optional[SourceFile]:
        row = self.conn.execute(
            "SELECT * FROM source_files WHERE path=?", (path,)
        ).fetchone()
        return self._row(row) if row else None

    def list(self) -> List[SourceFile]:
        rows = self.conn.execute("SELECT * FROM source_files ORDER BY path").fetchall()
        return [self._row(r) for r in rows]

    def set_state(self, path: str, state: str) -> None:
        self.conn.execute("UPDATE source_files SET state=? WHERE path=?", (state, path))
        self.conn.commit()

    def set_extracted_hash(self, path: str, extracted_hash: str) -> None:
        self.conn.execute(
            "UPDATE source_files SET extracted_hash=? WHERE path=?", (extracted_hash, path)
        )
        self.conn.commit()

    def touch(self, path: str, last_seen: float) -> None:
        self.conn.execute(
            "UPDATE source_files SET last_seen=? WHERE path=?", (last_seen, path)
        )
        self.conn.commit()
```

- [ ] **Step 5: Wire into `ctx.repos`.** In `server/synapse/wikis/registry.py`:

Line 24, change the import:

```python
# OLD
from ..storage.repos import EdgeRepo, NoteRepo, QueryRepo
# NEW
from ..storage.repos import EdgeRepo, NoteRepo, QueryRepo, SourceFileRepo
```

Lines 54–57, change `_build_repos`:

```python
# OLD
def _build_repos(conn):
    from types import SimpleNamespace

    return SimpleNamespace(notes=NoteRepo(conn), edges=EdgeRepo(conn), queries=QueryRepo(conn))
# NEW
def _build_repos(conn):
    from types import SimpleNamespace

    return SimpleNamespace(
        notes=NoteRepo(conn),
        edges=EdgeRepo(conn),
        queries=QueryRepo(conn),
        sources=SourceFileRepo(conn),
    )
```

- [ ] **Step 6: Run again — expect PASS.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_sources.py -v
```

Expected: `3 passed`.

- [ ] **Step 7: Full suite still green** (the new table is `IF NOT EXISTS`; nothing else changed behavior):

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
```

- [ ] **Step 8: Commit.**

```bash
cd /Users/huntmm04/projects/synapse && git add server/synapse/storage/schema.py server/synapse/storage/repos.py server/synapse/wikis/registry.py server/tests/test_sources.py && git commit -m "feat(synapse): source_files ledger table + SourceFileRepo"
```

---

### Task 13: `sources.py` pure helpers — ref ids, note paths, filters, `has_extractor`

**Files:**
- Create: `server/synapse/wikis/sources.py`
- Modify: `server/synapse/ingest/extract.py:31` (constant after `_MAX_TEXT_CHARS`), `:157-164` (append `has_extractor` after `_looks_textual`)
- Test: `server/tests/test_sources.py` (append)

- [ ] **Step 1: Write the failing tests.** Append to `server/tests/test_sources.py`. First add these imports below the existing import block (this exact order — the extract import line comes first so the first failure names `has_extractor`):

```python
from synapse.ingest.extract import has_extractor
from synapse.wikis.sources import (
    file_note_path,
    is_excluded,
    parse_gitignore,
    ref_id_for,
)
```

Then append the tests:

```python
# ------------------------------------------------ Task 13: pure helpers
def test_has_extractor_known_and_sniffed(tmp_path):
    # known extensions need no file on disk
    assert has_extractor(tmp_path / "a.py")
    assert has_extractor(tmp_path / "doc.pdf")
    assert has_extractor(tmp_path / "img.png")
    assert has_extractor(tmp_path / "slides.pptx")
    # unknown extension: sniff the bytes
    blob = tmp_path / "model.bin"
    blob.write_bytes(b"\x00\x01\x02\x03binary")
    assert not has_extractor(blob)
    textual = tmp_path / "Makefile.custom"
    textual.write_text("all:\n\techo hi\n", encoding="utf-8")
    assert has_extractor(textual)
    # unreadable / missing unknown-ext file -> no extractor
    assert not has_extractor(tmp_path / "ghost.qqq")


def test_ref_id_for_deterministic():
    import hashlib as _hl

    rid = ref_id_for("code", "src/a.py")
    assert rid == _hl.sha1(b"ref:code:src/a.py").hexdigest()[:12]
    assert ref_id_for("code", "src/a.py") == rid
    assert ref_id_for("other", "src/a.py") != rid


def test_file_note_path_slugifies_filename_preserves_dirs():
    assert file_note_path("src/Main.PY") == "files/src/main-py.md"
    assert file_note_path("README.md") == "files/readme-md.md"
    assert file_note_path("docs/My File (v2).txt") == "files/docs/my-file-v2-txt.md"
    assert file_note_path("a/b/c.tar.gz") == "files/a/b/c-tar-gz.md"


def test_parse_gitignore_skips_comments_and_negation():
    text = "# build artifacts\n\n*.log\nbuild/\n!keep.log\n/dist\n"
    assert parse_gitignore(text) == ["*.log", "build", "dist"]


def test_is_excluded_defaults_hidden_and_globs():
    # DEFAULT_EXCLUDES dirs and hidden files always lose
    assert is_excluded("node_modules/x/y.js")
    assert is_excluded(".github/workflows/ci.yml")
    assert is_excluded("src/.hidden.py")
    assert not is_excluded("src/app.py")
    # exclude globs: full rel path and per-part matching
    assert is_excluded("src/app.pyc", exclude=["*.pyc"])
    assert is_excluded("vendor/lib.js", exclude=["vendor"])
    # gitignore patterns: same matching rules
    assert is_excluded("logs/run.log", gitignore=["*.log"])
    assert is_excluded("out/data/x.txt", gitignore=["out"])
    # include list (when non-empty) must match the full rel path
    assert is_excluded("docs/readme.txt", include=["src/*"])
    assert not is_excluded("src/app.py", include=["src/*"])
```

- [ ] **Step 2: Run it — expect import failure on `has_extractor`.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_sources.py -v
```

Expected: collection error — `ImportError: cannot import name 'has_extractor' from 'synapse.ingest.extract'`.

- [ ] **Step 3: Add `has_extractor` to `server/synapse/ingest/extract.py`.**

After line 31 (`_MAX_TEXT_CHARS = 200_000`), add:

```python
# Extensions extract() can turn into meaningful content blocks.
EXTRACTABLE_EXTS = TEXT_EXTS | IMAGE_EXTS | {".pdf", ".docx", ".pptx", ".xlsx"}
```

At the very end of the file (after `_looks_textual`, lines 157–164), add:

```python
def has_extractor(path: str | Path) -> bool:
    """True when extract() can produce meaningful content for this file.

    Known text/code/PDF/image/office extensions always qualify; anything else
    qualifies only if the bytes look like text (no NUL byte in the first 2 KB
    — same sniff extract() uses for extensionless files).
    """
    p = Path(path)
    ext = p.suffix.lower()
    if ext in EXTRACTABLE_EXTS:
        return True
    return _looks_textual(p)
```

- [ ] **Step 4: Re-run — expect failure on the sources module now.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_sources.py -v
```

Expected: collection error — `ModuleNotFoundError: No module named 'synapse.wikis.sources'`.

- [ ] **Step 5: Create `server/synapse/wikis/sources.py`** with the pure helpers (reconcile lands in Task 14):

```python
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
from fnmatch import fnmatch
from typing import List, Optional

log = logging.getLogger(__name__)

DEFAULT_EXCLUDES = (".git", "node_modules", ".venv", "dist", "build", "__pycache__")
MAX_FILE_BYTES = 25 * 1024 * 1024  # per-file cap; larger files become state='skipped'
BATCH_CAP = 500  # max NEW files ingested per reconcile pass; remainder deferred


def ref_id_for(wiki_id: str, source_path: str) -> str:
    """Deterministic 12-hex ref id for a source file (stable across reconciles)."""
    return hashlib.sha1(f"ref:{wiki_id}:{source_path}".encode()).hexdigest()[:12]


def _slugify_filename(name: str) -> str:
    """Lowercase; collapse every run of non-alphanumerics to one '-'."""
    out: List[str] = []
    prev_dash = False
    for ch in name.lower():
        if ch.isalnum():
            out.append(ch)
            prev_dash = False
        elif not prev_dash:
            out.append("-")
            prev_dash = True
    slug = "".join(out).strip("-")
    return slug or "file"


def file_note_path(source_path: str) -> str:
    """Vault rel path of the file note for a source file.

    Directories are preserved; the filename is slugified and '.md' appended:
    "src/Main.PY" -> "files/src/main-py.md".
    """
    parts = source_path.strip("/").split("/")
    dirs, name = parts[:-1], parts[-1]
    return "/".join(["files", *dirs, _slugify_filename(name)]) + ".md"


def parse_gitignore(text: str) -> List[str]:
    """Minimal line-based .gitignore parser (stdlib only, fnmatch semantics).

    Supported: literal names, ``*``/``?`` globs, dir patterns (trailing '/'
    stripped), anchored patterns (leading '/' stripped). NOT supported and
    skipped: comments, blank lines, negation (``!pattern``). Each returned
    pattern is later fnmatch-ed against the posix rel path AND each of its
    path parts (see is_excluded).
    """
    patterns: List[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("!"):
            continue
        patterns.append(line.lstrip("/").rstrip("/"))
    return patterns


def _match_any(rel_path: str, parts: tuple, patterns) -> bool:
    for pat in patterns:
        if fnmatch(rel_path, pat) or any(fnmatch(part, pat) for part in parts):
            return True
    return False


def is_excluded(
    rel_path: str,
    *,
    include: Optional[List[str]] = None,
    exclude: Optional[List[str]] = None,
    gitignore: Optional[List[str]] = None,
) -> bool:
    """Filter decision for a posix source-relative path.

    Order: DEFAULT_EXCLUDES dirs and hidden files (any part starting with
    '.') always lose; then gitignore patterns and explicit ``exclude`` globs
    (matched against the full rel path and each part); finally a non-empty
    ``include`` list must fnmatch the full rel path or the file loses.
    Excluded files are never tracked at all (no source_files row) — distinct
    from state='skipped', which is for tracked-but-unextractable files.
    """
    parts = tuple(rel_path.split("/"))
    if any(part in DEFAULT_EXCLUDES for part in parts):
        return True
    if any(part.startswith(".") for part in parts):
        return True
    if gitignore and _match_any(rel_path, parts, gitignore):
        return True
    if exclude and _match_any(rel_path, parts, exclude):
        return True
    if include and not any(fnmatch(rel_path, pat) for pat in include):
        return True
    return False
```

- [ ] **Step 6: Run again — expect PASS.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_sources.py -v
```

Expected: `8 passed`.

- [ ] **Step 7: Commit.**

```bash
cd /Users/huntmm04/projects/synapse && git add server/synapse/wikis/sources.py server/synapse/ingest/extract.py server/tests/test_sources.py && git commit -m "feat(synapse): source filters — ref ids, note-path slugs, globs, gitignore, has_extractor"
```

---

### Task 14: `reconcile_source` — diff, store originals, enqueue extract, emit events

**Files:**
- Modify: `server/synapse/wikis/sources.py` (extend imports; append staging/scan helpers + reconcile)
- Test: `server/tests/test_sources.py` (append)

**Stat semantics (documented, derived from spec §5.1):** `new` = freshly tracked extractable files (including files reappearing after `deleted_upstream`); `changed` = tracked files whose sha256 changed; `removed` = tracked files newly gone upstream; `skipped` = files newly marked `state='skipped'` (over the 25 MB cap, or no extractor). Filter-excluded paths never get a row at all. Binaries with no extractor still get a stored original + reference note (so the index can link/download them) — only the extract task is withheld. Over-cap files get only a ledger row (bytes never read or copied; `content_hash=""`).

- [ ] **Step 1: Write the failing tests.** Add these imports to `server/tests/test_sources.py` (below the Task 13 imports):

```python
import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from synapse.graph.indexer import Indexer
from synapse.wikis.librarian import LibrarianQueue
from synapse.wikis.meta import WikiRecord
from synapse.wikis.registry import WikiContext, WikiRegistry, _build_repos
from synapse.wikis.sources import reconcile_source

from .conftest import FakeEmbeddings
```

Then append the test helper, fixture, and tests:

```python
# ------------------------------------------------- Task 14: reconcile
def _hand_ctx(cfg, rec, vault, refs):
    """A hand-built WikiContext (in-memory DB) — bypasses registry._paths_for
    so reconcile mechanics are testable independent of the Task 15 vault guard."""
    conn = connect(":memory:", dimension=_DIM)
    repos = _build_repos(conn)
    vault.mkdir(parents=True, exist_ok=True)
    refs.mkdir(parents=True, exist_ok=True)
    indexer = Indexer(
        notes=repos.notes, edges=repos.edges, embeddings=FakeEmbeddings(),
        vault_root=vault, semantic_threshold=0.5, semantic_top_k=6,
    )
    return WikiContext(
        id=rec.id, record=rec, cfg=cfg, conn=conn, repos=repos, indexer=indexer,
        recall_engine=None, ingestor=None, vault_root=vault, refs_dir=refs,
    )


@pytest.fixture
def source_env(cfg, tmp_path):
    """A local source-mode wiki: src dir + registry + hand-built context."""
    src = tmp_path / "srcdir"
    src.mkdir()
    reg = WikiRegistry(cfg, FakeEmbeddings(), None)
    rec = WikiRecord(
        id="code", name="Code", sync_type="local",
        sync_config={"path": str(src), "mode": "source"},
    )
    reg.meta.upsert_wiki(rec)
    ctx = _hand_ctx(
        cfg, rec,
        tmp_path / "wikis" / "code" / "vault",
        tmp_path / "wikis" / "code" / "refs",
    )
    reg.contexts["code"] = ctx
    yield SimpleNamespace(reg=reg, ctx=ctx, src=src)
    ctx.conn.close()


def test_reconcile_new_files(source_env):
    (source_env.src / "hello.txt").write_text("hello world", encoding="utf-8")
    sub = source_env.src / "src"
    sub.mkdir()
    (sub / "Main.PY").write_text("print('hi')", encoding="utf-8")

    stats = reconcile_source(source_env.reg, source_env.ctx)
    assert stats == {"new": 2, "changed": 0, "removed": 0, "skipped": 0}

    rows = {sf.path: sf for sf in source_env.ctx.repos.sources.list()}
    assert set(rows) == {"hello.txt", "src/Main.PY"}
    rid = ref_id_for("code", "hello.txt")
    assert rows["hello.txt"].ref_id == rid
    assert rows["hello.txt"].state == "active"
    assert rows["hello.txt"].content_hash == hashlib.sha256(b"hello world").hexdigest()

    # original stored + reference note written and indexed
    assert (source_env.ctx.refs_dir / f"{rid}__hello.txt").read_bytes() == b"hello world"
    ref_note = (source_env.ctx.vault_root / "refs" / f"{rid}.md").read_text(encoding="utf-8")
    assert "source_path: hello.txt" in ref_note
    assert "kind: reference" in ref_note
    note = source_env.ctx.repos.notes.get_by_path(f"refs/{rid}.md")
    assert note is not None and note.kind == "reference"

    # extract tasks enqueued with the full payload contract
    queue = LibrarianQueue(source_env.reg.meta.conn)
    tasks = [t for t in queue.list("code") if t["task_type"] == "extract"]
    assert len(tasks) == 2
    payload = next(t["payload"] for t in tasks if t["payload"]["source_path"] == "hello.txt")
    assert payload["ref_id"] == rid
    assert payload["download_url"] == f"/files/{rid}__hello.txt"
    assert payload["media_hint"] == "text"
    assert payload["text_excerpt"].startswith("hello world")
    assert payload["note_path"] == "files/hello-txt.md"
    assert payload["attempts"] == 0

    # events
    kinds = [e["kind"] for e in source_env.reg.events.list(wiki="code")]
    assert kinds.count("file_ingested") == 2

    # second pass is a no-op
    stats2 = reconcile_source(source_env.reg, source_env.ctx)
    assert stats2 == {"new": 0, "changed": 0, "removed": 0, "skipped": 0}


def test_reconcile_changed_and_removed(source_env):
    f = source_env.src / "a.txt"
    f.write_text("v1", encoding="utf-8")
    reconcile_source(source_env.reg, source_env.ctx)

    f.write_text("v2 now longer", encoding="utf-8")
    stats = reconcile_source(source_env.reg, source_env.ctx)
    assert stats["changed"] == 1 and stats["new"] == 0
    row = source_env.ctx.repos.sources.get("a.txt")
    assert row.content_hash == hashlib.sha256(b"v2 now longer").hexdigest()
    stored = source_env.ctx.refs_dir / f"{row.ref_id}__a.txt"
    assert stored.read_bytes() == b"v2 now longer"
    queue = LibrarianQueue(source_env.reg.meta.conn)
    extracts = [t for t in queue.list("code") if t["task_type"] == "extract"]
    assert len(extracts) == 2  # one for the new file, one for the change

    f.unlink()
    stats = reconcile_source(source_env.reg, source_env.ctx)
    assert stats["removed"] == 1
    row = source_env.ctx.repos.sources.get("a.txt")
    assert row.state == "deleted_upstream"
    # nothing destroyed: stored original + reference note survive
    assert stored.exists()
    assert (source_env.ctx.vault_root / "refs" / f"{row.ref_id}.md").exists()
    kinds = [e["kind"] for e in source_env.reg.events.list(wiki="code")]
    assert "file_updated" in kinds and "file_removed" in kinds


def test_reconcile_skips_binaries_and_size_cap(source_env, monkeypatch):
    import synapse.wikis.sources as sources_mod

    monkeypatch.setattr(sources_mod, "MAX_FILE_BYTES", 8)

    blob = source_env.src / "model.dat"
    blob.write_bytes(b"\x00\x01\x02")  # binary, no extractor, under cap
    big = source_env.src / "big.txt"
    big.write_text("0123456789ABCDEF", encoding="utf-8")  # 16 bytes > cap 8

    stats = reconcile_source(source_env.reg, source_env.ctx)
    assert stats["skipped"] == 2 and stats["new"] == 0

    rows = {sf.path: sf for sf in source_env.ctx.repos.sources.list()}
    assert rows["model.dat"].state == "skipped"
    assert rows["big.txt"].state == "skipped"
    # binary within the cap still gets a stored original + reference note
    rid = rows["model.dat"].ref_id
    assert (source_env.ctx.refs_dir / f"{rid}__model.dat").exists()
    assert (source_env.ctx.vault_root / "refs" / f"{rid}.md").exists()
    # over-cap file gets neither (bytes never read)
    big_rid = rows["big.txt"].ref_id
    assert not (source_env.ctx.refs_dir / f"{big_rid}__big.txt").exists()
    assert rows["big.txt"].content_hash == ""
    # neither produced an extract task
    queue = LibrarianQueue(source_env.reg.meta.conn)
    assert [t for t in queue.list("code") if t["task_type"] == "extract"] == []


def test_reconcile_batch_cap_defers_remainder(source_env, monkeypatch):
    import synapse.wikis.sources as sources_mod

    monkeypatch.setattr(sources_mod, "BATCH_CAP", 3)
    for i in range(5):
        (source_env.src / f"f{i}.txt").write_text(f"file {i}", encoding="utf-8")

    stats = reconcile_source(source_env.reg, source_env.ctx)
    assert stats["new"] == 3
    ev = source_env.reg.events.list(wiki="code", kinds=["sync_finished"])
    assert len(ev) == 1
    assert "deferred" in ev[-1]["line"]

    stats2 = reconcile_source(source_env.reg, source_env.ctx)
    assert stats2["new"] == 2
    assert len(source_env.ctx.repos.sources.list()) == 5


def test_reconcile_git_source_honors_gitignore(cfg, tmp_path):
    # git-type wiki: the scan dir is the staging dir under cfg.wikis.root,
    # no git binary needed — we hand-place files where the pull would land.
    reg = WikiRegistry(cfg, FakeEmbeddings(), None)
    rec = WikiRecord(
        id="repo", name="Repo", sync_type="git",
        sync_config={"url": "https://example.invalid/r.git", "mode": "source"},
    )
    reg.meta.upsert_wiki(rec)
    staging = Path(cfg.wikis.root) / "repo" / "source"
    staging.mkdir(parents=True)
    (staging / ".gitignore").write_text("*.log\n", encoding="utf-8")
    (staging / "app.py").write_text("print('x')", encoding="utf-8")
    (staging / "debug.log").write_text("noise", encoding="utf-8")

    ctx = _hand_ctx(
        cfg, rec,
        tmp_path / "wikis" / "repo" / "vault",
        tmp_path / "wikis" / "repo" / "refs",
    )
    reg.contexts["repo"] = ctx

    stats = reconcile_source(reg, ctx)
    assert stats["new"] == 1  # app.py only; debug.log gitignored, .gitignore hidden
    assert [sf.path for sf in ctx.repos.sources.list()] == ["app.py"]
    ctx.conn.close()
```

- [ ] **Step 2: Run it — expect import failure.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_sources.py -v
```

Expected: collection error — `ImportError: cannot import name 'reconcile_source' from 'synapse.wikis.sources'`.

- [ ] **Step 3: Implement.** In `server/synapse/wikis/sources.py`, replace the import block at the top with the full set:

```python
from __future__ import annotations

import hashlib
import logging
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
```

Then append after `is_excluded`:

```python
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
    return stats
```

Notes for the implementer:
- `registry.events.emit` never raises (EventLog contract), so it is not wrapped.
- `MAX_FILE_BYTES` / `BATCH_CAP` are read as module globals inside the function on purpose — tests monkeypatch them.
- `_safe_name` is the existing helper from `server/synapse/ingest/pipeline.py:33` (keeps dots/dashes, replaces everything else with `-`), so stored names match the upload pipeline's `{ref_id}__{name}` convention.
- The trailing comment about Phase 4 belongs in `sync_wiki` (Task 16), not here.

- [ ] **Step 4: Run again — expect PASS.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_sources.py -v
```

Expected: `13 passed`.

- [ ] **Step 5: Commit.**

```bash
cd /Users/huntmm04/projects/synapse && git add server/synapse/wikis/sources.py server/tests/test_sources.py && git commit -m "feat(synapse): source-mode reconcile — diff ledger, store originals, extract queue, events"
```

---

### Task 15: SyncSpec `mode`/`include`/`exclude` + create-flow reconcile + vault guard

**Files:**
- Modify: `server/synapse/api/wiki_routes.py:11-12` (imports), `:26-46` (SyncSpec), `:71-83` (create_wiki)
- Modify: `server/synapse/wikis/registry.py:111-124` (`_paths_for` guard), `:220-228` (create-flow pull target)
- Test: `server/tests/test_sources.py` (append)

**Why the create() pull-target change is here and not Task 16:** the create-flow initial reconcile for a git/s3 source wiki scans the staging dir; if `create()` still pulled into the vault, the initial reconcile would find an empty staging dir. Task 16 makes the identical change in `sync_wiki` for subsequent syncs.

- [ ] **Step 1: Write the failing tests.** Add these imports to `server/tests/test_sources.py`:

```python
from fastapi.testclient import TestClient

import synapse.main as main
from synapse.ingest.ingestor import Ingestor

from .conftest import FakeAnthropic
```

And this constant + fixture (same pattern as `server/tests/test_wikis.py:16-25`):

```python
AUTH = {"Authorization": "Bearer change-me-local-token"}


@pytest.fixture
def client(cfg, monkeypatch):
    monkeypatch.setattr(main, "get_provider", lambda _c: FakeEmbeddings())
    monkeypatch.setattr(main, "_build_ingestor", lambda _c: Ingestor(FakeAnthropic(), "fake-model"))
    app = main.create_app(cfg)
    with TestClient(app) as c:
        yield c
```

Then append the tests:

```python
# ----------------------------------- Task 15: SyncSpec mode + create flow
def test_create_source_wiki_local_runs_initial_reconcile(client, tmp_path):
    src = tmp_path / "project"
    src.mkdir()
    (src / "main.py").write_text("print('hi')", encoding="utf-8")
    (src / "notes.txt").write_text("design notes", encoding="utf-8")
    (src / "junk.log").write_text("noise", encoding="utf-8")

    r = client.post(
        "/api/wikis", headers=AUTH,
        json={"name": "Project", "sync": {
            "type": "local", "path": str(src), "mode": "source", "exclude": ["*.log"],
        }},
    )
    assert r.status_code == 201, r.text
    w = r.json()
    assert w["sync_config"]["mode"] == "source"
    assert w["sync_config"]["exclude"] == ["*.log"]

    # Initial reconcile ran: raw files became reference notes, not vault notes.
    notes = client.get("/api/notes?wiki=project", headers=AUTH).json()
    refs = [n for n in notes if n["kind"] == "reference"]
    assert len(refs) == 2  # main.py + notes.txt; junk.log excluded
    assert len(notes) == 2

    # The vault is NOT the source dir: nothing was written into it.
    assert not any(p.suffix == ".md" for p in src.iterdir())

    # Extract tasks queued for the agent.
    q = client.get("/api/librarian/queue?wiki=project", headers=AUTH).json()
    types = [t["task_type"] for t in q["tasks"]]
    assert types.count("extract") == 2


def test_paths_for_source_mode_never_uses_sync_path_as_vault(cfg, tmp_path):
    reg = WikiRegistry(cfg, FakeEmbeddings(), None)
    src = tmp_path / "raw"
    src.mkdir()
    rec_vault = WikiRecord(id="v", name="V", sync_type="local",
                           sync_config={"path": str(src)})
    rec_source = WikiRecord(id="s", name="S", sync_type="local",
                            sync_config={"path": str(src), "mode": "source"})
    vault_v, _, _ = reg._paths_for(rec_vault)
    vault_s, _, _ = reg._paths_for(rec_source)
    assert vault_v == src.resolve()  # vault mode keeps the existing behavior
    assert vault_s == Path(cfg.wikis.root).expanduser().resolve() / "s" / "vault"


def test_create_wiki_rejects_bad_mode(client, tmp_path):
    src = tmp_path / "d"
    src.mkdir()
    r = client.post("/api/wikis", headers=AUTH, json={
        "name": "Bad", "sync": {"type": "local", "path": str(src), "mode": "weird"}})
    assert r.status_code == 400
    r2 = client.post("/api/wikis", headers=AUTH, json={
        "name": "Bad2", "sync": {"type": "none", "mode": "source"}})
    assert r2.status_code == 400
```

- [ ] **Step 2: Run it — expect assertion failures.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_sources.py -k "create_source_wiki or paths_for_source or rejects_bad_mode" -v
```

Expected: 3 failures —
- `test_create_source_wiki_local_runs_initial_reconcile`: `KeyError: 'mode'` (SyncSpec silently drops the unknown field, so `sync_config` lacks it);
- `test_paths_for_source_mode_never_uses_sync_path_as_vault`: `assert .../raw == .../wikis/s/vault` style mismatch (both records resolve to the src dir);
- `test_create_wiki_rejects_bad_mode`: `assert 201 == 400`.

- [ ] **Step 3: SyncSpec.** In `server/synapse/api/wiki_routes.py`, replace lines 26–46:

```python
# OLD
class SyncSpec(BaseModel):
    type: str = "none"  # none | local | git | s3
    path: Optional[str] = None      # local
    url: Optional[str] = None       # git
    branch: Optional[str] = None    # git
    bucket: Optional[str] = None    # s3
    prefix: Optional[str] = None    # s3
    push: bool = False              # git | s3

    def config(self) -> dict:
        cfg = {
            k: v
            for k, v in (
                ("path", self.path), ("url", self.url), ("branch", self.branch),
                ("bucket", self.bucket), ("prefix", self.prefix),
            )
            if v
        }
        if self.push:
            cfg["push"] = True
        return cfg
# NEW
class SyncSpec(BaseModel):
    type: str = "none"  # none | local | git | s3
    path: Optional[str] = None      # local
    url: Optional[str] = None       # git
    branch: Optional[str] = None    # git
    bucket: Optional[str] = None    # s3
    prefix: Optional[str] = None    # s3
    push: bool = False              # git | s3 (ignored in source mode)
    mode: str = "vault"             # vault | source
    include: list[str] = []         # source mode: only matching files tracked
    exclude: list[str] = []         # source mode: matching files never tracked

    def config(self) -> dict:
        cfg = {
            k: v
            for k, v in (
                ("path", self.path), ("url", self.url), ("branch", self.branch),
                ("bucket", self.bucket), ("prefix", self.prefix),
            )
            if v
        }
        if self.push:
            cfg["push"] = True
        if self.mode != "vault":
            cfg["mode"] = self.mode
        if self.include:
            cfg["include"] = list(self.include)
        if self.exclude:
            cfg["exclude"] = list(self.exclude)
        return cfg
```

- [ ] **Step 4: create_wiki route.** In the same file, add the sources import after line 11 (`from ..wikis import sync as sync_mod`):

```python
from ..wikis import sources as sources_mod
```

Replace the `create_wiki` handler (lines 71–83):

```python
# OLD
@router.post("/wikis", status_code=201)
def create_wiki(request: Request, body: WikiCreateRequest) -> dict:
    reg = _registry(request)
    try:
        ctx = reg.create(
            body.id, body.name, color=body.color,
            sync_type=body.sync.type, sync_config=body.sync.config(),
        )
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=f"wiki {exc} already exists")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return reg.wiki_json(ctx)
# NEW
@router.post("/wikis", status_code=201)
def create_wiki(request: Request, body: WikiCreateRequest) -> dict:
    reg = _registry(request)
    if body.sync.mode not in ("vault", "source"):
        raise HTTPException(status_code=400, detail=f"unknown sync mode {body.sync.mode!r}")
    if body.sync.mode == "source" and body.sync.type not in ("local", "git", "s3"):
        raise HTTPException(
            status_code=400, detail="source mode requires a local, git, or s3 sync source"
        )
    try:
        ctx = reg.create(
            body.id, body.name, color=body.color,
            sync_type=body.sync.type, sync_config=body.sync.config(),
        )
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=f"wiki {exc} already exists")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if body.sync.mode == "source":
        # Initial reconcile. git/s3 content was already pulled into the staging
        # dir by reg.create(); local scans the configured folder directly. The
        # lock serializes against the background sync thread.
        try:
            with ctx.sync_lock:
                sources_mod.reconcile_source(reg, ctx)
        except Exception:  # noqa: BLE001
            log.exception("initial source reconcile failed for wiki %r", ctx.id)
    return reg.wiki_json(ctx)
```

- [ ] **Step 5: registry guard + create-flow pull target.** In `server/synapse/wikis/registry.py`:

`_paths_for`, lines 119–124:

```python
# OLD
        root = Path(self.cfg.wikis.root).expanduser().resolve() / rec.id
        if rec.sync_type == "local":
            vault = Path(rec.sync_config.get("path", root / "vault")).expanduser().resolve()
        else:
            vault = root / "vault"
        return vault, root / "refs", str(root / "synapse.db")
# NEW
        root = Path(self.cfg.wikis.root).expanduser().resolve() / rec.id
        if rec.sync_type == "local" and (rec.sync_config or {}).get("mode") != "source":
            vault = Path(rec.sync_config.get("path", root / "vault")).expanduser().resolve()
        else:
            # Source mode: the synced tree is raw material, never the vault.
            vault = root / "vault"
        return vault, root / "refs", str(root / "synapse.db")
```

`create()`, lines 222–228 (the git/s3 initial pull):

```python
# OLD
        if sync_type in ("git", "s3"):
            from . import sync as sync_mod

            vault_root, _, _ = self._paths_for(rec)
            status = sync_mod.pull(rec, vault_root)
            rec.sync_status = status
            self.meta.set_sync_status(wid, status)
# NEW
        if sync_type in ("git", "s3"):
            from . import sync as sync_mod
            from .sources import staging_dir

            vault_root, _, _ = self._paths_for(rec)
            target = (
                staging_dir(self.cfg, wid)
                if sync_config.get("mode") == "source"
                else vault_root
            )
            status = sync_mod.pull(rec, target)
            rec.sync_status = status
            self.meta.set_sync_status(wid, status)
```

- [ ] **Step 6: Run again — expect PASS.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_sources.py -v
```

Expected: `16 passed`.

- [ ] **Step 7: Full suite** (existing local/git vault-mode wiki tests in `tests/test_wikis.py` must stay green — the guard only changes behavior when `mode == "source"`):

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
```

- [ ] **Step 8: Commit.**

```bash
cd /Users/huntmm04/projects/synapse && git add server/synapse/api/wiki_routes.py server/synapse/wikis/registry.py server/tests/test_sources.py && git commit -m "feat(synapse): source-mode wiki creation — SyncSpec mode/include/exclude, vault guard, initial reconcile"
```

---

### Task 16: `sync_wiki` source branch — staging pull, reconcile, no push, sync events

**Files:**
- Modify: `server/synapse/wikis/sync.py:140-181` (replace `sync_wiki` as Phase 1 Task 3 left it; add `_finish_line` helper after it)
- Test: `server/tests/test_sources.py` (append)

**Phase 4 handoff (restated):** the source branch below contains the marked insertion point for `regenerate_index(registry, ctx)`. Phase 3 must NOT add that call or any import of `synapse.wikis.indexnotes` — the module does not exist yet. Phase 4's index-notes task adds it.

**Event shape (pinned by Phase 1):** `sync_wiki` already emits `sync_started`/`sync_finished` since Phase 1 Task 3, and `tests/test_events.py::test_sync_emits_started_and_finished` pins `subject == rec.sync_type` and `meta["state"]` on the finished event. The rewrite below keeps exactly one emission of each, keeps `subject=rec.sync_type`, and extends the finished `meta` (the status dict) with a `"stats"` key in source mode.

- [ ] **Step 1: Write the failing tests.** Add these imports to `server/tests/test_sources.py`:

```python
import json
import subprocess
```

Append the git helper (copied verbatim from `server/tests/test_wikis.py:136-142` — repeated by design, no cross-test-module imports):

```python
def _git(*args, cwd=None):
    subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True,
        env={"PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(cwd or Path.home()),
             "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
             "GIT_COMMITTER_EMAIL": "t@t"},
    )
```

Then the tests:

```python
# ------------------------------------------- Task 16: sync_wiki source mode
def _event_meta(e):
    meta = e.get("meta")
    return json.loads(meta) if isinstance(meta, str) else (meta or {})


def test_sync_wiki_source_local_picks_up_changes(client, tmp_path):
    src = tmp_path / "watched"
    src.mkdir()
    (src / "first.txt").write_text("first", encoding="utf-8")
    r = client.post("/api/wikis", headers=AUTH, json={
        "name": "Watched", "sync": {"type": "local", "path": str(src), "mode": "source"}})
    assert r.status_code == 201, r.text

    (src / "second.txt").write_text("second", encoding="utf-8")
    r = client.post("/api/wikis/watched/sync", headers=AUTH)
    assert r.status_code == 200
    assert r.json()["sync_status"]["state"] == "ok"

    notes = client.get("/api/notes?wiki=watched", headers=AUTH).json()
    refs = [n for n in notes if n["kind"] == "reference"]
    assert len(refs) == 2

    reg = client.app.state.registry
    assert reg.events.list(wiki="watched", kinds=["sync_started"])
    finished = reg.events.list(wiki="watched", kinds=["sync_finished"])
    assert finished, "sync_finished event missing"
    last = max(finished, key=lambda e: e["id"])
    assert _event_meta(last)["stats"]["new"] == 1


def test_sync_wiki_source_git_pulls_into_staging_and_never_pushes(client, tmp_path, cfg):
    # Local bare repo as the remote — fully offline.
    remote = tmp_path / "remote.git"
    _git("init", "--bare", str(remote), cwd=tmp_path)
    seed = tmp_path / "seed"
    seed.mkdir()
    _git("init", cwd=seed)
    (seed / "app.py").write_text("print('one')", encoding="utf-8")
    (seed / ".gitignore").write_text("*.log\n", encoding="utf-8")
    (seed / "debug.log").write_text("noise", encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("commit", "-m", "seed", cwd=seed)
    _git("remote", "add", "origin", str(remote), cwd=seed)
    _git("push", "origin", "HEAD:main", cwd=seed)

    r = client.post("/api/wikis", headers=AUTH, json={
        "name": "Repo Src",
        "sync": {"type": "git", "url": str(remote), "branch": "main",
                 "mode": "source", "push": True}})
    assert r.status_code == 201, r.text
    assert r.json()["sync_status"]["state"] == "ok", r.json()["sync_status"]

    # Pull landed in the staging dir, not the vault.
    staging = Path(cfg.wikis.root) / "repo-src" / "source"
    vault = Path(cfg.wikis.root) / "repo-src" / "vault"
    assert (staging / ".git").exists()
    assert not (vault / ".git").exists()

    notes = client.get("/api/notes?wiki=repo-src", headers=AUTH).json()
    refs = [n for n in notes if n["kind"] == "reference"]
    assert len(refs) == 1  # app.py; debug.log gitignored, .gitignore hidden

    # Upstream gains a commit; manual sync reconciles it.
    (seed / "lib.py").write_text("print('two')", encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("commit", "-m", "more", cwd=seed)
    _git("push", "origin", "HEAD:main", cwd=seed)

    r = client.post("/api/wikis/repo-src/sync", headers=AUTH)
    assert r.json()["sync_status"]["state"] == "ok", r.json()["sync_status"]
    notes = client.get("/api/notes?wiki=repo-src", headers=AUTH).json()
    assert len([n for n in notes if n["kind"] == "reference"]) == 2
    assert not (vault / ".git").exists()  # vault still untouched by git

    # push: true is ignored in source mode — the remote got no synapse commit.
    count = subprocess.run(
        ["git", "-C", str(remote), "rev-list", "--count", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert count == "2"  # exactly the two seed commits
```

- [ ] **Step 2: Run it — expect assertion failures.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_sources.py -k "sync_wiki_source" -v
```

Expected: 2 failures. The old `sync_wiki` ignores source mode — for the local test the manual sync rescans the vault but never reconciles, so `assert len(refs) == 2` fails with `assert 1 == 2`. The git test fails right after the manual sync: the old code pulls into `ctx.vault_root`, where `git clone` errors against the non-empty vault (it holds `refs/*.md`), so `assert r.json()["sync_status"]["state"] == "ok"` fails with state `"error"`.

- [ ] **Step 3: Implement.** In `server/synapse/wikis/sync.py`, replace `sync_wiki` (lines 140–181, the version Phase 1 Task 3 installed) entirely:

```python
# OLD
def sync_wiki(registry, ctx) -> dict:
    """Full sync cycle for one wiki: pull -> rescan -> optional push."""
    rec = registry.meta.get_wiki(ctx.id) or ctx.record
    if rec.sync_type == "none":
        return rec.sync_status or {"state": "idle"}
    if not ctx.sync_lock.acquire(blocking=False):
        return {**(rec.sync_status or {}), "state": "syncing"}
    events = getattr(registry, "events", None)
    try:
        registry.meta.set_sync_status(ctx.id, {**(rec.sync_status or {}), "state": "syncing"})
        if events is not None:
            events.emit(
                ctx.id, "sync_started",
                f"sync started ({rec.sync_type})", subject=rec.sync_type,
            )
        status = pull(rec, ctx.vault_root)
        try:
            ctx.indexer.scan_vault()
            invalidate_graph()
        except Exception as exc:  # noqa: BLE001
            log.exception("post-sync rescan failed for wiki %r", ctx.id)
            status = _err(f"rescan failed: {exc}")
        if status.get("state") == "ok" and rec.sync_config.get("push"):
            try:
                if rec.sync_type == "git":
                    status = _ok(_git_push(rec, ctx.vault_root))
                elif rec.sync_type == "s3":
                    _s3_transfer(str(ctx.vault_root), _s3_uri(rec))
                    status = _ok("synced both ways")
            except Exception as exc:  # noqa: BLE001
                log.exception("sync push failed for wiki %r", ctx.id)
                status = _err(f"push failed: {exc}")
        registry.meta.set_sync_status(ctx.id, status)
        if events is not None:
            line = (
                f"sync finished: {status.get('state', 'unknown')} "
                f"{status.get('detail', '')}"
            ).strip()
            events.emit(ctx.id, "sync_finished", line, subject=rec.sync_type, meta=status)
        return status
    finally:
        ctx.sync_lock.release()
# NEW
def sync_wiki(registry, ctx) -> dict:
    """Full sync cycle for one wiki.

    Vault mode (default): pull -> rescan -> optional push.
    Source mode (sync_config mode == "source"): pull into the scan dir
    (staging for git/s3, the configured folder for local) -> reconcile raw
    files. Source mode is pull-only — push is always skipped.
    """
    rec = registry.meta.get_wiki(ctx.id) or ctx.record
    if rec.sync_type == "none":
        return rec.sync_status or {"state": "idle"}
    if not ctx.sync_lock.acquire(blocking=False):
        return {**(rec.sync_status or {}), "state": "syncing"}
    events = getattr(registry, "events", None)
    try:
        registry.meta.set_sync_status(ctx.id, {**(rec.sync_status or {}), "state": "syncing"})
        if events is not None:
            events.emit(
                ctx.id, "sync_started",
                f"sync started ({rec.sync_type})", subject=rec.sync_type,
            )
        source_mode = (rec.sync_config or {}).get("mode") == "source"
        stats = None
        if source_mode:
            from .sources import reconcile_source, scan_dir_for

            status = pull(rec, scan_dir_for(registry, ctx))
            if status.get("state") == "ok":
                try:
                    stats = reconcile_source(registry, ctx)
                    # Phase 4 (wikis/indexnotes.py) adds here:
                    #   regenerate_index(registry, ctx)
                except Exception as exc:  # noqa: BLE001
                    log.exception("source reconcile failed for wiki %r", ctx.id)
                    status = _err(f"reconcile failed: {exc}")
        else:
            status = pull(rec, ctx.vault_root)
            try:
                ctx.indexer.scan_vault()
                invalidate_graph()
            except Exception as exc:  # noqa: BLE001
                log.exception("post-sync rescan failed for wiki %r", ctx.id)
                status = _err(f"rescan failed: {exc}")
            if status.get("state") == "ok" and rec.sync_config.get("push"):
                try:
                    if rec.sync_type == "git":
                        status = _ok(_git_push(rec, ctx.vault_root))
                    elif rec.sync_type == "s3":
                        _s3_transfer(str(ctx.vault_root), _s3_uri(rec))
                        status = _ok("synced both ways")
                except Exception as exc:  # noqa: BLE001
                    log.exception("sync push failed for wiki %r", ctx.id)
                    status = _err(f"push failed: {exc}")
        registry.meta.set_sync_status(ctx.id, status)
        if events is not None:
            meta = {**status, "stats": stats} if stats is not None else dict(status)
            events.emit(
                ctx.id, "sync_finished", _finish_line(status, stats),
                subject=rec.sync_type, meta=meta,
            )
        return status
    finally:
        ctx.sync_lock.release()


def _finish_line(status: dict, stats) -> str:
    """One-line human summary for the sync_finished event."""
    if status.get("state") != "ok":
        return f"sync failed: {status.get('detail', '')}"
    if stats is None:
        detail = status.get("detail", "")
        return f"sync finished: {detail}" if detail else "sync finished"
    return (
        f"sync finished: {stats['new']} new, {stats['changed']} changed, "
        f"{stats['removed']} removed, {stats['skipped']} skipped"
    )
```

(No import changes needed in `sync.py`: `pull`, `_err`, `_ok`, `_git_push`, `_s3_transfer`, `_s3_uri`, `invalidate_graph`, `log` are all already defined in this module; `sources` is imported lazily inside the function, mirroring how `registry.create` lazily imports `sync`.)

- [ ] **Step 4: Run again — expect PASS.**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_sources.py -v
```

Expected: `18 passed`.

- [ ] **Step 5: Full suite** (vault-mode sync tests `test_local_sync_wiki` / `test_git_sync_wiki` in `tests/test_wikis.py` exercise the unchanged else-branch and must stay green; `tests/test_events.py::test_sync_emits_started_and_finished` pins `subject == "local"` and `meta["state"] == "ok"` on the finished event and must also stay green):

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
```

Expected: all tests pass, 0 failures.

- [ ] **Step 6: Commit.**

```bash
cd /Users/huntmm04/projects/synapse && git add server/synapse/wikis/sync.py server/tests/test_sources.py && git commit -m "feat(synapse): source-mode sync_wiki — staging pull, reconcile, pull-only, sync events with stats"
```


# Phase 4 — Index Notes, Master Wiki, Master Librarian (Tasks 17–22)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every wiki gets a real `index.md` (frontmatter `kind: index`) with a server-regenerated listing region and an agent-owned enrichment region; a reserved `master` wiki is auto-created with structural bridges to every cluster index and a catalog/inventory master index; the master librarian's `enrich_index` / `bridge` / `digest` / `curate` results are applied server-side; note-mutating applies and the note CRUD API routes keep index listings fresh (and the routes emit `note_*` events); and the sync loop schedules master jobs from kv cursors and prunes the event feed.

**Spec:** `docs/superpowers/specs/2026-06-12-cluster-sources-http-librarian-design.md` §5.3, §5.4, §5.5 (events retention) (plus §5.2 master-job payload table).
**Binding contract:** `/tmp/synapse-plan/INTERFACES.md` — never rename anything defined there.

**Run tests:** `cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q` (offline; FakeEmbeddings from `tests/conftest.py`). All git commands run from `/Users/huntmm04/projects/synapse` (the git repo root is the home dir, so pathspecs below are relative to `projects/synapse`).

**Prerequisites (already landed in Phases 1–3 — verify before starting):**

- `server/synapse/wikis/events.py` exists; `WikiRegistry.__init__` sets `self.events = EventLog(<meta conn>)`; `MetaRepo` has `get_kv(key) -> str | None` / `set_kv(key, value) -> None` (Phase 1).
- `server/synapse/wikis/results.py` exists with `ResultError`, `RESULT_CONTRACTS`, `apply_result(registry, ctx, task, result)`, and working handlers for summarize/tag/link/extract (Phase 2). For enrich_index/bridge/digest/curate there are **no named stub functions** — `_HANDLERS` registers closures built by the `_not_yet_available(task_type)` factory, each raising `ResultError("handler not yet available")`; `tests/test_results_apply.py::test_phase4_handlers_not_yet_available` (parametrized over the four types) pins that message. `TASK_TYPES` in `librarian.py` already includes all new types.
- `server/synapse/wikis/sources.py` exists with `reconcile_source(registry, ctx)`, `ref_id_for`, `file_note_path`; the per-wiki `source_files` table is in `server/synapse/storage/schema.py`; `sync_wiki` has a `mode == "source"` branch that calls `reconcile_source` (Phase 3 — Task 16 left an explicit handoff comment where `regenerate_index` gets wired; Task 17 below fills it).
- `cfg.librarian.master` is a `MasterLibrarianConfig` with `digest_interval_days=7`, `bridge_curate_min_new_notes=25`, `bridge_curate_max_interval_hours=24` (Phase 1 config work).

**Cross-phase anchor caveat (applies to every "Modify" of a Phase 1–3 file):** the before-blocks below show the expected post-Phase-3 text. If a neighboring line differs slightly, match on the stated anchor line and replace the stated function/region wholesale — the function names, dispatch keys, and inserted lines are what matters.

Verified current-code facts used throughout this phase:

- `WikiRegistry.__init__(self, cfg, embed_provider, ingestor)` (`registry.py:61`); `RESERVED_IDS = {"__all__", "all", "api", "files", "mcp"}` (`registry.py:30`); `load()` at `registry.py:99`; `create()` at `registry.py:188`; `delete()` at `registry.py:236`.
- `MetaRepo.add_bridge(from_wiki, from_note, to_wiki, to_note, weight=1.0, granted_by="token") -> Bridge` (`meta.py:172`); `delete_wiki` cascades bridges + queue (`meta.py:151`).
- `LibrarianQueue(conn, claim_timeout_seconds=600)`; `enqueue_if_absent(wiki_id, task_type, note_id, payload)` dedupes open tasks via `'%"note_id": "{note_id}"%'` LIKE (`librarian.py:68`); `claim_next(wiki_id=None, agent="anonymous", types=None)` (`librarian.py:88`).
- `note_id_for(rel_path) = sha1("note:{rel_path}")` (`storage/repos.py:13`); `NoteRepo.list()` ordered by rel_path.
- `Indexer.index_file(abs_path)`, `rebuild_edges()`, `_load_embeddings(note_ids) -> dict[str, np.ndarray]` (`graph/indexer.py:133/266 (per facts)/114`).
- `invalidate_graph` is `from ..graph.graph import invalidate as invalidate_graph` (pattern used in `sync.py:16`).
- `_safe_abs(path, vault_root)` in `server/synapse/ingest/apply.py:28` rejects traversal and appends `.md`.
- `sync_wiki`/`start_sync_thread` in `wikis/sync.py:140/172`; the loop body syncs each non-`none` wiki then `time.sleep(1.0)`.
- Test conventions: tests import fakes via `from .conftest import FakeEmbeddings` (see `tests/test_wikis.py:14`); the `cfg` fixture (conftest) uses tmp dirs and `:memory:` storage.

---

### Task 17: `indexnotes.py` — per-wiki index note with regenerated listing

**Files:**
- Create: `server/synapse/wikis/indexnotes.py`
- Create: `server/tests/test_indexnotes.py`
- Modify: `server/synapse/wikis/librarian.py:193-196` (`enqueue_after_ingest` loop — skip `kind == "index"` notes)
- Modify: `server/synapse/wikis/sources.py` (end of `reconcile_source` — Phase 3 file)
- Modify: `server/synapse/wikis/sync.py` (`sync_wiki` source branch — Phase 3 handoff)
- Test: `server/tests/test_indexnotes.py`

- [ ] **Step 1: Write the failing tests**

Create `server/tests/test_indexnotes.py`:

```python
"""Index notes: server-generated listing region + agent enrichment region."""

from __future__ import annotations

import time

import pytest

from synapse.wikis.registry import WikiRegistry

from .conftest import FakeEmbeddings

INDEX = "index.md"


@pytest.fixture
def registry(cfg):
    reg = WikiRegistry(cfg, FakeEmbeddings(), None)
    reg.load()
    yield reg
    reg.stop_all()


def _seed_source_row(
    ctx, path, ref_id, state="active", extracted_hash=None, content_hash="h1"
):
    ctx.conn.execute(
        "INSERT OR REPLACE INTO source_files "
        "(path, content_hash, size, ref_id, state, extracted_hash, last_seen) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (path, content_hash, 10, ref_id, state, extracted_hash, time.time()),
    )
    ctx.conn.commit()


def test_regenerate_creates_index_note_with_frontmatter(registry):
    from synapse.wikis.indexnotes import regenerate_index

    ctx = registry.default
    regenerate_index(registry, ctx)
    text = (ctx.vault_root / INDEX).read_text(encoding="utf-8")
    assert "kind: index" in text
    assert "title: Main index" in text
    note = ctx.repos.notes.get_by_path(INDEX)
    assert note is not None and note.kind == "index"


def test_listing_files_flags_and_links(registry):
    from synapse.wikis.indexnotes import LISTING_END, LISTING_START, regenerate_index

    ctx = registry.default
    (ctx.refs_dir / "aaa111aaa111__main-py").write_bytes(b"print('hi')")
    _seed_source_row(ctx, "src/Main.PY", "aaa111aaa111", state="active")
    _seed_source_row(ctx, "gone.txt", "bbb222bbb222", state="deleted_upstream",
                     extracted_hash="h1")
    _seed_source_row(ctx, "bad.bin", "ccc333ccc333", state="failed")
    _seed_source_row(ctx, "blob.dat", "ddd444ddd444", state="skipped")
    regenerate_index(registry, ctx)
    text = (ctx.vault_root / INDEX).read_text(encoding="utf-8")
    listing = text.split(LISTING_START)[1].split(LISTING_END)[0]
    assert "[[files/src/main-py|src/Main.PY]]" in listing
    assert "[original](/files/aaa111aaa111__main-py)" in listing
    assert "extraction pending" in listing      # active row, extracted_hash NULL
    assert "deleted upstream" in listing
    assert "extraction failed" in listing
    assert "skipped (binary)" in listing
    assert "4 files" in listing
    assert "Last sync:" in listing


def test_notes_section_lists_concept_notes_only(registry):
    from synapse.wikis.indexnotes import regenerate_index

    ctx = registry.default
    (ctx.vault_root / "concepts").mkdir(parents=True, exist_ok=True)
    (ctx.vault_root / "concepts" / "alpha.md").write_text("# Alpha\nidea",
                                                          encoding="utf-8")
    (ctx.vault_root / "files").mkdir(parents=True, exist_ok=True)
    (ctx.vault_root / "files" / "thing.md").write_text("# Thing\nfile note",
                                                       encoding="utf-8")
    ctx.indexer.scan_vault()
    regenerate_index(registry, ctx)
    regenerate_index(registry, ctx)  # second pass: index note now exists in repo
    text = (ctx.vault_root / INDEX).read_text(encoding="utf-8")
    notes_part = text.split("## Notes")[1]
    assert "[[concepts/alpha|Alpha]]" in notes_part
    assert "[[files/thing" not in notes_part     # file notes live in Files section
    assert "[[index|" not in notes_part          # never lists itself


def test_regenerate_idempotent_byte_identical(registry):
    from synapse.wikis.indexnotes import regenerate_index

    ctx = registry.default
    _seed_source_row(ctx, "a.txt", "eee555eee555")
    regenerate_index(registry, ctx)
    first = (ctx.vault_root / INDEX).read_bytes()
    regenerate_index(registry, ctx)
    assert (ctx.vault_root / INDEX).read_bytes() == first
    events = registry.events.list(wiki="default", kinds=["index_updated"])
    assert len(events) == 1  # the no-op rerun emitted nothing


def test_index_note_not_auto_enqueued(registry):
    from types import SimpleNamespace

    from synapse.wikis.indexnotes import regenerate_index
    from synapse.wikis.librarian import LibrarianQueue, enqueue_after_ingest

    ctx = registry.default
    regenerate_index(registry, ctx)
    queue = LibrarianQueue(registry.meta.conn)
    summary = SimpleNamespace(created=[INDEX], reference_path=None)
    enqueue_after_ingest(queue, "default", summary, ctx.repos)
    # The untagged index note must NOT pick up a "tag" task.
    assert all(t["task_type"] != "tag" for t in queue.list("default"))


def test_sync_wiki_source_mode_regenerates_index(registry, tmp_path):
    from synapse.wikis import sync as sync_mod

    src = tmp_path / "src-folder"
    src.mkdir()
    (src / "notes.txt").write_text("plain text file", encoding="utf-8")
    ctx = registry.create(
        "srcwiki", "Src Wiki", sync_type="local",
        sync_config={"path": str(src), "mode": "source"},
    )
    sync_mod.sync_wiki(registry, ctx)
    text = (ctx.vault_root / INDEX).read_text(encoding="utf-8")
    assert "notes.txt" in text
```

- [ ] **Step 2: Run the tests — verify they fail**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_indexnotes.py -v
```

Expected: every test errors during import with
`ModuleNotFoundError: No module named 'synapse.wikis.indexnotes'`.

- [ ] **Step 3: Create `server/synapse/wikis/indexnotes.py`**

Full file:

```python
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
    except Exception:  # noqa: BLE001
        log.exception("index regeneration failed for wiki %r", ctx.id)
```

- [ ] **Step 4: Guard `enqueue_after_ingest` against index notes**

In `server/synapse/wikis/librarian.py` (lines 193–196), inside `enqueue_after_ingest`:

Old:

```python
        for rel_path in paths:
            note = repos.notes.get(note_id_for(rel_path))
            if note is None:
                continue
```

New:

```python
        for rel_path in paths:
            note = repos.notes.get(note_id_for(rel_path))
            if note is None or note.kind == "index":
                continue
```

- [ ] **Step 5: Wire the trigger at the end of `reconcile_source`**

In `server/synapse/wikis/sources.py` (Phase 3 file), `reconcile_source` ends with `return stats` — the counts dict whose keys are fixed by INTERFACES: `{"new": ..., "changed": ..., "removed": ..., "skipped": ...}`. **Anchor on the final `return stats`** (there is an earlier `return stats` guard right after the `scan_dir.is_dir()` check near the top of the function — leave that one alone) and insert the regen call immediately before it:

Old (tail of `reconcile_source`):

```python
    return stats
```

New:

```python
    from . import indexnotes

    indexnotes.regenerate_index(registry, ctx)
    return stats
```

(The import is local to dodge the `sources` ↔ `indexnotes` cycle: `indexnotes._build_listing` imports `file_note_path` from `sources`, also locally.)

- [ ] **Step 6: Fill the Phase 3 handoff in `sync_wiki`'s source branch**

In `server/synapse/wikis/sync.py`, Phase 3's Task 16 rewrote `sync_wiki` with a source-mode branch (staging pull, reconcile, pull-only) carrying an explicit handoff comment for this task. **Anchor on the `stats = reconcile_source(registry, ctx)` call.** Expected before (verbatim from the Phase 3 Task 16 install):

```python
        source_mode = (rec.sync_config or {}).get("mode") == "source"
        stats = None
        if source_mode:
            from .sources import reconcile_source, scan_dir_for

            status = pull(rec, scan_dir_for(registry, ctx))
            if status.get("state") == "ok":
                try:
                    stats = reconcile_source(registry, ctx)
                    # Phase 4 (wikis/indexnotes.py) adds here:
                    #   regenerate_index(registry, ctx)
                except Exception as exc:  # noqa: BLE001
                    log.exception("source reconcile failed for wiki %r", ctx.id)
                    status = _err(f"reconcile failed: {exc}")
```

After (the two-line handoff comment becomes the real call; the import joins the existing lazy import block):

```python
        source_mode = (rec.sync_config or {}).get("mode") == "source"
        stats = None
        if source_mode:
            from .indexnotes import regenerate_index
            from .sources import reconcile_source, scan_dir_for

            status = pull(rec, scan_dir_for(registry, ctx))
            if status.get("state") == "ok":
                try:
                    stats = reconcile_source(registry, ctx)
                    regenerate_index(registry, ctx)
                except Exception as exc:  # noqa: BLE001
                    log.exception("source reconcile failed for wiki %r", ctx.id)
                    status = _err(f"reconcile failed: {exc}")
```

`regenerate_index` is a fast no-op when nothing changed, so the double trigger (reconcile tail + sync branch) is harmless by design.

- [ ] **Step 7: Run the tests — verify they pass**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_indexnotes.py -v
```

Expected: 6 passed.

- [ ] **Step 8: Run the full suite (no regressions)**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
```

- [ ] **Step 9: Commit**

```bash
cd /Users/huntmm04/projects/synapse && git add server/synapse/wikis/indexnotes.py server/synapse/wikis/librarian.py server/synapse/wikis/sources.py server/synapse/wikis/sync.py server/tests/test_indexnotes.py && git commit -m "feat(synapse): per-wiki index notes with server-generated listing"
```

---

### Task 18: enrichment merge + `enrich_index` apply handler + debounced enqueue + apply-triggered index refresh

**Files:**
- Modify: `server/synapse/wikis/indexnotes.py` (add `merge_enrichment`, enrichment parsing, `_enqueue_enrichment_if_needed`; extend `regenerate_index` tail)
- Modify: `server/synapse/wikis/results.py` (new `_apply_enrich_index` + its `_HANDLERS` entry; index refresh after note-mutating applies)
- Modify: `server/tests/test_results_apply.py` (trim the Phase 2 placeholder test; pin the new handler's schema rejection)
- Test: `server/tests/test_indexnotes.py` (append)

- [ ] **Step 1: Write the failing tests**

Append to `server/tests/test_indexnotes.py`:

```python
def test_enrichment_survives_listing_regen(registry):
    from synapse.wikis.indexnotes import (
        ENRICH_END,
        ENRICH_START,
        merge_enrichment,
        regenerate_index,
    )

    ctx = registry.default
    _seed_source_row(ctx, "a.txt", "fff666fff666")
    regenerate_index(registry, ctx)
    merge_enrichment(registry, ctx, "A tiny cluster.", {"a.txt": "Plain text sample."})
    _seed_source_row(ctx, "b.txt", "aaa777aaa777")
    regenerate_index(registry, ctx)  # listing changes; enrichment must survive
    text = (ctx.vault_root / INDEX).read_text(encoding="utf-8")
    enrich = text.split(ENRICH_START)[1].split(ENRICH_END)[0]
    assert "A tiny cluster." in enrich
    assert "- **a.txt** — Plain text sample." in enrich
    assert "b.txt" in text.split(ENRICH_START)[0]  # new listing entry landed


def test_listing_survives_enrichment_merge(registry):
    from synapse.wikis.indexnotes import (
        LISTING_END,
        LISTING_START,
        merge_enrichment,
        regenerate_index,
    )

    ctx = registry.default
    _seed_source_row(ctx, "a.txt", "abc888abc888")
    regenerate_index(registry, ctx)
    text = (ctx.vault_root / INDEX).read_text(encoding="utf-8")
    listing_before = text.split(LISTING_START)[1].split(LISTING_END)[0]
    merge_enrichment(registry, ctx, "Overview.", {"a.txt": "one-liner"})
    merge_enrichment(registry, ctx, "", {"new.md": "another"})  # merge by key
    text = (ctx.vault_root / INDEX).read_text(encoding="utf-8")
    assert text.split(LISTING_START)[1].split(LISTING_END)[0] == listing_before
    enrich = text.split("<!-- synapse:enrichment:start -->")[1]
    assert "Overview." in enrich            # empty overview kept the old one
    assert "- **a.txt** — one-liner" in enrich
    assert "- **new.md** — another" in enrich


def test_regenerate_enqueues_enrich_index_once(registry):
    from synapse.wikis.indexnotes import regenerate_index
    from synapse.wikis.librarian import LibrarianQueue

    ctx = registry.default
    _seed_source_row(ctx, "a.txt", "bcd999bcd999")
    regenerate_index(registry, ctx)
    regenerate_index(registry, ctx)  # dedupe: still exactly one open task
    queue = LibrarianQueue(registry.meta.conn)
    tasks = [t for t in queue.list("default") if t["task_type"] == "enrich_index"]
    assert len(tasks) == 1
    payload = tasks[0]["payload"]
    assert payload["path"] == INDEX
    assert {"key": "a.txt", "title": "a.txt"} in payload["entries"]


def test_apply_enrich_index_result(registry):
    from synapse.wikis.indexnotes import regenerate_index
    from synapse.wikis.librarian import LibrarianQueue
    from synapse.wikis.results import ResultError, apply_result

    ctx = registry.default
    _seed_source_row(ctx, "a.txt", "cde000cde000")
    regenerate_index(registry, ctx)
    queue = LibrarianQueue(registry.meta.conn)
    task = queue.claim_next(wiki_id="default", agent="t", types=["enrich_index"])
    assert task is not None

    with pytest.raises(ResultError):
        apply_result(registry, ctx, task, {"overview": 7, "entries": []})

    applied = apply_result(
        registry, ctx, task,
        {"overview": "Cluster overview.", "entries": {"a.txt": "A text file."}},
    )
    assert applied["entries_merged"] == 1
    text = (ctx.vault_root / INDEX).read_text(encoding="utf-8")
    assert "Cluster overview." in text
    assert "- **a.txt** — A text file." in text


def test_apply_extract_refreshes_index_listing(registry):
    from synapse.wikis.indexnotes import regenerate_index
    from synapse.wikis.results import apply_result

    ctx = registry.default
    _seed_source_row(ctx, "src/main.py", "abc123def456", state="active",
                     extracted_hash=None, content_hash="hash-1")
    regenerate_index(registry, ctx)
    assert "extraction pending" in (ctx.vault_root / INDEX).read_text(encoding="utf-8")
    task = {
        "id": "t-x", "wiki_id": "default", "task_type": "extract",
        "payload": {"ref_id": "abc123def456", "source_path": "src/main.py",
                    "note_path": "files/src/main-py.md"},
        "status": "claimed", "claimed_by": "t", "claimed_at": 0.0,
        "completed_at": None, "result": None, "error": None, "created_at": 0.0,
    }
    apply_result(registry, ctx, task, {"title": "main.py", "body": "Body."})
    text = (ctx.vault_root / INDEX).read_text(encoding="utf-8")
    assert "extraction pending" not in text     # apply refreshed the listing
    assert "[[files/src/main-py|src/main.py]]" in text
```

- [ ] **Step 2: Trim the Phase 2 placeholder test (enrich_index only)**

**Strategy for `test_phase4_handlers_not_yet_available`:** Phase 2 Task 6 parametrized it over all four master-era types against the `_not_yet_available` placeholders. This task implements `enrich_index`, so its case is removed here and replaced by a schema-rejection test pinned to the real handler's error messages; Task 21 then deletes the parametrized test outright and does the same for bridge/digest/curate.

In `server/tests/test_results_apply.py`, replace this block (verbatim from Phase 2 Task 6):

Old:

```python
# ------------------------------------------------- not-yet-available handlers
@pytest.mark.parametrize("task_type", ["enrich_index", "bridge", "digest", "curate"])
def test_phase4_handlers_not_yet_available(env, task_type):
    task = _task(task_type, {})
    with pytest.raises(ResultError, match="not yet available"):
        apply_result(env.registry, env.ctx, task, {"anything": True})
```

New:

```python
# ------------------------------------------------- not-yet-available handlers
@pytest.mark.parametrize("task_type", ["bridge", "digest", "curate"])
def test_phase4_handlers_not_yet_available(env, task_type):
    task = _task(task_type, {})
    with pytest.raises(ResultError, match="not yet available"):
        apply_result(env.registry, env.ctx, task, {"anything": True})


def test_apply_enrich_index_rejects_bad_schema(env):
    task = _task("enrich_index", {})
    with pytest.raises(ResultError, match="overview"):
        apply_result(env.registry, env.ctx, task, {"anything": True})
    with pytest.raises(ResultError, match="entries"):
        apply_result(env.registry, env.ctx, task, {"overview": "ok", "entries": ["x"]})
```

- [ ] **Step 3: Run the tests — verify they fail**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_indexnotes.py tests/test_results_apply.py -v
```

Expected: six failures —
- `test_enrichment_survives_listing_regen` / `test_listing_survives_enrichment_merge` with
`ImportError: cannot import name 'merge_enrichment' from 'synapse.wikis.indexnotes'`;
- `test_regenerate_enqueues_enrich_index_once` with `assert 0 == 1` (nothing enqueued);
- `test_apply_enrich_index_result` with `AssertionError` at `assert task is not None`
(nothing enqueues `enrich_index` yet, so there is nothing to claim);
- `test_apply_extract_refreshes_index_listing` with `AssertionError` ("extraction pending"
is still in the listing — the apply layer does not refresh the index yet);
- `test_results_apply.py::test_apply_enrich_index_rejects_bad_schema` with `Failed` — the
placeholder raises `ResultError("handler not yet available")`, which does not match `"overview"`.

The six Task 17 tests and the remaining 24 `test_results_apply.py` tests still pass.

- [ ] **Step 4: Add enrichment code to `indexnotes.py`**

4a. Extend the imports at the top of `server/synapse/wikis/indexnotes.py`:

Old:

```python
from ..graph.graph import invalidate as invalidate_graph
```

New:

```python
from ..graph.graph import invalidate as invalidate_graph
from ..storage.repos import note_id_for
```

4b. Append these definitions to the end of the file:

```python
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
```

4c. Wire the enqueue into `regenerate_index` (call site: end of the function, after the conditional write — so it runs even on no-op regens):

Old (tail of `regenerate_index` from Task 17):

```python
            registry.events.emit(
                ctx.id,
                "index_updated",
                f"index listing regenerated for {ctx.id}",
                subject=INDEX_PATH,
            )
    except Exception:  # noqa: BLE001
        log.exception("index regeneration failed for wiki %r", ctx.id)
```

New:

```python
            registry.events.emit(
                ctx.id,
                "index_updated",
                f"index listing regenerated for {ctx.id}",
                subject=INDEX_PATH,
            )
        _enqueue_enrichment_if_needed(registry, ctx, new_text)
    except Exception:  # noqa: BLE001
        log.exception("index regeneration failed for wiki %r", ctx.id)
```

- [ ] **Step 5: Implement `_apply_enrich_index` in `results.py` and register it**

Phase 2 defined **no named stub** for this type — `_HANDLERS` registers a closure built by the `_not_yet_available(task_type)` factory. Add the real handler as a new function, then swap the dict entry.

5a. Add this function immediately after `_apply_extract` (and before `_not_yet_available`):

```python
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
```

5b. Swap the `_HANDLERS` registration (keep `_not_yet_available` itself — bridge/digest/curate still use it until Task 21). Old (verbatim from Phase 2, after Task 7 added the `extract` entry):

```python
_HANDLERS = {
    "summarize": _apply_summarize,
    "tag": _apply_tag,
    "link": _apply_link,
    "extract": _apply_extract,
    # Master-librarian handlers arrive in a later phase (Phase 4):
    "enrich_index": _not_yet_available("enrich_index"),
    "bridge": _not_yet_available("bridge"),
    "digest": _not_yet_available("digest"),
    "curate": _not_yet_available("curate"),
}
```

New:

```python
_HANDLERS = {
    "summarize": _apply_summarize,
    "tag": _apply_tag,
    "link": _apply_link,
    "extract": _apply_extract,
    "enrich_index": _apply_enrich_index,
    # Remaining master-librarian handlers arrive in Task 21:
    "bridge": _not_yet_available("bridge"),
    "digest": _not_yet_available("digest"),
    "curate": _not_yet_available("curate"),
}
```

(`RESULT_CONTRACTS["enrich_index"]` — the plain-dict doc served by `/api/librarian/help` — already describes this payload/result shape from Phase 2; leave it as is.)

- [ ] **Step 6: Refresh the cluster index after note-mutating applies**

Spec §5.3 / INTERFACES triggers ("apply_result writes"): a summarize/tag/link/extract apply must regenerate the index, otherwise listing flags go stale (an extract apply sets `extracted_hash` but "extraction pending" would keep showing). `enrich_index` writes the index itself; bridge/digest/curate handle their own regeneration when they land in Task 21.

6a. In `server/synapse/wikis/results.py`, insert this constant immediately above the `_HANDLERS = {` line:

```python
# Applies that mutate notes refresh the wiki's index listing (spec §5.3).
_INDEX_REFRESH_TYPES = frozenset({"summarize", "tag", "link", "extract"})
```

6b. Change the tail of `apply_result`. Old (verbatim from Phase 2):

```python
    if not isinstance(result, dict):
        raise ResultError("result must be a JSON object")
    handler = _HANDLERS.get(task.get("task_type"))
    if handler is None:
        # Legacy/unknown task types (e.g. "ingest"): store the result verbatim.
        return {"stored": True}
    with ctx.sync_lock:
        return handler(registry, ctx, task, result)
```

New:

```python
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
```

(Per-apply regeneration is cheap and queue-safe: `regenerate_index` skips byte-identical writes, never raises, and the `enrich_index` enqueue inside it is debounced by `enqueue_if_absent` — the module-level mechanism from Step 4. It runs inside the `with ctx.sync_lock:` block because `regenerate_index`'s contract is "callers hold `ctx.sync_lock`".)

- [ ] **Step 7: Run the tests — verify they pass**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_indexnotes.py tests/test_results_apply.py -v
```

Expected: 36 passed (11 in test_indexnotes.py, 25 in test_results_apply.py).

- [ ] **Step 8: Run the full suite**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
```

- [ ] **Step 9: Commit**

```bash
cd /Users/huntmm04/projects/synapse && git add server/synapse/wikis/indexnotes.py server/synapse/wikis/results.py server/tests/test_indexnotes.py server/tests/test_results_apply.py && git commit -m "feat(synapse): index enrichment merge + enrich_index apply handler + apply-triggered index refresh"
```

---

### Task 19: reserved `master` wiki + structural bridges

**Files:**
- Modify: `server/synapse/wikis/registry.py:30` (`RESERVED_IDS`), `:24` (import), `:99-109` (`load`), `:188-234` (`create`), `:236-251` (`delete`), plus new `ensure_master` method
- Create: `server/tests/test_master.py`
- Test: `server/tests/test_master.py`

- [ ] **Step 1: Write the failing tests**

Create `server/tests/test_master.py`:

```python
"""Master wiki: auto-creation, reservation, structural bridges, catalog, jobs."""

from __future__ import annotations

import time

import pytest

from synapse.storage.repos import Note, note_id_for
from synapse.wikis.registry import RESERVED_IDS, WikiRegistry

from .conftest import FakeEmbeddings

INDEX_ID = note_id_for("index.md")


@pytest.fixture
def registry(cfg):
    reg = WikiRegistry(cfg, FakeEmbeddings(), None)
    reg.load()
    yield reg
    reg.stop_all()


def test_master_autocreated_on_load(registry):
    ctx = registry.get("master")
    rec = registry.meta.get_wiki("master")
    assert rec.name == "Master"
    assert rec.color == "#d4a843"
    assert rec.sync_type == "none"
    assert ctx.vault_root.exists()


def test_master_reserved_and_undeletable(registry):
    assert "master" in RESERVED_IDS
    with pytest.raises(ValueError):
        registry.create("master", "Evil Twin")
    with pytest.raises(ValueError):
        registry.delete("master")


def test_structural_bridges_created_and_pruned(registry):
    registry.create("team", "Team")
    bridges = registry.meta.list_bridges("team")
    pairs = {(b.from_wiki, b.to_wiki) for b in bridges}
    assert ("master", "team") in pairs
    assert ("team", "master") in pairs
    for b in bridges:
        assert b.from_note == INDEX_ID and b.to_note == INDEX_ID
        assert b.weight == 1.0
        assert b.granted_by == "server"
    events = registry.events.list(wiki="team", kinds=["bridge_created"])
    assert len(events) >= 1
    registry.delete("team")
    assert registry.meta.list_bridges("team") == []


def test_master_bridges_backfilled_for_existing_wikis(registry):
    # 'default' predates master creation; ensure_master backfills its bridges.
    pairs = {(b.from_wiki, b.to_wiki) for b in registry.meta.list_bridges("default")}
    assert ("master", "default") in pairs
    assert ("default", "master") in pairs
```

- [ ] **Step 2: Run the tests — verify they fail**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_master.py -v
```

Expected: `test_master_autocreated_on_load` fails with `KeyError: 'master'`;
`test_master_reserved_and_undeletable` with `assert 'master' in RESERVED_IDS` →
`AssertionError`; the bridge tests with `assert ('master', 'team') in pairs` /
`('master', 'default') in pairs` → `AssertionError`.

- [ ] **Step 3: Implement in `server/synapse/wikis/registry.py`**

3a. Reserve the id (line 30):

Old:

```python
RESERVED_IDS = {"__all__", "all", "api", "files", "mcp"}
```

New:

```python
RESERVED_IDS = {"__all__", "all", "api", "files", "master", "mcp"}
```

3b. Import `note_id_for` (line 24):

Old:

```python
from ..storage.repos import EdgeRepo, NoteRepo, QueryRepo
```

New:

```python
from ..storage.repos import EdgeRepo, NoteRepo, QueryRepo, note_id_for
```

3c. Call `ensure_master()` from `load()` before contexts are built (so the
master row gets its context in the same loop). Anchor: the `for rec in
self.meta.list_wikis():` loop in `load()` (Phase 1 left this method intact):

Old:

```python
        if self.meta.get_wiki("default") is None:
            self.meta.upsert_wiki(
                WikiRecord(id="default", name="Main", color="#d4a843", created_at=time.time())
            )
        for rec in self.meta.list_wikis():
```

New:

```python
        if self.meta.get_wiki("default") is None:
            self.meta.upsert_wiki(
                WikiRecord(id="default", name="Main", color="#d4a843", created_at=time.time())
            )
        self.ensure_master()
        for rec in self.meta.list_wikis():
```

3d. Add `ensure_master` as a method right after `load()`:

```python
    def ensure_master(self) -> None:
        """Create the reserved master wiki and its structural bridges.

        Idempotent: re-running upserts the same bridge rows (``add_bridge``
        is ON CONFLICT-safe) and emits nothing after first creation.
        """
        if self.meta.get_wiki("master") is None:
            self.meta.upsert_wiki(
                WikiRecord(
                    id="master",
                    name="Master",
                    color="#d4a843",
                    sync_type="none",
                    created_at=time.time(),
                )
            )
            self.events.emit(
                "master", "wiki_created", "master wiki created", subject="master"
            )
        idx = note_id_for("index.md")
        for rec in self.meta.list_wikis():
            if rec.id == "master":
                continue
            self.meta.add_bridge("master", idx, rec.id, idx, weight=1.0, granted_by="server")
            self.meta.add_bridge(rec.id, idx, "master", idx, weight=1.0, granted_by="server")
```

(Note id of every wiki's `index.md` is the same value — `note_id_for` hashes the
vault-relative path only — so both bridge endpoints use `idx`. Two **directed**
bridges per wiki, per the spec's "master index ↔ cluster index".)

3e. Create structural bridges in `create()`. Anchor: the line
`self.contexts[wid] = ctx` (Phase 1 added a `wiki_created` emit near the end of
`create()`; insert this block immediately after the contexts assignment,
regardless of where that emit sits):

Old:

```python
        ctx = self._build_context(rec)
        self.contexts[wid] = ctx
```

New:

```python
        ctx = self._build_context(rec)
        self.contexts[wid] = ctx
        if self.meta.get_wiki("master") is not None:
            idx = note_id_for("index.md")
            self.meta.add_bridge("master", idx, wid, idx, weight=1.0, granted_by="server")
            self.meta.add_bridge(wid, idx, "master", idx, weight=1.0, granted_by="server")
            self.events.emit(
                wid, "bridge_created", f"structural bridge master <-> {wid}",
                subject=idx, meta={"from_wiki": "master", "to_wiki": wid},
            )
            self.events.emit(
                "master", "bridge_created", f"structural bridge {wid} <-> master",
                subject=idx, meta={"from_wiki": wid, "to_wiki": "master"},
            )
```

3f. Guard `delete()` (line 236). Bridges are pruned automatically — `meta.delete_wiki` already cascades `DELETE FROM bridges WHERE from_wiki=? OR to_wiki=?` (`meta.py:152`):

Old:

```python
    def delete(self, wiki_id: str) -> None:
        if wiki_id == "default":
            raise ValueError("the default wiki cannot be deleted")
```

New:

```python
    def delete(self, wiki_id: str) -> None:
        if wiki_id == "default":
            raise ValueError("the default wiki cannot be deleted")
        if wiki_id == "master":
            raise ValueError("the master wiki cannot be deleted")
```

(API behavior comes free: `wiki_routes.py:91-94` already maps `ValueError` from
`reg.delete` to HTTP 400, and `create_wiki` maps the reserved-id `ValueError`
to 400 at `wiki_routes.py:81-82`.)

- [ ] **Step 4: Run the tests — verify they pass**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_master.py -v
```

Expected: 4 passed.

- [ ] **Step 5: Run the full suite**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
```

Watch `tests/test_wikis.py` in particular: every API test that lists wikis now
also sees `master`; the existing assertions use `any(...)` membership checks,
so they keep passing.

- [ ] **Step 6: Commit**

```bash
cd /Users/huntmm04/projects/synapse && git add server/synapse/wikis/registry.py server/tests/test_master.py && git commit -m "feat(synapse): reserved master wiki + structural bridges"
```

---

### Task 20: `regenerate_master_index` — catalog, rollups, debounce + note-route triggers

**Files:**
- Modify: `server/synapse/wikis/indexnotes.py` (add debounce state, `mark_master_dirty`, `master_regen_due`, `_master_catalog`, `regenerate_master_index`; extend `regenerate_index` tail)
- Modify: `server/synapse/wikis/registry.py` (`load()` tail, `create()` tail, `delete()` tail)
- Modify: `server/synapse/wikis/sync.py` (`start_sync_thread` loop — flush dirty master)
- Modify: `server/synapse/api/routes.py` (`_note_event` helper; note create/update/delete emit `note_*` events + regenerate the index)
- Modify: `server/tests/test_wikis.py` (claim-type filters + index-aware title sets — fallout of the route trigger)
- Test: `server/tests/test_master.py` (append), `server/tests/test_api.py` (append)

- [ ] **Step 1: Write the failing tests**

Append to `server/tests/test_master.py`:

```python
def test_master_index_written_at_load(registry):
    text = (registry.get("master").vault_root / "index.md").read_text(encoding="utf-8")
    assert "kind: index" in text
    assert "title: Master index" in text


def test_master_index_catalog(registry):
    from synapse.wikis.indexnotes import regenerate_master_index

    ctx = registry.create("team", "Team", color="#112233")
    (ctx.vault_root / "alpha.md").write_text("# Alpha\nidea", encoding="utf-8")
    ctx.indexer.index_file(ctx.vault_root / "alpha.md")
    regenerate_master_index(registry, force=True)
    mtext = (registry.get("master").vault_root / "index.md").read_text(encoding="utf-8")
    assert "## Team (team)" in mtext
    assert f"[Cluster index](/note/{INDEX_ID}?wiki=team)" in mtext
    assert f"[Alpha](/note/{note_id_for('alpha.md')}?wiki=team)" in mtext
    assert "- Sync: idle" in mtext
    assert "- Notes: 1" in mtext


def test_master_index_rollup_over_threshold(registry):
    from synapse.wikis.indexnotes import (
        MASTER_ROLLUP_THRESHOLD,
        regenerate_master_index,
    )

    ctx = registry.create("big", "Big")
    for i in range(MASTER_ROLLUP_THRESHOLD + 1):
        rel = f"docs/n{i:03d}.md"
        ctx.repos.notes.upsert(
            Note(id=note_id_for(rel), rel_path=rel, title=f"N{i}", content="x")
        )
    regenerate_master_index(registry, force=True)
    mtext = (registry.get("master").vault_root / "index.md").read_text(encoding="utf-8")
    assert f"- docs/ — {MASTER_ROLLUP_THRESHOLD + 1} notes" in mtext
    assert "Full list in the [cluster index]" in mtext
    # No per-note links for the rolled-up cluster:
    assert f"/note/{note_id_for('docs/n000.md')}?wiki=big" not in mtext


def test_master_regen_debounce_and_dirty_flag(registry, monkeypatch):
    from synapse.wikis import indexnotes

    monkeypatch.setattr(indexnotes, "_master_dirty", False)
    monkeypatch.setattr(indexnotes, "_master_last_regen", 0.0)
    indexnotes.regenerate_master_index(registry, force=True)  # stamps the clock
    assert indexnotes._master_dirty is False
    indexnotes.regenerate_master_index(registry)  # within 5s: marks dirty only
    assert indexnotes._master_dirty is True
    assert indexnotes.master_regen_due() is False
    monkeypatch.setattr(
        indexnotes,
        "_master_last_regen",
        time.monotonic() - indexnotes.MASTER_REGEN_DEBOUNCE_SECONDS - 1,
    )
    assert indexnotes.master_regen_due() is True


def test_cluster_regen_marks_master_dirty(registry, monkeypatch):
    from synapse.wikis import indexnotes

    monkeypatch.setattr(indexnotes, "_master_dirty", False)
    indexnotes.regenerate_index(registry, registry.default)
    assert indexnotes._master_dirty is True
```

- [ ] **Step 2: Run the tests — verify they fail**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_master.py -v
```

Expected: `test_master_index_written_at_load` fails with `FileNotFoundError`
(no master `index.md` yet); the catalog/rollup tests with
`ImportError: cannot import name 'regenerate_master_index'`; the debounce test
with `AttributeError: ... has no attribute '_master_dirty'`;
`test_cluster_regen_marks_master_dirty` likewise. The Task 19 tests still pass.

- [ ] **Step 3: Add master-index code to `indexnotes.py`**

3a. Append to the end of `server/synapse/wikis/indexnotes.py`:

```python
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
```

3b. Mark master dirty from every cluster-index regen (`regenerate_index` only
sets the flag — it runs while the cluster's `sync_lock` is held, and an inline
master rebuild taking other locks there could deadlock):

Old (tail of `regenerate_index` from Task 18):

```python
        _enqueue_enrichment_if_needed(registry, ctx, new_text)
    except Exception:  # noqa: BLE001
        log.exception("index regeneration failed for wiki %r", ctx.id)
```

New:

```python
        _enqueue_enrichment_if_needed(registry, ctx, new_text)
        mark_master_dirty()
    except Exception:  # noqa: BLE001
        log.exception("index regeneration failed for wiki %r", ctx.id)
```

- [ ] **Step 4: Trigger from registry load/create/delete**

All three edits in `server/synapse/wikis/registry.py`, using a local import
(`registry` must not import `indexnotes` at module top — `indexnotes` is
imported lazily everywhere to keep the wikis package cycle-free).

4a. End of `load()` — fulfils the INTERFACES "ensure_master() ... then
regenerate_master_index" sequencing (the master context only exists after the
build loop):

Old:

```python
        self.ensure_master()
        for rec in self.meta.list_wikis():
            try:
                self.contexts[rec.id] = self._build_context(rec)
            except Exception:  # noqa: BLE001
                log.exception("failed to load wiki %r — skipping", rec.id)
```

New:

```python
        self.ensure_master()
        for rec in self.meta.list_wikis():
            try:
                self.contexts[rec.id] = self._build_context(rec)
            except Exception:  # noqa: BLE001
                log.exception("failed to load wiki %r — skipping", rec.id)
        from . import indexnotes

        indexnotes.regenerate_master_index(self, force=True)
```

4b. End of `create()` — anchor on the final `return ctx` (the `wiki_created` emit line below is the Phase 1 Task 3 result):

Old:

```python
        if self.cfg.vault.watch:
            self.start_watchers()
        self.events.emit(wid, "wiki_created", f"wiki '{rec.name}' created", subject=wid)
        return ctx
```

New:

```python
        if self.cfg.vault.watch:
            self.start_watchers()
        self.events.emit(wid, "wiki_created", f"wiki '{rec.name}' created", subject=wid)
        from . import indexnotes

        indexnotes.regenerate_master_index(self)
        return ctx
```

4c. End of `delete()` — anchor on the trailing comment (the `wiki_deleted` emit line below is the Phase 1 Task 3 result):

Old:

```python
        self.meta.delete_wiki(wiki_id)
        self.events.emit(wiki_id, "wiki_deleted", f"wiki '{wiki_id}' deleted", subject=wiki_id)
        # The wiki's data directory is intentionally left on disk for safety.
```

New:

```python
        self.meta.delete_wiki(wiki_id)
        self.events.emit(wiki_id, "wiki_deleted", f"wiki '{wiki_id}' deleted", subject=wiki_id)
        # The wiki's data directory is intentionally left on disk for safety.
        from . import indexnotes

        indexnotes.regenerate_master_index(self)
```

- [ ] **Step 5: Flush the dirty master from the sync loop**

In `server/synapse/wikis/sync.py`, `start_sync_thread`'s `_loop`. **Anchor on
the `except` of the `sync_wiki` call and the trailing `time.sleep(1.0)`** — the
flush goes after the per-wiki sync `for` loop, still inside the
`if time.time() - last >= interval_seconds:` block (Task 22 later appends
`schedule_master_jobs` + `prune_events` right after it):

Old:

```python
                    try:
                        sync_wiki(registry, ctx)
                    except Exception:  # noqa: BLE001
                        log.exception("background sync failed for wiki %r", ctx.id)
            time.sleep(1.0)
```

New:

```python
                    try:
                        sync_wiki(registry, ctx)
                    except Exception:  # noqa: BLE001
                        log.exception("background sync failed for wiki %r", ctx.id)
                from . import indexnotes

                if indexnotes.master_regen_due():
                    indexnotes.regenerate_master_index(registry)
            time.sleep(1.0)
```

(`regenerate_master_index` never raises, so no extra try/except is needed.)

- [ ] **Step 6: Run the tests — verify they pass**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_master.py tests/test_indexnotes.py -v
```

Expected: 20 passed (9 in test_master.py, 11 in test_indexnotes.py).

- [ ] **Step 7: Write the failing note-route trigger tests**

Spec §5.3 + INTERFACES triggers ("note create/update/delete API"): the note routes must emit `note_created`/`note_updated`/`note_deleted` and refresh the wiki's index listing. Append to `server/tests/test_api.py`:

```python
# ---------------------------------------------- note CRUD events + index refresh
def test_note_crud_emits_events_and_refreshes_index(client):
    note = client.post(
        "/api/notes", headers=AUTH, json={"path": "alpha.md", "content": "# Alpha\nBody."}
    ).json()
    feed = client.get("/api/events?kinds=note_created", headers=AUTH).json()["events"]
    assert any(e["subject"] == "alpha.md" for e in feed)

    # The index listing was regenerated and now lists the new note.
    notes = client.get("/api/notes", headers=AUTH).json()
    idx = next(n for n in notes if n["path"] == "index.md")
    assert idx["kind"] == "index"
    content = client.get(f"/api/notes/{idx['id']}", headers=AUTH).json()["content"]
    assert "[[alpha|Alpha]]" in content

    client.put(
        f"/api/notes/{note['id']}", headers=AUTH, json={"content": "# Alpha\nNew body."}
    )
    feed = client.get("/api/events?kinds=note_updated", headers=AUTH).json()["events"]
    assert any(e["subject"] == "alpha.md" for e in feed)

    assert client.delete(f"/api/notes/{note['id']}", headers=AUTH).status_code == 204
    feed = client.get("/api/events?kinds=note_deleted", headers=AUTH).json()["events"]
    assert any(e["subject"] == "alpha.md" for e in feed)
    content = client.get(f"/api/notes/{idx['id']}", headers=AUTH).json()["content"]
    assert "[[alpha|" not in content
```

Run it — verify it fails:

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_api.py::test_note_crud_emits_events_and_refreshes_index -v
```

Expected: FAILED with `AssertionError` on the first feed assertion — the routes emit no `note_created` events yet (and no `index.md` exists in the default wiki, so the `next(...)` lookup would also fail).

- [ ] **Step 8: Emit `note_*` events + regenerate the index from the note routes**

All routes-side edits are in `server/synapse/api/routes.py` (read it first — the quotes below are the real current code; `note_id_for` and `log` are already module-level there).

8a. Insert this helper right after `_neighbors` (before the `GET /notes` route):

Old:

```python
def _neighbors(repos, note_id: str):
    out = []
    for e in repos.edges.for_note(note_id):
        out.append(NoteNeighbor(source=e.src, target=e.dst, weight=float(e.weight), type=e.edge_type))
    return out
```

New:

```python
def _neighbors(repos, note_id: str):
    out = []
    for e in repos.edges.for_note(note_id):
        out.append(NoteNeighbor(source=e.src, target=e.dst, weight=float(e.weight), type=e.edge_type))
    return out


def _note_event(request: Request, ctx, wiki: str, kind: str, rel_path: str) -> None:
    """Emit a note_* event and refresh the wiki's index listing (spec §5.3).

    No-op on legacy single-wiki boots (no registry => plain app.state ctx
    without a sync_lock). Never raises.
    """
    reg = getattr(request.app.state, "registry", None)
    if reg is None or getattr(ctx, "sync_lock", None) is None:
        return
    try:
        verb = kind.split("_", 1)[1]
        reg.events.emit(wiki, kind, f"note {verb}: {rel_path}", subject=rel_path)
        from ..wikis.indexnotes import regenerate_index

        with ctx.sync_lock:
            regenerate_index(reg, ctx)
    except Exception:  # noqa: BLE001
        log.exception("note event/index refresh failed for wiki %r", wiki)
```

8b. In `update_note` — old:

```python
    indexer.index_file(abs_path)
    indexer.rebuild_edges()
    invalidate_graph()
    updated = repos.notes.get(note_id)
```

new:

```python
    indexer.index_file(abs_path)
    indexer.rebuild_edges()
    invalidate_graph()
    _note_event(request, st, wiki, "note_updated", n.rel_path)
    updated = repos.notes.get(note_id)
```

8c. In `create_note` — old:

```python
    indexer.index_file(abs_path)
    indexer.rebuild_edges()
    invalidate_graph()
    n = repos.notes.get(note_id_for(rel))
```

new:

```python
    indexer.index_file(abs_path)
    indexer.rebuild_edges()
    invalidate_graph()
    _note_event(request, st, wiki, "note_created", rel)
    n = repos.notes.get(note_id_for(rel))
```

8d. In `delete_note` — old (function tail):

```python
    indexer.delete_file(abs_path)
    indexer.rebuild_edges()
    invalidate_graph()
```

new:

```python
    indexer.delete_file(abs_path)
    indexer.rebuild_edges()
    invalidate_graph()
    _note_event(request, st, wiki, "note_deleted", n.rel_path)
```

8e. **Fallout in `server/tests/test_wikis.py` (must land in the same step):** creating a note via the API now (1) puts an `index.md` note in every listing and (2) enqueues a debounced `enrich_index` task *before* any test-enqueued task, so claims that polled without a `types` filter would grab the wrong task. Six surgical line edits:

(i) In `test_wiki_crud_and_isolation` — old:

```python
    assert {n["title"] for n in default_notes} == {"Default brain"}
    assert {n["title"] for n in work_notes} == {"Work brain"}
```

new:

```python
    assert {n["title"] for n in default_notes if n["kind"] != "index"} == {"Default brain"}
    assert {n["title"] for n in work_notes if n["kind"] != "index"} == {"Work brain"}
```

(ii) In `test_activity_agents_derived_from_claims` — old:

```python
    claimed = client.get("/api/librarian/tasks?agent=ext", headers=AUTH).json()["task"]
```

new:

```python
    claimed = client.get("/api/librarian/tasks?types=tag&agent=ext", headers=AUTH).json()["task"]
```

(iii) In `test_librarian_claim_and_complete` — old:

```python
    claimed = client.get("/api/librarian/tasks?agent=test-agent", headers=AUTH).json()["task"]
```

new:

```python
    claimed = client.get("/api/librarian/tasks?types=summarize&agent=test-agent", headers=AUTH).json()["task"]
```

(iv) Same test, a few lines below — old:

```python
    # Queue is empty for the next poller while the task is claimed.
    assert client.get("/api/librarian/tasks", headers=AUTH).json()["task"] is None
```

new:

```python
    # No more summarize work for the next poller while the task is claimed.
    assert client.get("/api/librarian/tasks?types=summarize", headers=AUTH).json()["task"] is None
```

(v) In `test_complete_invalid_result_keeps_task_claimed` — old:

```python
    claimed = client.get("/api/librarian/tasks?agent=a1", headers=AUTH).json()["task"]
```

new:

```python
    claimed = client.get("/api/librarian/tasks?types=tag&agent=a1", headers=AUTH).json()["task"]
```

(vi) In `test_complete_emits_task_events` — old:

```python
    t = client.get("/api/librarian/tasks?agent=evt", headers=AUTH).json()["task"]
```

new:

```python
    t = client.get("/api/librarian/tasks?types=tag&agent=evt", headers=AUTH).json()["task"]
```

(Do not touch the `?agent=evt2` claim in `test_claim_emits_task_claimed_event` — that test creates no notes via the API, so nothing else is queued.)

- [ ] **Step 9: Run the route-trigger test and the patched tests — verify they pass**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_api.py::test_note_crud_emits_events_and_refreshes_index tests/test_wikis.py::test_wiki_crud_and_isolation tests/test_wikis.py::test_activity_agents_derived_from_claims tests/test_wikis.py::test_librarian_claim_and_complete tests/test_wikis.py::test_complete_invalid_result_keeps_task_claimed tests/test_wikis.py::test_complete_emits_task_events -v
```

Expected: 6 passed.

- [ ] **Step 10: Run the full suite**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
```

- [ ] **Step 11: Commit**

```bash
cd /Users/huntmm04/projects/synapse && git add server/synapse/wikis/indexnotes.py server/synapse/wikis/registry.py server/synapse/wikis/sync.py server/synapse/api/routes.py server/tests/test_master.py server/tests/test_api.py server/tests/test_wikis.py && git commit -m "feat(synapse): master index catalog with debounced regeneration + note-route index triggers"
```

---

### Task 21: `bridge` / `digest` / `curate` apply handlers

**Files:**
- Modify: `server/synapse/wikis/results.py` (add `_apply_bridge`/`_apply_digest`/`_apply_curate` + their `_HANDLERS` entries; delete the `_not_yet_available` factory; add `_task_date` helper; verify imports)
- Modify: `server/tests/test_results_apply.py` (placeholder test → schema-rejection tests)
- Test: `server/tests/test_master.py` (append)

- [ ] **Step 1: Write the failing tests**

Append to `server/tests/test_master.py`:

```python
def _claim(registry, wiki, ttype, payload):
    from synapse.wikis.librarian import LibrarianQueue

    queue = LibrarianQueue(registry.meta.conn)
    queue.enqueue(wiki, ttype, payload)
    return queue.claim_next(wiki_id=wiki, agent="test-agent", types=[ttype])


def test_apply_bridge_result(registry):
    from synapse.wikis.results import ResultError, apply_result

    a = registry.default
    b = registry.create("team", "Team")
    (a.vault_root / "left.md").write_text("# Left\nshared topic", encoding="utf-8")
    (b.vault_root / "right.md").write_text("# Right\nshared topic", encoding="utf-8")
    a.indexer.index_file(a.vault_root / "left.md")
    b.indexer.index_file(b.vault_root / "right.md")
    mctx = registry.get("master")
    left, right = note_id_for("left.md"), note_id_for("right.md")
    task = _claim(registry, "master", "bridge",
                  {"note_id": "master:bridge", "date": "2026-06-12"})

    # Unknown note in the from-wiki -> rejected, nothing created.
    with pytest.raises(ResultError):
        apply_result(registry, mctx, task, {"bridges": [
            {"from_wiki": "default", "from_note": "missing",
             "to_wiki": "team", "to_note": right},
        ]})

    applied = apply_result(registry, mctx, task, {"bridges": [
        {"from_wiki": "default", "from_note": left, "to_wiki": "team",
         "to_note": right, "weight": 0.8, "reason": "same topic"},
    ]})
    assert applied["bridges_created"] == 1
    quads = {
        (x.from_wiki, x.to_wiki, x.from_note, x.to_note)
        for x in registry.meta.list_bridges("team")
    }
    assert ("default", "team", left, right) in quads
    events = registry.events.list(wiki="master", kinds=["bridge_created"])
    assert any("same topic" in e["line"] for e in events)


def test_apply_digest_result(registry):
    from synapse.wikis.results import ResultError, apply_result

    mctx = registry.get("master")
    task = _claim(registry, "master", "digest",
                  {"note_id": "x", "date": "2026-06-12"})
    with pytest.raises(ResultError):
        apply_result(registry, mctx, task, {"title": "", "body": "b"})
    applied = apply_result(
        registry, mctx, task, {"title": "Week 24", "body": "Quiet week."}
    )
    assert applied["path"] == "digests/2026-06-12.md"
    text = (mctx.vault_root / "digests" / "2026-06-12.md").read_text(encoding="utf-8")
    assert "title: Week 24" in text
    assert "Quiet week." in text
    assert mctx.repos.notes.get_by_path("digests/2026-06-12.md") is not None
    assert len(registry.events.list(wiki="master", kinds=["digest_written"])) == 1


def test_apply_curate_result(registry):
    from synapse.wikis.results import ResultError, apply_result

    mctx = registry.get("master")
    task = _claim(registry, "master", "curate",
                  {"note_id": "y", "date": "2026-06-12"})
    with pytest.raises(ResultError):
        apply_result(registry, mctx, task, {"findings": [
            {"kind": "weird", "notes": ["a"], "explanation": "e"},
        ]})
    applied = apply_result(registry, mctx, task, {"findings": [
        {"kind": "duplicate", "notes": ["default:left.md", "team:right.md"],
         "explanation": "Same note twice."},
    ]})
    assert applied["path"] == "reports/curation-2026-06-12.md"
    text = (mctx.vault_root / "reports" / "curation-2026-06-12.md").read_text(
        encoding="utf-8"
    )
    assert "## duplicate" in text
    assert "Same note twice." in text
    assert len(registry.events.list(wiki="master", kinds=["curation_written"])) == 1
```

- [ ] **Step 2: Replace the Phase 2 placeholder test for bridge/digest/curate**

Task 18 already trimmed `enrich_index` out of `test_phase4_handlers_not_yet_available`; this task implements the last three placeholders, so the parametrized test is deleted outright and replaced by schema-rejection tests pinned to the new handlers' real error messages. In `server/tests/test_results_apply.py`, replace this block (the Task 18 Step 2 state):

Old:

```python
# ------------------------------------------------- not-yet-available handlers
@pytest.mark.parametrize("task_type", ["bridge", "digest", "curate"])
def test_phase4_handlers_not_yet_available(env, task_type):
    task = _task(task_type, {})
    with pytest.raises(ResultError, match="not yet available"):
        apply_result(env.registry, env.ctx, task, {"anything": True})
```

New:

```python
# ------------------------------------------- master-handler schema rejections
def test_apply_bridge_rejects_bad_schema(env):
    task = _task("bridge", {"date": "2026-06-12"})
    with pytest.raises(ResultError, match="bridges"):
        apply_result(env.registry, env.ctx, task, {"anything": True})
    with pytest.raises(ResultError, match="from_wiki"):
        apply_result(env.registry, env.ctx, task, {"bridges": [{}]})


def test_apply_digest_rejects_bad_schema(env):
    task = _task("digest", {"date": "2026-06-12"})
    with pytest.raises(ResultError, match="title"):
        apply_result(env.registry, env.ctx, task, {"body": "b"})
    with pytest.raises(ResultError, match="body"):
        apply_result(env.registry, env.ctx, task, {"title": "T", "body": "   "})


def test_apply_curate_rejects_bad_schema(env):
    task = _task("curate", {"date": "2026-06-12"})
    with pytest.raises(ResultError, match="findings"):
        apply_result(env.registry, env.ctx, task, {"anything": True})
    with pytest.raises(ResultError, match="kind"):
        apply_result(env.registry, env.ctx, task, {"findings": [
            {"kind": "weird", "notes": ["a"], "explanation": "e"},
        ]})
```

(`test_apply_enrich_index_rejects_bad_schema`, added in Task 18 right after this block, stays as is.)

- [ ] **Step 3: Run the tests — verify they fail**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_master.py tests/test_results_apply.py -v
```

Expected: six failures —
- the three new `test_master.py` tests: each second `apply_result` call (the valid one)
raises the Phase 2 placeholder's `ResultError("handler not yet available")`, which
escapes because only the first call sits inside `pytest.raises`;
- the three new schema tests in `test_results_apply.py`: `Failed` — the placeholder's
`"handler not yet available"` message does not match the expected patterns
(`"bridges"` / `"title"` / `"findings"`).

Everything else still passes.

- [ ] **Step 4: Verify/extend the imports at the top of `results.py`**

`results.py` already imports most of these for the extract handler (Phase 2).
Make sure all of the following are present at the top of the module; add any
that are missing:

```python
import re
import time

import yaml

from ..graph.graph import invalidate as invalidate_graph
from ..ingest.apply import _safe_abs
```

Then add this module-level helper (above the handlers):

```python
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _task_date(task: dict) -> str:
    """Server-stamped date from the task payload (scheduler supplies it)."""
    date = str((task.get("payload") or {}).get("date") or "").strip()
    if not date:
        date = time.strftime("%Y-%m-%d", time.gmtime())
    if not _DATE_RE.match(date):
        raise ResultError(f"invalid date {date!r} in task payload")
    return date
```

- [ ] **Step 5: Add the `bridge` handler**

Phase 2 left no named stub to replace — the `"bridge"` key in `_HANDLERS` holds a
`_not_yet_available` closure (swapped out in Step 8). Append the new function
immediately after `_apply_enrich_index` (added in Task 18):

```python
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
```

- [ ] **Step 6: Add the `digest` handler**

Append immediately after `_apply_bridge`:

```python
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
```

- [ ] **Step 7: Add the `curate` handler**

Append immediately after `_apply_digest`:

```python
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
```

- [ ] **Step 8: Register the three handlers and delete the dead factory**

8a. Swap the `_HANDLERS` entries. Old (the Task 18 Step 5b state):

```python
_HANDLERS = {
    "summarize": _apply_summarize,
    "tag": _apply_tag,
    "link": _apply_link,
    "extract": _apply_extract,
    "enrich_index": _apply_enrich_index,
    # Remaining master-librarian handlers arrive in Task 21:
    "bridge": _not_yet_available("bridge"),
    "digest": _not_yet_available("digest"),
    "curate": _not_yet_available("curate"),
}
```

New:

```python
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
```

8b. Delete the now-unused factory (nothing references it anymore):

```python
def _not_yet_available(task_type: str):
    """Placeholder until the master-librarian phase lands these handlers."""

    def handler(registry, ctx, task, result):  # noqa: ARG001
        raise ResultError("handler not yet available")

    return handler
```

- [ ] **Step 9: Run the tests — verify they pass**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_master.py tests/test_results_apply.py -v
```

Expected: 37 passed (12 in test_master.py, 25 in test_results_apply.py).

- [ ] **Step 10: Run the full suite**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
```

- [ ] **Step 11: Commit**

```bash
cd /Users/huntmm04/projects/synapse && git add server/synapse/wikis/results.py server/tests/test_master.py server/tests/test_results_apply.py && git commit -m "feat(synapse): bridge/digest/curate apply handlers"
```

---

### Task 22: `schedule_master_jobs` + events pruning — per-tick work in the sync loop

**Files:**
- Modify: `server/synapse/wikis/sync.py` (new constants + helpers + `schedule_master_jobs` + `prune_events`; `_loop` calls both each tick)
- Test: `server/tests/test_master.py` (append)

- [ ] **Step 1: Write the failing tests**

Append to `server/tests/test_master.py`:

```python
def test_schedule_master_digest_with_frozen_kv(registry):
    from synapse.wikis import sync as sync_mod
    from synapse.wikis.librarian import LibrarianQueue

    registry.meta.set_kv("master:last_digest", "0")               # long overdue
    registry.meta.set_kv("master:last_curate", str(time.time()))  # curate not due
    registry.meta.set_kv("master:notes_cursor", str(time.time()))  # no new notes
    sync_mod.schedule_master_jobs(registry)
    queue = LibrarianQueue(registry.meta.conn)
    tasks = queue.list("master")
    digests = [t for t in tasks if t["task_type"] == "digest"]
    assert len(digests) == 1
    payload = digests[0]["payload"]
    assert payload["date"] == time.strftime("%Y-%m-%d", time.gmtime())
    assert "events" in payload and "new_notes" in payload
    assert [t for t in tasks if t["task_type"] in ("bridge", "curate")] == []
    assert float(registry.meta.get_kv("master:last_digest")) > 0
    # Second tick: cursor is fresh and the open task dedupes -> still one.
    sync_mod.schedule_master_jobs(registry)
    assert len([t for t in queue.list("master") if t["task_type"] == "digest"]) == 1


def test_schedule_bridge_and_curate_when_new_notes(registry, cfg):
    from synapse.wikis import sync as sync_mod
    from synapse.wikis.librarian import LibrarianQueue

    cfg.librarian.master.bridge_curate_min_new_notes = 1
    a = registry.default
    b = registry.create("team", "Team")
    (a.vault_root / "topic.md").write_text(
        "# Topic\nspreading activation memory", encoding="utf-8"
    )
    (b.vault_root / "topic2.md").write_text(
        "# Topic Two\nspreading activation memory", encoding="utf-8"
    )
    a.indexer.index_file(a.vault_root / "topic.md")
    b.indexer.index_file(b.vault_root / "topic2.md")

    registry.meta.set_kv("master:last_digest", str(time.time()))  # digest not due
    registry.meta.set_kv("master:last_curate", str(time.time()))  # interval not due
    registry.meta.set_kv("master:notes_cursor", "0")              # everything new
    sync_mod.schedule_master_jobs(registry)

    queue = LibrarianQueue(registry.meta.conn)
    tasks = {t["task_type"]: t for t in queue.list("master")}
    assert "bridge" in tasks and "curate" in tasks
    bp = tasks["bridge"]["payload"]
    assert bp["date"] == time.strftime("%Y-%m-%d", time.gmtime())
    assert any(n["path"] == "topic.md" for n in bp["new_notes"])
    # The shared-token notes form a cross-wiki embedding candidate pair.
    assert any(
        {c["from_wiki"], c["to_wiki"]} == {"default", "team"}
        for c in bp["candidates"]
    )
    assert "candidates" in tasks["curate"]["payload"]
    # Cursors advanced.
    assert float(registry.meta.get_kv("master:notes_cursor")) > 0
    assert float(registry.meta.get_kv("master:last_curate")) > 0


def test_schedule_noop_when_nothing_due(registry):
    from synapse.wikis import sync as sync_mod
    from synapse.wikis.librarian import LibrarianQueue

    now = str(time.time())
    registry.meta.set_kv("master:last_digest", now)
    registry.meta.set_kv("master:last_curate", now)
    registry.meta.set_kv("master:notes_cursor", now)
    sync_mod.schedule_master_jobs(registry)
    assert LibrarianQueue(registry.meta.conn).list("master") == []


def test_sync_tick_prunes_events_to_max_rows(registry, cfg):
    from synapse.wikis import sync as sync_mod

    cfg.events.max_rows = 5
    for i in range(12):
        registry.events.emit("default", "note_updated", f"event {i}", subject=f"n{i}")
    sync_mod.prune_events(registry)
    remaining = registry.events.list(limit=100)
    assert len(remaining) == 5            # trimmed to cfg.events.max_rows
    lines = [e["line"] for e in remaining]
    assert "event 11" in lines            # newest rows kept
    assert "event 0" not in lines         # oldest rows pruned first
```

- [ ] **Step 2: Run the tests — verify they fail**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_master.py -v
```

Expected: the four new tests fail — the three scheduler tests with
`AttributeError: module 'synapse.wikis.sync' has no attribute 'schedule_master_jobs'`,
`test_sync_tick_prunes_events_to_max_rows` with
`AttributeError: module 'synapse.wikis.sync' has no attribute 'prune_events'`.

- [ ] **Step 3: Implement the scheduler and the pruner in `server/synapse/wikis/sync.py`**

Append to the end of the module (after `start_sync_thread`):

```python
# ------------------------------------------ sync-loop tick: master jobs + prune
BRIDGE_CANDIDATE_THRESHOLD = 0.72
CURATE_CANDIDATE_THRESHOLD = 0.90
_CANDIDATE_TOP_K = 20


def prune_events(registry) -> None:
    """Trim the event feed to ``cfg.events.max_rows``, oldest first (spec §5.5).

    Called once per sync-loop tick. Never raises.
    """
    try:
        registry.events.prune(registry.cfg.events.max_rows)
    except Exception:  # noqa: BLE001
        log.exception("events prune failed")


def _iter_cluster_contexts(registry):
    for wid, ctx in list(registry.contexts.items()):
        if wid != "master":
            yield wid, ctx


def _count_new_notes(registry, cursor: float) -> int:
    total = 0
    for _wid, ctx in _iter_cluster_contexts(registry):
        row = ctx.conn.execute(
            "SELECT COUNT(*) AS c FROM notes WHERE indexed_at > ?", (cursor,)
        ).fetchone()
        total += int(row["c"] or 0)
    return total


def _new_note_titles(registry, cursor: float, limit: int = 50) -> list[str]:
    titles: list[str] = []
    for _wid, ctx in _iter_cluster_contexts(registry):
        rows = ctx.conn.execute(
            "SELECT title, rel_path FROM notes WHERE indexed_at > ? "
            "ORDER BY indexed_at LIMIT ?",
            (cursor, limit),
        ).fetchall()
        titles += [r["title"] or r["rel_path"] for r in rows]
    return titles[:limit]


def _new_note_summaries(registry, cursor: float, limit: int = 100) -> list[dict]:
    out: list[dict] = []
    for wid, ctx in _iter_cluster_contexts(registry):
        rows = ctx.conn.execute(
            "SELECT id, rel_path, title FROM notes WHERE indexed_at > ? "
            "ORDER BY indexed_at LIMIT ?",
            (cursor, limit),
        ).fetchall()
        out += [
            {
                "wiki_id": wid,
                "note_id": r["id"],
                "path": r["rel_path"],
                "title": r["title"] or r["rel_path"],
            }
            for r in rows
        ]
    return out[:limit]


def _cross_wiki_candidates(
    registry, *, threshold: float, top_k: int = _CANDIDATE_TOP_K
) -> list[dict]:
    """Top cosine note pairs between different wikis (stored embeddings)."""
    import numpy as np

    per_wiki = []
    for wid, ctx in _iter_cluster_contexts(registry):
        notes = [n for n in ctx.repos.notes.list() if n.kind == "note"]
        if not notes:
            continue
        vecs = ctx.indexer._load_embeddings([n.id for n in notes])
        kept = [n for n in notes if n.id in vecs]
        if not kept:
            continue
        mat = np.stack([vecs[n.id] for n in kept]).astype(np.float32)
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        per_wiki.append((wid, kept, mat / norms))
    pairs: list[dict] = []
    for i in range(len(per_wiki)):
        for j in range(i + 1, len(per_wiki)):
            wa, notes_a, mat_a = per_wiki[i]
            wb, notes_b, mat_b = per_wiki[j]
            sims = mat_a @ mat_b.T
            for ai, bi in zip(*np.nonzero(sims >= threshold)):
                pairs.append(
                    {
                        "from_wiki": wa,
                        "from_note": notes_a[ai].id,
                        "from_path": notes_a[ai].rel_path,
                        "from_title": notes_a[ai].title,
                        "to_wiki": wb,
                        "to_note": notes_b[bi].id,
                        "to_path": notes_b[bi].rel_path,
                        "to_title": notes_b[bi].title,
                        "similarity": round(float(sims[ai, bi]), 4),
                    }
                )
    pairs.sort(key=lambda p: p["similarity"], reverse=True)
    return pairs[:top_k]


def schedule_master_jobs(registry) -> None:
    """Enqueue master-librarian work (digest / bridge / curate) when due.

    Cadence state lives in meta-db kv cursors: ``master:last_digest``,
    ``master:last_curate`` (unix timestamps) and ``master:notes_cursor``
    (indexed_at watermark). Called on every sync-loop tick. Never raises.
    """
    try:
        from .librarian import LibrarianQueue

        if registry.contexts.get("master") is None:
            return
        cfg_m = registry.cfg.librarian.master
        queue = LibrarianQueue(
            registry.meta.conn, registry.cfg.librarian.claim_timeout_seconds
        )
        now = time.time()
        date = time.strftime("%Y-%m-%d", time.gmtime(now))

        # ---- digest: weekly (spec §5.2) -------------------------------
        last_digest = float(registry.meta.get_kv("master:last_digest") or 0.0)
        if now - last_digest > cfg_m.digest_interval_days * 86400:
            from ..storage.repos import note_id_for

            cursor = float(registry.meta.get_kv("master:notes_cursor") or 0.0)
            event_lines = [
                e["line"]
                for e in registry.events.list(limit=200)
                if float(e.get("ts") or 0.0) >= last_digest
            ][:100]
            key = note_id_for(f"digests/{date}.md")
            task = queue.enqueue_if_absent(
                "master",
                "digest",
                key,
                {
                    "note_id": key,
                    "date": date,
                    "events": event_lines,
                    "new_notes": _new_note_titles(registry, cursor),
                },
            )
            if task is not None:
                registry.meta.set_kv("master:last_digest", str(now))

        # ---- bridge + curate: >= N new notes OR daily (spec §5.2) -----
        cursor = float(registry.meta.get_kv("master:notes_cursor") or 0.0)
        new_count = _count_new_notes(registry, cursor)
        last_curate = float(registry.meta.get_kv("master:last_curate") or 0.0)
        due = (
            new_count >= cfg_m.bridge_curate_min_new_notes
            or now - last_curate > cfg_m.bridge_curate_max_interval_hours * 3600
        )
        if due:
            new_notes = _new_note_summaries(registry, cursor)
            bridge_task = queue.enqueue_if_absent(
                "master",
                "bridge",
                "master:bridge",
                {
                    "note_id": "master:bridge",
                    "date": date,
                    "new_notes": new_notes,
                    "candidates": _cross_wiki_candidates(
                        registry, threshold=BRIDGE_CANDIDATE_THRESHOLD
                    ),
                },
            )
            curate_task = queue.enqueue_if_absent(
                "master",
                "curate",
                "master:curate",
                {
                    "note_id": "master:curate",
                    "date": date,
                    "candidates": _cross_wiki_candidates(
                        registry, threshold=CURATE_CANDIDATE_THRESHOLD
                    ),
                },
            )
            if bridge_task is not None or curate_task is not None:
                registry.meta.set_kv("master:last_curate", str(now))
                registry.meta.set_kv("master:notes_cursor", str(now))
    except Exception:  # noqa: BLE001
        log.exception("master job scheduling failed")
```

Notes for the implementer:

- `_load_embeddings` is the existing private helper on `Indexer`
  (`graph/indexer.py:114`) that reads packed float32 vectors from the per-wiki
  `note_vec` table in 500-id chunks — exactly the access path the link-edge
  rebuild already uses; no new storage code.
- The curate payload reuses the same candidate machinery at a stricter
  threshold (0.90): near-identical embeddings across wikis are the duplicate
  suspects the agent reviews.
- `enqueue_if_absent` keys: the digest dedupes per date via
  `note_id_for("digests/{date}.md")` (matching what `_apply_digest` writes);
  bridge/curate use the fixed sentinels `"master:bridge"` / `"master:curate"` —
  one open task of each type at a time.
- Cursors only advance when a task was actually enqueued, so a deduped tick
  retries nothing and loses nothing.

- [ ] **Step 4: Call the scheduler and the pruner on every sync-loop tick**

In `start_sync_thread`'s `_loop` — the old block below is the Task 20 result
(anchor on the `master_regen_due()` flush):

Old:

```python
                from . import indexnotes

                if indexnotes.master_regen_due():
                    indexnotes.regenerate_master_index(registry)
            time.sleep(1.0)
```

New:

```python
                from . import indexnotes

                if indexnotes.master_regen_due():
                    indexnotes.regenerate_master_index(registry)
                schedule_master_jobs(registry)
                prune_events(registry)
            time.sleep(1.0)
```

(`schedule_master_jobs` and `prune_events` both swallow their own exceptions, so
the loop stays alive.)

- [ ] **Step 5: Run the tests — verify they pass**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_master.py -v
```

Expected: 16 passed.

- [ ] **Step 6: Run the full suite**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
```

- [ ] **Step 7: Commit**

```bash
cd /Users/huntmm04/projects/synapse && git add server/synapse/wikis/sync.py server/tests/test_master.py && git commit -m "feat(synapse): master job scheduler + event pruning in sync loop"
```

---

## Phase 4 exit criteria

- `tests/test_indexnotes.py` (11 tests), `tests/test_master.py` (16 tests), and `tests/test_results_apply.py` (25 tests — the Phase 2 "not yet available" placeholders are gone, replaced by schema-rejection tests) pass; full suite green.
- Every wiki regenerates a byte-stable `index.md` on reconcile/sync, after summarize/tag/link/extract applies (stale "extraction pending" flags clear), and on note create/update/delete API calls — which also emit `note_created` / `note_updated` / `note_deleted` events; enrichment merges never clobber listings (and vice versa).
- `master` is reserved, auto-created, undeletable, double-bridged to every cluster index, and its catalog index rolls up clusters over 200 entries with an explicit "full list" pointer.
- `enrich_index` / `bridge` / `digest` / `curate` results apply server-side with validation (`ResultError` → 422 upstream, task stays claimed) and emit `index_updated` / `bridge_created` / `digest_written` / `curation_written` events; `_not_yet_available` is deleted.
- The sync loop flushes the debounced master index, enqueues master jobs from `master:last_digest` / `master:last_curate` / `master:notes_cursor` kv cursors, and prunes the event feed to `cfg.events.max_rows` (oldest first) once per tick.





# Synapse — Phase 5: Recall provenance, inhibition, escalation, replay (Tasks 23–26)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every recall result is attributed to its originals (`sources[]` resolved from reference notes, a `Sources:` line in markdown), the activation engine gains lateral inhibition (top firers suppress the rest, per `cfg.recall.inhibition`), recall escalates from cluster-local to a merged cross-wiki constellation graph when results are weak or the caller asks (`scope=auto|local|all`, response carries `scope`), and the auto-wiring daemon replays recent successful recalls to consolidate their pathways at a reduced Hebbian rate.

**Spec:** `docs/superpowers/specs/2026-06-12-cluster-sources-http-librarian-design.md` (§5.6 recall, §6 API surface, §9 testing).
**Binding contract:** `/tmp/synapse-plan/INTERFACES.md` (the `activation` section) — never rename or reshape anything defined there.

**Environment facts (verified):**

- Executor cwd: `/Users/huntmm04/projects/synapse`. The git repo root is `/Users/huntmm04` (the home dir) — `git add server/...` from the project dir works.
- Run tests: `cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest` (offline; `FakeEmbeddings`/`FakeAnthropic` from `server/tests/conftest.py`).
- **This phase starts after Tasks 1–22.** `cfg.recall.inhibition.{enabled,top_fraction,min_winners,strength}`, `cfg.recall.escalation.{min_confidence,min_results}` and `cfg.auto_wiring.{replay_enabled,replay_lr_factor}` exist since Phase 1 Task 2. The `master` wiki, per-wiki `index.md` notes (regenerated on the note-create API) and master↔wiki structural bridges exist since Phase 4 — so a wiki created through the API contains an `index.md` note in addition to user notes, and `registry.meta.list_bridges()` is non-empty as soon as a second wiki exists.
- **Verbatim-quote safety:** Phases 1–4 never touch `server/synapse/activation/recall.py`, `activation/engine_v2.py`, `activation/auto_wiring.py`, `api/schemas.py`, `mcp_server/server.py`, `tests/test_activation.py`, `tests/test_learning.py`, or `tests/test_mcp.py` — every "old" block below is verbatim from those files. In `api/routes.py`, Phase 1 Task 4 inserted the events route (between `get_stats` and the notes banner), Phase 2 Task 11 added upload-fallback helpers (after `_enqueue_librarian_followups`), and Phase 4 Task 20 Step 8 added the `_note_event` helper (right after `_neighbors`) and patched the note create/update/delete routes — all in the notes section only. None of these touch the `# --- recall` block quoted below, which remains untouched by Phases 1–4, so those quotes match the post-Phase-4 file (line numbers will have shifted; match on text).
- `engine_v2._compute_adaptive_thresholds` hard-codes the base firing threshold `0.15` (`cfg.activation.threshold` is *not* used by the v2 engine). The inhibition tests below are calibrated against that.
- `GraphEngine` head/gate init uses `np.random.randn` — engine-level tests reseed numpy (`np.random.seed(...)`) immediately before each construction so two engines are bit-identical.
- `GraphEngine` requires `num_heads >= 3`: `_load_or_init_gate` writes `gate[3, 2] = 0.8` (verified — `num_heads=2` raises `IndexError`). Every engine-level test below constructs with `num_heads=4`.
- Python's `sqlite3` binds a `np.float32` parameter as a 4-byte BLOB, silently corrupting `edges.weight` (verified). The engine's `hebbian_updates` deltas are `np.float32` — any code persisting them must cast with `float(...)`, exactly like the existing `RecallEngine._persist_hebbian` does.
- `FakeEmbeddings` is a 16-dim hashing bag-of-words: token hash **collisions are common**, so "this query has zero similarity to that wiki" is unsafe to assume. The escalation tests therefore pin `cfg.recall.escalation` thresholds per scenario instead of relying on similarity gaps; the replay test's two note bodies were verified collision-free (`sim == 0.0`).
- `Note.content` stores the parsed **body** (frontmatter stripped — `indexer.index_file` saves `parsed.body`), so `resolve_sources` reads reference-note frontmatter from the file under `vault_root`, not from `note.content`. That is why the binding signature is `resolve_sources(repos, vault_root, note)`.
- `RecallEngine` has no `vault_root` today (per-wiki vaults live on `WikiContext`). Rather than touching `wikis/registry.py` (owned by Phase 4), `RecallEngine.run()` gains an optional `vault_root` parameter; the recall routes and the MCP tool pass `ctx.vault_root` explicitly, and the default falls back to `cfg.vault.path` (correct for the default wiki and for all unit tests).

---

### Task 23: Recall provenance — `resolve_sources`, `NodeHit.sources`, `RecallResult.scope`, API/MCP passthrough

**Files:**
- Modify: `server/synapse/activation/recall.py:10-25` (imports), `:28-47` (NodeHit/RecallResult), `:50-51` (insert helpers after `_snippet`), `:216-302` (run signature + hits loop)
- Modify: `server/synapse/api/schemas.py:87-104` (RecallNodeModel/RecallResponse)
- Modify: `server/synapse/api/routes.py` (`_recall_response`, `_run_recall_or_500` in the `# --- recall` block)
- Modify: `server/synapse/mcp_server/server.py:47-60` (RecallNode/RecallOutput), `:83-99` (recall tool)
- Test: `server/tests/test_activation.py` (append), `server/tests/test_api.py` (append), `server/tests/test_mcp.py` (append)

- [ ] **Step 1: Write the failing unit tests**

In `server/tests/test_activation.py`, replace the import block at the top. Old:

```python
import networkx as nx

from synapse.activation.engine import run_activation
from synapse.activation.recall import RecallEngine
```

New:

```python
import networkx as nx

from synapse.activation.engine import run_activation
from synapse.activation.recall import RecallEngine, resolve_sources
from synapse.storage.repos import note_id_for
```

Append at the end of the file:

```python
# ------------------------------------------------------------------ sources
# Reference notes in the exact formats the upload pipeline (_write_reference_node)
# and the source-mode reconciler (_write_source_reference_note) produce.
REF_ABC = """---
title: 'Source: report.pdf'
tags:
- reference
kind: reference
original: report.pdf
stored: abc123__report.pdf
---

# Source: report.pdf

Original uploaded file. [Download original](/files/abc123__report.pdf)

Notes derived from this source link back here.
"""

REF_DEF = """---
title: 'Source: data.csv'
tags:
- reference
kind: reference
original: data.csv
stored: def456__data.csv
source_path: src/data.csv
source: /tmp/shared-src
---

# Source: data.csv

Original file from `src/data.csv`. [Download original](/files/def456__data.csv)
"""


def test_resolve_sources_direct_and_one_hop(vault, indexer, repos):
    _write(vault, "refs/abc123.md", REF_ABC)
    _write(vault, "refs/def456.md", REF_DEF)
    _write(
        vault,
        "concepts/idea.md",
        "---\ntitle: Idea\nsource: refs/abc123\nkind: note\n---\n"
        "An idea. See [[refs/def456]].\n\nSource: [[refs/abc123]]\n",
    )
    indexer.scan_vault()

    note = repos.notes.get_by_path("concepts/idea.md")
    sources = resolve_sources(repos, vault, note)
    # direct source_ref first, the body hop second; [[refs/abc123]] deduped
    assert [s["ref_id"] for s in sources] == ["abc123", "def456"]
    for s in sources:
        assert set(s) == {
            "ref_id", "original_name", "source_path", "download_url", "reference_note",
        }
    direct, hop = sources
    assert direct["original_name"] == "report.pdf"
    assert direct["download_url"] == "/files/abc123__report.pdf"
    assert direct["source_path"] is None
    assert direct["reference_note"] == note_id_for("refs/abc123.md")
    assert hop["original_name"] == "data.csv"
    assert hop["source_path"] == "src/data.csv"
    assert hop["download_url"] == "/files/def456__data.csv"
    assert hop["reference_note"] == note_id_for("refs/def456.md")


def test_resolve_sources_empty_for_plain_notes(vault, indexer, repos):
    _write(vault, "plain.md", "---\ntitle: Plain\n---\nNo provenance here.")
    indexer.scan_vault()
    note = repos.notes.get_by_path("plain.md")
    assert resolve_sources(repos, vault, note) == []
    assert resolve_sources(repos, vault, None) == []


def test_recall_nodes_carry_sources_and_markdown_line(vault, indexer, repos, embeddings, cfg):
    _write(vault, "refs/abc123.md", REF_ABC)
    _write(
        vault,
        "concepts/idea.md",
        "---\ntitle: Idea\nsource: refs/abc123\nkind: note\n---\n"
        "A note about neurons and ideas.\n\nSource: [[refs/abc123]]\n",
    )
    indexer.scan_vault()

    engine = RecallEngine(repos, embeddings, cfg)
    res = engine.run("neurons ideas", max_nodes=10)
    assert res.scope == "local"
    hit = next(h for h in res.nodes if h.path == "concepts/idea.md")
    assert hit.sources
    assert hit.sources[0]["ref_id"] == "abc123"
    assert hit.sources[0]["download_url"] == "/files/abc123__report.pdf"
    # markdown: the node section ends with a Sources: line of links
    assert "Sources: [report.pdf](/files/abc123__report.pdf)" in res.markdown
```

- [ ] **Step 2: Run them — verify the file fails collection**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_activation.py -v
```

Expected: collection error — `ImportError while importing test module ... cannot import name 'resolve_sources' from 'synapse.activation.recall'`.

- [ ] **Step 3: Implement in `server/synapse/activation/recall.py`**

(a) Imports (lines 10–25) — old:

```python
from __future__ import annotations

import hashlib
import struct
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import numpy as np

from ..graph.graph import build_graph
from ..storage.repos import Query
from .engine_v2 import GraphEngine
from .seeds import select_seeds
```

new:

```python
from __future__ import annotations

import hashlib
import struct
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np

from ..graph.graph import build_graph
from ..graph.parser import _WIKILINK_RE, parse_markdown
from ..storage.repos import Query, note_id_for
from .engine_v2 import GraphEngine
from .seeds import select_seeds
```

(b) Dataclasses (lines 28–47) — old:

```python
@dataclass
class NodeHit:
    id: str
    title: Optional[str]
    path: Optional[str]
    kind: str
    activation: float
    step: int
    snippet: str


@dataclass
class RecallResult:
    query_id: str
    nodes: List[NodeHit]
    markdown: str
    trace: List[dict] = field(default_factory=list)
    seeds: dict = field(default_factory=dict)
    hebbian_updates: int = 0
    steps_used: int = 0
```

new:

```python
@dataclass
class NodeHit:
    id: str
    title: Optional[str]
    path: Optional[str]
    kind: str
    activation: float
    step: int
    snippet: str
    sources: List[dict] = field(default_factory=list)


@dataclass
class RecallResult:
    query_id: str
    nodes: List[NodeHit]
    markdown: str
    trace: List[dict] = field(default_factory=list)
    seeds: dict = field(default_factory=dict)
    hebbian_updates: int = 0
    steps_used: int = 0
    scope: str = "local"  # "local" | "constellation"
```

(c) Provenance helpers — directly after `_snippet` (lines 50–51). Old:

```python
def _snippet(text: str, n: int = 220) -> str:
    return (text or "").strip().replace("\n", " ")[:n]
```

new:

```python
def _snippet(text: str, n: int = 220) -> str:
    return (text or "").strip().replace("\n", " ")[:n]


def resolve_sources(repos, vault_root, note) -> List[dict]:
    """Provenance for one recalled note (spec §5.6 hard contract).

    Collects the reference notes backing ``note``: the direct
    ``note.source_ref`` (frontmatter ``source: refs/{ref_id}``) plus one hop
    through ``[[refs/...]]`` wikilinks in the note body. Each hit reads
    ``refs/{ref_id}.md`` frontmatter for the stored original:

      stored      -> download_url = "/files/{stored}"
      original    -> original_name
      source_path -> source_path (absent on upload-pipeline refs -> None)

    Returns dicts with exactly the keys
    {ref_id, original_name, source_path, download_url, reference_note},
    where reference_note is the note id of ``refs/{ref_id}.md``.
    """
    if note is None:
        return []
    root = Path(vault_root).resolve()
    targets: List[str] = []
    src_ref = str(note.source_ref or "").strip()
    if src_ref.startswith("refs/"):
        targets.append(src_ref)
    for m in _WIKILINK_RE.finditer(note.content or ""):
        target = m.group(1).strip()
        if target.startswith("refs/"):
            targets.append(target)

    sources: List[dict] = []
    seen: set = set()
    for target in targets:
        rel = target if target.endswith(".md") else f"{target}.md"
        ref_id = Path(rel).stem
        if ref_id in seen:
            continue
        seen.add(ref_id)
        ref_path = (root / rel).resolve()
        try:
            ref_path.relative_to(root)  # reject traversal out of the vault
        except ValueError:
            continue
        if not ref_path.is_file():
            continue
        try:
            fm = parse_markdown(ref_path.read_text(encoding="utf-8")).frontmatter
        except Exception:  # noqa: BLE001
            continue
        stored = fm.get("stored")
        if not stored:
            continue
        ref_note = repos.notes.get(note_id_for(rel))
        source_path = fm.get("source_path")
        sources.append(
            {
                "ref_id": ref_id,
                "original_name": str(fm.get("original") or stored),
                "source_path": str(source_path) if source_path else None,
                "download_url": f"/files/{stored}",
                "reference_note": ref_note.id if ref_note is not None else note_id_for(rel),
            }
        )
    return sources


def _sources_line(sources: List[dict]) -> str:
    """'Sources: [name](url), ...' markdown tail for one node section."""
    if not sources:
        return ""
    links = ", ".join(f"[{s['original_name']}]({s['download_url']})" for s in sources)
    return f"Sources: {links}\n\n"
```

(d) `run()` signature (lines 216–222) — old:

```python
    def run(
        self,
        text: str,
        max_nodes: Optional[int] = None,
        max_tokens: Optional[int] = None,
        recency_boost: bool = True,
    ) -> RecallResult:
```

new:

```python
    def run(
        self,
        text: str,
        max_nodes: Optional[int] = None,
        max_tokens: Optional[int] = None,
        recency_boost: bool = True,
        vault_root: str | Path | None = None,
    ) -> RecallResult:
```

(e) `run()` head — old:

```python
        act_cfg = self.cfg.activation
        max_nodes = max_nodes or act_cfg.max_nodes
        max_tokens = max_tokens or 4000
        query_id = str(uuid.uuid4())
```

new (default keeps unit tests and the default wiki correct; routes/MCP pass the per-wiki vault):

```python
        act_cfg = self.cfg.activation
        max_nodes = max_nodes or act_cfg.max_nodes
        max_tokens = max_tokens or 4000
        query_id = str(uuid.uuid4())
        vr = Path(vault_root) if vault_root is not None else Path(self.cfg.vault.path).expanduser()
```

(f) The hits loop (lines 272–302) — old:

```python
        final = sorted(result.final.items(), key=lambda kv: kv[1], reverse=True)
        hits: List[NodeHit] = []
        md_parts: List[str] = []
        char_budget = max(0, int(max_tokens) * 4)
        used = 0
        ranks: Dict[str, int] = {}
        for rank, (note_id, activation) in enumerate(final[:max_nodes]):
            note = self.repos.notes.get(note_id)
            if note is None:
                continue
            ranks[note_id] = rank + 1
            step = result.first_fired_step.get(note_id, -1)
            hits.append(
                NodeHit(
                    id=note_id,
                    title=note.title,
                    path=note.rel_path,
                    kind=note.kind,
                    activation=float(activation),
                    step=step,
                    snippet=_snippet(note.content or ""),
                )
            )
            chunk = f"## {note.title or note.rel_path}\n\n{note.content or ''}\n\n"
            if used + len(chunk) <= char_budget:
                md_parts.append(chunk)
                used += len(chunk)
            elif used < char_budget:
                md_parts.append(chunk[: char_budget - used])
                used = char_budget
        markdown = "".join(md_parts)
```

new:

```python
        final = sorted(result.final.items(), key=lambda kv: kv[1], reverse=True)
        hits: List[NodeHit] = []
        md_parts: List[str] = []
        char_budget = max(0, int(max_tokens) * 4)
        used = 0
        ranks: Dict[str, int] = {}
        for rank, (note_id, activation) in enumerate(final[:max_nodes]):
            note = self.repos.notes.get(note_id)
            if note is None:
                continue
            ranks[note_id] = rank + 1
            step = result.first_fired_step.get(note_id, -1)
            sources = resolve_sources(self.repos, vr, note)
            hits.append(
                NodeHit(
                    id=note_id,
                    title=note.title,
                    path=note.rel_path,
                    kind=note.kind,
                    activation=float(activation),
                    step=step,
                    snippet=_snippet(note.content or ""),
                    sources=sources,
                )
            )
            chunk = (
                f"## {note.title or note.rel_path}\n\n{note.content or ''}\n\n"
                f"{_sources_line(sources)}"
            )
            if used + len(chunk) <= char_budget:
                md_parts.append(chunk)
                used += len(chunk)
            elif used < char_budget:
                md_parts.append(chunk[: char_budget - used])
                used = char_budget
        markdown = "".join(md_parts)
```

(The final `return RecallResult(...)` needs no change — `scope` defaults to `"local"`.)

- [ ] **Step 4: Run the unit tests — verify they pass**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_activation.py -v
```

Expected: `8 passed` (5 pre-existing + 3 new).

- [ ] **Step 5: Write the failing API + MCP tests**

Append to `server/tests/test_api.py`:

```python
# --------------------------------------------------------- recall provenance
def test_recall_response_carries_sources_and_scope(client):
    files = {"file": ("ideas.txt", b"some source text about ideas", "text/plain")}
    r = client.post("/api/upload", headers=AUTH, files=files)
    assert r.status_code == 200, r.text
    ref_id = r.json()["reference_id"]

    body = client.post("/api/recall", headers=AUTH, json={"query": "imported idea"}).json()
    assert body["scope"] == "local"
    by_path = {n["path"]: n for n in body["nodes"]}
    assert "concepts/imported-idea.md" in by_path
    sources = by_path["concepts/imported-idea.md"]["sources"]
    assert sources, "an ingested note must be attributed to its reference"
    s = sources[0]
    assert set(s) == {
        "ref_id", "original_name", "source_path", "download_url", "reference_note",
    }
    assert s["ref_id"] == ref_id
    assert s["original_name"] == "ideas.txt"
    assert s["download_url"].startswith("/files/")
    assert s["source_path"] is None
```

Append to `server/tests/test_mcp.py`:

```python
def test_recall_returns_sources_and_scope(repos, indexer, embeddings, cfg, vault, tmp_path):
    mcp = build_mcp_server(_deps(repos, indexer, embeddings, cfg, vault, tmp_path))
    ingest = get_tool_fn(mcp, "ingest_text")
    ingest(filename="thoughts.txt", text="some thoughts to remember")

    res = get_tool_fn(mcp, "recall")(query="imported idea", max_nodes=10)
    assert res.scope == "local"
    hit = next(n for n in res.nodes if n.path == "concepts/imported-idea.md")
    assert hit.sources
    assert set(hit.sources[0]) == {
        "ref_id", "original_name", "source_path", "download_url", "reference_note",
    }
    assert hit.sources[0]["download_url"].startswith("/files/")
```

- [ ] **Step 6: Run them — verify they fail**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_api.py tests/test_mcp.py -k "sources" -v
```

Expected: `2 failed` —
- `test_recall_response_carries_sources_and_scope` with `KeyError: 'scope'` (the response model has no scope field yet),
- `test_recall_returns_sources_and_scope` with `AttributeError: 'RecallOutput' object has no attribute 'scope'`.

- [ ] **Step 7: Implement the API + MCP passthrough**

(a) `server/synapse/api/schemas.py` — old (lines 87–104):

```python
class RecallNodeModel(BaseModel):
    id: str
    title: Optional[str] = None
    path: Optional[str] = None
    kind: str = "note"
    activation: float
    step: int
    snippet: str


class RecallResponse(BaseModel):
    query_id: str
    nodes: List[RecallNodeModel]
    markdown: str
    trace: List[Dict[str, float]] = Field(default_factory=list)
    seeds: Dict[str, float] = Field(default_factory=dict)
    steps_used: int = 0
    hebbian_updates: int = 0
```

new:

```python
class RecallNodeModel(BaseModel):
    id: str
    title: Optional[str] = None
    path: Optional[str] = None
    kind: str = "note"
    activation: float
    step: int
    snippet: str
    # [{ref_id, original_name, source_path, download_url, reference_note}]
    sources: List[dict] = Field(default_factory=list)


class RecallResponse(BaseModel):
    query_id: str
    nodes: List[RecallNodeModel]
    markdown: str
    trace: List[Dict[str, float]] = Field(default_factory=list)
    seeds: Dict[str, float] = Field(default_factory=dict)
    steps_used: int = 0
    hebbian_updates: int = 0
    scope: str = "local"  # "local" | "constellation"
```

(b) `server/synapse/api/routes.py`, in the `# ----------------------------------------------------------------- recall` block — old:

```python
def _recall_response(res) -> RecallResponse:
    return RecallResponse(
        query_id=res.query_id,
        nodes=[
            RecallNodeModel(
                id=h.id, title=h.title, path=h.path, kind=h.kind,
                activation=h.activation, step=h.step, snippet=h.snippet,
            )
            for h in res.nodes
        ],
        markdown=res.markdown,
        trace=res.trace,
        seeds=res.seeds,
        steps_used=getattr(res, "steps_used", 0),
        hebbian_updates=getattr(res, "hebbian_updates", 0),
    )


def _run_recall_or_500(request: Request, wiki: str, query: str, **kwargs):
    try:
        return _ctx(request, wiki).recall_engine.run(query, **kwargs)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        log.exception("recall failed for query %r", query)
        raise HTTPException(status_code=500, detail=f"recall failed: {exc}") from exc
```

new:

```python
def _recall_response(res) -> RecallResponse:
    return RecallResponse(
        query_id=res.query_id,
        nodes=[
            RecallNodeModel(
                id=h.id, title=h.title, path=h.path, kind=h.kind,
                activation=h.activation, step=h.step, snippet=h.snippet,
                sources=list(getattr(h, "sources", []) or []),
            )
            for h in res.nodes
        ],
        markdown=res.markdown,
        trace=res.trace,
        seeds=res.seeds,
        steps_used=getattr(res, "steps_used", 0),
        hebbian_updates=getattr(res, "hebbian_updates", 0),
        scope=getattr(res, "scope", "local"),
    )


def _run_recall_or_500(request: Request, wiki: str, query: str, **kwargs):
    try:
        st = _ctx(request, wiki)
        return st.recall_engine.run(query, vault_root=st.vault_root, **kwargs)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        log.exception("recall failed for query %r", query)
        raise HTTPException(status_code=500, detail=f"recall failed: {exc}") from exc
```

(c) `server/synapse/mcp_server/server.py` — the output models (lines 47–60). Old:

```python
class RecallNode(BaseModel):
    id: str
    title: Optional[str] = None
    path: Optional[str] = None
    kind: str = "note"
    activation: float
    step: int
    snippet: str


class RecallOutput(BaseModel):
    query_id: str
    nodes: List[RecallNode]
    markdown: str
```

new:

```python
class RecallNode(BaseModel):
    id: str
    title: Optional[str] = None
    path: Optional[str] = None
    kind: str = "note"
    activation: float
    step: int
    snippet: str
    # [{ref_id, original_name, source_path, download_url, reference_note}]
    sources: List[dict] = Field(default_factory=list)


class RecallOutput(BaseModel):
    query_id: str
    nodes: List[RecallNode]
    markdown: str
    scope: str = "local"  # "local" | "constellation"
```

(d) Same file, the `recall` tool (lines 83–99). Old:

```python
    @mcp.tool()
    def recall(
        query: str, max_nodes: int = 12, max_tokens: int = 4000, wiki: str = "default"
    ) -> RecallOutput:
        """Fire the network for `query` via spreading activation; return what lit up."""
        res = _wiki_ctx(deps, wiki).recall_engine.run(query, max_nodes=max_nodes, max_tokens=max_tokens)
        return RecallOutput(
            query_id=res.query_id,
            nodes=[
                RecallNode(
                    id=h.id, title=h.title, path=h.path, kind=h.kind,
                    activation=h.activation, step=h.step, snippet=h.snippet,
                )
                for h in res.nodes
            ],
            markdown=res.markdown,
        )
```

new:

```python
    @mcp.tool()
    def recall(
        query: str, max_nodes: int = 12, max_tokens: int = 4000, wiki: str = "default"
    ) -> RecallOutput:
        """Fire the network for `query` via spreading activation; return what lit up."""
        ctx = _wiki_ctx(deps, wiki)
        res = ctx.recall_engine.run(
            query, max_nodes=max_nodes, max_tokens=max_tokens, vault_root=ctx.vault_root
        )
        return RecallOutput(
            query_id=res.query_id,
            nodes=[
                RecallNode(
                    id=h.id, title=h.title, path=h.path, kind=h.kind,
                    activation=h.activation, step=h.step, snippet=h.snippet,
                    sources=list(getattr(h, "sources", []) or []),
                )
                for h in res.nodes
            ],
            markdown=res.markdown,
            scope=getattr(res, "scope", "local"),
        )
```

- [ ] **Step 8: Run the API + MCP tests — verify they pass**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_api.py tests/test_mcp.py -k "sources" -v
```

Expected: `2 passed`.

- [ ] **Step 9: Run the full suite**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
```

Expected: all tests pass (no failures).

- [ ] **Step 10: Commit**

```bash
cd /Users/huntmm04/projects/synapse && git add server/synapse/activation/recall.py server/synapse/api/schemas.py server/synapse/api/routes.py server/synapse/mcp_server/server.py server/tests/test_activation.py server/tests/test_api.py server/tests/test_mcp.py && git commit -m "feat(synapse): recall provenance — sources resolved from reference notes"
```

---

### Task 24: Lateral inhibition in the engine_v2 step loop

**Files:**
- Modify: `server/synapse/activation/engine_v2.py:66-97` (`GraphEngine.__init__` params + attributes), `:372-376` (step-loop insertion)
- Modify: `server/synapse/activation/recall.py` (`_get_or_build_engine` — plumb `cfg.recall.inhibition`)
- Test: `server/tests/test_activation.py` (append)

**How cfg reaches the engine today (verified):** routes/MCP call `ctx.recall_engine.run(...)`; `RecallEngine._get_or_build_engine` (recall.py) constructs `GraphEngine(...)` from `self.cfg` — that constructor call is the single plumbing point. The `run_activation` backward-compat wrapper at the bottom of engine_v2.py constructs its own lightweight engine and is left on the new defaults: with `min_winners=3`, firing sets of ≤3 nodes (every existing tiny test graph) can never be suppressed, so behavior is unchanged where it matters.

- [ ] **Step 1: Write the failing tests**

In `server/tests/test_activation.py`, replace the import block (as it stands after Task 23). Old:

```python
import networkx as nx

from synapse.activation.engine import run_activation
from synapse.activation.recall import RecallEngine, resolve_sources
from synapse.storage.repos import note_id_for
```

New:

```python
import sqlite3

import networkx as nx
import numpy as np

from synapse.activation.engine import run_activation
from synapse.activation.engine_v2 import GraphEngine
from synapse.activation.recall import RecallEngine, resolve_sources
from synapse.storage.repos import note_id_for
```

Append at the end of the file:

```python
# ---------------------------------------------------------------- inhibition
def _mem_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE edge_learned_weights (key TEXT PRIMARY KEY, blob BLOB);
        CREATE TABLE note_meta (note_id TEXT PRIMARY KEY, created_at REAL,
                                last_recall_at REAL, recall_count INTEGER);
        """
    )
    return conn


class _FakeNote:
    def __init__(self, nid):
        self.id = nid
        self.rel_path = f"{nid}.md"
        self.title = nid
        self.tags = []
        self.kind = "note"


class _FakeEdge:
    def __init__(self, src, dst, weight, edge_type="link"):
        self.src = src
        self.dst = dst
        self.weight = weight
        self.edge_type = edge_type


def _hub_run(**inhibition):
    """Hub + 10 weak neighbours. Head init uses np.random — reseeding makes
    two engines bit-identical, so runs differ only by the inhibition knobs.
    (num_heads must be >= 3: the gate init writes gate[3, 2].)"""
    np.random.seed(7)
    nodes = ["hub"] + [f"n{i}" for i in range(10)]
    edges = []
    for i in range(10):
        edges.append(_FakeEdge("hub", f"n{i}", 2.5 + 0.01 * i))  # distinct: no ties
        edges.append(_FakeEdge(f"n{i}", "hub", 0.5))
    engine = GraphEngine(
        edges=edges,
        notes=[_FakeNote(n) for n in nodes],
        conn=_mem_conn(),
        dim=16,
        num_heads=4,
        refractory_steps=0,
        base_decay=0.9,
        base_leak=0.9,
        hebbian_lr=0.0,    # no Hebbian
        weight_decay=0.0,  # no head decay
        **inhibition,
    )
    return engine.run({"hub": 1.0}, steps=3, query_vec=None, enable_hebbian=False)


def test_inhibition_suppresses_hub_neighbour_glow():
    off = _hub_run(inhibition_enabled=False)
    on = _hub_run(
        inhibition_enabled=True,
        inhibition_top_fraction=0.1,
        inhibition_min_winners=1,
        inhibition_strength=0.9,
    )
    # the hub itself wins in both runs
    assert max(off.final, key=off.final.get) == "hub"
    assert max(on.final, key=on.final.get) == "hub"
    # without inhibition the hub keeps all 10 weak neighbours lit;
    # with it only the winners survive
    strong_off = {n for n, v in off.final.items() if v > 0.2}
    strong_on = {n for n, v in on.final.items() if v > 0.2}
    assert len(strong_off) == 11
    assert len(strong_on) < len(strong_off)
    # losers were scaled down: total activation mass strictly drops
    assert sum(on.final.values()) < sum(off.final.values())


def test_inhibition_disabled_flag_is_a_pure_passthrough():
    off = _hub_run(inhibition_enabled=False)
    zero = _hub_run(
        inhibition_enabled=True,
        inhibition_top_fraction=0.1,
        inhibition_min_winners=1,
        inhibition_strength=0.0,  # losers scaled by (1 - 0) = 1: a no-op
    )
    # disabled == the pre-inhibition math, bit for bit
    assert off.final == zero.final


def test_inhibition_min_winners_floor_protects_small_firing_sets():
    off = _hub_run(inhibition_enabled=False)
    floored = _hub_run(
        inhibition_enabled=True,
        inhibition_top_fraction=0.2,
        inhibition_min_winners=20,  # k = max(20, ceil(0.2*11)) >= len(firing)
        inhibition_strength=0.9,
    )
    assert off.final == floored.final


def test_recall_engine_plumbs_inhibition_config(vault, indexer, repos, embeddings, cfg):
    cfg.recall.inhibition.enabled = False
    cfg.recall.inhibition.top_fraction = 0.4
    cfg.recall.inhibition.min_winners = 5
    cfg.recall.inhibition.strength = 0.33
    _write(vault, "a.md", "---\ntitle: Neurons\n---\nNeurons fire and wire.")
    indexer.scan_vault()
    engine = RecallEngine(repos, embeddings, cfg)
    engine.run("neurons", max_nodes=5)
    g = engine._engine
    assert g.inhibition_enabled is False
    assert g.inhibition_top_fraction == 0.4
    assert g.inhibition_min_winners == 5
    assert g.inhibition_strength == 0.33
```

- [ ] **Step 2: Run them — verify they fail**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_activation.py -k inhibition -v
```

Expected: `4 failed` — the three `_hub_run` tests with `TypeError: GraphEngine.__init__() got an unexpected keyword argument 'inhibition_enabled'`, the plumb test with `AttributeError: 'GraphEngine' object has no attribute 'inhibition_enabled'`.

- [ ] **Step 3: Implement in `server/synapse/activation/engine_v2.py`**

(a) Constructor signature — old (lines 79–84):

```python
        min_weight: float = 0.05,
        max_weight: float = 3.5,
        degree_threshold_factor: float = 0.12,
        recency_threshold_factor: float = 0.25,
        max_refractory_discount: float = 0.6,
    ):
```

new (defaults mirror `InhibitionConfig` from Phase 1 Task 2):

```python
        min_weight: float = 0.05,
        max_weight: float = 3.5,
        degree_threshold_factor: float = 0.12,
        recency_threshold_factor: float = 0.25,
        max_refractory_discount: float = 0.6,
        inhibition_enabled: bool = True,
        inhibition_top_fraction: float = 0.2,
        inhibition_min_winners: int = 3,
        inhibition_strength: float = 0.5,
    ):
```

(b) Attribute assignments — old (lines 95–97):

```python
        self.degree_threshold_factor = degree_threshold_factor
        self.recency_threshold_factor = recency_threshold_factor
        self.max_refractory_discount = max_refractory_discount
```

new:

```python
        self.degree_threshold_factor = degree_threshold_factor
        self.recency_threshold_factor = recency_threshold_factor
        self.max_refractory_discount = max_refractory_discount
        self.inhibition_enabled = inhibition_enabled
        self.inhibition_top_fraction = inhibition_top_fraction
        self.inhibition_min_winners = inhibition_min_winners
        self.inhibition_strength = inhibition_strength
```

(c) The step loop — the EXACT insertion point is between activation update (step 5) and Hebbian plasticity (step 6) inside `run()`. Old (lines 372–377):

```python
            # 5. Update activation: leak + new spread (only if fired)
            new_A = self.base_leak * A + blended * fire_mask.astype(np.float32)
            A = np.clip(new_A, 0.0, 1.0)

            # 6. Hebbian plasticity: strengthen edges between co-firing nodes
            if enable_hebbian and np.any(fire_mask):
```

new (Hebbian then consolidates the post-inhibition winners, which is the point of winner-take-most):

```python
            # 5. Update activation: leak + new spread (only if fired)
            new_A = self.base_leak * A + blended * fire_mask.astype(np.float32)
            A = np.clip(new_A, 0.0, 1.0)

            # 5b. Lateral inhibition: this step's top firers suppress the rest
            # (winners = top max(min_winners, ceil(top_fraction * len(firing))));
            # non-winners scale by (1 - strength). Config: cfg.recall.inhibition.
            if self.inhibition_enabled and np.any(fire_mask):
                firing_idx = np.flatnonzero(fire_mask)
                k = max(
                    self.inhibition_min_winners,
                    math.ceil(self.inhibition_top_fraction * firing_idx.size),
                )
                if firing_idx.size > k:
                    order = np.argsort(A[firing_idx])[::-1]
                    losers = firing_idx[order[k:]]
                    A[losers] *= 1.0 - self.inhibition_strength

            # 6. Hebbian plasticity: strengthen edges between co-firing nodes
            if enable_hebbian and np.any(fire_mask):
```

(`math` is already imported at the top of engine_v2.py.)

- [ ] **Step 4: Plumb `cfg.recall.inhibition` into engine construction**

In `server/synapse/activation/recall.py`, `_get_or_build_engine` — old:

```python
        self._engine = GraphEngine(
            edges=edges,
            notes=notes,
            conn=self.repos.notes.conn,
            dim=self.cfg.embeddings.dimension,
            num_heads=getattr(self.cfg.activation, "num_heads", 4),
            refractory_steps=getattr(self.cfg.activation, "refractory_steps", 2),
            base_decay=self.cfg.activation.decay,
            base_leak=self.cfg.activation.leak,
            hebbian_lr=self.cfg.learning.hebbian_lr,
            weight_decay=getattr(self.cfg.learning, "weight_decay", 0.005),
            min_weight=self.cfg.learning.min_edge_weight,
            max_weight=self.cfg.learning.max_edge_weight,
            degree_threshold_factor=getattr(self.cfg.activation, "degree_threshold_factor", 0.12),
            recency_threshold_factor=getattr(self.cfg.activation, "recency_threshold_factor", 0.25),
        )
```

new (`cfg.recall.inhibition` exists since Phase 1 Task 2):

```python
        inh = self.cfg.recall.inhibition
        self._engine = GraphEngine(
            edges=edges,
            notes=notes,
            conn=self.repos.notes.conn,
            dim=self.cfg.embeddings.dimension,
            num_heads=getattr(self.cfg.activation, "num_heads", 4),
            refractory_steps=getattr(self.cfg.activation, "refractory_steps", 2),
            base_decay=self.cfg.activation.decay,
            base_leak=self.cfg.activation.leak,
            hebbian_lr=self.cfg.learning.hebbian_lr,
            weight_decay=getattr(self.cfg.learning, "weight_decay", 0.005),
            min_weight=self.cfg.learning.min_edge_weight,
            max_weight=self.cfg.learning.max_edge_weight,
            degree_threshold_factor=getattr(self.cfg.activation, "degree_threshold_factor", 0.12),
            recency_threshold_factor=getattr(self.cfg.activation, "recency_threshold_factor", 0.25),
            inhibition_enabled=inh.enabled,
            inhibition_top_fraction=inh.top_fraction,
            inhibition_min_winners=inh.min_winners,
            inhibition_strength=inh.strength,
        )
```

- [ ] **Step 5: Run the inhibition tests — verify they pass**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_activation.py -v
```

Expected: `12 passed`.

- [ ] **Step 6: Run the full suite (existing recall tests double as the legacy passthrough check: their 1–3-note graphs never exceed `min_winners=3` firers)**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
```

Expected: all tests pass (no failures).

- [ ] **Step 7: Commit**

```bash
cd /Users/huntmm04/projects/synapse && git add server/synapse/activation/engine_v2.py server/synapse/activation/recall.py server/tests/test_activation.py && git commit -m "feat(synapse): lateral inhibition in the activation step loop"
```

---

### Task 25: Constellation recall + local-first escalation (routes + MCP)

**Files:**
- Create: `server/synapse/activation/constellation.py`
- Modify: `server/synapse/activation/engine_v2.py` (adjacency for edge types outside the gate vocabulary — `bridge`)
- Modify: `server/synapse/api/schemas.py` (RecallRequest gains `scope`)
- Modify: `server/synapse/api/routes.py` (import; escalation in `_run_recall_or_500`; `scope` on GET + POST)
- Modify: `server/synapse/mcp_server/server.py` (import; `scope` on the recall tool)
- Test: `server/tests/test_escalation.py` (new), `server/tests/test_activation.py` (append one engine test), `server/tests/test_mcp.py` (append)

**Determinism note:** `FakeEmbeddings` hash collisions make "wiki X has zero similarity to query Q" assumptions unreliable, and Phase 4's auto-generated `index.md` notes add token soup to every wiki. The escalation tests therefore pin `cfg.recall.escalation.{min_confidence,min_results}` per scenario (one app per test) so each trigger — too-few-results, low-confidence, explicit `scope` — is exercised unconditionally.

- [ ] **Step 1: Write the failing tests**

Create `server/tests/test_escalation.py` with exactly:

```python
"""Recall escalation (spec §5.6): local-first, constellation when weak or asked.

Each test builds its own app with pinned escalation thresholds, making the
gating arithmetic deterministic regardless of tiny-graph activation dynamics.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import synapse.main as main
from synapse.ingest.ingestor import Ingestor

from .conftest import FakeAnthropic, FakeEmbeddings

AUTH = {"Authorization": "Bearer change-me-local-token"}


def _seed(client):
    """Default wiki knows neurons; the 'harbor' wiki knows sailing."""
    r = client.post(
        "/api/notes", headers=AUTH,
        json={"path": "n.md", "content": "# Neurons\nNeurons fire together and wire together."},
    )
    assert r.status_code == 201, r.text
    assert client.post("/api/wikis", headers=AUTH, json={"name": "Harbor"}).status_code == 201
    for path, content in (
        ("k.md", "# Ketch\nA ketch is a sailing boat with two masts."),
        ("r.md", "# Rigging\nRigging holds the sails of a sailing boat."),
    ):
        r = client.post(f"/api/notes?wiki=harbor", headers=AUTH, json={"path": path, "content": content})
        assert r.status_code == 201, r.text


@pytest.fixture
def make_client(cfg, monkeypatch):
    """Factory: one app per test, escalation thresholds pinned per scenario."""
    monkeypatch.setattr(main, "get_provider", lambda _c: FakeEmbeddings())
    monkeypatch.setattr(main, "_build_ingestor", lambda _c: Ingestor(FakeAnthropic(), "fake-model"))
    clients: list[TestClient] = []

    def _make(min_confidence: float, min_results: int) -> TestClient:
        cfg.recall.escalation.min_confidence = min_confidence
        cfg.recall.escalation.min_results = min_results
        client = TestClient(main.create_app(cfg))
        client.__enter__()
        clients.append(client)
        _seed(client)
        return client

    yield _make
    for client in clients:
        client.__exit__(None, None, None)


def test_explicit_scope_all_runs_constellation(make_client):
    client = make_client(min_confidence=0.0, min_results=0)  # auto would stay local
    body = client.get(
        "/api/recall", headers=AUTH, params={"q": "sailing ketch", "scope": "all"}
    ).json()
    assert body["scope"] == "constellation"
    assert body["nodes"]
    # namespaced ids: every node is "{wiki_id}:{note_id}"
    assert all(":" in n["id"] for n in body["nodes"])
    hit = next(n for n in body["nodes"] if n["title"] == "Ketch")
    assert hit["id"].startswith("harbor:")
    assert hit["path"] == "k.md"
    assert "sailing boat" in hit["snippet"]  # snippets resolve across wikis
    assert "Ketch" in body["markdown"]


def test_auto_escalates_on_too_few_results(make_client):
    client = make_client(min_confidence=0.0, min_results=99)
    body = client.get("/api/recall", headers=AUTH, params={"q": "sailing ketch"}).json()
    assert body["scope"] == "constellation"
    assert any(n["id"].startswith("harbor:") for n in body["nodes"])


def test_auto_escalates_on_low_confidence(make_client):
    client = make_client(min_confidence=2.0, min_results=0)  # activation is clipped at 1.0
    body = client.get("/api/recall", headers=AUTH, params={"q": "neurons fire"}).json()
    assert body["scope"] == "constellation"


def test_auto_stays_local_when_thresholds_cleared(make_client):
    client = make_client(min_confidence=0.0, min_results=0)
    body = client.get("/api/recall", headers=AUTH, params={"q": "neurons fire"}).json()
    assert body["scope"] == "local"
    assert all(":" not in n["id"] for n in body["nodes"])


def test_explicit_scope_local_never_escalates(make_client):
    client = make_client(min_confidence=0.0, min_results=99)  # auto would escalate
    body = client.get(
        "/api/recall", headers=AUTH, params={"q": "sailing ketch", "scope": "local"}
    ).json()
    assert body["scope"] == "local"
    assert all(":" not in n["id"] for n in body["nodes"])


def test_post_recall_scope_round_trip(make_client):
    client = make_client(min_confidence=0.0, min_results=0)
    local = client.post(
        "/api/recall", headers=AUTH, json={"query": "neurons fire", "scope": "local"}
    ).json()
    assert local["scope"] == "local"
    merged = client.post(
        "/api/recall", headers=AUTH, json={"query": "sailing ketch", "scope": "all"}
    ).json()
    assert merged["scope"] == "constellation"
    assert any(n["id"].startswith("harbor:") for n in merged["nodes"])


def test_invalid_scope_rejected(make_client):
    client = make_client(min_confidence=0.0, min_results=0)
    assert client.get("/api/recall", headers=AUTH, params={"q": "x", "scope": "galaxy"}).status_code == 400
    assert client.post("/api/recall", headers=AUTH, json={"query": "x", "scope": "galaxy"}).status_code == 400
```

Append to `server/tests/test_activation.py` (the engine must spread across edge types outside its learned-gate vocabulary, which is how constellation bridges flow):

```python
def test_engine_builds_adjacency_for_unknown_edge_types():
    np.random.seed(3)
    notes = [_FakeNote("x"), _FakeNote("y")]
    edges = [_FakeEdge("x", "y", 2.5, "bridge")]
    engine = GraphEngine(
        edges=edges, notes=notes, conn=_mem_conn(), dim=16,
        num_heads=4, refractory_steps=0, hebbian_lr=0.0, weight_decay=0.0,
    )
    assert "bridge" in engine.adj_by_type
    assert engine.adj_by_type["bridge"][0, 1] == 2.5
    res = engine.run({"x": 1.0}, steps=2, query_vec=None, enable_hebbian=False)
    assert res.final.get("y", 0.0) > 0.0  # activation crossed the bridge
```

Append to `server/tests/test_mcp.py` — first add the import at the top of the file, directly under the existing `from synapse.mcp_server.server import ...` line:

```python
from synapse.wikis.registry import WikiRegistry
```

then append at the end of the file:

```python
def test_recall_scope_all_merges_wikis(embeddings, cfg, vault, tmp_path):
    reg = WikiRegistry(cfg, embeddings, None)
    reg.load()
    try:
        harbor = reg.create(None, "Harbor")
        (harbor.vault_root / "k.md").write_text(
            "# Ketch\nA ketch is a sailing boat with two masts.", encoding="utf-8"
        )
        harbor.indexer.scan_vault()
        default = reg.default
        deps = Deps(
            cfg=cfg, repos=default.repos, indexer=default.indexer,
            recall_engine=default.recall_engine, ingestor=None,
            vault_root=default.vault_root, refs_dir=default.refs_dir,
            registry=reg,
        )
        mcp = build_mcp_server(deps)
        recall = get_tool_fn(mcp, "recall")

        merged = recall(query="sailing ketch", scope="all")
        assert merged.scope == "constellation"
        assert any(n.id.startswith("harbor:") for n in merged.nodes)

        local = recall(query="sailing ketch", scope="local")
        assert local.scope == "local"
        assert all(":" not in n.id for n in local.nodes)
    finally:
        reg.stop_all()
```

- [ ] **Step 2: Run them — verify the new ones fail**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_escalation.py tests/test_activation.py::test_engine_builds_adjacency_for_unknown_edge_types tests/test_mcp.py::test_recall_scope_all_merges_wikis -v
```

Expected:
- `tests/test_escalation.py`: `5 failed, 2 passed` — the unknown `scope` query/body params are silently ignored today, so everything answers `scope == "local"`: the three escalation tests and `test_post_recall_scope_round_trip` fail on `assert ... == "constellation"`, `test_invalid_scope_rejected` gets `200 != 400`. (`test_auto_stays_local...` and `test_explicit_scope_local...` pass already — they pin the no-escalation side.)
- `test_engine_builds_adjacency_for_unknown_edge_types`: fails on `assert "bridge" in engine.adj_by_type`.
- `test_recall_scope_all_merges_wikis`: fails with `TypeError: recall() got an unexpected keyword argument 'scope'`.

- [ ] **Step 3: engine_v2 — adjacency matrices for edge types outside the gate vocabulary**

In `server/synapse/activation/engine_v2.py`, `__init__` — old:

```python
        # --- Build per-type adjacency matrices --------------------------------
        self.adj_by_type: Dict[str, sparse.csr_matrix] = {}
        for etype in self.edge_types:
            rows, cols, data = [], [], []
```

new (the spread loop already falls back with `self.type_idx.get(etype, 0)`, so extra types ride the default link gate; `combined_adj`/`norm_adj` pick them up automatically because they sum `adj_by_type`):

```python
        # --- Build per-type adjacency matrices --------------------------------
        # Edge types outside the learned-gate vocabulary (e.g. cross-wiki
        # "bridge" edges in constellation recall) still get an adjacency
        # matrix; they spread through the default link gate via
        # type_idx.get(etype, 0) in the step loop.
        extra_types = sorted({e.edge_type for e in edges} - set(self.edge_types))
        self.adj_by_type: Dict[str, sparse.csr_matrix] = {}
        for etype in self.edge_types + extra_types:
            rows, cols, data = [], [], []
```

- [ ] **Step 4: Create `server/synapse/activation/constellation.py`**

Full file:

```python
"""Constellation recall: one merged activation pass across every wiki.

Spec §5.6 escalation: when a cluster-local recall is weak — or the caller asks
with ``scope=all`` — the query re-runs over the merged graph of every wiki.
Node ids are namespaced ``"{wiki_id}:{note_id}"``; bridge grants from the meta
DB join the clusters as ``bridge`` edges (spread both ways — bridges are
mutual grants). The merged engine is throwaway: in-memory learned state,
Hebbian disabled, nothing persisted to any wiki DB, and the query itself is
not recorded — outcome learning stays cluster-local.
"""

from __future__ import annotations

import sqlite3
import uuid
from typing import Dict, List, Tuple

import numpy as np

from ..graph.graph import build_graph
from .engine_v2 import GraphEngine
from .recall import NodeHit, RecallResult, _Edge, _snippet, _sources_line, resolve_sources
from .seeds import select_seeds


class _MergedNote:
    """Engine-facing note wrapper carrying the namespaced id."""

    def __init__(self, wiki_id: str, note) -> None:
        self.id = f"{wiki_id}:{note.id}"
        self.rel_path = note.rel_path
        self.title = note.title
        self.tags = list(note.tags or [])
        self.kind = note.kind


def _scratch_conn() -> sqlite3.Connection:
    """Throwaway engine state: learned heads/gates stay in RAM."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE edge_learned_weights (key TEXT PRIMARY KEY, blob BLOB);
        CREATE TABLE note_meta (note_id TEXT PRIMARY KEY, created_at REAL,
                                last_recall_at REAL, recall_count INTEGER);
        """
    )
    return conn


def constellation_recall(
    registry,
    query: str,
    *,
    max_nodes=None,
    max_tokens=None,
    recency_boost: bool = True,
) -> RecallResult:
    """One merged recall across ``registry.contexts``; scope='constellation'."""
    cfg = registry.cfg
    act_cfg = cfg.activation
    max_nodes = max_nodes or act_cfg.max_nodes
    max_tokens = max_tokens or 4000

    contexts = dict(registry.contexts)

    # --- merged graph: namespaced per-wiki edges + cross-wiki bridges -------
    notes: List[_MergedNote] = []
    lookup: Dict[str, Tuple[object, object]] = {}  # merged id -> (ctx, note)
    edges: List[_Edge] = []
    for wid, ctx in contexts.items():
        for n in ctx.repos.notes.list():
            notes.append(_MergedNote(wid, n))
            lookup[f"{wid}:{n.id}"] = (ctx, n)
        g = build_graph(ctx.repos, use_cache=True)
        for src, dst, data in g.edges(data=True):
            types = data.get("types", {})
            for etype, ew in types.items():
                edges.append(_Edge(f"{wid}:{src}", f"{wid}:{dst}", ew, etype))
            if not types:
                edges.append(
                    _Edge(f"{wid}:{src}", f"{wid}:{dst}", float(data.get("weight", 1.0)), "link")
                )
    for b in registry.meta.list_bridges():
        src, dst = f"{b.from_wiki}:{b.from_note}", f"{b.to_wiki}:{b.to_note}"
        if src in lookup and dst in lookup:
            edges.append(_Edge(src, dst, float(b.weight), "bridge"))
            edges.append(_Edge(dst, src, float(b.weight), "bridge"))

    inh = cfg.recall.inhibition
    engine = GraphEngine(
        edges=edges,
        notes=notes,
        conn=_scratch_conn(),
        dim=cfg.embeddings.dimension,
        num_heads=getattr(act_cfg, "num_heads", 4),
        refractory_steps=getattr(act_cfg, "refractory_steps", 2),
        base_decay=act_cfg.decay,
        base_leak=act_cfg.leak,
        hebbian_lr=0.0,
        weight_decay=0.0,
        min_weight=cfg.learning.min_edge_weight,
        max_weight=cfg.learning.max_edge_weight,
        degree_threshold_factor=getattr(act_cfg, "degree_threshold_factor", 0.12),
        recency_threshold_factor=getattr(act_cfg, "recency_threshold_factor", 0.25),
        inhibition_enabled=inh.enabled,
        inhibition_top_fraction=inh.top_fraction,
        inhibition_min_winners=inh.min_winners,
        inhibition_strength=inh.strength,
    )

    # --- seeds: per-wiki selection, merged + L1-renormalized ----------------
    q_vec = np.asarray(
        registry.embed_provider.embed([query])[0], dtype=np.float32
    ).reshape(-1)
    seeds: Dict[str, float] = {}
    for wid, ctx in contexts.items():
        local = select_seeds(
            repos=ctx.repos,
            query_embedding=q_vec,
            query_text=query,
            seed_count=act_cfg.seed_count,
            recency_boost=recency_boost,
        )
        for nid, val in local.items():
            seeds[f"{wid}:{nid}"] = float(val)
    total = sum(seeds.values())
    if total > 0:
        seeds = {k: v / total for k, v in seeds.items()}

    result = engine.run(
        seeds, steps=getattr(act_cfg, "steps", 5), query_vec=None, enable_hebbian=False
    )

    # --- response: snippets/sources resolved in each hit's home wiki --------
    final = sorted(result.final.items(), key=lambda kv: kv[1], reverse=True)
    hits: List[NodeHit] = []
    md_parts: List[str] = []
    char_budget = max(0, int(max_tokens) * 4)
    used = 0
    for merged_id, activation in final[:max_nodes]:
        pair = lookup.get(merged_id)
        if pair is None:
            continue
        ctx, note = pair
        sources = resolve_sources(ctx.repos, ctx.vault_root, note)
        hits.append(
            NodeHit(
                id=merged_id,  # NodeHit.id keeps the "{wiki}:{id}" form
                title=note.title,
                path=note.rel_path,
                kind=note.kind,
                activation=float(activation),
                step=result.first_fired_step.get(merged_id, -1),
                snippet=_snippet(note.content or ""),
                sources=sources,
            )
        )
        chunk = (
            f"## {note.title or note.rel_path}\n\n{note.content or ''}\n\n"
            f"{_sources_line(sources)}"
        )
        if used + len(chunk) <= char_budget:
            md_parts.append(chunk)
            used += len(chunk)
        elif used < char_budget:
            md_parts.append(chunk[: char_budget - used])
            used = char_budget

    return RecallResult(
        query_id=str(uuid.uuid4()),
        nodes=hits,
        markdown="".join(md_parts),
        trace=[{str(k): float(v) for k, v in step.items()} for step in result.trace],
        seeds={str(k): float(v) for k, v in seeds.items()},
        hebbian_updates=0,
        steps_used=len(result.trace),
        scope="constellation",
    )
```

- [ ] **Step 5: Escalation in the recall routes**

(a) `server/synapse/api/schemas.py` — old:

```python
class RecallRequest(BaseModel):
    query: str
    max_nodes: Optional[int] = None
    max_tokens: Optional[int] = None
    recency_boost: bool = True  # boost recently created notes in seed selection
```

new:

```python
class RecallRequest(BaseModel):
    query: str
    max_nodes: Optional[int] = None
    max_tokens: Optional[int] = None
    recency_boost: bool = True  # boost recently created notes in seed selection
    scope: str = "auto"  # "auto" (local-first) | "local" | "all" (constellation)
```

(b) `server/synapse/api/routes.py` imports — old:

```python
from ..activation.learning import apply_outcome
from ..graph.graph import build_graph, invalidate as invalidate_graph
```

new:

```python
from ..activation.constellation import constellation_recall
from ..activation.learning import apply_outcome
from ..graph.graph import build_graph, invalidate as invalidate_graph
```

(c) Same file, replace `_run_recall_or_500` (the Task-23 version) — old:

```python
def _run_recall_or_500(request: Request, wiki: str, query: str, **kwargs):
    try:
        st = _ctx(request, wiki)
        return st.recall_engine.run(query, vault_root=st.vault_root, **kwargs)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        log.exception("recall failed for query %r", query)
        raise HTTPException(status_code=500, detail=f"recall failed: {exc}") from exc
```

new:

```python
_SCOPES = ("auto", "local", "all")


def _recall_with_scope(request: Request, wiki: str, query: str, scope: str, **kwargs):
    """Local-first recall with constellation escalation (spec §5.6).

    local -> cluster only. all -> merged constellation only. auto -> local
    first, escalating when the local result is weak (top activation below
    cfg.recall.escalation.min_confidence, or fewer than min_results nodes).
    Legacy single-wiki boots (no registry) always answer locally.
    """
    reg = getattr(request.app.state, "registry", None)
    if scope == "all" and reg is not None:
        return constellation_recall(reg, query, **kwargs)
    st = _ctx(request, wiki)
    res = st.recall_engine.run(query, vault_root=st.vault_root, **kwargs)
    if scope != "auto" or reg is None:
        return res
    esc = request.app.state.cfg.recall.escalation
    top = max((h.activation for h in res.nodes), default=0.0)
    if top < float(esc.min_confidence) or len(res.nodes) < int(esc.min_results):
        return constellation_recall(reg, query, **kwargs)
    return res


def _run_recall_or_500(request: Request, wiki: str, query: str, *, scope: str = "auto", **kwargs):
    if scope not in _SCOPES:
        raise HTTPException(status_code=400, detail="invalid scope (use auto|local|all)")
    try:
        return _recall_with_scope(request, wiki, query, scope, **kwargs)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        log.exception("recall failed for query %r", query)
        raise HTTPException(status_code=500, detail=f"recall failed: {exc}") from exc
```

(d) Same file, the POST route — old:

```python
@router.post("/recall", response_model=RecallResponse)
def run_recall(request: Request, body: RecallRequest, wiki: str = WIKI_PARAM) -> RecallResponse:
    res = _run_recall_or_500(
        request, wiki, body.query,
        max_nodes=body.max_nodes, max_tokens=body.max_tokens, recency_boost=body.recency_boost,
    )
    return _recall_response(res)
```

new:

```python
@router.post("/recall", response_model=RecallResponse)
def run_recall(request: Request, body: RecallRequest, wiki: str = WIKI_PARAM) -> RecallResponse:
    res = _run_recall_or_500(
        request, wiki, body.query, scope=body.scope,
        max_nodes=body.max_nodes, max_tokens=body.max_tokens, recency_boost=body.recency_boost,
    )
    return _recall_response(res)
```

(e) Same file, the GET route — old:

```python
@router.get("/recall")
def get_recall(
    request: Request,
    q: str = Query(..., description="what to recall"),
    max_nodes: Optional[int] = None,
    max_tokens: Optional[int] = None,
    format: str = Query("json", description="'json' (default) or 'markdown'"),
    wiki: str = WIKI_PARAM,
):
    """Agent-friendly GET retrieval. ``?format=markdown`` returns the assembled
    knowledge as plain text, ready to drop straight into an agent's context."""
    res = _run_recall_or_500(request, wiki, q, max_nodes=max_nodes, max_tokens=max_tokens, recency_boost=True)
    if format == "markdown":
        return PlainTextResponse(res.markdown)
    return _recall_response(res)
```

new:

```python
@router.get("/recall")
def get_recall(
    request: Request,
    q: str = Query(..., description="what to recall"),
    max_nodes: Optional[int] = None,
    max_tokens: Optional[int] = None,
    format: str = Query("json", description="'json' (default) or 'markdown'"),
    scope: str = Query("auto", description="'auto' (local-first), 'local', or 'all' (constellation)"),
    wiki: str = WIKI_PARAM,
):
    """Agent-friendly GET retrieval. ``?format=markdown`` returns the assembled
    knowledge as plain text, ready to drop straight into an agent's context."""
    res = _run_recall_or_500(
        request, wiki, q, scope=scope, max_nodes=max_nodes, max_tokens=max_tokens, recency_boost=True
    )
    if format == "markdown":
        return PlainTextResponse(res.markdown)
    return _recall_response(res)
```

- [ ] **Step 6: Escalation in the MCP recall tool**

(a) `server/synapse/mcp_server/server.py` imports — old:

```python
from ..activation.learning import apply_outcome
from ..ingest.pipeline import ingest_upload
from ..storage.repos import Note, note_id_for
```

new:

```python
from ..activation.constellation import constellation_recall
from ..activation.learning import apply_outcome
from ..ingest.pipeline import ingest_upload
from ..storage.repos import Note, note_id_for
```

(b) Same file, replace the recall tool (the Task-23 version) — old:

```python
    @mcp.tool()
    def recall(
        query: str, max_nodes: int = 12, max_tokens: int = 4000, wiki: str = "default"
    ) -> RecallOutput:
        """Fire the network for `query` via spreading activation; return what lit up."""
        ctx = _wiki_ctx(deps, wiki)
        res = ctx.recall_engine.run(
            query, max_nodes=max_nodes, max_tokens=max_tokens, vault_root=ctx.vault_root
        )
        return RecallOutput(
            query_id=res.query_id,
            nodes=[
                RecallNode(
                    id=h.id, title=h.title, path=h.path, kind=h.kind,
                    activation=h.activation, step=h.step, snippet=h.snippet,
                    sources=list(getattr(h, "sources", []) or []),
                )
                for h in res.nodes
            ],
            markdown=res.markdown,
            scope=getattr(res, "scope", "local"),
        )
```

new:

```python
    @mcp.tool()
    def recall(
        query: str,
        max_nodes: int = 12,
        max_tokens: int = 4000,
        wiki: str = "default",
        scope: str = "auto",
    ) -> RecallOutput:
        """Fire the network for `query` via spreading activation; return what lit up.

        scope: 'local' = this wiki only; 'all' = the merged constellation across
        every wiki (bridges included); 'auto' = local first, escalating to the
        constellation when the local result is weak (spec §5.6).
        """
        if scope not in ("auto", "local", "all"):
            raise ValueError("scope must be one of: auto, local, all")
        ctx = _wiki_ctx(deps, wiki)
        if scope == "all" and deps.registry is not None:
            res = constellation_recall(
                deps.registry, query,
                max_nodes=max_nodes, max_tokens=max_tokens, recency_boost=True,
            )
        else:
            res = ctx.recall_engine.run(
                query, max_nodes=max_nodes, max_tokens=max_tokens, vault_root=ctx.vault_root
            )
            if scope == "auto" and deps.registry is not None:
                esc = deps.cfg.recall.escalation
                top = max((h.activation for h in res.nodes), default=0.0)
                if top < float(esc.min_confidence) or len(res.nodes) < int(esc.min_results):
                    res = constellation_recall(
                        deps.registry, query,
                        max_nodes=max_nodes, max_tokens=max_tokens, recency_boost=True,
                    )
        return RecallOutput(
            query_id=res.query_id,
            nodes=[
                RecallNode(
                    id=h.id, title=h.title, path=h.path, kind=h.kind,
                    activation=h.activation, step=h.step, snippet=h.snippet,
                    sources=list(getattr(h, "sources", []) or []),
                )
                for h in res.nodes
            ],
            markdown=res.markdown,
            scope=getattr(res, "scope", "local"),
        )
```

- [ ] **Step 7: Run the new tests — verify they pass**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_escalation.py tests/test_activation.py tests/test_mcp.py -v
```

Expected: `tests/test_escalation.py` `7 passed`; `tests/test_activation.py` `13 passed`; `tests/test_mcp.py` `4 passed`.

- [ ] **Step 8: Run the full suite**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
```

Expected: all tests pass (no failures).

- [ ] **Step 9: Commit**

```bash
cd /Users/huntmm04/projects/synapse && git add server/synapse/activation/constellation.py server/synapse/activation/engine_v2.py server/synapse/api/schemas.py server/synapse/api/routes.py server/synapse/mcp_server/server.py server/tests/test_escalation.py server/tests/test_activation.py server/tests/test_mcp.py && git commit -m "feat(synapse): constellation recall + local-first escalation"
```

---

### Task 26: Consolidation replay in the auto-wiring daemon

**Files:**
- Modify: `server/synapse/activation/auto_wiring.py:31-49` (constants + WiringSummary), `:188-190` (run() insertion), `:221-224` (new methods before `_load_embeddings`)
- Test: `server/tests/test_learning.py` (append)

**Where the daemon runs (verified):** `main._start_auto_wiring` loops `registry.contexts` and calls `AutoWiringDaemon(repos=ctx.repos, embed_provider, cfg).run()` per wiki — so a replay pass added inside `run()` needs no `main.py` change. The stored recall data it replays: `queries` rows carry `outcome`/`created_at`/`embedding`, `firings` rows carry `(query_id, note_id, activation, step)`; `repos.queries.firing(qid)` returns `(note_id, activation, step)` tuples ordered by activation DESC.

- [ ] **Step 1: Write the failing tests**

In `server/tests/test_learning.py`, replace the import block at the top. Old:

```python
from synapse.activation.learning import apply_outcome
from synapse.storage.repos import Query
```

New:

```python
from synapse.activation.auto_wiring import AutoWiringDaemon
from synapse.activation.learning import apply_outcome
from synapse.storage.repos import Query, note_id_for
```

Append at the end of the file:

```python
# ------------------------------------------------------------------ replay
def _write(vault, rel, text):
    p = vault / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _quiet_daemon(repos, embeddings, cfg):
    """Daemon with every other pass neutralized, so only replay moves weights."""
    return AutoWiringDaemon(
        repos=repos,
        embed_provider=embeddings,
        cfg=cfg,
        cooccurrence_threshold=99,     # pass 1 (co-occurrence) never fires
        strengthen_success_boost=0.0,  # pass 3 (pathways) adds nothing
    )


def _seed_success_recall(vault, indexer, repos):
    """Two indexed notes (verified zero FakeEmbeddings similarity, no links or
    shared tags -> no edges between them), one successful co-firing recall,
    and a known learned edge at weight 0.5."""
    _write(vault, "a.md", "---\ntitle: Neurons\n---\nNeurons fire together and wire together.")
    _write(vault, "b.md", "---\ntitle: Sailing\n---\nA ketch sails the harbor.")
    indexer.scan_vault()
    na, nb = note_id_for("a.md"), note_id_for("b.md")
    repos.queries.insert(Query(id="q1", text="neurons sailing", outcome="success"))
    repos.queries.add_firing("q1", na, 0.9, 0)
    repos.queries.add_firing("q1", nb, 0.8, 0)
    conn = repos.notes.conn
    conn.execute(
        "INSERT INTO edges (src, dst, edge_type, weight) VALUES (?, ?, 'learned', 0.5)",
        (na, nb),
    )
    conn.commit()
    return na, nb


def test_replay_strengthens_cofired_learned_edge(vault, indexer, repos, embeddings, cfg):
    na, nb = _seed_success_recall(vault, indexer, repos)
    summary = _quiet_daemon(repos, embeddings, cfg).run()
    assert summary.replayed > 0
    assert summary.as_dict()["replayed"] == summary.replayed
    # consolidated at hebbian_lr * replay_lr_factor: strictly stronger
    assert _learned_weight(repos, na, nb) > 0.5


def test_replay_disabled_is_a_noop(vault, indexer, repos, embeddings, cfg):
    na, nb = _seed_success_recall(vault, indexer, repos)
    cfg.auto_wiring.replay_enabled = False
    summary = _quiet_daemon(repos, embeddings, cfg).run()
    assert summary.replayed == 0
    assert _learned_weight(repos, na, nb) == 0.5  # untouched
```

- [ ] **Step 2: Run them — verify they fail**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_learning.py -k replay -v
```

Expected: `2 failed`, both with `AttributeError: 'WiringSummary' object has no attribute 'replayed'`.

- [ ] **Step 3: Implement in `server/synapse/activation/auto_wiring.py`**

(a) Constants + summary field — old (lines 31–49):

```python
def _unpack_f32(blob: bytes, dim: int) -> np.ndarray:
    arr = np.frombuffer(blob, dtype=np.float32)
    return arr.astype(np.float32, copy=True)[:dim]


@dataclass
class WiringSummary:
    wired: int = 0
    strengthened: int = 0
    pruned: int = 0
    errors: List[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "wired": self.wired,
            "strengthened": self.strengthened,
            "pruned": self.pruned,
            "errors": self.errors,
        }
```

new:

```python
def _unpack_f32(blob: bytes, dim: int) -> np.ndarray:
    arr = np.frombuffer(blob, dtype=np.float32)
    return arr.astype(np.float32, copy=True)[:dim]


_REPLAY_WINDOW_SECONDS = 86400 * 7  # "recent" successes = the last week
_REPLAY_MAX_QUERIES = 20            # newest successes replayed per pass


@dataclass
class WiringSummary:
    wired: int = 0
    strengthened: int = 0
    pruned: int = 0
    replayed: int = 0
    errors: List[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "wired": self.wired,
            "strengthened": self.strengthened,
            "pruned": self.pruned,
            "replayed": self.replayed,
            "errors": self.errors,
        }
```

(b) The replay pass call — the EXACT insertion point in `run()` is between the pathway-strengthening loop (pass 3) and weak-edge pruning (pass 4). Old:

```python
                    conn.execute(
                        "UPDATE edges SET weight=? WHERE src=? AND dst=?",
                        (new_w, src, dst),
                    )
                    summary.strengthened += 1

        # 4. Weak edge pruning: learned edges below min_weight that are old
```

new:

```python
                    conn.execute(
                        "UPDATE edges SET weight=? WHERE src=? AND dst=?",
                        (new_w, src, dst),
                    )
                    summary.strengthened += 1

        # 3b. Consolidation/replay: re-fire recent successful recalls (§5.6)
        if self.cfg.auto_wiring.replay_enabled:
            try:
                self._replay_recent_successes(summary)
            except Exception as exc:  # noqa: BLE001
                summary.errors.append(f"replay failed: {exc}")

        # 4. Weak edge pruning: learned edges below min_weight that are old
```

(c) The replay methods — insert directly before `_load_embeddings`. Old:

```python
        conn.commit()
        return summary

    def _load_embeddings(self, note_ids: list[str]) -> dict[str, np.ndarray]:
```

new:

```python
        conn.commit()
        return summary

    # ------------------------------------------------------------- replay
    def _replay_engine(self, hebbian_lr: float):
        """Fresh GraphEngine over this wiki's graph (same construction as
        RecallEngine._get_or_build_engine), at the replay learning rate."""
        from ..graph.graph import build_graph
        from .engine_v2 import GraphEngine
        from .recall import _Edge

        notes = self.repos.notes.list()
        if not notes:
            return None
        g = build_graph(self.repos, use_cache=True)
        edges = []
        for src, dst, data in g.edges(data=True):
            types = data.get("types", {})
            for etype, ew in types.items():
                edges.append(_Edge(src, dst, ew, etype))
            if not types:
                edges.append(_Edge(src, dst, float(data.get("weight", 1.0)), "link"))
        act_cfg = self.cfg.activation
        inh = self.cfg.recall.inhibition
        return GraphEngine(
            edges=edges,
            notes=notes,
            conn=self.repos.notes.conn,
            dim=self.cfg.embeddings.dimension,
            num_heads=getattr(act_cfg, "num_heads", 4),
            refractory_steps=getattr(act_cfg, "refractory_steps", 2),
            base_decay=act_cfg.decay,
            base_leak=act_cfg.leak,
            hebbian_lr=hebbian_lr,
            weight_decay=getattr(self.cfg.learning, "weight_decay", 0.005),
            min_weight=self.cfg.learning.min_edge_weight,
            max_weight=self.cfg.learning.max_edge_weight,
            degree_threshold_factor=getattr(act_cfg, "degree_threshold_factor", 0.12),
            recency_threshold_factor=getattr(act_cfg, "recency_threshold_factor", 0.25),
            inhibition_enabled=inh.enabled,
            inhibition_top_fraction=inh.top_fraction,
            inhibition_min_winners=inh.min_winners,
            inhibition_strength=inh.strength,
        )

    def _replay_recent_successes(self, summary: WiringSummary) -> None:
        """Consolidation/replay (spec §5.6): re-fire the pathways of recent
        ``success`` recalls and re-apply their Hebbian co-firing updates at
        ``hebbian_lr * replay_lr_factor``. The graph reorganizes offline;
        unused edges keep decaying via the existing pruning pass."""
        lr = float(self.cfg.learning.hebbian_lr) * float(self.cfg.auto_wiring.replay_lr_factor)
        if lr <= 0.0:
            return
        conn = self.repos.notes.conn
        rows = conn.execute(
            "SELECT id FROM queries WHERE outcome = 'success' AND created_at > ? "
            "ORDER BY created_at DESC LIMIT ?",
            (time.time() - _REPLAY_WINDOW_SECONDS, _REPLAY_MAX_QUERIES),
        ).fetchall()
        if not rows:
            return
        engine = self._replay_engine(lr)
        if engine is None:
            return
        w_min = float(self.cfg.learning.min_edge_weight)
        w_max = float(self.cfg.learning.max_edge_weight)
        steps = getattr(self.cfg.activation, "steps", 5)
        for qrow in rows:
            firing = self.repos.queries.firing(qrow["id"])
            seeds = {nid: float(act) for nid, act, _step in firing if act > 0}
            if len(seeds) < 2:
                continue
            total = sum(seeds.values())
            seeds = {nid: val / total for nid, val in seeds.items()}
            result = engine.run(seeds, steps=steps, query_vec=None, enable_hebbian=True)
            for src, dst, delta in result.hebbian_updates:
                row = conn.execute(
                    "SELECT weight FROM edges WHERE src=? AND dst=? AND edge_type='learned'",
                    (src, dst),
                ).fetchone()
                old = float(row["weight"]) if row else 0.0
                # float(): deltas are np.float32 — sqlite3 would bind them as
                # BLOBs and silently corrupt the weight column.
                new_w = float(max(w_min, min(w_max, old + float(delta))))
                conn.execute(
                    "INSERT INTO edges (src, dst, edge_type, weight) VALUES (?, ?, 'learned', ?) "
                    "ON CONFLICT(src, dst, edge_type) DO UPDATE SET weight=excluded.weight",
                    (src, dst, new_w),
                )
                summary.replayed += 1
        conn.commit()

    def _load_embeddings(self, note_ids: list[str]) -> dict[str, np.ndarray]:
```

(`time` and `np` are already imported at the top of auto_wiring.py.)

- [ ] **Step 4: Run the replay tests — verify they pass**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_learning.py -v
```

Expected: `4 passed` (2 pre-existing + 2 new).

- [ ] **Step 5: Run the full suite**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
```

Expected: all tests pass (no failures).

- [ ] **Step 6: Commit**

```bash
cd /Users/huntmm04/projects/synapse && git add server/synapse/activation/auto_wiring.py server/tests/test_learning.py && git commit -m "feat(synapse): consolidation replay in the auto-wiring daemon"
```

---

## Phase 5 exit criteria

- `resolve_sources(repos, vault_root, note)` returns dicts with exactly `{ref_id, original_name, source_path, download_url, reference_note}` (direct `source_ref` + one hop via `[[refs/...]]` body wikilinks; `download_url = "/files/{stored}"`; `source_path` null on upload-pipeline refs; `reference_note` = the note id of `refs/{ref_id}.md` — exactly what phase-6 Task 29's Recall page consumes).
- `NodeHit.sources` / `RecallResult.scope` exist; markdown node sections end with a `Sources: [name](url), ...` line when sources exist; `GET/POST /api/recall` responses carry `nodes[].sources` and `scope` (`"local" | "constellation"`); the MCP `recall` tool returns the same.
- Lateral inhibition runs inside the engine_v2 step loop (winners = top `max(min_winners, ceil(top_fraction * len(firing)))` by activation; non-winners `*= (1 - strength)`), plumbed from `cfg.recall.inhibition`, with `enabled=False` a bit-for-bit passthrough.
- `constellation_recall(registry, query, *, max_nodes, max_tokens, recency_boost)` merges every wiki (`"{wiki_id}:{note_id}"` ids, meta-DB bridges as `bridge` edges, per-wiki seed merge, cross-wiki snippets/sources), and the route/MCP layer escalates per `scope=auto|local|all` + `cfg.recall.escalation`; invalid scopes are 400 (HTTP) / ValueError (MCP).
- The auto-wiring daemon replays recent `outcome=='success'` queries at `hebbian_lr * replay_lr_factor`, gated by `auto_wiring.replay_enabled`, reporting `replayed` in `WiringSummary`.
- Full suite green after every task: `cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q`.


# Phase 6 — Web UI + Final Polish (Tasks 27–31)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or
> superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Surface everything Phases 1–5 built: a live activity panel fed by `/api/events`, gold
index orbs (master at the origin) in the 3D graph, per-result source chips + scope badge on Recall,
a source-mode cluster creation form + HTTP agent contract card in Settings, and final docs/config
polish with a full green test run.

**Spec:** `docs/superpowers/specs/2026-06-12-cluster-sources-http-librarian-design.md` §7.
**Binding contract:** `/tmp/synapse-plan/INTERFACES.md` (Web section). Never rename anything in it.

**Working dir for every command:** `/Users/huntmm04/projects/synapse` (the git repo root is the home
dir `/Users/huntmm04`; all `git add` pathspecs below are relative to the project dir you run them from,
which git resolves correctly).

**How web tasks are verified (web has NO test runner):**

```bash
cd /Users/huntmm04/projects/synapse/web && npx tsc --noEmit && npm run build
```

> NOTE: `npm run build` is `vite build` only — vite does **not** typecheck. The explicit
> `npx tsc --noEmit` in front is what gives you the "clean tsc" half of the check. Both must pass.

Each task = implement → build green → manual browser check → commit. The dev server is
`cd /Users/huntmm04/projects/synapse/web && npm run dev` → http://localhost:5174 (proxies to the
backend on :8765 — start it with `cd /Users/huntmm04/projects/synapse/server && .venv/bin/synapse --config config.yaml`).

**Line numbers** in Files blocks refer to the files as they exist at the start of Phase 6
(pre-Task-27). Later tasks shift lines — always locate edits by the quoted code, which is exact.

**Server-side shapes this phase consumes (all defined in earlier phases / INTERFACES.md — do not
re-implement them here):**

- `GET /api/events?wiki=&kinds=&since_id=0&limit=100` → `{"events": [...], "last_id": int}`;
  event rows: `{id, ts, wiki_id, kind, actor, subject, line, meta}` (`meta` is served as a parsed
  JSON object — `EventLog.list` deserializes it). Task 27 Steps 1–4 stamp note ids into the
  glow-relevant metas: `note_id` on `note_created`/`note_updated`/`note_deleted`, `note_ids`
  on `task_completed`.
- `GET /api/librarian/help` → `{"task_types": {...}, "auth": {...}, "endpoints": {...}}`.
- `GET /api/librarian/activity` → `{"agents": [...], "active": [...], "recent": [...]}` — the old
  `workers` key is **gone**; `agents` items are
  `{"agent", "wiki_id", "task_type", "task_id", "claimed_at"}`.
- Recall responses: nodes gain `sources: [{ref_id, original_name, source_path, download_url,
  reference_note}]`, response gains `scope: "local" | "constellation"`.
- `POST /api/wikis` SyncSpec accepts `mode: "vault"|"source"`, `include: string[]`, `exclude: string[]`.
- Graph payload: real index notes have `kind: "index"`; in `?wiki=__all__` every node carries
  `wiki` + `note_id`; the wiki `master` exists (reserved, undeletable).

---

### Task 27: Events client + ActivityPanel + event-keyed glow + agents chip

**Files:**
- Modify: `server/synapse/wikis/results.py` (note ids on `note_created`/`note_updated` metas),
  `server/synapse/api/librarian_routes.py` (`note_ids` on the `task_completed` meta),
  `server/synapse/api/routes.py` (note id on the CRUD `_note_event` meta)
- Test: `server/tests/test_results_apply.py`, `server/tests/test_wikis.py`,
  `server/tests/test_api.py` (all appended)
- Modify: `web/src/lib/api.ts:10` (WIKI_EXEMPT), `web/src/lib/api.ts:107-125` (activity types),
  `web/src/lib/api.ts:160-167` (API methods)
- Modify: `web/src/pages/Settings.tsx:336-355` (workers roster → agents roster; forced by the type change)
- Create: `web/src/components/ActivityPanel.tsx`
- Modify: `web/src/pages/Graph.tsx` (full file replacement shown below)
- Web test: none (no web runner) — verify with `npx tsc --noEmit && npm run build`

- [ ] **Step 1: Server first — the glow events must carry note ids (failing tests)**

Spec §5.5: the graph's fire-glow/afterglow keys off the **events feed**, replacing the 20-second
`recent` window heuristic of `/api/librarian/activity`. The graph keys its nodes by **note id**,
so the web can only map an event onto nodes if the event meta names the notes it touched. As of
Phases 2–4 the four glow-relevant emission sites are (exact current code):

`server/synapse/wikis/results.py`, `_apply_summarize` (Phase 2 Task 6 — `_apply_tag` and
`_apply_link` end with the same `_emit` shape, different line text):

```python
    _emit(registry, ctx.id, "note_updated", f"summary written for {note.rel_path}",
          actor=_actor(task), subject=note.rel_path)
```

`server/synapse/wikis/results.py`, `_apply_extract` tail (Phase 2 Task 7):

```python
    rel = str(abs_path.relative_to(root))
    kind_event = "note_updated" if existed else "note_created"
    _emit(registry, ctx.id, kind_event,
          f"file note {'updated' if existed else 'created'}: {rel}",
          actor=_actor(task), subject=rel,
          meta={"ref_id": ref_id.strip(), "concepts": len(created) + len(appended)})
```

`server/synapse/api/librarian_routes.py`, `complete_task` success path (Phase 2 Task 8):

```python
    done = queue.complete(task_id, result=body.result)
    _emit_event(
        request, task["wiki_id"], "task_completed",
        f"{task['task_type']} task completed", actor=actor, subject=task_id,
    )
    return {"task": done, "applied": applied}
```

`server/synapse/api/routes.py`, the `_note_event` helper the note CRUD routes call (Phase 4 —
emits `note_created`/`note_updated`/`note_deleted`):

```python
        verb = kind.split("_", 1)[1]
        reg.events.emit(wiki, kind, f"note {verb}: {rel_path}", subject=rel_path)
```

`subject` is a vault rel-path (note events) or a task id (`task_completed`) — neither is a node
id, and none of the four carries one in `meta`. This step stamps `meta.note_id` onto the note
events and `meta.note_ids` (from the task payload, via the existing `task_note_ids` helper) onto
`task_completed`. Tests first.

Append to `server/tests/test_results_apply.py` (uses that file's existing `env` / `_write_note` /
`_task` helpers; `note_id_for` is already imported at its top):

```python
def test_apply_tag_event_carries_note_id(env):
    nid = _write_note(env.ctx, "glow.md", "# Glow\n\nbody\n")
    apply_result(env.registry, env.ctx,
                 _task("tag", {"note_id": nid, "path": "glow.md"}),
                 {"tags": ["lit"]})
    events = env.registry.events.list(wiki="default", kinds=["note_updated"])
    assert any((e.get("meta") or {}).get("note_id") == nid for e in events)


def test_apply_extract_event_carries_note_id(env):
    payload = {"ref_id": "abc123def456", "note_path": "files/glow.md"}
    apply_result(env.registry, env.ctx, _task("extract", payload),
                 {"title": "t", "body": "b"})
    events = env.registry.events.list(wiki="default", kinds=["note_created"])
    evt = next(e for e in events if e["subject"] == "files/glow.md")
    assert evt["meta"]["note_id"] == note_id_for("files/glow.md")
```

Append to `server/tests/test_wikis.py` (same claim→complete round-trip as
`test_activity_agents_derived_from_claims` earlier in that file — including its `types=tag`
claim filter, because creating a note over the API also enqueues a debounced `enrich_index`
task since Phase 4, and an unfiltered claim would grab that older task first):

```python
def test_task_completed_event_carries_note_ids(client):
    note = client.post(
        "/api/notes", headers=AUTH, json={"path": "glow.md", "content": "# Glow\n\nbody"}
    ).json()
    client.post(
        "/api/librarian/tasks", headers=AUTH,
        json={"task_type": "tag", "payload": {"note_id": note["id"], "path": "glow.md"}},
    )
    t = client.get("/api/librarian/tasks?types=tag&agent=glow", headers=AUTH).json()["task"]
    client.post(f"/api/librarian/complete/{t['id']}", headers=AUTH,
                json={"result": {"tags": ["lit"]}})
    events = client.app.state.registry.events.list(wiki="default", kinds=["task_completed"])
    assert any(
        e["subject"] == t["id"] and (e.get("meta") or {}).get("note_ids") == [note["id"]]
        for e in events
    )
```

Append to `server/tests/test_api.py` (next to Phase 4's
`test_note_crud_emits_events_and_refreshes_index`, which pins the CRUD emissions themselves):

```python
def test_note_crud_event_carries_note_id(client):
    note = client.post(
        "/api/notes", headers=AUTH, json={"path": "glow-crud.md", "content": "# Glow\nBody."}
    ).json()
    feed = client.get("/api/events?kinds=note_created", headers=AUTH).json()["events"]
    assert any((e.get("meta") or {}).get("note_id") == note["id"] for e in feed)
```

- [ ] **Step 2: Run — expect failure**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_results_apply.py tests/test_wikis.py tests/test_api.py -k "carries_note_id" -v
```

Expected: 4 FAILED —
- `test_apply_tag_event_carries_note_id` → `AssertionError` (the tag emission has no meta)
- `test_apply_extract_event_carries_note_id` → `KeyError: 'note_id'` (extract meta only has `ref_id`/`concepts`)
- `test_task_completed_event_carries_note_ids` → `AssertionError` (the completed emission has no meta)
- `test_note_crud_event_carries_note_id` → `AssertionError` (the CRUD emission has no meta)

- [ ] **Step 3: Implement — stamp note ids on every glow emission**

3a. `server/synapse/wikis/results.py`, `_apply_summarize`. Before:
```python
    _emit(registry, ctx.id, "note_updated", f"summary written for {note.rel_path}",
          actor=_actor(task), subject=note.rel_path)
```
After:
```python
    _emit(registry, ctx.id, "note_updated", f"summary written for {note.rel_path}",
          actor=_actor(task), subject=note.rel_path, meta={"note_id": note.id})
```

3b. `_apply_tag`. Before:
```python
    _emit(registry, ctx.id, "note_updated", f"tags updated for {note.rel_path}",
          actor=_actor(task), subject=note.rel_path)
```
After:
```python
    _emit(registry, ctx.id, "note_updated", f"tags updated for {note.rel_path}",
          actor=_actor(task), subject=note.rel_path, meta={"note_id": note.id})
```

3c. `_apply_link`. Before:
```python
    _emit(registry, ctx.id, "note_updated", f"related links added to {note.rel_path}",
          actor=_actor(task), subject=note.rel_path)
```
After:
```python
    _emit(registry, ctx.id, "note_updated", f"related links added to {note.rel_path}",
          actor=_actor(task), subject=note.rel_path, meta={"note_id": note.id})
```

3d. `_apply_extract` tail (`note_id_for` is already imported in results.py since Phase 2 Task 7).
Before:
```python
    _emit(registry, ctx.id, kind_event,
          f"file note {'updated' if existed else 'created'}: {rel}",
          actor=_actor(task), subject=rel,
          meta={"ref_id": ref_id.strip(), "concepts": len(created) + len(appended)})
```
After:
```python
    _emit(registry, ctx.id, kind_event,
          f"file note {'updated' if existed else 'created'}: {rel}",
          actor=_actor(task), subject=rel,
          meta={"ref_id": ref_id.strip(), "note_id": note_id_for(rel),
                "concepts": len(created) + len(appended)})
```

3e. `server/synapse/api/librarian_routes.py` — import line. Before:
```python
from ..wikis.librarian import requeue_extract
```
After:
```python
from ..wikis.librarian import requeue_extract, task_note_ids
```
…and the `complete_task` success emission. Before:
```python
    done = queue.complete(task_id, result=body.result)
    _emit_event(
        request, task["wiki_id"], "task_completed",
        f"{task['task_type']} task completed", actor=actor, subject=task_id,
    )
    return {"task": done, "applied": applied}
```
After:
```python
    done = queue.complete(task_id, result=body.result)
    _emit_event(
        request, task["wiki_id"], "task_completed",
        f"{task['task_type']} task completed", actor=actor, subject=task_id,
        meta={"note_ids": task_note_ids(task)},
    )
    return {"task": done, "applied": applied}
```

3f. `server/synapse/api/routes.py` — inside the `_note_event` helper (`note_id_for` is already
module-level in routes.py). Before:
```python
        verb = kind.split("_", 1)[1]
        reg.events.emit(wiki, kind, f"note {verb}: {rel_path}", subject=rel_path)
```
After:
```python
        verb = kind.split("_", 1)[1]
        reg.events.emit(wiki, kind, f"note {verb}: {rel_path}", subject=rel_path,
                        meta={"note_id": note_id_for(rel_path)})
```

- [ ] **Step 4: Run — expect PASS; full suite; commit the server half**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest tests/test_results_apply.py tests/test_wikis.py tests/test_api.py -k "carries_note_id" -v
```

Expected: 4 passed. Then the full suite (nothing else asserts on these metas — Phase 4's CRUD
event test only checks `subject`):

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest -q
cd /Users/huntmm04/projects/synapse && git add \
  server/synapse/wikis/results.py server/synapse/api/librarian_routes.py server/synapse/api/routes.py \
  server/tests/test_results_apply.py server/tests/test_wikis.py server/tests/test_api.py \
  && git commit -m "feat(synapse): glow events carry note ids for the web graph"
```

- [ ] **Step 5: api.ts — exempt `/api/events` from wiki injection**

The activity feed spans every cluster, so the request interceptor must not force the active wiki
onto it (the same reason `/api/wikis`, `/api/bridges`, `/api/librarian` are exempt). The
interceptor logic itself is untouched.

Before (`web/src/lib/api.ts` line 10):
```typescript
const WIKI_EXEMPT = ['/api/wikis', '/api/bridges', '/api/librarian'];
```

After:
```typescript
const WIKI_EXEMPT = ['/api/wikis', '/api/bridges', '/api/librarian', '/api/events'];
```

- [ ] **Step 6: api.ts — replace `workers` with `agents` in the activity types, add events + help types**

Before (`web/src/lib/api.ts` lines 107–125):
```typescript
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

After (deletes `LibrarianWorkerInfo` entirely; adds agent, event and help types):
```typescript
export interface LibrarianAgent {
  agent: string; wiki_id: string; task_type: string; task_id: string; claimed_at: number;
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
  agents: LibrarianAgent[];
  active: LibrarianActiveTask[];
  recent: LibrarianRecentTask[];
}

/* ---------------------------------------------------------------- events */

export type EventKind =
  | 'file_ingested' | 'file_updated' | 'file_removed'
  | 'note_created' | 'note_updated' | 'note_deleted'
  | 'index_updated' | 'task_queued' | 'task_claimed'
  | 'task_completed' | 'task_failed' | 'bridge_created'
  | 'wiki_created' | 'wiki_deleted' | 'sync_started'
  | 'sync_finished' | 'digest_written' | 'curation_written';

export interface SynapseEvent {
  id: number;
  ts: number;                      // unix seconds
  wiki_id: string;
  kind: EventKind | string;        // forward-compatible with new kinds
  actor: string;                   // "server" | "agent:{name}"
  subject?: string | null;
  line: string;
  meta?: Record<string, unknown> | null;
}
export interface EventsResponse { events: SynapseEvent[]; last_id: number; }

export interface LibrarianHelp {
  task_types: Record<string, { payload: Record<string, unknown>; result: Record<string, unknown>; example: Record<string, unknown> }>;
  auth: Record<string, unknown>;
  endpoints: Record<string, string>;
}
```

- [ ] **Step 7: api.ts — add `getEvents` / `getLibrarianHelp` methods (exact INTERFACES.md names)**

Before (`web/src/lib/api.ts` lines 160–167, end of the `API` object):
```typescript
  /* librarian */
  librarianQueue: (wiki: string) =>
    api.get<LibrarianQueue>('/api/librarian/queue', { params: { wiki } }).then((r) => r.data),
  librarianActivity: () =>
    api.get<LibrarianActivity>('/api/librarian/activity').then((r) => r.data),
  createLibrarianTask: (t: { wiki_id?: string; task_type: string; payload: unknown }) =>
    api.post<LibrarianTask>('/api/librarian/tasks', t).then((r) => r.data),
};
```

After:
```typescript
  /* librarian */
  librarianQueue: (wiki: string) =>
    api.get<LibrarianQueue>('/api/librarian/queue', { params: { wiki } }).then((r) => r.data),
  librarianActivity: () =>
    api.get<LibrarianActivity>('/api/librarian/activity').then((r) => r.data),
  createLibrarianTask: (t: { wiki_id?: string; task_type: string; payload: unknown }) =>
    api.post<LibrarianTask>('/api/librarian/tasks', t).then((r) => r.data),
  getLibrarianHelp: () =>
    api.get<LibrarianHelp>('/api/librarian/help').then((r) => r.data),

  /* events */
  getEvents: (params: { wiki?: string; kinds?: string; since_id?: number; limit?: number }) =>
    api.get<EventsResponse>('/api/events', { params }).then((r) => r.data),
};
```

- [ ] **Step 8: Build — verify it FAILS (the type change must break the stale workers UI)**

```bash
cd /Users/huntmm04/projects/synapse/web && npx tsc --noEmit && npm run build
```

Expected failure (this is the "red" — Settings.tsx still reads the deleted key):
```
src/pages/Settings.tsx(336,30): error TS2339: Property 'workers' does not exist on type 'LibrarianActivity'.
src/pages/Settings.tsx(341,21): error TS2339: Property 'workers' does not exist on type 'LibrarianActivity'.
```

- [ ] **Step 9: Settings.tsx — convert the workers roster to an agents roster**

> NOTE: `activity.workers` was only ever read here (the LibrarianCard roster), never in Graph.tsx —
> Graph.tsx derived its chip from `activity.active`. This is the only `workers` consumer in web/src.

Before (`web/src/pages/Settings.tsx` lines 336–355, inside `LibrarianCard`):
```tsx
      {activity && activity.workers.length > 0 && (
        <div style={{ marginTop: 12 }}>
          <div className="mono muted" style={{ fontSize: 10, textTransform: 'uppercase', letterSpacing: '0.1em', marginBottom: 6 }}>
            librarians
          </div>
          {activity.workers.map((w) => (
            <div key={w.wiki_id} className="row" style={{ alignItems: 'center', gap: 8, padding: '4px 0' }}>
              <span style={{
                width: 7, height: 7, borderRadius: '50%', flexShrink: 0,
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

After:
```tsx
      {activity && Array.isArray(activity.agents) && activity.agents.length > 0 && (
        <div style={{ marginTop: 12 }}>
          <div className="mono muted" style={{ fontSize: 10, textTransform: 'uppercase', letterSpacing: '0.1em', marginBottom: 6 }}>
            active agents
          </div>
          {activity.agents.map((a) => (
            <div key={a.task_id} className="row" style={{ alignItems: 'center', gap: 8, padding: '4px 0' }}>
              <span style={{
                width: 7, height: 7, borderRadius: '50%', flexShrink: 0,
                background: 'var(--gold)', boxShadow: '0 0 8px var(--gold)',
              }} />
              <span className="mono" style={{ fontSize: 12 }}>{a.agent}</span>
              <span className="mono muted" style={{ fontSize: 11 }}>
                {a.task_type}… · {a.wiki_id} · {timeAgo(a.claimed_at)}
              </span>
            </div>
          ))}
        </div>
      )}
```

(`timeAgo` is already imported in Settings.tsx line 7.)

- [ ] **Step 10: Create `web/src/components/ActivityPanel.tsx` (FULL file)**

```tsx
import { useEffect, useRef, useState, type CSSProperties } from 'react';
import { API, type SynapseEvent, type Wiki } from '../lib/api';
import { timeAgo } from '../lib/time';

const COLLAPSE_KEY = 'synapse_activity_collapsed';
const MAX_FEED = 300; // ring buffer — old entries fall off the top

/** kind → filter-chip group */
const KIND_GROUPS: Record<string, string[]> = {
  files: ['file_ingested', 'file_updated', 'file_removed'],
  notes: ['note_created', 'note_updated', 'note_deleted'],
  tasks: ['task_queued', 'task_claimed', 'task_completed', 'task_failed'],
  sync: ['sync_started', 'sync_finished'],
  curation: ['index_updated', 'bridge_created', 'wiki_created', 'wiki_deleted', 'digest_written', 'curation_written'],
};

/** Verb colors, matching the palette in index.css:
 *  ingested/created/queued → teal, removed/deleted/failed → coral (--bad),
 *  updated/claimed → amber (--gold), completed/finished/written → green (--ok). */
function kindColor(kind: string): string {
  if (/(ingested|created|queued|started)$/.test(kind)) return 'var(--teal)';
  if (/(removed|deleted|failed)$/.test(kind)) return 'var(--bad)';
  if (/(updated|claimed)$/.test(kind)) return 'var(--gold)';
  if (/(completed|finished|written)$/.test(kind)) return 'var(--ok)';
  return 'var(--muted)';
}

function chipStyle(on: boolean): CSSProperties {
  return {
    fontFamily: 'var(--font-mono)',
    fontSize: 10,
    letterSpacing: '0.05em',
    padding: '2px 8px',
    borderRadius: 999,
    cursor: 'pointer',
    border: `1px solid ${on ? 'var(--gold)' : 'var(--border)'}`,
    background: on ? 'rgba(212, 168, 67, 0.12)' : 'transparent',
    color: on ? 'var(--gold)' : 'var(--muted)',
  };
}

function getCollapsed(): boolean {
  try {
    return localStorage.getItem(COLLAPSE_KEY) === '1';
  } catch {
    return false;
  }
}

/** Right-side live feed of /api/events on the Graph page.
 *  2s cursor poll (since_id kept in a ref), client-side wiki/kind filtering so the
 *  cursor stays monotonic no matter which chips are active. This is the app's ONLY
 *  /api/events poller: each batch of new events is also lifted to the parent via
 *  `onEvents`, where GraphPage keys the fire-glow/afterglow off it (spec §5.5). */
export default function ActivityPanel({
  wikis,
  onEvents,
}: {
  wikis?: Wiki[];
  /** called once per poll tick with the NEW events only (cursor-deduped, all wikis) */
  onEvents?: (batch: SynapseEvent[]) => void;
}) {
  const [events, setEvents] = useState<SynapseEvent[]>([]);
  const [wikiFilter, setWikiFilter] = useState<string | null>(null);
  const [kindFilter, setKindFilter] = useState<string | null>(null);
  const [collapsed, setCollapsed] = useState<boolean>(getCollapsed);
  const lastId = useRef(0);            // cursor: highest event id we have seen
  const feedRef = useRef<HTMLDivElement>(null);
  const hoverRef = useRef(false);      // pause autoscroll while the pointer is in the feed
  const onEventsRef = useRef(onEvents); // the poll effect mounts once — always call the latest
  onEventsRef.current = onEvents;

  /* ---- 2s cursor poll: only fetch what we have not seen yet */
  useEffect(() => {
    let alive = true;
    const tick = async () => {
      try {
        const r = await API.getEvents({ since_id: lastId.current, limit: 200 });
        // guard: a mid-deploy backend can answer with the SPA fallback (an HTML string)
        if (!alive || !r || !Array.isArray(r.events)) return;
        for (const e of r.events) if (typeof e.id === 'number' && e.id > lastId.current) lastId.current = e.id;
        if (typeof r.last_id === 'number' && r.last_id > lastId.current) lastId.current = r.last_id;
        if (r.events.length > 0) {
          setEvents((prev) => [...prev, ...r.events].slice(-MAX_FEED));
          onEventsRef.current?.(r.events);
        }
      } catch {
        /* server unreachable / restarting — try again on the next tick */
      }
    };
    tick();
    const t = window.setInterval(tick, 2000);
    return () => { alive = false; window.clearInterval(t); };
  }, []);

  const visible = events.filter(
    (e) =>
      (!wikiFilter || e.wiki_id === wikiFilter) &&
      (!kindFilter || (KIND_GROUPS[kindFilter] || []).includes(e.kind)),
  );

  /* ---- autoscroll to the newest entry unless the user is reading (hover pauses) */
  useEffect(() => {
    const el = feedRef.current;
    if (el && !hoverRef.current) el.scrollTop = el.scrollHeight;
  }, [visible.length, collapsed]);

  function toggle() {
    setCollapsed((c) => {
      const next = !c;
      try { localStorage.setItem(COLLAPSE_KEY, next ? '1' : '0'); } catch { /* private mode */ }
      return next;
    });
  }

  if (collapsed) {
    return (
      <aside
        className="card"
        style={{ width: 34, flexShrink: 0, display: 'flex', flexDirection: 'column', alignItems: 'center', padding: '10px 4px', gap: 10 }}
      >
        <button
          onClick={toggle}
          title="expand activity"
          aria-label="expand activity panel"
          style={{ background: 'transparent', border: 0, color: 'var(--gold)', cursor: 'pointer', fontSize: 13, padding: 2 }}
        >
          ◂
        </button>
        <span
          className="mono muted"
          style={{ writingMode: 'vertical-rl', fontSize: 10, letterSpacing: '0.18em', textTransform: 'uppercase' }}
        >
          activity
        </span>
      </aside>
    );
  }

  return (
    <aside
      className="card"
      style={{ width: 300, flexShrink: 0, display: 'flex', flexDirection: 'column', minHeight: 0, padding: 14, gap: 10 }}
    >
      <div className="row" style={{ alignItems: 'center', justifyContent: 'space-between' }}>
        <h3 style={{ margin: 0 }}>Activity</h3>
        <button
          onClick={toggle}
          title="collapse activity"
          aria-label="collapse activity panel"
          style={{ background: 'transparent', border: 0, color: 'var(--muted)', cursor: 'pointer', fontSize: 13, padding: 2 }}
        >
          ▸
        </button>
      </div>

      {/* filter chips — cluster */}
      <div className="row" style={{ flexWrap: 'wrap', gap: 4 }}>
        <button style={chipStyle(wikiFilter === null)} onClick={() => setWikiFilter(null)}>all clusters</button>
        {wikis?.map((w) => (
          <button
            key={w.id}
            style={chipStyle(wikiFilter === w.id)}
            onClick={() => setWikiFilter(wikiFilter === w.id ? null : w.id)}
          >
            {w.id}
          </button>
        ))}
      </div>

      {/* filter chips — kind group */}
      <div className="row" style={{ flexWrap: 'wrap', gap: 4 }}>
        <button style={chipStyle(kindFilter === null)} onClick={() => setKindFilter(null)}>all kinds</button>
        {Object.keys(KIND_GROUPS).map((g) => (
          <button
            key={g}
            style={chipStyle(kindFilter === g)}
            onClick={() => setKindFilter(kindFilter === g ? null : g)}
          >
            {g}
          </button>
        ))}
      </div>

      {/* the feed */}
      <div
        ref={feedRef}
        onMouseEnter={() => { hoverRef.current = true; }}
        onMouseLeave={() => { hoverRef.current = false; }}
        style={{ flex: 1, minHeight: 0, overflowY: 'auto', paddingRight: 4 }}
      >
        {visible.length === 0 && (
          <div className="muted" style={{ fontSize: 12, padding: '12px 0' }}>
            Nothing yet — events appear here as the constellation works.
          </div>
        )}
        {visible.map((e) => (
          <div key={e.id} style={{ padding: '6px 0', borderBottom: '1px solid var(--border)' }}>
            <div className="row" style={{ alignItems: 'baseline', gap: 6 }}>
              <span
                className="mono"
                style={{ fontSize: 10, letterSpacing: '0.06em', textTransform: 'uppercase', color: kindColor(e.kind), flexShrink: 0 }}
              >
                {e.kind.replace(/_/g, ' ')}
              </span>
              <span className="mono muted" style={{ fontSize: 10, marginLeft: 'auto', flexShrink: 0 }}>
                {timeAgo(e.ts)}
              </span>
            </div>
            <div style={{ fontSize: 12, lineHeight: 1.45, overflowWrap: 'anywhere' }}>{e.line}</div>
            <div className="mono muted" style={{ fontSize: 10 }}>
              {e.wiki_id}
              {e.actor && e.actor !== 'server' ? ` · ${e.actor}` : ''}
            </div>
          </div>
        ))}
      </div>
    </aside>
  );
}
```

- [ ] **Step 11: Replace `web/src/pages/Graph.tsx` (FULL file)**

What changes vs the current file (everything else is preserved verbatim):
1. **The afterglow keys off the events feed, not `activity.recent` (spec §5.5).** Data flow:
   `<ActivityPanel onEvents={…}>` lifts each freshly-polled batch up → `GraphPage` folds the note
   ids stamped on `task_completed` (`meta.note_ids`) / `note_created` / `note_updated`
   (`meta.note_id`) events — the Steps 1–4 server contract — into a `glow` state keyed
   `"{wiki}|{note}"` with the client-clock time we first saw each one → a `recent` memo re-keys
   that for the current scope and feeds `SynapseGraph3D`'s existing `librarianRecent` prop
   (unchanged component). `deriveActivity` accordingly loses its `recent`/`seen` afterglow
   machinery; the "currently working" emphasis (`librarianFocus`) still comes from the agents'
   claimed tasks in `activity.active`, exactly as before.
2. `deriveActivity` also loses its `chip` output and `wikis` parameter (the old chip text
   `librarian summarizing in ${wName}` came from `activity.active`); the header chip is now
   "N agents working", counted from the **new** `activity.agents` key.
3. `VERBS` gains the new task types so cluster status lines stay meaningful.
4. The stage becomes a flex **row**: graph (flex 1) + `<ActivityPanel/>` (300px / 34px collapsed).

```tsx
import { useCallback, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { API, type LibrarianActivity, type SynapseEvent } from '../lib/api';
import { useWiki } from '../lib/wiki';
import SynapseGraph3D from '../components/SynapseGraph3D';
import ActivityPanel from '../components/ActivityPanel';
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
  ingest: 'ingesting', digest: 'digesting', extract: 'extracting',
  enrich_index: 'enriching', bridge: 'bridging', curate: 'curating',
};

/* ------------------------------------------------ event-keyed afterglow */

/** Event kinds whose notes get the gold afterglow (spec §5.5). */
const GLOW_KINDS = new Set(['task_completed', 'note_created', 'note_updated']);
/** Entries outlive the 8s color fade inside SynapseGraph3D, then drop. */
const GLOW_MS = 9000;

/** Note ids touched by one event — straight from the server-stamped meta
 *  (`note_id` on note events, `note_ids` on task_completed; Steps 1–4). */
function glowNoteIds(e: SynapseEvent): string[] {
  if (!GLOW_KINDS.has(e.kind)) return [];
  const meta = (e.meta || {}) as { note_id?: unknown; note_ids?: unknown };
  const ids: string[] = [];
  if (Array.isArray(meta.note_ids)) {
    for (const x of meta.note_ids) if (typeof x === 'string') ids.push(x);
  }
  if (typeof meta.note_id === 'string') ids.push(meta.note_id);
  return ids;
}

/** Map the agents' claimed tasks onto scene node ids + per-cluster status lines.
 *  (The afterglow is event-driven — see the `glow` state in GraphPage.) */
function deriveActivity(
  activity: LibrarianActivity | undefined,
  constellation: boolean,
  wiki: string,
) {
  const focus: Record<string, number> = {};
  const statusByWiki: Record<string, string> = {};
  // guard: a mid-deploy backend can answer with the SPA fallback (an HTML string)
  if (!activity || !Array.isArray(activity.active)) {
    return { focus, statusByWiki };
  }
  const toNode = (w: string, n: string) => (constellation ? `${w}:${n}` : n);
  for (const t of activity.active) {
    statusByWiki[t.wiki_id] = `${VERBS[t.task_type] || t.task_type}…`;
    if (!constellation && t.wiki_id !== wiki) continue;
    for (const nid of t.note_ids) focus[toNode(t.wiki_id, nid)] = t.claimed_at;
  }
  return { focus, statusByWiki };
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

  /* ---- afterglow state: "{wiki}|{note}" → when WE first saw the event.
     ActivityPanel owns the app's single /api/events poll and lifts each new
     batch up here; stamping the client clock (not e.ts) keeps the 8s fade in
     SynapseGraph3D immune to server clock skew, like the old seen-map did. */
  const [glow, setGlow] = useState<Record<string, number>>({});
  const handleEvents = useCallback((batch: SynapseEvent[]) => {
    const now = Date.now();
    setGlow((prev) => {
      const next: Record<string, number> = {};
      let changed = false;
      for (const [key, t0] of Object.entries(prev)) {
        if (now - t0 <= GLOW_MS) next[key] = t0;
        else changed = true; // expired — fell out of the fade window
      }
      for (const e of batch) {
        for (const nid of glowNoteIds(e)) {
          const key = `${e.wiki_id}|${nid}`;
          if (next[key] === undefined) {
            next[key] = now;
            changed = true;
          }
        }
      }
      return changed ? next : prev;
    });
  }, []);

  const { focus, statusByWiki } = useMemo(
    () => deriveActivity(activity, constellation, wiki),
    [activity, constellation, wiki],
  );

  // event-keyed afterglow → node ids for the current scope
  const recent = useMemo(() => {
    const m: Record<string, number> = {};
    for (const [key, t0] of Object.entries(glow)) {
      const cut = key.indexOf('|');
      const w = key.slice(0, cut);
      const nid = key.slice(cut + 1);
      if (constellation) m[`${w}:${nid}`] = t0;
      else if (w === wiki) m[nid] = t0;
    }
    return m;
  }, [glow, constellation, wiki]);

  // header chip: how many distinct agents hold a claimed task right now
  const agentCount = activity && Array.isArray(activity.agents)
    ? new Set(activity.agents.map((a) => a.agent)).size
    : 0;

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
          {agentCount > 0 && (
            <span className="librarian-chip" title="agents holding claimed librarian tasks">
              <i className="pulse-dot" /> {agentCount} agent{agentCount === 1 ? '' : 's'} working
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
                <span><i className="dot" style={{ background: '#ffffff', boxShadow: '0 0 8px #ffd96e' }} /> assembly</span>
              </>
            ) : (
              <>
                <span><i className="dot" style={{ background: '#c9d0d8', boxShadow: '0 0 0 1.5px #7a8290' }} /> neuron</span>
                <span><i className="dot" style={{ background: '#9b7fd4', boxShadow: '0 0 0 1.5px #7b62b0', borderRadius: 3 }} /> reference</span>
                <span><i className="bar" style={{ borderColor: '#3a4452' }} /> link</span>
                <span><i className="bar" style={{ borderColor: '#3dbaaa', borderTopStyle: 'dashed' }} /> tag</span>
                <span><i className="bar" style={{ borderColor: '#6a7a5a' }} /> semantic</span>
                <span><i className="bar" style={{ borderColor: '#d4a843', borderTopWidth: 3 }} /> learned</span>
                <span><i className="dot" style={{ background: '#ffffff', boxShadow: '0 0 8px #ffd96e' }} /> index</span>
              </>
            )}
          </div>
        </div>
      </div>
      <div className="row" style={{ flex: 1, minHeight: 0, gap: 16, alignItems: 'stretch' }}>
        {isLoading || !data ? (
          <div className="rise graph-stage" style={{ flex: 1, minWidth: 0, minHeight: 0, animationDelay: '0.15s' }}>
            <GraphSkeleton label={constellation ? 'charting the constellation…' : 'calibrating the instrument…'} />
          </div>
        ) : (
          <div className="rise graph-stage" style={{ flex: 1, minWidth: 0, minHeight: 0, animationDelay: '0.25s' }}>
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
        <ActivityPanel wikis={wikis} onEvents={handleEvents} />
      </div>
    </div>
  );
}
```

- [ ] **Step 12: Build — verify it PASSES**

```bash
cd /Users/huntmm04/projects/synapse/web && npx tsc --noEmit && npm run build
```

Expected: no tsc output (exit 0), then `vite v5… ✓ built in …s` with `dist/` emitted.

- [ ] **Step 13: Manual check (dev server on :5174, backend on :8765)**

- `/graph` shows the right-side Activity panel (~300px). Create a note on the Notes page → a
  teal `note created` line appears within 2s without reloading.
- Click a wiki chip and a kind chip — the feed filters; clicking the same chip again clears it.
- Hover the feed → autoscroll pauses; move the pointer out → it snaps to the bottom on the next event.
- Collapse with `▸` → thin 34px strip; reload the page → it stays collapsed (localStorage).
- Queue a tag task for the note you just created (id from `GET /api/notes`), then claim it —
  the `types=tag` filter dodges the `enrich_index` task the note creation auto-enqueued:
  ```bash
  curl -X POST -H "Authorization: Bearer <token>" -H 'Content-Type: application/json' \
    -d '{"task_type": "tag", "payload": {"note_id": "<note-id>", "path": "<note>.md"}}' \
    'http://localhost:8765/api/librarian/tasks'
  curl -H "Authorization: Bearer <token>" 'http://localhost:8765/api/librarian/tasks?types=tag&agent=tester'
  ```
  → the header shows `1 agent working` within 2s; the claimed note pulses warm in the graph
  (`librarianFocus` — still driven by the claimed tasks in `activity.active`); Settings →
  Librarian shows `tester` under "active agents".
- Complete it: `curl -X POST -H "Authorization: Bearer <token>" -H 'Content-Type: application/json' -d '{"result": {"tags": ["seen"]}}' 'http://localhost:8765/api/librarian/complete/<task_id>'`
  → a green `task completed` line lands in the feed AND the same note flashes gold, fading out
  over ~8s. That afterglow is keyed off the event's `meta.note_ids` (Steps 1–4) — block the
  `/api/librarian/activity` poll in devtools if you want proof it no longer rides the 20s
  `recent` window.
- First open may backfill older history before tailing live — expected (cursor starts at 0).

- [ ] **Step 14: Commit**

```bash
cd /Users/huntmm04/projects/synapse && \
git add web/src/lib/api.ts web/src/components/ActivityPanel.tsx web/src/pages/Graph.tsx web/src/pages/Settings.tsx && \
git commit -m "feat(synapse-web): live activity panel, event-keyed glow, agents chip"
```

---

### Task 28: Index orbs — gold breathing centers, master at the origin, click-through

**Files:**
- Modify: `web/src/components/SynapseGraph3D.tsx:32-33` (exported types), `:36-79` (buildLayout),
  `:223-241` (GraphScene props), `:258` (clusteredMode), `:513-519` (node sizing),
  `:819-872` (pinned card), `:957-1005` (export props + pass-through)
- Modify: `web/src/pages/Graph.tsx` (clusterMeta memo, props, handleSelect — post-Task-27 file)
- Test: none — verify with `npx tsc --noEmit && npm run build`

Background — the styling we extend already keys off `kind === 'index'` (it was built for the
synthetic `__index__` anchor, and real index notes from Phase 4 arrive with the same kind). The
**color** (gold breathing, `SynapseGraph3D.tsx` lines 535–537):

```typescript
      if (isIndex) {
        dummyColor.copy(C.center).lerp(C.gold, 0.35 + 0.15 * Math.sin(time * 1.5));
      } else if (isFired) {
```

…and the **halo ring** (existing halo system, lines 590–595):

```typescript
        if (isIndex) {
          const ringS = baseS * (1.6 + 0.2 * Math.sin(time * 2));
          halo.scale.set(ringS, ringS, ringS);
          haloMat.opacity = 0.45 + 0.15 * Math.sin(time * 2);
          halo.visible = true;
        } else if (isFired) {
```

…need **no change** — every real index note gets the gold breathing orb + ring for free. What we
change: layout (index orbs anchor cluster centers; master at origin; master cluster off the ring),
size differentiation, the pinned card content, and navigation.

- [ ] **Step 1: Export a `ClusterMetaEntry` type**

Before (`web/src/components/SynapseGraph3D.tsx` lines 32–33):
```typescript
export interface ClusterPlacement { id: string; center: THREE.Vector3; radius: number; count: number }
export interface GraphLayout { pos: Record<string, THREE.Vector3>; clusters: ClusterPlacement[]; sceneRadius: number }
```

After:
```typescript
export interface ClusterPlacement { id: string; center: THREE.Vector3; radius: number; count: number }
export interface GraphLayout { pos: Record<string, THREE.Vector3>; clusters: ClusterPlacement[]; sceneRadius: number }

/** Per-wiki metadata for nameplates + the pinned index-orb card. */
export interface ClusterMetaEntry {
  name: string;
  color: string;
  status?: string;
  notes?: number;
  synapses?: number;
  sync?: string;  // e.g. "git · ok", "none"
}
```

- [ ] **Step 2: buildLayout — index orbs anchor centers; master excluded from the ring**

Replace the whole `buildLayout` function (lines 35–79). Before:
```typescript
// Constellation mode: every wiki gets its own fibonacci sphere on a ring.
function buildLayout(data: GraphData, clustered: boolean): GraphLayout {
  if (!clustered) {
    const pos = fibonacciSphere(data.nodes, 22);
    if (data.nodes.some((n) => n.id === '__index__')) {
      pos['__index__'] = new THREE.Vector3(0, 0, 0);
    }
    return { pos, clusters: [], sceneRadius: 22 };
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
  if (data.nodes.some((n) => n.id === '__index__')) {
    pos['__index__'] = new THREE.Vector3(0, 0, 0);
  }
  return { pos, clusters, sceneRadius: ringR + maxR };
}
```

After:
```typescript
// Constellation mode: every wiki gets its own fibonacci sphere on a ring.
// The master cluster never takes a ring slot — it IS the center.
function buildLayout(data: GraphData, clustered: boolean): GraphLayout {
  if (!clustered) {
    const pos = fibonacciSphere(data.nodes, 22);
    // the cluster's real index note (and the legacy synthetic anchor) sit at the center
    for (const n of data.nodes) {
      if (n.kind === 'index' || n.id === '__index__') pos[n.id] = new THREE.Vector3(0, 0, 0);
    }
    return { pos, clusters: [], sceneRadius: 22 };
  }
  const groups = new Map<string, GraphNode[]>();
  for (const n of data.nodes) {
    const gid = n.wiki || 'default';
    const arr = groups.get(gid);
    if (arr) arr.push(n);
    else groups.set(gid, [n]);
  }
  const master = groups.get('master');
  groups.delete('master');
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
    // the cluster's index note anchors its center
    for (const n of ns) {
      if (n.kind === 'index') pos[n.id] = center.clone();
    }
    clusters.push({ id: gid, center, radius: radii.get(gid)!, count: ns.length });
    gi += 1;
  });
  let masterR = 0;
  if (master && master.length > 0) {
    masterR = Math.min(10, 3 + Math.sqrt(master.length) * 1.4);
    const sub = fibonacciSphere(master, masterR);
    for (const n of master) pos[n.id] = sub[n.id];
    // the master index sits exactly at the origin — the constellation center
    for (const n of master) {
      if (n.kind === 'index') pos[n.id] = new THREE.Vector3(0, 0, 0);
    }
    clusters.push({ id: 'master', center: new THREE.Vector3(0, 0, 0), radius: masterR, count: master.length });
  }
  if (data.nodes.some((n) => n.id === '__index__')) {
    pos['__index__'] = new THREE.Vector3(0, 0, 0); // legacy synthetic anchor
  }
  return { pos, clusters, sceneRadius: Math.max(ringR + maxR, masterR) };
}
```

- [ ] **Step 3: GraphScene props — `ClusterMetaEntry` + `currentWiki`**

Before (lines 223–241):
```typescript
function GraphScene({
  data,
  layout,
  activations,
  onSelect,
  wikiColors,
  clusterMeta,
  librarianFocus,
  librarianRecent,
}: {
  data: GraphData;
  layout: GraphLayout;
  activations?: Record<string, number>;
  onSelect?: (id: string) => void;
  wikiColors?: Record<string, string>;
  clusterMeta?: Record<string, { name: string; color: string; status?: string }>;
  librarianFocus?: Record<string, number>;
  librarianRecent?: Record<string, number>;
}) {
```

After:
```typescript
function GraphScene({
  data,
  layout,
  activations,
  onSelect,
  wikiColors,
  clusterMeta,
  currentWiki,
  librarianFocus,
  librarianRecent,
}: {
  data: GraphData;
  layout: GraphLayout;
  activations?: Record<string, number>;
  onSelect?: (id: string) => void;
  wikiColors?: Record<string, string>;
  clusterMeta?: Record<string, ClusterMetaEntry>;
  currentWiki?: string;
  librarianFocus?: Record<string, number>;
  librarianRecent?: Record<string, number>;
}) {
```

- [ ] **Step 4: derive `clusteredMode` once in GraphScene**

Before (line 258):
```typescript
  const pos = layout.pos;
```

After:
```typescript
  const pos = layout.pos;
  const clusteredMode = layout.clusters.length > 0;
```

- [ ] **Step 5: size differentiation — master index dominates, cluster indexes anchor**

Before (inside the `useFrame` node loop, lines 513–519):
```typescript
    for (let i = 0; i < N; i++) {
      const n = data.nodes[i];
      const isIndex = n.kind === 'index';
      const a = act[i];
      const isFired = firing && a > 0;
      const isHi = hovered === n.id || pinned === n.id;
      const baseS = isIndex ? 2.5 : 0.14 + Math.min(0.18, Math.log2(2 + n.degree) * 0.06);
```

After:
```typescript
    for (let i = 0; i < N; i++) {
      const n = data.nodes[i];
      const isIndex = n.kind === 'index';
      const a = act[i];
      const isFired = firing && a > 0;
      const isHi = hovered === n.id || pinned === n.id;
      // index orbs: master dominates the origin; cluster indexes anchor their centers;
      // the single-cluster view keeps the original 2.5 orb.
      const isMasterIndex = isIndex && (n.wiki === 'master' || n.id === '__index__');
      const baseS = isIndex
        ? (clusteredMode ? (isMasterIndex ? 3.2 : 1.5) : 2.5)
        : 0.14 + Math.min(0.18, Math.log2(2 + n.degree) * 0.06);
```

(The breathing color at lines 535–537 and the breathing halo at lines 590–595, both quoted above,
stay byte-identical — they already scale off `baseS`.)

- [ ] **Step 6: pinned card — counts + sync state for index orbs, `open index ↗`, reserved z-index**

Before (lines 819–872, the pinned tooltip):
```tsx
      {pinnedNode && pos[pinnedNode.id] && (
        <Html position={pos[pinnedNode.id]} style={{ pointerEvents: 'none' }} zIndexRange={[40, 10]}>
          <div style={{ transform: 'translate(16px, -50%)' }}>
            <div style={cardStyle}>
              <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 8 }}>
                <div style={cardTitleStyle}>{pinnedNode.label || pinnedNode.id}</div>
                <button
                  style={cardCloseStyle}
                  onClick={() => setPinned(null)}
                  aria-label="Close"
                  title="Close (Esc)"
                >
                  ×
                </button>
              </div>
              {pinnedNode.kind === 'index' ? (
                <>
                  <div style={cardMetaStyle}>
                    {refsInGraph.length} file{refsInGraph.length === 1 ? '' : 's'} in cluster
                  </div>
                  <div style={{ marginTop: 8, maxHeight: 160, overflowY: 'auto' }}>
                    {refsInGraph.map((r) => (
                      <div
                        key={r.id}
                        style={{
                          padding: '3px 0',
                          fontSize: 12,
                          color: '#c9d0d8',
                          cursor: 'pointer',
                          borderBottom: '1px solid rgba(255,255,255,0.06)',
                        }}
                        onClick={() => onSelect?.(r.id)}
                      >
                        {r.label || r.id}
                      </div>
                    ))}
                  </div>
                </>
              ) : (
                <>
                  <div style={cardMetaStyle}>
                    {pinnedNode.kind} · {pinnedNode.degree} link{pinnedNode.degree === 1 ? '' : 's'}
                  </div>
                  {onSelect && (
                    <button style={cardOpenStyle} onClick={() => onSelect(pinnedNode.id)}>
                      open ↗
                    </button>
                  )}
                </>
              )}
            </div>
          </div>
        </Html>
      )}
```

After (index cards get counts + sync state from `clusterMeta`, a file list scoped to the orb's own
wiki, an open button for real index notes, and the reserved `[50, 15]` z-band above cluster labels):
```tsx
      {pinnedNode && pos[pinnedNode.id] && (
        <Html
          position={pos[pinnedNode.id]}
          style={{ pointerEvents: 'none' }}
          zIndexRange={pinnedNode.kind === 'index' ? [50, 15] : [40, 10]}
        >
          <div style={{ transform: 'translate(16px, -50%)' }}>
            <div style={cardStyle}>
              <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 8 }}>
                <div style={cardTitleStyle}>{pinnedNode.label || pinnedNode.id}</div>
                <button
                  style={cardCloseStyle}
                  onClick={() => setPinned(null)}
                  aria-label="Close"
                  title="Close (Esc)"
                >
                  ×
                </button>
              </div>
              {pinnedNode.kind === 'index' ? (
                (() => {
                  const wm = clusterMeta?.[pinnedNode.wiki || currentWiki || ''];
                  const clusterRefs = refsInGraph.filter((r) => !pinnedNode.wiki || r.wiki === pinnedNode.wiki);
                  return (
                    <>
                      <div style={cardMetaStyle}>
                        {wm
                          ? `${wm.notes ?? 0} neurons · ${wm.synapses ?? 0} synapses · sync ${wm.sync || 'none'}`
                          : `${clusterRefs.length} file${clusterRefs.length === 1 ? '' : 's'} in cluster`}
                      </div>
                      <div style={{ marginTop: 8, maxHeight: 160, overflowY: 'auto' }}>
                        {clusterRefs.map((r) => (
                          <div
                            key={r.id}
                            style={{
                              padding: '3px 0',
                              fontSize: 12,
                              color: '#c9d0d8',
                              cursor: 'pointer',
                              borderBottom: '1px solid rgba(255,255,255,0.06)',
                            }}
                            onClick={() => onSelect?.(r.id)}
                          >
                            {r.label || r.id}
                          </div>
                        ))}
                      </div>
                      {onSelect && pinnedNode.id !== '__index__' && (
                        <button style={cardOpenStyle} onClick={() => onSelect(pinnedNode.id)}>
                          open index ↗
                        </button>
                      )}
                    </>
                  );
                })()
              ) : (
                <>
                  <div style={cardMetaStyle}>
                    {pinnedNode.kind} · {pinnedNode.degree} link{pinnedNode.degree === 1 ? '' : 's'}
                  </div>
                  {onSelect && (
                    <button style={cardOpenStyle} onClick={() => onSelect(pinnedNode.id)}>
                      open ↗
                    </button>
                  )}
                </>
              )}
            </div>
          </div>
        </Html>
      )}
```

- [ ] **Step 7: export props — accept + forward `ClusterMetaEntry`/`currentWiki`**

Before (lines 957–1005, the default export — props segment and the `<GraphScene …/>` call):
```tsx
export default function SynapseGraph3D({
  data,
  activations,
  onSelect,
  clustered = false,
  wikiColors,
  clusterMeta,
  librarianFocus,
  librarianRecent,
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
```
and further down:
```tsx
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
```

After:
```tsx
export default function SynapseGraph3D({
  data,
  activations,
  onSelect,
  clustered = false,
  wikiColors,
  clusterMeta,
  currentWiki,
  librarianFocus,
  librarianRecent,
}: {
  data: GraphData;
  activations?: Record<string, number>;
  onSelect?: (id: string) => void;
  clustered?: boolean;
  wikiColors?: Record<string, string>;
  clusterMeta?: Record<string, ClusterMetaEntry>;
  currentWiki?: string;
  librarianFocus?: Record<string, number>;
  librarianRecent?: Record<string, number>;
}) {
```
and:
```tsx
          <GraphScene
            data={data}
            layout={layout}
            activations={activations}
            onSelect={onSelect}
            wikiColors={wikiColors}
            clusterMeta={clusterMeta}
            currentWiki={currentWiki}
            librarianFocus={librarianFocus}
            librarianRecent={librarianRecent}
          />
```

- [ ] **Step 8: Graph.tsx — feed real counts/sync into clusterMeta, pass it in both modes, extend navigation**

(These diffs apply to the Task-27 version of `web/src/pages/Graph.tsx`.)

8a. Import the new type:
```tsx
// before
import SynapseGraph3D from '../components/SynapseGraph3D';
// after
import SynapseGraph3D, { type ClusterMetaEntry } from '../components/SynapseGraph3D';
```

8b. clusterMeta memo. Before:
```tsx
  const clusterMeta = useMemo(() => {
    const m: Record<string, { name: string; color: string; status?: string }> = {};
    wikis?.forEach((w) => { m[w.id] = { name: w.name, color: w.color, status: statusByWiki[w.id] }; });
    return m;
  }, [wikis, statusByWiki]);
```
After:
```tsx
  const clusterMeta = useMemo(() => {
    const m: Record<string, ClusterMetaEntry> = {};
    wikis?.forEach((w) => {
      m[w.id] = {
        name: w.name,
        color: w.color,
        status: statusByWiki[w.id],
        notes: w.stats?.notes,
        synapses: w.stats?.synapses,
        sync: w.sync_type === 'none' ? 'none' : `${w.sync_type} · ${w.sync_status?.state || 'idle'}`,
      };
    });
    return m;
  }, [wikis, statusByWiki]);
```

8c. handleSelect — index orbs navigate like any note, the synthetic anchor never navigates, and the
cluster view names its wiki explicitly. Before:
```tsx
  const handleSelect = (id: string) => {
    if (constellation) {
      const n = data?.nodes.find((nn) => nn.id === id);
      if (n?.note_id && n.wiki) navigate(`/note/${n.note_id}?wiki=${encodeURIComponent(n.wiki)}`);
    } else {
      navigate(`/note/${id}`);
    }
  };
```
After:
```tsx
  const handleSelect = (id: string) => {
    if (id === '__index__') return; // legacy synthetic anchor — no note behind it
    if (constellation) {
      const n = data?.nodes.find((nn) => nn.id === id);
      if (n?.note_id && n.wiki) navigate(`/note/${n.note_id}?wiki=${encodeURIComponent(n.wiki)}`);
    } else {
      navigate(`/note/${id}?wiki=${encodeURIComponent(wiki)}`);
    }
  };
```

8d. Pass clusterMeta in both modes plus the active wiki (the pinned index card in cluster scope
needs them). Before:
```tsx
              clusterMeta={constellation ? clusterMeta : undefined}
```
After:
```tsx
              clusterMeta={clusterMeta}
              currentWiki={wiki}
```

- [ ] **Step 9: Build — verify it PASSES**

```bash
cd /Users/huntmm04/projects/synapse/web && npx tsc --noEmit && npm run build
```

Expected: exit 0 on tsc, clean vite build.

- [ ] **Step 10: Manual check**

- Constellation scope: each cluster has a gold breathing orb at its center; the biggest orb sits at
  the origin (the master index); the master cluster has no slot on the ring.
- Click the master orb → pinned card shows `N neurons · M synapses · sync none` (master is
  `sync_type: none`) above the cross-wiki file list; `open index ↗` navigates to
  `/note/<id>?wiki=master` and renders the master catalog markdown.
- Click a cluster's orb → card shows that cluster's counts + sync state (e.g. `git · ok`); files
  listed are only that cluster's references.
- Cluster scope: the wiki's own index orb sits at the center; `open index ↗` opens `index.md`.
- With "reduce motion" enabled in the OS, packets/auto-rotation stay off as before (the breathing
  orb uses the existing per-frame loop which is unchanged in that regard).

- [ ] **Step 11: Commit**

```bash
cd /Users/huntmm04/projects/synapse && \
git add web/src/components/SynapseGraph3D.tsx web/src/pages/Graph.tsx && \
git commit -m "feat(synapse-web): gold index orbs, master-centered constellation, index click-through"
```

---

### Task 29: Recall — source chips + scope badge

**Files:**
- Modify: `web/src/lib/api.ts:43-49` (recall types)
- Modify: `web/src/pages/Recall.tsx:1-7` (imports), `:48-50` (hooks), `:136-145` (results block)
- Test: none — verify with `npx tsc --noEmit && npm run build`

> Server contract (Phase 5 / INTERFACES.md): every recall node carries
> `sources: [{ref_id, original_name, source_path, download_url, reference_note}]` and the response
> carries `scope: "local" | "constellation"`. `download_url` is `/files/{stored}` (served by the
> backend's static mount). `reference_note` is the note **id** of `refs/{ref_id}.md`
> (`note_id_for(rel_path)`) — the same id form `/api/notes/{id}` and the `/note/:id` page consume.

- [ ] **Step 1: api.ts — recall response types**

Before (`web/src/lib/api.ts` lines 43–49):
```typescript
export interface RecallNode {
  id: string; title?: string; path?: string; kind: Kind; activation: number; step: number; snippet: string;
}
export interface RecallResponse {
  query_id: string; nodes: RecallNode[]; markdown: string;
  trace: Record<string, number>[]; seeds: Record<string, number>;
}
```

After:
```typescript
export interface RecallSource {
  ref_id: string;
  original_name: string;
  source_path?: string | null;
  download_url: string;
  reference_note?: string | null;  // note id of refs/{ref_id}.md
}
export interface RecallNode {
  id: string; title?: string; path?: string; kind: Kind | 'index'; activation: number; step: number; snippet: string;
  sources?: RecallSource[];
}
export interface RecallResponse {
  query_id: string; nodes: RecallNode[]; markdown: string;
  trace: Record<string, number>[]; seeds: Record<string, number>;
  scope?: 'local' | 'constellation';
}
```

- [ ] **Step 2: Recall.tsx — imports + active wiki**

Before (`web/src/pages/Recall.tsx` lines 1–7):
```tsx
import { useEffect, useMemo, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import ReactMarkdown from 'react-markdown';
import { API, RecallResponse } from '../lib/api';
import SynapseGraph3D from '../components/SynapseGraph3D';
import { GraphSkeleton, SkeletonLines } from '../components/Skeletons';
import { timeAgo } from '../lib/time';
```

After:
```tsx
import { useEffect, useMemo, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import ReactMarkdown from 'react-markdown';
import { API, RecallResponse } from '../lib/api';
import { useWiki } from '../lib/wiki';
import SynapseGraph3D from '../components/SynapseGraph3D';
import { GraphSkeleton, SkeletonLines } from '../components/Skeletons';
import { timeAgo } from '../lib/time';
```

And inside the component, before (lines 48–50):
```tsx
export default function RecallPage() {
  const qc = useQueryClient();
  const { data: graph } = useQuery({ queryKey: ['graph'], queryFn: () => API.graph() });
```
After:
```tsx
export default function RecallPage() {
  const qc = useQueryClient();
  const wiki = useWiki();
  const { data: graph } = useQuery({ queryKey: ['graph'], queryFn: () => API.graph() });
```

- [ ] **Step 3: Recall.tsx — scope badge + source chips (FULL replacement of the results block)**

Before (lines 136–145):
```tsx
        <div className="card rise" style={{ animationDelay: '0.1s' }}>
          <h3>Fired neurons</h3>
          {!res && <IdlePanel />}
          {res?.nodes.map((n) => (
            <div className="hit" key={n.id}>
              <div><span className="a">{n.activation.toFixed(3)}</span> &nbsp; {n.title || n.path}</div>
              <div className="muted mono" style={{ fontSize: 11 }}>{n.kind} · first fired step {n.step}</div>
              <div className="muted" style={{ fontSize: 12 }}>{n.snippet}</div>
            </div>
          ))}
        </div>
```

After (scope badge next to the heading; a chips row under every result that has sources —
file icon + original name linking to the stored original, plus a secondary link to the
reference note; in constellation scope node ids are `{wiki}:{note_id}`, so the chip's note
link derives its wiki from the id and falls back to the active cluster):
```tsx
        <div className="card rise" style={{ animationDelay: '0.1s' }}>
          <div className="row" style={{ alignItems: 'baseline', justifyContent: 'space-between' }}>
            <h3>Fired neurons</h3>
            {res?.scope && (
              <span
                className="pill"
                title={res.scope === 'constellation'
                  ? 'recall escalated across every cluster (bridges included)'
                  : 'recall stayed inside the active cluster'}
                style={{ color: res.scope === 'constellation' ? 'var(--gold)' : 'var(--teal)' }}
              >
                {res.scope}
              </span>
            )}
          </div>
          {!res && <IdlePanel />}
          {res?.nodes.map((n) => {
            const srcWiki = n.id.includes(':') ? n.id.split(':')[0] : wiki;
            return (
              <div className="hit" key={n.id}>
                <div><span className="a">{n.activation.toFixed(3)}</span> &nbsp; {n.title || n.path}</div>
                <div className="muted mono" style={{ fontSize: 11 }}>{n.kind} · first fired step {n.step}</div>
                <div className="muted" style={{ fontSize: 12 }}>{n.snippet}</div>
                {(n.sources?.length ?? 0) > 0 && (
                  <div className="row" style={{ flexWrap: 'wrap', gap: 6, marginTop: 7 }}>
                    {n.sources!.map((s) => (
                      <span
                        key={s.ref_id}
                        className="pill"
                        style={{ display: 'inline-flex', alignItems: 'center', gap: 6, maxWidth: '100%' }}
                        title={s.source_path || s.original_name}
                      >
                        <svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor"
                          strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"
                          style={{ flexShrink: 0, color: 'var(--muted)' }}>
                          <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
                          <path d="M14 2v6h6" />
                        </svg>
                        <a
                          href={s.download_url}
                          target="_blank"
                          rel="noreferrer"
                          title="download the original file"
                          style={{
                            color: 'var(--teal)', textDecoration: 'none',
                            overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', maxWidth: 180,
                          }}
                        >
                          {s.original_name}
                        </a>
                        {s.reference_note && (
                          <Link
                            to={`/note/${encodeURIComponent(s.reference_note)}?wiki=${encodeURIComponent(srcWiki)}`}
                            title="open the reference note"
                            style={{ color: 'var(--violet)', textDecoration: 'none', flexShrink: 0 }}
                          >
                            note ↗
                          </Link>
                        )}
                      </span>
                    ))}
                  </div>
                )}
              </div>
            );
          })}
        </div>
```

- [ ] **Step 4: Build — verify it PASSES**

```bash
cd /Users/huntmm04/projects/synapse/web && npx tsc --noEmit && npm run build
```

- [ ] **Step 5: Manual check**

- Upload a file (Upload page), let an agent (or the test fake-agent flow) extract it, then run a
  recall that hits the derived notes → each hit shows a chip: file icon + original filename.
  Clicking the name downloads the stored original from `/files/...`; `note ↗` opens
  `/note/<ref-note-id>?wiki=<cluster>` and renders the reference note.
- The badge next to "Fired neurons" reads `local` (teal). Recall a query that only matches another
  cluster → the badge flips to `constellation` (gold).
- Results without sources (plain notes) render exactly as before — no empty chips row.

- [ ] **Step 6: Commit**

```bash
cd /Users/huntmm04/projects/synapse && \
git add web/src/lib/api.ts web/src/pages/Recall.tsx && \
git commit -m "feat(synapse-web): recall source chips + scope badge"
```

---

### Task 30: Settings — source-mode cluster form + agent contract card

**Files:**
- Modify: `web/src/lib/api.ts:62-83` (WikiSyncConfig + CreateWikiBody)
- Modify: `web/src/pages/Settings.tsx:4` (imports), `:131-290` (CreateClusterCard — full replacement),
  `:294-376` (LibrarianCard — full replacement; line refs pre-Task-27)
- Test: none — verify with `npx tsc --noEmit && npm run build`

- [ ] **Step 1: api.ts — sync mode + include/exclude in the wiki types**

Before (`web/src/lib/api.ts` lines 62–67 and 78–83):
```typescript
export interface WikiSyncConfig {
  path?: string;        // local
  url?: string; branch?: string;   // git
  bucket?: string; prefix?: string; // s3
  push?: boolean;       // git + s3
}
```
```typescript
export interface CreateWikiBody {
  id?: string;
  name: string;
  color?: string;
  sync?: { type: SyncType } & WikiSyncConfig;
}
```

After:
```typescript
export type SyncMode = 'vault' | 'source';
export interface WikiSyncConfig {
  path?: string;        // local
  url?: string; branch?: string;   // git
  bucket?: string; prefix?: string; // s3
  push?: boolean;       // git + s3 (always false in source mode)
  mode?: SyncMode;      // "source": raw files become references + agent-extracted file notes
  include?: string[];   // source-mode glob filters
  exclude?: string[];
}
```
```typescript
export interface CreateWikiBody {
  id?: string;
  name: string;
  color?: string;
  sync?: { type: SyncType; mode?: SyncMode; include?: string[]; exclude?: string[] } & WikiSyncConfig;
}
```

- [ ] **Step 2: Settings.tsx — import the new bits**

Before (line 4):
```tsx
import { API, mcpSnippet, type CreateWikiBody, type SyncType, type Wiki } from '../lib/api';
```
After:
```tsx
import { API, mcpSnippet, type CreateWikiBody, type SyncMode, type SyncType, type Wiki } from '../lib/api';
```

- [ ] **Step 3: Settings.tsx — replace `CreateClusterCard` entirely (FULL component)**

```tsx
function CreateClusterCard() {
  const qc = useQueryClient();
  const [name, setName] = useState('');
  const [id, setId] = useState('');
  const [idTouched, setIdTouched] = useState(false);
  const [color, setColor] = useState(PALETTE[0]);
  const [syncType, setSyncType] = useState<SyncType>('none');
  const [mode, setMode] = useState<SyncMode>('vault');
  const [include, setInclude] = useState('');
  const [exclude, setExclude] = useState('');
  const [path, setPath] = useState('');
  const [url, setUrl] = useState('');
  const [branch, setBranch] = useState('');
  const [bucket, setBucket] = useState('');
  const [prefix, setPrefix] = useState('');
  const [push, setPush] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const slug = idTouched ? slugify(id) : slugify(name);
  const sourceMode = syncType !== 'none' && mode === 'source';

  const create = useMutation({
    mutationFn: (body: CreateWikiBody) => API.createWiki(body),
    onSuccess: () => {
      setName(''); setId(''); setIdTouched(false);
      setPath(''); setUrl(''); setBranch(''); setBucket(''); setPrefix('');
      setPush(false); setSyncType('none'); setMode('vault');
      setInclude(''); setExclude(''); setError(null);
      qc.invalidateQueries({ queryKey: ['wikis'] });
    },
    onError: (e: unknown) => {
      const err = e as { response?: { status?: number; data?: { detail?: string } }; message?: string };
      setError(
        err.response?.status === 409
          ? `a cluster with id "${slug}" already exists`
          : err.response?.data?.detail || err.message || 'failed to create cluster',
      );
    },
  });

  const ready =
    name.trim().length > 0 &&
    slug.length > 0 &&
    (syncType !== 'local' || path.trim().length > 0) &&
    (syncType !== 'git' || url.trim().length > 0) &&
    (syncType !== 's3' || bucket.trim().length > 0);

  /** comma-separated text → trimmed glob array */
  function csv(s: string): string[] {
    return s.split(',').map((x) => x.trim()).filter(Boolean);
  }

  function submit(e: FormEvent) {
    e.preventDefault();
    if (!ready || create.isPending) return;
    setError(null);
    const body: CreateWikiBody = { id: slug, name: name.trim(), color };
    if (syncType === 'local') body.sync = { type: 'local', path: path.trim() };
    else if (syncType === 'git') body.sync = { type: 'git', url: url.trim(), branch: branch.trim() || undefined, push: sourceMode ? false : push };
    else if (syncType === 's3') body.sync = { type: 's3', bucket: bucket.trim(), prefix: prefix.trim() || undefined, push: sourceMode ? false : push };
    else body.sync = { type: 'none' };
    if (sourceMode && body.sync.type !== 'none') {
      body.sync.mode = 'source';
      const inc = csv(include);
      const exc = csv(exclude);
      if (inc.length > 0) body.sync.include = inc;
      if (exc.length > 0) body.sync.exclude = exc;
    }
    create.mutate(body);
  }

  return (
    <form className="card rise" style={{ animationDelay: '0.15s' }} onSubmit={submit}>
      <h3>New cluster</h3>
      <div className="form-row">
        <div className="field" style={{ flex: 2 }}>
          <label className="flabel" htmlFor="cl-name">name</label>
          <input id="cl-name" value={name} onChange={(e) => setName(e.target.value)} placeholder="e.g. Field Research" />
        </div>
        <div className="field">
          <label className="flabel" htmlFor="cl-id">id</label>
          <input
            id="cl-id"
            className="mono"
            value={idTouched ? id : slug}
            onChange={(e) => { setId(e.target.value); setIdTouched(true); }}
            placeholder="auto-slug"
          />
        </div>
        <div className="field" style={{ flex: '0 0 auto' }}>
          <span className="flabel">color</span>
          <div className="swatches">
            {PALETTE.map((c) => (
              <button
                type="button"
                key={c}
                className={`swatch ${color === c ? 'on' : ''}`}
                style={{ background: c }}
                aria-label={`cluster color ${c}`}
                aria-pressed={color === c}
                onClick={() => setColor(c)}
              />
            ))}
          </div>
        </div>
      </div>

      <div className="field" style={{ marginTop: 14 }}>
        <span className="flabel">sync source</span>
        <div className="seg" role="tablist" aria-label="sync source">
          {(['none', 'local', 'git', 's3'] as SyncType[]).map((t) => (
            <button type="button" key={t} className={syncType === t ? 'on' : ''} onClick={() => setSyncType(t)}>
              {t}
            </button>
          ))}
        </div>
        <div className="muted" style={{ fontSize: 12, marginTop: 2 }}>
          {syncType === 'none' && 'A standalone cluster — lives only on this server.'}
          {syncType === 'local' && 'Index a folder in place; changes on disk are picked up live.'}
          {syncType === 'git' && 'Clone a repo; pulls on a schedule, optionally commits & pushes back (vault mode).'}
          {syncType === 's3' && 'Mirror an S3 bucket/prefix, optionally pushing local changes up (vault mode).'}
        </div>
      </div>

      {syncType !== 'none' && (
        <div className="field" style={{ marginTop: 12 }}>
          <span className="flabel">cluster mode</span>
          <div className="seg" role="tablist" aria-label="cluster mode">
            {(['vault', 'source'] as SyncMode[]).map((m) => (
              <button type="button" key={m} className={mode === m ? 'on' : ''} onClick={() => setMode(m)}>
                {m}
              </button>
            ))}
          </div>
          <div className="muted" style={{ fontSize: 12, marginTop: 2 }}>
            {mode === 'vault'
              ? 'The source is a markdown vault — its files are the notes themselves.'
              : 'The source holds raw files (code, PDFs, anything): each becomes a stored reference plus an agent-extracted file note, kept in live sync. Pull-only.'}
          </div>
        </div>
      )}

      {sourceMode && (
        <div className="form-row" style={{ marginTop: 12 }}>
          <div className="field" style={{ flex: 1 }}>
            <label className="flabel" htmlFor="cl-include">include globs (comma-separated)</label>
            <input id="cl-include" className="mono" value={include} onChange={(e) => setInclude(e.target.value)} placeholder="src/**, docs/**" />
          </div>
          <div className="field" style={{ flex: 1 }}>
            <label className="flabel" htmlFor="cl-exclude">exclude globs (comma-separated)</label>
            <input id="cl-exclude" className="mono" value={exclude} onChange={(e) => setExclude(e.target.value)} placeholder="**/*.lock, vendor/**" />
          </div>
        </div>
      )}

      {syncType === 'local' && (
        <div className="field" style={{ marginTop: 12 }}>
          <label className="flabel" htmlFor="cl-path">folder path</label>
          <input id="cl-path" className="mono" value={path} onChange={(e) => setPath(e.target.value)} placeholder="/Users/you/notes" />
        </div>
      )}
      {syncType === 'git' && (
        <div className="form-row" style={{ marginTop: 12 }}>
          <div className="field" style={{ flex: 2 }}>
            <label className="flabel" htmlFor="cl-url">repo url</label>
            <input id="cl-url" className="mono" value={url} onChange={(e) => setUrl(e.target.value)} placeholder="git@github.com:you/wiki.git" />
          </div>
          <div className="field">
            <label className="flabel" htmlFor="cl-branch">branch</label>
            <input id="cl-branch" className="mono" value={branch} onChange={(e) => setBranch(e.target.value)} placeholder="main" />
          </div>
          {!sourceMode && (
            <label className="check">
              <input type="checkbox" checked={push} onChange={(e) => setPush(e.target.checked)} />
              push back
            </label>
          )}
        </div>
      )}
      {syncType === 's3' && (
        <div className="form-row" style={{ marginTop: 12 }}>
          <div className="field" style={{ flex: 2 }}>
            <label className="flabel" htmlFor="cl-bucket">bucket</label>
            <input id="cl-bucket" className="mono" value={bucket} onChange={(e) => setBucket(e.target.value)} placeholder="my-wiki-bucket" />
          </div>
          <div className="field">
            <label className="flabel" htmlFor="cl-prefix">prefix</label>
            <input id="cl-prefix" className="mono" value={prefix} onChange={(e) => setPrefix(e.target.value)} placeholder="notes/" />
          </div>
          {!sourceMode && (
            <label className="check">
              <input type="checkbox" checked={push} onChange={(e) => setPush(e.target.checked)} />
              push back
            </label>
          )}
        </div>
      )}

      <div className="controls" style={{ marginTop: 16, flexWrap: 'wrap' }}>
        <button className="primary" type="submit" disabled={!ready || create.isPending}>
          {create.isPending ? 'creating…' : 'Create cluster'}
        </button>
        {slug && (
          <span className="muted mono" style={{ fontSize: 11 }}>
            {syncType === 'local' ? path || '…' : `data/wikis/${slug}`}
          </span>
        )}
        {error && <span style={{ color: 'var(--bad)', fontSize: 12 }}>{error}</span>}
      </div>
    </form>
  );
}
```

- [ ] **Step 4: Settings.tsx — replace `LibrarianCard` entirely (FULL component)**

Replaces the hand-written snippet (old lines 310–319) with an agent-contract card driven by
`GET /api/librarian/help`; keeps the queue counts, the agents roster from Task 27, and the recent
task rows.

```tsx
function LibrarianCard({ token }: { token: string }) {
  const o = origin();
  const wiki = useWiki();
  const { data } = useQuery({
    queryKey: ['librarian-queue', wiki],
    queryFn: () => API.librarianQueue(wiki),
    refetchInterval: 6000,
  });
  const { data: activity } = useQuery({
    queryKey: ['librarian-activity'],
    queryFn: API.librarianActivity,
    refetchInterval: 4000,
  });
  const { data: help } = useQuery({
    queryKey: ['librarian-help'],
    queryFn: API.getLibrarianHelp,
    staleTime: 5 * 60 * 1000,
  });
  const counts = data?.counts;
  const tasks = data?.tasks?.slice(0, 6) ?? [];
  const taskTypes = help && help.task_types ? Object.keys(help.task_types) : [];

  const curl = [
    '# 1. Claim the oldest pending task (long-poll up to 30s; abandoned claims re-queue)',
    `curl "${o}/api/librarian/tasks?agent=my-librarian&wait=30" \\`,
    `  -H "Authorization: Bearer ${token || '<token>'}"`,
    '',
    '# 2. Do the work, then post the typed result back — the server validates & applies it',
    `curl -X POST "${o}/api/librarian/complete/<task_id>" \\`,
    `  -H "Authorization: Bearer ${token || '<token>'}" \\`,
    `  -H "Content-Type: application/json" \\`,
    `  -d '{"result": {"summary": "One-paragraph summary of the note."}}'`,
    '',
    '# Bad result? 422 + reason; the task stays claimed — fix it and re-post.',
    `# Per-type payload/result schemas + worked examples: GET ${o}/api/librarian/help`,
  ].join('\n');

  return (
    <div className="card rise" style={{ animationDelay: '0.2s' }}>
      <h3>Librarian</h3>
      <p className="muted" style={{ marginTop: 0 }}>
        All librarian work is done by external agents over HTTP: claim a task with a GET, post the
        finished work back, and the server validates and applies it. No built-in workers — anything
        that can curl can be a librarian.
      </p>
      <div className="queue-counts">
        {(['pending', 'claimed', 'done', 'failed'] as const).map((k) => (
          <div className={`qc ${k}`} key={k}>
            <div className="n">{counts ? counts[k] ?? 0 : '—'}</div>
            <div className="l">{k}</div>
          </div>
        ))}
      </div>
      {activity && Array.isArray(activity.agents) && activity.agents.length > 0 && (
        <div style={{ marginTop: 12 }}>
          <div className="mono muted" style={{ fontSize: 10, textTransform: 'uppercase', letterSpacing: '0.1em', marginBottom: 6 }}>
            active agents
          </div>
          {activity.agents.map((a) => (
            <div key={a.task_id} className="row" style={{ alignItems: 'center', gap: 8, padding: '4px 0' }}>
              <span style={{
                width: 7, height: 7, borderRadius: '50%', flexShrink: 0,
                background: 'var(--gold)', boxShadow: '0 0 8px var(--gold)',
              }} />
              <span className="mono" style={{ fontSize: 12 }}>{a.agent}</span>
              <span className="mono muted" style={{ fontSize: 11 }}>
                {a.task_type}… · {a.wiki_id} · {timeAgo(a.claimed_at)}
              </span>
            </div>
          ))}
        </div>
      )}
      {tasks.length > 0 && (
        <div style={{ marginTop: 14 }}>
          {tasks.map((t) => (
            <div className="task-row" key={t.id}>
              <span className={`status-pill ${t.status}`}>{t.status}</span>
              <span className="task-type mono">{t.task_type}</span>
              <span className="task-err muted" title={t.error || undefined}>{t.error || ''}</span>
              <span className="muted mono" style={{ fontSize: 11, flexShrink: 0 }}>
                {timeAgo(t.completed_at || t.created_at)}
              </span>
            </div>
          ))}
        </div>
      )}

      {/* agent contract — everything a cold agent needs */}
      <div style={{ marginTop: 16, padding: '12px 14px', border: '1px solid var(--border)', borderRadius: 10, background: 'var(--panel)' }}>
        <div className="mono muted" style={{ fontSize: 10, textTransform: 'uppercase', letterSpacing: '0.1em', marginBottom: 6 }}>
          agent contract
        </div>
        <div className="mono" style={{ fontSize: 12, marginBottom: 4 }}>{o}/api/librarian/help</div>
        <div className="muted" style={{ fontSize: 12, marginBottom: 8 }}>
          {token
            ? 'Auth: send the API token as a bearer header (the one saved on this page works).'
            : 'Auth: no token set — the API is open; set server.auth_token to lock it down.'}
        </div>
        {taskTypes.length > 0 && (
          <div className="row" style={{ flexWrap: 'wrap', gap: 4, marginBottom: 8 }}>
            {taskTypes.map((t) => (
              <span className="pill mono" key={t} style={{ fontSize: 10 }}>{t}</span>
            ))}
          </div>
        )}
        <div className="markdown"><pre>{curl}</pre></div>
        <button type="button" style={{ marginTop: 10 }} onClick={() => navigator.clipboard?.writeText(curl)}>
          Copy agent examples
        </button>
      </div>
    </div>
  );
}
```

- [ ] **Step 5: Build — verify it PASSES**

```bash
cd /Users/huntmm04/projects/synapse/web && npx tsc --noEmit && npm run build
```

- [ ] **Step 6: Manual check**

- Settings → New cluster: pick `git`; a `cluster mode` vault|source toggle appears. Pick `source`
  → include/exclude inputs appear and the `push back` checkbox disappears.
- Create with `include: src/**, docs/**` and watch the network tab: the POST `/api/wikis` body
  carries `sync: { type: "git", url: …, mode: "source", include: ["src/**","docs/**"], push: false }`.
- The Librarian card shows: queue counts, task-type pills fetched from `/api/librarian/help`
  (extract, summarize, tag, link, enrich_index, bridge, digest, curate…), the help endpoint URL,
  a token hint, and the claim→complete curl pair in a `<pre>`; the copy button puts it on the
  clipboard.
- No `workers` toggle or per-wiki worker roster anywhere on the page.

- [ ] **Step 7: Commit**

```bash
cd /Users/huntmm04/projects/synapse && \
git add web/src/lib/api.ts web/src/pages/Settings.tsx && \
git commit -m "feat(synapse-web): source-mode cluster form + HTTP agent contract card"
```

---

### Task 31: Final polish — README, config check, full green run

**Files:**
- Modify: `README.md:26-53` (sync table + librarian section), `README.md:76` (test note),
  `README.md:123-128` (verification)
- Verify (fix only if drifted): `server/config.example.yaml`, `server/config.yaml`
- Test: full server suite + web build

- [ ] **Step 1: README — sync table gains source mode, new source-mode section**

Before (`README.md` lines 26–36):
```markdown
| sync type | config | behavior |
|-----------|--------|----------|
| `local`   | `path` | the folder *is* the vault; watched + rescanned on sync |
| `git`     | `url`, `branch?`, `push?` | clone/pull --rebase; optional commit+push back |
| `s3`      | `bucket`, `prefix?`, `push?` | `aws s3 sync` down (and up with `push`) |

Manage clusters from the dashboard nav (wiki picker) or Settings, or over HTTP:
`GET/POST /api/wikis`, `POST /api/wikis/{id}/sync`, `DELETE /api/wikis/{id}`.
Every API endpoint accepts `?wiki={id}` (default `default`); MCP tools take a
`wiki` argument. Admins can link clusters with directed **bridges**
(`POST /api/bridges`) which appear in the merged graph view (`/api/graph?wiki=__all__`).
```

After:
```markdown
| sync type | config | behavior |
|-----------|--------|----------|
| `local`   | `path` | the folder *is* the vault; watched + rescanned on sync |
| `git`     | `url`, `branch?`, `push?` | clone/pull --rebase; optional commit+push back |
| `s3`      | `bucket`, `prefix?`, `push?` | `aws s3 sync` down (and up with `push`) |

Every sync spec also accepts `mode: vault | source` (default `vault`, the table
above). Manage clusters from the dashboard nav (wiki picker) or Settings, or over
HTTP: `GET/POST /api/wikis`, `POST /api/wikis/{id}/sync`, `DELETE /api/wikis/{id}`.
Every API endpoint accepts `?wiki={id}` (default `default`); MCP tools take a
`wiki` argument. Admins can link clusters with directed **bridges**
(`POST /api/bridges`) which appear in the merged graph view (`/api/graph?wiki=__all__`).

### Source-mode clusters (raw files)

With `"mode": "source"` the synced location is treated as **raw files**, not a
markdown vault: every file (code, PDF, anything) becomes a stored reference
(`refs/{ref_id}.md` + original under `/files/…`) and a librarian `extract` task
produces one markdown **file note** per file at `files/<source-path>.md`. Sync is
pull-only; deletions upstream are kept and flagged `deleted upstream`, never
destroyed. Filters: `.gitignore` (git sources), built-in excludes (`.git`,
`node_modules`, `.venv`, `dist`, `build`, `__pycache__`, hidden files), per-spec
`include`/`exclude` globs, 25 MB per-file cap.

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name": "My Repo", "sync": {"type": "git", "url": "git@github.com:you/repo.git",
       "mode": "source", "include": ["src/**", "docs/**"]}}' \
  http://localhost:8765/api/wikis
```

Each cluster keeps a server-generated `index.md` (`kind: index` — the gold orb at
the cluster's center in the graph) listing every file and note; agents enrich it
with one-liners via `enrich_index` tasks. A reserved **`master`** wiki sits at the
constellation center: its index catalogs every cluster, and master librarian tasks
(`bridge`, `digest`, `curate`) weave cross-cluster links, weekly digests, and
duplicate/contradiction reports. Everything the system does lands in a persistent
event log (`GET /api/events`, live Activity panel on the Graph page), and recall
results carry `sources[]` (original file + reference note) plus a `scope` of
`local` or `constellation` (escalation only when the local answer is weak or
`scope=all` is requested).
```

- [ ] **Step 2: README — replace the librarian section with the HTTP flow**

Before (`README.md` lines 38–52):
```markdown
## Agent librarian (polled task queue)

Synapse keeps a ledger of work for agents (summarize / tag / link / ingest /
digest). Agents poll — no inbound HTTP needed:

```bash
curl -H "Authorization: Bearer $TOKEN" \
  'http://localhost:8765/api/librarian/tasks?agent=my-agent'   # claims next task
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"result": {"summary": "..."}}' \
  http://localhost:8765/api/librarian/complete/<task_id>
```

Tasks are auto-enqueued after ingest (references → `summarize`, untagged notes
→ `tag`); claims time out and re-queue after 10 minutes.
```

After:
```markdown
## Librarian over HTTP (no built-in workers)

All LLM work is done by **external agents** over plain HTTP. The server owns the
queue, validates every posted result against the task type's schema, and applies
it itself (file writes, reindex, events). A cold agent needs nothing out-of-band:

```bash
# 0. Discover the contract — every task type with payload/result schema + example
curl -H "Authorization: Bearer $TOKEN" http://localhost:8765/api/librarian/help

# 1. Claim the oldest pending task (long-poll up to 60s with ?wait=)
curl -H "Authorization: Bearer $TOKEN" \
  'http://localhost:8765/api/librarian/tasks?agent=my-agent&wait=30'

# 2. Post the typed result back — the server validates and applies it
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"result": {"summary": "..."}}' \
  http://localhost:8765/api/librarian/complete/<task_id>
```

Invalid results get `422` with a reason and the task **stays claimed** so the
agent can fix and re-post; `{"error": "..."}` marks it failed (`extract` retries
up to 3 attempts). Abandoned claims re-queue after 10 minutes. Task types:
`extract`, `summarize`, `tag`, `link`, `enrich_index`, `bridge`, `digest`,
`curate`. Tasks are auto-enqueued by source sync (`extract`), after ingest
(references → `summarize`, untagged notes → `tag`), and by the master scheduler
(`bridge` / `digest` / `curate`). Uploads without an LLM key enqueue an `extract`
task instead of failing.
```

- [ ] **Step 3: README — un-pin stale test counts**

Before (line 76):
```markdown
pytest                                        # 23 tests, offline
```
After:
```markdown
pytest                                        # offline — FakeEmbeddings, no API keys
```

Before (lines 123–128, Verification section):
```markdown
- `cd server && pytest` → 38 passing tests (storage, parser, indexer, activation
  trace, Hebbian learning, ingestion with a mocked Anthropic client, MCP tools, REST API,
  wiki isolation, bridges + merged graph, sync engines, librarian lifecycle).
```
After:
```markdown
- `cd server && pytest` → full offline suite green (storage, parser, indexer,
  activation + inhibition + escalation, Hebbian learning, ingestion with a mocked
  Anthropic client, MCP tools, REST API, wiki isolation, bridges + merged graph,
  sync engines, source-mode reconcile, index notes, master wiki, events, and the
  HTTP librarian apply layer driven by a fake agent).
```

- [ ] **Step 4: Verify config.example.yaml matches the Phase 1 config contract**

```bash
cd /Users/huntmm04/projects/synapse/server && \
grep -n "workers_enabled\|worker_poll_seconds\|worker_cooldown_seconds" config.example.yaml config.yaml; \
grep -n "events:\|max_rows\|inhibition\|escalation\|replay_lr_factor\|digest_interval_days" config.example.yaml
```

Expected: the first grep prints **nothing** (workers config was removed in Phase 1); the second
shows all the new keys. If anything is missing or a `workers_*` key survived, make the files match
this exact shape (values are the INTERFACES.md defaults):

```yaml
librarian:
  enabled: true
  # Claimed tasks older than this are handed out again on the next poll.
  claim_timeout_seconds: 600
  master:
    digest_interval_days: 7
    bridge_curate_min_new_notes: 25
    bridge_curate_max_interval_hours: 24

events:
  # Persistent activity log (GET /api/events); pruned oldest-first past this.
  max_rows: 20000

recall:
  inhibition:
    enabled: true
    top_fraction: 0.2
    min_winners: 3
    strength: 0.5
  escalation:
    min_confidence: 0.3
    min_results: 3
```

…and `auto_wiring` must include (alongside its existing keys):

```yaml
  replay_enabled: true
  replay_lr_factor: 0.25
```

- [ ] **Step 5: Run the FULL server suite — expect all green**

```bash
cd /Users/huntmm04/projects/synapse/server && .venv/bin/pytest
```

Expected: every test passes, `0 failed`, no `test_librarian_worker.py` collected (it was deleted in
Phase 2). If anything fails, fix it before committing — this is the phase gate.

- [ ] **Step 6: Final web build**

```bash
cd /Users/huntmm04/projects/synapse/web && npx tsc --noEmit && npm run build
```

Expected: exit 0, `dist/` emitted (the backend serves it at `/`).

- [ ] **Step 7: Final manual smoke (one pass through the new surface)**

With the backend + dev server running: create a source-mode local cluster pointing at a small
folder → watch `file ingested` events stream into the Activity panel → run the fake-agent curl
claim/complete loop for an `extract` task → see the file note appear, the index orb's pinned card
counts go up, and a recall over that content return a source chip that downloads the original.

- [ ] **Step 8: Commit**

```bash
cd /Users/huntmm04/projects/synapse && \
git add README.md server/config.example.yaml server/config.yaml && \
git commit -m "docs(synapse): librarian-over-HTTP + source-mode cluster docs; config polish"
```

---

## Phase 6 complete

All five tasks committed; server suite fully green; web `tsc` + `vite build` clean; the dashboard
surfaces events, index orbs, recall provenance, source-mode creation, and the HTTP agent contract.
