---
title: Hebbian Learning in Synapse
tags: [hebbian, learning, synapse, neural-network, memory]
kind: note
---

# Hebbian Learning in Synapse

Synapse implements Hebbian learning: neurons that fire together wire together.

## Mechanism
- When a query fires a sequence of neurons, the firing trace is saved
- User provides feedback: success / partial / failure
- On success: strengthen synaptic weights between co-fired neurons
- On failure: weaken or penalize the pathway

## Parameters
- `hebbian_lr`: 0.05 — learning rate for weight updates
- `failure_penalty`: 0.03 — penalty applied on failed recalls
- `max_edge_weight`: 3.0 — upper cap on synapse strength
- `min_edge_weight`: 0.05 — floor to prevent complete erasure

## Activation Parameters
- `seed_count`: 8 — number of seed neurons per query
- `max_nodes`: 200 — maximum neurons in spreading activation
- `steps`: 5 — propagation depth
- `decay`: 0.6 — activation decay per hop
- `threshold`: 0.15 — minimum activation to propagate
- `leak`: 0.9 — global activation leakage

## Related
- [[infra/synapse-neural-memory.md]] — Full system architecture
- [[mail/mail-processing-system.md]] — Hebbian principles inform staged processing
