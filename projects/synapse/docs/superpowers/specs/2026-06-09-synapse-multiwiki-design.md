# Synapse: Multi-Wiki Clusters, Sync Sources, Librarian, Perf & UI — Design

Date: 2026-06-09. Source requirements: `~/Desktop/Synapse_TODO.md` + user direction:
each wiki is an **isolated cluster of neurons** that can sync with a GitHub repo,
an S3 bucket, or a local folder.

## 1. Recall 500 fix (DONE)

Root cause: `engine_v2._load_or_init_heads()` reshaped persisted `head_*` blobs
(saved when the graph had 43 nodes) into the new 45-node shape → `ValueError` →
500 on every recall. Fix: validate blob byte-length (`n*n*4`) before reshape;
re-init + log warning on mismatch (same size guard on `type_gate`). Recall routes
now log full tracebacks and return `{"detail": "recall failed: ..."}`.
Regression test: `test_recall_survives_graph_growth`.

## 2. Multi-wiki architecture: isolation by construction

**Decision: one SQLite DB + vault dir per wiki** (not `wiki_id` columns).
Rationale: the entire existing stack (repos, indexer, recall engine, learned
weights, watcher) operates on a `(conn, vault_root)` pair. Giving each wiki its
own pair gives airtight isolation with near-zero changes to core modules, and
satisfies "isolated clusters". Namespacing one DB would touch every SQL query
(high regression risk) and leak learned weights (`edge_learned_weights` is keyed
`head_{h}` globally).

### WikiContext registry
- `synapse/wikis/registry.py`: `WikiContext` = `(wiki_id, name, cfg, conn, repos,
  indexer, recall_engine, vault_root, refs_dir, watcher, sync)`.
- `WikiRegistry` built at startup; holds `meta.db` connection + dict of contexts.
- **Default wiki**: id `default`, uses the existing `config.yaml` vault/db paths.
  Created in `meta.db` on first boot. Existing data untouched → full back-compat.
- New wikis live under `data/wikis/{wiki_id}/` → `vault/`, `refs/`, `synapse.db`.
  Exception: `local`-sync wikis use the configured folder directly as vault root.
- One shared embedding provider across wikis (same model). One auto-wiring
  daemon thread iterating all contexts. One VaultWatcher per wiki.

### meta.db (shared, at `data/meta.db`)
```sql
CREATE TABLE wikis (
  id TEXT PRIMARY KEY,            -- slug
  name TEXT NOT NULL,
  color TEXT DEFAULT '#3dbaaa',   -- cluster accent in UI
  sync_type TEXT DEFAULT 'none',  -- none | local | git | s3
  sync_config TEXT DEFAULT '{}',  -- JSON, see §3
  sync_status TEXT DEFAULT '{}',  -- JSON: {state, detail, last_sync_at, last_ok_at}
  created_at REAL
);
CREATE TABLE bridges (
  id TEXT PRIMARY KEY,
  from_wiki TEXT NOT NULL, from_note TEXT NOT NULL,
  to_wiki TEXT NOT NULL,   to_note TEXT NOT NULL,
  weight REAL DEFAULT 1.0,
  granted_by TEXT, granted_at REAL,
  UNIQUE (from_wiki, from_note, to_wiki, to_note)
);
CREATE TABLE librarian_queue (          -- §4, per TODO schema + wiki_id
  id TEXT PRIMARY KEY,
  wiki_id TEXT NOT NULL DEFAULT 'default',
  task_type TEXT NOT NULL,              -- summarize | tag | link | ingest | digest
  payload TEXT NOT NULL,                -- JSON
  status TEXT DEFAULT 'pending',        -- pending | claimed | done | failed
  claimed_by TEXT, claimed_at REAL, completed_at REAL,
  result TEXT, error TEXT,
  created_at REAL DEFAULT (unixepoch())
);
```

### API contract (the coordination artifact — frontend relies on this)
All **existing** endpoints gain an optional `?wiki={id}` query param
(default `default`) — no breaking changes; MCP tools gain an optional `wiki`
argument. New endpoints:

- `GET /api/wikis` → `[{id, name, color, sync_type, sync_status:{state, detail,
  last_sync_at}, stats:{notes, synapses}}]`
- `POST /api/wikis` body `{id?, name, color?, sync?: {type: 'none'|'local'|'git'|'s3',
  ...config}}` → wiki json (initial sync/import kicked off synchronously for git/s3
  clone errors to surface; 409 on duplicate id)
- `DELETE /api/wikis/{id}` (default wiki is undeletable → 400; removes context,
  meta row, bridges; data dir left on disk for safety)
- `POST /api/wikis/{id}/sync` → trigger sync now → updated sync_status
- `GET /api/bridges?wiki={id}` → bridges touching that wiki
- `POST /api/bridges` `{from_wiki, from_note, to_wiki, to_note, weight?}`
- `DELETE /api/bridges/{bridge_id}`
- `GET /api/graph?wiki=__all__` → merged graph: every node gets `wiki` field;
  bridge edges appear with `type: "bridge"`.
- Librarian (§4): `GET /api/librarian/tasks`, `POST /api/librarian/complete/{id}`,
  `POST /api/librarian/tasks`, `GET /api/librarian/queue`.

Bridges are admin-created directed edges; with a single auth token, every token
holder is admin (`granted_by` records the literal string `token`). Recall stays
per-wiki (activation does not cross bridges in this phase); bridges render in
the merged graph view.

## 3. Sync sources (`synapse/wikis/sync.py`)

`sync_config` JSON per type; pull-first, last-writer-wins on pull:
- **local**: `{path}` — wiki vault root *is* that folder (indexed in place,
  watcher picks up edits). "Sync" = rescan.
- **git**: `{url, branch?, push?}` — vault root is a clone under the wiki dir.
  Sync = `git pull --rebase` (clone if missing); if `push` true, `git add -A`,
  commit (`synapse sync`), `git push`. Uses git CLI via subprocess; auth relies
  on the user's ambient git credentials.
- **s3**: `{bucket, prefix?, push?}` — sync = `aws s3 sync s3://bucket/prefix vault`
  (and reverse when `push`). Uses aws CLI if on PATH, else boto3 if importable,
  else sync_status state=`error` with a clear detail message.

After every pull: `indexer.scan_vault()` + graph invalidation. Background thread
syncs all non-`none` wikis every `wikis.sync_interval_seconds` (default 300).
Sync never raises into callers: failures land in `sync_status`.

## 4. Agent librarian (HTTP polling, per TODO §6)

- `GET /api/librarian/tasks?wiki=&agent=&types=` → atomically claims and returns
  the next pending task (oldest first) or `204`-style `{task: null}`. Claims older
  than `librarian.claim_timeout_seconds` (600) are re-queued lazily on poll.
- `POST /api/librarian/complete/{task_id}` `{result?} | {error?}` → done/failed.
- `POST /api/librarian/tasks` `{wiki_id?, task_type, payload}` → enqueue (UI/agents).
- `GET /api/librarian/queue?wiki=&limit=` → dashboard listing.
- Auto-enqueue on ingest: notes created without tags → `tag` task; uploaded
  references → `summarize` task. Dedupe: skip if an open task of same
  type+note exists.

## 5. Recall performance (TODO §5)

- `build_graph(use_cache=True)` in the recall path; cache key per-DB id, not
  the current single global key.
- Engine reuse: fingerprint `(COUNT notes, MAX indexed_at, COUNT edges,
  TOTAL(weight))`; rebuild `GraphEngine` only when the fingerprint changes —
  replaces the current "drop engine after every Hebbian write" behavior.
- Query-embedding LRU (size 256) keyed by query text.
- `seeds.select_seeds` fetches the notes list once (currently 3×).
- Concurrency: recall routes are sync `def` → FastAPI already runs them in a
  threadpool; event loop stays free. ProcessPool rejected: GraphEngine holds the
  SQLite conn (unpicklable) and mutates learned state. Warm-start across queries
  deferred (correctness risk > value at current graph sizes).
- Targets: warm < 200ms (already ~25ms after engine reuse), cold < 800ms excluding
  first model load.

## 6. Frontend (TODO §3 + §4 + wiki UI)

- **Wiki switcher** in nav: pill dropdown listing clusters (color dot + sync badge
  ✓/⟳/!); switching sets localStorage `synapse_wiki`, axios interceptor appends
  `?wiki=` to every `/api` request, react-query cache invalidated. "Manage
  clusters" panel in Settings: create wiki (name, color, sync source form), sync
  now, delete.
- **Light theme**: `[data-theme="light"]` CSS variable layer; toggle in nav +
  Settings; persisted; respects stored preference before first paint.
- **Route transitions**: page container keyed by pathname, fade/slide via CSS.
- **Graph loading**: pulsing synapse-logo skeleton overlay until R3F `onCreated`
  + data ready.
- **Node tooltips**: click pins the tooltip (title + snippet fetched via
  `['note', id]` + Open link); Esc/click-elsewhere unpins.
- **Empty states**: Recall idle shows last-recall stats (from `/api/recalls`) and
  a faint ambient graph instead of placeholder copy.
- **Mobile**: nav collapses (wraps + compact pills) under 720px; graph canvas
  height reduces; pages single-column; node list under graph on small screens.
- **Idle firing** (all client-side in `SynapseGraph3D`): every 3–5s a random node
  + its neighbors pulse gold and decay; ~16 ambient signal packets glide along
  edges (color by edge type, speed ∝ weight); global sine "breathing" on node
  brightness; last recall's pattern lingers as a 10%-opacity ghost.

File ownership for parallel work: `SynapseGraph3D.tsx` belongs to the idle-firing
track **only**; everything else in `web/src` belongs to the UI track.

## 7. Testing

- Backend: wikis CRUD + isolation (note in A invisible in B), bridges CRUD +
  merged graph, librarian claim/complete/timeout, local sync (tmp dir), git sync
  (local bare repo fixture, offline), engine fingerprint reuse. S3 covered by
  config-validation test only (no network).
- E2E: pytest green, `npm run build`, live curl pass, Playwright screenshots
  (dark/light, desktop/mobile, graph idle animation).
