---
title: "Session: Synapse MCP visibility and tool configuration"
tags: [synapse, mcp, tools, configuration]
kind: note
session_id: 20260609_104948_ab3987
outcome: success
---

# Session: Synapse MCP visibility and tool configuration

**When:** June 09, 2026 ~10:49 AM  
**Session ID:** `20260609_104948_ab3987`  
**Outcome:** success  
**Source:** 20260609

## Summary
Deep dive into why Synapse MCP tools weren't showing in the tool list. Discovered that Hermes only discovers MCP servers at session startup. Restarted Hermes TUI after starting Synapse — tools appeared. Verified synapse_recall, synapse_stats, etc. worked.

## Key Points
- MCP server must be running BEFORE Hermes session starts
- MCP tools: synapse_recall, synapse_reinforce, synapse_ingest_text, synapse_add_note, synapse_get_note, synapse_stats
- Streamable HTTP transport at /mcp endpoint

## Related
- [[projects/project-ecosystem.md]] — Part of the active project ecosystem
- [[user/operator-preferences.md]] — Operator context
