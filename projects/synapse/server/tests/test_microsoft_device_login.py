"""Server-side Microsoft personal-account device-login contract tests."""

from __future__ import annotations

from dataclasses import asdict

import pytest

from synapse.microsoft_device_login import (
    CONSUMERS_AUTHORITY,
    DELEGATED_SCOPES,
    DeviceLoginError,
    DeviceLoginOrchestrator,
)
from synapse.tenancy import AccountStore


class FakePublicClient:
    authority = CONSUMERS_AUTHORITY

    def __init__(self) -> None:
        self.started_scopes: tuple[str, ...] | None = None
        self.flow = {
            "device_code": "device-secret",
            "user_code": "ABCD-EFGH",
            "verification_uri": "https://microsoft.com/devicelogin",
            "expires_in": 900,
            "interval": 5,
        }
        self.results: list[dict[str, object]] = []
        self.acquired_flows: list[dict[str, object]] = []
        self.cache = b"serialized-msal-cache-with-refresh-token"

    def initiate_device_flow(self, *, scopes: tuple[str, ...]) -> dict[str, object]:
        self.started_scopes = scopes
        return dict(self.flow)

    def acquire_token_by_device_flow(self, flow: dict[str, object]) -> dict[str, object]:
        self.acquired_flows.append(dict(flow))
        return self.results.pop(0)

    def export_token_cache(self) -> bytes:
        return self.cache


class FakeGraphIdentityTransport:
    def __init__(self) -> None:
        self.identity: dict[str, object] = {
            "id": "immutable-graph-object-id",
            "mail": "person@example.com",
            "displayName": "Person",
        }
        self.tokens: list[str] = []

    def get_me(self, access_token: str) -> dict[str, object]:
        self.tokens.append(access_token)
        return dict(self.identity)


class FakeTokenVault:
    def __init__(self) -> None:
        self.saved: list[tuple[str, bytes]] = []

    def save(self, user_id: str, token_cache: bytes) -> None:
        self.saved.append((user_id, token_cache))


class FakeClock:
    def __init__(self) -> None:
        self.value = 1_000.0

    def __call__(self) -> float:
        return self.value


def make_orchestrator(tmp_path):
    client = FakePublicClient()
    graph = FakeGraphIdentityTransport()
    vault = FakeTokenVault()
    clock = FakeClock()
    accounts = AccountStore(tmp_path / "accounts.db")
    login = DeviceLoginOrchestrator(client, graph, accounts, vault, clock=clock)
    return login, client, graph, accounts, vault, clock


def successful_token() -> dict[str, object]:
    return {
        "access_token": "access-secret",
        # Microsoft does not return offline_access in the access-token scope list.
        "scope": "User.Read Files.ReadWrite Mail.Read",
        "token_type": "Bearer",
    }


def test_start_uses_fixed_personal_authority_and_exact_scopes_without_exposing_device_code(tmp_path):
    login, client, _graph, _accounts, _vault, _clock = make_orchestrator(tmp_path)

    started = login.start()

    assert client.authority == "https://login.microsoftonline.com/consumers"
    assert client.started_scopes == ("User.Read", "Files.ReadWrite", "Mail.Read", "offline_access")
    assert DELEGATED_SCOPES == client.started_scopes
    assert set(asdict(started)) == {
        "transaction_id",
        "user_code",
        "verification_uri",
        "expires_in",
        "interval",
    }
    assert started.transaction_id
    assert "device-secret" not in repr(started)
    assert "device_code" not in repr(started)


def test_orchestrator_rejects_non_consumer_public_client_authority(tmp_path):
    client = FakePublicClient()
    client.authority = "https://login.microsoftonline.com/common"

    with pytest.raises(ValueError, match="consumers authority"):
        DeviceLoginOrchestrator(
            client,
            FakeGraphIdentityTransport(),
            AccountStore(tmp_path / "accounts.db"),
            FakeTokenVault(),
        )


def test_pending_poll_is_safe_and_success_resolves_graph_id_then_vaults_cache(tmp_path):
    login, client, graph, accounts, vault, _clock = make_orchestrator(tmp_path)
    client.results = [
        {"error": "authorization_pending", "error_description": "contains device-secret"},
        successful_token(),
    ]
    started = login.start()

    pending = login.poll(started.transaction_id)
    completed = login.poll(started.transaction_id)

    assert asdict(pending) == {"status": "pending", "user_id": None}
    assert completed.status == "complete"
    assert completed.user_id is not None
    account = accounts.get_user(completed.user_id)
    assert account is not None
    assert account.provider == "microsoft"
    assert account.provider_subject == "immutable-graph-object-id"
    assert account.email == "person@example.com"
    assert graph.tokens == ["access-secret"]
    assert vault.saved == [(account.user_id, client.cache)]
    assert "access-secret" not in repr(completed)
    assert "device-secret" not in repr(pending)


def test_email_changes_do_not_change_account_identity(tmp_path):
    login, client, graph, accounts, vault, _clock = make_orchestrator(tmp_path)
    client.results = [successful_token(), successful_token()]
    first = login.start()
    first_result = login.poll(first.transaction_id)
    graph.identity["mail"] = "renamed@example.com"
    second = login.start()
    second_result = login.poll(second.transaction_id)

    assert first_result.user_id == second_result.user_id
    assert accounts.get_user(first_result.user_id).email == "renamed@example.com"  # type: ignore[arg-type,union-attr]
    assert len(vault.saved) == 2


@pytest.mark.parametrize("token_scope", ["User.Read Files.ReadWrite", "User.Read Mail.Read"])
def test_completion_rejects_missing_graph_data_scopes(tmp_path, token_scope):
    login, client, graph, _accounts, vault, _clock = make_orchestrator(tmp_path)
    token = successful_token()
    token["scope"] = token_scope
    client.results = [token]
    started = login.start()

    with pytest.raises(DeviceLoginError, match="required delegated scopes") as caught:
        login.poll(started.transaction_id)

    assert "access-secret" not in str(caught.value)
    assert graph.tokens == []
    assert vault.saved == []
    with pytest.raises(DeviceLoginError, match="unknown or already used"):
        login.poll(started.transaction_id)


def test_completion_allows_extra_previously_consented_graph_scopes(tmp_path):
    login, client, _graph, _accounts, vault, _clock = make_orchestrator(tmp_path)
    token = successful_token()
    token["scope"] = "User.Read Files.ReadWrite Mail.Read Calendars.Read openid profile"
    client.results = [token]

    result = login.poll(login.start().transaction_id)

    assert result.status == "complete"
    assert vault.saved


def test_completion_rejects_missing_immutable_graph_identity_without_persisting(tmp_path):
    login, client, graph, _accounts, vault, _clock = make_orchestrator(tmp_path)
    client.results = [successful_token()]
    graph.identity = {"mail": "person@example.com", "displayName": "Person"}
    started = login.start()

    with pytest.raises(DeviceLoginError, match="immutable id") as caught:
        login.poll(started.transaction_id)

    assert "access-secret" not in str(caught.value)
    assert vault.saved == []


def test_mismatched_transaction_is_rejected_without_calling_client(tmp_path):
    login, client, _graph, _accounts, _vault, _clock = make_orchestrator(tmp_path)
    login.start()

    with pytest.raises(DeviceLoginError, match="unknown or already used"):
        login.poll("different-opaque-transaction")

    assert client.acquired_flows == []


def test_expired_transaction_is_consumed_without_calling_client(tmp_path):
    login, client, _graph, _accounts, _vault, clock = make_orchestrator(tmp_path)
    started = login.start()
    clock.value += started.expires_in + 0.001

    with pytest.raises(DeviceLoginError, match="expired"):
        login.poll(started.transaction_id)
    with pytest.raises(DeviceLoginError, match="unknown or already used"):
        login.poll(started.transaction_id)

    assert client.acquired_flows == []


def test_successful_transaction_is_one_time(tmp_path):
    login, client, _graph, _accounts, vault, _clock = make_orchestrator(tmp_path)
    client.results = [successful_token()]
    started = login.start()

    login.poll(started.transaction_id)
    with pytest.raises(DeviceLoginError, match="unknown or already used"):
        login.poll(started.transaction_id)

    assert len(client.acquired_flows) == 1
    assert len(vault.saved) == 1


def test_start_rejects_malformed_device_flow_without_leaking_secrets(tmp_path):
    login, client, _graph, _accounts, _vault, _clock = make_orchestrator(tmp_path)
    client.flow.pop("user_code")

    with pytest.raises(DeviceLoginError, match="invalid device login response") as caught:
        login.start()

    assert "device-secret" not in str(caught.value)


def test_start_dependency_failure_is_redacted(tmp_path):
    login, client, _graph, _accounts, _vault, _clock = make_orchestrator(tmp_path)

    def leaking_start(*, scopes):
        raise RuntimeError(f"device-secret for {scopes}")

    client.initiate_device_flow = leaking_start  # type: ignore[method-assign]
    with pytest.raises(DeviceLoginError, match="could not start device login") as caught:
        login.start()

    assert "secret" not in str(caught.value)
    assert caught.value.__cause__ is None


def test_poll_and_vault_dependency_failures_are_redacted(tmp_path):
    login, client, _graph, _accounts, vault, _clock = make_orchestrator(tmp_path)
    started = login.start()

    def leaking_poll(_flow):
        raise RuntimeError("device-secret")

    client.acquire_token_by_device_flow = leaking_poll  # type: ignore[method-assign]
    with pytest.raises(DeviceLoginError, match="device login polling failed") as caught:
        login.poll(started.transaction_id)
    assert "secret" not in str(caught.value)
    assert caught.value.__cause__ is None

    login, client, _graph, _accounts, vault, _clock = make_orchestrator(tmp_path)
    client.results = [successful_token()]
    started = login.start()

    def leaking_vault(_user_id, _cache):
        raise RuntimeError("serialized-msal-cache-with-refresh-token")

    vault.save = leaking_vault  # type: ignore[method-assign]
    with pytest.raises(DeviceLoginError, match="token cache persistence failed") as caught:
        login.poll(started.transaction_id)
    assert "refresh-token" not in str(caught.value)
    assert caught.value.__cause__ is None


def test_dependency_failures_are_redacted_and_terminal(tmp_path):
    login, client, graph, _accounts, vault, _clock = make_orchestrator(tmp_path)
    client.results = [successful_token()]
    started = login.start()

    def leaking_graph_error(_access_token: str):
        raise RuntimeError("failed with access-secret and device-secret")

    graph.get_me = leaking_graph_error  # type: ignore[method-assign]
    with pytest.raises(DeviceLoginError, match="Graph identity request failed") as caught:
        login.poll(started.transaction_id)

    assert "secret" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert vault.saved == []
    with pytest.raises(DeviceLoginError, match="unknown or already used"):
        login.poll(started.transaction_id)


def test_terminal_provider_error_is_redacted_and_consumes_transaction(tmp_path):
    login, client, _graph, _accounts, _vault, _clock = make_orchestrator(tmp_path)
    client.results = [
        {
            "error": "authorization_declined",
            "error_description": "access-secret device-secret refresh-secret",
        }
    ]
    started = login.start()

    with pytest.raises(DeviceLoginError, match="device login failed") as caught:
        login.poll(started.transaction_id)

    rendered = str(caught.value)
    assert "secret" not in rendered
    with pytest.raises(DeviceLoginError, match="unknown or already used"):
        login.poll(started.transaction_id)
