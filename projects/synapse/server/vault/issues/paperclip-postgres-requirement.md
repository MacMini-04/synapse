---
title: Paperclip Self-Hosted PostgreSQL Requirement
tags: [paperclip, postgres, deployment, gotcha]
kind: note
---

# Paperclip Self-Hosted PostgreSQL Gotcha

`npx paperclipai onboard` requires PostgreSQL 15+. Fails on PG14 due to NULLS NOT DISTINCT constraint syntax.

## Key Issue
- Constraint: NULLS NOT DISTINCT is PG15+ syntax
- On PG14: schema creation fails with syntax error
- **Solution**: Upgrade to PostgreSQL 15+ or use managed instance

## Environment Variable Conflict
- Paperclip honors DATABASE_URL from parent environment
- This overrides its own config.json connection string
- **Fix**: unset DATABASE_URL before running if targeting a different database

## Deployment
- Self-hosted via `npx paperclipai onboard`
- Requires Node.js runtime

## Related
- [[infra/hermes-setup.md]] — Hermes manages Paperclip deployment
