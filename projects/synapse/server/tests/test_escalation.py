"""Recall escalation (spec §5.6): local-first, constellation when weak or asked.

Each test builds its own app with pinned escalation thresholds, making the
gating arithmetic deterministic regardless of tiny-graph activation dynamics.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import synapse.main as main
from synapse.ingest.ingestor import Ingestor

from .conftest import FakeAnthropic, FakeEmbeddings

AUTH = {"Authorization": "Bearer change-me-local-token"}


def _seed(client):
    """Default wiki knows neurons; the 'harbor' wiki knows sailing."""
    r = client.post(
        "/api/notes", headers=AUTH,
        json={"path": "n.md", "content": "# Neurons\nNeurons fire together and wire together."},
    )
    assert r.status_code == 201, r.text
    assert client.post("/api/wikis", headers=AUTH, json={"name": "Harbor"}).status_code == 201
    for path, content in (
        ("k.md", "# Ketch\nA ketch is a sailing boat with two masts."),
        ("r.md", "# Rigging\nRigging holds the sails of a sailing boat."),
    ):
        r = client.post(f"/api/notes?wiki=harbor", headers=AUTH, json={"path": path, "content": content})
        assert r.status_code == 201, r.text


@pytest.fixture
def make_client(cfg, monkeypatch):
    """Factory: one app per test, escalation thresholds pinned per scenario."""
    monkeypatch.setattr(main, "get_provider", lambda _c: FakeEmbeddings())
    monkeypatch.setattr(main, "_build_ingestor", lambda _c: Ingestor(FakeAnthropic(), "fake-model"))
    clients: list[TestClient] = []

    def _make(min_confidence: float, min_results: int) -> TestClient:
        cfg.recall.escalation.min_confidence = min_confidence
        cfg.recall.escalation.min_results = min_results
        client = TestClient(main.create_app(cfg))
        client.__enter__()
        clients.append(client)
        _seed(client)
        return client

    yield _make
    for client in clients:
        client.__exit__(None, None, None)


def test_explicit_scope_all_runs_constellation(make_client):
    client = make_client(min_confidence=0.0, min_results=0)  # auto would stay local
    body = client.get(
        "/api/recall", headers=AUTH, params={"q": "sailing ketch", "scope": "all"}
    ).json()
    assert body["scope"] == "constellation"
    assert body["nodes"]
    # namespaced ids: every node is "{wiki_id}:{note_id}"
    assert all(":" in n["id"] for n in body["nodes"])
    hit = next(n for n in body["nodes"] if n["title"] == "Ketch")
    assert hit["id"].startswith("harbor:")
    assert hit["path"] == "k.md"
    assert "sailing boat" in hit["snippet"]  # snippets resolve across wikis
    assert "Ketch" in body["markdown"]


def test_auto_escalates_on_too_few_results(make_client):
    client = make_client(min_confidence=0.0, min_results=99)
    body = client.get("/api/recall", headers=AUTH, params={"q": "sailing ketch"}).json()
    assert body["scope"] == "constellation"
    assert any(n["id"].startswith("harbor:") for n in body["nodes"])


def test_auto_escalates_on_low_confidence(make_client):
    client = make_client(min_confidence=2.0, min_results=0)  # activation is clipped at 1.0
    body = client.get("/api/recall", headers=AUTH, params={"q": "neurons fire"}).json()
    assert body["scope"] == "constellation"


def test_auto_stays_local_when_thresholds_cleared(make_client):
    client = make_client(min_confidence=0.0, min_results=0)
    body = client.get("/api/recall", headers=AUTH, params={"q": "neurons fire"}).json()
    assert body["scope"] == "local"
    assert all(":" not in n["id"] for n in body["nodes"])


def test_explicit_scope_local_never_escalates(make_client):
    client = make_client(min_confidence=0.0, min_results=99)  # auto would escalate
    body = client.get(
        "/api/recall", headers=AUTH, params={"q": "sailing ketch", "scope": "local"}
    ).json()
    assert body["scope"] == "local"
    assert all(":" not in n["id"] for n in body["nodes"])


def test_post_recall_scope_round_trip(make_client):
    client = make_client(min_confidence=0.0, min_results=0)
    local = client.post(
        "/api/recall", headers=AUTH, json={"query": "neurons fire", "scope": "local"}
    ).json()
    assert local["scope"] == "local"
    merged = client.post(
        "/api/recall", headers=AUTH, json={"query": "sailing ketch", "scope": "all"}
    ).json()
    assert merged["scope"] == "constellation"
    assert any(n["id"].startswith("harbor:") for n in merged["nodes"])


def test_invalid_scope_rejected(make_client):
    client = make_client(min_confidence=0.0, min_results=0)
    assert client.get("/api/recall", headers=AUTH, params={"q": "x", "scope": "galaxy"}).status_code == 400
    assert client.post("/api/recall", headers=AUTH, json={"query": "x", "scope": "galaxy"}).status_code == 400
