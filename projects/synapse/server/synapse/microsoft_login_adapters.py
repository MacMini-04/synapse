"""Concrete, security-bounded adapters for Microsoft personal-account login."""

from __future__ import annotations

import base64
import binascii
import importlib
import json
import subprocess
from collections.abc import Mapping
from typing import Any, Final
from urllib.request import HTTPRedirectHandler, Request, build_opener

from synapse.microsoft_device_login import CONSUMERS_AUTHORITY


class MSALPublicClientAdapter:
    """MSAL public-client wrapper with a serializable in-memory token cache."""

    authority: Final = CONSUMERS_AUTHORITY

    def __init__(self, client_id: str, *, _msal_module: Any | None = None) -> None:
        if not isinstance(client_id, str) or not client_id.strip():
            raise ValueError("client_id must be a non-empty string")
        msal = _msal_module if _msal_module is not None else importlib.import_module("msal")
        self._cache = msal.SerializableTokenCache()
        self._application = msal.PublicClientApplication(
            client_id,
            authority=self.authority,
            token_cache=self._cache,
        )

    def initiate_device_flow(self, *, scopes: tuple[str, ...]) -> Mapping[str, Any]:
        return self._application.initiate_device_flow(scopes=list(scopes))

    def acquire_token_by_device_flow(self, flow: dict[str, object]) -> Mapping[str, Any]:
        return self._application.acquire_token_by_device_flow(flow)

    def export_token_cache(self) -> bytes:
        return self._cache.serialize().encode("utf-8")


_GRAPH_ME_URL: Final = "https://graph.microsoft.com/v1.0/me"
_MAX_HTTP_TIMEOUT_SECONDS: Final = 30.0
_MAX_GRAPH_RESPONSE_BYTES: Final = 1024 * 1024


class GraphMeError(RuntimeError):
    """A deliberately redacted Microsoft Graph transport failure."""


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GraphMeTransport:
    """Small HTTP transport dedicated to the fixed Microsoft Graph ``/me`` endpoint."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 10.0,
        max_response_bytes: int = 64 * 1024,
        _opener: Any | None = None,
    ) -> None:
        if not isinstance(timeout_seconds, (int, float)) or not (
            0 < timeout_seconds <= _MAX_HTTP_TIMEOUT_SECONDS
        ):
            raise ValueError("timeout_seconds must be greater than zero and at most 30")
        if (
            isinstance(max_response_bytes, bool)
            or not isinstance(max_response_bytes, int)
            or not (0 < max_response_bytes <= _MAX_GRAPH_RESPONSE_BYTES)
        ):
            raise ValueError("max_response_bytes must be between 1 and 1048576")
        self._timeout_seconds = float(timeout_seconds)
        self._max_response_bytes = max_response_bytes
        self._opener = _opener if _opener is not None else build_opener(_NoRedirectHandler())

    def get_me(self, access_token: str) -> Mapping[str, Any]:
        if not isinstance(access_token, str) or not access_token:
            raise ValueError("access_token must be a non-empty string")
        request = Request(
            _GRAPH_ME_URL,
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
            method="GET",
        )
        try:
            with self._opener.open(request, timeout=self._timeout_seconds) as response:
                if response.geturl() != _GRAPH_ME_URL or response.status != 200:
                    raise GraphMeError("Graph request failed")
                body = response.read(self._max_response_bytes + 1)
        except GraphMeError:
            raise
        except Exception:  # noqa: BLE001 - redact network failures and token-bearing URLs
            raise GraphMeError("Graph request failed") from None
        if len(body) > self._max_response_bytes:
            raise GraphMeError("Graph response is too large")
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise GraphMeError("Graph response is invalid") from None
        if not isinstance(payload, dict):
            raise GraphMeError("Graph response is invalid")
        return payload


_KEYCHAIN_SERVICE: Final = "com.synapse.microsoft-msal-token-cache"
_KEYCHAIN_TIMEOUT_SECONDS: Final = 10.0
_KEYCHAIN_NOT_FOUND_STATUS: Final = 44


class KeychainTokenVaultError(RuntimeError):
    """A deliberately redacted macOS Keychain operation failure."""


class MacOSKeychainTokenVault:
    """Persist serialized MSAL caches in per-user macOS Keychain entries."""

    def __init__(self, *, _run: Any = subprocess.run) -> None:
        self._run = _run

    def save(self, user_id: str, token_cache: bytes) -> None:
        account = _keychain_account(user_id)
        if not isinstance(token_cache, bytes) or not token_cache:
            raise ValueError("token_cache must be non-empty bytes")
        encoded = base64.b64encode(token_cache).decode("ascii")
        result = self._security(
            [
                "security",
                "add-generic-password",
                "-U",
                "-s",
                _KEYCHAIN_SERVICE,
                "-a",
                account,
                "-w",
                encoded,
            ],
            operation="save",
        )
        if result.returncode != 0:
            raise KeychainTokenVaultError("Keychain token cache save failed")

    def load(self, user_id: str) -> bytes | None:
        account = _keychain_account(user_id)
        result = self._security(
            [
                "security",
                "find-generic-password",
                "-s",
                _KEYCHAIN_SERVICE,
                "-a",
                account,
                "-w",
            ],
            operation="load",
        )
        if result.returncode == _KEYCHAIN_NOT_FOUND_STATUS:
            return None
        if result.returncode != 0:
            raise KeychainTokenVaultError("Keychain token cache load failed")
        try:
            return base64.b64decode(result.stdout.strip(), validate=True)
        except (binascii.Error, ValueError, AttributeError):
            raise KeychainTokenVaultError("Keychain token cache load failed") from None

    def delete(self, user_id: str) -> None:
        account = _keychain_account(user_id)
        result = self._security(
            [
                "security",
                "delete-generic-password",
                "-s",
                _KEYCHAIN_SERVICE,
                "-a",
                account,
            ],
            operation="delete",
        )
        if result.returncode not in (0, _KEYCHAIN_NOT_FOUND_STATUS):
            raise KeychainTokenVaultError("Keychain token cache delete failed")

    def _security(self, argv: list[str], *, operation: str) -> Any:
        try:
            return self._run(
                argv,
                capture_output=True,
                text=True,
                timeout=_KEYCHAIN_TIMEOUT_SECONDS,
                check=False,
                shell=False,
            )
        except Exception:  # noqa: BLE001 - redact argv and subprocess output at boundary
            raise KeychainTokenVaultError(f"Keychain token cache {operation} failed") from None


def _keychain_account(user_id: str) -> str:
    if not isinstance(user_id, str) or not user_id or "\x00" in user_id:
        raise ValueError("user_id must be a non-empty string without NUL bytes")
    return user_id


__all__ = [
    "GraphMeError",
    "GraphMeTransport",
    "KeychainTokenVaultError",
    "MSALPublicClientAdapter",
    "MacOSKeychainTokenVault",
]
