"""Local sentence-transformers embedding provider (no API key required)."""

from __future__ import annotations

from typing import Optional

import numpy as np

from .base import EmbeddingProvider

_DEFAULT_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
_DEFAULT_DIM = 384


class SentenceTransformersProvider(EmbeddingProvider):
    def __init__(
        self,
        model_name: str = _DEFAULT_MODEL,
        dimension: int = _DEFAULT_DIM,
        device: Optional[str] = None,
    ):
        self.model_name = model_name
        self._dimension = dimension
        self._device = device
        self._model = None  # lazy-loaded

    @property
    def dimension(self) -> int:
        return self._dimension

    def _load(self):
        if self._model is None:
            from sentence_transformers import SentenceTransformer

            self._model = SentenceTransformer(self.model_name, device=self._device)
            try:
                d = self._model.get_sentence_embedding_dimension()
                if d:
                    self._dimension = int(d)
            except Exception:
                pass
        return self._model

    def embed(self, texts: list[str]) -> np.ndarray:
        model = self._load()
        vecs = model.encode(
            list(texts),
            convert_to_numpy=True,
            normalize_embeddings=False,
            show_progress_bar=False,
        )
        return self._l2_normalize(vecs)


def get_provider(cfg) -> EmbeddingProvider:
    """Build the embedding provider from an EmbeddingsConfig."""
    return SentenceTransformersProvider(
        model_name=getattr(cfg, "model", _DEFAULT_MODEL),
        dimension=getattr(cfg, "dimension", _DEFAULT_DIM),
        device=getattr(cfg, "device", None),
    )
