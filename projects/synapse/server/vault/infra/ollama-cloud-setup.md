---
title: Ollama Cloud Model Configuration
tags: [ollama, cloud, kimi-k2, llm, inference, models]
kind: note
---

# Ollama Cloud Model Configuration

Primary inference backend for Mac mini 04 infrastructure.

## Active Models
- **kimi-k2.6:cloud**: Main reasoning model, used by iMessage auto-reply and Synapse ingestion
- **kimi-k2:1t-cloud**: Alternative large context model
- **qwen3.5:4b-mlx**: Local MLX model for offline inference

## Configuration
- Base URL: http://localhost:11434/v1 (Ollama Cloud proxy)
- Synapse config uses `provider: ollama` with `model: qwen3.5:4b-mlx`
- Can switch to cloud models via base_url change

## Usage Patterns
- iMessage daemon: kimi-k2.6:cloud for contextual auto-replies
- Synapse ingestion: Claude Sonnet 4.6 (Anthropic) for document→markdown
- Synapse recall: local embeddings only, no LLM required

## Related
- [[automation/imessage-llm-auto-reply.md]] — Primary consumer of kimi-k2.6
- [[infra/synapse-neural-memory.md]] — Uses local + cloud models
