---
title: macOS 26 Specific Gotchas
tags: [macos, macos-26, gotchas, cli, imessage, cron]
kind: note
---

# macOS 26 Specific Gotchas

Running macOS 26.4.1 on Mac mini 04. Several CLI tools and behaviors changed.

## Broken Tools
- **imsg CLI (0.5.0)**: 
  - `imsg read` hangs or returns empty
  - `imsg send` returns rc=0 but does NOT deliver message
  - **Workaround**: Use AppleScript/osascript via `mail_imsg_send.py`

## Cron / Scheduling
- **Interactive TUI does NOT dispatch cron jobs**
  - Only the gateway daemon (`ai.hermes.gateway` launchd service) dispatches cron
  - Must run `hermes gateway install` to set up launchd service
  - Gateway must be running for any cron to fire

## System Info
- Host: Mac mini 04
- OS: macOS 26.4.1
- User: huntmm04
- Timezone: America/Chicago

## Related
- [[infra/hermes-setup.md]] — Gateway daemon setup
- [[automation/imessage-llm-auto-reply.md]] — Uses AppleScript workaround
