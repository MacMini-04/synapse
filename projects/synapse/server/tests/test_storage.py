from synapse.storage.repos import Edge, Note, Query, note_id_for


def test_migrate_creates_tables(conn):
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
    tables = {
        r["name"]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")
    }
    for t in ("notes", "edges", "queries", "firings", "note_vec", "source_files"):
        assert t in tables


def test_note_crud(repos):
    n = Note(id=note_id_for("a.md"), rel_path="a.md", title="A", tags=["x"], content="hi")
    repos.notes.upsert(n)
    got = repos.notes.get(n.id)
    assert got.title == "A" and got.tags == ["x"]
    assert repos.notes.get_by_path("a.md").id == n.id
    assert len(repos.notes.list()) == 1
    repos.notes.delete(n.id)
    assert repos.notes.get(n.id) is None


def test_edges(repos):
    repos.edges.upsert_many([
        Edge("a", "b", "link", 1.0),
        Edge("a", "b", "semantic", 0.5),
        Edge("b", "c", "tag", 0.3),
    ])
    assert len(repos.edges.all()) == 3
    assert len(repos.edges.for_note("a")) == 2


def test_queries_and_firing(repos):
    repos.queries.insert(Query(id="q1", text="hello"))
    repos.queries.add_firing("q1", "n1", 0.9, 0)
    repos.queries.add_firing("q1", "n2", 0.4, 1)
    rows = repos.queries.firing("q1")
    assert rows[0] == ("n1", 0.9, 0)
    repos.queries.set_outcome("q1", "success")
    assert repos.queries.get("q1").outcome == "success"
