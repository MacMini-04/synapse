---
title: MCP Server Management
tags: [mcp, model-context-protocol, tools, integration]
kind: note
---

# MCP Server Management

Hermes uses Model Context Protocol (MCP) to extend capabilities via external tools.

## Synapse MCP Server
- **Endpoint**: http://localhost:8765/mcp (streamable HTTP)
- **Auth**: Bearer token from config.yaml
- **Also**: stdio mode via `synapse --stdio`
- **Tools**: recall, reinforce, ingest_text, add_note, get_note, stats

## Native MCP Client
- Built into Hermes, configure servers in config.yaml
- Automatic tool discovery from connected MCP servers
- Servers can use stdio (subprocess) or HTTP transports

## Key Patterns
- MCP servers expose tools that LLM can invoke
- Synapse MCP gives coding agents access to neural memory
- FastMCP session manager requires manual lifespan management when mounted in FastAPI

## Related
- [[infra/synapse-neural-memory.md]] — The MCP server itself
- [[infra/hermes-setup.md]] — Hermes manages MCP lifecycle
