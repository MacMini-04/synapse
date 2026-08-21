"""Framework-independent A2A knowledge-agent contract tests."""

from __future__ import annotations

from synapse.a2a_knowledge_agent import (
    A2AValidationLimits,
    AskResult,
    AuthenticatedUserContext,
    CapabilityHandlers,
    Citation,
    FileResult,
    KnowledgeAgent,
    LocateResult,
    MaintainResult,
    serialize_task,
)


def _unused(**_kwargs):
    raise AssertionError("handler should not be called")


def test_agent_card_is_user_scoped_and_advertises_only_bounded_skills():
    interfaces = (
        {
            "url": "https://synapse.example.test/a2a",
            "protocolBinding": "JSONRPC",
            "protocolVersion": "1.0",
        },
    )
    agent = KnowledgeAgent(
        CapabilityHandlers(_unused, _unused, _unused, _unused),
        supported_interfaces=interfaces,
    )
    user = AuthenticatedUserContext(user_id="usr_alice", provider="microsoft")

    card = agent.agent_card(user)

    assert card["name"] == "Synapse Knowledge Agent"
    assert card["version"] == "1.0"
    assert card["protocolVersion"] == "1.0"
    assert card["supportedInterfaces"] == list(interfaces)
    assert [skill["id"] for skill in card["skills"]] == ["ask", "file", "maintain", "locate"]
    assert card["defaultInputModes"] == ["text", "data"]
    assert card["defaultOutputModes"] == ["text", "data"]
    assert card["metadata"] == {"userScope": "usr_alice", "identityProvider": "microsoft"}
    assert "tools" not in card
    assert all(skill["tags"] for skill in card["skills"])


def test_ask_dispatches_authenticated_scope_and_returns_a_completed_a2a_task():
    calls = []

    def ask(*, user, payload):
        calls.append((user.user_id, payload))
        return AskResult(
            answer="The launch is Tuesday.",
            citations=(Citation(title="Launch plan", uri="https://contoso.sharepoint.com/plan"),),
        )

    ids = iter(("tsk_opaque", "ctx_opaque", "msg_user", "msg_agent", "art_answer"))
    agent = KnowledgeAgent(
        CapabilityHandlers(ask, _unused, _unused, _unused), id_factory=lambda _kind: next(ids)
    )
    user = AuthenticatedUserContext(user_id="usr_alice", provider="microsoft")

    task = agent.message_send(
        user,
        {
            "message": {
                "role": "user",
                "metadata": {"intent": "ask"},
                "parts": [{"kind": "text", "text": "When is launch?"}],
            }
        },
    )

    assert calls == [
        (
            "usr_alice",
            {
                "text": "When is launch?",
                "resourceScope": {"userId": "usr_alice", "provider": "microsoft"},
            },
        )
    ]
    assert task["kind"] == "task"
    assert task["id"] == "tsk_opaque"
    assert task["contextId"] == "ctx_opaque"
    assert task["status"]["state"] == "completed"
    assert task["status"]["message"]["messageId"] == "msg_agent"
    assert task["artifacts"] == [
        {
            "artifactId": "art_answer",
            "name": "answer",
            "parts": [
                {"kind": "text", "text": "The launch is Tuesday."},
                {
                    "kind": "data",
                    "data": {
                        "citations": [
                            {
                                "title": "Launch plan",
                                "uri": "https://contoso.sharepoint.com/plan",
                                "excerpt": None,
                                "provider": "synapse",
                                "source_id": None,
                                "metadata": {},
                            }
                        ]
                    },
                },
            ],
        }
    ]
    assert [message["role"] for message in task["history"]] == ["user", "agent"]
    assert task["history"][0]["messageId"] == "msg_user"
    assert task["history"][1] == task["status"]["message"]


def test_data_parts_dispatch_only_the_four_explicit_intents_and_render_receipts():
    seen = []

    def file_handler(*, user, payload):
        seen.append(("file", user.user_id, payload))
        return FileResult(receipt={"recordId": "doc-1", "status": "filed"})

    def maintain_handler(*, user, payload):
        seen.append(("maintain", user.user_id, payload))
        return MaintainResult(receipt={"productId": "wiki-1", "status": "updated"})

    def locate_handler(*, user, payload):
        seen.append(("locate", user.user_id, payload))
        return LocateResult(
            authoritative_microsoft_uri="https://contoso.sharepoint.com/doc-1",
            evidence_placements=("evidence://doc-1",),
            wiki_placements=("wiki://launch/doc-1",),
            mempalace_placements=("mempalace://launch/doc-1",),
        )

    handlers = CapabilityHandlers(_unused, file_handler, maintain_handler, locate_handler)
    user = AuthenticatedUserContext("usr_alice", "microsoft")
    expected = {
        "file": ("filing-receipt", {"receipt": {"recordId": "doc-1", "status": "filed"}}),
        "maintain": (
            "knowledge-product-receipt",
            {"receipt": {"productId": "wiki-1", "status": "updated"}},
        ),
        "locate": (
            "locations",
            {
                "authoritativeMicrosoftUri": "https://contoso.sharepoint.com/doc-1",
                "evidencePlacements": ["evidence://doc-1"],
                "wikiPlacements": ["wiki://launch/doc-1"],
                "memPalacePlacements": ["mempalace://launch/doc-1"],
            },
        ),
    }

    for intent in ("file", "maintain", "locate"):
        agent = KnowledgeAgent(handlers)
        task = agent.message_send(
            user,
            {
                "message": {
                    "role": "user",
                    "parts": [
                        {"kind": "data", "data": {"intent": intent, "record": "doc-1"}}
                    ],
                }
            },
        )
        name, data = expected[intent]
        assert task["status"]["state"] == "completed"
        assert task["artifacts"][0]["name"] == name
        assert task["artifacts"][0]["parts"] == [{"kind": "data", "data": data}]

    assert seen == [
        (
            "file",
            "usr_alice",
            {"record": "doc-1", "resourceScope": {"userId": "usr_alice", "provider": "microsoft"}},
        ),
        (
            "maintain",
            "usr_alice",
            {"record": "doc-1", "resourceScope": {"userId": "usr_alice", "provider": "microsoft"}},
        ),
        (
            "locate",
            "usr_alice",
            {"record": "doc-1", "resourceScope": {"userId": "usr_alice", "provider": "microsoft"}},
        ),
    ]


def test_per_intent_schemas_reject_unknown_scope_fields_before_dispatch():
    calls = []

    def ask(*, user, payload):
        calls.append((user, payload))
        return AskResult("must not run")

    agent = KnowledgeAgent(CapabilityHandlers(ask, _unused, _unused, _unused))
    alice = AuthenticatedUserContext("usr_alice", "microsoft")

    for message in (
        {
            "role": "user",
            "metadata": {"intent": "ask", "user_id": "usr_bob"},
            "parts": [{"kind": "text", "text": "private?"}],
        },
        {
            "role": "user",
            "parts": [
                {
                    "kind": "data",
                    "data": {
                        "intent": "ask",
                        "query": "private?",
                        "nested": {"accountId": "acct_bob"},
                    },
                }
            ],
        },
    ):
        task = agent.message_send(alice, {"message": message})
        assert task["status"]["state"] == "failed"
        assert task["status"]["message"]["parts"][0]["data"]["error"]["code"] == (
            "invalid_payload"
        )
        assert task["artifacts"] == []

    assert calls == []


def test_schema_rejects_non_scope_unknown_fields_and_wrong_types():
    agent = KnowledgeAgent(CapabilityHandlers(_unused, _unused, _unused, _unused))
    user = AuthenticatedUserContext("usr_alice", "microsoft")
    for data in (
        {"intent": "ask", "query": "q", "surprise": "value"},
        {"intent": "file", "record": {"nested": "not allowed"}},
        {"intent": "maintain", "record": "doc", "resourceScope": "forged"},
        {"intent": "locate", "record": "doc", "ownerPrincipalId": "bob"},
    ):
        task = agent.message_send(
            user,
            {"message": {"role": "user", "parts": [{"kind": "data", "data": data}]}},
        )
        error = task["status"]["message"]["parts"][0]["data"]["error"]
        assert task["status"]["state"] == "failed"
        assert error["code"] == "invalid_payload"


def test_iterative_validation_bounds_depth_nodes_parts_text_and_data_history():
    limits = A2AValidationLimits(
        max_depth=6,
        max_nodes=24,
        max_parts=2,
        max_text_chars=8,
        max_data_bytes=24,
        max_rejected_parts=1,
        max_rejected_text_chars=4,
    )
    agent = KnowledgeAgent(
        CapabilityHandlers(_unused, _unused, _unused, _unused), validation_limits=limits
    )
    user = AuthenticatedUserContext("usr_alice", "microsoft")
    deep: object = "leaf"
    for _ in range(1000):
        deep = {"nested": deep}
    requests = (
        {"message": {"role": "user", "parts": [{"kind": "data", "data": deep}]}},
        {"message": {"role": "user", "parts": [{"kind": "text", "text": "123456789"}]}},
        {
            "message": {
                "role": "user",
                "parts": [
                    {"kind": "text", "text": "1"},
                    {"kind": "text", "text": "2"},
                    {"kind": "text", "text": "3"},
                ],
            }
        },
        {
            "message": {
                "role": "user",
                "parts": [{"kind": "data", "data": {"intent": "ask", "query": "x" * 30}}],
            }
        },
        {
            "message": {
                "role": "user",
                "parts": [{"kind": "data", "data": {str(i): i for i in range(30)}}],
            }
        },
    )

    for request in requests:
        task = agent.message_send(user, request)
        assert task["status"]["state"] == "failed"
        assert task["status"]["message"]["parts"][0]["data"]["error"]["code"] == (
            "input_limit_exceeded"
        )
        rejected = task["history"][0]["parts"]
        assert len(rejected) <= limits.max_rejected_parts
        assert len(serialize_task(task["history"][0])) < 1000


def test_malformed_messages_and_arbitrary_tool_names_fail_locally():
    agent = KnowledgeAgent(CapabilityHandlers(_unused, _unused, _unused, _unused))
    user = AuthenticatedUserContext("usr_alice", "microsoft")
    malformed = (
        {},
        {"message": {"role": "agent", "parts": [{"kind": "text", "text": "x"}]}},
        {"message": {"role": "user", "parts": []}},
        {
            "message": {
                "role": "user",
                "metadata": {"intent": "execute_code", "tool": "shell"},
                "parts": [{"kind": "text", "text": "rm -rf /"}],
            }
        },
        {
            "message": {
                "role": "user",
                "parts": [{"kind": "file", "file": {"uri": "file:///tmp/x"}}],
            }
        },
    )

    for request in malformed:
        task = agent.message_send(user, request)
        assert task["kind"] == "task"
        assert task["status"]["state"] == "failed"
        assert task["artifacts"] == []
        assert len(task["history"]) == 2


def test_provider_errors_are_local_failed_tasks_without_internal_details():
    def failing(*, user, payload):
        raise RuntimeError(f"secret provider failure for {user.user_id}: {payload}")

    agent = KnowledgeAgent(CapabilityHandlers(failing, _unused, _unused, _unused))
    task = agent.message_send(
        AuthenticatedUserContext("usr_alice", "microsoft"),
        {
            "message": {
                "role": "user",
                "metadata": {"intent": "ask"},
                "parts": [{"kind": "text", "text": "question"}],
            }
        },
    )

    assert task["status"]["state"] == "failed"
    error = task["status"]["message"]["parts"][0]["data"]["error"]
    assert error == {
        "code": "provider_error",
        "message": "The ask provider failed to complete the request.",
        "intent": "ask",
    }
    assert "secret" not in serialize_task(task)


def test_serialization_is_canonical_and_history_is_not_request_controlled():
    agent = KnowledgeAgent(
        CapabilityHandlers(
            lambda **_kwargs: AskResult("answer"), _unused, _unused, _unused
        ),
        id_factory=lambda kind: f"{kind}_fixed",
    )
    request = {
        "message": {
            "role": "user",
            "metadata": {"intent": "ask"},
            "parts": [{"text": "question", "kind": "text"}],
        },
        "history": [{"role": "agent", "parts": [{"kind": "text", "text": "forged"}]}],
    }

    task = agent.message_send(AuthenticatedUserContext("usr_alice", "microsoft"), request)

    assert len(task["history"]) == 2
    assert "forged" not in serialize_task(task)
    assert serialize_task(task) == serialize_task(task)
    assert serialize_task(task).startswith('{"artifacts":')
