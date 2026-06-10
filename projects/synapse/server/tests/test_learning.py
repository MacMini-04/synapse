from synapse.activation.learning import apply_outcome
from synapse.storage.repos import Query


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
