---
title: Troubleshooting Guide
tags: []
source: refs/e88877e23a4f
kind: note
---

# Troubleshooting Auto-Replies

If auto-replies stop working, check:
1. Is the gateway daemon running? (`hermes gateway install`)
2. Is the daemon armed? (armed date must be set: `802369914967689216` 2026-06-05)
3. Is Ollama Cloud reachable?
4. Is the lock file stale? (`~/.hermes/state/mail_imessage_poll.lock`) (#refs/e88877e23a4f #tags/troubleshooting).

Source: [[refs/e88877e23a4f]]

