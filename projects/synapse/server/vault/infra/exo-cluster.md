---
title: EXO Labs Thureos Mac Studio Cluster
tags: [exo, cluster, mac-studio, rdma, tensor-parallel]
kind: note
---

# EXO Labs / Thureos Mac Studio Cluster

Distributed inference cluster built from Mac Studio nodes.

## Nodes
- **Thureos-Mac-Studio-02.local**: SSH enabled, user `thurms-02`, pass `thurms02`

## Known Issues
- **Node 04**: RDMA ports stuck `PORT_DOWN` despite Thunderbolt cables connected
  - JACCL crashes if Node 04 included in tensor-parallel placement
  - Exclude from TP placement until RDMA issue resolved

## Operations
- SSH access patterns and API calls documented in `exo-cluster-management` skill
- RDMA/TP debugging procedures also in that skill

## Related
- [[infra/hermes-setup.md]] — Hermes orchestrates cluster operations
