---
title: "Session: Testing recall API with Hebbian learning"
tags: [synapse, api, recall, hebbian, testing]
kind: note
session_id: 20260609_110812_addece
outcome: partial
---

# Session: Testing recall API with Hebbian learning

**When:** June 09, 2026 ~11:08 AM  
**Session ID:** `20260609_110812_addece`  
**Outcome:** partial  
**Source:** 20260609

## Summary
Comprehensive testing of Synapse REST API endpoints: recall (JSON and markdown), Hebbian learning via outcome feedback, text ingestion. Verified 56 synapses strengthened via Hebbian learning. Found ingest endpoint fails without ANTHROPIC_API_KEY.

## Key Points
- GET /api/recall?q=... returns fired neurons with activation scores
- GET /api/recall?format=markdown returns ready-to-paste markdown
- POST /api/recall/<id>/outcome with 'success' strengthens 56 synapses
- POST /api/ingest requires ANTHROPIC_API_KEY (Internal Server Error without it)

## Related
- [[projects/project-ecosystem.md]] — Part of the active project ecosystem
- [[user/operator-preferences.md]] — Operator context
