---
title: Gateway Daemon Dependency
tags: []
source: refs/e88877e23a4f
kind: note
---

# Gateway Daemon Dependency

Mail-agent cron jobs ONLY fire when the gateway daemon is running.

- **Prerequisite**: `hermes gateway install` must be run
- **Running service**: `launchd` service `ai.hermes.gateway`
- **Important distinction**: Interactive Hermes TUI does NOT dispatch cron jobs (#refs/e88877e23a4f #tags/gateway dependency).

Source: [[refs/e88877e23a4f]]

