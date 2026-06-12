"""Multi-wiki clusters: isolation, bridges, sync sources, librarian queue."""

from __future__ import annotations

import subprocess
import time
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
    assert {n["title"] for n in default_notes if n["kind"] != "index"} == {"Default brain"}
    assert {n["title"] for n in work_notes if n["kind"] != "index"} == {"Work brain"}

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
    # structural bridges master<->team plus the user-created default->team bridge
    assert len(bridges) == 3
    user = [b for b in bridges if b["granted_by"] == "token"]
    assert len(user) == 1
    assert user[0]["from_wiki"] == "default"

    merged = client.get("/api/graph?wiki=__all__", headers=AUTH).json()
    node_ids = {n["id"] for n in merged["nodes"]}
    assert f"default:{a['id']}" in node_ids and f"team:{b['id']}" in node_ids
    bridge_edges = [e for e in merged["edges"] if e["type"] == "bridge"]
    # 4 structural (master<->default + master<->team) + 1 user-created default->team
    assert len(bridge_edges) == 5
    user_edge = [e for e in bridge_edges if e["source"] == f"default:{a['id']}"]
    assert len(user_edge) == 1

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
    note = client.post(
        "/api/notes", headers=AUTH, json={"path": "n1.md", "content": "# N1\n\nBody text."}
    ).json()
    r = client.post(
        "/api/librarian/tasks", headers=AUTH,
        json={"task_type": "summarize", "payload": {"note_id": note["id"], "path": "n1.md"}},
    )
    assert r.status_code == 201, r.text
    task_id = r.json()["id"]

    claimed = client.get("/api/librarian/tasks?types=summarize&agent=test-agent", headers=AUTH).json()["task"]
    assert claimed["id"] == task_id
    assert claimed["status"] == "claimed"
    assert claimed["claimed_by"] == "test-agent"

    # No more summarize work for the next poller while the task is claimed.
    assert client.get("/api/librarian/tasks?types=summarize", headers=AUTH).json()["task"] is None

    r = client.post(
        f"/api/librarian/complete/{task_id}", headers=AUTH,
        json={"result": {"summary": "done"}},
    )
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["task"]["status"] == "done"
    assert out["task"]["result"] == {"summary": "done"}
    assert out["applied"] == {"note_id": note["id"], "summary": "done"}
    # The apply layer wrote the Summary section into the note file.
    content = client.get(f"/api/notes/{note['id']}", headers=AUTH).json()["content"]
    assert "## Summary" in content and "done" in content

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
    assert failed["task"]["status"] == "failed" and failed["task"]["error"] == "boom"
    assert failed["applied"] is None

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

    claimed = client.get("/api/librarian/tasks?types=tag&agent=ext", headers=AUTH).json()["task"]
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


def test_task_types_match_interfaces():
    from synapse.wikis.librarian import TASK_TYPES

    assert TASK_TYPES == (
        "summarize", "tag", "link", "extract", "enrich_index",
        "bridge", "digest", "curate", "ingest",
    )


def test_requeue_extract_increments_then_gives_up(queue):
    from synapse.wikis.librarian import requeue_extract

    task = {"wiki_id": "default", "task_type": "extract",
            "payload": {"ref_id": "r1", "note_path": "files/x.md"}}
    t1 = requeue_extract(queue, task)
    assert t1["payload"]["attempts"] == 1 and t1["status"] == "pending"
    t2 = requeue_extract(queue, t1)
    assert t2["payload"]["attempts"] == 2
    t3 = requeue_extract(queue, t2)
    assert t3["payload"]["attempts"] == 3
    assert requeue_extract(queue, t3) is None


def test_complete_invalid_result_keeps_task_claimed(client):
    """422 regression: a bad result must NOT fail or requeue the task."""
    note = client.post(
        "/api/notes", headers=AUTH, json={"path": "t.md", "content": "# T\n\nbody"}
    ).json()
    client.post(
        "/api/librarian/tasks", headers=AUTH,
        json={"task_type": "tag", "payload": {"note_id": note["id"], "path": "t.md"}},
    )
    claimed = client.get("/api/librarian/tasks?types=tag&agent=a1", headers=AUTH).json()["task"]

    # Empty body: neither result nor error -> 422, still claimed.
    assert client.post(
        f"/api/librarian/complete/{claimed['id']}", headers=AUTH, json={}
    ).status_code == 422

    # Schema-invalid result -> 422 with reason, still claimed by a1.
    r = client.post(
        f"/api/librarian/complete/{claimed['id']}", headers=AUTH,
        json={"result": {"tags": "not-a-list"}},
    )
    assert r.status_code == 422
    assert "tags" in r.json()["detail"]
    tasks = client.get("/api/librarian/queue", headers=AUTH).json()["tasks"]
    row = next(t for t in tasks if t["id"] == claimed["id"])
    assert row["status"] == "claimed" and row["claimed_by"] == "a1"

    # The agent fixes the result and re-posts successfully.
    r = client.post(
        f"/api/librarian/complete/{claimed['id']}", headers=AUTH,
        json={"result": {"tags": ["fixed"]}},
    )
    assert r.status_code == 200
    assert r.json()["task"]["status"] == "done"
    assert "fixed" in client.get(f"/api/notes/{note['id']}", headers=AUTH).json()["tags"]


def test_extract_error_requeues_then_gives_up(client):
    client.post(
        "/api/librarian/tasks", headers=AUTH,
        json={"task_type": "extract",
              "payload": {"ref_id": "abc123", "note_path": "files/x.md"}},
    )
    attempts_seen = []
    for _ in range(4):
        t = client.get("/api/librarian/tasks?types=extract&agent=e1", headers=AUTH).json()["task"]
        assert t is not None, "extract task should have been requeued"
        attempts_seen.append(t["payload"].get("attempts", 0))
        r = client.post(f"/api/librarian/complete/{t['id']}", headers=AUTH, json={"error": "boom"})
        assert r.status_code == 200
        assert r.json()["task"]["status"] == "failed"
    assert attempts_seen == [0, 1, 2, 3]
    # Fourth failure (attempts=3) is final: nothing left to claim.
    assert client.get("/api/librarian/tasks?types=extract", headers=AUTH).json()["task"] is None


def test_complete_emits_task_events(client):
    """task_completed / task_failed events (relies on Phase 1's EventLog)."""
    note = client.post(
        "/api/notes", headers=AUTH, json={"path": "ev.md", "content": "# Ev\n\nbody"}
    ).json()
    client.post(
        "/api/librarian/tasks", headers=AUTH,
        json={"task_type": "tag", "payload": {"note_id": note["id"], "path": "ev.md"}},
    )
    t = client.get("/api/librarian/tasks?types=tag&agent=evt", headers=AUTH).json()["task"]
    client.post(f"/api/librarian/complete/{t['id']}", headers=AUTH,
                json={"result": {"tags": ["x"]}})
    events = client.app.state.registry.events.list(wiki="default", kinds=["task_completed"])
    assert any(e["subject"] == t["id"] for e in events)

    client.post("/api/librarian/tasks", headers=AUTH,
                json={"task_type": "digest", "payload": {}})
    t2 = client.get("/api/librarian/tasks?types=digest&agent=evt", headers=AUTH).json()["task"]
    client.post(f"/api/librarian/complete/{t2['id']}", headers=AUTH, json={"error": "nope"})
    events = client.app.state.registry.events.list(wiki="default", kinds=["task_failed"])
    assert any(e["subject"] == t2["id"] for e in events)


def test_enqueue_emits_task_queued_event(client):
    """Every enqueue lands a task_queued event in the feed (Phase 1 EventLog)."""
    r = client.post("/api/librarian/tasks", headers=AUTH,
                    json={"task_type": "digest", "payload": {}})
    assert r.status_code == 201
    task_id = r.json()["id"]
    feed = client.get("/api/events?kinds=task_queued", headers=AUTH).json()["events"]
    hit = next(e for e in feed if e["subject"] == task_id)
    assert hit["wiki_id"] == "default"
    assert hit["line"] == "queued digest for default"


def test_poll_wait_returns_task_without_sleeping(client):
    client.post("/api/librarian/tasks", headers=AUTH,
                json={"task_type": "digest", "payload": {}})
    t0 = time.monotonic()
    r = client.get("/api/librarian/tasks?wait=60", headers=AUTH)
    assert r.json()["task"] is not None
    assert time.monotonic() - t0 < 0.5  # no sleep when a task is waiting


def test_poll_wait_times_out_after_wait_seconds(client):
    t0 = time.monotonic()
    r = client.get("/api/librarian/tasks?wait=1", headers=AUTH)
    assert r.json() == {"task": None}
    assert time.monotonic() - t0 >= 0.9  # held the request ~1s


def test_poll_wait_rejects_negative(client):
    assert client.get("/api/librarian/tasks?wait=-1", headers=AUTH).status_code == 422


def test_claim_emits_task_claimed_event(client):
    client.post("/api/librarian/tasks", headers=AUTH,
                json={"task_type": "digest", "payload": {}})
    t = client.get("/api/librarian/tasks?agent=evt2", headers=AUTH).json()["task"]
    events = client.app.state.registry.events.list(wiki="default", kinds=["task_claimed"])
    assert any(e["subject"] == t["id"] for e in events)


def test_help_documents_every_task_type(client):
    from synapse.wikis.librarian import TASK_TYPES

    r = client.get("/api/librarian/help", headers=AUTH)
    assert r.status_code == 200
    data = r.json()
    # Every claimable type except the legacy "ingest" is documented.
    assert set(data["task_types"]) == set(TASK_TYPES) - {"ingest"}
    for name, contract in data["task_types"].items():
        assert {"payload", "result", "example"} <= set(contract), name
    assert data["auth"]["header"].startswith("Authorization")
    assert "claim" in data["endpoints"] and "complete" in data["endpoints"]


# ------------------------------------------------- upload: no-LLM fallback
@pytest.fixture
def no_llm_client(cfg, monkeypatch):
    monkeypatch.setattr(main, "get_provider", lambda _c: FakeEmbeddings())
    monkeypatch.setattr(main, "_build_ingestor", lambda _c: None)
    app = main.create_app(cfg)
    with TestClient(app) as c:
        yield c


def test_upload_without_llm_queues_extract(no_llm_client):
    files = {"file": ("My Report.txt", b"plain text about gears", "text/plain")}
    r = no_llm_client.post("/api/upload", headers=AUTH, files=files)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["summary"] == "queued for agent extraction"
    assert body["reference_id"]
    assert body["created"] == [] and body["errors"] == []
    # The reference note exists in the vault.
    notes = no_llm_client.get("/api/notes", headers=AUTH).json()
    assert any(n["path"] == body["reference_path"] for n in notes)
    # An extract task is pending, carrying the agent-contract payload.
    q = no_llm_client.get("/api/librarian/queue", headers=AUTH).json()
    extract_tasks = [t for t in q["tasks"] if t["task_type"] == "extract"]
    assert len(extract_tasks) == 1
    p = extract_tasks[0]["payload"]
    assert p["ref_id"] == body["reference_id"]
    assert p["note_path"] == "files/my-report-txt.md"
    assert p["media_hint"] == "text"
    assert "gears" in p["text_excerpt"]
    assert p["download_url"].startswith("/files/")
    assert p["source_path"] == "My Report.txt"
    assert p["attempts"] == 0


def test_ingest_text_without_llm_queues_extract(no_llm_client):
    r = no_llm_client.post(
        "/api/ingest", headers=AUTH, json={"filename": "memo.txt", "text": "memo body"}
    )
    assert r.status_code == 200, r.text
    assert r.json()["summary"] == "queued for agent extraction"
    q = no_llm_client.get("/api/librarian/queue", headers=AUTH).json()
    assert any(t["task_type"] == "extract" for t in q["tasks"])


def test_upload_extract_e2e_with_fake_agent(no_llm_client):
    """Full loop: upload (no LLM) -> extract queued -> fake agent claims and
    completes over real HTTP -> server applies the file note."""
    from .helpers import fake_agent

    files = {"file": ("notes.txt", b"text content", "text/plain")}
    r = no_llm_client.post("/api/upload", headers=AUTH, files=files)
    assert r.status_code == 200, r.text
    completed = fake_agent(no_llm_client, types=["extract"])
    assert len(completed) == 1
    assert completed[0]["task"]["status"] == "done"
    note_path = completed[0]["applied"]["note_path"]
    assert note_path == "files/notes-txt.md"
    notes = no_llm_client.get("/api/notes", headers=AUTH).json()
    hit = next(n for n in notes if n["path"] == note_path)
    assert hit["kind"] == "note"


def test_task_completed_event_carries_note_ids(client):
    note = client.post(
        "/api/notes", headers=AUTH, json={"path": "glow.md", "content": "# Glow\n\nbody"}
    ).json()
    client.post(
        "/api/librarian/tasks", headers=AUTH,
        json={"task_type": "tag", "payload": {"note_id": note["id"], "path": "glow.md"}},
    )
    t = client.get("/api/librarian/tasks?types=tag&agent=glow", headers=AUTH).json()["task"]
    client.post(f"/api/librarian/complete/{t['id']}", headers=AUTH,
                json={"result": {"tags": ["lit"]}})
    events = client.app.state.registry.events.list(wiki="default", kinds=["task_completed"])
    assert any(
        e["subject"] == t["id"] and (e.get("meta") or {}).get("note_ids") == [note["id"]]
        for e in events
    )


def test_files_route_serves_every_wikis_refs(client):
    """/files/{stored} must serve originals from ANY wiki's refs dir — recall
    source chips are plain <a href> downloads, and non-default wikis keep
    their originals under {wikis.root}/{id}/refs."""
    client.post("/api/wikis", headers=AUTH, json={"name": "Attic"})
    reg = client.app.state.registry
    attic = reg.get("attic")
    stored = "feedbeef1234__doc.txt"
    (attic.refs_dir / stored).write_text("original from attic", encoding="utf-8")

    r = client.get(f"/files/{stored}")
    assert r.status_code == 200, r.text
    assert r.text == "original from attic"

    # traversal out of a refs dir is rejected, not served (encoded form —
    # a plain ../ is normalized away by clients before it reaches the route)
    assert client.get("/files/%2e%2e/config.yaml").status_code in (404, 403)
