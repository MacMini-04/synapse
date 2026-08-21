"""OpenAI-compatible, user-scoped knowledge HTTP API tests."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from fastapi.testclient import TestClient

from synapse.a2a_knowledge_agent import (
    AskResult,
    AuthenticatedUserContext,
    CapabilityHandlers,
    Citation,
    KnowledgeAgent,
)
from synapse.a2a_user_knowledge_service import A2AUserKnowledgeService
from synapse.openai_knowledge_api import create_openai_knowledge_app
from synapse.tenancy import AccountStore


def _unused(**_kwargs):
    raise AssertionError("handler should not be called")


@dataclass
class RecordingA2AAgents:
    results: dict[str, AskResult]
    calls: list[tuple[str, str]] = field(default_factory=list)
    contexts: list[AuthenticatedUserContext] = field(default_factory=list)
    requests: list[Mapping[str, Any]] = field(default_factory=list)

    def __call__(self, context: AuthenticatedUserContext) -> KnowledgeAgent:
        self.contexts.append(context)

        def ask(*, user, payload):
            self.calls.append((user.user_id, payload["text"]))
            return self.results[user.user_id]

        owner = self

        class RecordingKnowledgeAgent(KnowledgeAgent):
            def message_send(self, user, request):
                owner.requests.append(request)
                return super().message_send(user, request)

        return RecordingKnowledgeAgent(CapabilityHandlers(ask, _unused, _unused, _unused))


def _client(tmp_path):
    accounts = AccountStore(tmp_path / "accounts.db")
    alice = accounts.upsert_user("microsoft", "alice-subject")
    bob = accounts.upsert_user("microsoft", "bob-subject")
    alice_key = accounts.create_api_key(alice.user_id).token
    bob_key = accounts.create_api_key(bob.user_id).token
    agents = RecordingA2AAgents(
        {
            alice.user_id: AskResult(
                answer="Alice's private launch notes.",
                citations=(
                    Citation(
                        provider="synapse",
                        source_id="alice-note",
                        title="Launch notes",
                        uri="synapse://notes/alice-note",
                        excerpt="Private launch date",
                    ),
                ),
            ),
            bob.user_id: AskResult(answer="Bob's unrelated notes."),
        }
    )
    service = A2AUserKnowledgeService(accounts, agents)
    return (
        TestClient(create_openai_knowledge_app(accounts, service)),
        agents,
        alice,
        bob,
        alice_key,
        bob_key,
    )


def test_chat_completion_is_key_scoped_and_returns_citations(tmp_path):
    client, service, alice, bob, alice_key, _ = _client(tmp_path)

    response = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {alice_key}"},
        json={
            "model": "synapse-knowledge",
            "messages": [
                {"role": "user", "content": "old question"},
                {"role": "assistant", "content": "old answer"},
                {"role": "user", "content": "   "},
                {"role": "user", "content": "What is the launch date?"},
            ],
            "temperature": 1.7,
            "max_tokens": 3,
            "user": bob.user_id,
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert service.calls == [(alice.user_id, "What is the launch date?")]
    assert service.contexts == [
        AuthenticatedUserContext(user_id=alice.user_id, provider="microsoft")
    ]
    assert service.requests == [
        {
            "message": {
                "role": "user",
                "metadata": {"intent": "ask"},
                "parts": [{"kind": "text", "text": "What is the launch date?"}],
            }
        }
    ]
    assert payload["model"] == "synapse-knowledge"
    assert payload["object"] == "chat.completion"
    assert payload["id"].startswith("chatcmpl-")
    assert isinstance(payload["created"], int)
    assert payload["choices"][0]["message"]["role"] == "assistant"
    assert "Alice's private launch notes." in payload["choices"][0]["message"]["content"]
    assert "[1] Launch notes — synapse://notes/alice-note" in payload["choices"][0]["message"]["content"]
    assert payload["choices"][0]["finish_reason"] == "stop"
    assert payload["citations"] == [
        {
            "marker": "[1]",
            "provider": "synapse",
            "source_id": "alice-note",
            "title": "Launch notes",
            "uri": "synapse://notes/alice-note",
            "excerpt": "Private launch date",
            "metadata": {},
        }
    ]
    assert set(payload["usage"]) == {"prompt_tokens", "completion_tokens", "total_tokens"}


def test_different_keys_cannot_cross_user_scope(tmp_path):
    client, service, alice, bob, alice_key, bob_key = _client(tmp_path)

    for key, expected_user in ((alice_key, alice), (bob_key, bob)):
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={
                "model": "synapse-knowledge",
                "messages": [{"role": "user", "content": "same query"}],
                "user_id": bob.user_id if expected_user == alice else alice.user_id,
            },
        )
        assert response.status_code == 200

    assert service.calls == [
        (alice.user_id, "same query"),
        (bob.user_id, "same query"),
    ]
    assert service.contexts == [
        AuthenticatedUserContext(alice.user_id, "microsoft"),
        AuthenticatedUserContext(bob.user_id, "microsoft"),
    ]
    assert all("user" not in request["message"] for request in service.requests)


def test_models_requires_api_key_and_advertises_only_knowledge_model(tmp_path):
    client, _, _, _, alice_key, _ = _client(tmp_path)

    unauthorized = client.get("/v1/models")
    assert unauthorized.status_code == 401
    assert unauthorized.headers["www-authenticate"] == "Bearer"
    assert unauthorized.json()["error"]["code"] == "invalid_api_key"

    response = client.get(
        "/v1/models", headers={"Authorization": f"Bearer {alice_key}"}
    )
    assert response.status_code == 200
    assert response.json() == {
        "object": "list",
        "data": [
            {
                "id": "synapse-knowledge",
                "object": "model",
                "created": 0,
                "owned_by": "synapse",
            }
        ],
    }


def test_openai_api_requires_knowledge_read_scope(tmp_path):
    accounts = AccountStore(tmp_path / "accounts.db")
    user = accounts.upsert_user("microsoft", "alice-subject")
    execute_only = accounts.create_api_key(
        user.user_id, scopes={"onedrive.execute"}
    ).token
    agents = RecordingA2AAgents({user.user_id: AskResult(answer="private")})
    client = TestClient(
        create_openai_knowledge_app(accounts, A2AUserKnowledgeService(accounts, agents))
    )

    response = client.get(
        "/v1/models", headers={"Authorization": f"Bearer {execute_only}"}
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"


def test_chat_rejects_model_streaming_and_missing_user_query(tmp_path):
    client, service, _, _, alice_key, _ = _client(tmp_path)
    headers = {"Authorization": f"Bearer {alice_key}"}

    cases = [
        (
            {"model": "gpt-4", "messages": [{"role": "user", "content": "query"}]},
            404,
            "model_not_found",
        ),
        (
            {
                "model": "synapse-knowledge",
                "messages": [{"role": "user", "content": "query"}],
                "stream": True,
            },
            400,
            "unsupported_value",
        ),
        (
            {
                "model": "synapse-knowledge",
                "messages": [{"role": "user", "content": "  "}],
            },
            400,
            "invalid_value",
        ),
    ]
    for request, status, code in cases:
        response = client.post("/v1/chat/completions", headers=headers, json=request)
        assert response.status_code == status
        assert response.json()["error"]["code"] == code

    assert service.calls == []


def test_chat_validates_generation_compatibility_fields(tmp_path):
    client, service, _, _, alice_key, _ = _client(tmp_path)
    headers = {"Authorization": f"Bearer {alice_key}"}
    base = {
        "model": "synapse-knowledge",
        "messages": [{"role": "user", "content": "query"}],
    }

    for parameter, value in (
        ("temperature", True),
        ("temperature", 2.1),
        ("max_tokens", 0),
    ):
        response = client.post(
            "/v1/chat/completions", headers=headers, json={**base, parameter: value}
        )
        assert response.status_code == 400
        error = response.json()["error"]
        assert error["type"] == "invalid_request_error"
        assert error["param"] == parameter

    assert service.calls == []


def test_provider_failure_is_an_openai_style_bad_gateway(tmp_path):
    accounts = AccountStore(tmp_path / "accounts.db")
    user = accounts.upsert_user("microsoft", "alice-subject")
    token = accounts.create_api_key(user.user_id).token
    contexts = []

    def failing_ask(*, user, payload):
        raise RuntimeError(f"secret provider detail for {user.user_id}: {payload}")

    def agent_for_user(context):
        contexts.append(context)
        return KnowledgeAgent(
            CapabilityHandlers(failing_ask, _unused, _unused, _unused)
        )

    service = A2AUserKnowledgeService(accounts, agent_for_user)
    client = TestClient(create_openai_knowledge_app(accounts, service))

    response = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "model": "synapse-knowledge",
            "messages": [{"role": "user", "content": "query"}],
        },
    )

    assert response.status_code == 502
    assert contexts == [AuthenticatedUserContext(user.user_id, "microsoft")]
    assert response.json() == {
        "error": {
            "message": "The knowledge provider failed to complete the request.",
            "type": "server_error",
            "param": None,
            "code": "provider_error",
        }
    }
    assert "secret provider detail" not in response.text
