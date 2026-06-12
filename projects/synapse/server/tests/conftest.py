"""Shared fixtures + lightweight fakes (no model download, no network)."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from synapse.config import SynapseConfig
from synapse.embeddings.base import EmbeddingProvider
from synapse.graph.graph import invalidate as invalidate_graph
from synapse.graph.indexer import Indexer
from synapse.storage.db import connect
from synapse.storage.repos import EdgeRepo, NoteRepo, QueryRepo

_DIM = 16
_TOKEN_RE = re.compile(r"\w+")


class FakeEmbeddings(EmbeddingProvider):
    """Deterministic bag-of-words hashing embedding — shared tokens => similar."""

    @property
    def dimension(self) -> int:
        return _DIM

    def embed(self, texts: list[str]) -> np.ndarray:
        out = np.zeros((len(texts), _DIM), dtype=np.float32)
        for i, t in enumerate(texts):
            for tok in _TOKEN_RE.findall((t or "").lower()):
                h = int(hashlib.sha1(tok.encode()).hexdigest(), 16) % _DIM
                out[i, h] += 1.0
        return self._l2_normalize(out)


class FakeToolUse:
    type = "tool_use"
    name = "emit_plan"

    def __init__(self, input: dict):
        self.input = input


class FakeResponse:
    def __init__(self, content):
        self.content = content


class FakeAnthropic:
    """Stand-in Anthropic client. Returns a fixed two-note plan that links to
    the reference wikilink embedded in the user message."""

    def __init__(self):
        self.messages = self
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        text_blocks = [
            b["text"]
            for b in kwargs["messages"][0]["content"]
            if isinstance(b, dict) and b.get("type") == "text"
        ]
        joined = "\n".join(text_blocks)
        m = re.search(r"\[\[(refs/[A-Za-z0-9]+)\]\]", joined)
        ref = m.group(1) if m else "refs/unknown"
        plan = {
            "operations": [
                {
                    "action": "create",
                    "path": "concepts/imported-idea.md",
                    "title": "Imported Idea",
                    "tags": ["imported"],
                    "markdown": f"An idea extracted from the source. See [[{ref}]].",
                    "links": [ref],
                },
                {
                    "action": "create",
                    "path": "concepts/related-idea.md",
                    "title": "Related Idea",
                    "tags": ["imported"],
                    "markdown": f"A related idea. See [[concepts/imported-idea]] and [[{ref}]].",
                    "links": ["concepts/imported-idea", ref],
                },
            ],
            "summary": "Created two linked notes.",
        }
        return FakeResponse([FakeToolUse(plan)])


@pytest.fixture(autouse=True)
def _clear_graph_cache():
    invalidate_graph()
    yield
    invalidate_graph()


@pytest.fixture
def embeddings():
    return FakeEmbeddings()


@pytest.fixture
def conn():
    c = connect(":memory:", dimension=_DIM)
    yield c
    c.close()


@pytest.fixture
def repos(conn):
    return SimpleNamespace(notes=NoteRepo(conn), edges=EdgeRepo(conn), queries=QueryRepo(conn))


@pytest.fixture
def vault(tmp_path) -> Path:
    v = tmp_path / "vault"
    v.mkdir()
    return v


@pytest.fixture
def indexer(repos, embeddings, vault):
    return Indexer(
        notes=repos.notes,
        edges=repos.edges,
        embeddings=embeddings,
        vault_root=vault,
        semantic_threshold=0.5,
        semantic_top_k=6,
    )


@pytest.fixture
def cfg(vault, tmp_path) -> SynapseConfig:
    c = SynapseConfig()
    c.embeddings.dimension = _DIM
    c.vault.path = str(vault)
    c.vault.refs_dir = str(tmp_path / "refs")
    c.vault.watch = False
    c.storage.db_path = ":memory:"
    c.wikis.meta_db_path = str(tmp_path / "meta.db")
    c.wikis.root = str(tmp_path / "wikis")
    c.wikis.sync_interval_seconds = 999999  # no background sync churn in tests
    c.activation.threshold = 0.05  # easier firing for the tiny test graphs
    # Tiny test graphs always return < 3 nodes, which would auto-escalate every
    # recall to the constellation; tests opt in via pinned thresholds instead.
    c.recall.escalation.min_confidence = 0.0
    c.recall.escalation.min_results = 0
    return c
