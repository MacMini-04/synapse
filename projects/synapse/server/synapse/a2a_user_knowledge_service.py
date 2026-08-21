"""Compatibility adapter from user knowledge retrieval to the per-user A2A agent."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Protocol

from .a2a_knowledge_agent import AuthenticatedUserContext
from .openai_knowledge_api import KnowledgeCitation, KnowledgeResult
from .tenancy import AccountStore


class KnowledgeProviderError(RuntimeError):
    """The A2A knowledge provider did not return a usable completed answer."""


class A2AMessageSender(Protocol):
    def message_send(
        self, user: AuthenticatedUserContext, request: Mapping[str, Any]
    ) -> Mapping[str, Any]: ...


class A2AUserKnowledgeService:
    """Send read-only retrieval through each authenticated user's A2A agent."""

    def __init__(
        self,
        accounts: AccountStore,
        agent_for_user: Callable[[AuthenticatedUserContext], A2AMessageSender],
    ) -> None:
        self._accounts = accounts
        self._agent_for_user = agent_for_user

    def retrieve(self, *, user_id: str, query: str) -> KnowledgeResult:
        account = self._accounts.get_user(user_id)
        if account is None:
            raise KnowledgeProviderError("unknown authenticated user")
        user = AuthenticatedUserContext(user_id=account.user_id, provider=account.provider)
        task = self._agent_for_user(user).message_send(
            user,
            {
                "message": {
                    "role": "user",
                    "metadata": {"intent": "ask"},
                    "parts": [{"kind": "text", "text": query}],
                }
            },
        )
        return _completed_answer(task)


def _completed_answer(task: object) -> KnowledgeResult:
    if not isinstance(task, Mapping) or task.get("kind") != "task":
        raise KnowledgeProviderError("malformed A2A task")
    status = task.get("status")
    if not isinstance(status, Mapping) or status.get("state") != "completed":
        raise KnowledgeProviderError("A2A task did not complete")
    artifacts = task.get("artifacts")
    if not isinstance(artifacts, list):
        raise KnowledgeProviderError("completed A2A task has no artifacts")
    answers = [
        artifact
        for artifact in artifacts
        if isinstance(artifact, Mapping) and artifact.get("name") == "answer"
    ]
    if len(answers) != 1:
        raise KnowledgeProviderError("completed A2A task has no unambiguous answer artifact")
    return _answer_result(answers[0])


def _answer_result(artifact: Mapping[str, Any]) -> KnowledgeResult:
    parts = artifact.get("parts")
    if not isinstance(parts, list) or len(parts) != 2:
        raise KnowledgeProviderError("malformed answer artifact")
    text_parts = [part for part in parts if isinstance(part, Mapping) and part.get("kind") == "text"]
    data_parts = [part for part in parts if isinstance(part, Mapping) and part.get("kind") == "data"]
    if len(text_parts) != 1 or len(data_parts) != 1:
        raise KnowledgeProviderError("malformed answer artifact")
    answer = text_parts[0].get("text")
    data = data_parts[0].get("data")
    if not isinstance(answer, str) or not isinstance(data, Mapping):
        raise KnowledgeProviderError("malformed answer artifact")
    raw_citations = data.get("citations")
    if not isinstance(raw_citations, list):
        raise KnowledgeProviderError("malformed answer citations")
    citations = tuple(_citation(value) for value in raw_citations)
    return KnowledgeResult(answer=answer, citations=citations)


def _citation(value: object) -> KnowledgeCitation:
    if not isinstance(value, Mapping):
        raise KnowledgeProviderError("malformed answer citation")
    title = value.get("title")
    uri = value.get("uri")
    excerpt = value.get("excerpt")
    provider = value.get("provider", "synapse")
    source_id = value.get("source_id")
    metadata = value.get("metadata", {})
    if not isinstance(title, str) or not isinstance(uri, str) or not isinstance(provider, str):
        raise KnowledgeProviderError("malformed answer citation")
    if excerpt is not None and not isinstance(excerpt, str):
        raise KnowledgeProviderError("malformed answer citation")
    if source_id is not None and not isinstance(source_id, str):
        raise KnowledgeProviderError("malformed answer citation")
    if not isinstance(metadata, Mapping):
        raise KnowledgeProviderError("malformed answer citation")
    return KnowledgeCitation(
        provider=provider,
        source_id=source_id,
        title=title,
        uri=uri,
        excerpt=excerpt,
        metadata=dict(metadata),
    )
