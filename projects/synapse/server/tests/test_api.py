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


# ------------------------------------------------------------------ events
def test_events_empty_feed(client):
    r = client.get("/api/events", headers=AUTH)
    assert r.status_code == 200
    body = r.json()
    # master wiki is auto-created on app startup
    assert len(body["events"]) >= 1
    assert body["events"][0]["kind"] == "wiki_created"
    assert body["events"][0]["subject"] == "master"


def test_events_feed_cursor_and_filters(client):
    # clear master startup events from baseline
    base = client.get("/api/events", headers=AUTH).json()["last_id"]

    assert client.post("/api/wikis", headers=AUTH, json={"name": "Feed One"}).status_code == 201
    assert client.post("/api/wikis", headers=AUTH, json={"name": "Feed Two"}).status_code == 201

    body = client.get(f"/api/events?since_id={base}", headers=AUTH).json()
    kinds = [e["kind"] for e in body["events"]]
    assert "wiki_created" in kinds
    assert body["last_id"] == body["events"][-1]["id"]

    # cursor: nothing newer than last_id yet
    again = client.get(f"/api/events?since_id={body['last_id']}", headers=AUTH).json()
    assert again == {"events": [], "last_id": body["last_id"]}

    # a new event lands after the cursor
    assert client.delete("/api/wikis/feed-two", headers=AUTH).status_code == 204
    after = client.get(f"/api/events?since_id={body['last_id']}", headers=AUTH).json()
    assert [e["kind"] for e in after["events"]] == ["wiki_deleted"]
    assert after["last_id"] == after["events"][-1]["id"]

    # kinds filter (comma-separated) and wiki filter
    only_created = client.get("/api/events?kinds=wiki_created", headers=AUTH).json()
    assert {e["kind"] for e in only_created["events"]} == {"wiki_created"}
    one_wiki = client.get("/api/events?wiki=feed-one", headers=AUTH).json()
    assert len(one_wiki["events"]) == 2  # wiki_created + bridge_created
    assert one_wiki["events"][0]["wiki_id"] == "feed-one"


def test_events_limit_clamped_and_auth_required(client):
    assert client.get("/api/events").status_code == 401
    r = client.get("/api/events?limit=99999", headers=AUTH)
    assert r.status_code == 200  # clamped to 500 server-side, not a 422
    assert len(r.json()["events"]) <= 500


# ---------------------------------------------- note CRUD events + index refresh
def test_note_crud_emits_events_and_refreshes_index(client):
    note = client.post(
        "/api/notes", headers=AUTH, json={"path": "alpha.md", "content": "# Alpha\nBody."}
    ).json()
    feed = client.get("/api/events?kinds=note_created", headers=AUTH).json()["events"]
    assert any(e["subject"] == "alpha.md" for e in feed)

    # The index listing was regenerated and now lists the new note.
    notes = client.get("/api/notes", headers=AUTH).json()
    idx = next(n for n in notes if n["path"] == "index.md")
    assert idx["kind"] == "index"
    content = client.get(f"/api/notes/{idx['id']}", headers=AUTH).json()["content"]
    assert "[[alpha|Alpha]]" in content

    client.put(
        f"/api/notes/{note['id']}", headers=AUTH, json={"content": "# Alpha\nNew body."}
    )
    feed = client.get("/api/events?kinds=note_updated", headers=AUTH).json()["events"]
    assert any(e["subject"] == "alpha.md" for e in feed)

    assert client.delete(f"/api/notes/{note['id']}", headers=AUTH).status_code == 204
    feed = client.get("/api/events?kinds=note_deleted", headers=AUTH).json()["events"]
    assert any(e["subject"] == "alpha.md" for e in feed)
    content = client.get(f"/api/notes/{idx['id']}", headers=AUTH).json()["content"]
    assert "[[alpha|" not in content


# --------------------------------------------------------- recall provenance
def test_recall_response_carries_sources_and_scope(client):
    files = {"file": ("ideas.txt", b"some source text about ideas", "text/plain")}
    r = client.post("/api/upload", headers=AUTH, files=files)
    assert r.status_code == 200, r.text
    ref_id = r.json()["reference_id"]

    body = client.post("/api/recall", headers=AUTH, json={"query": "imported idea"}).json()
    assert body["scope"] == "local"
    by_path = {n["path"]: n for n in body["nodes"]}
    assert "concepts/imported-idea.md" in by_path
    sources = by_path["concepts/imported-idea.md"]["sources"]
    assert sources, "an ingested note must be attributed to its reference"
    s = sources[0]
    assert set(s) == {
        "ref_id", "original_name", "source_path", "download_url", "reference_note",
    }
    assert s["ref_id"] == ref_id
    assert s["original_name"] == "ideas.txt"
    assert s["download_url"].startswith("/files/")
    assert s["source_path"] is None


def test_note_crud_event_carries_note_id(client):
    note = client.post(
        "/api/notes", headers=AUTH, json={"path": "glow-crud.md", "content": "# Glow\nBody."}
    ).json()
    feed = client.get("/api/events?kinds=note_created", headers=AUTH).json()["events"]
    assert any((e.get("meta") or {}).get("note_id") == note["id"] for e in feed)
