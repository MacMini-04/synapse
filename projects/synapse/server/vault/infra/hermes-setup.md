---
title: Hermes Agent Infrastructure Setup
tags: [hermes, infra, macos, automation]
kind: note
---

# Hermes Agent Infrastructure

Mac mini 04 running macOS 26.4.1, primary orchestration node for local AI infrastructure.

## Core Services
- **Hermes Agent**: Main orchestration layer, default profile
- **Gateway daemon**: `ai.hermes.gateway` launchd service, required for cron dispatch
- **Cron jobs**: Multiple scheduled automations (mail poller, watchdogs)

## Key Profiles
- `default`: Primary operation profile
- Other profiles under `~/.hermes/profiles/<name>/` with isolated skills/plugins/cron/memories

## Important Conventions
- Interactive TUI does NOT dispatch cron jobs — only gateway daemon does
- iMessage CLI (`imsg`) is fully broken on macOS 26; use AppleScript/osascript path via `mail_imsg_send.py`
- Mail-agent cron jobs only fire when gateway daemon runs

## Storage
- `~/.hermes/skills/`: Reusable procedural knowledge
- `~/.hermes/state/`: Runtime state (locks, etc.)
- `~/.hermes/cron/`: Scheduled job definitions

## Hermes Agent Framework

**Source**: [[refs/a1f21ba7aff9]]

The Hermes Agent is an open-source AI agent framework developed by Nous Research.

### Core Features
- **Plugin System**: Extensible architecture for adding capabilities
- **Multi-provider Model Support**: Integration with diverse LLM providers
- **Persistent Memory**: Maintains state across sessions
- **Cron Jobs**: Scheduled background task dispatch
- **MCP Server Integration**: Tool and context protocol connectivity

### Technology Stack
- Python 3.11+
- YAML configuration files

### Components
| Component | Function |
|-----------|----------|
| TUI | Interactive session interface |
| Gateway Daemon | Background cron job dispatcher |
| Agent Runtime | Processes tools and LLM calls |

### Connections
This framework provides the agent runtime that may connect to MCP servers [[tools/mcp-servers.md]]. The persistent memory capabilities could integrate with neural memory systems [[concepts/spreading-activation.md]][[infra/synapse-neural-memory.md]]. Cron functionality aligns with mail poller automation patterns [[sessions/mail-poller-cron---duplicate-guard.md]]. Plugin system extensions may be related to skills workflows [[infra/hermes-skills-system.md]].
