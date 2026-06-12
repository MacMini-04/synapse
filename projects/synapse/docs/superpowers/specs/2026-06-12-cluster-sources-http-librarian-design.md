# Cluster Sources, HTTP-Only Librarian, Indexes & Master Wiki — Design

**Date:** 2026-06-12
**Status:** approved (design reviewed section-by-section with the user)

## 1. Goal

Seven user-visible capabilities:

1. **Clusters formed from a GitHub repo, S3 bucket, or local path use the raw
   files already in there** — every file (code, PDF, anything) becomes a
   reference with a stored original, kept in **live sync** with the source.
2. **The librarian extracts markdown for every raw file** — one "file note"
   per file detailing its contents, plus optional concept notes.
3. **A real Index note per cluster** — the glowing orb at the cluster center
   is backed by `index.md`: a list with links of all files and markdown notes
   in the cluster. Server-generated listing, agent-enriched descriptions.
4. **A master wiki at the constellation center** — its master index marks
   every cluster and everything inside them; a **master librarian** curates
   the constellation (catalog, cross-cluster bridges, digests, duplicate /
   contradiction reports).
5. **A live log** of what was ingested, created, deleted — persistent events
   table + right-side activity panel on the Graph page.
6. **Retrieval mimics the brain more closely** — lateral inhibition,
   consolidation/replay, local-first recall that escalates constellation-wide
   only for large situations, and **every recall result links to the source
   documents the data was distilled from**.
7. **The librarian is powered over HTTP** — external agents claim jobs with a
   GET, post finished work back, and the server applies it. No built-in LLM
   workers remain.

## 2. What exists today (load-bearing facts)

- **Wikis = clusters** with isolated DB + vault (`server/synapse/wikis/registry.py`);
  shared `meta.db` holds `wikis`, `bridges`, `librarian_queue`.
- **Sync sources already exist** (`server/synapse/wikis/sync.py`): `local`,
  `git`, `s3`, with pull/push loops and `sync_status` JSON — but they treat
  the source as a *markdown vault*; raw files are ignored.
- **The HTTP claim/complete contract already exists**
  (`server/synapse/wikis/librarian.py`, routes in `server/synapse/api/`):
  `GET /api/librarian/tasks?wiki=&agent=&types=` atomically claims the oldest
  pending task; `POST /api/librarian/complete/{task_id}` records result JSON;
  stale claims (default 600s) auto-requeue. Task types: summarize, tag, link,
  ingest, digest.
- **Built-in workers** (`server/synapse/wikis/worker.py`): one daemon thread
  per wiki + `LibrarianBrain` (LLM). These executed summarize/tag/link and
  *applied* the results themselves. They are removed by this design.
- **Upload ingestion** (`server/synapse/ingest/`): `extract.py` already
  handles text/code, PDFs (native Claude document blocks), images, DOCX/PPTX/
  XLSX; `pipeline.py` stores originals in refs_dir as `{ref_id}__{name}`,
  writes `refs/{ref_id}.md` reference notes (`kind: reference`), enforces
  backlinks (`apply.py:_ensure_backlink`), guards path traversal
  (`_safe_abs`). Notes carry `source_ref` frontmatter.
- **Graph UI** (`web/src/components/SynapseGraph3D.tsx`): constellation mode
  positions each wiki on a Fibonacci sphere on a ring; a synthetic
  `__index__` node already anchors each cluster center and the origin;
  librarian activity is polled every 2s (`web/src/pages/Graph.tsx`).
- **Recall** (`server/synapse/activation/`): spreading activation with
  multi-head attention, refractory periods, adaptive thresholds, Hebbian
  learning (`engine_v2`), hybrid seeds, auto-wiring daemon. Recall is
  **per-wiki only**; results carry no source-document links.
- Tests are fully offline (56 passing): `FakeEmbeddings` + `FakeAnthropic` in
  `server/tests/conftest.py`.

## 3. Decisions made with the user

| Question | Decision |
|---|---|
| Source relationship over time | **Live sync** — periodic pull, diff, re-extract, mark deletions |
| Who runs librarian jobs | **HTTP agents only** — built-in LLM workers retired |
| Index note ownership | **Server-generated listing + agent enrichment** |
| Master librarian role | **Full constellation curator** — catalog + bridges + digests + duplicate/contradiction reports |
| Brain-like retrieval | Quality first (inhibition, consolidation); **cross-cluster only for large situations**; **recall results must link to source documents** |
| Live log placement | **Right-side panel on the Graph page** |
| Architecture | **Extend existing wiki/sync machinery** (approach 1) |

## 4. Approaches considered

**A. Extend the existing wiki/sync machinery (chosen).** Server owns
source-watching and diffing inside the existing sync loop; agents own all LLM
work via the existing queue. Smallest new surface; reuses registry, queue,
bridges, refs storage, constellation UI.

**B. Standalone collector daemon.** A second process mirrors sources and
feeds the server over HTTP. Cleaner isolation but a second deployable and a
duplicate of credentials/sync code the server already has. Rejected.

**C. Agents do everything (enumeration + diffing as jobs).** Most flexible,
but the cluster's basic correctness would depend on an agent being online;
diffing is cheap and deterministic. Rejected.

## 5. Backend design

### 5.1 Source-mode sync (`wikis/sync.py`, new `wikis/sources.py`)

`SyncSpec` gains `mode: "vault" | "source"` (default `vault` — existing wikis
unchanged). For `mode: source`:

- **Pull** into staging dir `data/wikis/{id}/source/` using the existing
  git/s3/local pull code. Source mode is **pull-only**; push is disabled.
- **Reconcile** against a new per-wiki table `source_files`:

  ```sql
  CREATE TABLE source_files (
    path TEXT PRIMARY KEY,        -- source-relative path
    content_hash TEXT NOT NULL,   -- sha256 of bytes
    size INTEGER NOT NULL,
    ref_id TEXT NOT NULL,         -- deterministic: sha1("ref:{wiki}:{path}")[:12]
    state TEXT NOT NULL,          -- active | deleted_upstream | skipped | failed
    extracted_hash TEXT,          -- content_hash the current file note reflects
    last_seen REAL NOT NULL
  );
  ```

  - **New file** → copy original to refs dir (`{ref_id}__{slug}`), write
    reference note `refs/{ref_id}.md` (frontmatter: `original`, `stored`,
    `source_path`, `source` URL/commit), enqueue `extract`, emit
    `file_ingested`.
  - **Changed file** (hash differs) → update stored bytes + hash; since
    `extracted_hash != content_hash` the note is stale → enqueue `extract`,
    emit `file_updated`.
  - **Removed upstream** → keep ref + file note, set `state =
    deleted_upstream`, flag in index, emit `file_removed`. Nothing is
    silently destroyed.
- **Filters** (per-cluster `include`/`exclude` globs in the sync spec, with
  defaults): respect `.gitignore` for git sources; always skip `.git`,
  `node_modules`, `.venv`, `dist`, `build`, `__pycache__`, hidden files;
  binaries with no extractor become reference-only rows (`state: skipped`
  for extraction, still listed in the index); per-file cap 25 MB; if one
  reconcile finds > 500 new files it processes in batches across sync ticks
  and emits an event saying so.
- **File-note contract**: each raw file maps to exactly one note at
  `files/<source-path>.md` (directories mirrored, filename slugified, e.g.
  `files/src/main.py.md`). The server is the only writer of file-note
  frontmatter — `kind: note` and `source_ref` are fixed; `title`/`tags`
  are set from the extract result. The extract apply step writes the body.
  Mapping file ↔ note is deterministic, so provenance is by construction.
- Reconcile runs holding `ctx.sync_lock` (same as today's sync).

### 5.2 Librarian: HTTP-only queue + server-side apply

**Removed:** `LibrarianWorkerManager`, `LibrarianWorker` thread loop,
`LibrarianBrain`, and `librarian.workers_enabled` config. `cfg.llm.*` remains
solely for the synchronous upload-ingest pipeline.

**Kept/extended endpoints:**

- `GET /api/librarian/tasks?wiki=&agent=&types=&wait=` — atomic claim
  (existing) plus optional `wait` (≤ 60s) long-poll: holds the request until
  a task is available or the wait expires, so agents do not hammer the
  server.
- `POST /api/librarian/complete/{task_id}` — now runs a **typed apply
  layer**: the result is validated against the task type's schema, applied
  server-side (file writes via `ctx.indexer` under `ctx.sync_lock`,
  reindex, events). Invalid results → **422 with reason; the task stays
  claimed** so the agent can fix and re-post (or time out back to pending).
  Errors (`{"error": "..."}`) mark the task failed.
- `GET /api/librarian/help` — machine-readable contract: every task type
  with payload shape, result schema, and a worked example, plus auth notes.
  A cold agent needs nothing out-of-band: poll, read, work.
- `POST /api/librarian/tasks` (existing) — manual enqueue stays.

**Task types and result schemas (applied by the server):**

| type | scope | payload (server → agent) | result (agent → server) | apply |
|---|---|---|---|---|
| `extract` | cluster | `ref_id`, `source_path`, `download_url`, `media_hint`, `text_excerpt`, `note_path` | `{title, tags, body, concepts?: [{action: create\|append, path, title?, tags?, body}]}` | write/replace file-note body; apply concept ops (ingest-plan shape, backlinks enforced); set `extracted_hash` |
| `enrich_index` | cluster/master | `index entries` (paths + titles) | `{overview, entries: {key: one_liner}}` | merge into agent region of `index.md` |
| `summarize` | cluster | note id + content | `{summary}` | upsert Summary section (old worker logic moves here) |
| `tag` | cluster | note id + content | `{tags}` | merge tags into frontmatter |
| `link` | cluster | note id + embedding candidates | `{links: [paths]}` | append Related section |
| `bridge` | master | new/changed notes across wikis + candidates | `{bridges: [{from_wiki, from_note, to_wiki, to_note, weight?, reason}]}` | validate notes exist, create bridges, events |
| `digest` | master | window of events + new notes since last digest, date stamp | `{title, body}` | write `digests/{date}.md` in master |
| `curate` | master | candidate duplicate/similar note pairs across wikis | `{findings: [{kind: duplicate\|contradiction, notes, explanation}]}` | write `reports/curation-{date}.md`, events |

**Master job scheduling** (server-enqueued, config knobs under
`librarian.master`): `digest` weekly; `bridge` and `curate` when ≥ N new
notes since the last run (default 25) or daily, whichever first.
`enqueue_if_absent` dedupes, as today.

**Upload path:** the synchronous upload→Claude pipeline is unchanged when an
LLM key is configured; with **no key, uploads now enqueue an `extract` job
instead of returning 503**.

### 5.3 Index notes (`kind: index`)

Every wiki gets `index.md` with frontmatter `kind: index` (new kind value;
graph payload exposes it). Body has two marker-delimited regions:

```markdown
<!-- synapse:listing:start -->   (server-owned, regenerated)
<!-- synapse:listing:end -->
<!-- synapse:enrichment:start -->  (agent-owned, merged by entry key)
<!-- synapse:enrichment:end -->
```

- **Listing region** (deterministic, regenerated on file/note create, update,
  delete, and sync): *Files* section — every `source_files` row: link to the
  file note, link to the stored original (`/files/{stored}`), flags
  (`deleted upstream`, `extraction pending`, `extraction failed`,
  `skipped (binary)`); *Notes* section — concept notes; counts; last-sync
  line. Regeneration is idempotent and never touches the enrichment region.
- **Enrichment region**: overview paragraph + one-liners per entry, written
  by `enrich_index` apply, merged by key so listing regen and enrichment
  never clobber each other. The server enqueues `enrich_index` when entries
  exist without one-liners (debounced).
- The index note is excluded from `extract`/`summarize`/`tag` queues.

### 5.4 Master wiki + master librarian

- Reserved wiki id **`master`**, auto-created at startup if missing
  (`registry.ensure_master()`); cannot be deleted from the API; excluded
  from the cluster ring in the UI (it is the center).
- Master `index.md` (same two-region structure): catalog of every cluster —
  name, color, source (repo/bucket/path), counts, sync state, link to the
  cluster's index — followed by the cluster's full inventory of files and
  notes as cross-wiki links (`/note/{id}?wiki={wiki}`). If a cluster exceeds
  200 entries, its block lists per-folder rollups with counts plus an
  explicit "full list in the cluster index" link — stated, never silent.
  Regenerated on the same triggers as cluster indexes (any wiki's change
  marks master dirty; a debounced regenerator in the sync loop rebuilds it).
- **Structural bridges**: master index ↔ every cluster index, auto-created
  and auto-pruned with wikis (fixed weight 1.0, edge type `bridge`).
- Master librarian = the same HTTP queue with `wiki=master` tasks
  (`enrich_index`, `bridge`, `digest`, `curate`).

### 5.5 Events (live log)

New `events` table in `meta.db`:

```sql
CREATE TABLE events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  wiki_id TEXT NOT NULL,
  kind TEXT NOT NULL,    -- file_ingested|file_updated|file_removed|note_created|note_updated|
                         -- note_deleted|index_updated|task_queued|task_claimed|task_completed|
                         -- task_failed|bridge_created|wiki_created|wiki_deleted|sync_started|
                         -- sync_finished|digest_written|curation_written
  actor TEXT NOT NULL,   -- "server" | "agent:{name}"
  subject TEXT,          -- path / note id / ref id / task id
  line TEXT NOT NULL,    -- human-readable one-liner
  meta TEXT              -- JSON details
);
```

- Emitted from: source reconciler, apply layer, queue lifecycle, registry
  create/delete, index regenerator, bridge creation, sync loop.
- `GET /api/events?wiki=&kinds=&since_id=&limit=` — cursor (`since_id`)
  pagination; UI polls every 2s with the last seen id (cheap; consistent
  with the app's polling-only transport).
- Retention: prune to `events.max_rows` (default 20 000), oldest first, on a
  sync-loop tick.
- The graph's fire-glow/afterglow effects key off events (replacing the 20s
  `recent` window heuristic); `GET /api/librarian/activity` keeps working
  but its `workers` array is replaced by **active agents** derived from
  claimed tasks.

### 5.6 Recall: provenance, inhibition, consolidation, escalation

- **Provenance (hard contract):** every recall result includes
  `sources: [{ref_id, original_name, source_path, download_url,
  reference_note}]`, resolved from the note's `source_ref` plus one hop
  through backlinks to `refs/*` and `files/*` notes. `format=markdown`
  appends a `Sources:` line of links per result; the MCP recall tool returns
  the same fields. A recall response is never unattributed.
- **Lateral inhibition** (`engine_v2`, config `recall.inhibition`): after
  each activation step, the top-k firing nodes (default: fraction 0.2 of
  firers, min 3) suppress non-winners by scaling their activation
  (default strength 0.5). Enabled by default in both scopes; config holds
  `enabled`, `top_fraction`, `strength`.
- **Consolidation/replay** (auto-wiring daemon): periodically re-fires the
  pathways of recent `success` recalls and applies Hebbian updates at
  `lr_replay` (default 0.25 × normal lr); unused edges keep decaying via
  the existing pruning. The graph reorganizes between sessions.
- **Escalation** (`recall.escalation`): recall runs cluster-local first;
  it re-runs over the merged `__all__` graph (bridges included) only when
  the caller passes `scope=all` **or** the local result is weak (top
  activation < `min_confidence`, default 0.3, or results <
  `min_results`, default 3). The response carries `scope:
  "local" | "constellation"` so the caller always knows.

## 6. API surface (new/changed)

| Method + path | Change |
|---|---|
| `GET /api/librarian/tasks` | + `wait` long-poll param |
| `POST /api/librarian/complete/{id}` | typed validation + server-side apply; 422 keeps task claimed |
| `GET /api/librarian/help` | **new** — machine-readable agent contract |
| `GET /api/events` | **new** — cursor-paginated event feed |
| `GET /api/recall` | + `scope` param; results gain `sources[]` and response gains `scope` |
| `POST /api/wikis` | sync spec accepts `mode: source`, `include`, `exclude` |
| `GET /api/librarian/activity` | `workers` → `agents` (derived from claims) |

Auth unchanged: bearer / `X-Synapse-Token` / `?token=` (`api/auth.py`).

## 7. Frontend design

- **Cluster index orbs** (`SynapseGraph3D.tsx`): the `__index__` anchor is
  backed by the real index note — rendered as a larger glowing gold orb
  (existing underlay/halo system), breathing ring, click opens the index
  note; pinned card shows counts + sync state + flags.
- **Master orb**: at the origin, visually dominant; card lists every cluster
  with stats; click opens the master index. zIndexRange [50, 15] (reserved
  above cluster labels).
- **Activity panel** (`Graph.tsx`): right-side panel, ~300px, scrollable
  feed from `/api/events` (2s cursor poll): color-coded verbs, filter chips
  (cluster, kind), auto-scroll pausing on hover, collapse toggle. Header
  chip shows active agents (e.g. "2 agents working").
- **Recall page**: each result renders source chips (file icon + name) →
  original download and file note.
- **Settings**: cluster creation form gains mode `source` (repo URL /
  bucket / path + include/exclude globs); librarian section drops the
  workers toggle, shows the agent contract: endpoint, token, and a
  copy-paste curl example (claim → complete).
- All new motion respects the existing reduced-motion flag.

## 8. Error handling

- Apply layer: schema validation + `_safe_abs` path guarding on every
  agent-supplied path; 422 + reason on bad results; task stays claimed
  (agent retries or claim times out back to pending).
- `extract` failures: re-queued up to 3 attempts (attempt count in
  payload), then `source_files.state = failed`, index flags the file,
  `task_failed` event records why.
- Sync failures: continue landing in `sync_status` (never raise) and now
  also emit `sync_finished` events with the error.
- Reconcile/apply/regenerate all hold the per-wiki `sync_lock`; master
  regeneration takes wiki locks one at a time (read-only per wiki).
- Index regeneration is idempotent; a crash mid-write is healed by the next
  regeneration tick.

## 9. Testing

Offline pytest, as today (FakeEmbeddings; no LLM needed — the librarian has
no built-in brain anymore). A **fake agent** test helper drives the real
HTTP claim/complete cycle via the FastAPI test client.

- Source reconcile: add/change/delete diffing, deterministic ref ids,
  filters (.gitignore, globs, binary skip, size cap), batch cap event.
- Apply layer: every task type's happy path + schema rejection (422, task
  stays claimed) + path traversal rejection.
- Index: listing regeneration idempotency; enrichment merge survives
  regeneration; flags (deleted upstream / pending / failed).
- Master: auto-creation, undeletable, catalog content, >200-entry rollup,
  structural bridges created/pruned with wikis.
- Events: emission at every point in §5.5, cursor pagination, retention
  pruning.
- Recall: `sources[]` resolution (direct + one-hop), markdown `Sources:`
  lines, escalation triggers (low confidence, few results, explicit
  `scope=all`), `scope` field, inhibition math (winners kept, losers
  scaled), replay applies `lr_replay` updates.
- Removal: built-in worker tests replaced by fake-agent equivalents.

Web: manual verification with screenshots (existing practice).

## 10. Out of scope

- WebSockets/SSE (polling stays; endpoint shapes leave room).
- Per-agent auth tokens / capability scoping (single shared token).
- Pushing extracted notes back to the source repo/bucket.
- Vector store replacement, embedding model change.
- Automatic conflict *resolution* (curation reports only flag).
