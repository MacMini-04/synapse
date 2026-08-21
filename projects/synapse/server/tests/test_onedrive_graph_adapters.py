from __future__ import annotations

import hashlib
import json
from urllib.error import HTTPError

import pytest

from synapse.onedrive_executor import (
    GraphAdapterError,
    MicrosoftGraphActionTransport,
    MicrosoftGraphSynapseActivityReceiptWriter,
)

ITEM = {
    "id": "item / 1",
    "eTag": '"etag-2"',
    "name": "new.txt",
    "webUrl": "https://tenant-my.sharepoint.com/new.txt",
    "parentReference": {"driveId": "drive / 1", "id": "parent-1"},
    "lastModifiedBy": {"application": {"id": "synapse-app"}},
}


class FakeResponse:
    def __init__(self, body: bytes, *, status: int = 200, url: str = "") -> None:
        self.body = body
        self.status = status
        self.url = url
        self.read_size = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, size: int) -> bytes:
        self.read_size = size
        return self.body[:size]

    def geturl(self) -> str:
        return self.url


class FakeOpener:
    def __init__(self, responses=(), error=None) -> None:
        self.responses = list(responses)
        self.error = error
        self.calls = []

    def open(self, request, *, timeout):
        self.calls.append((request, timeout))
        if self.error is not None:
            raise self.error
        response = self.responses.pop(0)
        if not response.url:
            response.url = request.full_url
        return response


def test_get_item_uses_exact_encoded_graph_url_headers_bounds_and_parses_item():
    response = FakeResponse(json.dumps(ITEM).encode())
    opener = FakeOpener([response])
    verifier_calls = []
    graph = MicrosoftGraphActionTransport(
        token_provider=lambda: "access-secret",
        permissions_verifier=lambda drive_id, item_id: verifier_calls.append((drive_id, item_id)) or True,
        timeout_seconds=4.5,
        max_response_bytes=256,
        _opener=opener,
    )

    item = graph.get_item(drive_id="drive / 1", item_id="item / 1", if_match='"etag-1"')

    request, timeout = opener.calls[0]
    assert request.full_url == (
        "https://graph.microsoft.com/v1.0/drives/drive%20%2F%201/items/item%20%2F%201"
    )
    assert request.get_method() == "GET"
    assert request.data is None
    assert request.get_header("Authorization") == "Bearer access-secret"
    assert request.get_header("Accept") == "application/json"
    assert request.get_header("If-match") == '"etag-1"'
    assert timeout == 4.5
    assert response.read_size == 257
    assert item.drive_id == "drive / 1"
    assert item.item_id == "item / 1"
    assert item.etag == '"etag-2"'
    assert item.name == "new.txt"
    assert item.parent_id == "parent-1"
    assert item.web_url == "https://tenant-my.sharepoint.com/new.txt"
    assert item.permissions_verified is True
    assert item.application_attribution == "synapse-app"
    assert item.redirected is False
    assert verifier_calls == [("drive / 1", "item / 1")]


def graph_with_responses(*responses):
    opener = FakeOpener(responses)
    return (
        MicrosoftGraphActionTransport(
            token_provider=lambda: "access-secret",
            permissions_verifier=lambda _drive_id, _item_id: True,
            _opener=opener,
        ),
        opener,
    )


def item_payload(*, item_id="item-1", name="old.txt", parent_id="parent-1", app=True):
    payload = {
        "id": item_id,
        "eTag": '"etag-2"',
        "name": name,
        "webUrl": "https://tenant-my.sharepoint.com/item",
        "parentReference": {"driveId": "drive-1", "id": parent_id},
    }
    if app:
        payload["lastModifiedBy"] = {"application": {"id": "synapse-app"}}
    return payload


def test_rename_and_move_use_exact_patch_bodies_and_if_match():
    graph, opener = graph_with_responses(
        FakeResponse(json.dumps(item_payload(name="new.txt")).encode()),
        FakeResponse(json.dumps(item_payload(parent_id="parent-2")).encode()),
    )

    graph.rename_item(
        drive_id="drive-1", item_id="item-1", name="new.txt", if_match='"etag-1"'
    )
    graph.move_item(
        drive_id="drive-1", item_id="item-1", parent_id="parent-2", if_match='"etag-2"'
    )

    rename = opener.calls[0][0]
    move = opener.calls[1][0]
    assert rename.full_url == "https://graph.microsoft.com/v1.0/drives/drive-1/items/item-1"
    assert rename.get_method() == "PATCH"
    assert rename.data == b'{"name":"new.txt"}'
    assert rename.get_header("If-match") == '"etag-1"'
    assert rename.get_header("Content-type") == "application/json"
    assert move.get_method() == "PATCH"
    assert move.data == b'{"parentReference":{"id":"parent-2"}}'
    assert move.get_header("If-match") == '"etag-2"'


def test_create_folder_posts_fail_on_conflict_semantics_and_parent_precondition():
    created = item_payload(item_id="created-1", name="New Folder", parent_id="parent-1")
    graph, opener = graph_with_responses(
        FakeResponse(json.dumps(created).encode(), status=201)
    )

    item = graph.create_folder(
        drive_id="drive-1",
        parent_item_id="parent-1",
        name="New Folder",
        if_match='"parent-etag"',
    )

    request = opener.calls[0][0]
    assert request.full_url == (
        "https://graph.microsoft.com/v1.0/drives/drive-1/items/parent-1/children"
    )
    assert request.get_method() == "POST"
    assert json.loads(request.data) == {
        "@microsoft.graph.conflictBehavior": "fail",
        "folder": {},
        "name": "New Folder",
    }
    assert request.get_header("If-match") == '"parent-etag"'
    assert item.item_id == "created-1"
    assert item.parent_id == "parent-1"


def test_missing_application_attribution_is_parsed_as_none():
    graph, _ = graph_with_responses(
        FakeResponse(json.dumps(item_payload(app=False)).encode())
    )

    item = graph.get_item(drive_id="drive-1", item_id="item-1", if_match='"etag"')

    assert item.application_attribution is None


def test_graph_item_payload_identity_mismatch_is_rejected():
    raw = item_payload()
    raw["parentReference"]["driveId"] = "wrong-drive"
    graph, _ = graph_with_responses(FakeResponse(json.dumps(raw).encode()))

    with pytest.raises(GraphAdapterError, match="identity mismatch"):
        graph.get_item(drive_id="drive-1", item_id="item-1", if_match='"etag"')


def test_receipt_upload_is_immutable_and_readback_uses_returned_exact_identity():
    content = b'{"action_id":"act / 1"}'
    content_hash = hashlib.sha256(content).hexdigest()
    uploaded = {
        "id": "receipt / 1",
        "eTag": '"receipt-etag"',
        "name": "act / 1.json",
        "parentReference": {"driveId": "activity / drive", "id": "activity / folder"},
    }
    opener = FakeOpener(
        [
            FakeResponse(json.dumps(uploaded).encode(), status=201),
            FakeResponse(content),
        ]
    )
    writer = MicrosoftGraphSynapseActivityReceiptWriter(
        drive_id="activity / drive",
        folder_item_id="activity / folder",
        token_provider=lambda: "access-secret",
        _opener=opener,
    )

    artifact = writer.write_immutable_json(
        owner_user_id="usr_123", action_id="act / 1", content=content, content_hash=content_hash
    )
    readback = writer.read_json(
        drive_id=artifact.drive_id, item_id=artifact.item_id, if_match=artifact.etag
    )

    upload = opener.calls[0][0]
    assert upload.full_url == (
        "https://graph.microsoft.com/v1.0/drives/activity%20%2F%20drive/"
        "items/activity%20%2F%20folder:/act%20%2F%201.json:/content"
    )
    assert upload.get_method() == "PUT"
    assert upload.data == content
    assert upload.get_header("If-none-match") == "*"
    assert upload.get_header("If-match") is None
    get = opener.calls[1][0]
    assert get.full_url == (
        "https://graph.microsoft.com/v1.0/drives/activity%20%2F%20drive/"
        "items/receipt%20%2F%201/content"
    )
    assert get.get_method() == "GET"
    assert get.get_header("If-match") == '"receipt-etag"'
    assert readback.content == content
    assert readback.item_id == "receipt / 1"
    assert readback.redirected is False


def test_receipt_upload_rejects_returned_filename_identity_mismatch():
    content = b"{}"
    uploaded = {
        "id": "receipt-1",
        "eTag": '"receipt-etag"',
        "name": "different-action.json",
        "parentReference": {"driveId": "activity-drive", "id": "activity-folder"},
    }
    writer = MicrosoftGraphSynapseActivityReceiptWriter(
        drive_id="activity-drive",
        folder_item_id="activity-folder",
        token_provider=lambda: "access-secret",
        _opener=FakeOpener([FakeResponse(json.dumps(uploaded).encode(), status=201)]),
    )

    with pytest.raises(GraphAdapterError, match="identity mismatch"):
        writer.write_immutable_json(
            owner_user_id="usr_123",
            action_id="action-1",
            content=content,
            content_hash=hashlib.sha256(content).hexdigest(),
        )


def test_redirect_oversize_and_provider_errors_are_redacted(caplog):
    redirected = FakeResponse(
        json.dumps(item_payload()).encode(), url="https://evil.example/access-secret"
    )
    graph, _ = graph_with_responses(redirected)
    with pytest.raises(GraphAdapterError, match="request failed") as redirect_error:
        graph.get_item(drive_id="drive-1", item_id="item-1", if_match='"etag"')

    oversized = FakeResponse(b"x" * 17)
    graph = MicrosoftGraphActionTransport(
        token_provider=lambda: "access-secret",
        permissions_verifier=lambda _drive_id, _item_id: True,
        max_response_bytes=16,
        _opener=FakeOpener([oversized]),
    )
    with pytest.raises(GraphAdapterError, match="too large"):
        graph.get_item(drive_id="drive-1", item_id="item-1", if_match='"etag"')

    provider_error = HTTPError(
        "https://graph.microsoft.com/?token=access-secret",
        500,
        "body-secret",
        hdrs=None,
        fp=None,
    )
    graph, _ = graph_with_responses()
    graph._http._opener = FakeOpener(error=provider_error)
    with pytest.raises(GraphAdapterError, match="request failed") as http_error:
        graph.get_item(drive_id="drive-1", item_id="item-1", if_match='"etag"')

    rendered = str(redirect_error.value) + str(http_error.value) + caplog.text
    assert "access-secret" not in rendered
    assert "body-secret" not in rendered
    assert http_error.value.__cause__ is None


def test_conflicts_are_specific_redacted_failures():
    from synapse.onedrive_executor import GraphConflictError

    conflict = HTTPError(
        "https://graph.microsoft.com/?token=access-secret",
        412,
        "receipt body-secret",
        hdrs=None,
        fp=None,
    )
    graph, _ = graph_with_responses()
    graph._http._opener = FakeOpener(error=conflict)

    with pytest.raises(GraphConflictError, match="conflict") as caught:
        graph.rename_item(
            drive_id="drive-1", item_id="item-1", name="new.txt", if_match='"etag"'
        )

    assert "access-secret" not in str(caught.value)
    assert "body-secret" not in str(caught.value)
    assert caught.value.__cause__ is None


@pytest.mark.parametrize("timeout", [0, -1, 31, True])
def test_adapters_enforce_bounded_timeout(timeout):
    with pytest.raises(ValueError, match="timeout"):
        MicrosoftGraphActionTransport(
            token_provider=lambda: "token",
            permissions_verifier=lambda _drive_id, _item_id: True,
            timeout_seconds=timeout,
        )
