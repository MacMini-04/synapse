"""Authenticated desktop account API, isolated from knowledge API-key auth."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, Protocol

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from synapse.knowledge_products import KnowledgeProduct, KnowledgeProductStore
from synapse.microsoft_device_login import DeviceLoginError, DeviceLoginStart, DeviceLoginStatus
from synapse.tenancy import AccountStore, UserAccount
from synapse.user_sessions import SessionPrincipal, SessionStore


class RateLimiter(Protocol):
    """Injected admission control for unauthenticated device-login traffic."""

    def allow(self, operation: str, key: str) -> bool: ...


class DeviceLoginService(Protocol):
    def start(self) -> DeviceLoginStart: ...

    def poll(self, transaction_id: str) -> DeviceLoginStatus: ...


class EmptyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateApiKeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str | None = Field(default=None, max_length=100)
    scopes: list[str] = Field(min_length=1, max_length=7)


class CreateKnowledgeProductRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request: str = Field(min_length=1, max_length=10_000)
    source_selectors: dict[str, Any]
    desired_views: list[Any] = Field(max_length=100)
    update_cadence: str = Field(min_length=1, max_length=100)
    citation_policy: str = Field(min_length=1, max_length=100)


class UpdateKnowledgeProductRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request: str | None = Field(default=None, min_length=1, max_length=10_000)
    source_selectors: dict[str, Any] | None = None
    desired_views: list[Any] | None = Field(default=None, max_length=100)
    update_cadence: str | None = Field(default=None, min_length=1, max_length=100)
    citation_policy: str | None = Field(default=None, min_length=1, max_length=100)


def create_desktop_api_app(
    *,
    accounts: AccountStore,
    sessions: SessionStore,
    device_login: DeviceLoginService,
    knowledge_products: KnowledgeProductStore,
    limiter: RateLimiter,
    server_url: str,
    openai_knowledge_app: FastAPI | None = None,
) -> FastAPI:
    """Build the session-authenticated desktop API with injected stateful services."""

    app = FastAPI(title="Synapse Desktop API", version="1.0")
    issued_transactions: set[str] = set()

    @app.middleware("http")
    async def reject_user_identity_input(request: Request, call_next):
        if "user_id" in request.query_params:
            return _error(400, "invalid_request", "Request validation failed.")
        return await call_next(request)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, _exc: RequestValidationError):
        return _error(400, "invalid_request", "Request validation failed.")

    @app.post("/api/account/microsoft/device-login")
    async def start_device_login(request: Request, _body: EmptyRequest | None = None):
        if request.query_params:
            return _error(400, "invalid_request", "Request validation failed.")
        client = request.client.host if request.client is not None else "unknown"
        if not limiter.allow("microsoft_device_start", client):
            return _error(429, "rate_limited", "Too many login requests.")
        try:
            started = device_login.start()
        except DeviceLoginError:
            return _error(502, "login_unavailable", "Microsoft login is unavailable.")
        return asdict(started)

    @app.get("/api/account/microsoft/device-login/{transaction_id}")
    async def poll_device_login(request: Request, transaction_id: str):
        if request.query_params:
            return _error(400, "invalid_request", "Request validation failed.")
        if not limiter.allow("microsoft_device_poll", transaction_id):
            return _error(429, "rate_limited", "Too many login requests.")
        if transaction_id in issued_transactions:
            return _error(
                409,
                "login_transaction_used",
                "Login transaction is no longer available.",
            )
        try:
            status = device_login.poll(transaction_id)
        except DeviceLoginError:
            return _error(
                409,
                "login_transaction_unavailable",
                "Login transaction is no longer available.",
            )
        if status.status == "pending":
            return {"status": "pending"}
        if status.status != "complete" or not status.user_id:
            return _error(502, "login_failed", "Microsoft login failed.")
        account = accounts.get_user(status.user_id)
        if account is None:
            return _error(502, "login_failed", "Microsoft login failed.")
        generated = sessions.login(account.user_id)
        issued_transactions.add(transaction_id)
        return {
            "status": "complete",
            "session_token": generated.token,
            "account": _safe_account(account),
        }

    @app.get("/api/account/connection")
    async def account_connection(request: Request):
        principal = _authenticate(request, sessions, "account.read")
        if principal is None:
            return _auth_error()
        return {
            "server_url": server_url,
            "microsoft": {
                "status": "connected",
                "display_name": principal.account.display_name,
                "email": principal.account.email,
                "error": None,
            },
        }

    @app.post("/api/account/logout", status_code=204)
    async def logout(request: Request):
        principal = _authenticate(request, sessions, "session.revoke")
        if principal is None:
            return _auth_error()
        sessions.revoke(principal.account.user_id, principal.session_id)
        return Response(status_code=204)

    @app.get("/api/account/api-keys")
    async def list_api_keys(request: Request):
        principal = _authenticate(request, sessions, "account.manage")
        if principal is None:
            return _auth_error()
        return [asdict(summary) for summary in accounts.list_api_keys(principal.account.user_id)]

    @app.post("/api/account/api-keys", status_code=201)
    async def create_api_key(request: Request, body: CreateApiKeyRequest):
        principal = _authenticate(request, sessions, "account.manage")
        if principal is None:
            return _auth_error()
        try:
            generated = accounts.create_api_key(
                principal.account.user_id, body.label, scopes=body.scopes
            )
        except ValueError:
            return _error(400, "invalid_request", "API key scopes are invalid.")
        return asdict(generated)

    @app.delete("/api/account/api-keys/{key_id}", status_code=204)
    async def revoke_api_key(request: Request, key_id: str):
        principal = _authenticate(request, sessions, "account.manage")
        if principal is None:
            return _auth_error()
        if not accounts.revoke_api_key(principal.account.user_id, key_id):
            return _error(404, "not_found", "API key not found.")
        return Response(status_code=204)

    @app.get("/api/knowledge-products")
    async def list_knowledge_products(request: Request):
        principal = _authenticate(request, sessions, "account.read")
        if principal is None:
            return _auth_error()
        return [
            _safe_product(product)
            for product in knowledge_products.list(principal.account.user_id)
        ]

    @app.post("/api/knowledge-products", status_code=201)
    async def create_knowledge_product(
        request: Request, body: CreateKnowledgeProductRequest
    ):
        principal = _authenticate(request, sessions, "account.manage")
        if principal is None:
            return _auth_error()
        try:
            product = knowledge_products.create(
                principal.account.user_id,
                request=body.request,
                source_selectors=body.source_selectors,
                desired_views=body.desired_views,
                update_cadence=body.update_cadence,
                citation_policy=body.citation_policy,
            )
        except (TypeError, ValueError):
            return _error(400, "invalid_request", "Knowledge product is invalid.")
        return _safe_product(product)

    @app.patch("/api/knowledge-products/{product_id}")
    async def update_knowledge_product(
        request: Request, product_id: str, body: UpdateKnowledgeProductRequest
    ):
        principal = _authenticate(request, sessions, "account.manage")
        if principal is None:
            return _auth_error()
        try:
            product = knowledge_products.update(
                principal.account.user_id,
                product_id,
                **body.model_dump(),
            )
        except KeyError:
            return _error(404, "not_found", "Knowledge product not found.")
        except (TypeError, ValueError):
            return _error(400, "invalid_request", "Knowledge product is invalid.")
        except RuntimeError:
            return _error(409, "conflict", "Knowledge product changed concurrently.")
        return _safe_product(product)

    @app.post("/api/knowledge-products/{product_id}/cancel")
    async def cancel_knowledge_product(request: Request, product_id: str):
        principal = _authenticate(request, sessions, "account.manage")
        if principal is None:
            return _auth_error()
        try:
            product = knowledge_products.cancel(principal.account.user_id, product_id)
        except KeyError:
            return _error(404, "not_found", "Knowledge product not found.")
        except RuntimeError:
            return _error(409, "conflict", "Knowledge product changed concurrently.")
        return _safe_product(product)

    if openai_knowledge_app is not None:
        # Mount last so the catch-all sub-application cannot shadow the desktop
        # routes, and keep its independent syn_api authentication boundary intact.
        app.mount("/", openai_knowledge_app)
    return app


def _authenticate(
    request: Request, sessions: SessionStore, required_scope: str
) -> SessionPrincipal | None:
    authorization = request.headers.get("authorization", "")
    scheme, separator, token = authorization.partition(" ")
    if not separator or scheme.lower() != "bearer" or not token or token != token.strip():
        return None
    return sessions.authenticate(token, required_scope=required_scope)


def _safe_account(account: UserAccount) -> dict[str, str | None]:
    return {
        "user_id": account.user_id,
        "provider": account.provider,
        "email": account.email,
        "display_name": account.display_name,
    }


def _safe_product(product: KnowledgeProduct) -> dict[str, Any]:
    payload = asdict(product)
    payload.pop("owner_user_id")
    return payload


def _auth_error() -> JSONResponse:
    return _error(
        401,
        "invalid_session",
        "A valid desktop session is required.",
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


__all__ = ["RateLimiter", "create_desktop_api_app"]
