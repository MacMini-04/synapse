import pytest
from fastapi.testclient import TestClient

import synapse.main as main
from synapse.ingest.ingestor import Ingestor

from .conftest import FakeAnthropic, FakeEmbeddings

AUTH = {"Authorization": "Bearer change-me-local-token"}


@pytest.fixture
def client(cfg, monkeypatch):
    monkeypatch.setattr(main, "get_provider", lambda _c: FakeEmbeddings())
    monkeypatch.setattr(main, "_build_ingestor", lambda _c: Ingestor(FakeAnthropic(), "fake-model"))
    app = main.create_app(cfg)
    with TestClient(app) as c:
        yield c


def test_auth_required(client):
    assert client.get("/api/stats").status_code == 401


def test_stats_and_note_lifecycle(client):
    r = client.get("/api/stats", headers=AUTH)
    assert r.status_code == 200

    r = client.post("/api/notes", headers=AUTH, json={"path": "a.md", "content": "# Alpha\nNeurons."})
    assert r.status_code == 201
    note_id = r.json()["id"]

    assert any(n["id"] == note_id for n in client.get("/api/notes", headers=AUTH).json())
    assert client.get(f"/api/notes/{note_id}", headers=AUTH).json()["title"] == "Alpha"

    g = client.get("/api/graph", headers=AUTH).json()
    assert any(n["id"] == note_id for n in g["nodes"])


def test_recall_and_outcome(client):
    client.post("/api/notes", headers=AUTH, json={"path": "n.md", "content": "# Neurons\nfire together wire together"})
    client.post("/api/notes", headers=AUTH, json={"path": "s.md", "content": "# Synapses\nconnect neurons"})

    r = client.post("/api/recall", headers=AUTH, json={"query": "neurons synapses"})
    assert r.status_code == 200
    qid = r.json()["query_id"]
    assert "trace" in r.json()

    detail = client.get(f"/api/recall/{qid}", headers=AUTH).json()
    assert detail["id"] == qid

    out = client.post(f"/api/recall/{qid}/outcome", headers=AUTH, json={"outcome": "success"})
    assert out.status_code == 200


def test_upload(client):
    files = {"file": ("note.txt", b"some source text about ideas", "text/plain")}
    r = client.post("/api/upload", headers=AUTH, files=files)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["reference_path"].startswith("refs/")
    assert len(body["created"]) == 2


def test_agent_get_recall_and_query_token(client):
    client.post("/api/notes", headers=AUTH, json={"path": "n.md", "content": "# Neurons\nfire and wire"})
    # GET retrieval authorized via ?token= (agent-friendly, no header)
    r = client.get("/api/recall", params={"q": "neurons", "token": "change-me-local-token"})
    assert r.status_code == 200
    assert "query_id" in r.json()
    # markdown format returns plain text
    r2 = client.get("/api/recall", params={"q": "neurons", "format": "markdown"}, headers=AUTH)
    assert r2.status_code == 200
    assert "text/plain" in r2.headers["content-type"]
    # bad token rejected
    assert client.get("/api/recall", params={"q": "x", "token": "nope"}).status_code == 401


def test_agent_ingest_http(client):
    r = client.post("/api/ingest", headers=AUTH, json={"filename": "thoughts.txt", "text": "an idea to remember"})
    assert r.status_code == 200, r.text
    assert len(r.json()["created"]) == 2
