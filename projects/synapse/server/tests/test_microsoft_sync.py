from __future__ import annotations

from dataclasses import replace

import pytest

from synapse.a2a_knowledge_agent import AuthenticatedUserContext
from synapse.catalog import SourceItem
from synapse.catalog.microsoft_graph import SourcePage
from synapse.microsoft_sync import (
    CursorCheckpoint,
    InMemoryCursorVault,
    MicrosoftStreamKey,
    MicrosoftSyncService,
    SyncLimits,
)


class FakeSource:
    def __init__(self, drive_pages=(), message_pages=None, attachment_pages=None):
        self.drive_pages = list(drive_pages)
        self.message_pages = dict(message_pages or {})
        self.attachment_pages = dict(attachment_pages or {})
        self.drive_cursors: list[str | None] = []
        self.message_calls: list[tuple[str, str | None]] = []
        self.attachment_calls: list[tuple[str, str | None]] = []

    def drive_items(self, cursor: str | None = None) -> SourcePage:
        self.drive_cursors.append(cursor)
        return self.drive_pages.pop(0)

    def messages(self, cursor: str | None = None, *, folder: str = "inbox") -> SourcePage:
        self.message_calls.append((folder, cursor))
        return self.message_pages[(folder, cursor)]

    def attachments(self, message_id: str, cursor: str | None = None) -> SourcePage:
        self.attachment_calls.append((message_id, cursor))
        return self.attachment_pages[(message_id, cursor)]


def item(source_key: str, *, message_id: str | None = None) -> SourceItem:
    metadata = {"message_id": message_id} if message_id is not None else {}
    return SourceItem(
        source_system="microsoft-outlook" if message_id else "microsoft-onedrive",
        source_key=source_key,
        source_uri=f"https://example.invalid/{source_key}",
        original_name="item",
        size_bytes=1,
        modified_ns=1,
        metadata=metadata,
    )


def user(name: str = "alice") -> AuthenticatedUserContext:
    return AuthenticatedUserContext(f"usr_{name}", "microsoft")


def test_onedrive_initial_run_persists_delta_and_next_run_resumes_from_it():
    next_url = "https://graph.microsoft.com/v1.0/me/drive/root/delta?$skiptoken=2"
    delta_url = "https://graph.microsoft.com/v1.0/me/drive/root/delta?$deltatoken=done"
    source = FakeSource(
        drive_pages=[
            SourcePage((item("drive/d/item/1"),), next_url, None),
            SourcePage((item("drive/d/item/2"),), delta_url, delta_url),
            SourcePage((), delta_url, delta_url),
        ]
    )
    vault = InMemoryCursorVault()
    handled: list[str] = []
    service = MicrosoftSyncService(
        source_for_user=lambda authenticated_user: source,
        cursor_vault=vault,
        handle_item=lambda authenticated_user, stream, source_item: handled.append(
            source_item.source_key
        ),
        handle_deleted=lambda authenticated_user, stream, source_key: None,
    )

    first = service.sync_onedrive(user())
    second = service.sync_onedrive(user())

    assert source.drive_cursors == [None, next_url, delta_url]
    assert handled == ["drive/d/item/1", "drive/d/item/2"]
    assert first.completed is True
    assert first.pages_processed == 2
    assert first.items_processed == 2
    assert first.errors == ()
    assert second.completed is True
    assert second.pages_processed == 1
    assert "cursor" not in first.to_dict()
    assert delta_url not in repr(first)
    checkpoint = vault.load(user(), MicrosoftStreamKey.onedrive())
    assert checkpoint is not None
    assert checkpoint.cursor == delta_url


def test_outlook_delta_resume_is_bound_to_folder_and_processes_tombstones():
    next_url = "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$skiptoken=2"
    delta_url = "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$deltatoken=done"
    message = item("message/1", message_id="1")
    source = FakeSource(
        message_pages={
            ("inbox", None): SourcePage((message,), next_url, None),
            ("inbox", next_url): SourcePage((), delta_url, delta_url, ("message/deleted",)),
            ("inbox", delta_url): SourcePage((), delta_url, delta_url),
        }
    )
    vault = InMemoryCursorVault()
    handled: list[str] = []
    deleted: list[str] = []
    service = MicrosoftSyncService(
        source_for_user=lambda authenticated_user: source,
        cursor_vault=vault,
        handle_item=lambda authenticated_user, stream, source_item: handled.append(
            source_item.source_key
        ),
        handle_deleted=lambda authenticated_user, stream, source_key: deleted.append(source_key),
    )

    first = service.sync_outlook(user(), folder="inbox")
    second = service.sync_outlook(user(), folder="inbox")

    assert source.message_calls == [
        ("inbox", None),
        ("inbox", next_url),
        ("inbox", delta_url),
    ]
    assert handled == ["message/1"]
    assert deleted == ["message/deleted"]
    assert first.deletions_processed == 1
    assert second.completed is True


def test_page_handler_failure_does_not_advance_and_resume_replays_failed_page():
    page_two = "https://graph.microsoft.com/v1.0/me/drive/root/delta?$skiptoken=2"
    final = "https://graph.microsoft.com/v1.0/me/drive/root/delta?$deltatoken=done"
    failed_page = SourcePage(
        (item("drive/d/item/2"), item("drive/d/item/3")), final, final
    )
    source = FakeSource(
        drive_pages=[
            SourcePage((item("drive/d/item/1"),), page_two, None),
            failed_page,
            failed_page,
        ]
    )
    vault = InMemoryCursorVault()
    calls: list[str] = []
    fail_once = True

    def handle_item(authenticated_user, stream, source_item):
        nonlocal fail_once
        calls.append(source_item.source_key)
        if source_item.source_key.endswith("/3") and fail_once:
            fail_once = False
            raise RuntimeError(final)

    service = MicrosoftSyncService(
        source_for_user=lambda authenticated_user: source,
        cursor_vault=vault,
        handle_item=handle_item,
        handle_deleted=lambda authenticated_user, stream, source_key: None,
    )

    failed = service.sync_onedrive(user())
    checkpoint_after_failure = vault.load(user(), MicrosoftStreamKey.onedrive())
    resumed = service.sync_onedrive(user())

    assert checkpoint_after_failure is not None
    assert checkpoint_after_failure.cursor == page_two
    assert source.drive_cursors == [None, page_two, page_two]
    assert calls == [
        "drive/d/item/1",
        "drive/d/item/2",
        "drive/d/item/3",
        "drive/d/item/2",
        "drive/d/item/3",
    ]
    assert failed.completed is False
    assert failed.errors == ("handler_failed:RuntimeError",)
    assert final not in repr(failed)
    assert resumed.completed is True


def test_delete_handler_failure_never_advances_failed_page():
    prior = "https://graph.microsoft.com/v1.0/me/drive/root/delta?$skiptoken=prior"
    final = "https://graph.microsoft.com/v1.0/me/drive/root/delta?$deltatoken=final"
    vault = InMemoryCursorVault()
    vault.save(CursorCheckpoint(user().user_id, "microsoft", MicrosoftStreamKey.onedrive(), prior))
    source = FakeSource(drive_pages=[SourcePage((), final, final, ("drive/d/item/deleted",))])

    def fail_delete(authenticated_user, stream, source_key):
        raise LookupError(final)

    result = MicrosoftSyncService(
        source_for_user=lambda authenticated_user: source,
        cursor_vault=vault,
        handle_item=lambda authenticated_user, stream, source_item: None,
        handle_deleted=fail_delete,
    ).sync_onedrive(user())

    assert result.errors == ("handler_failed:LookupError",)
    assert vault.load(user(), MicrosoftStreamKey.onedrive()).cursor == prior
    assert final not in repr(result)


def test_attachment_metadata_enumeration_obeys_page_and_message_bounds():
    message = item("message/m1", message_id="m1")
    done = "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$deltatoken=done"
    attachment_next = "https://graph.microsoft.com/v1.0/me/messages/m1/attachments?$skiptoken=2"
    attachments = tuple(
        replace(
            item(f"message/m1/attachment/{number}"),
            source_system="microsoft-outlook-attachment",
        )
        for number in range(1, 5)
    )
    source = FakeSource(
        message_pages={
            ("inbox", None): SourcePage((message,), done, done),
        },
        attachment_pages={
            ("m1", None): SourcePage(attachments[:3], attachment_next, None),
            ("m1", attachment_next): SourcePage(attachments[3:], None, None),
        },
    )
    handled: list[str] = []
    result = MicrosoftSyncService(
        source_for_user=lambda authenticated_user: source,
        cursor_vault=InMemoryCursorVault(),
        handle_item=lambda authenticated_user, stream, source_item: handled.append(
            source_item.source_key
        ),
        handle_deleted=lambda authenticated_user, stream, source_key: None,
        limits=SyncLimits(
            max_attachment_pages_per_message=2,
            max_attachments_per_message=3,
            max_attachments_per_page=2,
        ),
    ).sync_outlook(user(), include_attachments=True)

    assert handled == [
        "message/m1",
        "message/m1/attachment/1",
        "message/m1/attachment/2",
        "message/m1/attachment/4",
    ]
    assert source.attachment_calls == [("m1", None), ("m1", attachment_next)]
    assert result.attachments_processed == 3
    assert result.attachments_truncated == 1
    assert result.completed is True


def test_attachment_message_limit_stops_without_fetching_another_page():
    message = item("message/m1", message_id="m1")
    done = "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$deltatoken=done"
    attachment_next = "https://graph.microsoft.com/v1.0/me/messages/m1/attachments?$skiptoken=2"
    source = FakeSource(
        message_pages={("inbox", None): SourcePage((message,), done, done)},
        attachment_pages={
            ("m1", None): SourcePage(
                (item("attachment/1"), item("attachment/2")), attachment_next, None
            )
        },
    )
    result = MicrosoftSyncService(
        source_for_user=lambda authenticated_user: source,
        cursor_vault=InMemoryCursorVault(),
        handle_item=lambda authenticated_user, stream, source_item: None,
        handle_deleted=lambda authenticated_user, stream, source_key: None,
        limits=SyncLimits(max_attachments_per_message=1, max_attachments_per_page=1),
    ).sync_outlook(user(), include_attachments=True)

    assert source.attachment_calls == [("m1", None)]
    assert result.attachments_processed == 1
    assert result.attachments_truncated >= 1


def test_cursor_vault_isolates_users_and_folders():
    vault = InMemoryCursorVault()
    alice = user("alice")
    bob = user("bob")
    inbox = MicrosoftStreamKey.outlook("inbox")
    archive = MicrosoftStreamKey.outlook("archive")
    alice_inbox = "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$deltatoken=alice"
    alice_archive = "https://graph.microsoft.com/v1.0/me/mailFolders/archive/messages/delta?$deltatoken=alice"
    bob_inbox = "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$deltatoken=bob"
    vault.save(CursorCheckpoint(alice.user_id, alice.provider, inbox, alice_inbox))
    vault.save(CursorCheckpoint(alice.user_id, alice.provider, archive, alice_archive))
    vault.save(CursorCheckpoint(bob.user_id, bob.provider, inbox, bob_inbox))

    assert vault.load(alice, inbox).cursor == alice_inbox
    assert vault.load(alice, archive).cursor == alice_archive
    assert vault.load(bob, inbox).cursor == bob_inbox
    assert alice_inbox not in repr(vault.load(alice, inbox))


def test_service_rejects_cross_bound_checkpoint_before_source_use():
    class CrossBoundVault:
        def load(self, authenticated_user, stream):
            return CursorCheckpoint("usr_bob", "microsoft", stream, "secret-cursor")

        def save(self, checkpoint):
            raise AssertionError("must not save")

    source_requested = False

    def source_for_user(authenticated_user):
        nonlocal source_requested
        source_requested = True
        return FakeSource()

    service = MicrosoftSyncService(
        source_for_user=source_for_user,
        cursor_vault=CrossBoundVault(),
        handle_item=lambda authenticated_user, stream, source_item: None,
        handle_deleted=lambda authenticated_user, stream, source_key: None,
    )

    with pytest.raises(ValueError, match="different user or stream"):
        service.sync_onedrive(user())

    assert source_requested is False


@pytest.mark.parametrize("folder", ["../inbox", "a/b", "https://evil.example", " inbox", "x?y"])
def test_outlook_rejects_path_and_url_folder_overrides(folder):
    service = MicrosoftSyncService(
        source_for_user=lambda authenticated_user: FakeSource(),
        cursor_vault=InMemoryCursorVault(),
        handle_item=lambda authenticated_user, stream, source_item: None,
        handle_deleted=lambda authenticated_user, stream, source_key: None,
    )

    with pytest.raises(ValueError, match="opaque Microsoft folder ID"):
        service.sync_outlook(user(), folder=folder)


def test_service_rejects_user_provider_and_cursor_override():
    service = MicrosoftSyncService(
        source_for_user=lambda authenticated_user: FakeSource(),
        cursor_vault=InMemoryCursorVault(),
        handle_item=lambda authenticated_user, stream, source_item: None,
        handle_deleted=lambda authenticated_user, stream, source_key: None,
    )

    with pytest.raises(ValueError, match="Microsoft user"):
        service.sync_onedrive(AuthenticatedUserContext("usr_alice", "google"))
    with pytest.raises(TypeError):
        service.sync_onedrive(user(), cursor="https://graph.microsoft.com/stolen")


def test_repeated_page_cursor_stops_before_reprocessing_or_advancing():
    repeated = "https://graph.microsoft.com/v1.0/me/drive/root/delta?$skiptoken=same"
    source = FakeSource(
        drive_pages=[
            SourcePage((item("drive/d/item/1"),), repeated, None),
            SourcePage((item("drive/d/item/2"),), repeated, None),
        ]
    )
    vault = InMemoryCursorVault()
    handled: list[str] = []
    result = MicrosoftSyncService(
        source_for_user=lambda authenticated_user: source,
        cursor_vault=vault,
        handle_item=lambda authenticated_user, stream, source_item: handled.append(
            source_item.source_key
        ),
        handle_deleted=lambda authenticated_user, stream, source_key: None,
    ).sync_onedrive(user())

    assert handled == ["drive/d/item/1"]
    assert result.errors == ("cursor_loop",)
    assert result.pages_processed == 1
    assert vault.load(user(), MicrosoftStreamKey.onedrive()).cursor == repeated


def test_item_limit_does_not_process_or_checkpoint_partial_page():
    final = "https://graph.microsoft.com/v1.0/me/drive/root/delta?$deltatoken=final"
    source = FakeSource(
        drive_pages=[SourcePage((item("one"), item("two")), final, final)]
    )
    vault = InMemoryCursorVault()
    handled: list[str] = []
    result = MicrosoftSyncService(
        source_for_user=lambda authenticated_user: source,
        cursor_vault=vault,
        handle_item=lambda authenticated_user, stream, source_item: handled.append(
            source_item.source_key
        ),
        handle_deleted=lambda authenticated_user, stream, source_key: None,
        limits=SyncLimits(max_items=1),
    ).sync_onedrive(user())

    assert handled == []
    assert result.errors == ("item_limit",)
    assert vault.load(user(), MicrosoftStreamKey.onedrive()) is None


def test_checkpoint_save_failure_returns_redacted_error_summary():
    final = "https://graph.microsoft.com/v1.0/me/drive/root/delta?$deltatoken=secret"

    class FailingVault:
        def load(self, authenticated_user, stream):
            return None

        def save(self, checkpoint):
            raise OSError(checkpoint.cursor)

    result = MicrosoftSyncService(
        source_for_user=lambda authenticated_user: FakeSource(
            drive_pages=[SourcePage((item("one"),), final, final)]
        ),
        cursor_vault=FailingVault(),
        handle_item=lambda authenticated_user, stream, source_item: None,
        handle_deleted=lambda authenticated_user, stream, source_key: None,
    ).sync_onedrive(user())

    assert result.completed is False
    assert result.errors == ("checkpoint_failed:OSError",)
    assert final not in repr(result)


def test_attachment_cursor_loop_is_detected_before_reprocessing_page():
    message = item("message/m1", message_id="m1")
    final = "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$deltatoken=done"
    repeated = "https://graph.microsoft.com/v1.0/me/messages/m1/attachments?$skiptoken=same"
    attachment = replace(item("attachment/1"), source_system="microsoft-outlook-attachment")
    source = FakeSource(
        message_pages={("inbox", None): SourcePage((message,), final, final)},
        attachment_pages={
            ("m1", None): SourcePage((attachment,), repeated, None),
            ("m1", repeated): SourcePage((attachment,), repeated, None),
        },
    )
    vault = InMemoryCursorVault()
    handled: list[str] = []

    result = MicrosoftSyncService(
        source_for_user=lambda authenticated_user: source,
        cursor_vault=vault,
        handle_item=lambda authenticated_user, stream, source_item: handled.append(
            source_item.source_key
        ),
        handle_deleted=lambda authenticated_user, stream, source_key: None,
    ).sync_outlook(user(), include_attachments=True)

    assert handled == ["message/m1", "attachment/1"]
    assert result.errors == ("handler_failed:RuntimeError",)
    assert vault.load(user(), MicrosoftStreamKey.outlook("inbox")) is None


@pytest.mark.parametrize(
    ("provider", "source", "folder"),
    [
        ("google", "onedrive", "root"),
        ("microsoft", "onedrive", "not-root"),
        ("microsoft", "outlook", "a/b"),
    ],
)
def test_stream_keys_reject_provider_source_and_path_overrides(provider, source, folder):
    with pytest.raises(ValueError):
        MicrosoftStreamKey(provider, source, folder)


@pytest.mark.parametrize(
    ("stream", "cursor"),
    [
        (MicrosoftStreamKey.onedrive(), "https://evil.example/v1.0/me/drive/root/delta"),
        (
            MicrosoftStreamKey.outlook("inbox"),
            "https://graph.microsoft.com/v1.0/me/drive/root/delta?$deltatoken=x",
        ),
        (
            MicrosoftStreamKey.outlook("inbox"),
            "https://graph.microsoft.com/v1.0/me/mailFolders/archive/messages/delta?$deltatoken=x",
        ),
    ],
)
def test_vault_rejects_cursor_url_cross_binding(stream, cursor):
    with pytest.raises(ValueError, match="cursor"):
        InMemoryCursorVault().save(CursorCheckpoint(user().user_id, "microsoft", stream, cursor))
