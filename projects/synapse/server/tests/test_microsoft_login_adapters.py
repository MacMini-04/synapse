"""Contract tests for concrete Microsoft login adapters (no live credentials)."""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from synapse.microsoft_device_login import CONSUMERS_AUTHORITY


class FakeSerializableTokenCache:
    def __init__(self) -> None:
        self.serialized = '{"AccessToken":{},"RefreshToken":{"secret":"refresh-secret"}}'

    def serialize(self) -> str:
        return self.serialized


class FakePublicClientApplication:
    def __init__(self, client_id, *, authority, token_cache) -> None:
        self.constructor = {
            "client_id": client_id,
            "authority": authority,
            "token_cache": token_cache,
        }
        self.started_scopes = None
        self.acquired_flow = None

    def initiate_device_flow(self, *, scopes):
        self.started_scopes = scopes
        return {"device_code": "device-secret"}

    def acquire_token_by_device_flow(self, flow):
        self.acquired_flow = flow
        return {"access_token": "access-secret"}


@pytest.fixture
def fake_msal():
    return SimpleNamespace(
        SerializableTokenCache=FakeSerializableTokenCache,
        PublicClientApplication=FakePublicClientApplication,
    )


def test_adapter_module_import_does_not_import_msal(monkeypatch):
    sys.modules.pop("synapse.microsoft_login_adapters", None)
    real_import_module = importlib.import_module

    def guarded_import(name, package=None):
        if name == "msal":
            raise AssertionError("msal imported while adapter module was imported")
        return real_import_module(name, package)

    monkeypatch.setattr(importlib, "import_module", guarded_import)
    importlib.import_module("synapse.microsoft_login_adapters")


def test_msal_public_client_uses_only_client_id_fixed_authority_and_serializable_cache(fake_msal):
    from synapse.microsoft_login_adapters import MSALPublicClientAdapter

    adapter = MSALPublicClientAdapter("public-client-id", _msal_module=fake_msal)

    assert adapter.authority == CONSUMERS_AUTHORITY
    assert adapter._application.constructor == {
        "client_id": "public-client-id",
        "authority": "https://login.microsoftonline.com/consumers",
        "token_cache": adapter._cache,
    }
    assert "secret" not in adapter._application.constructor


def test_msal_public_client_delegates_flows_and_exports_utf8_cache_bytes(fake_msal, caplog):
    from synapse.microsoft_login_adapters import MSALPublicClientAdapter

    adapter = MSALPublicClientAdapter("public-client-id", _msal_module=fake_msal)
    flow = adapter.initiate_device_flow(scopes=("User.Read", "offline_access"))
    result = adapter.acquire_token_by_device_flow(dict(flow))

    assert adapter._application.started_scopes == ["User.Read", "offline_access"]
    assert adapter._application.acquired_flow == flow
    assert result == {"access_token": "access-secret"}
    assert adapter.export_token_cache() == adapter._cache.serialized.encode("utf-8")
    assert "access-secret" not in caplog.text
    assert "refresh-secret" not in caplog.text


@pytest.mark.parametrize("client_id", ["", "   ", None])
def test_msal_public_client_rejects_missing_client_id_without_loading_dependency(client_id):
    from synapse.microsoft_login_adapters import MSALPublicClientAdapter

    with pytest.raises(ValueError, match="client_id"):
        MSALPublicClientAdapter(client_id)  # type: ignore[arg-type]


class FakeHTTPResponse:
    def __init__(
        self, body: bytes, *, status: int = 200, url: str = "https://graph.microsoft.com/v1.0/me"
    ) -> None:
        self._body = body
        self.status = status
        self._url = url
        self.read_size = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, size):
        self.read_size = size
        return self._body[:size]

    def geturl(self):
        return self._url


class FakeOpener:
    def __init__(self, response=None, error=None) -> None:
        self.response = response
        self.error = error
        self.calls = []

    def open(self, request, *, timeout):
        self.calls.append((request, timeout))
        if self.error is not None:
            raise self.error
        return self.response


def test_graph_me_uses_fixed_endpoint_bearer_header_timeout_and_bounded_read():
    from synapse.microsoft_login_adapters import GraphMeTransport

    response = FakeHTTPResponse(json.dumps({"id": "graph-id"}).encode())
    opener = FakeOpener(response)
    graph = GraphMeTransport(timeout_seconds=4.5, max_response_bytes=128, _opener=opener)

    assert graph.get_me("access-secret") == {"id": "graph-id"}
    request, timeout = opener.calls[0]
    assert request.full_url == "https://graph.microsoft.com/v1.0/me"
    assert request.get_method() == "GET"
    assert request.get_header("Authorization") == "Bearer access-secret"
    assert request.get_header("Accept") == "application/json"
    assert timeout == 4.5
    assert response.read_size == 129


def test_graph_me_rejects_redirects_even_from_injected_transport():
    from synapse.microsoft_login_adapters import GraphMeError, GraphMeTransport

    opener = FakeOpener(FakeHTTPResponse(b"{}", url="https://evil.example/token-capture"))

    with pytest.raises(GraphMeError, match="request failed") as caught:
        GraphMeTransport(_opener=opener).get_me("access-secret")

    assert "evil.example" not in str(caught.value)
    assert "access-secret" not in str(caught.value)


def test_graph_me_rejects_non_success_status_even_if_http_dependency_returns_it():
    from synapse.microsoft_login_adapters import GraphMeError, GraphMeTransport

    response = FakeHTTPResponse(b'{"id":"should-not-be-used"}', status=500)
    with pytest.raises(GraphMeError, match="request failed"):
        GraphMeTransport(_opener=FakeOpener(response)).get_me("access-secret")


def test_graph_me_rejects_oversized_or_invalid_json_responses():
    from synapse.microsoft_login_adapters import GraphMeError, GraphMeTransport

    oversized = FakeOpener(FakeHTTPResponse(b"x" * 17))
    with pytest.raises(GraphMeError, match="too large"):
        GraphMeTransport(max_response_bytes=16, _opener=oversized).get_me("access-secret")

    for body in (b"not-json", b"[]", b'"text"'):
        with pytest.raises(GraphMeError, match="invalid"):
            GraphMeTransport(_opener=FakeOpener(FakeHTTPResponse(body))).get_me("access-secret")


def test_graph_me_redacts_http_failures_and_never_logs_token(caplog):
    from synapse.microsoft_login_adapters import GraphMeError, GraphMeTransport

    failure = HTTPError(
        "https://graph.microsoft.com/v1.0/me?token=access-secret",
        401,
        "access-secret rejected",
        hdrs=None,
        fp=None,
    )
    with pytest.raises(GraphMeError, match="request failed") as caught:
        GraphMeTransport(_opener=FakeOpener(error=failure)).get_me("access-secret")

    assert caught.value.__cause__ is None
    assert "access-secret" not in str(caught.value)
    assert "access-secret" not in caplog.text


@pytest.mark.parametrize("timeout", [0, -1, 31])
def test_graph_me_enforces_bounded_timeout(timeout):
    from synapse.microsoft_login_adapters import GraphMeTransport

    with pytest.raises(ValueError, match="timeout"):
        GraphMeTransport(timeout_seconds=timeout)


class FakeSecurityRunner:
    def __init__(self, results=()) -> None:
        self.results = list(results)
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if self.results:
            result = self.results.pop(0)
            if isinstance(result, BaseException):
                raise result
            return result
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")


def test_keychain_vault_save_uses_fixed_service_account_base64_and_never_shell():
    from synapse.microsoft_login_adapters import MacOSKeychainTokenVault

    runner = FakeSecurityRunner()
    vault = MacOSKeychainTokenVault(_run=runner)
    vault.save("user-123", b"refresh-token\x00cache")

    argv, kwargs = runner.calls[0]
    assert argv == [
        "security",
        "add-generic-password",
        "-U",
        "-s",
        "com.synapse.microsoft-msal-token-cache",
        "-a",
        "user-123",
        "-w",
        "cmVmcmVzaC10b2tlbgBjYWNoZQ==",
    ]
    assert kwargs == {
        "capture_output": True,
        "text": True,
        "timeout": 10.0,
        "check": False,
        "shell": False,
    }


def test_keychain_vault_load_and_delete_use_exact_security_argv_and_round_trip_bytes():
    from synapse.microsoft_login_adapters import MacOSKeychainTokenVault

    runner = FakeSecurityRunner(
        [
            subprocess.CompletedProcess([], 0, stdout="Y2FjaGUtc2VjcmV0\n", stderr=""),
            subprocess.CompletedProcess([], 0, stdout="", stderr=""),
        ]
    )
    vault = MacOSKeychainTokenVault(_run=runner)

    assert vault.load("user-123") == b"cache-secret"
    vault.delete("user-123")

    assert runner.calls[0][0] == [
        "security",
        "find-generic-password",
        "-s",
        "com.synapse.microsoft-msal-token-cache",
        "-a",
        "user-123",
        "-w",
    ]
    assert runner.calls[1][0] == [
        "security",
        "delete-generic-password",
        "-s",
        "com.synapse.microsoft-msal-token-cache",
        "-a",
        "user-123",
    ]
    assert all(call[1]["shell"] is False for call in runner.calls)


def test_keychain_vault_missing_item_returns_none_and_delete_is_idempotent():
    from synapse.microsoft_login_adapters import MacOSKeychainTokenVault

    missing = subprocess.CompletedProcess([], 44, stdout="", stderr="secret not found")
    runner = FakeSecurityRunner([missing, missing])
    vault = MacOSKeychainTokenVault(_run=runner)

    assert vault.load("user-123") is None
    vault.delete("user-123")


def test_keychain_vault_redacts_subprocess_and_decode_errors_and_never_logs_cache(caplog):
    from synapse.microsoft_login_adapters import KeychainTokenVaultError, MacOSKeychainTokenVault

    leaking = subprocess.CompletedProcess(
        [], 1, stdout="refresh-token", stderr="serialized-cache-secret"
    )
    vault = MacOSKeychainTokenVault(_run=FakeSecurityRunner([leaking]))
    with pytest.raises(KeychainTokenVaultError, match="save failed") as caught:
        vault.save("user-123", b"serialized-cache-secret")
    assert caught.value.__cause__ is None

    invalid = subprocess.CompletedProcess([], 0, stdout="not base64!", stderr="")
    with pytest.raises(KeychainTokenVaultError, match="load failed") as caught_decode:
        MacOSKeychainTokenVault(_run=FakeSecurityRunner([invalid])).load("user-123")
    assert caught_decode.value.__cause__ is None

    rendered = str(caught.value) + str(caught_decode.value) + caplog.text
    assert "refresh-token" not in rendered
    assert "serialized-cache-secret" not in rendered
    assert "not base64" not in rendered


def test_keychain_vault_rejects_invalid_account_before_subprocess():
    from synapse.microsoft_login_adapters import MacOSKeychainTokenVault

    runner = FakeSecurityRunner()
    vault = MacOSKeychainTokenVault(_run=runner)
    with pytest.raises(ValueError, match="user_id"):
        vault.load("bad\x00account")
    assert runner.calls == []
