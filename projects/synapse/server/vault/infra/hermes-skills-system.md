---
title: Hermes Skills System
tags: [hermes, skills, procedural-memory, reusable, workflows]
kind: note
---

# Hermes Skills System

Reusable procedural knowledge stored in `~/.hermes/skills/`. Skills encode exact commands, pitfalls, and workflows.

## Key Active Skills
- **exo-cluster-management**: SSH creds, API patterns, RDMA/TP debugging for EXO cluster
- **hermes-agent**: Configuration, troubleshooting, CLI commands for Hermes itself
- **native-mcp**: MCP server connection, stdio/HTTP transports, tool discovery
- **email**: AgentMail inboxes, Himalaya IMAP client

## Skill Format
- YAML frontmatter + markdown body
- Stored under `~/.hermes/skills/` or category subdirectories
- Pinned skills protected from deletion
- Can reference linked files: `references/`, `templates/`, `scripts/`, `assets/`

## When to Create Skills
- Complex task succeeded (5+ calls)
- Errors overcome with specific fix
- Non-trivial workflow discovered
- User-corrected approach worked

## Related
- [[infra/hermes-setup.md]] — Skills storage location
- [[projects/project-ecosystem.md]] — Lists all key skills
