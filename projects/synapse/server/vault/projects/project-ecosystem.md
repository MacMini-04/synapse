---
title: Active Project Ecosystem
tags: [projects, overview, ecosystem, mac-mini-04]
kind: note
---

# Active Project Ecosystem — Mac mini 04

Overview of all active infrastructure, projects, and automations running on this machine.

## Core Infrastructure
- **Hermes Agent**: Orchestration layer, default profile, manages all automations
- **Synapse**: Neural markdown memory (this system) — port 8765
- **Gateway Daemon**: ai.hermes.gateway launchd, cron dispatcher

## AI / ML Systems
- **iMessage Auto-Reply**: LLM-powered iMessage daemon (Ollama Cloud + kimi-k2.6)
- **EXO Cluster**: Distributed inference across Mac Studio nodes (Node 04 has RDMA issues)
- **Paperclip**: Self-hosted AI assistant (PG15+ required)

## Projects
- **Mail Processing**: Automated physical mail scan processing (Huntington ERP submodule)
- **Synapse**: Neural knowledge graph (notes as neurons, links as synapses)

## Key Skills
- exo-cluster-management: SSH creds, API patterns, RDMA/TP debugging
- hermes-agent: Hermes configuration and troubleshooting
- native-mcp: MCP server management

## Important System Facts
- macOS 26.4.1 on Mac mini 04
- America/Chicago timezone
- iMessage CLI broken — use AppleScript path
- Interactive TUI does NOT dispatch cron — gateway daemon required

## Related
- [[infra/hermes-setup.md]]
- [[infra/exo-cluster.md]]
- [[infra/synapse-neural-memory.md]]
- [[automation/imessage-llm-auto-reply.md]]
- [[issues/paperclip-postgres-requirement.md]]
