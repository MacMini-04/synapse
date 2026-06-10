---
title: "Session: Paperclip Python PATH fix"
tags: [paperclip, python, path, homebrew, screen]
kind: note
session_id: 20260605_163129_a2e814
outcome: success
---

# Session: Paperclip Python PATH fix

**When:** June 05, 2026 ~04:19 PM  
**Session ID:** `20260605_163129_a2e814`  
**Outcome:** success  
**Source:** 20260605

## Summary
Paperclip's Hermes adapter was failing because it found Python 3.9.6 (system) instead of Python 3.11.15 (Homebrew). Root cause: Paperclip starts via screen in a non-login bash shell, so .zprofile PATH setup is skipped. Patched run.sh to eval brew shellenv before launching Paperclip.

## Key Points
- Error: 'Python 3.9.6 found — Hermes requires Python 3.10+'
- Root cause: screen non-login shell misses Homebrew PATH
- Fix: eval '$(/opt/homebrew/bin/brew shellenv)' in run.sh
- Adapter check in hermes-paperclip-adapter/dist/server/test.js ~line 66
- Also fixed DATABASE_URL env conflict for Paperclip

## Related
- [[projects/project-ecosystem.md]] — Part of the active project ecosystem
- [[user/operator-preferences.md]] — Operator context
