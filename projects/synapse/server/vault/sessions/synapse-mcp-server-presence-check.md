---
title: "Session: Synapse MCP server presence check"
tags: [synapse, mcp, startup, ollama]
kind: note
session_id: 20260609_104449_7b587e
outcome: success
---

# Session: Synapse MCP server presence check

**When:** June 09, 2026 ~10:44 AM  
**Session ID:** `20260609_104449_7b587e`  
**Outcome:** success  
**Source:** 20260609

## Summary
User asked if I could see the Synapse MCP server. Investigated why MCP tools weren't visible — discovered Synapse was down (port 8765 not listening). Walked through starting Synapse with local Ollama model (qwen3.5:4b-mlx).

## Key Points
- MCP tools only discovered at Hermes startup — need restart to see new MCP servers
- Synapse config already set to use local Ollama instead of Anthropic
- nohup .venv/bin/synapse --config config.yaml to start in background

## Related
- [[projects/project-ecosystem.md]] — Part of the active project ecosystem
- [[user/operator-preferences.md]] — Operator context
