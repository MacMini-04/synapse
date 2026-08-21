from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from synapse.catalog.microsoft_graph import (
    GraphPayloadError,
    GraphSecurityError,
    MicrosoftGraphSource,
)


class FakeTransport:
    def __init__(self, responses: Mapping[str, Any]) -> None:
        self.responses = dict(responses)
        self.requests: list[str] = []
        self.request_headers: list[Mapping[str, str] | None] = []

    def get_json(
        self, url: str, *, headers: Mapping[str, str] | None = None
    ) -> Any:
        self.requests.append(url)
        self.request_headers.append(headers)
        return self.responses[url]


def test_drive_items_map_to_stable_source_items_and_paginate():
    first_url = "https://graph.microsoft.com/v1.0/me/drive/root/delta"
    next_url = "https://graph.microsoft.com/v1.0/me/drive/root/delta?$skiptoken=next"
    delta_url = "https://graph.microsoft.com/v1.0/me/drive/root/delta?$deltatoken=done"
    transport = FakeTransport(
        {
            first_url: {
                "value": [
                    {
                        "id": "item-immutable-1",
                        "name": "Board.pdf",
                        "size": 42,
                        "eTag": '"etag-1"',
                        "webUrl": "https://onedrive.live.com/?id=item-immutable-1",
                        "createdDateTime": "2026-08-20T10:00:00Z",
                        "lastModifiedDateTime": "2026-08-21T12:34:56.1234567Z",
                        "file": {"mimeType": "application/pdf"},
                        "parentReference": {"driveId": "drive-immutable-1"},
                    }
                ],
                "@odata.nextLink": next_url,
            },
            next_url: {
                "value": [
                    {
                        "id": "item-immutable-2",
                        "name": "Notes.txt",
                        "size": 7,
                        "eTag": '"etag-2"',
                        "webUrl": "https://onedrive.live.com/?id=item-immutable-2",
                        "createdDateTime": "2026-08-21T13:00:00Z",
                        "lastModifiedDateTime": "2026-08-21T13:01:00Z",
                        "file": {"mimeType": "text/plain"},
                        "parentReference": {"driveId": "drive-immutable-1"},
                    }
                ],
                "@odata.deltaLink": delta_url,
            },
        }
    )
    source = MicrosoftGraphSource(transport)

    first = source.drive_items()
    second = source.drive_items(first.cursor)

    item = first.items[0]
    assert item.source_system == "microsoft-onedrive"
    assert item.source_key == "drive/drive-immutable-1/item/item-immutable-1"
    assert item.source_uri == "https://onedrive.live.com/?id=item-immutable-1"
    assert item.original_name == "Board.pdf"
    assert item.size_bytes == 42
    assert item.mime_type == "application/pdf"
    assert item.modified_ns == 1_787_315_696_123_456_700
    assert item.metadata == {
        "item_id": "item-immutable-1",
        "drive_id": "drive-immutable-1",
        "etag": '"etag-1"',
        "web_link": "https://onedrive.live.com/?id=item-immutable-1",
        "created_at": "2026-08-20T10:00:00Z",
        "modified_at": "2026-08-21T12:34:56.1234567Z",
    }
    assert first.cursor == next_url
    assert first.delta_link is None
    assert second.cursor == delta_url
    assert second.delta_link == delta_url
    assert [item.source_key for item in second.items] == [
        "drive/drive-immutable-1/item/item-immutable-2"
    ]
    assert transport.requests == [first_url, next_url]


def test_outlook_messages_preserve_provenance_and_delta_cursor():
    url = "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta"
    delta_url = f"{url}?$deltatoken=mail-done"
    transport = FakeTransport(
        {
            url: {
                "value": [
                    {
                        "id": "message-immutable-1",
                        "subject": "Quarterly results",
                        "size": 4096,
                        "changeKey": "change-key-7",
                        "webLink": "https://outlook.live.com/mail/0/id/message-immutable-1",
                        "createdDateTime": "2026-08-20T08:00:00Z",
                        "lastModifiedDateTime": "2026-08-21T09:00:00Z",
                        "sentDateTime": "2026-08-20T08:01:00Z",
                        "receivedDateTime": "2026-08-20T08:02:00Z",
                    }
                ],
                "@odata.deltaLink": delta_url,
            }
        }
    )

    page = MicrosoftGraphSource(transport).messages()

    item = page.items[0]
    assert item.source_system == "microsoft-outlook"
    assert item.source_key == "message/message-immutable-1"
    assert item.source_uri == "https://outlook.live.com/mail/0/id/message-immutable-1"
    assert item.original_name == "Quarterly results.eml"
    assert item.size_bytes == 4096
    assert item.mime_type == "message/rfc822"
    assert item.metadata == {
        "message_id": "message-immutable-1",
        "change_key": "change-key-7",
        "web_link": "https://outlook.live.com/mail/0/id/message-immutable-1",
        "created_at": "2026-08-20T08:00:00Z",
        "modified_at": "2026-08-21T09:00:00Z",
        "sent_at": "2026-08-20T08:01:00Z",
        "received_at": "2026-08-20T08:02:00Z",
    }
    assert page.cursor == delta_url
    assert page.delta_link == delta_url
    assert transport.request_headers == [{"Prefer": 'IdType="ImmutableId"'}]


def test_drive_delta_emits_tombstone_keys_and_skips_folders_without_aborting_page():
    url = "https://graph.microsoft.com/v1.0/me/drive/root/delta"
    transport = FakeTransport(
        {
            url: {
                "value": [
                    {
                        "id": "deleted-item",
                        "deleted": {"state": "deleted"},
                        "parentReference": {"driveId": "drive-1"},
                    },
                    {"id": "folder-1", "name": "Folder", "folder": {"childCount": 2}},
                    {
                        "id": "file-1",
                        "name": "kept.txt",
                        "size": 3,
                        "eTag": '"etag"',
                        "webUrl": "https://onedrive.live.com/file-1",
                        "createdDateTime": "2026-08-20T10:00:00Z",
                        "lastModifiedDateTime": "2026-08-21T10:00:00Z",
                        "file": {"mimeType": "text/plain"},
                        "parentReference": {"driveId": "drive-1"},
                    },
                ]
            }
        }
    )

    page = MicrosoftGraphSource(transport).drive_items()

    assert [item.source_key for item in page.items] == ["drive/drive-1/item/file-1"]
    assert page.deleted_source_keys == ("drive/drive-1/item/deleted-item",)


def test_message_delta_emits_tombstone_keys_without_requiring_live_fields():
    url = "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta"
    transport = FakeTransport(
        {url: {"value": [{"id": "deleted-message", "@removed": {"reason": "deleted"}}]}}
    )

    page = MicrosoftGraphSource(transport).messages()

    assert page.items == ()
    assert page.deleted_source_keys == ("message/deleted-message",)


def test_outlook_attachments_preserve_parent_and_attachment_identity():
    url = "https://graph.microsoft.com/v1.0/me/messages/message-immutable-1/attachments"
    transport = FakeTransport(
        {
            url: {
                "value": [
                    {
                        "id": "attachment-immutable-9",
                        "name": "report.csv",
                        "size": 128,
                        "contentType": "text/csv",
                        "lastModifiedDateTime": "2026-08-21T09:03:00Z",
                        "isInline": False,
                    }
                ]
            }
        }
    )

    page = MicrosoftGraphSource(transport).attachments("message-immutable-1")

    item = page.items[0]
    assert item.source_system == "microsoft-outlook-attachment"
    assert item.source_key == (
        "message/message-immutable-1/attachment/attachment-immutable-9"
    )
    assert item.source_uri == url + "/attachment-immutable-9"
    assert item.original_name == "report.csv"
    assert item.size_bytes == 128
    assert item.mime_type == "text/csv"
    assert item.metadata == {
        "message_id": "message-immutable-1",
        "attachment_id": "attachment-immutable-9",
        "modified_at": "2026-08-21T09:03:00Z",
        "is_inline": False,
    }
    assert transport.request_headers == [{"Prefer": 'IdType="ImmutableId"'}]


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        {"value": "not-a-list"},
        {"value": ["not-an-object"]},
        {"value": [{"id": "missing-required-fields"}]},
        {"value": [], "@odata.nextLink": 42},
        {"value": [], "@odata.deltaLink": {}},
    ],
)
def test_malformed_graph_payloads_are_rejected(payload):
    url = "https://graph.microsoft.com/v1.0/me/drive/root/delta"
    source = MicrosoftGraphSource(FakeTransport({url: payload}))

    with pytest.raises(GraphPayloadError):
        source.drive_items()


@pytest.mark.parametrize(
    "hostile_cursor",
    [
        "https://evil.example/v1.0/me/drive/root/delta?$skiptoken=x",
        "https://graph.microsoft.com.evil.example/v1.0/me/drive/root/delta",
        "http://graph.microsoft.com/v1.0/me/drive/root/delta",
        "https://graph.microsoft.com@evil.example/v1.0/me/drive/root/delta",
        "https://graph.microsoft.com:bad/v1.0/me/drive/root/delta",
    ],
)
def test_hostile_next_links_are_rejected_before_following(hostile_cursor):
    url = "https://graph.microsoft.com/v1.0/me/drive/root/delta"
    transport = FakeTransport({url: {"value": [], "@odata.nextLink": hostile_cursor}})

    with pytest.raises(GraphSecurityError):
        MicrosoftGraphSource(transport).drive_items()

    assert transport.requests == [url]


def test_external_cursors_are_rejected_before_transport_use():
    transport = FakeTransport({})

    with pytest.raises(GraphSecurityError):
        MicrosoftGraphSource(transport).messages("https://evil.example/stolen-token")

    assert transport.requests == []


@pytest.mark.parametrize(
    ("operation", "cursor"),
    [
        (
            lambda source, cursor: source.drive_items(cursor),
            "https://graph.microsoft.com/v1.0/users?$skiptoken=stolen",
        ),
        (
            lambda source, cursor: source.drive_items(cursor),
            "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$skiptoken=x",
        ),
        (
            lambda source, cursor: source.messages(cursor, folder="inbox"),
            "https://graph.microsoft.com/v1.0/me/mailFolders/archive/messages/delta?$skiptoken=x",
        ),
        (
            lambda source, cursor: source.attachments("message-one", cursor),
            "https://graph.microsoft.com/v1.0/me/messages/message-two/attachments?$skiptoken=x",
        ),
    ],
)
def test_cursors_are_bound_to_the_exact_graph_resource(operation, cursor):
    transport = FakeTransport({})

    with pytest.raises(GraphSecurityError, match="resource path"):
        operation(MicrosoftGraphSource(transport), cursor)

    assert transport.requests == []


def test_adapter_contract_exposes_no_write_methods():
    public_methods = {
        name
        for name in dir(MicrosoftGraphSource)
        if not name.startswith("_") and callable(getattr(MicrosoftGraphSource, name))
    }

    assert public_methods == {"attachments", "drive_items", "messages"}
