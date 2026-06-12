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
