"""Configuration loader for Synapse.

Reads a YAML file resolved from ``$SYNAPSE_CONFIG`` or ``./config.yaml``.
Falls back to defaults if no file is found. Secrets (the LLM API key) fall
back to environment variables so they need not live in the config file.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

import yaml
from pydantic import BaseModel, Field


class ServerConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8765
    auth_token: str = "change-me-local-token"


class VaultConfig(BaseModel):
    # Directory holding the markdown notes (the "neurons").
    path: str = "./vault"
    # Directory holding original uploaded files (the reference material).
    refs_dir: str = "./data/refs"
    watch: bool = True


class LLMConfig(BaseModel):
    provider: str = "anthropic"
    model: str = "claude-sonnet-4-6"
    base_url: Optional[str] = None
    # Falls back to $ANTHROPIC_API_KEY (anthropic) or $OPENAI_API_KEY (ollama/openai) when null.
    api_key: Optional[str] = None
    max_tokens: int = 8000

    def resolved_api_key(self) -> Optional[str]:
        if self.provider == "anthropic":
            return self.api_key or os.environ.get("ANTHROPIC_API_KEY")
        return self.api_key or os.environ.get("OPENAI_API_KEY") or "ollama"


class EmbeddingsConfig(BaseModel):
    model: str = "sentence-transformers/all-MiniLM-L6-v2"
    dimension: int = 384
    device: Optional[str] = None


class ActivationConfig(BaseModel):
    seed_count: int = 8
    max_nodes: int = 200
    steps: int = 5
    max_steps: int = 10
    decay: float = 0.6
    threshold: float = 0.15
    leak: float = 0.9
    num_heads: int = 4
    refractory_steps: int = 2
    degree_threshold_factor: float = 0.12
    recency_threshold_factor: float = 0.25


class LearningConfig(BaseModel):
    hebbian_lr: float = 0.05
    failure_penalty: float = 0.03
    max_edge_weight: float = 3.0
    min_edge_weight: float = 0.05
    weight_decay: float = 0.005


class AutoWiringConfig(BaseModel):
    enabled: bool = True
    interval_seconds: int = 3600  # run every hour
    semantic_threshold: float = 0.72
    cooccurrence_threshold: int = 2
    prune_age_hours: float = 336.0
    strengthen_success_boost: float = 0.1


class EdgesConfig(BaseModel):
    semantic_threshold: float = 0.78
    semantic_top_k: int = 6


class StorageConfig(BaseModel):
    db_path: str = "./data/synapse.db"


class WikisConfig(BaseModel):
    # Root directory holding per-wiki data dirs (vault/, refs/, synapse.db).
    root: str = "./data/wikis"
    # Shared meta DB: wiki registry, cross-wiki bridges, librarian queue.
    meta_db_path: str = "./data/meta.db"
    # Background sync cadence for wikis with a sync source configured.
    sync_interval_seconds: int = 300


class LibrarianConfig(BaseModel):
    enabled: bool = True
    # Claimed tasks older than this are handed out again on the next poll.
    claim_timeout_seconds: int = 600
    # Built-in worker threads (one librarian per wiki) drain the queue.
    workers_enabled: bool = True
    # Idle poll cadence and the pause between completed tasks.
    worker_poll_seconds: float = 4.0
    worker_cooldown_seconds: float = 2.0


class SynapseConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    vault: VaultConfig = Field(default_factory=VaultConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    embeddings: EmbeddingsConfig = Field(default_factory=EmbeddingsConfig)
    activation: ActivationConfig = Field(default_factory=ActivationConfig)
    learning: LearningConfig = Field(default_factory=LearningConfig)
    auto_wiring: AutoWiringConfig = Field(default_factory=AutoWiringConfig)
    edges: EdgesConfig = Field(default_factory=EdgesConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    wikis: WikisConfig = Field(default_factory=WikisConfig)
    librarian: LibrarianConfig = Field(default_factory=LibrarianConfig)


def _resolve_path(explicit: Optional[str | os.PathLike]) -> Optional[Path]:
    if explicit is not None:
        p = Path(explicit)
        return p if p.exists() else None
    env_p = os.environ.get("SYNAPSE_CONFIG")
    if env_p:
        p = Path(env_p)
        if p.exists():
            return p
    cwd_p = Path("config.yaml")
    if cwd_p.exists():
        return cwd_p
    return None


def load_config(path: Optional[str | os.PathLike] = None) -> SynapseConfig:
    """Load config from YAML; returns defaults if no file is found."""
    resolved = _resolve_path(path)
    data: dict[str, Any] = {}
    if resolved is not None:
        with open(resolved, "r", encoding="utf-8") as fh:
            loaded = yaml.safe_load(fh) or {}
            if not isinstance(loaded, dict):
                raise ValueError(f"Config file {resolved} did not contain a YAML mapping")
            data = loaded
    return SynapseConfig.model_validate(data)
