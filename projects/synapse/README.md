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

Manage clusters from the dashboard nav (wiki picker) or Settings, or over HTTP:
`GET/POST /api/wikis`, `POST /api/wikis/{id}/sync`, `DELETE /api/wikis/{id}`.
Every API endpoint accepts `?wiki={id}` (default `default`); MCP tools take a
`wiki` argument. Admins can link clusters with directed **bridges**
(`POST /api/bridges`) which appear in the merged graph view (`/api/graph?wiki=__all__`).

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
pytest                                        # 23 tests, offline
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

- `cd server && pytest` → 38 passing tests (storage, parser, indexer, activation
  trace, Hebbian learning, ingestion with a mocked Anthropic client, MCP tools, REST API,
  wiki isolation, bridges + merged graph, sync engines, librarian lifecycle).
- `cd web && npm run build` → produces `web/dist`.
- `docker compose up --build` → dashboard + MCP at `http://localhost:8765`.
