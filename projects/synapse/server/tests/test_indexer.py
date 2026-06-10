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
