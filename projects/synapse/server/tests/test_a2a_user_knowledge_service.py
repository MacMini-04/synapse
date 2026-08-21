"""A2A adapter tests for the OpenAI knowledge compatibility boundary."""

from __future__ import annotations

import pytest

from synapse.a2a_knowledge_agent import (
    AskResult,
    CapabilityHandlers,
    Citation,
    KnowledgeAgent,
)
from synapse.a2a_user_knowledge_service import A2AUserKnowledgeService, KnowledgeProviderError
from synapse.openai_knowledge_api import KnowledgeCitation, KnowledgeResult
from synapse.tenancy import AccountStore


def _unused(**_kwargs):
    raise AssertionError("handler should not be called")


def test_retrieve_sends_ask_to_the_credential_users_agent(tmp_path):
    accounts = AccountStore(tmp_path / "accounts.db")
    alice = accounts.upsert_user("microsoft", "alice-subject")
    contexts = []
    calls = []

    def ask(*, user, payload):
        calls.append((user, payload))
        return AskResult(
            answer="The launch is Tuesday.",
            citations=(
                Citation(
                    title="Launch plan",
                    uri="https://contoso.sharepoint.com/plan",
                    excerpt="Launch date: Tuesday",
                ),
            ),
        )

    def agent_for_user(user):
        contexts.append(user)
        return KnowledgeAgent(CapabilityHandlers(ask, _unused, _unused, _unused))

    service = A2AUserKnowledgeService(accounts, agent_for_user)

    result = service.retrieve(user_id=alice.user_id, query="When is launch?")

    assert contexts == [calls[0][0]]
    assert contexts[0].user_id == alice.user_id
    assert contexts[0].provider == "microsoft"
    assert calls[0][1] == {
        "text": "When is launch?",
        "resourceScope": {"userId": alice.user_id, "provider": "microsoft"},
    }
    assert result == KnowledgeResult(
        answer="The launch is Tuesday.",
        citations=(
            KnowledgeCitation(
                provider="synapse",
                title="Launch plan",
                uri="https://contoso.sharepoint.com/plan",
                excerpt="Launch date: Tuesday",
            ),
        ),
    )


def test_retrieve_preserves_citation_uri_and_provenance(tmp_path):
    accounts = AccountStore(tmp_path / "accounts.db")
    alice = accounts.upsert_user("microsoft", "alice-subject")

    def ask(**_kwargs):
        return AskResult(
            answer="Grounded answer.",
            citations=(
                Citation(
                    title="Source message",
                    uri="https://outlook.office.com/mail/item-1",
                    excerpt="Quoted evidence",
                    provider="microsoft_graph",
                    source_id="item-1",
                    metadata={"drive_id": "drive-1", "record_type": "message"},
                ),
            ),
        )

    agent = KnowledgeAgent(CapabilityHandlers(ask, _unused, _unused, _unused))
    service = A2AUserKnowledgeService(accounts, lambda _user: agent)

    result = service.retrieve(user_id=alice.user_id, query="Question")

    assert result.citations == (
        KnowledgeCitation(
            provider="microsoft_graph",
            source_id="item-1",
            title="Source message",
            uri="https://outlook.office.com/mail/item-1",
            excerpt="Quoted evidence",
            metadata={"drive_id": "drive-1", "record_type": "message"},
        ),
    )


def test_retrieve_fails_closed_for_failed_or_malformed_a2a_tasks(tmp_path):
    accounts = AccountStore(tmp_path / "accounts.db")
    alice = accounts.upsert_user("microsoft", "alice-subject")

    class StubAgent:
        def __init__(self, task):
            self.task = task

        def message_send(self, _user, _request):
            return self.task

    valid_answer = {
        "name": "answer",
        "parts": [
            {"kind": "text", "text": "artifact answer"},
            {"kind": "data", "data": {"citations": []}},
        ],
    }
    invalid_tasks = (
        {"kind": "task", "status": {"state": "failed"}, "artifacts": []},
        {"kind": "task", "status": {"state": "completed"}},
        {
            "kind": "task",
            "status": {
                "state": "completed",
                "message": {
                    "parts": [{"kind": "text", "text": "must not become the answer"}]
                },
            },
            "artifacts": [],
            "history": [{"parts": [{"kind": "text", "text": "also not an answer"}]}],
        },
        {
            "kind": "task",
            "status": {"state": "completed"},
            "artifacts": [
                {
                    **valid_answer,
                    "parts": [
                        *valid_answer["parts"],
                        {"kind": "file", "file": {"uri": "file:///private/source"}},
                    ],
                }
            ],
        },
        {
            "kind": "task",
            "status": {"state": "completed"},
            "artifacts": [
                {
                    "name": "answer",
                    "parts": [
                        {"kind": "text", "text": "answer"},
                        {"kind": "data", "data": {"citations": [{"uri": 7}]}},
                    ],
                }
            ],
        },
    )

    for task in invalid_tasks:
        service = A2AUserKnowledgeService(accounts, lambda _user, task=task: StubAgent(task))
        with pytest.raises(KnowledgeProviderError):
            service.retrieve(user_id=alice.user_id, query="Question")
