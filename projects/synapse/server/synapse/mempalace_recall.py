"""Read-only adapter for MemPalace's MCP recall tool.

The transport is injected so this module neither starts a process nor depends on
MemPalace.  A production caller may supply an MCP stdio transport; tests use a
plain callable.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from threading import Lock
from typing import Any


@dataclass(frozen=True)
class RecallHit:
    provider: str
    provider_id: str | None
    content: str
    native_score: Any
    provenance: dict[str, Any]


@dataclass(frozen=True)
class ProviderFailure:
    provider: str
    code: str
    stage: str
    message: str
    details: Any = None


@dataclass(frozen=True)
class ProviderRecallResult:
    provider: str
    hits: tuple[RecallHit, ...] = field(default_factory=tuple)
    failure: ProviderFailure | None = None


class MemPalaceRecallAdapter:
    """Call only the read-only MemPalace recall MCP tool."""

    provider = "mempalace"

    def __init__(self, transport: Callable[[dict[str, Any]], Any]):
        self._transport = transport
        self._next_id = 1
        self._id_lock = Lock()

    def recall(self, query: str, *, limit: int = 10) -> ProviderRecallResult:
        with self._id_lock:
            request_id = self._next_id
            self._next_id += 1
        request = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {
                "name": "mempalace_search",
                "arguments": {"query": query, "limit": limit},
            },
        }
        try:
            raw_outer = self._transport(request)
        except Exception as exc:  # noqa: BLE001 - provider boundary must contain all failures
            return self._failure("transport_error", "transport", str(exc), repr(exc))

        try:
            outer = (
                json.loads(raw_outer)
                if isinstance(raw_outer, (str, bytes, bytearray))
                else raw_outer
            )
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            return self._failure("invalid_outer_json", "outer_json", str(exc), raw_outer)
        if not isinstance(outer, Mapping):
            return self._failure(
                "invalid_outer_json", "outer_json", "outer JSON must be an object", outer
            )
        if outer.get("jsonrpc") != "2.0" or (
            type(outer.get("id")) is not type(request_id) or outer.get("id") != request_id
        ):
            return self._failure(
                "invalid_rpc_envelope",
                "json_rpc",
                "response must use JSON-RPC 2.0 and exactly match the request id",
                deepcopy(outer),
            )
        if "error" in outer:
            error = outer["error"]
            message = error.get("message", "JSON-RPC error") if isinstance(error, Mapping) else str(error)
            return self._failure("rpc_error", "json_rpc", message, deepcopy(error))

        result = outer.get("result")
        if isinstance(result, Mapping) and result.get("isError") is True:
            try:
                error_text = _text_content(outer)
            except (KeyError, TypeError, ValueError):
                error_text = "MemPalace tool returned an error"
            return self._failure("tool_error", "tool", error_text, {"text": error_text})

        try:
            text = _text_content(outer)
        except (KeyError, TypeError, ValueError) as exc:
            return self._failure("invalid_rpc_result", "json_rpc", str(exc), deepcopy(outer))
        try:
            inner = json.loads(text)
        except json.JSONDecodeError as exc:
            return self._failure("invalid_inner_json", "inner_json", str(exc), text)
        if isinstance(inner, Mapping) and "error" in inner:
            error = inner["error"]
            message = (
                error.get("message", "MemPalace tool returned an error")
                if isinstance(error, Mapping)
                else str(error)
            )
            return self._failure("tool_error", "tool", message, deepcopy(error))
        try:
            items = _result_items(inner)
            hits = tuple(
                _to_hit(item, request, raw_outer, outer, text, inner, index)
                for index, item in enumerate(items)
            )
        except (TypeError, ValueError) as exc:
            return self._failure("invalid_recall_payload", "payload", str(exc), deepcopy(inner))
        return ProviderRecallResult(provider=self.provider, hits=hits)

    def _failure(self, code: str, stage: str, message: str, details: Any) -> ProviderRecallResult:
        return ProviderRecallResult(
            provider=self.provider,
            failure=ProviderFailure(
                provider=self.provider,
                code=code,
                stage=stage,
                message=message,
                details=details,
            ),
        )


def _text_content(outer: Mapping[str, Any]) -> str:
    result = outer["result"]
    if not isinstance(result, Mapping):
        raise TypeError("MemPalace MCP result must be an object")
    content = result["content"]
    if not isinstance(content, list):
        raise TypeError("MemPalace MCP content must be a list")
    for block in content:
        if (
            isinstance(block, Mapping)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ):
            return block["text"]
    raise ValueError("MemPalace MCP result has no text content")


def _result_items(inner: Any) -> list[Mapping[str, Any]]:
    if isinstance(inner, list):
        return inner
    if isinstance(inner, Mapping):
        for key in ("results", "memories", "items"):
            value = inner.get(key)
            if isinstance(value, list):
                return value
    raise ValueError("MemPalace recall payload has no result list")


def _to_hit(
    item: Mapping[str, Any],
    request: Mapping[str, Any],
    raw_outer: Any,
    outer: Mapping[str, Any],
    inner_text: str,
    inner: Any,
    index: int,
) -> RecallHit:
    if not isinstance(item, Mapping):
        raise TypeError(f"MemPalace result {index} must be an object")
    content = item.get("content", item.get("text"))
    if not isinstance(content, str):
        raise TypeError(f"MemPalace result {index} has no string content")
    provider_id = item.get("drawer_id", item.get("id", item.get("memory_id")))
    native_score = {
        key: item[key]
        for key in (
            "similarity",
            "distance",
            "effective_distance",
            "bm25_score",
            "closet_boost",
            "matched_via",
        )
        if key in item
    }
    source_provenance = {
        key: item[key]
        for key in (
            "drawer_id",
            "wing",
            "room",
            "source_file",
            "source_path",
            "created_at",
            "authored_at",
        )
        if key in item
    }
    return RecallHit(
        provider="mempalace",
        provider_id=None if provider_id is None else str(provider_id),
        content=content,
        native_score=native_score,
        provenance={
            "provider": "mempalace",
            "rank": index + 1,
            **source_provenance,
            "request": deepcopy(dict(request)),
            "raw_outer_response": deepcopy(raw_outer),
            "item": deepcopy(dict(item)),
            "inner_text": inner_text,
            "inner_payload": deepcopy(inner),
            "outer_response": deepcopy(dict(outer)),
        },
    )
