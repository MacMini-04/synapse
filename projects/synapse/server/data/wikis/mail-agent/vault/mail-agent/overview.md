---
title: Mail Agent Overview
tags: []
source: refs/e88877e23a4f
kind: note
---

# Mail Agent Overview

The mail agent is an iMessage LLM auto-reply daemon running on macOS.

- Polls `chat.db` SQLite database for unread iMessages using direct SQLite queries (#refs/e88877e23a4f #tags/mail-agent overview).
- Generates contextual replies via Ollama Cloud using the `kimi-k2.6:cloud` model (#refs/e88877e23a4f #tags/llm).

Source: [[refs/e88877e23a4f]]

