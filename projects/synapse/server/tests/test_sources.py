"""Source-mode sync: source_files ledger, filters, reconcile, API + sync_wiki."""

from __future__ import annotations

from synapse.storage.db import connect
from synapse.storage.repos import SourceFile, SourceFileRepo

_DIM = 16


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
