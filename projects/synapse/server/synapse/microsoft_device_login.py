"""Microsoft personal-account device-login orchestration.

This module owns the server-side transaction state and deliberately exposes no
MSAL device codes or OAuth tokens.  Concrete MSAL, Graph HTTP, and token-vault
adapters are supplied by the application composition root.
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Protocol

from synapse.tenancy import AccountStore

CONSUMERS_AUTHORITY: Final = "https://login.microsoftonline.com/consumers"
DELEGATED_SCOPES: Final = ("User.Read", "Files.ReadWrite", "Mail.Read", "offline_access")
_REQUIRED_ACCESS_TOKEN_SCOPES: Final = frozenset(
    {"User.Read", "Files.ReadWrite", "Mail.Read"}
)
_PENDING_ERRORS: Final = frozenset({"authorization_pending", "slow_down"})


class DeviceLoginError(RuntimeError):
    """A deliberately redacted device-login failure."""


class PublicClient(Protocol):
    """Minimal public-client operations needed by the orchestrator."""

    authority: str

    def initiate_device_flow(self, *, scopes: tuple[str, ...]) -> Mapping[str, Any]: ...

    def acquire_token_by_device_flow(self, flow: dict[str, object]) -> Mapping[str, Any]: ...

    def export_token_cache(self) -> bytes: ...


class GraphIdentityTransport(Protocol):
    """Transport dedicated to resolving the signed-in Graph identity."""

    def get_me(self, access_token: str) -> Mapping[str, Any]: ...


class UserTokenVault(Protocol):
    """Persistence boundary for an already-resolved user's token cache."""

    def save(self, user_id: str, token_cache: bytes) -> None: ...


@dataclass(frozen=True, slots=True)
class DeviceLoginStart:
    transaction_id: str
    user_code: str
    verification_uri: str
    expires_in: int
    interval: int


@dataclass(frozen=True, slots=True)
class DeviceLoginStatus:
    status: str
    user_id: str | None = None


@dataclass(slots=True)
class _Transaction:
    flow: dict[str, object]
    expires_at: float


class DeviceLoginOrchestrator:
    """One-time, in-memory coordinator for Microsoft consumer device login."""

    def __init__(
        self,
        client: PublicClient,
        graph: GraphIdentityTransport,
        accounts: AccountStore,
        token_vault: UserTokenVault,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if client.authority != CONSUMERS_AUTHORITY:
            raise ValueError("public client must use the Microsoft consumers authority")
        self._client = client
        self._graph = graph
        self._accounts = accounts
        self._token_vault = token_vault
        self._clock = clock
        self._transactions: dict[str, _Transaction] = {}

    def start(self) -> DeviceLoginStart:
        try:
            raw_flow = self._client.initiate_device_flow(scopes=DELEGATED_SCOPES)
        except Exception:  # noqa: BLE001 - redact untrusted adapter failures at boundary
            raise DeviceLoginError("could not start device login") from None
        flow = dict(raw_flow) if isinstance(raw_flow, Mapping) else {}
        try:
            device_code = _required_text(flow, "device_code")
            user_code = _required_text(flow, "user_code")
            verification_uri = _required_text(flow, "verification_uri")
            expires_in = _required_positive_int(flow, "expires_in")
            interval = _required_positive_int(flow, "interval")
        except (TypeError, ValueError) as exc:
            raise DeviceLoginError("invalid device login response") from exc

        # Ensure the secret is genuinely present in private state, without ever
        # copying it into the public result.
        flow["device_code"] = device_code
        transaction_id = self._new_transaction_id()
        self._transactions[transaction_id] = _Transaction(
            flow=flow,
            expires_at=self._clock() + expires_in,
        )
        return DeviceLoginStart(
            transaction_id=transaction_id,
            user_code=user_code,
            verification_uri=verification_uri,
            expires_in=expires_in,
            interval=interval,
        )

    def poll(self, transaction_id: str) -> DeviceLoginStatus:
        transaction = self._transactions.get(transaction_id)
        if transaction is None:
            raise DeviceLoginError("unknown or already used login transaction")
        if self._clock() >= transaction.expires_at:
            self._transactions.pop(transaction_id, None)
            raise DeviceLoginError("login transaction expired")

        try:
            raw_result = self._client.acquire_token_by_device_flow(dict(transaction.flow))
        except Exception:  # noqa: BLE001 - redact untrusted adapter failures at boundary
            self._transactions.pop(transaction_id, None)
            raise DeviceLoginError("device login polling failed") from None
        result = dict(raw_result) if isinstance(raw_result, Mapping) else {}
        error = result.get("error")
        if error in _PENDING_ERRORS:
            return DeviceLoginStatus(status="pending")

        # Every non-pending provider result is terminal. Consume before further
        # processing so identity, scope, or vault failures cannot be replayed.
        self._transactions.pop(transaction_id, None)
        if error is not None:
            raise DeviceLoginError("device login failed")

        access_token = result.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise DeviceLoginError("device login failed")
        if not _has_required_scopes(result.get("scope")):
            raise DeviceLoginError("token is missing required delegated scopes")

        try:
            identity = self._graph.get_me(access_token)
        except Exception:  # noqa: BLE001 - redact untrusted adapter failures at boundary
            raise DeviceLoginError("Graph identity request failed") from None
        if not isinstance(identity, Mapping):
            raise DeviceLoginError("Graph identity response is invalid")
        graph_id = identity.get("id")
        if not isinstance(graph_id, str) or not graph_id:
            raise DeviceLoginError("Graph identity is missing immutable id")

        email = _optional_text(identity.get("mail"))
        if email is None:
            email = _optional_text(identity.get("userPrincipalName"))
        display_name = _optional_text(identity.get("displayName"))
        account = self._accounts.upsert_user(
            provider="microsoft",
            provider_subject=graph_id,
            email=email,
            display_name=display_name,
        )
        try:
            token_cache = self._client.export_token_cache()
        except Exception:  # noqa: BLE001 - redact untrusted adapter failures at boundary
            raise DeviceLoginError("token cache export failed") from None
        if not isinstance(token_cache, bytes) or not token_cache:
            raise DeviceLoginError("token cache is unavailable")
        try:
            self._token_vault.save(account.user_id, token_cache)
        except Exception:  # noqa: BLE001 - redact untrusted adapter failures at boundary
            raise DeviceLoginError("token cache persistence failed") from None
        return DeviceLoginStatus(status="complete", user_id=account.user_id)

    def _new_transaction_id(self) -> str:
        while True:
            candidate = secrets.token_urlsafe(32)
            if candidate not in self._transactions:
                return candidate


def _required_text(payload: Mapping[str, object], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{key} must be a non-empty string")
    return value


def _required_positive_int(payload: Mapping[str, object], key: str) -> int:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{key} must be a positive integer")
    return value


def _optional_text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _has_required_scopes(value: object) -> bool:
    if not isinstance(value, str):
        return False
    # offline_access requests a refresh token but is not returned as an access-token scope.
    return _REQUIRED_ACCESS_TOKEN_SCOPES.issubset(value.split())


__all__ = [
    "CONSUMERS_AUTHORITY",
    "DELEGATED_SCOPES",
    "DeviceLoginError",
    "DeviceLoginOrchestrator",
    "DeviceLoginStart",
    "DeviceLoginStatus",
    "GraphIdentityTransport",
    "PublicClient",
    "UserTokenVault",
]
