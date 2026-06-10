---
title: Poller Component
tags: []
source: refs/e88877e23a4f
kind: note
---

# Poller Component

The poller reads from `~/Library/Messages/chat.db` via direct SQLite queries.

**Why it's necessary**: The native `imsg CLI` is broken on macOS 26 (both read and send hang or return empty; `imsg send` returns exit code 0 without actually delivering).

- Reliability concern: Native CLI unreliability necessitates this polling approach (#refs/e88877e23a4f #tags/mail-agent poller).

Source: [[refs/e88877e23a4f]]

