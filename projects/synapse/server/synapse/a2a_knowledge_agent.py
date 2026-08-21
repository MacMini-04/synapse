"""Framework-independent, user-scoped A2A knowledge-agent foundation.

The embedding server authenticates a user and injects both that context and four
bounded handlers.  This module deliberately contains no HTTP or authentication
routes and has no general-purpose tool dispatch surface.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any

CapabilityHandler = Callable[..., object]
IdFactory = Callable[[str], str]


class Intent(StrEnum):
    """The entire dispatch surface advertised by the Agent Card."""

    ASK = "ask"
    FILE = "file"
    MAINTAIN = "maintain"
    LOCATE = "locate"


@dataclass(frozen=True, slots=True)
class AuthenticatedUserContext:
    """Identity established by the embedding server, never by an A2A message."""

    user_id: str
    provider: str
    claims: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Citation:
    title: str
    uri: str
    excerpt: str | None = None
    provider: str = "synapse"
    source_id: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AskResult:
    answer: str
    citations: tuple[Citation, ...] = ()


@dataclass(frozen=True, slots=True)
class FileResult:
    receipt: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class MaintainResult:
    receipt: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class LocateResult:
    authoritative_microsoft_uri: str
    evidence_placements: tuple[str, ...] = ()
    wiki_placements: tuple[str, ...] = ()
    mempalace_placements: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CapabilityHandlers:
    """The complete bounded capability surface available to the agent."""

    ask: CapabilityHandler
    file: CapabilityHandler
    maintain: CapabilityHandler
    locate: CapabilityHandler


@dataclass(frozen=True, slots=True)
class A2AValidationLimits:
    """Hard bounds applied iteratively before semantic A2A parsing."""

    max_depth: int = 16
    max_nodes: int = 1024
    max_parts: int = 32
    max_text_chars: int = 32_768
    max_data_bytes: int = 65_536
    max_rejected_parts: int = 2
    max_rejected_text_chars: int = 256

    def __post_init__(self) -> None:
        if any(
            isinstance(value, bool) or not isinstance(value, int) or value <= 0
            for value in (
                self.max_depth,
                self.max_nodes,
                self.max_parts,
                self.max_text_chars,
                self.max_data_bytes,
                self.max_rejected_parts,
                self.max_rejected_text_chars,
            )
        ):
            raise ValueError("A2A validation limits must be positive integers")


class _MessageError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


_PAYLOAD_SCHEMAS: dict[Intent, dict[str, type]] = {
    Intent.ASK: {"text": str, "query": str},
    Intent.FILE: {
        "text": str,
        "record": str,
        "title": str,
        "content": str,
        "sourceId": str,
        "destination": str,
    },
    Intent.MAINTAIN: {
        "text": str,
        "record": str,
        "productId": str,
        "operation": str,
        "content": str,
    },
    Intent.LOCATE: {"text": str, "record": str, "sourceId": str, "uri": str},
}


def _opaque_id(kind: str) -> str:
    prefixes = {"task": "tsk", "context": "ctx", "message": "msg", "artifact": "art"}
    return f"{prefixes[kind]}_{secrets.token_urlsafe(18)}"


def serialize_task(task: Mapping[str, Any]) -> str:
    """Serialize an A2A task canonically for stable signatures, logs, and tests."""

    return json.dumps(
        task, allow_nan=False, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )


def _validate_request_limits(request: object, limits: A2AValidationLimits) -> None:
    """Walk hostile input iteratively; never recurse or serialize it before bounding it."""

    stack: list[tuple[object, int]] = [(request, 1)]
    seen_containers: set[int] = set()
    nodes = 0
    while stack:
        value, depth = stack.pop()
        nodes += 1
        if nodes > limits.max_nodes:
            raise _MessageError("input_limit_exceeded", "message exceeds the node limit.")
        if depth > limits.max_depth:
            raise _MessageError("input_limit_exceeded", "message exceeds the depth limit.")
        if isinstance(value, Mapping):
            identity = id(value)
            if identity in seen_containers:
                raise _MessageError("invalid_message", "message contains a repeated container.")
            seen_containers.add(identity)
            for key, nested in value.items():
                stack.append((key, depth + 1))
                stack.append((nested, depth + 1))
        elif isinstance(value, list):
            identity = id(value)
            if identity in seen_containers:
                raise _MessageError("invalid_message", "message contains a repeated container.")
            seen_containers.add(identity)
            stack.extend((nested, depth + 1) for nested in value)

    if not isinstance(request, Mapping):
        return
    message = request.get("message")
    if not isinstance(message, Mapping):
        return
    parts = message.get("parts")
    if not isinstance(parts, list):
        return
    if len(parts) > limits.max_parts:
        raise _MessageError("input_limit_exceeded", "message exceeds the part limit.")
    text_chars = 0
    data_bytes = 0
    for part in parts:
        if not isinstance(part, Mapping):
            continue
        if part.get("kind") == "text" and isinstance(part.get("text"), str):
            text_chars += len(part["text"])
            if text_chars > limits.max_text_chars:
                raise _MessageError("input_limit_exceeded", "message exceeds the text limit.")
        if part.get("kind") == "data" and isinstance(part.get("data"), Mapping):
            data_bytes += _iterative_data_size(part["data"], limits.max_data_bytes - data_bytes)
            if data_bytes > limits.max_data_bytes:
                raise _MessageError("input_limit_exceeded", "message exceeds the data limit.")


def _iterative_data_size(value: object, remaining: int) -> int:
    """Return a conservative JSON byte size, stopping after crossing the bound."""

    size = 0
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, Mapping):
            size += 2 + len(item)
            for key, nested in item.items():
                if not isinstance(key, str):
                    raise _MessageError("invalid_message", "data keys must be strings.")
                size += len(key.encode("utf-8")) + 2
                stack.append(nested)
        elif isinstance(item, list):
            size += 2 + len(item)
            stack.extend(item)
        elif isinstance(item, str):
            size += len(item.encode("utf-8")) + 2
        elif item is None or isinstance(item, (bool, int, float)):
            size += len(str(item))
        else:
            raise _MessageError("invalid_message", "data contains a non-JSON value.")
        if size > remaining:
            return size
    return size


class KnowledgeAgent:
    """A transport-neutral A2A ``message/send`` processor."""

    def __init__(
        self,
        handlers: CapabilityHandlers,
        *,
        id_factory: IdFactory = _opaque_id,
        validation_limits: A2AValidationLimits | None = None,
        supported_interfaces: Sequence[Mapping[str, str]] | None = None,
    ) -> None:
        self._handlers = {
            Intent.ASK: handlers.ask,
            Intent.FILE: handlers.file,
            Intent.MAINTAIN: handlers.maintain,
            Intent.LOCATE: handlers.locate,
        }
        self._id_factory = id_factory
        self._validation_limits = validation_limits or A2AValidationLimits()
        interfaces = supported_interfaces or (
            {"url": "/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"},
        )
        self._supported_interfaces = tuple(dict(interface) for interface in interfaces)

    def agent_card(self, user: AuthenticatedUserContext) -> dict[str, Any]:
        """Return the authenticated user's bounded Agent Card."""

        return {
            "name": "Synapse Knowledge Agent",
            "description": "User-scoped knowledge retrieval and maintenance.",
            "version": "1.0",
            "protocolVersion": "1.0",
            "supportedInterfaces": [dict(interface) for interface in self._supported_interfaces],
            "capabilities": {"streaming": False, "pushNotifications": False},
            "defaultInputModes": ["text", "data"],
            "defaultOutputModes": ["text", "data"],
            "skills": [
                {
                    "id": "ask",
                    "name": "Ask",
                    "description": "Answer with citations.",
                    "tags": ["knowledge", "retrieval", "citations"],
                },
                {
                    "id": "file",
                    "name": "File",
                    "description": "File a knowledge item.",
                    "tags": ["knowledge", "filing"],
                },
                {
                    "id": "maintain",
                    "name": "Maintain",
                    "description": "Maintain a knowledge product.",
                    "tags": ["knowledge", "maintenance"],
                },
                {
                    "id": "locate",
                    "name": "Locate",
                    "description": "Locate authoritative and derived placements.",
                    "tags": ["knowledge", "location"],
                },
            ],
            "metadata": {"userScope": user.user_id, "identityProvider": user.provider},
        }

    def message_send(
        self, user: AuthenticatedUserContext, request: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Process one A2A ``message/send`` request as a completed or failed task."""

        task_id = self._id_factory("task")
        context_id = self._id_factory("context")
        user_message_id = self._id_factory("message")
        agent_message_id = self._id_factory("message")

        try:
            _validate_request_limits(request, self._validation_limits)
            intent, payload, parts = _parse_message(request)
        except _MessageError as exc:
            user_message = _user_message(
                task_id,
                context_id,
                user_message_id,
                _safe_input_parts(request, self._validation_limits),
                None,
            )
            return _failed_task(
                task_id,
                context_id,
                user_message,
                agent_message_id,
                code=exc.code,
                message=str(exc),
            )

        user_message = _user_message(
            task_id, context_id, user_message_id, parts, intent.value
        )
        payload["resourceScope"] = {"userId": user.user_id, "provider": user.provider}
        try:
            result = self._handlers[intent](user=user, payload=payload)
            artifact, summary = self._render_result(intent, result)
        except Exception:  # noqa: BLE001 - handler details must remain provider-local
            return _failed_task(
                task_id,
                context_id,
                user_message,
                agent_message_id,
                code="provider_error",
                message=f"The {intent.value} provider failed to complete the request.",
                intent=intent.value,
            )

        artifact["artifactId"] = self._id_factory("artifact")
        agent_message = _agent_message(
            task_id,
            context_id,
            agent_message_id,
            [{"kind": "text", "text": summary}],
        )
        return {
            "kind": "task",
            "id": task_id,
            "contextId": context_id,
            "status": {"state": "completed", "message": agent_message},
            "artifacts": [artifact],
            "history": [user_message, agent_message],
        }

    send_message = message_send

    @staticmethod
    def _render_result(intent: Intent, result: object) -> tuple[dict[str, Any], str]:
        if intent is Intent.ASK:
            if not isinstance(result, AskResult) or not isinstance(result.answer, str):
                raise TypeError("ask handler returned an invalid result")
            return (
                {
                    "name": "answer",
                    "parts": [
                        {"kind": "text", "text": result.answer},
                        {
                            "kind": "data",
                            "data": {
                                "citations": [asdict(citation) for citation in result.citations]
                            },
                        },
                    ],
                },
                result.answer,
            )
        if intent is Intent.FILE:
            if not isinstance(result, FileResult):
                raise TypeError("file handler returned an invalid result")
            return (
                {
                    "name": "filing-receipt",
                    "parts": [{"kind": "data", "data": {"receipt": dict(result.receipt)}}],
                },
                "Knowledge item filed.",
            )
        if intent is Intent.MAINTAIN:
            if not isinstance(result, MaintainResult):
                raise TypeError("maintain handler returned an invalid result")
            return (
                {
                    "name": "knowledge-product-receipt",
                    "parts": [{"kind": "data", "data": {"receipt": dict(result.receipt)}}],
                },
                "Knowledge product maintained.",
            )
        if not isinstance(result, LocateResult):
            raise TypeError("locate handler returned an invalid result")
        locations = {
            "authoritativeMicrosoftUri": result.authoritative_microsoft_uri,
            "evidencePlacements": list(result.evidence_placements),
            "wikiPlacements": list(result.wiki_placements),
            "memPalacePlacements": list(result.mempalace_placements),
        }
        return (
            {"name": "locations", "parts": [{"kind": "data", "data": locations}]},
            result.authoritative_microsoft_uri,
        )


def _parse_message(
    request: Mapping[str, Any],
) -> tuple[Intent, dict[str, Any], list[dict[str, Any]]]:
    if not isinstance(request, Mapping) or not isinstance(request.get("message"), Mapping):
        raise _MessageError("invalid_message", "message must be an object.")
    message = request["message"]
    if message.get("role") != "user":
        raise _MessageError("invalid_message", "message role must be user.")
    metadata = message.get("metadata", {})
    if not isinstance(metadata, Mapping):
        raise _MessageError("invalid_message", "message metadata must be an object.")
    if set(metadata) - {"intent"}:
        raise _MessageError("invalid_payload", "message metadata contains unsupported fields.")
    parts = message.get("parts")
    if not isinstance(parts, list) or not parts:
        raise _MessageError("invalid_message", "message parts must be a non-empty array.")

    normalized_parts: list[dict[str, Any]] = []
    text_values: list[str] = []
    data_payload: dict[str, Any] = {}
    data_intent: object = None
    for index, part in enumerate(parts):
        if not isinstance(part, Mapping):
            raise _MessageError("invalid_message", f"message part {index} must be an object.")
        kind = part.get("kind")
        if kind == "text":
            text = part.get("text")
            if not isinstance(text, str) or not text.strip():
                raise _MessageError("invalid_message", f"message part {index} text is invalid.")
            text_values.append(text)
            normalized_parts.append({"kind": "text", "text": text})
        elif kind == "data":
            data = part.get("data")
            if not isinstance(data, Mapping):
                raise _MessageError("invalid_message", f"message part {index} data is invalid.")
            current_intent = data.get("intent")
            if current_intent is not None:
                if data_intent is not None and data_intent != current_intent:
                    raise _MessageError("invalid_message", "message contains conflicting intents.")
                data_intent = current_intent
            for key, value in data.items():
                if key == "intent":
                    continue
                if key in data_payload:
                    raise _MessageError("invalid_message", f"duplicate data field: {key}.")
                data_payload[key] = value
            normalized_parts.append({"kind": "data", "data": dict(data)})
        else:
            raise _MessageError("invalid_message", "only text and data parts are supported.")

    metadata_intent = metadata.get("intent")
    if metadata_intent is not None and data_intent is not None and metadata_intent != data_intent:
        raise _MessageError("invalid_message", "message contains conflicting intents.")
    raw_intent = data_intent if data_intent is not None else metadata_intent
    try:
        intent = Intent(raw_intent)
    except (TypeError, ValueError) as exc:
        raise _MessageError(
            "unsupported_intent", "intent must be one of: ask, file, maintain, locate."
        ) from exc
    if text_values:
        data_payload["text"] = "\n".join(text_values)
    _validate_payload(intent, data_payload)
    return intent, data_payload, normalized_parts


def _validate_payload(intent: Intent, payload: Mapping[str, Any]) -> None:
    schema = _PAYLOAD_SCHEMAS[intent]
    unknown = set(payload) - set(schema)
    if unknown:
        raise _MessageError(
            "invalid_payload", f"{intent.value} payload contains unsupported fields."
        )
    for key, value in payload.items():
        if not isinstance(value, schema[key]) or not value:
            raise _MessageError("invalid_payload", f"{intent.value} payload field {key} is invalid.")


def _safe_input_parts(
    request: Mapping[str, Any], limits: A2AValidationLimits
) -> list[dict[str, Any]]:
    if isinstance(request, Mapping):
        message = request.get("message")
        if isinstance(message, Mapping) and isinstance(message.get("parts"), list):
            safe: list[dict[str, Any]] = []
            for part in message["parts"][: limits.max_rejected_parts]:
                if isinstance(part, Mapping) and part.get("kind") == "text" and isinstance(
                    part.get("text"), str
                ):
                    safe.append(
                        {"kind": "text", "text": part["text"][: limits.max_rejected_text_chars]}
                    )
            if safe:
                return safe
    return [{"kind": "data", "data": {"invalidMessage": True}}]


def _user_message(
    task_id: str,
    context_id: str,
    message_id: str,
    parts: list[dict[str, Any]],
    intent: str | None,
) -> dict[str, Any]:
    message = {
        "kind": "message",
        "role": "user",
        "messageId": message_id,
        "contextId": context_id,
        "taskId": task_id,
        "parts": parts,
    }
    if intent is not None:
        message["metadata"] = {"intent": intent}
    return message


def _agent_message(
    task_id: str,
    context_id: str,
    message_id: str,
    parts: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "kind": "message",
        "role": "agent",
        "messageId": message_id,
        "contextId": context_id,
        "taskId": task_id,
        "parts": parts,
    }


def _failed_task(
    task_id: str,
    context_id: str,
    user_message: dict[str, Any],
    agent_message_id: str,
    *,
    code: str,
    message: str,
    intent: str | None = None,
) -> dict[str, Any]:
    error = {"code": code, "message": message}
    if intent is not None:
        error["intent"] = intent
    agent_message = _agent_message(
        task_id,
        context_id,
        agent_message_id,
        [{"kind": "data", "data": {"error": error}}],
    )
    return {
        "kind": "task",
        "id": task_id,
        "contextId": context_id,
        "status": {"state": "failed", "message": agent_message},
        "artifacts": [],
        "history": [user_message, agent_message],
    }
