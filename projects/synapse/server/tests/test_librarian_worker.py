"""Built-in per-wiki librarian workers: execution, manager, activity endpoint."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import synapse.main as main
from synapse.config import SynapseConfig
from synapse.storage.repos import note_id_for
from synapse.wikis.librarian import LibrarianQueue, task_note_ids
from synapse.wikis.registry import WikiRegistry
from synapse.wikis.worker import (
    LibrarianWorker,
    LibrarianWorkerManager,
    upsert_section,
)

from .conftest import FakeEmbeddings

AUTH = {"Authorization": "Bearer change-me-local-token"}


# ------------------------------------------------------------------ config
def test_worker_config_defaults():
    c = SynapseConfig()
    assert c.librarian.workers_enabled is True
    assert c.librarian.worker_poll_seconds == 4.0
    assert c.librarian.worker_cooldown_seconds == 2.0


# ------------------------------------------------------------- queue helpers
def test_task_note_ids():
    assert task_note_ids({"payload": {"note_id": "a"}}) == ["a"]
    assert task_note_ids({"payload": {"note_ids": ["a", "b"], "note_id": "a"}}) == ["a", "b"]
    assert task_note_ids({"payload": {}}) == []
    assert task_note_ids({}) == []


@pytest.fixture
def env(cfg):
    registry = WikiRegistry(cfg, FakeEmbeddings(), None)
    registry.load()
    queue = LibrarianQueue(registry.meta.conn, cfg.librarian.claim_timeout_seconds)
    yield SimpleNamespace(registry=registry, queue=queue, cfg=cfg)
    registry.stop_all()


def test_queue_active_and_recent(env):
    t = env.queue.enqueue("default", "tag", {"note_id": "n1"})
    assert env.queue.active() == [] and env.queue.recent() == []
    claimed = env.queue.claim_next(wiki_id="default", agent="x")
    assert [a["id"] for a in env.queue.active()] == [claimed["id"]]
    env.queue.complete(claimed["id"], result={})
    assert env.queue.active() == []
    assert [r["id"] for r in env.queue.recent()] == [t["id"]]
    assert env.queue.recent(window_seconds=-1.0) == []


# -------------------------------------------------------------------- brain
class _FakeOpenAIChat:
    """Mimics an OpenAI-compat server that answers in plain content (no tool_calls)."""

    def __init__(self, content):
        self._content = content
        self.chat = self
        self.completions = self

    def create(self, **kwargs):
        msg = SimpleNamespace(content=self._content, tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


def test_brain_openai_parses_bare_json_content():
    from synapse.wikis.worker import LibrarianBrain

    brain = LibrarianBrain(
        _FakeOpenAIChat('thinking aloud… {"tags": ["x", "y"]} done'), "m", provider="ollama"
    )
    assert brain.suggest_tags("T", "body") == ["x", "y"]


def test_brain_openai_no_json_raises():
    from synapse.wikis.worker import LibrarianBrain

    brain = LibrarianBrain(_FakeOpenAIChat("no json here"), "m", provider="ollama")
    with pytest.raises(RuntimeError):
        brain.suggest_tags("T", "body")


# ------------------------------------------------------------------- worker
class FakeBrain:
    def summarize(self, title, text):
        return f"Summary of {title}."

    def suggest_tags(self, title, text):
        return ["alpha", "beta"]

    def filter_links(self, title, text, candidates):
        return [c["path"] for c in candidates]


def _write_note(ctx, rel, text):
    p = ctx.vault_root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    ctx.indexer.index_file(p)
    ctx.indexer.rebuild_edges()
    return note_id_for(rel)


def test_upsert_section_appends_and_replaces():
    body = "# T\n\nhello"
    out = upsert_section(body, "Summary", "First.")
    assert out.count("## Summary") == 1 and "First." in out
    out2 = upsert_section(out, "Summary", "Second.")
    assert out2.count("## Summary") == 1 and "Second." in out2 and "First." not in out2


def test_tag_task_updates_note(env):
    ctx = env.registry.default
    nid = _write_note(ctx, "plain.md", "# Plain\n\nNo tags here.")
    env.queue.enqueue("default", "tag", {"note_id": nid})
    worker = LibrarianWorker(ctx, env.queue, FakeBrain(), env.cfg)
    assert worker.run_once() is True
    note = ctx.repos.notes.get(nid)
    assert note.tags == ["alpha", "beta"]
    assert env.queue.list("default")[0]["status"] == "done"
    assert "alpha" in (ctx.vault_root / "plain.md").read_text()


def test_summarize_task_adds_summary_section(env):
    ctx = env.registry.default
    nid = _write_note(ctx, "doc.md", "# Doc\n\nLong reference text.")
    env.queue.enqueue("default", "summarize", {"note_id": nid})
    worker = LibrarianWorker(ctx, env.queue, FakeBrain(), env.cfg)
    assert worker.run_once() is True
    text = (ctx.vault_root / "doc.md").read_text()
    assert "## Summary" in text and "Summary of Doc." in text
    assert env.queue.list("default")[0]["status"] == "done"


def test_link_task_appends_related(env):
    ctx = env.registry.default
    shared = "quantum cheese physics dairy entropy lattice morning harvest"
    a = _write_note(ctx, "a.md", f"# Alpha\n\n{shared}")
    _write_note(ctx, "b.md", f"# Beta\n\n{shared}")
    env.queue.enqueue("default", "link", {"note_id": a})
    worker = LibrarianWorker(ctx, env.queue, None, env.cfg)  # embeddings only
    assert worker.run_once() is True
    text = (ctx.vault_root / "a.md").read_text()
    assert "## Related" in text and "[[b]]" in text
    linked = {
        e.dst
        for e in ctx.repos.edges.for_note(a)
        if e.edge_type == "link" and e.src == a
    }
    assert note_id_for("b.md") in linked


def test_no_llm_worker_skips_llm_tasks(env):
    ctx = env.registry.default
    nid = _write_note(ctx, "x.md", "# X\n\nbody")
    env.queue.enqueue("default", "tag", {"note_id": nid})
    worker = LibrarianWorker(ctx, env.queue, None, env.cfg)
    assert worker.supported_types == ["link"]
    assert worker.run_once() is False
    assert env.queue.counts("default")["pending"] == 1


def test_failed_task_records_error(env):
    env.queue.enqueue("default", "tag", {"note_id": "missing"})
    worker = LibrarianWorker(env.registry.default, env.queue, FakeBrain(), env.cfg)
    assert worker.run_once() is True
    t = env.queue.list("default")[0]
    assert t["status"] == "failed" and "not found" in t["error"]


def test_worker_snapshot_shape(env):
    worker = LibrarianWorker(env.registry.default, env.queue, None, env.cfg)
    snap = worker.snapshot()
    assert snap == {
        "wiki_id": "default",
        "agent": "librarian:default",
        "state": "idle",
        "task": None,
    }


# ------------------------------------------------------------------ manager
def test_manager_reconciles_wikis(env):
    mgr = LibrarianWorkerManager(env.registry, env.queue, env.cfg, brain=None)
    try:
        mgr.reconcile()
        assert set(mgr.workers) == set(env.registry.contexts)
        env.registry.create(None, "Side Project")
        mgr.reconcile()
        assert "side-project" in mgr.workers
        env.registry.delete("side-project")
        mgr.reconcile()
        assert "side-project" not in mgr.workers
        assert all(s["agent"].startswith("librarian:") for s in mgr.snapshot())
    finally:
        mgr.stop()


def test_manager_thread_processes_task(env):
    import time as _time

    ctx = env.registry.default
    shared = "shared words everywhere all over this body of text"
    a = _write_note(ctx, "m1.md", f"# M1\n\n{shared}")
    _write_note(ctx, "m2.md", f"# M2\n\n{shared}")
    env.queue.enqueue("default", "link", {"note_id": a})
    mgr = LibrarianWorkerManager(env.registry, env.queue, env.cfg, brain=None)
    try:
        mgr.start()
        deadline = _time.time() + 5.0
        while _time.time() < deadline:
            if env.queue.counts("default")["done"] >= 1:
                break
            _time.sleep(0.05)
        assert env.queue.counts("default")["done"] >= 1
    finally:
        mgr.stop()


# -------------------------------------------------------- activity endpoint
@pytest.fixture
def client(cfg, monkeypatch):
    monkeypatch.setattr(main, "get_provider", lambda _c: FakeEmbeddings())
    monkeypatch.setattr(main, "_build_ingestor", lambda _c: None)
    app = main.create_app(cfg)
    with TestClient(app) as c:
        yield c


def test_activity_endpoint_active_and_recent(client):
    r = client.post(
        "/api/librarian/tasks",
        headers=AUTH,
        json={"task_type": "tag", "payload": {"note_id": "n1"}},
    )
    assert r.status_code == 201
    a = client.get("/api/librarian/activity", headers=AUTH).json()
    assert a["active"] == [] and a["recent"] == [] and a["workers"] == []

    claimed = client.get("/api/librarian/tasks?agent=ext", headers=AUTH).json()["task"]
    a = client.get("/api/librarian/activity", headers=AUTH).json()
    assert [t["task_id"] for t in a["active"]] == [claimed["id"]]
    assert a["active"][0]["note_ids"] == ["n1"]
    assert a["active"][0]["agent"] == "ext"

    client.post(f"/api/librarian/complete/{claimed['id']}", headers=AUTH, json={"result": {}})
    a = client.get("/api/librarian/activity", headers=AUTH).json()
    assert a["active"] == []
    assert [t["task_id"] for t in a["recent"]] == [claimed["id"]]
    assert a["recent"][0]["status"] == "done"


def test_activity_when_librarian_disabled(cfg, monkeypatch):
    cfg.librarian.enabled = False
    monkeypatch.setattr(main, "get_provider", lambda _c: FakeEmbeddings())
    monkeypatch.setattr(main, "_build_ingestor", lambda _c: None)
    with TestClient(main.create_app(cfg)) as c:
        a = c.get("/api/librarian/activity", headers=AUTH).json()
        assert a == {"workers": [], "active": [], "recent": []}


def test_workers_start_via_lifespan(cfg, monkeypatch):
    cfg.librarian.workers_enabled = True
    monkeypatch.setattr(main, "get_provider", lambda _c: FakeEmbeddings())
    monkeypatch.setattr(main, "_build_ingestor", lambda _c: None)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    app = main.create_app(cfg)
    with TestClient(app) as c:
        a = c.get("/api/librarian/activity", headers=AUTH).json()
        assert [w["wiki_id"] for w in a["workers"]] == ["default"]
        assert a["workers"][0]["agent"] == "librarian:default"


def test_unknown_api_path_is_404_not_spa_fallback(client):
    """The SPA fallback must never answer /api/* — it poisons browser caches."""
    r = client.get("/api/definitely-not-an-endpoint", headers=AUTH)
    assert r.status_code == 404
    assert "text/html" not in (r.headers.get("content-type") or "")
