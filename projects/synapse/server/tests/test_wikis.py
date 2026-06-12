"""Multi-wiki clusters: isolation, bridges, sync sources, librarian queue."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import synapse.main as main
from synapse.ingest.ingestor import Ingestor
from synapse.wikis.librarian import LibrarianQueue, task_note_ids
from synapse.wikis.meta import connect_meta

from .conftest import FakeAnthropic, FakeEmbeddings

AUTH = {"Authorization": "Bearer change-me-local-token"}


@pytest.fixture
def client(cfg, monkeypatch):
    monkeypatch.setattr(main, "get_provider", lambda _c: FakeEmbeddings())
    monkeypatch.setattr(main, "_build_ingestor", lambda _c: Ingestor(FakeAnthropic(), "fake-model"))
    app = main.create_app(cfg)
    with TestClient(app) as c:
        yield c


# ------------------------------------------------------------------ wikis
def test_default_wiki_exists(client):
    wikis = client.get("/api/wikis", headers=AUTH).json()
    assert any(w["id"] == "default" for w in wikis)
    default = next(w for w in wikis if w["id"] == "default")
    assert "stats" in default and "sync_status" in default


def test_wiki_crud_and_isolation(client):
    r = client.post("/api/wikis", headers=AUTH, json={"name": "Work Notes"})
    assert r.status_code == 201, r.text
    wid = r.json()["id"]
    assert wid == "work-notes"

    # Same note path in two wikis stays isolated.
    client.post("/api/notes", headers=AUTH, json={"path": "x.md", "content": "# Default brain"})
    r = client.post(
        f"/api/notes?wiki={wid}", headers=AUTH, json={"path": "x.md", "content": "# Work brain"}
    )
    assert r.status_code == 201
    work_note = r.json()

    default_notes = client.get("/api/notes", headers=AUTH).json()
    work_notes = client.get(f"/api/notes?wiki={wid}", headers=AUTH).json()
    assert {n["title"] for n in default_notes} == {"Default brain"}
    assert {n["title"] for n in work_notes} == {"Work brain"}

    # Recall is scoped to the cluster.
    rec = client.post(f"/api/recall?wiki={wid}", headers=AUTH, json={"query": "work brain"})
    assert rec.status_code == 200
    ids = [n["id"] for n in rec.json()["nodes"]]
    assert work_note["id"] in ids

    # Unknown wiki -> 404; duplicate -> 409; default undeletable -> 400.
    assert client.get("/api/notes?wiki=nope", headers=AUTH).status_code == 404
    assert client.post("/api/wikis", headers=AUTH, json={"name": "work notes"}).status_code == 409
    assert client.delete("/api/wikis/default", headers=AUTH).status_code == 400

    assert client.delete(f"/api/wikis/{wid}", headers=AUTH).status_code == 204
    assert not any(w["id"] == wid for w in client.get("/api/wikis", headers=AUTH).json())


# ----------------------------------------------------------------- bridges
def test_bridges_and_merged_graph(client):
    client.post("/api/wikis", headers=AUTH, json={"id": "team", "name": "Team"})
    a = client.post("/api/notes", headers=AUTH, json={"path": "a.md", "content": "# A"}).json()
    b = client.post(
        "/api/notes?wiki=team", headers=AUTH, json={"path": "b.md", "content": "# B"}
    ).json()

    r = client.post(
        "/api/bridges", headers=AUTH,
        json={"from_wiki": "default", "from_note": a["id"], "to_wiki": "team", "to_note": b["id"]},
    )
    assert r.status_code == 201, r.text
    bridge = r.json()

    bridges = client.get("/api/bridges?wiki=team", headers=AUTH).json()
    assert len(bridges) == 1

    merged = client.get("/api/graph?wiki=__all__", headers=AUTH).json()
    node_ids = {n["id"] for n in merged["nodes"]}
    assert f"default:{a['id']}" in node_ids and f"team:{b['id']}" in node_ids
    bridge_edges = [e for e in merged["edges"] if e["type"] == "bridge"]
    assert len(bridge_edges) == 1
    assert bridge_edges[0]["source"] == f"default:{a['id']}"

    # Bad note -> 404
    bad = client.post(
        "/api/bridges", headers=AUTH,
        json={"from_wiki": "default", "from_note": "missing", "to_wiki": "team", "to_note": b["id"]},
    )
    assert bad.status_code == 404

    assert client.delete(f"/api/bridges/{bridge['id']}", headers=AUTH).status_code == 204


# -------------------------------------------------------------- sync: local
def test_local_sync_wiki(client, tmp_path):
    src = tmp_path / "shared-folder"
    src.mkdir()
    (src / "idea.md").write_text("# Shared Idea\nFrom the local folder.", encoding="utf-8")

    r = client.post(
        "/api/wikis", headers=AUTH,
        json={"name": "Folder", "sync": {"type": "local", "path": str(src)}},
    )
    assert r.status_code == 201, r.text
    notes = client.get("/api/notes?wiki=folder", headers=AUTH).json()
    assert any(n["title"] == "Shared Idea" for n in notes)

    # New file appears after a manual sync (rescan).
    (src / "more.md").write_text("# More\nAnother note.", encoding="utf-8")
    r = client.post("/api/wikis/folder/sync", headers=AUTH)
    assert r.status_code == 200
    assert r.json()["sync_status"]["state"] == "ok"
    notes = client.get("/api/notes?wiki=folder", headers=AUTH).json()
    assert any(n["title"] == "More" for n in notes)

    # Missing path rejected up front.
    bad = client.post(
        "/api/wikis", headers=AUTH,
        json={"name": "Ghost", "sync": {"type": "local", "path": str(tmp_path / "nope")}},
    )
    assert bad.status_code == 400


# ---------------------------------------------------------------- sync: git
def _git(*args, cwd=None):
    subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True,
        env={"PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(cwd or Path.home()),
             "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
             "GIT_COMMITTER_EMAIL": "t@t"},
    )


def test_git_sync_wiki(client, tmp_path):
    # Local bare repo as the "GitHub" remote — fully offline.
    remote = tmp_path / "remote.git"
    _git("init", "--bare", str(remote), cwd=tmp_path)
    seed = tmp_path / "seed"
    seed.mkdir()
    _git("init", cwd=seed)
    (seed / "note.md").write_text("# From Git\nCloned content.", encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("commit", "-m", "seed", cwd=seed)
    _git("remote", "add", "origin", str(remote), cwd=seed)
    _git("push", "origin", "HEAD:main", cwd=seed)

    r = client.post(
        "/api/wikis", headers=AUTH,
        json={"name": "Repo", "sync": {"type": "git", "url": str(remote), "branch": "main"}},
    )
    assert r.status_code == 201, r.text
    assert r.json()["sync_status"]["state"] == "ok", r.json()["sync_status"]

    notes = client.get("/api/notes?wiki=repo", headers=AUTH).json()
    assert any(n["title"] == "From Git" for n in notes)

    # Remote gains a commit; manual sync pulls it in.
    (seed / "second.md").write_text("# Second\nPulled later.", encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("commit", "-m", "more", cwd=seed)
    _git("push", "origin", "HEAD:main", cwd=seed)

    r = client.post("/api/wikis/repo/sync", headers=AUTH)
    assert r.json()["sync_status"]["state"] == "ok", r.json()["sync_status"]
    notes = client.get("/api/notes?wiki=repo", headers=AUTH).json()
    assert any(n["title"] == "Second" for n in notes)


def test_git_sync_bad_url_surfaces_error(client, tmp_path):
    r = client.post(
        "/api/wikis", headers=AUTH,
        json={"name": "Broken", "sync": {"type": "git", "url": str(tmp_path / "missing.git")}},
    )
    assert r.status_code == 201  # wiki is created; the failure lands in sync_status
    assert r.json()["sync_status"]["state"] == "error"


# ---------------------------------------------------------------- librarian
def test_librarian_claim_and_complete(client):
    r = client.post(
        "/api/librarian/tasks", headers=AUTH,
        json={"task_type": "summarize", "payload": {"note_id": "n1"}},
    )
    assert r.status_code == 201, r.text
    task_id = r.json()["id"]

    claimed = client.get("/api/librarian/tasks?agent=test-agent", headers=AUTH).json()["task"]
    assert claimed["id"] == task_id
    assert claimed["status"] == "claimed"
    assert claimed["claimed_by"] == "test-agent"

    # Queue is empty for the next poller while the task is claimed.
    assert client.get("/api/librarian/tasks", headers=AUTH).json()["task"] is None

    done = client.post(
        f"/api/librarian/complete/{task_id}", headers=AUTH,
        json={"result": {"summary": "done"}},
    ).json()
    assert done["status"] == "done"
    assert done["result"] == {"summary": "done"}

    # Completing twice conflicts; unknown task 404s.
    assert (
        client.post(f"/api/librarian/complete/{task_id}", headers=AUTH, json={}).status_code == 409
    )
    assert client.post("/api/librarian/complete/nope", headers=AUTH, json={}).status_code == 404

    counts = client.get("/api/librarian/queue", headers=AUTH).json()["counts"]
    assert counts["done"] == 1


def test_librarian_failure_and_filters(client):
    client.post("/api/librarian/tasks", headers=AUTH, json={"task_type": "tag", "payload": {}})
    client.post(
        "/api/librarian/tasks", headers=AUTH,
        json={"task_type": "digest", "payload": {}, "wiki_id": "default"},
    )
    t = client.get("/api/librarian/tasks?types=digest", headers=AUTH).json()["task"]
    assert t["task_type"] == "digest"
    failed = client.post(
        f"/api/librarian/complete/{t['id']}", headers=AUTH, json={"error": "boom"}
    ).json()
    assert failed["status"] == "failed" and failed["error"] == "boom"

    assert (
        client.post(
            "/api/librarian/tasks", headers=AUTH, json={"task_type": "bogus", "payload": {}}
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/librarian/tasks", headers=AUTH,
            json={"task_type": "tag", "payload": {}, "wiki_id": "ghost"},
        ).status_code
        == 404
    )


def test_librarian_auto_enqueue_after_ingest(client):
    files = {"file": ("ideas.txt", b"some source text about ideas", "text/plain")}
    r = client.post("/api/upload", headers=AUTH, files=files)
    assert r.status_code == 200, r.text
    queue = client.get("/api/librarian/queue", headers=AUTH).json()
    # The FakeAnthropic plan creates a reference + tagged notes -> summarize task.
    assert queue["counts"]["pending"] >= 1
    types = {t["task_type"] for t in queue["tasks"]}
    assert "summarize" in types


def test_s3_sync_requires_bucket(client):
    r = client.post("/api/wikis", headers=AUTH, json={"name": "Bucket", "sync": {"type": "s3"}})
    assert r.status_code == 201
    assert r.json()["sync_status"]["state"] == "error"
    assert "bucket" in r.json()["sync_status"]["detail"]


# ------------------------------------------------- librarian: HTTP-only
@pytest.fixture
def queue(cfg):
    conn = connect_meta(cfg.wikis.meta_db_path)
    yield LibrarianQueue(conn, cfg.librarian.claim_timeout_seconds)
    conn.close()


def test_worker_module_removed():
    """The built-in worker is gone for good — HTTP agents only (spec §5.2)."""
    with pytest.raises(ModuleNotFoundError):
        import synapse.wikis.worker  # noqa: F401


def test_task_note_ids():
    assert task_note_ids({"payload": {"note_id": "a"}}) == ["a"]
    assert task_note_ids({"payload": {"note_ids": ["a", "b"], "note_id": "a"}}) == ["a", "b"]
    assert task_note_ids({"payload": {}}) == []
    assert task_note_ids({}) == []


def test_queue_active_and_recent(queue):
    t = queue.enqueue("default", "tag", {"note_id": "n1"})
    assert queue.active() == [] and queue.recent() == []
    claimed = queue.claim_next(wiki_id="default", agent="x")
    assert [a["id"] for a in queue.active()] == [claimed["id"]]
    queue.complete(claimed["id"], result={})
    assert queue.active() == []
    assert [r["id"] for r in queue.recent()] == [t["id"]]
    assert queue.recent(window_seconds=-1.0) == []


def test_activity_agents_derived_from_claims(client):
    note = client.post(
        "/api/notes", headers=AUTH, json={"path": "act.md", "content": "# Act\n\nbody"}
    ).json()
    client.post(
        "/api/librarian/tasks", headers=AUTH,
        json={"task_type": "tag", "payload": {"note_id": note["id"], "path": "act.md"}},
    )
    a = client.get("/api/librarian/activity", headers=AUTH).json()
    assert a["agents"] == [] and "workers" not in a

    claimed = client.get("/api/librarian/tasks?agent=ext", headers=AUTH).json()["task"]
    a = client.get("/api/librarian/activity", headers=AUTH).json()
    assert a["agents"] == [
        {
            "agent": "ext",
            "wiki_id": "default",
            "task_type": "tag",
            "task_id": claimed["id"],
            "claimed_at": claimed["claimed_at"],
        }
    ]
    assert [t["task_id"] for t in a["active"]] == [claimed["id"]]

    client.post(
        f"/api/librarian/complete/{claimed['id']}", headers=AUTH,
        json={"result": {"tags": ["seen"]}},
    )
    a = client.get("/api/librarian/activity", headers=AUTH).json()
    assert a["agents"] == []
    assert [t["task_id"] for t in a["recent"]] == [claimed["id"]]


def test_activity_when_librarian_disabled(cfg, monkeypatch):
    cfg.librarian.enabled = False
    monkeypatch.setattr(main, "get_provider", lambda _c: FakeEmbeddings())
    monkeypatch.setattr(main, "_build_ingestor", lambda _c: None)
    with TestClient(main.create_app(cfg)) as c:
        a = c.get("/api/librarian/activity", headers=AUTH).json()
        assert a == {"agents": [], "active": [], "recent": []}


def test_unknown_api_path_is_404_not_spa_fallback(client):
    """The SPA fallback must never answer /api/* — it poisons browser caches."""
    r = client.get("/api/definitely-not-an-endpoint", headers=AUTH)
    assert r.status_code == 404
    assert "text/html" not in (r.headers.get("content-type") or "")
