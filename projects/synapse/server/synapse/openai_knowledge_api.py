"""Minimal OpenAI-compatible HTTP facade for read-only, per-user knowledge retrieval."""

from __future__ import annotations

import inspect
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .tenancy import AccountStore, UserAccount

MODEL_ID = "synapse-knowledge"


@dataclass(frozen=True, slots=True)
class KnowledgeCitation:
    """A source returned by a read-only knowledge provider."""

    provider: str
    source_id: str | None = None
    title: str | None = None
    uri: str | None = None
    excerpt: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class KnowledgeResult:
    """Provider-neutral answer and sources for one authenticated user's query."""

    answer: str
    citations: tuple[KnowledgeCitation, ...] = ()


class UserKnowledgeService(Protocol):
    """Injected read-only retrieval boundary; implementations must honor ``user_id``."""

    def retrieve(self, *, user_id: str, query: str) -> KnowledgeResult: ...


def create_openai_knowledge_app(
    accounts: AccountStore,
    knowledge_service: UserKnowledgeService,
) -> FastAPI:
    """Build an isolated API whose user scope comes only from the bearer credential."""

    app = FastAPI(title="Synapse Knowledge API", version="1.0")

    @app.get("/v1/models")
    async def models(request: Request):
        account = _authenticate(request, accounts)
        if account is None:
            return _auth_error()
        return {
            "object": "list",
            "data": [
                {
                    "id": MODEL_ID,
                    "object": "model",
                    "created": 0,
                    "owned_by": "synapse",
                }
            ],
        }

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        account = _authenticate(request, accounts)
        if account is None:
            return _auth_error()

        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - malformed JSON is a client boundary
            return _error(400, "Invalid JSON body.", "invalid_request_error", code="invalid_json")
        validation_error = _validate_request(body)
        if validation_error is not None:
            return validation_error
        if body["model"] != MODEL_ID:
            return _error(
                404,
                f"The model '{body['model']}' does not exist.",
                "invalid_request_error",
                param="model",
                code="model_not_found",
            )
        if body.get("stream") is True:
            return _error(
                400,
                "Streaming is not supported for synapse-knowledge.",
                "invalid_request_error",
                param="stream",
                code="unsupported_value",
            )

        query = _latest_user_query(body["messages"])
        if query is None:
            return _error(
                400,
                "messages must contain a non-empty user message.",
                "invalid_request_error",
                param="messages",
                code="invalid_value",
            )

        try:
            result = knowledge_service.retrieve(user_id=account.user_id, query=query)
            if inspect.isawaitable(result):
                result = await result
            if not isinstance(result, KnowledgeResult):
                raise TypeError("knowledge service returned an invalid result")
        except Exception:  # noqa: BLE001 - do not expose provider internals
            return _error(
                502,
                "The knowledge provider failed to complete the request.",
                "server_error",
                code="provider_error",
            )

        content, citations = _render_result(result)
        prompt_tokens = _token_count(query)
        completion_tokens = _token_count(content)
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": MODEL_ID,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
            "citations": citations,
        }

    return app


def _authenticate(request: Request, accounts: AccountStore) -> UserAccount | None:
    authorization = request.headers.get("authorization", "")
    scheme, separator, token = authorization.partition(" ")
    if not separator or scheme.lower() != "bearer" or not token or token != token.strip():
        return None
    principal = accounts.authenticate_api_key(token, required_scope="knowledge.read")
    return principal.account if principal is not None else None


def _auth_error() -> JSONResponse:
    return _error(
        401,
        "Incorrect API key provided.",
        "invalid_request_error",
        code="invalid_api_key",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _error(
    status_code: int,
    message: str,
    error_type: str,
    *,
    param: str | None = None,
    code: str | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        headers=headers,
        content={
            "error": {
                "message": message,
                "type": error_type,
                "param": param,
                "code": code,
            }
        },
    )


def _validate_request(body: Any) -> JSONResponse | None:
    if not isinstance(body, dict):
        return _error(400, "Request body must be an object.", "invalid_request_error")
    model = body.get("model")
    if not isinstance(model, str) or not model:
        return _error(
            400,
            "model must be a non-empty string.",
            "invalid_request_error",
            param="model",
            code="invalid_value",
        )
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return _error(
            400,
            "messages must be a non-empty array.",
            "invalid_request_error",
            param="messages",
            code="invalid_value",
        )
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            return _error(
                400,
                f"messages.{index} must be an object.",
                "invalid_request_error",
                param=f"messages.{index}",
                code="invalid_value",
            )
        if not isinstance(message.get("role"), str) or not isinstance(
            message.get("content"), str
        ):
            return _error(
                400,
                f"messages.{index} must have string role and content fields.",
                "invalid_request_error",
                param=f"messages.{index}",
                code="invalid_value",
            )
    if "temperature" in body:
        temperature = body["temperature"]
        if (
            not isinstance(temperature, (int, float))
            or isinstance(temperature, bool)
            or not 0 <= temperature <= 2
        ):
            return _error(
                400,
                "temperature must be a number between 0 and 2.",
                "invalid_request_error",
                param="temperature",
                code="invalid_value",
            )
    if "max_tokens" in body:
        max_tokens = body["max_tokens"]
        if (
            not isinstance(max_tokens, int)
            or isinstance(max_tokens, bool)
            or max_tokens < 1
        ):
            return _error(
                400,
                "max_tokens must be a positive integer.",
                "invalid_request_error",
                param="max_tokens",
                code="invalid_value",
            )
    if "stream" in body and not isinstance(body["stream"], bool):
        return _error(
            400,
            "stream must be a boolean.",
            "invalid_request_error",
            param="stream",
            code="invalid_type",
        )
    return None


def _latest_user_query(messages: list[dict[str, str]]) -> str | None:
    for message in reversed(messages):
        if message["role"] == "user" and message["content"].strip():
            return message["content"].strip()
    return None


def _render_result(result: KnowledgeResult) -> tuple[str, list[dict[str, Any]]]:
    rendered_citations: list[dict[str, Any]] = []
    source_lines: list[str] = []
    for index, citation in enumerate(result.citations, start=1):
        marker = f"[{index}]"
        label = citation.title or citation.source_id or citation.provider
        location = f" — {citation.uri}" if citation.uri else ""
        source_lines.append(f"{marker} {label}{location}")
        rendered_citations.append(
            {
                "marker": marker,
                "provider": citation.provider,
                "source_id": citation.source_id,
                "title": citation.title,
                "uri": citation.uri,
                "excerpt": citation.excerpt,
                "metadata": citation.metadata,
            }
        )
    content = result.answer
    if source_lines:
        content = f"{content}\n\nSources:\n" + "\n".join(source_lines)
    return content, rendered_citations


def _token_count(text: str) -> int:
    """Return a stable estimate; retrieval does not invoke a tokenizer or generator."""

    return len(text.split())
