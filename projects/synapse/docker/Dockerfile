# syntax=docker/dockerfile:1.6

# ---------- Stage 1: build the React dashboard ----------
FROM node:20-alpine AS web-builder
WORKDIR /build/web
COPY web/package.json ./
COPY web/package-lock.json* ./
RUN if [ -f package-lock.json ]; then npm ci; else npm install; fi
COPY web/ ./
RUN npm run build

# ---------- Stage 2: Python runtime ----------
FROM python:3.11-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    SYNAPSE_CONFIG=/config/config.yaml

RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc g++ git curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install the backend package + deps in its own layer (cached across code edits).
COPY server/ ./server/
RUN cd server && pip install --no-cache-dir -e .

# Pre-download the default embedding model so first run is fast (heavy layer; keep
# after deps so app-code edits don't re-fetch it).
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('sentence-transformers/all-MiniLM-L6-v2')"

# Dashboard bundle from stage 1.
COPY --from=web-builder /build/web/dist ./web/dist

# Default config + entrypoint.
COPY docker/config.docker.yaml /app/docker/config.docker.yaml
COPY docker/entrypoint.sh /app/docker/entrypoint.sh
RUN chmod +x /app/docker/entrypoint.sh && mkdir -p /data/vault /data/refs /config

EXPOSE 8765
CMD ["/app/docker/entrypoint.sh"]
