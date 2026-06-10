# Per-Cluster Librarian Agents + Master Graph — Design

**Date:** 2026-06-10
**Status:** approved (user delegated design decisions: "just do the best you can")

## 1. Goal

Four user-visible capabilities:

1. **A separate librarian agent per cluster (wiki)** that actually *works* the
   existing librarian task queue (today the queue fills but nothing drains it).
2. **A master graph** ("constellation" view) rendering every cluster as its own
   visually distinct sub-graph, with cross-cluster bridges, in the existing 3D
   Observatory Nocturne scene.
3. **Click into each file** from the graph — including from the master view,
   across wikis — landing on the note detail page.
4. **Live visualization of librarian work on the graph**: when a librarian is
   working a note, that node glows / gets an orbiting mote, and the cluster's
   label shows what its librarian is doing.

## 2. What exists today (load-bearing facts)

- Clusters are **wikis**: isolated DB + vault per wiki (`WikiRegistry`,
  `server/synapse/wikis/registry.py`), user-assigned color in the meta DB,
  cross-wiki **bridges**, and a merged graph at `GET /api/graph?wiki=__all__`
  (node ids `{wiki}:{note_id}`, `wiki`/`note_id` fields populated, bridge
  edges included) — `server/synapse/api/routes.py:109`.
- The **librarian queue** (`server/synapse/wikis/librarian.py`) is a polled
  SQLite ledger in the shared meta DB. Task types: summarize, tag, link,
  ingest, digest. Tasks are auto-enqueued after ingest
  (`enqueue_after_ingest`). **No worker exists** — tasks sit pending forever
  unless an external agent polls.
- The graph page (`web/src/pages/Graph.tsx`) renders only the active wiki via
  `SynapseGraph3D` (React Three Fiber, Fibonacci-sphere layout, instanced
  nodes, halo rings, ambient packets). Data arrives via react-query polling
  (8s). No websockets anywhere — the app is polling-based by design.
- Note detail page `/note/:id` uses the *active* wiki implicitly (axios
  interceptor injects `?wiki=` from localStorage), so cross-wiki navigation
  from a merged graph does not work yet.
- Background work already uses daemon threads (auto-wiring, wiki sync) started
  in the FastAPI lifespan (`server/synapse/main.py`).

## 3. Approaches considered

**A. In-server worker threads, one per wiki (chosen).** Follows the existing
auto-wiring/sync daemon-thread pattern; reuses the existing queue, the
configured LLM client pattern (`build_anthropic_client`), and per-wiki
`WikiContext` (repos + indexer). Zero new infrastructure; works offline for
embedding-only tasks; activity state is derivable from the queue table so
external agents' work is visualized identically.

**B. External Claude Code / agent processes per wiki.** Most "agentic," but
requires the user to keep N processes running, needs credentials wiring, and
the server can't guarantee a librarian exists per cluster. Rejected for the
default path — the HTTP polling contract is untouched, so external agents
remain fully supported (their claimed tasks show up in the same activity
visualization).

**C. WebSocket/SSE push for live activity.** Smoother latency than polling but
adds a new transport to an app that is uniformly react-query polling.
A 2s poll of an in-memory/DB-derived activity endpoint is plenty for tasks
that take 5–60s. Rejected (YAGNI); the endpoint design leaves room to add SSE
later without changing its shape.

## 4. Backend design

### 4.1 `LibrarianWorker` + `LibrarianWorkerManager` (`server/synapse/wikis/worker.py`)

- One **daemon thread per wiki**, agent id `librarian:{wiki_id}`.
- Loop: `claim_next(wiki_id, agent, types=supported)` → execute → `complete()`
  → short cooldown (`worker_cooldown_seconds`) → poll again
  (`worker_poll_seconds` when idle).
- **Supported types:** `summarize`, `tag` (require an LLM), `link` (embeddings
  only — always available). `ingest`/`digest` are left for external agents.
  With no LLM key, the worker claims only `link`.
- Mutations go through the existing `ctx.indexer` (file write + reindex) while
  holding `ctx.sync_lock`, exactly like wiki sync does.
- `run_once()` does one claim+execute and returns whether work happened —
  the thread loop wraps it; tests call it directly.
- **Manager**: builds a worker per wiki at startup, reconciles on each tick
  (wikis created/deleted at runtime get workers started/stopped), exposes
  `snapshot()` of worker states, stops all on lifespan shutdown. Registered as
  `app.state.librarian_manager`.

### 4.2 Task execution (`LibrarianBrain`, same module)

Small LLM wrapper mirroring the Ingestor's tool-forced pattern (anthropic +
openai-compatible providers, model from `cfg.llm`):

- `summarize` (references): generate a concise summary; insert/replace a
  `## Summary` section in the reference note; reindex.
- `tag` (untagged notes): suggest 2–5 lowercase tags; write into frontmatter;
  reindex.
- `link`: embedding nearest-neighbors above `edges.semantic_threshold` that
  aren't already linked → if LLM available, it filters candidates for
  meaningfulness; append a `## Related` wikilinks section; reindex (parser
  turns wikilinks into `link` edges).

Failures call `complete(task_id, error=...)` — never crash the worker thread.

### 4.3 Activity endpoint

`GET /api/librarian/activity` (auth like the rest):

```json
{
  "workers": [
    {"wiki_id": "default", "agent": "librarian:default", "state": "working",
     "task": {"id": "…", "task_type": "tag", "note_ids": ["…"],
               "claimed_at": 1760000000.0}}
  ],
  "active": [ {"task_id": "…", "wiki_id": "…", "task_type": "…",
                "agent": "…", "note_ids": ["…"], "claimed_at": …} ],
  "recent":  [ {"task_id": "…", "wiki_id": "…", "task_type": "…",
                "note_ids": ["…"], "status": "done", "completed_at": …} ]
}
```

- `active` = claimed, non-stale rows from `librarian_queue` (covers built-in
  workers AND external agents; survives restarts).
- `recent` = rows completed in the last ~20s (drives fade-out afterglow).
- `workers` = manager snapshot (existence + idle/working per wiki).
- `note_ids` extracted from task payload (`note_id` key today).

### 4.4 Config (`LibrarianConfig`)

```yaml
librarian:
  enabled: true
  claim_timeout_seconds: 600
  workers_enabled: true        # new — built-in per-wiki librarian threads
  worker_poll_seconds: 4.0     # new — idle poll cadence
  worker_cooldown_seconds: 2.0 # new — pause between tasks
```

## 5. Frontend design

### 5.1 Graph scope toggle (`web/src/pages/Graph.tsx`)

Segmented control in the graph header: **cluster** (current wiki, today's
behavior) / **constellation** (master view). Choice persists in
localStorage. Constellation mode fetches `API.graph('__all__')` + `API.wikis()`
(names/colors). `SynapseGraph3D` remounts on scope change (`key={scope}`).

### 5.2 Clustered layout (`web/src/components/SynapseGraph3D.tsx`)

- When nodes carry `wiki`, group them; each group gets its own Fibonacci
  sphere (radius ~`clamp(6, 6 + 1.8·√n, 16)`); cluster centers sit on a ring
  in the XZ plane sized so spheres don't overlap, with alternating slight Y
  offsets for depth. Single-wiki view keeps the existing single sphere.
- Node color in constellation mode = the wiki's color (references slightly
  desaturated/lighter); within-cluster edges keep type colors; **bridge**
  edges get a bright gold and higher opacity so cross-cluster ties read.
- Floating `Html` label at each cluster's top: wiki name + librarian status
  line ("✦ tagging…" with a working pulse, or quiet when idle).
- Camera/fog widen in constellation mode (maxDistance ↑, fog pushed out).

### 5.3 Librarian activity overlay (both modes)

- New `useQuery` polling `/api/librarian/activity` every 2s.
- Map active task `note_ids` → scene node ids (`note_id` in cluster mode,
  `{wiki}:{note_id}` in constellation mode); pass
  `librarianFocus: Record<nodeId, sinceTimestamp>` into the scene.
- Focused nodes: persistent gold halo ring + a small **orbiting mote**
  (one tiny glowing sphere circling the node — "the librarian at work") and
  gentle scale-up. Recently completed notes reuse the ghost/afterglow path and
  fade over a few seconds.
- Header chip when any librarian is working: "librarian · tagging *Note
  Title* in *Wiki*".

### 5.4 Cross-wiki click-through

- Pinned-card "open ↗" navigates to `/note/{note_id}?wiki={wiki}` in
  constellation mode (plain `/note/{id}` in cluster mode).
- `NotePage` reads the `wiki` search param and passes it explicitly to
  `API.note(id, wiki)` (explicit param wins over the interceptor default).
  Its "Edit in Notes"/"Recall from here" actions keep using the active wiki —
  out of scope to make those cross-wiki.

### 5.5 Settings

The existing librarian card in Settings gains a small "librarians" list:
one row per wiki worker (state dot: idle/working, current task type). Reuses
the same activity query.

## 6. Error handling

- Worker task failure → `complete(error=…)`, log, cooldown, continue. A
  poisoned task fails once and stays `failed` (no retry loop).
- Worker thread crash-guard: top-level `try/except` per iteration.
- No LLM key → summarize/tag never claimed by built-in workers (stay pending
  for external agents); UI unaffected.
- Activity endpoint returns `{workers: [], active: [], recent: []}` when the
  librarian is disabled (no 503, so the graph page never errors).
- Stale claims (crashed external agents) already requeue via
  `claim_timeout_seconds`; the activity view treats stale claims as inactive.

## 7. Testing

- **Backend (pytest, offline)**: `tests/test_librarian_worker.py` with a fake
  brain (deterministic summaries/tags/links): claim→execute→complete for each
  task type; note content/tags actually updated + reindexed; no-LLM worker
  claims only `link`; activity endpoint shapes for active/recent/disabled;
  manager reconcile on wiki create/delete.
- **E2E (Playwright against the dev servers)**: constellation view renders
  all wikis with labels; enqueue a tag task and observe the focus halo +
  status chip; click a node in another wiki → note page loads with `?wiki=`.

## 8. Out of scope

- WebSocket/SSE transport; multi-note batch tasks; digest/ingest task
  execution by built-in workers; per-worker pause/resume API; recall across
  wikis; saved graph layouts.
