---
title: Mac mini 04 System Facts
tags: [system, facts, mac-mini-04, macos, environment]
kind: note
---

# Mac mini 04 System Facts

Stable facts about the primary infrastructure node.

## Hardware
- **Host**: Mac mini (Mac mini 04)
- **OS**: macOS 26.4.1
- **User**: huntmm04
- **Home**: /Users/huntmm04
- **Timezone**: America/Chicago

## Hermes Installation
- **Profile**: default (active)
- **Home**: ~/.hermes/
- **Skills**: ~/.hermes/skills/
- **State**: ~/.hermes/state/ (locks, runtime state)
- **Cron**: ~/.hermes/cron/
- **Gateway**: ai.hermes.gateway (launchd service)

## Active Processes
- Hermes Agent sessions
- Gateway daemon (if installed)
- Synapse neural memory server (port 8765)
- iMessage LLM auto-reply daemon (when armed)

## Network
- Local services on localhost
- Ollama Cloud via http://localhost:11434/v1 proxy
- Synapse dashboard: http://localhost:8765

## Related
- [[infra/hermes-setup.md]]
- [[infra/macos-26-gotchas.md]]
