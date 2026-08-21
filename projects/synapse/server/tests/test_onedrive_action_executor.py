from __future__ import annotations

import inspect
import json

import pytest

from synapse.onedrive_actions import OneDriveActionLedger, StaleETagError
from synapse.onedrive_executor import (
    ExecutionPrincipal,
    GraphActionTransport,
    GraphItem,
    OneDriveActionExecutor,
    ReceiptArtifact,
    ReceiptReadback,
)

ALICE = "usr_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
BOB = "usr_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
ITEM_URL = "https://tenant-my.sharepoint.com/personal/alice/item-1"
RENAMED_ITEM_URL = "https://tenant-my.sharepoint.com/personal/alice/new.txt"


def approved_rename(ledger: OneDriveActionLedger):
    plan = ledger.create_plan(
        ALICE,
        requester={"kind": "user", "id": "microsoft-subject-alice"},
        action_type="rename",
        drive_id="drive-1",
        item_id="item-1",
        current_etag='"etag-1"',
        before={"name": "old.txt", "parent_id": "parent-a"},
        after={"name": "new.txt", "parent_id": "parent-a"},
        collision_check="passed",
        permission_check="passed",
        rollback={"action_type": "rename", "name": "old.txt", "parent_id": "parent-a"},
    )
    ledger.preview_plan(ALICE, plan.action_id)
    return ledger.approve_with_confirmation(ALICE, plan.action_id, plan.plan_hash)


class Graph:
    def __init__(self, calls: list[str]) -> None:
        self.calls = calls
        self.items = [
            GraphItem(
                "drive-1", "item-1", '"etag-1"', "old.txt", "parent-a", True, "synapse-app", ITEM_URL
            ),
            GraphItem(
                "drive-1", "item-1", '"etag-2"', "new.txt", "parent-a", True, "synapse-app", ITEM_URL
            ),
        ]

    def get_item(self, *, drive_id: str, item_id: str, if_match: str) -> GraphItem:
        self.calls.append(f"graph.get:{drive_id}:{item_id}:{if_match}")
        return self.items.pop(0)

    def rename_item(self, *, drive_id: str, item_id: str, name: str, if_match: str) -> GraphItem:
        self.calls.append(f"graph.rename:{drive_id}:{item_id}:{name}:{if_match}")
        return GraphItem(
            "drive-1", "item-1", '"etag-2"', "new.txt", "parent-a", True, "synapse-app", ITEM_URL
        )

    def move_item(self, **kwargs):  # pragma: no cover - forbidden branch
        raise AssertionError(kwargs)

    def create_folder(self, **kwargs):  # pragma: no cover - forbidden branch
        raise AssertionError(kwargs)


class Writer:
    def __init__(self, calls: list[str]) -> None:
        self.calls = calls
        self.payload = b""

    def write_immutable_json(
        self, *, owner_user_id: str, action_id: str, content: bytes, content_hash: str
    ) -> ReceiptArtifact:
        self.calls.append("receipt.write")
        self.payload = content
        return ReceiptArtifact("activity-drive", "receipt-item", '"receipt-etag"', content_hash)

    def read_json(
        self, *, drive_id: str, item_id: str, if_match: str
    ) -> ReceiptReadback:
        self.calls.append("receipt.read")
        return ReceiptReadback(drive_id, item_id, if_match, self.payload)


class LedgerSpy:
    def __init__(self, ledger: OneDriveActionLedger, calls: list[str]) -> None:
        self.ledger = ledger
        self.calls = calls

    def __getattr__(self, name):
        value = getattr(self.ledger, name)
        if name not in {"begin_execution", "record_verified", "store_executor_receipt"}:
            return value

        def called(*args, **kwargs):
            self.calls.append(f"ledger.{name}")
            return value(*args, **kwargs)

        return called


def test_rename_executes_by_exact_ids_and_verifies_both_readbacks_before_ledger(tmp_path):
    calls: list[str] = []
    real_ledger = OneDriveActionLedger(tmp_path / "actions.db")
    plan = approved_rename(real_ledger)
    executor = OneDriveActionExecutor(
        ledger=LedgerSpy(real_ledger, calls),
        graph=Graph(calls),
        receipt_writer=Writer(calls),
        application={"id": "synapse-app", "name": "Synapse", "version": "1.0"},
        clock=lambda: "2026-08-21T12:00:00+00:00",
    )

    result = executor.execute(
        plan,
        ExecutionPrincipal(ALICE, frozenset({"onedrive.execute"})),
    )

    assert result.plan.state == "verified"
    assert result.receipt.to_dict()["receipt_hash"] == result.receipt.receipt_hash
    assert json.loads(result.written_receipt.decode("utf-8"))["action_id"] == plan.action_id
    assert calls == [
        'graph.get:drive-1:item-1:"etag-1"',
        "ledger.begin_execution",
        'graph.rename:drive-1:item-1:new.txt:"etag-1"',
        'graph.get:drive-1:item-1:"etag-2"',
        "receipt.write",
        "receipt.read",
        "ledger.record_verified",
        "ledger.store_executor_receipt",
    ]
    assert real_ledger.get_activity_receipt(ALICE, plan.action_id) == result.receipt


def make_executor(ledger, graph, writer, calls=None):
    wrapped = LedgerSpy(ledger, calls) if calls is not None else ledger
    return OneDriveActionExecutor(
        ledger=wrapped,
        graph=graph,
        receipt_writer=writer,
        application={"id": "synapse-app", "name": "Synapse", "version": "1.0"},
        clock=lambda: "2026-08-21T12:00:00+00:00",
    )


def test_stale_etag_fails_plan_before_any_mutation_with_redacted_reason(tmp_path):
    calls: list[str] = []
    ledger = OneDriveActionLedger(tmp_path / "actions.db")
    plan = approved_rename(ledger)
    graph = Graph(calls)
    graph.items[0] = GraphItem(
        "drive-1", "item-1", '"secret-new-etag"', "old.txt", "parent-a", True, "synapse-app", ITEM_URL
    )

    with pytest.raises(StaleETagError):
        make_executor(ledger, graph, Writer(calls)).execute(
            plan, ExecutionPrincipal(ALICE, frozenset({"onedrive.execute"}))
        )

    assert ledger.get_plan(ALICE, plan.action_id).state == "failed"
    assert not any(call.startswith("graph.rename") for call in calls)
    failed = ledger.list_events(ALICE, plan.action_id)[-1]
    assert failed.payload == {"reason": "execution_failed:stale_etag"}
    assert "secret" not in json.dumps(failed.payload)
    assert ledger.get_plan(ALICE, plan.action_id).rollback == plan.rollback


@pytest.mark.parametrize(
    "principal",
    [
        ExecutionPrincipal(ALICE, frozenset({"onedrive.read"})),
        ExecutionPrincipal(BOB, frozenset({"onedrive.execute"})),
    ],
)
def test_wrong_scope_or_cross_user_cannot_touch_plan_or_transport(tmp_path, principal):
    calls: list[str] = []
    ledger = OneDriveActionLedger(tmp_path / "actions.db")
    plan = approved_rename(ledger)

    with pytest.raises(PermissionError):
        make_executor(ledger, Graph(calls), Writer(calls)).execute(plan, principal)

    assert ledger.get_plan(ALICE, plan.action_id).state == "approved"
    assert calls == []


@pytest.mark.parametrize(
    "bad_item",
    [
        GraphItem(
            "drive-2", "item-1", '"etag-1"', "old.txt", "parent-a", True, "synapse-app", ITEM_URL
        ),
        GraphItem(
            "drive-1", "item-2", '"etag-1"', "old.txt", "parent-a", True, "synapse-app", ITEM_URL
        ),
        GraphItem(
            "drive-1", "item-1", '"etag-1"', "old.txt", "parent-a", True, "synapse-app", ITEM_URL, True
        ),
    ],
)
def test_redirect_or_transport_identity_mismatch_fails_closed(tmp_path, bad_item):
    calls: list[str] = []
    ledger = OneDriveActionLedger(tmp_path / "actions.db")
    plan = approved_rename(ledger)
    graph = Graph(calls)
    graph.items[0] = bad_item

    with pytest.raises(ValueError, match="identity"):
        make_executor(ledger, graph, Writer(calls)).execute(
            plan, ExecutionPrincipal(ALICE, frozenset({"onedrive.execute"}))
        )

    assert ledger.get_plan(ALICE, plan.action_id).state == "failed"
    assert not any(call.startswith("graph.rename") for call in calls)


class FailingWriter(Writer):
    def write_immutable_json(self, **kwargs):
        self.calls.append("receipt.write")
        raise RuntimeError("tenant/path/SECRET must never reach the ledger")


def test_partial_mutation_then_receipt_failure_marks_failed_without_rollback_or_verification(tmp_path):
    calls: list[str] = []
    ledger = OneDriveActionLedger(tmp_path / "actions.db")
    plan = approved_rename(ledger)

    with pytest.raises(RuntimeError, match="SECRET"):
        make_executor(ledger, Graph(calls), FailingWriter(calls), calls).execute(
            plan, ExecutionPrincipal(ALICE, frozenset({"onedrive.execute"}))
        )

    assert ledger.get_plan(ALICE, plan.action_id).state == "failed"
    assert ledger.get_activity_receipt(ALICE, plan.action_id) is None
    assert "ledger.record_verified" not in calls
    assert "ledger.store_executor_receipt" not in calls
    assert not any("delete" in call or "rollback" in call for call in calls)
    assert ledger.list_events(ALICE, plan.action_id)[-1].payload == {
        "reason": "execution_failed:RuntimeError"
    }


class BadReadbackWriter(Writer):
    def read_json(self, *, drive_id: str, item_id: str, if_match: str) -> ReceiptReadback:
        self.calls.append("receipt.read")
        return ReceiptReadback(drive_id, "wrong-receipt", if_match, self.payload)


class CorruptContentReadbackWriter(Writer):
    def read_json(self, *, drive_id: str, item_id: str, if_match: str) -> ReceiptReadback:
        self.calls.append("receipt.read")
        return ReceiptReadback(drive_id, item_id, if_match, b'{"corrupt":true}')


@pytest.mark.parametrize("writer_type", [BadReadbackWriter, CorruptContentReadbackWriter])
def test_receipt_identity_and_content_readback_must_match_before_ledger_verification(
    tmp_path, writer_type
):
    calls: list[str] = []
    ledger = OneDriveActionLedger(tmp_path / "actions.db")
    plan = approved_rename(ledger)

    with pytest.raises(ValueError, match="receipt readback"):
        make_executor(ledger, Graph(calls), writer_type(calls), calls).execute(
            plan, ExecutionPrincipal(ALICE, frozenset({"onedrive.execute"}))
        )

    assert calls[-2:] == ["receipt.write", "receipt.read"]
    assert "ledger.record_verified" not in calls
    assert "ledger.store_executor_receipt" not in calls
    assert ledger.get_plan(ALICE, plan.action_id).state == "failed"


def test_missing_personal_onedrive_application_attribution_is_preserved_as_null(tmp_path):
    calls: list[str] = []
    ledger = OneDriveActionLedger(tmp_path / "actions.db")
    plan = approved_rename(ledger)
    graph = Graph(calls)
    graph.items[1] = GraphItem(
        "drive-1", "item-1", '"etag-2"', "new.txt", "parent-a", True, None, ITEM_URL
    )

    result = make_executor(ledger, graph, Writer(calls)).execute(
        plan, ExecutionPrincipal(ALICE, frozenset({"onedrive.execute"}))
    )

    assert result.plan.state == "verified"
    assert result.receipt.payload["readback"]["application_attribution"] is None


def test_present_mismatched_application_attribution_fails_closed(tmp_path):
    calls: list[str] = []
    ledger = OneDriveActionLedger(tmp_path / "actions.db")
    plan = approved_rename(ledger)
    graph = Graph(calls)
    graph.items[1] = GraphItem(
        "drive-1", "item-1", '"etag-2"', "new.txt", "parent-a", True, "other-app", ITEM_URL
    )

    with pytest.raises(ValueError, match="application attribution mismatch"):
        make_executor(ledger, graph, Writer(calls)).execute(
            plan, ExecutionPrincipal(ALICE, frozenset({"onedrive.execute"}))
        )

    assert ledger.get_plan(ALICE, plan.action_id).state == "failed"
    assert ledger.get_activity_receipt(ALICE, plan.action_id) is None


def test_execution_receipt_contains_complete_plan_and_verified_readback_contract(tmp_path):
    calls: list[str] = []
    ledger = OneDriveActionLedger(tmp_path / "actions.db")
    plan = approved_rename(ledger)

    graph = Graph(calls)
    graph.items[1] = GraphItem(
        "drive-1",
        "item-1",
        '"etag-2"',
        "new.txt",
        "parent-a",
        True,
        "synapse-app",
        RENAMED_ITEM_URL,
    )
    result = make_executor(ledger, graph, Writer(calls)).execute(
        plan, ExecutionPrincipal(ALICE, frozenset({"onedrive.execute"}))
    )

    payload = json.loads(result.written_receipt)
    assert payload == {
        "schema": "synapse.activity.onedrive-action-execution/v1",
        "action_id": plan.action_id,
        "owner_user_id": ALICE,
        "plan_hash": plan.plan_hash,
        "requester": plan.requester,
        "source_web_url": ITEM_URL,
        "requested_at": plan.created_at,
        "executed_at": "2026-08-21T12:00:00+00:00",
        "before": {"name": "old.txt", "parent_id": "parent-a"},
        "after": {"name": "new.txt", "parent_id": "parent-a"},
        "authorization": plan.authorization,
        "app": {"id": "synapse-app", "name": "Synapse", "version": "1.0"},
        "readback": {
            "drive_id": "drive-1",
            "item_id": "item-1",
            "etag": '"etag-2"',
            "name": "new.txt",
            "parent_id": "parent-a",
            "permissions_verified": True,
            "application_attribution": "synapse-app",
            "web_url": RENAMED_ITEM_URL,
        },
        "rollback": plan.rollback,
        "receipt_hash": result.receipt.receipt_hash,
    }
    assert result.receipt.to_dict() == payload


def action_plan(ledger, action_type: str):
    values = {
        "requester": {"kind": "user", "id": "microsoft-subject-alice"},
        "drive_id": "drive-1",
        "current_etag": '"etag-1"',
        "collision_check": "passed",
        "permission_check": "passed",
    }
    if action_type == "move":
        values.update(
            action_type="move",
            item_id="item-1",
            before={"name": "old.txt", "parent_id": "parent-a"},
            after={"name": "old.txt", "parent_id": "parent-b"},
            rollback={"action_type": "move", "name": "old.txt", "parent_id": "parent-a"},
        )
    else:
        values.update(
            action_type="create_folder",
            item_id="parent-a",
            before={"name": "Parent", "parent_id": "root"},
            after={"name": "New Folder", "parent_id": "parent-a"},
            rollback={
                "action_type": "delete_created_folder",
                "name": "New Folder",
                "parent_id": "parent-a",
            },
        )
    plan = ledger.create_plan(ALICE, **values)
    ledger.preview_plan(ALICE, plan.action_id)
    return ledger.approve_with_confirmation(ALICE, plan.action_id, plan.plan_hash)


class OtherActionsGraph(Graph):
    def __init__(self, calls: list[str], action_type: str) -> None:
        self.calls = calls
        self.action_type = action_type
        if action_type == "move":
            self.items = [
                GraphItem(
                    "drive-1", "item-1", '"etag-1"', "old.txt", "parent-a", True, "synapse-app", ITEM_URL
                ),
                GraphItem(
                    "drive-1", "item-1", '"etag-2"', "old.txt", "parent-b", True, "synapse-app", ITEM_URL
                ),
            ]
        else:
            self.items = [
                GraphItem(
                    "drive-1", "parent-a", '"etag-1"', "Parent", "root", True, "synapse-app", ITEM_URL
                ),
                GraphItem(
                    "drive-1", "created-folder", '"etag-2"', "New Folder", "parent-a", True, "synapse-app", ITEM_URL
                ),
            ]

    def move_item(self, *, drive_id, item_id, parent_id, if_match):
        self.calls.append(f"graph.move:{drive_id}:{item_id}:{parent_id}:{if_match}")
        return GraphItem(
            drive_id, item_id, '"etag-2"', "old.txt", parent_id, True, "synapse-app", ITEM_URL
        )

    def create_folder(self, *, drive_id, parent_item_id, name, if_match):
        self.calls.append(f"graph.create:{drive_id}:{parent_item_id}:{name}:{if_match}")
        return GraphItem(
            drive_id, "created-folder", '"etag-2"', name, parent_item_id, True, "synapse-app", ITEM_URL
        )


@pytest.mark.parametrize("action_type,mutation_prefix", [("move", "graph.move"), ("create_folder", "graph.create")])
def test_only_bounded_move_and_create_folder_methods_are_dispatched(tmp_path, action_type, mutation_prefix):
    calls: list[str] = []
    ledger = OneDriveActionLedger(tmp_path / "actions.db")
    plan = action_plan(ledger, action_type)

    result = make_executor(ledger, OtherActionsGraph(calls, action_type), Writer(calls)).execute(
        plan, ExecutionPrincipal(ALICE, frozenset({"onedrive.execute"}))
    )

    assert result.plan.state == "verified"
    assert any(call.startswith(mutation_prefix) for call in calls)
    assert result.receipt.payload["rollback"] == plan.rollback


def test_executor_ports_expose_no_paths_urls_or_delete_operation():
    for method_name in ("get_item", "rename_item", "move_item", "create_folder"):
        parameters = inspect.signature(getattr(GraphActionTransport, method_name)).parameters
        assert "path" not in parameters
        assert "url" not in parameters
    assert not hasattr(GraphActionTransport, "delete_item")
    assert not hasattr(OneDriveActionExecutor, "rollback")


@pytest.mark.parametrize(
    "overrides",
    [
        {"drive_id": "https://graph.microsoft.com/v1.0/drives/x"},
        {"item_id": "/drive/root:/folder/file"},
        {"before": {"name": "old.txt", "parent_id": "folder/child"}},
        {"after": {"name": "new.txt", "parent_id": "https://example.invalid/parent"}},
    ],
)
def test_plan_identifiers_can_never_be_paths_or_urls(tmp_path, overrides):
    ledger = OneDriveActionLedger(tmp_path / "actions.db")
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

    with pytest.raises(ValueError, match="opaque ID"):
        ledger.create_plan(ALICE, **values)


@pytest.mark.parametrize(
    "web_url",
    [
        "http://tenant-my.sharepoint.com/item-1",
        "ftp://tenant-my.sharepoint.com/item-1",
        "/personal/alice/item-1",
        "not a url",
        "https://tenant-my.sharepoint.com/item 1",
        None,
    ],
)
def test_graph_item_rejects_non_https_or_invalid_authoritative_web_url(web_url):
    with pytest.raises(ValueError, match="web_url.*HTTPS"):
        GraphItem(
            "drive-1",
            "item-1",
            '"etag-1"',
            "old.txt",
            "parent-a",
            True,
            "synapse-app",
            web_url=web_url,
        )
