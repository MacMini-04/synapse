"""Authenticated, read-only raw evidence search for external researcher profiles."""

from __future__ import annotations

import inspect
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from .a2a_knowledge_agent import AuthenticatedUserContext
from .knowledge_runtime import KnowledgeRuntime, SynapseRecallBackend, _stable_source_id
from .mempalace_recall import ProviderRecallResult, RecallHit
from .tenancy import AccountStore, ApiPrincipal

_SAFE_METADATA_KEYS = frozenset(
    {
        "authored_at",
        "filename",
        "mime_type",
        "modified_at",
        "received_at",
        "sender",
        "size_bytes",
    }
)
_FORBIDDEN_SOURCE_KINDS = frozenset({"mempalace", "wiki"})
_ALLOWED_SOURCE_KINDS = frozenset({"file", "indexed_file", "onedrive", "outlook", "sharepoint"})
_ALLOWED_SOURCE_PROVIDERS = frozenset({"file", "onedrive", "outlook", "sharepoint", "synapse"})
_SAFE_URI_SCHEMES = frozenset({"file", "https", "ms-outlook", "onedrive", "outlook"})


@dataclass(frozen=True, slots=True)
class EvidenceSearchLimits:
    max_query_chars: int = 4_096
    default_limit: int = 8
    max_limit: int = 20
    max_content_chars: int = 4_000
    max_excerpt_chars: int = 600
    max_body_bytes: int = 16_384


@dataclass(frozen=True, slots=True)
class EvidenceHit:
    source_id: str
    content: str
    excerpt: str
    title: str | None
    uri: str | None
    provider: str
    source_kind: str
    metadata: dict[str, str | int | float | bool | None]


class EvidenceSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=4_096)
    limit: StrictInt | None = Field(default=None, ge=1, le=20)


class EvidenceSearchBackendError(RuntimeError):
    """Provider-detail-free evidence retrieval failure."""


class EvidenceSearchService:
    """Return source records only; generation belongs to the calling profile."""

    def __init__(
        self,
        backend: SynapseRecallBackend,
        *,
        limits: EvidenceSearchLimits | None = None,
    ) -> None:
        self._backend = backend
        self._limits = limits or EvidenceSearchLimits()

    def search(
        self, *, user: AuthenticatedUserContext, query: str, limit: int | None = None
    ) -> tuple[EvidenceHit, ...]:
        normalized_query = query.strip()
        if not normalized_query or len(normalized_query) > self._limits.max_query_chars:
            raise ValueError("invalid evidence query")
        requested_limit = self._limits.default_limit if limit is None else limit
        if (
            isinstance(requested_limit, bool)
            or not isinstance(requested_limit, int)
            or not 1 <= requested_limit <= self._limits.max_limit
        ):
            raise ValueError("invalid evidence limit")
        try:
            raw = self._backend.recall(
                user=user, query=normalized_query, limit=requested_limit
            )
            if inspect.isawaitable(raw):
                raise TypeError("asynchronous evidence backends are not supported")
            hits = self._provider_hits(raw)
            evidence: list[EvidenceHit] = []
            for raw_hit in hits:
                hit = KnowledgeRuntime._normalize_synapse_hit(raw_hit)
                rendered = self._render_hit(hit, user.user_id)
                if rendered is not None:
                    evidence.append(rendered)
                if len(evidence) >= requested_limit:
                    break
        except Exception:  # noqa: BLE001 - provider details never cross this boundary
            raise EvidenceSearchBackendError("evidence backend failed") from None
        return tuple(evidence)

    @staticmethod
    def _provider_hits(
        raw: Sequence[Any] | ProviderRecallResult,
    ) -> Sequence[Any]:
        if isinstance(raw, ProviderRecallResult):
            if raw.provider != "synapse":
                raise TypeError("invalid evidence provider")
            if raw.failure is not None:
                raise RuntimeError("evidence provider failed")
            return raw.hits
        if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
            raise TypeError("invalid evidence results")
        return raw

    def _render_hit(self, hit: RecallHit, user_id: str) -> EvidenceHit | None:
        provenance = hit.provenance if isinstance(hit.provenance, Mapping) else {}
        raw_metadata = provenance.get("metadata")
        metadata = raw_metadata if isinstance(raw_metadata, Mapping) else {}
        owner_user_id = metadata.get("owner_user_id")
        if owner_user_id is not None and owner_user_id != user_id:
            return None
        source_kind_value = metadata.get("kind", provenance.get("kind", "file"))
        source_kind = source_kind_value.lower() if isinstance(source_kind_value, str) else "file"
        if source_kind in _FORBIDDEN_SOURCE_KINDS:
            return None
        if source_kind not in _ALLOWED_SOURCE_KINDS:
            source_kind = "file"
        provider_value = metadata.get("source_provider", hit.provider)
        provider = provider_value.lower() if isinstance(provider_value, str) else hit.provider
        if provider not in _ALLOWED_SOURCE_PROVIDERS:
            provider = hit.provider
        uri = _safe_uri(provenance.get("uri"))
        title_value = provenance.get("title")
        title = title_value[:500] if isinstance(title_value, str) and title_value else None
        safe_metadata = {
            key: value
            for key, value in metadata.items()
            if key in _SAFE_METADATA_KEYS
            and (isinstance(value, (str, int, float, bool)) or value is None)
        }
        content = hit.content[: self._limits.max_content_chars]
        return EvidenceHit(
            source_id=_stable_source_id(hit),
            content=content,
            excerpt=content[: self._limits.max_excerpt_chars],
            title=title,
            uri=uri,
            provider=provider,
            source_kind=source_kind,
            metadata=safe_metadata,
        )


def _strict_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    parsed: dict[str, Any] = {}
    for key, value in pairs:
        if key in parsed:
            raise ValueError("duplicate JSON key")
        parsed[key] = value
    return parsed


def create_evidence_search_app(
    accounts: AccountStore,
    backend: SynapseRecallBackend,
    *,
    limits: EvidenceSearchLimits | None = None,
) -> FastAPI:
    """Build the dedicated raw-evidence API with API-key-derived tenancy."""

    configured_limits = limits or EvidenceSearchLimits()
    service = EvidenceSearchService(backend, limits=configured_limits)
    app = FastAPI(title="Synapse Evidence Search API", version="1.0")

    @app.middleware("http")
    async def enforce_request_boundary(request: Request, call_next):
        if request.query_params or any(
            name in request.headers for name in ("x-user", "x-user-id")
        ):
            return _error(400, "invalid_request", "Request validation failed.")
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                if int(content_length) > configured_limits.max_body_bytes:
                    return _error(413, "request_too_large", "Request body is too large.")
            except ValueError:
                return _error(400, "invalid_request", "Request validation failed.")
        raw_body = await request.body()
        if len(raw_body) > configured_limits.max_body_bytes:
            return _error(413, "request_too_large", "Request body is too large.")
        if raw_body:
            try:
                json.loads(raw_body, object_pairs_hook=_strict_json_object)
            except (TypeError, ValueError, json.JSONDecodeError):
                return _error(400, "invalid_request", "Request validation failed.")
        return await call_next(request)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, _exc: RequestValidationError):
        return _error(400, "invalid_request", "Request validation failed.")

    @app.post("/v1/evidence/search")
    async def search(request: Request, body: EvidenceSearchRequest):
        principal = _authenticate(request, accounts)
        if principal is None:
            return _auth_error()
        if "knowledge.search" not in principal.scopes:
            return _error(
                403,
                "insufficient_scope",
                "The API key lacks the evidence-search scope.",
            )
        try:
            hits = service.search(
                user=AuthenticatedUserContext(
                    principal.account.user_id, principal.account.provider
                ),
                query=body.query,
                limit=body.limit,
            )
        except (TypeError, ValueError):
            return _error(400, "invalid_request", "Request validation failed.")
        except Exception:  # noqa: BLE001 - redact provider failures at the API boundary
            return _error(502, "provider_error", "Evidence search is unavailable.")
        return {"hits": [_hit_payload(hit) for hit in hits]}

    return app


def _authenticate(request: Request, accounts: AccountStore) -> ApiPrincipal | None:
    authorization = request.headers.get("authorization", "")
    scheme, separator, token = authorization.partition(" ")
    if not separator or scheme.lower() != "bearer" or not token or token != token.strip():
        return None
    return accounts.authenticate_api_key(token)


def _safe_uri(value: Any) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 2_048:
        return None
    parsed = urlsplit(value)
    if parsed.scheme.lower() not in _SAFE_URI_SCHEMES or parsed.username or parsed.password:
        return None
    if parsed.scheme.lower() == "file" and parsed.hostname != "indexed":
        return None
    return value


def _hit_payload(hit: EvidenceHit) -> dict[str, Any]:
    return {
        "source_id": hit.source_id,
        "content": hit.content,
        "excerpt": hit.excerpt,
        "title": hit.title,
        "uri": hit.uri,
        "provider": hit.provider,
        "source_kind": hit.source_kind,
        "metadata": hit.metadata,
    }


def _auth_error() -> JSONResponse:
    return _error(
        401,
        "invalid_api_key",
        "A valid evidence-search API key is required.",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _error(
    status_code: int,
    code: str,
    message: str,
    *,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        headers=headers,
        content={"error": {"code": code, "message": message}},
    )


__all__ = [
    "EvidenceHit",
    "EvidenceSearchLimits",
    "EvidenceSearchService",
    "create_evidence_search_app",
]
