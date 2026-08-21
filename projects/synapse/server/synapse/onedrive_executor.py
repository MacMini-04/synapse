"""Bounded execution of approved OneDrive action plans through injected ports."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Protocol
from urllib.parse import quote, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .onedrive_actions import ActionPlan, ActivityReceipt, OneDriveActionLedger, StaleETagError


@dataclass(frozen=True, slots=True)
class ExecutionPrincipal:
    user_id: str
    scopes: frozenset[str]


@dataclass(frozen=True, slots=True)
class GraphItem:
    drive_id: str
    item_id: str
    etag: str
    name: str
    parent_id: str
    permissions_verified: bool
    application_attribution: str | None
    web_url: str
    redirected: bool = False

    def __post_init__(self) -> None:
        try:
            parsed = urlparse(self.web_url)
            valid = (
                isinstance(self.web_url, str)
                and self.web_url == self.web_url.strip()
                and len(self.web_url) <= 2048
                and not any(character.isspace() for character in self.web_url)
                and parsed.scheme == "https"
                and bool(parsed.netloc)
                and bool(parsed.hostname)
                and parsed.username is None
                and parsed.password is None
            )
        except (TypeError, ValueError):
            valid = False
        if not valid:
            raise ValueError("GraphItem web_url must be an authoritative HTTPS URL")


@dataclass(frozen=True, slots=True)
class ReceiptArtifact:
    drive_id: str
    item_id: str
    etag: str
    content_hash: str


@dataclass(frozen=True, slots=True)
class ReceiptReadback:
    drive_id: str
    item_id: str
    etag: str
    content: bytes
    redirected: bool = False


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    plan: ActionPlan
    receipt: ActivityReceipt
    written_receipt: bytes


class GraphActionTransport(Protocol):
    def get_item(self, *, drive_id: str, item_id: str, if_match: str) -> GraphItem: ...

    def rename_item(
        self, *, drive_id: str, item_id: str, name: str, if_match: str
    ) -> GraphItem: ...

    def move_item(
        self, *, drive_id: str, item_id: str, parent_id: str, if_match: str
    ) -> GraphItem: ...

    def create_folder(
        self, *, drive_id: str, parent_item_id: str, name: str, if_match: str
    ) -> GraphItem: ...


class SynapseActivityReceiptWriter(Protocol):
    def write_immutable_json(
        self, *, owner_user_id: str, action_id: str, content: bytes, content_hash: str
    ) -> ReceiptArtifact: ...

    def read_json(self, *, drive_id: str, item_id: str, if_match: str) -> ReceiptReadback: ...


_GRAPH_ORIGIN: Final = "https://graph.microsoft.com"
_MAX_HTTP_TIMEOUT_SECONDS: Final = 30.0
_MAX_GRAPH_RESPONSE_BYTES: Final = 1024 * 1024


class GraphAdapterError(RuntimeError):
    """A deliberately redacted Microsoft Graph adapter failure."""


class GraphConflictError(GraphAdapterError, StaleETagError):
    """Microsoft Graph rejected an eTag or immutable-create precondition."""


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _bounded_number(value: object, *, maximum: float, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not (0 < value <= maximum):
        raise ValueError(f"{field} must be greater than zero and at most {maximum:g}")
    return float(value)


def _bounded_size(value: object) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not (0 < value <= _MAX_GRAPH_RESPONSE_BYTES)
    ):
        raise ValueError("max_response_bytes must be between 1 and 1048576")
    return value


def _segment(value: object, field: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or "\x00" in value:
        raise ValueError(f"{field} must be a non-empty opaque string")
    if len(value) > 512:
        raise ValueError(f"{field} is too long")
    return quote(value, safe="")


def _required_string(value: Mapping[str, Any], field: str) -> str:
    result = value.get(field)
    if not isinstance(result, str) or not result:
        raise GraphAdapterError("Graph response is invalid")
    return result


class _MicrosoftGraphHttp:
    def __init__(
        self,
        *,
        token_provider: Callable[[], str],
        timeout_seconds: float,
        max_response_bytes: int,
        _opener: Any | None,
    ) -> None:
        if not callable(token_provider):
            raise TypeError("token_provider must be callable")
        self._token_provider = token_provider
        self._timeout_seconds = _bounded_number(
            timeout_seconds, maximum=_MAX_HTTP_TIMEOUT_SECONDS, field="timeout_seconds"
        )
        self._max_response_bytes = _bounded_size(max_response_bytes)
        self._opener = _opener if _opener is not None else build_opener(_NoRedirectHandler())

    def request(
        self,
        *,
        method: str,
        path: str,
        expected_statuses: frozenset[int],
        body: bytes | None = None,
        if_match: str | None = None,
        if_none_match: str | None = None,
        content_type: str | None = None,
    ) -> bytes:
        url = f"{_GRAPH_ORIGIN}{path}"
        try:
            token = self._token_provider()
        except Exception:  # noqa: BLE001 - credential failures are redacted at this boundary
            raise GraphAdapterError("Graph authentication failed") from None
        if not isinstance(token, str) or not token:
            raise GraphAdapterError("Graph authentication failed")
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        if if_match is not None:
            if not isinstance(if_match, str) or not if_match:
                raise ValueError("if_match must be a non-empty string")
            headers["If-Match"] = if_match
        if if_none_match is not None:
            if not isinstance(if_none_match, str) or not if_none_match:
                raise ValueError("if_none_match must be a non-empty string")
            headers["If-None-Match"] = if_none_match
        if content_type is not None:
            headers["Content-Type"] = content_type
        request = Request(url, data=body, headers=headers, method=method)
        try:
            with self._opener.open(request, timeout=self._timeout_seconds) as response:
                if response.geturl() != url:
                    raise GraphAdapterError("Graph request failed")
                if response.status not in expected_statuses:
                    if response.status in {409, 412}:
                        raise GraphConflictError("Graph request conflict")
                    raise GraphAdapterError("Graph request failed")
                content = response.read(self._max_response_bytes + 1)
        except (GraphAdapterError, GraphConflictError):
            raise
        except Exception as exc:  # noqa: BLE001 - redact tokens, URLs, and provider bodies
            if getattr(exc, "code", None) in {409, 412}:
                raise GraphConflictError("Graph request conflict") from None
            raise GraphAdapterError("Graph request failed") from None
        if len(content) > self._max_response_bytes:
            raise GraphAdapterError("Graph response is too large")
        return content

    def json_request(self, **kwargs: Any) -> Mapping[str, Any]:
        content = self.request(**kwargs)
        try:
            value = json.loads(content.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise GraphAdapterError("Graph response is invalid") from None
        if not isinstance(value, dict):
            raise GraphAdapterError("Graph response is invalid")
        return value


class MicrosoftGraphActionTransport:
    """HTTP Graph action adapter limited to exact drive and item identifiers."""

    def __init__(
        self,
        *,
        token_provider: Callable[[], str],
        permissions_verifier: Callable[[str, str], bool],
        timeout_seconds: float = 10.0,
        max_response_bytes: int = 64 * 1024,
        _opener: Any | None = None,
    ) -> None:
        if not callable(permissions_verifier):
            raise TypeError("permissions_verifier must be callable")
        self._permissions_verifier = permissions_verifier
        self._http = _MicrosoftGraphHttp(
            token_provider=token_provider,
            timeout_seconds=timeout_seconds,
            max_response_bytes=max_response_bytes,
            _opener=_opener,
        )

    @staticmethod
    def _item_path(drive_id: str, item_id: str) -> str:
        return f"/v1.0/drives/{_segment(drive_id, 'drive_id')}/items/{_segment(item_id, 'item_id')}"

    def get_item(self, *, drive_id: str, item_id: str, if_match: str) -> GraphItem:
        payload = self._http.json_request(
            method="GET",
            path=self._item_path(drive_id, item_id),
            expected_statuses=frozenset({200}),
            if_match=if_match,
        )
        return self._parse_item(payload, expected_drive_id=drive_id, expected_item_id=item_id)

    def rename_item(
        self, *, drive_id: str, item_id: str, name: str, if_match: str
    ) -> GraphItem:
        return self._patch_item(
            drive_id=drive_id, item_id=item_id, if_match=if_match, payload={"name": name}
        )

    def move_item(
        self, *, drive_id: str, item_id: str, parent_id: str, if_match: str
    ) -> GraphItem:
        _segment(parent_id, "parent_id")
        return self._patch_item(
            drive_id=drive_id,
            item_id=item_id,
            if_match=if_match,
            payload={"parentReference": {"id": parent_id}},
        )

    def create_folder(
        self, *, drive_id: str, parent_item_id: str, name: str, if_match: str
    ) -> GraphItem:
        body = _json_body(
            {"name": _name(name), "folder": {}, "@microsoft.graph.conflictBehavior": "fail"}
        )
        payload = self._http.json_request(
            method="POST",
            path=f"{self._item_path(drive_id, parent_item_id)}/children",
            expected_statuses=frozenset({201}),
            body=body,
            if_match=if_match,
            content_type="application/json",
        )
        created_id = _required_string(payload, "id")
        return self._parse_item(payload, expected_drive_id=drive_id, expected_item_id=created_id)

    def _patch_item(
        self,
        *,
        drive_id: str,
        item_id: str,
        if_match: str,
        payload: Mapping[str, Any],
    ) -> GraphItem:
        if "name" in payload:
            payload = {"name": _name(payload["name"])}
        raw = self._http.json_request(
            method="PATCH",
            path=self._item_path(drive_id, item_id),
            expected_statuses=frozenset({200}),
            body=_json_body(payload),
            if_match=if_match,
            content_type="application/json",
        )
        return self._parse_item(raw, expected_drive_id=drive_id, expected_item_id=item_id)

    def _parse_item(
        self, raw: Mapping[str, Any], *, expected_drive_id: str, expected_item_id: str
    ) -> GraphItem:
        item_id = _required_string(raw, "id")
        parent = raw.get("parentReference")
        if not isinstance(parent, Mapping):
            raise GraphAdapterError("Graph response is invalid")
        drive_id = _required_string(parent, "driveId")
        if drive_id != expected_drive_id or item_id != expected_item_id:
            raise GraphAdapterError("Graph response identity mismatch")
        application = raw.get("lastModifiedBy")
        application_id = None
        if application is not None:
            if not isinstance(application, Mapping):
                raise GraphAdapterError("Graph response is invalid")
            application = application.get("application")
            if application is not None:
                if not isinstance(application, Mapping):
                    raise GraphAdapterError("Graph response is invalid")
                application_id = _required_string(application, "id")
        try:
            permissions_verified = self._permissions_verifier(drive_id, item_id)
        except Exception:  # noqa: BLE001 - verifier internals are redacted
            raise GraphAdapterError("Graph permissions verification failed") from None
        if not isinstance(permissions_verified, bool):
            raise GraphAdapterError("Graph permissions verification failed")
        return GraphItem(
            drive_id=drive_id,
            item_id=item_id,
            etag=_required_string(raw, "eTag"),
            name=_required_string(raw, "name"),
            parent_id=_required_string(parent, "id"),
            permissions_verified=permissions_verified,
            application_attribution=application_id,
            web_url=_required_string(raw, "webUrl"),
        )


def _name(value: object) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or any(
        character in value for character in ("/", "\\", "\x00")
    ):
        raise ValueError("name must be a non-empty OneDrive item name")
    if len(value) > 255:
        raise ValueError("name is too long")
    return value


def _json_body(value: Mapping[str, Any]) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


class MicrosoftGraphSynapseActivityReceiptWriter:
    """Immutable JSON receipt storage in one configured Synapse Activity folder."""

    def __init__(
        self,
        *,
        drive_id: str,
        folder_item_id: str,
        token_provider: Callable[[], str],
        timeout_seconds: float = 10.0,
        max_response_bytes: int = 256 * 1024,
        _opener: Any | None = None,
    ) -> None:
        _segment(drive_id, "drive_id")
        _segment(folder_item_id, "folder_item_id")
        self._drive_id = drive_id
        self._folder_item_id = folder_item_id
        self._http = _MicrosoftGraphHttp(
            token_provider=token_provider,
            timeout_seconds=timeout_seconds,
            max_response_bytes=max_response_bytes,
            _opener=_opener,
        )

    def write_immutable_json(
        self, *, owner_user_id: str, action_id: str, content: bytes, content_hash: str
    ) -> ReceiptArtifact:
        _segment(owner_user_id, "owner_user_id")
        encoded_action_id = _segment(action_id, "action_id")
        filename = f"{encoded_action_id}.json"
        expected_name = f"{action_id}.json"
        if not isinstance(content, bytes) or not content:
            raise ValueError("content must be non-empty bytes")
        if hashlib.sha256(content).hexdigest() != content_hash:
            raise ValueError("content_hash does not match content")
        path = (
            f"/v1.0/drives/{_segment(self._drive_id, 'drive_id')}"
            f"/items/{_segment(self._folder_item_id, 'folder_item_id')}:/{filename}:/content"
        )
        raw = self._http.json_request(
            method="PUT",
            path=path,
            expected_statuses=frozenset({201}),
            body=content,
            if_none_match="*",
            content_type="application/json",
        )
        item_id = _required_string(raw, "id")
        parent = raw.get("parentReference")
        if not isinstance(parent, Mapping) or _required_string(parent, "driveId") != self._drive_id:
            raise GraphAdapterError("Graph response identity mismatch")
        if _required_string(parent, "id") != self._folder_item_id:
            raise GraphAdapterError("Graph response identity mismatch")
        if _required_string(raw, "name") != expected_name:
            raise GraphAdapterError("Graph response identity mismatch")
        return ReceiptArtifact(
            drive_id=self._drive_id,
            item_id=item_id,
            etag=_required_string(raw, "eTag"),
            content_hash=content_hash,
        )

    def read_json(self, *, drive_id: str, item_id: str, if_match: str) -> ReceiptReadback:
        if drive_id != self._drive_id:
            raise GraphAdapterError("Graph receipt drive identity mismatch")
        path = (
            f"/v1.0/drives/{_segment(drive_id, 'drive_id')}"
            f"/items/{_segment(item_id, 'item_id')}/content"
        )
        content = self._http.request(
            method="GET",
            path=path,
            expected_statuses=frozenset({200}),
            if_match=if_match,
        )
        return ReceiptReadback(drive_id, item_id, if_match, content)


MicrosoftGraphReceiptWriter = MicrosoftGraphSynapseActivityReceiptWriter


class OneDriveActionExecutor:
    """Execute only the three plan operations; rollback is retained, never automatic."""

    def __init__(
        self,
        *,
        ledger: OneDriveActionLedger,
        graph: GraphActionTransport,
        receipt_writer: SynapseActivityReceiptWriter,
        application: Mapping[str, str],
        clock: Callable[[], str],
    ) -> None:
        if set(application) != {"id", "name", "version"} or not all(application.values()):
            raise ValueError("application must contain exact non-empty id, name, and version")
        self._ledger = ledger
        self._graph = graph
        self._writer = receipt_writer
        self._application = dict(application)
        self._clock = clock

    def execute(self, plan: ActionPlan, principal: ExecutionPrincipal) -> ExecutionResult:
        if principal.user_id != plan.owner_user_id:
            raise PermissionError("principal does not own this OneDrive action plan")
        if "onedrive.execute" not in principal.scopes:
            raise PermissionError("principal lacks onedrive.execute")
        current = self._ledger.get_plan(plan.owner_user_id, plan.action_id)
        if current != plan or plan.state != "approved" or plan.authorization is None:
            raise PermissionError("plan is not the current owner-derived approved plan")

        try:
            preflight = self._graph.get_item(
                drive_id=plan.drive_id, item_id=plan.item_id, if_match=plan.current_etag
            )
            self._verify_item_identity(preflight, plan.drive_id, plan.item_id)
            if preflight.etag != plan.current_etag:
                raise StaleETagError("preflight eTag does not match approved plan")
            if preflight.name != plan.before.name or preflight.parent_id != plan.before.parent_id:
                raise ValueError("preflight state does not match approved plan")

            self._ledger.begin_execution(
                plan.owner_user_id,
                plan.action_id,
                plan.plan_hash,
                current_etag=preflight.etag,
            )
            mutated = self._mutate(plan, preflight.etag)
            expected_item_id = mutated.item_id if plan.action_type == "create_folder" else plan.item_id
            self._verify_item_identity(mutated, plan.drive_id, expected_item_id)
            readback = self._graph.get_item(
                drive_id=plan.drive_id, item_id=expected_item_id, if_match=mutated.etag
            )
            self._verify_after(plan, readback, expected_item_id)

            payload = self._receipt_payload(plan, preflight.web_url, readback)
            receipt_hash = self._hash(payload)
            written = self._canonical({**payload, "receipt_hash": receipt_hash})
            content_hash = hashlib.sha256(written).hexdigest()
            artifact = self._writer.write_immutable_json(
                owner_user_id=plan.owner_user_id,
                action_id=plan.action_id,
                content=written,
                content_hash=content_hash,
            )
            if artifact.content_hash != content_hash:
                raise ValueError("receipt writer returned a different content hash")
            receipt_readback = self._writer.read_json(
                drive_id=artifact.drive_id,
                item_id=artifact.item_id,
                if_match=artifact.etag,
            )
            if (
                receipt_readback.redirected
                or receipt_readback.drive_id != artifact.drive_id
                or receipt_readback.item_id != artifact.item_id
                or receipt_readback.etag != artifact.etag
                or receipt_readback.content != written
            ):
                raise ValueError("receipt readback identity or content mismatch")

            verified = self._ledger.record_verified(
                plan.owner_user_id,
                plan.action_id,
                readback={
                    "drive_id": readback.drive_id,
                    "item_id": readback.item_id,
                    "etag": readback.etag,
                    "name": readback.name,
                    "parent_id": readback.parent_id,
                    "permissions_verified": readback.permissions_verified,
                    "application_attribution": readback.application_attribution,
                },
            )
            receipt = self._ledger.store_executor_receipt(
                plan.owner_user_id,
                plan.action_id,
                payload=payload,
                receipt_hash=receipt_hash,
            )
            return ExecutionResult(verified, receipt, written)
        except Exception as exc:
            latest = self._ledger.get_plan(plan.owner_user_id, plan.action_id)
            if latest is not None and latest.state in {"approved", "executing"}:
                code = "stale_etag" if isinstance(exc, StaleETagError) else type(exc).__name__
                self._ledger.record_failed(
                    plan.owner_user_id,
                    plan.action_id,
                    reason=f"execution_failed:{code}"[:512],
                )
            raise

    def _mutate(self, plan: ActionPlan, etag: str) -> GraphItem:
        if plan.action_type == "rename":
            return self._graph.rename_item(
                drive_id=plan.drive_id,
                item_id=plan.item_id,
                name=plan.after.name,
                if_match=etag,
            )
        if plan.action_type == "move":
            return self._graph.move_item(
                drive_id=plan.drive_id,
                item_id=plan.item_id,
                parent_id=plan.after.parent_id,
                if_match=etag,
            )
        if plan.action_type == "create_folder":
            return self._graph.create_folder(
                drive_id=plan.drive_id,
                parent_item_id=plan.item_id,
                name=plan.after.name,
                if_match=etag,
            )
        raise ValueError("unsupported action type")

    def _verify_after(self, plan: ActionPlan, item: GraphItem, expected_item_id: str) -> None:
        self._verify_item_identity(item, plan.drive_id, expected_item_id)
        if item.name != plan.after.name or item.parent_id != plan.after.parent_id:
            raise ValueError("mutation readback does not match exact planned state")
        if item.etag == plan.current_etag:
            raise ValueError("mutation readback did not produce a new eTag")
        if item.permissions_verified is not True:
            raise PermissionError("mutation readback permissions are not verified")
        if (
            item.application_attribution is not None
            and item.application_attribution != self._application["id"]
        ):
            raise ValueError("mutation readback application attribution mismatch")

    @staticmethod
    def _verify_item_identity(item: GraphItem, drive_id: str, item_id: str) -> None:
        if item.redirected or item.drive_id != drive_id or item.item_id != item_id:
            raise ValueError("Graph transport returned redirected or mismatched identity")

    def _receipt_payload(
        self, plan: ActionPlan, source_web_url: str, readback: GraphItem
    ) -> dict[str, object]:
        return {
            "schema": "synapse.activity.onedrive-action-execution/v1",
            "action_id": plan.action_id,
            "owner_user_id": plan.owner_user_id,
            "plan_hash": plan.plan_hash,
            "requester": plan.requester,
            "source_web_url": source_web_url,
            "requested_at": plan.created_at,
            "executed_at": self._clock(),
            "authorization": plan.authorization,
            "app": self._application,
            "before": {"name": plan.before.name, "parent_id": plan.before.parent_id},
            "after": {"name": plan.after.name, "parent_id": plan.after.parent_id},
            "readback": {
                "drive_id": readback.drive_id,
                "item_id": readback.item_id,
                "etag": readback.etag,
                "name": readback.name,
                "parent_id": readback.parent_id,
                "permissions_verified": readback.permissions_verified,
                "application_attribution": readback.application_attribution,
                "web_url": readback.web_url,
            },
            "rollback": plan.rollback,
        }

    @staticmethod
    def _canonical(value: object) -> bytes:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")

    @classmethod
    def _hash(cls, value: object) -> str:
        return hashlib.sha256(cls._canonical(value)).hexdigest()