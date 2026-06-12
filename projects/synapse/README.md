# Synapse

A **neural-network memory of markdown files**, exposed over MCP.

Upload any file → Claude Sonnet 4.6 reads it, converts it to markdown, merges it
into existing notes or creates new ones, and wires links (including a link back
to the original source file). Notes are **neurons**; links are **synapses** with
weights. When a coding agent needs information, it sends a query; Synapse **fires
neurons** via spreading activation, returns what lit up, and **saves the firing
sequence**. Recalls you mark useful **strengthen the pathways that fired together**
(Hebbian learning).

```
upload ──▶ extract ──▶ Claude Sonnet 4.6 ──▶ markdown notes + [[links]] ──▶ indexer ──▶ synaptic graph
query  ──▶ embed ──▶ seed neurons ──▶ spreading activation (decay/threshold/leak) ──▶ ranked recall + saved firing
feedback ─▶ Hebbian update on co-fired neurons (learned synapses)
```

## Wiki clusters (multi-brain)

One Synapse process can host many **isolated clusters of neurons** ("wikis").
Each wiki has its own SQLite DB, vault directory, learned weights, and recall
engine — nothing leaks between clusters. Every wiki can sync its vault with a
source:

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

## Quick start (Docker)

```bash
export ANTHROPIC_API_KEY=sk-ant-...        # powers ingestion (Claude Sonnet 4.6)
docker compose up --build
# open http://localhost:8765
```

The container persists everything under `./data` (`vault/` markdown, `refs/`
originals, `synapse.db`) and reads config from `./config/config.yaml` (seeded on
first run). Embeddings run locally (sentence-transformers) — no API key needed
for recall; the key is only for ingestion.

## Local development

Backend:
```bash
cd server
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
cp config.example.yaml config.yaml          # edit auth_token / paths
ANTHROPIC_API_KEY=sk-ant-... synapse --config config.yaml   # http on :8765
pytest                                        # offline — FakeEmbeddings, no API keys
```

Frontend (dev, proxies to the backend on :8765):
```bash
cd web && npm install && npm run dev          # http://localhost:5174
```

Build the dashboard for the backend to serve:
```bash
cd web && npm run build                       # -> web/dist (served at /)
```

## Using it from a coding agent (MCP)

The MCP server is mounted at `/mcp` (streamable HTTP) and also runs over stdio
(`synapse --stdio`). Add to your Claude Code MCP config (the **Settings** page in
the dashboard generates this with your token):

```json
{ "mcpServers": { "synapse": { "url": "http://localhost:8765/mcp",
  "headers": { "Authorization": "Bearer <token>" } } } }
```

Tools: **`recall`** (fire the network for a query), **`reinforce`** (teach it which
recalls were useful), `ingest_text`, `add_note`, `get_note`, `stats`,
`list_wikis` — all scoped by an optional `wiki` argument.

## Supported uploads

Text / markdown / code / CSV / JSON (read directly), **PDF** and **images**
(sent to Claude as native document / vision blocks), and **Office docs**
(`.docx` / `.pptx` / `.xlsx`, extracted locally then structured by the LLM).

## Architecture

- `server/synapse/storage` — SQLite + sqlite-vec (notes, edges, queries, firings, embeddings)
- `server/synapse/embeddings` — local sentence-transformers provider
- `server/synapse/graph` — markdown parser, indexer (builds link/tag/semantic synapses), graph builder, file watcher
- `server/synapse/activation` — spreading-activation engine, seed selection, recall orchestrator, Hebbian learning
- `server/synapse/ingest` — extract (any file → content), ingestor (Claude → note plan), apply, pipeline
- `server/synapse/wikis` — wiki cluster registry (one DB+vault per wiki), sync engines (local/git/s3), bridges, librarian queue
- `server/synapse/mcp_server` — FastMCP tools
- `server/synapse/api` — FastAPI REST for the dashboard
- `web/` — React + Vite + Cytoscape dashboard (Graph, Recall with firing playback, Upload, Notes, Settings)

## Verification

- `cd server && pytest` → full offline suite green (storage, parser, indexer,
  activation + inhibition + escalation, Hebbian learning, ingestion with a mocked
  Anthropic client, MCP tools, REST API, wiki isolation, bridges + merged graph,
  sync engines, source-mode reconcile, index notes, master wiki, events, and the
  HTTP librarian apply layer driven by a fake agent).
- `cd web && npm run build` → produces `web/dist`.
- `docker compose up --build` → dashboard + MCP at `http://localhost:8765`.
