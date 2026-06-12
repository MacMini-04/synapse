"""Config defaults for the events / recall / master-librarian additions."""

from __future__ import annotations

from pathlib import Path

from synapse.config import LibrarianConfig, SynapseConfig, load_config


def test_events_config_defaults():
    c = SynapseConfig()
    assert c.events.max_rows == 20000


def test_recall_config_defaults():
    c = SynapseConfig()
    assert c.recall.inhibition.enabled is True
    assert c.recall.inhibition.top_fraction == 0.2
    assert c.recall.inhibition.min_winners == 3
    assert c.recall.inhibition.strength == 0.5
    assert c.recall.escalation.min_confidence == 0.3
    assert c.recall.escalation.min_results == 3


def test_master_librarian_defaults():
    c = SynapseConfig()
    assert c.librarian.master.digest_interval_days == 7
    assert c.librarian.master.bridge_curate_min_new_notes == 25
    assert c.librarian.master.bridge_curate_max_interval_hours == 24


def test_auto_wiring_replay_defaults():
    c = SynapseConfig()
    assert c.auto_wiring.replay_enabled is True
    assert c.auto_wiring.replay_lr_factor == 0.25


def test_librarian_worker_fields_removed():
    fields = set(LibrarianConfig.model_fields)
    assert "workers_enabled" not in fields
    assert "worker_poll_seconds" not in fields
    assert "worker_cooldown_seconds" not in fields
    assert {"enabled", "claim_timeout_seconds", "master"} <= fields


def test_shipped_yaml_files_parse_with_new_sections():
    server_dir = Path(__file__).resolve().parents[1]
    project_dir = server_dir.parent
    for yaml_path in (
        server_dir / "config.yaml",
        server_dir / "config.example.yaml",
        project_dir / "docker" / "config.docker.yaml",
    ):
        c = load_config(yaml_path)
        assert c.events.max_rows == 20000, yaml_path
        assert c.recall.inhibition.enabled is True, yaml_path
        assert c.librarian.master.digest_interval_days == 7, yaml_path
        assert c.auto_wiring.replay_lr_factor == 0.25, yaml_path
