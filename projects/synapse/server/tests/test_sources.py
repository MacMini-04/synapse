"""Source-mode sync: source_files ledger, filters, reconcile, API + sync_wiki."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from fastapi.testclient import TestClient

from synapse.graph.indexer import Indexer
from synapse.ingest.extract import has_extractor
from synapse.ingest.ingestor import Ingestor
from synapse.storage.db import connect
from synapse.storage.repos import SourceFile, SourceFileRepo
from synapse.wikis.librarian import LibrarianQueue
from synapse.wikis.meta import WikiRecord
from synapse.wikis.registry import WikiContext, WikiRegistry, _build_repos
from synapse.wikis.sources import (
    file_note_path,
    is_excluded,
    parse_gitignore,
    ref_id_for,
    reconcile_source,
)

import synapse.main as main

from .conftest import FakeAnthropic, FakeEmbeddings

_DIM = 16
AUTH = {"Authorization": "Bearer change-me-local-token"}


@pytest.fixture
def client(cfg, monkeypatch):
    monkeypatch.setattr(main, "get_provider", lambda _c: FakeEmbeddings())
    monkeypatch.setattr(main, "_build_ingestor", lambda _c: Ingestor(FakeAnthropic(), "fake-model"))
    app = main.create_app(cfg)
    with TestClient(app) as c:
        yield c


# --------------------------------------------------- Task 12: ledger + repo


# --------------------------------------------------- Task 12: ledger + repo
def test_source_files_table_and_repo_roundtrip():
    conn = connect(":memory:", dimension=_DIM)
    repo = SourceFileRepo(conn)
    assert repo.list() == []

    repo.upsert(SourceFile(path="src/a.py", content_hash="h1", size=10, ref_id="abc123def456"))
    sf = repo.get("src/a.py")
    assert sf is not None
    assert sf.state == "active" and sf.extracted_hash is None and sf.size == 10

    # upsert on the same path updates in place
    repo.upsert(SourceFile(path="src/a.py", content_hash="h2", size=11, ref_id="abc123def456"))
    assert repo.get("src/a.py").content_hash == "h2"
    assert len(repo.list()) == 1

    repo.set_state("src/a.py", "deleted_upstream")
    assert repo.get("src/a.py").state == "deleted_upstream"
    repo.set_extracted_hash("src/a.py", "h2")
    assert repo.get("src/a.py").extracted_hash == "h2"
    repo.touch("src/a.py", 123.5)
    assert repo.get("src/a.py").last_seen == 123.5
    conn.close()


def test_migration_adds_source_files_to_existing_db(tmp_path):
    db = tmp_path / "old.db"
    c = connect(db, dimension=_DIM)
    c.execute("DROP TABLE source_files")  # simulate a pre-v4 database
    c.execute("PRAGMA user_version = 3")
    c.commit()
    c.close()
    c2 = connect(db, dimension=_DIM)  # migrate() runs the v3 -> v4 step
    row = c2.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='source_files'"
    ).fetchone()
    assert row is not None
    assert c2.execute("PRAGMA user_version").fetchone()[0] == 4
    c2.close()


def test_registry_repos_include_sources():
    from synapse.wikis.registry import _build_repos

    conn = connect(":memory:", dimension=_DIM)
    repos = _build_repos(conn)
    assert hasattr(repos, "sources")
    repos.sources.upsert(SourceFile(path="x.txt", content_hash="h", size=1, ref_id="r" * 12))
    assert repos.sources.get("x.txt").ref_id == "r" * 12
    conn.close()


# ------------------------------------------------ Task 13: pure helpers
def test_has_extractor_known_and_sniffed(tmp_path):
    # known extensions need no file on disk
    assert has_extractor(tmp_path / "a.py")
    assert has_extractor(tmp_path / "doc.pdf")
    assert has_extractor(tmp_path / "img.png")
    assert has_extractor(tmp_path / "slides.pptx")
    # unknown extension: sniff the bytes
    blob = tmp_path / "model.bin"
    blob.write_bytes(b"\x00\x01\x02\x03binary")
    assert not has_extractor(blob)
    textual = tmp_path / "Makefile.custom"
    textual.write_text("all:\n\techo hi\n", encoding="utf-8")
    assert has_extractor(textual)
    # unreadable / missing unknown-ext file -> no extractor
    assert not has_extractor(tmp_path / "ghost.qqq")


def test_ref_id_for_deterministic():
    import hashlib as _hl

    rid = ref_id_for("code", "src/a.py")
    assert rid == _hl.sha1(b"ref:code:src/a.py").hexdigest()[:12]
    assert ref_id_for("code", "src/a.py") == rid
    assert ref_id_for("other", "src/a.py") != rid


def test_file_note_path_slugifies_filename_preserves_dirs():
    assert file_note_path("src/Main.PY") == "files/src/main-py.md"
    assert file_note_path("README.md") == "files/readme-md.md"
    assert file_note_path("docs/My File (v2).txt") == "files/docs/my-file-v2-txt.md"
    assert file_note_path("a/b/c.tar.gz") == "files/a/b/c-tar-gz.md"


def test_parse_gitignore_skips_comments_and_negation():
    text = "# build artifacts\n\n*.log\nbuild/\n!keep.log\n/dist\n"
    assert parse_gitignore(text) == ["*.log", "build", "dist"]


def test_is_excluded_defaults_hidden_and_globs():
    # DEFAULT_EXCLUDES dirs and hidden files always lose
    assert is_excluded("node_modules/x/y.js")
    assert is_excluded(".github/workflows/ci.yml")
    assert is_excluded("src/.hidden.py")
    assert not is_excluded("src/app.py")
    # exclude globs: full rel path and per-part matching
    assert is_excluded("src/app.pyc", exclude=["*.pyc"])
    assert is_excluded("vendor/lib.js", exclude=["vendor"])
    # gitignore patterns: same matching rules
    assert is_excluded("logs/run.log", gitignore=["*.log"])
    assert is_excluded("out/data/x.txt", gitignore=["out"])
    # include list (when non-empty) must match the full rel path
    assert is_excluded("docs/readme.txt", include=["src/*"])
    assert not is_excluded("src/app.py", include=["src/*"])


# ------------------------------------------------- Task 14: reconcile
def _hand_ctx(cfg, rec, vault, refs):
    """A hand-built WikiContext (in-memory DB) — bypasses registry._paths_for
    so reconcile mechanics are testable independent of the Task 15 vault guard."""
    conn = connect(":memory:", dimension=_DIM)
    repos = _build_repos(conn)
    vault.mkdir(parents=True, exist_ok=True)
    refs.mkdir(parents=True, exist_ok=True)
    indexer = Indexer(
        notes=repos.notes, edges=repos.edges, embeddings=FakeEmbeddings(),
        vault_root=vault, semantic_threshold=0.5, semantic_top_k=6,
    )
    return WikiContext(
        id=rec.id, record=rec, cfg=cfg, conn=conn, repos=repos, indexer=indexer,
        recall_engine=None, ingestor=None, vault_root=vault, refs_dir=refs,
    )


@pytest.fixture
def source_env(cfg, tmp_path):
    """A local source-mode wiki: src dir + registry + hand-built context."""
    src = tmp_path / "srcdir"
    src.mkdir()
    reg = WikiRegistry(cfg, FakeEmbeddings(), None)
    rec = WikiRecord(
        id="code", name="Code", sync_type="local",
        sync_config={"path": str(src), "mode": "source"},
    )
    reg.meta.upsert_wiki(rec)
    ctx = _hand_ctx(
        cfg, rec,
        tmp_path / "wikis" / "code" / "vault",
        tmp_path / "wikis" / "code" / "refs",
    )
    reg.contexts["code"] = ctx
    yield SimpleNamespace(reg=reg, ctx=ctx, src=src)
    ctx.conn.close()


def test_reconcile_new_files(source_env):
    (source_env.src / "hello.txt").write_text("hello world", encoding="utf-8")
    sub = source_env.src / "src"
    sub.mkdir()
    (sub / "Main.PY").write_text("print('hi')", encoding="utf-8")

    stats = reconcile_source(source_env.reg, source_env.ctx)
    assert stats == {"new": 2, "changed": 0, "removed": 0, "skipped": 0}

    rows = {sf.path: sf for sf in source_env.ctx.repos.sources.list()}
    assert set(rows) == {"hello.txt", "src/Main.PY"}
    rid = ref_id_for("code", "hello.txt")
    assert rows["hello.txt"].ref_id == rid
    assert rows["hello.txt"].state == "active"
    assert rows["hello.txt"].content_hash == hashlib.sha256(b"hello world").hexdigest()

    # original stored + reference note written and indexed
    assert (source_env.ctx.refs_dir / f"{rid}__hello.txt").read_bytes() == b"hello world"
    ref_note = (source_env.ctx.vault_root / "refs" / f"{rid}.md").read_text(encoding="utf-8")
    assert "source_path: hello.txt" in ref_note
    assert "kind: reference" in ref_note
    note = source_env.ctx.repos.notes.get_by_path(f"refs/{rid}.md")
    assert note is not None and note.kind == "reference"

    # extract tasks enqueued with the full payload contract
    queue = LibrarianQueue(source_env.reg.meta.conn)
    tasks = [t for t in queue.list("code") if t["task_type"] == "extract"]
    assert len(tasks) == 2
    payload = next(t["payload"] for t in tasks if t["payload"]["source_path"] == "hello.txt")
    assert payload["ref_id"] == rid
    assert payload["download_url"] == f"/files/{rid}__hello.txt"
    assert payload["media_hint"] == "text"
    assert payload["text_excerpt"].startswith("hello world")
    assert payload["note_path"] == "files/hello-txt.md"
    assert payload["attempts"] == 0

    # events
    kinds = [e["kind"] for e in source_env.reg.events.list(wiki="code")]
    assert kinds.count("file_ingested") == 2

    # second pass is a no-op
    stats2 = reconcile_source(source_env.reg, source_env.ctx)
    assert stats2 == {"new": 0, "changed": 0, "removed": 0, "skipped": 0}


def test_reconcile_changed_and_removed(source_env):
    f = source_env.src / "a.txt"
    f.write_text("v1", encoding="utf-8")
    reconcile_source(source_env.reg, source_env.ctx)

    f.write_text("v2 now longer", encoding="utf-8")
    stats = reconcile_source(source_env.reg, source_env.ctx)
    assert stats["changed"] == 1 and stats["new"] == 0
    row = source_env.ctx.repos.sources.get("a.txt")
    assert row.content_hash == hashlib.sha256(b"v2 now longer").hexdigest()
    stored = source_env.ctx.refs_dir / f"{row.ref_id}__a.txt"
    assert stored.read_bytes() == b"v2 now longer"
    queue = LibrarianQueue(source_env.reg.meta.conn)
    extracts = [t for t in queue.list("code") if t["task_type"] == "extract"]
    assert len(extracts) == 2  # one for the new file, one for the change

    f.unlink()
    stats = reconcile_source(source_env.reg, source_env.ctx)
    assert stats["removed"] == 1
    row = source_env.ctx.repos.sources.get("a.txt")
    assert row.state == "deleted_upstream"
    # nothing destroyed: stored original + reference note survive
    assert stored.exists()
    assert (source_env.ctx.vault_root / "refs" / f"{row.ref_id}.md").exists()
    kinds = [e["kind"] for e in source_env.reg.events.list(wiki="code")]
    assert "file_updated" in kinds and "file_removed" in kinds


def test_reconcile_skips_binaries_and_size_cap(source_env, monkeypatch):
    import synapse.wikis.sources as sources_mod

    monkeypatch.setattr(sources_mod, "MAX_FILE_BYTES", 8)

    blob = source_env.src / "model.dat"
    blob.write_bytes(b"\x00\x01\x02")  # binary, no extractor, under cap
    big = source_env.src / "big.txt"
    big.write_text("0123456789ABCDEF", encoding="utf-8")  # 16 bytes > cap 8

    stats = reconcile_source(source_env.reg, source_env.ctx)
    assert stats["skipped"] == 2 and stats["new"] == 0

    rows = {sf.path: sf for sf in source_env.ctx.repos.sources.list()}
    assert rows["model.dat"].state == "skipped"
    assert rows["big.txt"].state == "skipped"
    # binary within the cap still gets a stored original + reference note
    rid = rows["model.dat"].ref_id
    assert (source_env.ctx.refs_dir / f"{rid}__model.dat").exists()
    assert (source_env.ctx.vault_root / "refs" / f"{rid}.md").exists()
    # over-cap file gets neither (bytes never read)
    big_rid = rows["big.txt"].ref_id
    assert not (source_env.ctx.refs_dir / f"{big_rid}__big.txt").exists()
    assert rows["big.txt"].content_hash == ""
    # neither produced an extract task
    queue = LibrarianQueue(source_env.reg.meta.conn)
    assert [t for t in queue.list("code") if t["task_type"] == "extract"] == []


def test_reconcile_batch_cap_defers_remainder(source_env, monkeypatch):
    import synapse.wikis.sources as sources_mod

    monkeypatch.setattr(sources_mod, "BATCH_CAP", 3)
    for i in range(5):
        (source_env.src / f"f{i}.txt").write_text(f"file {i}", encoding="utf-8")

    stats = reconcile_source(source_env.reg, source_env.ctx)
    assert stats["new"] == 3
    ev = source_env.reg.events.list(wiki="code", kinds=["sync_finished"])
    assert len(ev) == 1
    assert "deferred" in ev[-1]["line"]

    stats2 = reconcile_source(source_env.reg, source_env.ctx)
    assert stats2["new"] == 2
    assert len(source_env.ctx.repos.sources.list()) == 5


def test_reconcile_git_source_honors_gitignore(cfg, tmp_path):
    # git-type wiki: the scan dir is the staging dir under cfg.wikis.root,
    # no git binary needed — we hand-place files where the pull would land.
    reg = WikiRegistry(cfg, FakeEmbeddings(), None)
    rec = WikiRecord(
        id="repo", name="Repo", sync_type="git",
        sync_config={"url": "https://example.invalid/r.git", "mode": "source"},
    )
    reg.meta.upsert_wiki(rec)
    staging = Path(cfg.wikis.root) / "repo" / "source"
    staging.mkdir(parents=True)
    (staging / ".gitignore").write_text("*.log\n", encoding="utf-8")
    (staging / "app.py").write_text("print('x')", encoding="utf-8")
    (staging / "debug.log").write_text("noise", encoding="utf-8")

    ctx = _hand_ctx(
        cfg, rec,
        tmp_path / "wikis" / "repo" / "vault",
        tmp_path / "wikis" / "repo" / "refs",
    )
    reg.contexts["repo"] = ctx

    stats = reconcile_source(reg, ctx)
    assert stats["new"] == 1  # app.py only; debug.log gitignored, .gitignore hidden
    assert [sf.path for sf in ctx.repos.sources.list()] == ["app.py"]
    ctx.conn.close()


# ----------------------------------- Task 15: SyncSpec mode + create flow
def test_create_source_wiki_local_runs_initial_reconcile(client, tmp_path):
    src = tmp_path / "project"
    src.mkdir()
    (src / "main.py").write_text("print('hi')", encoding="utf-8")
    (src / "notes.txt").write_text("design notes", encoding="utf-8")
    (src / "junk.log").write_text("noise", encoding="utf-8")

    r = client.post(
        "/api/wikis", headers=AUTH,
        json={"name": "Project", "sync": {
            "type": "local", "path": str(src), "mode": "source", "exclude": ["*.log"],
        }},
    )
    assert r.status_code == 201, r.text
    w = r.json()
    assert w["sync_config"]["mode"] == "source"
    assert w["sync_config"]["exclude"] == ["*.log"]

    # Initial reconcile ran: raw files became reference notes, not vault notes.
    notes = client.get("/api/notes?wiki=project", headers=AUTH).json()
    refs = [n for n in notes if n["kind"] == "reference"]
    assert len(refs) == 2  # main.py + notes.txt; junk.log excluded
    assert len(notes) == 3  # 2 refs + index note

    # The vault is NOT the source dir: nothing was written into it.
    assert not any(p.suffix == ".md" for p in src.iterdir())

    # Extract tasks queued for the agent.
    q = client.get("/api/librarian/queue?wiki=project", headers=AUTH).json()
    types = [t["task_type"] for t in q["tasks"]]
    assert types.count("extract") == 2


def test_paths_for_source_mode_never_uses_sync_path_as_vault(cfg, tmp_path):
    reg = WikiRegistry(cfg, FakeEmbeddings(), None)
    src = tmp_path / "raw"
    src.mkdir()
    rec_vault = WikiRecord(id="v", name="V", sync_type="local",
                           sync_config={"path": str(src)})
    rec_source = WikiRecord(id="s", name="S", sync_type="local",
                            sync_config={"path": str(src), "mode": "source"})
    vault_v, _, _ = reg._paths_for(rec_vault)
    vault_s, _, _ = reg._paths_for(rec_source)
    assert vault_v == src.resolve()  # vault mode keeps the existing behavior
    assert vault_s == Path(cfg.wikis.root).expanduser().resolve() / "s" / "vault"


def test_create_wiki_rejects_bad_mode(client, tmp_path):
    src = tmp_path / "d"
    src.mkdir()
    r = client.post("/api/wikis", headers=AUTH, json={
        "name": "Bad", "sync": {"type": "local", "path": str(src), "mode": "weird"}})
    assert r.status_code == 400
    r2 = client.post("/api/wikis", headers=AUTH, json={
        "name": "Bad2", "sync": {"type": "none", "mode": "source"}})
    assert r2.status_code == 400


def _git(*args, cwd=None):
    subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True,
        env={"PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(cwd or Path.home()),
             "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
             "GIT_COMMITTER_EMAIL": "t@t"},
    )


# ------------------------------------------- Task 16: sync_wiki source mode
def _event_meta(e):
    meta = e.get("meta")
    return json.loads(meta) if isinstance(meta, str) else (meta or {})


def test_sync_wiki_source_local_picks_up_changes(client, tmp_path):
    src = tmp_path / "watched"
    src.mkdir()
    (src / "first.txt").write_text("first", encoding="utf-8")
    r = client.post("/api/wikis", headers=AUTH, json={
        "name": "Watched", "sync": {"type": "local", "path": str(src), "mode": "source"}})
    assert r.status_code == 201, r.text

    (src / "second.txt").write_text("second", encoding="utf-8")
    r = client.post("/api/wikis/watched/sync", headers=AUTH)
    assert r.status_code == 200
    assert r.json()["sync_status"]["state"] == "ok"

    notes = client.get("/api/notes?wiki=watched", headers=AUTH).json()
    refs = [n for n in notes if n["kind"] == "reference"]
    assert len(refs) == 2

    reg = client.app.state.registry
    assert reg.events.list(wiki="watched", kinds=["sync_started"])
    finished = reg.events.list(wiki="watched", kinds=["sync_finished"])
    assert finished, "sync_finished event missing"
    last = max(finished, key=lambda e: e["id"])
    assert _event_meta(last)["stats"]["new"] == 1


def test_sync_wiki_source_git_pulls_into_staging_and_never_pushes(client, tmp_path, cfg):
    # Local bare repo as the remote — fully offline.
    remote = tmp_path / "remote.git"
    _git("init", "--bare", str(remote), cwd=tmp_path)
    seed = tmp_path / "seed"
    seed.mkdir()
    _git("init", cwd=seed)
    (seed / "app.py").write_text("print('one')", encoding="utf-8")
    (seed / ".gitignore").write_text("*.log\n", encoding="utf-8")
    (seed / "debug.log").write_text("noise", encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("commit", "-m", "seed", cwd=seed)
    _git("remote", "add", "origin", str(remote), cwd=seed)
    _git("push", "origin", "HEAD:main", cwd=seed)

    r = client.post("/api/wikis", headers=AUTH, json={
        "name": "Repo Src",
        "sync": {"type": "git", "url": str(remote), "branch": "main",
                 "mode": "source", "push": True}})
    assert r.status_code == 201, r.text
    assert r.json()["sync_status"]["state"] == "ok", r.json()["sync_status"]

    # Pull landed in the staging dir, not the vault.
    staging = Path(cfg.wikis.root) / "repo-src" / "source"
    vault = Path(cfg.wikis.root) / "repo-src" / "vault"
    assert (staging / ".git").exists()
    assert not (vault / ".git").exists()

    notes = client.get("/api/notes?wiki=repo-src", headers=AUTH).json()
    refs = [n for n in notes if n["kind"] == "reference"]
    assert len(refs) == 1  # app.py; debug.log gitignored, .gitignore hidden

    # Upstream gains a commit; manual sync reconciles it.
    (seed / "lib.py").write_text("print('two')", encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("commit", "-m", "more", cwd=seed)
    _git("push", "origin", "HEAD:main", cwd=seed)

    r = client.post("/api/wikis/repo-src/sync", headers=AUTH)
    assert r.json()["sync_status"]["state"] == "ok", r.json()["sync_status"]
    notes = client.get("/api/notes?wiki=repo-src", headers=AUTH).json()
    assert len([n for n in notes if n["kind"] == "reference"]) == 2
    assert not (vault / ".git").exists()  # vault still untouched by git

    # push: true is ignored in source mode — the remote got no synapse commit.
    count = subprocess.run(
        ["git", "-C", str(remote), "rev-list", "--count", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert count == "2"  # exactly the two seed commits
