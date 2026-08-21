from __future__ import annotations

from dataclasses import dataclass

from fastapi.testclient import TestClient

from synapse.desktop_api import create_desktop_api_app
from synapse.knowledge_products import KnowledgeProductStore
from synapse.microsoft_device_login import DeviceLoginStart, DeviceLoginStatus
from synapse.openai_knowledge_api import KnowledgeResult, create_openai_knowledge_app
from synapse.tenancy import AccountStore
from synapse.user_sessions import SessionStore


@dataclass
class FakeDeviceLogin:
    user_id: str
    polls: int = 0

    def start(self) -> DeviceLoginStart:
        return DeviceLoginStart(
            transaction_id="tx-public",
            user_code="ABCD-EFGH",
            verification_uri="https://microsoft.com/devicelogin",
            expires_in=900,
            interval=5,
        )

    def poll(self, transaction_id: str) -> DeviceLoginStatus:
        assert transaction_id == "tx-public"
        self.polls += 1
        if self.polls == 1:
            return DeviceLoginStatus(status="pending")
        return DeviceLoginStatus(status="complete", user_id=self.user_id)


class RecordingLimiter:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def allow(self, operation: str, key: str) -> bool:
        self.calls.append((operation, key))
        return True


def build_client(tmp_path):
    db_path = tmp_path / "desktop.sqlite3"
    accounts = AccountStore(db_path)
    alice = accounts.upsert_user(
        "microsoft", "alice-graph-id", "alice@example.com", "Alice"
    )
    sessions = SessionStore(db_path)
    products = KnowledgeProductStore(db_path, accounts)
    login = FakeDeviceLogin(alice.user_id)
    limiter = RecordingLimiter()
    app = create_desktop_api_app(
        accounts=accounts,
        sessions=sessions,
        device_login=login,
        knowledge_products=products,
        limiter=limiter,
        server_url="http://testserver",
    )
    return TestClient(app), accounts, sessions, products, alice, login, limiter


def test_device_login_issues_one_time_session_and_logout(tmp_path):
    client, _accounts, sessions, _products, alice, _login, limiter = build_client(tmp_path)

    started = client.post("/api/account/microsoft/device-login")
    assert started.status_code == 200
    assert started.json() == {
        "transaction_id": "tx-public",
        "user_code": "ABCD-EFGH",
        "verification_uri": "https://microsoft.com/devicelogin",
        "expires_in": 900,
        "interval": 5,
    }
    assert not ({"device_code", "access_token", "refresh_token", "token_cache"} & started.json().keys())

    pending = client.get("/api/account/microsoft/device-login/tx-public")
    assert pending.status_code == 200
    assert pending.json() == {"status": "pending"}

    completed = client.get("/api/account/microsoft/device-login/tx-public")
    assert completed.status_code == 200
    payload = completed.json()
    assert payload["status"] == "complete"
    assert payload["session_token"].startswith("syn_session_")
    assert payload["account"] == {
        "user_id": alice.user_id,
        "provider": "microsoft",
        "email": "alice@example.com",
        "display_name": "Alice",
    }
    assert "provider_subject" not in repr(payload)

    replay = client.get("/api/account/microsoft/device-login/tx-public")
    assert replay.status_code == 409
    assert replay.json() == {
        "error": {"code": "login_transaction_used", "message": "Login transaction is no longer available."}
    }

    headers = {"Authorization": f"Bearer {payload['session_token']}"}
    connection = client.get("/api/account/connection", headers=headers)
    assert connection.status_code == 200
    assert connection.json() == {
        "server_url": "http://testserver",
        "microsoft": {
            "status": "connected",
            "display_name": "Alice",
            "email": "alice@example.com",
            "error": None,
        },
    }

    logged_out = client.post("/api/account/logout", headers=headers)
    assert logged_out.status_code == 204
    assert sessions.authenticate(payload["session_token"]) is None
    assert client.get("/api/account/connection", headers=headers).status_code == 401
    assert limiter.calls == [
        ("microsoft_device_start", "testclient"),
        ("microsoft_device_poll", "tx-public"),
        ("microsoft_device_poll", "tx-public"),
        ("microsoft_device_poll", "tx-public"),
    ]


def test_api_keys_are_session_scoped_and_secrets_are_creation_only(tmp_path):
    client, accounts, sessions, _products, alice, _login, _limiter = build_client(tmp_path)
    bob = accounts.upsert_user("microsoft", "bob-graph-id", "bob@example.com", "Bob")
    alice_session = sessions.login(alice.user_id).token
    bob_session = sessions.login(bob.user_id).token
    alice_headers = {"Authorization": f"Bearer {alice_session}"}
    bob_headers = {"Authorization": f"Bearer {bob_session}"}

    rejected = client.post(
        "/api/account/api-keys",
        headers=alice_headers,
        json={"label": "bad", "scopes": ["knowledge.read"], "user_id": bob.user_id},
    )
    assert rejected.status_code == 400
    assert rejected.json()["error"]["code"] == "invalid_request"

    created = client.post(
        "/api/account/api-keys",
        headers=alice_headers,
        json={"label": "Desktop", "scopes": ["knowledge.read", "knowledge.locate"]},
    )
    assert created.status_code == 201
    created_body = created.json()
    assert created_body["token"].startswith("syn_api_")
    assert created_body["scopes"] == ["knowledge.locate", "knowledge.read"]

    alice_list = client.get("/api/account/api-keys", headers=alice_headers)
    assert alice_list.status_code == 200
    assert alice_list.json() == [
        {
            "key_id": created_body["key_id"],
            "label": "Desktop",
            "scopes": ["knowledge.locate", "knowledge.read"],
            "created_at": alice_list.json()[0]["created_at"],
            "revoked_at": None,
        }
    ]
    assert "token" not in repr(alice_list.json())
    assert client.get("/api/account/api-keys", headers=bob_headers).json() == []

    hidden = client.delete(
        f"/api/account/api-keys/{created_body['key_id']}", headers=bob_headers
    )
    assert hidden.status_code == 404
    assert accounts.authenticate_api_key(created_body["token"]) is not None

    revoked = client.delete(
        f"/api/account/api-keys/{created_body['key_id']}", headers=alice_headers
    )
    assert revoked.status_code == 204
    assert accounts.authenticate_api_key(created_body["token"]) is None

    listed_after_revoke = client.get("/api/account/api-keys", headers=alice_headers).json()
    assert listed_after_revoke[0]["revoked_at"] is not None
    assert "token" not in repr(listed_after_revoke)


def test_knowledge_products_use_only_session_owner_and_hide_cross_user_records(tmp_path):
    client, accounts, sessions, _products, alice, _login, _limiter = build_client(tmp_path)
    bob = accounts.upsert_user("microsoft", "bob-products", "bob@example.com", "Bob")
    alice_headers = {"Authorization": f"Bearer {sessions.login(alice.user_id).token}"}
    bob_headers = {"Authorization": f"Bearer {sessions.login(bob.user_id).token}"}
    specification = {
        "request": "Maintain a project brief",
        "source_selectors": {"providers": ["onedrive"], "folder_ids": ["folder-1"]},
        "desired_views": [{"kind": "summary"}],
        "update_cadence": "daily",
        "citation_policy": "required",
    }

    rejected = client.post(
        "/api/knowledge-products",
        headers=alice_headers,
        json={**specification, "user_id": bob.user_id},
    )
    assert rejected.status_code == 400
    assert rejected.json() == {
        "error": {"code": "invalid_request", "message": "Request validation failed."}
    }

    created = client.post("/api/knowledge-products", headers=alice_headers, json=specification)
    assert created.status_code == 201
    product = created.json()
    assert product["request"] == specification["request"]
    assert product["status"] == "active"
    assert "owner_user_id" not in product
    assert "user_id" not in product

    assert client.get("/api/knowledge-products", headers=alice_headers).json() == [product]
    assert client.get("/api/knowledge-products", headers=bob_headers).json() == []
    query_override = client.get(
        "/api/knowledge-products", headers=alice_headers, params={"user_id": bob.user_id}
    )
    assert query_override.status_code == 400
    assert query_override.json()["error"]["code"] == "invalid_request"

    product_id = product["product_id"]
    hidden_update = client.patch(
        f"/api/knowledge-products/{product_id}",
        headers=bob_headers,
        json={"request": "steal it"},
    )
    assert hidden_update.status_code == 404

    updated = client.patch(
        f"/api/knowledge-products/{product_id}",
        headers=alice_headers,
        json={"request": "Maintain an executive project brief"},
    )
    assert updated.status_code == 200
    assert updated.json()["revision"] == 2
    assert updated.json()["request"] == "Maintain an executive project brief"

    hidden_cancel = client.post(
        f"/api/knowledge-products/{product_id}/cancel", headers=bob_headers
    )
    assert hidden_cancel.status_code == 404

    cancelled = client.post(
        f"/api/knowledge-products/{product_id}/cancel", headers=alice_headers
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    assert cancelled.json()["revision"] == 3

    assert client.get("/api/knowledge-products").status_code == 401


def test_openai_subapp_keeps_api_key_auth_separate_from_desktop_sessions(tmp_path):
    db_path = tmp_path / "combined.sqlite3"
    accounts = AccountStore(db_path)
    alice = accounts.upsert_user("microsoft", "alice-combined")
    sessions = SessionStore(db_path)
    products = KnowledgeProductStore(db_path, accounts)

    class KnowledgeService:
        def retrieve(self, *, user_id: str, query: str) -> KnowledgeResult:
            assert user_id == alice.user_id
            return KnowledgeResult(answer=f"answer: {query}")

    api_key = accounts.create_api_key(alice.user_id, scopes=["knowledge.read"])
    session_token = sessions.login(alice.user_id).token
    app = create_desktop_api_app(
        accounts=accounts,
        sessions=sessions,
        device_login=FakeDeviceLogin(alice.user_id),
        knowledge_products=products,
        limiter=RecordingLimiter(),
        server_url="http://testserver",
        openai_knowledge_app=create_openai_knowledge_app(accounts, KnowledgeService()),
    )
    client = TestClient(app)

    assert client.get(
        "/v1/models", headers={"Authorization": f"Bearer {session_token}"}
    ).status_code == 401
    assert client.get(
        "/api/account/connection", headers={"Authorization": f"Bearer {api_key.token}"}
    ).status_code == 401

    models = client.get(
        "/v1/models", headers={"Authorization": f"Bearer {api_key.token}"}
    )
    assert models.status_code == 200
    assert models.json()["data"][0]["id"] == "synapse-knowledge"


def test_device_endpoints_reject_identity_input_and_honor_injected_limiter(tmp_path):
    client, _accounts, _sessions, _products, alice, _login, _limiter = build_client(tmp_path)

    identity_override = client.post(
        "/api/account/microsoft/device-login", json={"user_id": alice.user_id}
    )
    assert identity_override.status_code == 400
    assert identity_override.json() == {
        "error": {"code": "invalid_request", "message": "Request validation failed."}
    }

    class DenyLimiter:
        def allow(self, operation: str, key: str) -> bool:
            return False

    db_path = tmp_path / "denied.sqlite3"
    accounts = AccountStore(db_path)
    user = accounts.upsert_user("microsoft", "denied-user")
    sessions = SessionStore(db_path)
    products = KnowledgeProductStore(db_path, accounts)
    denied_client = TestClient(
        create_desktop_api_app(
            accounts=accounts,
            sessions=sessions,
            device_login=FakeDeviceLogin(user.user_id),
            knowledge_products=products,
            limiter=DenyLimiter(),
            server_url="http://testserver",
        )
    )

    denied = denied_client.post("/api/account/microsoft/device-login")
    assert denied.status_code == 429
    assert denied.json() == {
        "error": {"code": "rate_limited", "message": "Too many login requests."}
    }
    assert not any(
        secret in repr(denied.json())
        for secret in ("device_code", "access_token", "refresh_token", "token_cache")
    )
