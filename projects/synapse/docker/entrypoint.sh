#!/bin/sh
set -e

# Seed a default config on first boot.
if [ ! -f /config/config.yaml ]; then
  cp /app/docker/config.docker.yaml /config/config.yaml
  echo "Seeded default config at /config/config.yaml"
fi

if [ -z "$ANTHROPIC_API_KEY" ]; then
  echo "WARNING: ANTHROPIC_API_KEY is not set — file ingestion will be disabled." >&2
fi

exec synapse --config /config/config.yaml
