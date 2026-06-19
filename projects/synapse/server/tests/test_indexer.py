from synapse.storage.repos import note_id_for


def _write(vault, rel, text):
    p = vault / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def test_scan_and_link_edges(vault, indexer, repos):
    _write(vault, "a.md", "---\ntitle: Alpha\ntags: [shared]\n---\nLinks to [[Beta]].")
    _write(vault, "b.md", "---\ntitle: Beta\ntags: [shared]\n---\nBeta content about neurons.")
    stats = indexer.scan_vault()
    assert stats.indexed == 2
    assert len(repos.notes.list()) == 2

    types = {e.edge_type for e in repos.edges.all()}
    assert "link" in types  # [[Beta]] resolved
    assert "tag" in types   # shared tag


def test_semantic_edges(vault, indexer, repos):
    _write(vault, "x.md", "neuron synapse activation spreading")
    _write(vault, "y.md", "neuron synapse activation network")
    _write(vault, "z.md", "completely unrelated banana fruit")
    indexer.scan_vault()
    sem = [e for e in repos.edges.all() if e.edge_type == "semantic"]
    pairs = {(e.src, e.dst) for e in sem}
    from synapse.storage.repos import note_id_for

    x, y = note_id_for("x.md"), note_id_for("y.md")
    assert (x, y) in pairs or (y, x) in pairs


def test_delete_file(vault, indexer, repos):
    p = _write(vault, "a.md", "# A")
    indexer.scan_vault()
    assert indexer.delete_file(p) is True
    assert repos.notes.get_by_path("a.md") is None


def _learned(repos, src, dst, w=1.5):
    repos.notes.conn.execute(
        "INSERT INTO edges (src, dst, edge_type, weight) VALUES (?, ?, 'learned', ?)",
        (src, dst, w),
    )
    repos.notes.conn.commit()


def _edges_touching(repos, nid):
    return repos.notes.conn.execute(
        "SELECT COUNT(*) FROM edges WHERE src=? OR dst=?", (nid, nid)
    ).fetchone()[0]


def test_delete_file_removes_learned_edges(vault, indexer, repos):
    """Deleting a note must remove ALL its edges, learned included — otherwise the
    learned edges become orphans pointing at a note that no longer exists."""
    pa = _write(vault, "a.md", "# A")
    _write(vault, "b.md", "# B")
    indexer.scan_vault()
    na, nb = note_id_for("a.md"), note_id_for("b.md")
    _learned(repos, na, nb)
    _learned(repos, nb, na)

    assert indexer.delete_file(pa) is True
    assert _edges_touching(repos, na) == 0


def test_scan_vault_removes_learned_edges_for_vanished_note(vault, indexer, repos):
    """A note that disappears from the vault must take its learned edges with it."""
    pa = _write(vault, "a.md", "# A")
    _write(vault, "b.md", "# B")
    indexer.scan_vault()
    na, nb = note_id_for("a.md"), note_id_for("b.md")
    _learned(repos, na, nb)
    _learned(repos, nb, na)

    pa.unlink()  # vanishes from the vault
    indexer.scan_vault()
    assert repos.notes.get_by_path("a.md") is None
    assert _edges_touching(repos, na) == 0
