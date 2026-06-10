---
title: Synapse Neural Memory System
tags: [synapse, neural-memory, mcp, knowledge-graph, markdown]
kind: note
---

# Synapse — Neural Memory of Markdown Files

Self-hosted knowledge graph that treats markdown notes as neurons and links as synapses with weights. Exposed over MCP for coding agents.

## Architecture
- **Storage**: SQLite + sqlite-vec (notes, edges, queries, firings, embeddings)
- **Embeddings**: Local sentence-transformers (all-MiniLM-L6-v2, 384-dim)
- **Graph Engine**: Markdown parser, indexer (builds link/tag/semantic synapses)
- **Activation**: Spreading-activation recall — seed selection → decay/threshold/leak → ranked results
- **Learning**: Hebbian update on co-fired neurons (strengthen pathways that fire together)
- **Ingestion**: Claude Sonnet 4.6 reads uploads, converts to markdown notes + [[links]]

## MCP Interface
Mounted at /mcp (streamable HTTP) and also stdio (synapse --stdio).

Tools: recall, reinforce, ingest_text, add_note, get_note, stats

## REST API
- GET /api/stats — counts
- POST /api/recall — fire the network
- POST /api/ingest — text ingestion
- POST /api/upload — file upload
- GET /api/graph — full graph dump
- GET /api/notes — list notes

## Local Deployment
- Config: config.yaml (auth_token, paths, LLM provider)
- Vault: ./vault/ for markdown notes
- Database: ./data/synapse.db
- Server: FastAPI on port 8765
- Dashboard: React + Cytoscape at /

## Related
- [[infra/hermes-setup.md]] — Hermes orchestrates Synapse lifecycle
