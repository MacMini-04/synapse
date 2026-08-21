from __future__ import annotations

import json
import sqlite3

import pytest

from synapse.onedrive_actions import OneDriveActionLedger, StaleETagError

ALICE = "usr_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
BOB = "usr_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"


def rename_kwargs(**overrides):
    values = {
        "requester": {"kind": "user", "id": "microsoft-subject-alice"},
        "action_type": "rename",
        "drive_id": "drive-1",
        "item_id": "item-1",
        "current_etag": '"etag-1"',
        "before": {"name": "old.txt", "parent_id": "parent-a"},
        "after": {"name": "new.txt", "parent_id": "parent-a"},
        "collision_check": "passed",
        "permission_check": "passed",
        "rollback": {"action_type": "rename", "name": "old.txt", "parent_id": "parent-a"},
    }
    values.update(overrides)
    return values


def test_creates_owner_scoped_rename_plan_with_exact_snapshot(tmp_path):
    ledger = OneDriveActionLedger(tmp_path / "actions.db")

    plan = ledger.create_plan(ALICE, **rename_kwargs())

    assert plan.owner_user_id == ALICE
    assert plan.action_type == "rename"
    assert plan.drive_id == "drive-1"
    assert plan.item_id == "item-1"
    assert plan.current_etag == '"etag-1"'
    assert plan.before.name == "old.txt"
    assert plan.after.name == "new.txt"
    assert plan.state == "draft"
    assert len(plan.plan_hash) == 64
    assert ledger.get_plan(ALICE, plan.action_id) == plan


def test_only_owner_can_read_mutate_approve_or_list_plan_events(tmp_path):
    ledger = OneDriveActionLedger(tmp_path / "actions.db")
    plan = ledger.create_plan(ALICE, **rename_kwargs())

    operations = (
        lambda: ledger.get_plan(BOB, plan.action_id),
        lambda: ledger.preview_plan(BOB, plan.action_id),
        lambda: ledger.revise_plan(
            BOB,
            plan.action_id,
            expected_plan_hash=plan.plan_hash,
            after={"name": "x", "parent_id": "parent-a"},
        ),
        lambda: ledger.approve_with_confirmation(BOB, plan.action_id, plan.plan_hash),
        lambda: ledger.list_events(BOB, plan.action_id),
    )
    for operation in operations:
        with pytest.raises(PermissionError):
            operation()


def test_preview_requires_checks_and_confirmation_is_bound_to_exact_hash(tmp_path):
    ledger = OneDriveActionLedger(tmp_path / "actions.db")
    pending = ledger.create_plan(ALICE, **rename_kwargs(collision_check="pending"))
    with pytest.raises(ValueError, match="checks"):
        ledger.preview_plan(ALICE, pending.action_id)

    plan = ledger.create_plan(ALICE, **rename_kwargs())
    preview = ledger.preview_plan(ALICE, plan.action_id)
    assert preview.state == "previewed"
    with pytest.raises(ValueError, match="plan hash"):
        ledger.approve_with_confirmation(ALICE, plan.action_id, "0" * 64)

    approved = ledger.approve_with_confirmation(ALICE, plan.action_id, plan.plan_hash)
    assert approved.state == "approved"
    assert approved.authorization == {
        "kind": "explicit_confirmation",
        "confirmed_by": ALICE,
        "plan_hash": plan.plan_hash,
    }


def test_any_plan_mutation_changes_hash_and_invalidates_approval(tmp_path):
    ledger = OneDriveActionLedger(tmp_path / "actions.db")
    plan = ledger.create_plan(ALICE, **rename_kwargs())
    ledger.preview_plan(ALICE, plan.action_id)
    ledger.approve_with_confirmation(ALICE, plan.action_id, plan.plan_hash)

    revised = ledger.revise_plan(
        ALICE,
        plan.action_id,
        expected_plan_hash=plan.plan_hash,
        after={"name": "final.txt", "parent_id": "parent-a"},
    )

    assert revised.plan_hash != plan.plan_hash
    assert revised.revision == 2
    assert revised.state == "draft"
    assert revised.authorization is None
    with pytest.raises(ValueError, match="plan hash"):
        ledger.preview_plan(ALICE, plan.action_id, expected_plan_hash=plan.plan_hash)


def test_stale_etag_fails_closed_before_execution_state(tmp_path):
    ledger = OneDriveActionLedger(tmp_path / "actions.db")
    plan = ledger.create_plan(ALICE, **rename_kwargs())
    ledger.preview_plan(ALICE, plan.action_id)
    ledger.approve_with_confirmation(ALICE, plan.action_id, plan.plan_hash)

    with pytest.raises(StaleETagError):
        ledger.begin_execution(ALICE, plan.action_id, plan.plan_hash, current_etag='"etag-2"')
    assert ledger.get_plan(ALICE, plan.action_id).state == "approved"

    executing = ledger.begin_execution(
        ALICE, plan.action_id, plan.plan_hash, current_etag='"etag-1"'
    )
    assert executing.state == "executing"


def test_versioned_standing_rule_is_bounded_and_matches_every_constraint(tmp_path):
    ledger = OneDriveActionLedger(tmp_path / "actions.db")
    rule = ledger.create_standing_rule(
        ALICE,
        action_types={"move"},
        source_parent_ids={"source-a"},
        destination_parent_ids={"dest-a"},
        max_item_count=2,
    )
    plan = ledger.create_plan(
        ALICE,
        **rename_kwargs(
            action_type="move",
            before={"name": "report.txt", "parent_id": "source-a"},
            after={"name": "report.txt", "parent_id": "dest-a"},
            rollback={"action_type": "move", "name": "report.txt", "parent_id": "source-a"},
        ),
    )
    ledger.preview_plan(ALICE, plan.action_id)

    with pytest.raises(ValueError, match="version"):
        ledger.approve_with_standing_rule(ALICE, plan.action_id, rule.rule_id, rule.version + 1, 1)
    with pytest.raises(ValueError, match="item count"):
        ledger.approve_with_standing_rule(ALICE, plan.action_id, rule.rule_id, rule.version, 3)

    approved = ledger.approve_with_standing_rule(
        ALICE, plan.action_id, rule.rule_id, rule.version, 1
    )
    assert approved.authorization["kind"] == "standing_rule"
    assert approved.authorization["rule_id"] == rule.rule_id
    assert approved.authorization["rule_version"] == 1
    assert approved.authorization["plan_hash"] == plan.plan_hash


def test_inactive_or_nonmatching_standing_rules_cannot_authorize(tmp_path):
    ledger = OneDriveActionLedger(tmp_path / "actions.db")
    plan = ledger.create_plan(ALICE, **rename_kwargs())
    ledger.preview_plan(ALICE, plan.action_id)
    nonmatching = ledger.create_standing_rule(
        ALICE,
        action_types={"move"},
        source_parent_ids={"parent-a"},
        destination_parent_ids={"parent-a"},
        max_item_count=1,
    )
    with pytest.raises(PermissionError, match="does not match"):
        ledger.approve_with_standing_rule(ALICE, plan.action_id, nonmatching.rule_id, 1, 1)

    matching = ledger.create_standing_rule(
        ALICE,
        action_types={"rename"},
        source_parent_ids={"parent-a"},
        destination_parent_ids={"parent-a"},
        max_item_count=1,
    )
    ledger.revoke_standing_rule(ALICE, matching.rule_id, matching.version)
    with pytest.raises(PermissionError, match="inactive"):
        ledger.approve_with_standing_rule(ALICE, plan.action_id, matching.rule_id, 1, 1)


def test_receipt_is_deterministic_complete_owner_scoped_and_immutable(tmp_path):
    database = tmp_path / "actions.db"
    ledger = OneDriveActionLedger(database)
    plan = ledger.create_plan(ALICE, **rename_kwargs())
    ledger.preview_plan(ALICE, plan.action_id)
    ledger.approve_with_confirmation(ALICE, plan.action_id, plan.plan_hash)
    ledger.begin_execution(ALICE, plan.action_id, plan.plan_hash, current_etag='"etag-1"')
    verified = ledger.record_verified(
        ALICE,
        plan.action_id,
        readback={
            "drive_id": "drive-1",
            "item_id": "item-1",
            "etag": '"etag-2"',
            "name": "new.txt",
            "parent_id": "parent-a",
            "permissions_verified": True,
            "application_attribution": "synapse-app-id",
        },
    )
    receipt = ledger.create_activity_receipt(
        ALICE,
        plan.action_id,
        app={"id": "synapse-app-id", "name": "Synapse", "version": "1.0"},
        source_web_url="https://tenant.sharepoint.com/item-1",
        timestamps={"requested_at": plan.created_at, "verified_at": verified.updated_at},
        receipt_readback={"verified": True, "etag": '"receipt-etag"', "item_id": "receipt-item"},
    )

    payload = receipt.to_dict()
    assert payload["schema"] == "synapse.activity.onedrive-action/v1"
    assert payload["app"] == {"id": "synapse-app-id", "name": "Synapse", "version": "1.0"}
    assert payload["action_id"] == plan.action_id
    assert payload["requester"] == plan.requester
    assert payload["authorization"]["plan_hash"] == plan.plan_hash
    assert payload["before"] == {"name": "old.txt", "parent_id": "parent-a"}
    assert payload["after"] == {"name": "new.txt", "parent_id": "parent-a"}
    assert payload["source_web_url"].startswith("https://")
    assert payload["readback_verification"]["etag"] == '"etag-2"'
    assert payload["rollback"] == plan.rollback
    assert (
        receipt.receipt_hash
        == ledger.create_activity_receipt(
            ALICE,
            plan.action_id,
            app={"id": "synapse-app-id", "name": "Synapse", "version": "1.0"},
            source_web_url="https://tenant.sharepoint.com/item-1",
            timestamps={"requested_at": plan.created_at, "verified_at": verified.updated_at},
            receipt_readback={
                "verified": True,
                "etag": '"receipt-etag"',
                "item_id": "receipt-item",
            },
        ).receipt_hash
    )
    with pytest.raises(PermissionError):
        ledger.get_activity_receipt(BOB, plan.action_id)

    ledger.close()
    with sqlite3.connect(database) as connection:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE onedrive_activity_receipts SET receipt_json = '{}' ")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("DELETE FROM onedrive_activity_receipts")


def test_rejects_paths_user_overrides_extra_fields_and_unbounded_inputs(tmp_path):
    ledger = OneDriveActionLedger(tmp_path / "actions.db")
    for field, value in (
        ("before", {"name": "folder/file.txt", "parent_id": "parent-a"}),
        ("after", {"name": "new.txt", "parent_id": "parent-a", "path": "/private"}),
        ("requester", {"kind": "user", "id": "alice", "owner_user_id": BOB}),
    ):
        kwargs = rename_kwargs(**{field: value})
        with pytest.raises(ValueError):
            ledger.create_plan(ALICE, **kwargs)

    with pytest.raises(TypeError):
        ledger.create_plan(ALICE, **rename_kwargs(), metadata={"x": "y"})
    with pytest.raises(ValueError, match="bounded"):
        ledger.create_plan(ALICE, **rename_kwargs(after={"name": "x" * 513, "parent_id": "p"}))


def test_move_and_create_folder_require_exact_inverse_rollback(tmp_path):
    ledger = OneDriveActionLedger(tmp_path / "actions.db")
    move = ledger.create_plan(
        ALICE,
        **rename_kwargs(
            action_type="move",
            before={"name": "report.txt", "parent_id": "source"},
            after={"name": "report.txt", "parent_id": "destination"},
            rollback={"action_type": "move", "name": "report.txt", "parent_id": "source"},
        ),
    )
    folder = ledger.create_plan(
        ALICE,
        **rename_kwargs(
            action_type="create_folder",
            item_id="destination-parent",
            before={"name": "destination", "parent_id": "root"},
            after={"name": "New Folder", "parent_id": "destination-parent"},
            rollback={
                "action_type": "delete_created_folder",
                "name": "New Folder",
                "parent_id": "destination-parent",
            },
        ),
    )
    assert move.action_type == "move"
    assert folder.action_type == "create_folder"

    for kwargs in (
        rename_kwargs(
            rollback={"action_type": "rename", "name": "wrong.txt", "parent_id": "parent-a"}
        ),
        rename_kwargs(
            action_type="move",
            before={"name": "report.txt", "parent_id": "source"},
            after={"name": "renamed.txt", "parent_id": "destination"},
            rollback={"action_type": "move", "name": "report.txt", "parent_id": "source"},
        ),
    ):
        with pytest.raises(ValueError, match="exact|move"):
            ledger.create_plan(ALICE, **kwargs)


def test_standing_rule_revisions_are_new_versions_and_cross_user_safe(tmp_path):
    ledger = OneDriveActionLedger(tmp_path / "actions.db")
    first = ledger.create_standing_rule(
        ALICE,
        action_types={"rename"},
        source_parent_ids={"parent-a"},
        destination_parent_ids={"parent-a"},
        max_item_count=1,
    )
    second = ledger.revise_standing_rule(
        ALICE,
        first.rule_id,
        first.version,
        action_types={"rename", "move"},
        source_parent_ids={"parent-a"},
        destination_parent_ids={"parent-a", "parent-b"},
        max_item_count=2,
    )
    assert second.rule_id == first.rule_id
    assert second.version == 2
    assert second.active is True
    with pytest.raises(PermissionError):
        ledger.revoke_standing_rule(BOB, first.rule_id, second.version)
    with pytest.raises(PermissionError):
        ledger.revise_standing_rule(
            BOB,
            first.rule_id,
            second.version,
            action_types={"rename"},
            source_parent_ids={"parent-a"},
            destination_parent_ids={"parent-a"},
            max_item_count=1,
        )


def test_terminal_or_executing_plan_cannot_be_revised_and_receipt_times_are_exact(tmp_path):
    ledger = OneDriveActionLedger(tmp_path / "actions.db")
    plan = ledger.create_plan(ALICE, **rename_kwargs())
    ledger.preview_plan(ALICE, plan.action_id)
    ledger.approve_with_confirmation(ALICE, plan.action_id, plan.plan_hash)
    ledger.begin_execution(ALICE, plan.action_id, plan.plan_hash, current_etag='"etag-1"')
    with pytest.raises(ValueError, match="executing"):
        ledger.revise_plan(
            ALICE,
            plan.action_id,
            expected_plan_hash=plan.plan_hash,
            after={"name": "changed.txt", "parent_id": "parent-a"},
        )

    verified = ledger.record_verified(
        ALICE,
        plan.action_id,
        readback={
            "drive_id": "drive-1",
            "item_id": "item-1",
            "etag": '"etag-2"',
            "name": "new.txt",
            "parent_id": "parent-a",
            "permissions_verified": True,
            "application_attribution": "synapse-app-id",
        },
    )
    with pytest.raises(ValueError, match="timestamps"):
        ledger.create_activity_receipt(
            ALICE,
            plan.action_id,
            app={"id": "synapse-app-id", "name": "Synapse", "version": "1.0"},
            source_web_url="https://tenant.sharepoint.com/item-1",
            timestamps={"requested_at": "forged", "verified_at": verified.updated_at},
            receipt_readback={
                "verified": True,
                "etag": '"receipt-etag"',
                "item_id": "receipt-item",
            },
        )


def test_events_are_append_only_and_plans_cannot_be_deleted(tmp_path):
    database = tmp_path / "actions.db"
    ledger = OneDriveActionLedger(database)
    plan = ledger.create_plan(ALICE, **rename_kwargs())
    ledger.preview_plan(ALICE, plan.action_id)
    assert [event.event_type for event in ledger.list_events(ALICE, plan.action_id)] == [
        "created",
        "previewed",
    ]
    ledger.close()

    with sqlite3.connect(database) as connection:
        for statement in (
            "UPDATE onedrive_action_events SET event_type = 'rewritten'",
            "DELETE FROM onedrive_action_events",
            "DELETE FROM onedrive_action_plans",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(statement)
            connection.rollback()

        event_payloads = [
            json.loads(row[0])
            for row in connection.execute(
                "SELECT payload_json FROM onedrive_action_events ORDER BY event_id"
            )
        ]
    assert event_payloads[0]["plan_hash"] == plan.plan_hash
