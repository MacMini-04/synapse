"""Source-mode sync: source_files ledger, filters, reconcile, API + sync_wiki."""

from __future__ import annotations

from synapse.ingest.extract import has_extractor
from synapse.storage.db import connect
from synapse.storage.repos import SourceFile, SourceFileRepo
from synapse.wikis.sources import (
    file_note_path,
    is_excluded,
    parse_gitignore,
    ref_id_for,
)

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
