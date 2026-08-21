"""Per-user orchestration for incremental Microsoft Graph source synchronization."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

from synapse.a2a_knowledge_agent import AuthenticatedUserContext
from synapse.catalog import SourceItem
from synapse.catalog.microsoft_graph import SourcePage


@dataclass(frozen=True, slots=True)
class MicrosoftStreamKey:
    """A fixed Microsoft source stream, independent of its authenticated owner."""

    provider: str
    source: str
    folder: str

    def __post_init__(self) -> None:
        if self.provider != "microsoft":
            raise ValueError("Microsoft stream provider is fixed")
        if self.source == "onedrive":
            if self.folder != "root":
                raise ValueError("OneDrive stream folder is fixed to root")
        elif self.source == "outlook":
            _require_folder(self.folder)
        else:
            raise ValueError("unsupported Microsoft stream source")

    @classmethod
    def onedrive(cls) -> MicrosoftStreamKey:
        return cls("microsoft", "onedrive", "root")

    @classmethod
    def outlook(cls, folder: str) -> MicrosoftStreamKey:
        return cls("microsoft", "outlook", _require_folder(folder))

    @property
    def public_id(self) -> str:
        return f"{self.provider}:{self.source}:{self.folder}"


@dataclass(frozen=True, slots=True, repr=False)
class CursorCheckpoint:
    """Secret cursor value together with the binding needed to validate its use."""

    user_id: str
    provider: str
    stream: MicrosoftStreamKey
    cursor: str

    def __repr__(self) -> str:
        return (
            "CursorCheckpoint(user_id="
            f"{self.user_id!r}, provider={self.provider!r}, stream={self.stream!r}, cursor=<redacted>)"
        )


class CursorVault(Protocol):
    """Secret storage contract; cursor URLs must not be copied into normal metadata."""

    def load(
        self, user: AuthenticatedUserContext, stream: MicrosoftStreamKey
    ) -> CursorCheckpoint | None: ...

    def save(self, checkpoint: CursorCheckpoint) -> None: ...


class MicrosoftSource(Protocol):
    def drive_items(self, cursor: str | None = None) -> SourcePage: ...

    def messages(self, cursor: str | None = None, *, folder: str = "inbox") -> SourcePage: ...

    def attachments(self, message_id: str, cursor: str | None = None) -> SourcePage: ...


ItemHandler = Callable[[AuthenticatedUserContext, MicrosoftStreamKey, SourceItem], None]
DeletionHandler = Callable[[AuthenticatedUserContext, MicrosoftStreamKey, str], None]


@dataclass(frozen=True, slots=True)
class SyncLimits:
    max_pages: int = 100
    max_items: int = 10_000
    max_attachment_pages_per_message: int = 10
    max_attachments_per_message: int = 100
    max_attachments_per_page: int = 100

    def __post_init__(self) -> None:
        for name in (
            "max_pages",
            "max_items",
            "max_attachment_pages_per_message",
            "max_attachments_per_message",
            "max_attachments_per_page",
        ):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(f"{name} must be a positive integer")


@dataclass(frozen=True, slots=True)
class SyncRunSummary:
    stream: str
    completed: bool
    pages_processed: int = 0
    items_processed: int = 0
    deletions_processed: int = 0
    attachments_processed: int = 0
    attachments_truncated: int = 0
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "stream": self.stream,
            "completed": self.completed,
            "pages_processed": self.pages_processed,
            "items_processed": self.items_processed,
            "deletions_processed": self.deletions_processed,
            "attachments_processed": self.attachments_processed,
            "attachments_truncated": self.attachments_truncated,
            "errors": list(self.errors),
        }


class InMemoryCursorVault:
    """Thread-safe reference vault useful for embedding and tests."""

    def __init__(self) -> None:
        self._checkpoints: dict[tuple[str, str, MicrosoftStreamKey], CursorCheckpoint] = {}
        self._lock = threading.RLock()

    def load(
        self, user: AuthenticatedUserContext, stream: MicrosoftStreamKey
    ) -> CursorCheckpoint | None:
        _require_user(user)
        with self._lock:
            return self._checkpoints.get((user.user_id, user.provider, stream))

    def save(self, checkpoint: CursorCheckpoint) -> None:
        if not isinstance(checkpoint, CursorCheckpoint):
            raise TypeError("checkpoint is required")
        _validate_checkpoint(checkpoint, checkpoint.user_id, checkpoint.provider, checkpoint.stream)
        with self._lock:
            self._checkpoints[(checkpoint.user_id, checkpoint.provider, checkpoint.stream)] = checkpoint


class MicrosoftSyncService:
    """Bounded page-at-a-time Microsoft sync with durable cursor checkpoints."""

    def __init__(
        self,
        *,
        source_for_user: Callable[[AuthenticatedUserContext], MicrosoftSource],
        cursor_vault: CursorVault,
        handle_item: ItemHandler,
        handle_deleted: DeletionHandler,
        limits: SyncLimits | None = None,
    ) -> None:
        self._source_for_user = source_for_user
        self._cursor_vault = cursor_vault
        self._handle_item = handle_item
        self._handle_deleted = handle_deleted
        self._limits = limits or SyncLimits()

    def sync_onedrive(self, user: AuthenticatedUserContext) -> SyncRunSummary:
        return self._sync(user, MicrosoftStreamKey.onedrive(), include_attachments=False)

    def sync_outlook(
        self,
        user: AuthenticatedUserContext,
        *,
        folder: str = "inbox",
        include_attachments: bool = False,
    ) -> SyncRunSummary:
        if not isinstance(include_attachments, bool):
            raise TypeError("include_attachments must be a boolean")
        return self._sync(
            user, MicrosoftStreamKey.outlook(folder), include_attachments=include_attachments
        )

    def _sync(
        self,
        user: AuthenticatedUserContext,
        stream: MicrosoftStreamKey,
        *,
        include_attachments: bool,
    ) -> SyncRunSummary:
        _require_user(user)
        checkpoint = self._cursor_vault.load(user, stream)
        cursor = None
        if checkpoint is not None:
            _validate_checkpoint(checkpoint, user.user_id, user.provider, stream)
            cursor = checkpoint.cursor
        source = self._source_for_user(user)
        pages = items = deletions = attachments = truncated = 0
        seen_cursors = {cursor} if cursor is not None else set()

        while pages < self._limits.max_pages:
            try:
                page = (
                    source.drive_items(cursor)
                    if stream.source == "onedrive"
                    else source.messages(cursor, folder=stream.folder)
                )
            except Exception as exc:  # noqa: BLE001 - external failures become safe summaries
                return _summary(
                    stream, False, pages, items, deletions, attachments, truncated, _error("fetch", exc)
                )

            next_cursor = page.delta_link or page.cursor
            if page.delta_link is None and next_cursor is not None and next_cursor in seen_cursors:
                return _summary(
                    stream,
                    False,
                    pages,
                    items,
                    deletions,
                    attachments,
                    truncated,
                    "cursor_loop",
                )
            page_work = len(page.items) + len(page.deleted_source_keys)
            if items + deletions + page_work > self._limits.max_items:
                return _summary(
                    stream,
                    False,
                    pages,
                    items,
                    deletions,
                    attachments,
                    truncated,
                    "item_limit",
                )
            page_items = page_deletions = page_attachments = page_truncated = 0
            try:
                for source_item in page.items:
                    self._handle_item(user, stream, source_item)
                    page_items += 1
                    if include_attachments:
                        processed, skipped = self._handle_attachments(
                            source, user, stream, source_item
                        )
                        page_attachments += processed
                        page_truncated += skipped
                for source_key in page.deleted_source_keys:
                    self._handle_deleted(user, stream, source_key)
                    page_deletions += 1
            except Exception as exc:  # noqa: BLE001 - external failures become safe summaries
                return _summary(
                    stream,
                    False,
                    pages,
                    items + page_items,
                    deletions + page_deletions,
                    attachments + page_attachments,
                    truncated + page_truncated,
                    _error("handler", exc),
                )

            if next_cursor is not None:
                try:
                    self._cursor_vault.save(
                        CursorCheckpoint(user.user_id, user.provider, stream, next_cursor)
                    )
                except Exception as exc:  # noqa: BLE001 - vault failures become safe summaries
                    return _summary(
                        stream,
                        False,
                        pages,
                        items + page_items,
                        deletions + page_deletions,
                        attachments + page_attachments,
                        truncated + page_truncated,
                        _error("checkpoint", exc),
                    )
            pages += 1
            items += page_items
            deletions += page_deletions
            attachments += page_attachments
            truncated += page_truncated
            if page.delta_link is not None or next_cursor is None:
                return _summary(
                    stream, True, pages, items, deletions, attachments, truncated
                )
            seen_cursors.add(next_cursor)
            cursor = next_cursor

        return _summary(
            stream, False, pages, items, deletions, attachments, truncated, "page_limit"
        )

    def _handle_attachments(
        self,
        source: MicrosoftSource,
        user: AuthenticatedUserContext,
        stream: MicrosoftStreamKey,
        message: SourceItem,
    ) -> tuple[int, int]:
        message_id = message.metadata.get("message_id")
        if not isinstance(message_id, str) or not message_id:
            raise ValueError("Outlook message is missing its opaque message ID")
        cursor: str | None = None
        processed = skipped = pages = 0
        seen: set[str] = set()
        while pages < self._limits.max_attachment_pages_per_message:
            page = source.attachments(message_id, cursor)
            next_cursor = page.delta_link or page.cursor
            if page.delta_link is None and next_cursor is not None and next_cursor in seen:
                raise RuntimeError("attachment cursor loop")
            remaining = self._limits.max_attachments_per_message - processed
            allowed = min(remaining, self._limits.max_attachments_per_page)
            selected = page.items[:allowed]
            for attachment in selected:
                self._handle_item(user, stream, attachment)
                processed += 1
            skipped += len(page.items) - len(selected)
            pages += 1
            if next_cursor is None or page.delta_link is not None:
                return processed, skipped
            if processed >= self._limits.max_attachments_per_message:
                skipped += 1
                return processed, skipped
            seen.add(next_cursor)
            cursor = next_cursor
        skipped += 1
        return processed, skipped


def _require_user(user: AuthenticatedUserContext) -> None:
    if not isinstance(user, AuthenticatedUserContext) or not user.user_id:
        raise TypeError("authenticated user context is required")
    if user.provider != "microsoft":
        raise ValueError("authenticated Microsoft user is required")


def _require_folder(folder: str) -> str:
    if (
        not isinstance(folder, str)
        or not folder
        or folder != folder.strip()
        or len(folder) > 256
        or folder in {".", ".."}
        or any(marker in folder for marker in ("/", "\\", "://", "?", "#"))
    ):
        raise ValueError("folder must be an opaque Microsoft folder ID")
    return folder


def _validate_checkpoint(
    checkpoint: CursorCheckpoint,
    user_id: str,
    provider: str,
    stream: MicrosoftStreamKey,
) -> None:
    if (
        checkpoint.user_id != user_id
        or checkpoint.provider != provider
        or checkpoint.stream != stream
    ):
        raise ValueError("cursor checkpoint is bound to a different user or stream")
    if not isinstance(checkpoint.cursor, str) or not checkpoint.cursor:
        raise ValueError("cursor checkpoint contains no cursor")
    parsed = urlsplit(checkpoint.cursor)
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("cursor checkpoint URL has an invalid port") from exc
    if (
        parsed.scheme != "https"
        or parsed.hostname != "graph.microsoft.com"
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
        or parsed.fragment
    ):
        raise ValueError("cursor checkpoint URL has an untrusted origin")
    expected_path = (
        "/v1.0/me/drive/root/delta"
        if stream.source == "onedrive"
        else f"/v1.0/me/mailFolders/{quote(stream.folder, safe='')}/messages/delta"
    )
    if parsed.path != expected_path:
        raise ValueError("cursor checkpoint URL is bound to a different stream")


def _error(stage: str, error: Exception) -> str:
    return f"{stage}_failed:{type(error).__name__}"


def _summary(
    stream: MicrosoftStreamKey,
    completed: bool,
    pages: int,
    items: int,
    deletions: int,
    attachments: int,
    truncated: int,
    error: str | None = None,
) -> SyncRunSummary:
    return SyncRunSummary(
        stream=stream.public_id,
        completed=completed,
        pages_processed=pages,
        items_processed=items,
        deletions_processed=deletions,
        attachments_processed=attachments,
        attachments_truncated=truncated,
        errors=(error,) if error else (),
    )


__all__ = [
    "CursorCheckpoint",
    "CursorVault",
    "InMemoryCursorVault",
    "MicrosoftStreamKey",
    "MicrosoftSyncService",
    "SyncLimits",
    "SyncRunSummary",
]
