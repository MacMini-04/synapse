---
title: Spreading Activation in Synapse
tags: [spreading-activation, neural-network, recall, synapse]
kind: note
---

# Spreading Activation in Synapse

Spreading activation is the core recall mechanism. Query → embed → seed neurons → propagate → ranked results.

## Flow
1. Embed the query using sentence-transformers
2. Find top-k nearest note embeddings as seeds
3. Activate seeds with initial energy
4. Propagate across synapses (edges) with decay
5. Collect activated neurons above threshold
6. Rank by activation level and return

## Edge Types
- **link**: Explicit `[[note-id]]` references in markdown
- **tag**: Shared tags between notes
- **semantic**: Cosine similarity above threshold (0.78)

## Parameters
- `semantic_threshold`: 0.78 — minimum similarity for semantic edge
- `semantic_top_k`: 6 — max semantic edges per note pair

## Related
- [[infra/synapse-neural-memory.md]] — System overview
- [[concepts/hebbian-learning.md]] — Learning from recall traces
