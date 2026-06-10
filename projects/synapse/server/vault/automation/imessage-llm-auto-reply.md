---
title: iMessage LLM Auto-Reply Daemon
tags: [imessage, automation, cron, llm, ollama, kimi-k2]
kind: note
---

# iMessage LLM Auto-Reply Daemon

Autonomous iMessage response system using Ollama Cloud + kimi-k2.6 for intelligent replies.

## Architecture
- **Poller**: Scans chat.db for unread messages from tracked senders
- **LLM Pipeline**: kimi-k2.6:cloud (Ollama Cloud) generates contextual responses
- **Sender**: AppleScript/osascript path (imsg CLI broken on macOS 26)
- **Watchdog**: Cron-monitored lock file at ~/.hermes/state/mail_imessage_poll.lock

## Current Status
- **Status**: RUNNING (PIDs 6452/6456/6494)
- **Armed**: 2026-06-05 (date 802369914967689216)
- **Provider**: Ollama Cloud — kimi-k2.6:cloud
- **Path verification**: LLM path verified live

## Key Implementation Details
- iMessage CLI (imsg) is fully broken on macOS 26: read hangs, send returns rc=0 without delivering
- Both poller AND mail_notify.py use the same AppleScript send path
- Cron job e2ca1525706b active for watchdog monitoring

## Related
- [[infra/hermes-setup.md]] — Hermes gateway required for cron dispatch
