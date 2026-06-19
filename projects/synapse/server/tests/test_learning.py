from synapse.activation.auto_wiring import AutoWiringDaemon
from synapse.activation.learning import apply_outcome
from synapse.storage.repos import Query, note_id_for


def _seed_recall(repos):
    repos.queries.insert(Query(id="q1", text="t"))
    repos.queries.add_firing("q1", "n1", 0.9, 0)
    repos.queries.add_firing("q1", "n2", 0.8, 1)


def _learned_weight(repos, src, dst):
    row = repos.notes.conn.execute(
        "SELECT weight FROM edges WHERE src=? AND dst=? AND edge_type='learned'", (src, dst)
    ).fetchone()
    return row["weight"] if row else None


def test_success_strengthens(repos, cfg):
    _seed_recall(repos)
    apply_outcome(repos, "q1", "success", cfg)
    assert _learned_weight(repos, "n1", "n2") > 1.0
    assert repos.queries.get("q1").outcome == "success"


def test_failure_weakens(repos, cfg):
    _seed_recall(repos)
    apply_outcome(repos, "q1", "failure", cfg)
    assert _learned_weight(repos, "n1", "n2") < 1.0

# ------------------------------------------------------------------ replay
def _write(vault, rel, text):
    p = vault / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _quiet_daemon(repos, embeddings, cfg):
    """Daemon with every other pass neutralized, so only replay moves weights."""
    return AutoWiringDaemon(
        repos=repos,
        embed_provider=embeddings,
        cfg=cfg,
        cooccurrence_threshold=99,     # pass 1 (co-occurrence) never fires
        strengthen_success_boost=0.0,  # pass 3 (pathways) adds nothing
    )


def _seed_success_recall(vault, indexer, repos):
    """Two indexed notes (verified zero FakeEmbeddings similarity, no links or
    shared tags -> no edges between them), one successful co-firing recall,
    and a known learned edge at weight 0.5."""
    _write(vault, "a.md", "---\ntitle: Neurons\n---\nNeurons fire together and wire together.")
    _write(vault, "b.md", "---\ntitle: Sailing\n---\nA ketch sails the harbor.")
    indexer.scan_vault()
    na, nb = note_id_for("a.md"), note_id_for("b.md")
    repos.queries.insert(Query(id="q1", text="neurons sailing", outcome="success"))
    repos.queries.add_firing("q1", na, 0.9, 0)
    repos.queries.add_firing("q1", nb, 0.8, 0)
    conn = repos.notes.conn
    conn.execute(
        "INSERT INTO edges (src, dst, edge_type, weight) VALUES (?, ?, 'learned', 0.5)",
        (na, nb),
    )
    conn.commit()
    return na, nb


def test_replay_strengthens_cofired_learned_edge(vault, indexer, repos, embeddings, cfg):
    na, nb = _seed_success_recall(vault, indexer, repos)
    summary = _quiet_daemon(repos, embeddings, cfg).run()
    assert summary.replayed > 0
    assert summary.as_dict()["replayed"] == summary.replayed
    # consolidated at hebbian_lr * replay_lr_factor: strictly stronger
    assert _learned_weight(repos, na, nb) > 0.5


def test_replay_disabled_is_a_noop(vault, indexer, repos, embeddings, cfg):
    na, nb = _seed_success_recall(vault, indexer, repos)
    cfg.auto_wiring.replay_enabled = False
    summary = _quiet_daemon(repos, embeddings, cfg).run()
    assert summary.replayed == 0
    assert _learned_weight(repos, na, nb) == 0.5  # untouched


# ----------------------------------------------- pathway strengthening (pass 3)
def _typed_weight(repos, src, dst, etype):
    row = repos.notes.conn.execute(
        "SELECT weight FROM edges WHERE src=? AND dst=? AND edge_type=?",
        (src, dst, etype),
    ).fetchone()
    return row["weight"] if row else None


def test_pathway_strengthening_leaves_non_learned_edges_untouched(
    vault, indexer, repos, embeddings, cfg
):
    """Pass 3 strengthens recall pathways, but must only touch LEARNED edges.
    A semantic edge between two co-fired notes must keep its cosine weight, not
    get inflated toward the ceiling (which destroys its similarity meaning)."""
    _write(vault, "a.md", "neuron synapse activation spreading network")
    _write(vault, "b.md", "neuron synapse activation spreading cortex")
    indexer.scan_vault()
    na, nb = note_id_for("a.md"), note_id_for("b.md")
    before = _typed_weight(repos, na, nb, "semantic")
    assert before is not None and before <= 1.0  # cosine similarity

    # a successful recall whose firing walks na -> nb on consecutive steps
    repos.queries.insert(Query(id="q1", text="neuron", outcome="success"))
    repos.queries.add_firing("q1", na, 0.9, 0)
    repos.queries.add_firing("q1", nb, 0.8, 1)

    cfg.auto_wiring.replay_enabled = False  # isolate pass 3
    AutoWiringDaemon(
        repos=repos, embed_provider=embeddings, cfg=cfg,
        cooccurrence_threshold=99,  # pass 1 never fires
        # default strengthen_success_boost (0.1) keeps pass 3 active
    ).run()

    assert _typed_weight(repos, na, nb, "semantic") == before  # unchanged


# ----------------------------------------------- semantic bridging saturation
def test_semantic_bridging_caps_edges_per_node(vault, indexer, repos, embeddings, cfg):
    """In a tightly clustered set, bridging must cap each node's new edges
    (top-k), or a small graph saturates into a fully-connected mesh that kills
    spreading-activation selectivity."""
    top_k = getattr(cfg.edges, "semantic_top_k", 6)
    n = top_k + 2  # more peers than the cap, all mutually similar
    body = "neuron synapse activation spreading network cortex dendrite"
    ids = []
    for i in range(n):
        _write(vault, f"n{i}.md", f"# Node {i}\n\n{body}")
        indexer.index_file(vault / f"n{i}.md")  # note + embedding, but NO edges
        ids.append(note_id_for(f"n{i}.md"))
    assert repos.edges.all() == []  # nothing wired yet

    cfg.auto_wiring.replay_enabled = False
    AutoWiringDaemon(
        repos=repos, embed_provider=embeddings, cfg=cfg,
        cooccurrence_threshold=99,  # only the bridging pass runs
    ).run()

    learned = [e for e in repos.edges.all() if e.edge_type == "learned"]
    assert learned  # bridging did create edges
    for nid in ids:
        out = sum(1 for e in learned if e.src == nid)
        assert out <= top_k, f"node {nid} has {out} bridges (> cap {top_k})"


def test_cooccurrence_wiring_skips_deleted_notes(vault, indexer, repos, embeddings, cfg):
    """Co-occurrence wiring reads the firings table, which keeps rows for notes
    that were later deleted. It must not resurrect those into learned edges —
    that re-creates the very orphans the delete path is supposed to prevent."""
    _write(vault, "live.md", "---\ntitle: Live\n---\nA live note.")
    indexer.scan_vault()
    live = note_id_for("live.md")
    ghost = note_id_for("deleted.md")  # never indexed -> not a current note

    # two successful recalls where the live note co-fired with the absent ghost
    for q in ("q1", "q2"):
        repos.queries.insert(Query(id=q, text="x", outcome="success"))
        repos.queries.add_firing(q, live, 0.9, 0)
        repos.queries.add_firing(q, ghost, 0.8, 0)

    cfg.auto_wiring.replay_enabled = False
    AutoWiringDaemon(
        repos=repos, embed_provider=embeddings, cfg=cfg,
        cooccurrence_threshold=2,  # live+ghost co-fired twice -> would wire
    ).run()

    orphan_learned = repos.notes.conn.execute(
        "SELECT COUNT(*) FROM edges WHERE edge_type='learned' AND (src=? OR dst=?)",
        (ghost, ghost),
    ).fetchone()[0]
    assert orphan_learned == 0
