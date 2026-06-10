---
title: Sender Component
tags: []
source: refs/e88877e23a4f
kind: note
---

# Sender Component

The sender uses AppleScript `/osascript` (`mail_imsg_send.py`) to send iMessages because the native CLI is unreliable.

- Uses `AppleScript` and `osascript` for sending (#refs/e88877e23a4f #tags/mail-agent sender).
- Avoids broken native `imsg CI` on macOS 26 (#refs/e88877e23a4f #tags/concurrency).

Source: [[refs/e88877e23a4f]]

