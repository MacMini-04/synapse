"""Read-only Microsoft Graph adapters for catalog source discovery."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol
from urllib.parse import quote, urlparse

from synapse.catalog import SourceItem

_GRAPH_ORIGIN = "https://graph.microsoft.com"


class GraphPayloadError(ValueError):
    """Raised when Microsoft Graph returns an unusable response."""


class GraphSecurityError(ValueError):
    """Raised when a Graph cursor attempts to leave the trusted origin."""


class GraphTransport(Protocol):
    """Small read-only transport contract, intentionally limited to GET."""

    def get_json(
        self, url: str, *, headers: Mapping[str, str] | None = None
    ) -> Any: ...


@dataclass(frozen=True)
class SourcePage:
    items: tuple[SourceItem, ...]
    cursor: str | None
    delta_link: str | None
    deleted_source_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class _DeletedSource:
    source_key: str


def _trusted_graph_url(url: str, *, expected_path: str | None = None) -> str:
    parsed = urlparse(url)
    try:
        port = parsed.port
    except ValueError as exc:
        raise GraphSecurityError("Graph cursor contains an invalid port") from exc
    if parsed.scheme != "https" or parsed.hostname != "graph.microsoft.com":
        raise GraphSecurityError("Graph cursor must use https://graph.microsoft.com")
    if parsed.username is not None or parsed.password is not None or port not in (None, 443):
        raise GraphSecurityError("Graph cursor contains untrusted authority components")
    if expected_path is not None and parsed.path != expected_path:
        raise GraphSecurityError("Graph cursor does not match the requested resource path")
    return url


def _timestamp_ns(value: Any, field: str) -> int:
    if not isinstance(value, str):
        raise GraphPayloadError(f"{field} must be an ISO-8601 string")
    fraction_match = re.search(r"\.(\d+)(?=Z$|[+-]\d{2}:\d{2}$)", value)
    fraction = fraction_match.group(1) if fraction_match else ""
    if len(fraction) > 9:
        raise GraphPayloadError(f"{field} has more than nanosecond precision")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise GraphPayloadError(f"{field} must be a valid ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise GraphPayloadError(f"{field} must include a timezone")
    elapsed = parsed.replace(microsecond=0) - datetime(1970, 1, 1, tzinfo=UTC)
    whole_seconds = elapsed.days * 86_400 + elapsed.seconds
    fractional_ns = int(fraction.ljust(9, "0")) if fraction else 0
    return whole_seconds * 1_000_000_000 + fractional_ns


def _required(item: Mapping[str, Any], field: str, expected: type) -> Any:
    value = item.get(field)
    if not isinstance(value, expected) or (expected is str and not value):
        raise GraphPayloadError(f"item field {field!r} must be a non-empty {expected.__name__}")
    return value


class MicrosoftGraphSource:
    """Read-only OneDrive and Outlook source inventory over Microsoft Graph."""

    def __init__(self, transport: GraphTransport) -> None:
        self._transport = transport

    def _page(
        self,
        url: str,
        mapper: Any,
        *,
        expected_path: str,
        headers: Mapping[str, str] | None = None,
    ) -> SourcePage:
        payload = self._transport.get_json(
            _trusted_graph_url(url, expected_path=expected_path), headers=headers
        )
        if not isinstance(payload, Mapping) or not isinstance(payload.get("value"), list):
            raise GraphPayloadError("Graph page must be an object with a value array")
        mapped = tuple(mapper(item) for item in payload["value"])
        items = tuple(item for item in mapped if isinstance(item, SourceItem))
        deleted_source_keys = tuple(
            item.source_key for item in mapped if isinstance(item, _DeletedSource)
        )
        next_link = payload.get("@odata.nextLink")
        delta_link = payload.get("@odata.deltaLink")
        if next_link is not None and not isinstance(next_link, str):
            raise GraphPayloadError("@odata.nextLink must be a string")
        if delta_link is not None and not isinstance(delta_link, str):
            raise GraphPayloadError("@odata.deltaLink must be a string")
        if next_link is not None:
            _trusted_graph_url(next_link, expected_path=expected_path)
        if delta_link is not None:
            _trusted_graph_url(delta_link, expected_path=expected_path)
        return SourcePage(items, next_link or delta_link, delta_link, deleted_source_keys)

    def drive_items(self, cursor: str | None = None) -> SourcePage:
        path = "/v1.0/me/drive/root/delta"
        url = cursor or f"{_GRAPH_ORIGIN}{path}"
        return self._page(url, self._drive_item, expected_path=path)

    def messages(self, cursor: str | None = None, *, folder: str = "inbox") -> SourcePage:
        if cursor is None:
            encoded_folder = quote(folder, safe="")
            path = f"/v1.0/me/mailFolders/{encoded_folder}/messages/delta"
            url = f"{_GRAPH_ORIGIN}{path}"
        else:
            encoded_folder = quote(folder, safe="")
            path = f"/v1.0/me/mailFolders/{encoded_folder}/messages/delta"
            url = cursor
        return self._page(
            url,
            self._message,
            expected_path=path,
            headers={"Prefer": 'IdType="ImmutableId"'},
        )

    @staticmethod
    def _message(raw: Any) -> SourceItem | _DeletedSource:
        if not isinstance(raw, Mapping):
            raise GraphPayloadError("Graph message must be an object")
        message_id = _required(raw, "id", str)
        if isinstance(raw.get("@removed"), Mapping):
            return _DeletedSource(f"message/{message_id}")
        subject = raw.get("subject")
        if subject is not None and not isinstance(subject, str):
            raise GraphPayloadError("message subject must be a string or null")
        size = _required(raw, "size", int)
        change_key = _required(raw, "changeKey", str)
        web_link = _required(raw, "webLink", str)
        created = _required(raw, "createdDateTime", str)
        modified = _required(raw, "lastModifiedDateTime", str)
        sent = _required(raw, "sentDateTime", str)
        received = _required(raw, "receivedDateTime", str)
        return SourceItem(
            source_system="microsoft-outlook",
            source_key=f"message/{message_id}",
            source_uri=web_link,
            original_name=f"{subject or message_id}.eml",
            size_bytes=size,
            modified_ns=_timestamp_ns(modified, "lastModifiedDateTime"),
            mime_type="message/rfc822",
            metadata={
                "message_id": message_id,
                "change_key": change_key,
                "web_link": web_link,
                "created_at": created,
                "modified_at": modified,
                "sent_at": sent,
                "received_at": received,
            },
        )

    def attachments(self, message_id: str, cursor: str | None = None) -> SourcePage:
        if not isinstance(message_id, str) or not message_id:
            raise ValueError("message_id is required")
        encoded_message_id = quote(message_id, safe="")
        base_url = f"{_GRAPH_ORIGIN}/v1.0/me/messages/{encoded_message_id}/attachments"
        path = f"/v1.0/me/messages/{encoded_message_id}/attachments"
        url = cursor or base_url
        return self._page(
            url,
            lambda raw: self._attachment(raw, message_id, base_url),
            expected_path=path,
            headers={"Prefer": 'IdType="ImmutableId"'},
        )

    @staticmethod
    def _attachment(raw: Any, message_id: str, base_url: str) -> SourceItem:
        if not isinstance(raw, Mapping):
            raise GraphPayloadError("Graph attachment must be an object")
        attachment_id = _required(raw, "id", str)
        name = _required(raw, "name", str)
        size = _required(raw, "size", int)
        mime_type = _required(raw, "contentType", str)
        modified = _required(raw, "lastModifiedDateTime", str)
        is_inline = raw.get("isInline")
        if not isinstance(is_inline, bool):
            raise GraphPayloadError("attachment isInline must be a boolean")
        encoded_attachment_id = quote(attachment_id, safe="")
        return SourceItem(
            source_system="microsoft-outlook-attachment",
            source_key=f"message/{message_id}/attachment/{attachment_id}",
            source_uri=f"{base_url}/{encoded_attachment_id}",
            original_name=name,
            size_bytes=size,
            modified_ns=_timestamp_ns(modified, "lastModifiedDateTime"),
            mime_type=mime_type,
            metadata={
                "message_id": message_id,
                "attachment_id": attachment_id,
                "modified_at": modified,
                "is_inline": is_inline,
            },
        )

    @staticmethod
    def _drive_item(raw: Any) -> SourceItem | _DeletedSource | None:
        if not isinstance(raw, Mapping):
            raise GraphPayloadError("Graph item must be an object")
        item_id = _required(raw, "id", str)
        if isinstance(raw.get("deleted"), Mapping):
            parent = raw.get("parentReference")
            if not isinstance(parent, Mapping):
                raise GraphPayloadError("deleted drive item parentReference must be an object")
            drive_id = _required(parent, "driveId", str)
            return _DeletedSource(f"drive/{drive_id}/item/{item_id}")
        if isinstance(raw.get("folder"), Mapping):
            return None
        name = _required(raw, "name", str)
        size = _required(raw, "size", int)
        modified = _required(raw, "lastModifiedDateTime", str)
        created = _required(raw, "createdDateTime", str)
        web_link = _required(raw, "webUrl", str)
        parent = raw.get("parentReference")
        file_data = raw.get("file")
        if not isinstance(parent, Mapping):
            raise GraphPayloadError("drive item parentReference must be an object")
        if not isinstance(file_data, Mapping):
            raise GraphPayloadError("drive item file must be an object")
        drive_id = _required(parent, "driveId", str)
        mime_type = _required(file_data, "mimeType", str)
        etag = _required(raw, "eTag", str)
        return SourceItem(
            source_system="microsoft-onedrive",
            source_key=f"drive/{drive_id}/item/{item_id}",
            source_uri=web_link,
            original_name=name,
            size_bytes=size,
            modified_ns=_timestamp_ns(modified, "lastModifiedDateTime"),
            mime_type=mime_type,
            metadata={
                "item_id": item_id,
                "drive_id": drive_id,
                "etag": etag,
                "web_link": web_link,
                "created_at": created,
                "modified_at": modified,
            },
        )


__all__ = [
    "GraphPayloadError",
    "GraphSecurityError",
    "GraphTransport",
    "MicrosoftGraphSource",
    "SourcePage",
]
