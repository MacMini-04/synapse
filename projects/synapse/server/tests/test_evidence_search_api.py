from __future__ import annotations

from dataclasses import dataclass, field

from fastapi.testclient import TestClient

from synapse.a2a_knowledge_agent import AuthenticatedUserContext
from synapse.evidence_search_api import EvidenceSearchLimits, create_evidence_search_app
from synapse.tenancy import AccountStore


@dataclass
class RecordingBackend:
    hits_by_user: dict[str, list[dict]]
    calls: list[tuple[AuthenticatedUserContext, str, int]] = field(default_factory=list)

    def recall(self, *, user, query, limit):
        self.calls.append((user, query, limit))
        return self.hits_by_user.get(user.user_id, [])


def test_search_returns_raw_direct_source_evidence_for_key_owner(tmp_path):
    accounts = AccountStore(tmp_path / "accounts.db")
    alice = accounts.upsert_user("microsoft", "alice-subject")
    token = accounts.create_api_key(alice.user_id, scopes={"knowledge.search"}).token
    backend = RecordingBackend(
        {
            alice.user_id: [
                {
                    "id": "drive-item-7",
                    "text": "The signed agreement renews on 1 October.",
                    "title": "Signed agreement.docx",
                    "uri": "https://contoso.sharepoint.com/personal/alice/Documents/agreement.docx",
                    "score": 0.91,
                    "kind": "onedrive",
                    "metadata": {"mime_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
                }
            ]
        }
    )
    client = TestClient(create_evidence_search_app(accounts, backend))

    response = client.post(
        "/v1/evidence/search",
        headers={"Authorization": f"Bearer {token}"},
        json={"query": "agreement renewal"},
    )

    assert response.status_code == 200
    assert backend.calls == [
        (AuthenticatedUserContext(alice.user_id, "microsoft"), "agreement renewal", 8)
    ]
    assert response.json() == {
        "hits": [
            {
                "source_id": "synapse:drive-item-7",
                "content": "The signed agreement renews on 1 October.",
                "excerpt": "The signed agreement renews on 1 October.",
                "title": "Signed agreement.docx",
                "uri": "https://contoso.sharepoint.com/personal/alice/Documents/agreement.docx",
                "provider": "synapse",
                "source_kind": "onedrive",
                "metadata": {"mime_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
            }
        ]
    }


def test_search_rejects_cross_user_override_inputs(tmp_path):
    accounts = AccountStore(tmp_path / "accounts.db")
    alice = accounts.upsert_user("microsoft", "alice-subject")
    bob = accounts.upsert_user("microsoft", "bob-subject")
    token = accounts.create_api_key(alice.user_id, scopes={"knowledge.search"}).token
    backend = RecordingBackend({})
    client = TestClient(create_evidence_search_app(accounts, backend))
    headers = {"Authorization": f"Bearer {token}"}

    body_override = client.post(
        "/v1/evidence/search",
        headers=headers,
        json={"query": "private", "user_id": bob.user_id},
    )
    query_override = client.post(
        f"/v1/evidence/search?user_id={bob.user_id}",
        headers=headers,
        json={"query": "private"},
    )

    header_override = client.post(
        "/v1/evidence/search",
        headers={**headers, "X-User-Id": bob.user_id},
        json={"query": "private"},
    )

    assert body_override.status_code == 400
    assert query_override.status_code == 400
    assert header_override.status_code == 400
    assert body_override.json()["error"]["code"] == "invalid_request"
    assert query_override.json()["error"]["code"] == "invalid_request"
    assert header_override.json()["error"]["code"] == "invalid_request"
    assert backend.calls == []


def test_search_requires_dedicated_scope_and_honors_revocation(tmp_path):
    accounts = AccountStore(tmp_path / "accounts.db")
    user = accounts.upsert_user("microsoft", "alice-subject")
    wrong_scope = accounts.create_api_key(user.user_id, scopes={"knowledge.read"})
    revoked = accounts.create_api_key(user.user_id, scopes={"knowledge.search"})
    assert accounts.revoke_api_key(user.user_id, revoked.key_id)
    backend = RecordingBackend({})
    client = TestClient(create_evidence_search_app(accounts, backend))

    missing = client.post("/v1/evidence/search", json={"query": "private"})
    forbidden = client.post(
        "/v1/evidence/search",
        headers={"Authorization": f"Bearer {wrong_scope.token}"},
        json={"query": "private"},
    )
    revoked_response = client.post(
        "/v1/evidence/search",
        headers={"Authorization": f"Bearer {revoked.token}"},
        json={"query": "private"},
    )

    assert missing.status_code == 401
    assert forbidden.status_code == 403
    assert forbidden.json() == {
        "error": {
            "code": "insufficient_scope",
            "message": "The API key lacks the evidence-search scope.",
        }
    }
    assert revoked_response.status_code == 401
    assert backend.calls == []


def test_search_filters_backend_hits_owned_by_another_user(tmp_path):
    accounts = AccountStore(tmp_path / "accounts.db")
    alice = accounts.upsert_user("microsoft", "alice-subject")
    bob = accounts.upsert_user("microsoft", "bob-subject")
    token = accounts.create_api_key(alice.user_id, scopes={"knowledge.search"}).token
    backend = RecordingBackend(
        {
            alice.user_id: [
                {
                    "id": "alice-file",
                    "text": "Alice evidence",
                    "kind": "file",
                    "metadata": {"owner_user_id": alice.user_id},
                },
                {
                    "id": "bob-file",
                    "text": "Bob secret evidence",
                    "kind": "file",
                    "metadata": {"owner_user_id": bob.user_id},
                },
            ]
        }
    )
    client = TestClient(create_evidence_search_app(accounts, backend))

    response = client.post(
        "/v1/evidence/search",
        headers={"Authorization": f"Bearer {token}"},
        json={"query": "evidence"},
    )

    assert response.status_code == 200
    assert [hit["source_id"] for hit in response.json()["hits"]] == ["synapse:alice-file"]
    assert "Bob secret evidence" not in response.text
    assert alice.user_id not in response.text
    assert bob.user_id not in response.text


def test_search_keeps_distinct_direct_sources_and_excludes_wiki_memory(tmp_path):
    accounts = AccountStore(tmp_path / "accounts.db")
    user = accounts.upsert_user("microsoft", "alice-subject")
    token = accounts.create_api_key(user.user_id, scopes={"knowledge.search"}).token
    shared = "The same sentence appears in both source records."
    backend = RecordingBackend(
        {
            user.user_id: [
                {
                    "id": "mail-1",
                    "text": shared,
                    "uri": "outlook://message/mail-1",
                    "title": "Inbox copy",
                    "metadata": {"kind": "outlook", "source_provider": "outlook"},
                },
                {
                    "id": "drive-1",
                    "text": shared,
                    "uri": "onedrive://item/drive-1",
                    "title": "Drive copy",
                    "metadata": {"kind": "onedrive", "source_provider": "onedrive"},
                },
                {"id": "wiki-1", "text": "Wiki synthesis", "kind": "wiki"},
                {"id": "memory-1", "text": "Memory synthesis", "kind": "mempalace"},
            ]
        }
    )
    client = TestClient(create_evidence_search_app(accounts, backend))

    response = client.post(
        "/v1/evidence/search",
        headers={"Authorization": f"Bearer {token}"},
        json={"query": "same sentence", "limit": 4},
    )

    assert response.status_code == 200
    hits = response.json()["hits"]
    assert [hit["source_id"] for hit in hits] == ["synapse:mail-1", "synapse:drive-1"]
    assert [hit["provider"] for hit in hits] == ["outlook", "onedrive"]
    assert [hit["content"] for hit in hits] == [shared, shared]
    assert "Wiki synthesis" not in response.text
    assert "Memory synthesis" not in response.text


def test_search_rejects_ambiguous_and_out_of_bounds_inputs(tmp_path):
    accounts = AccountStore(tmp_path / "accounts.db")
    user = accounts.upsert_user("microsoft", "alice-subject")
    token = accounts.create_api_key(user.user_id, scopes={"knowledge.search"}).token
    backend = RecordingBackend({})
    client = TestClient(create_evidence_search_app(accounts, backend))
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    cases = [
        client.post(
            "/v1/evidence/search",
            headers=headers,
            content='{"query":"first","query":"second"}',
        ),
        client.post(
            "/v1/evidence/search",
            headers=headers,
            json={"query": "bounded", "limit": True},
        ),
        client.post(
            "/v1/evidence/search",
            headers=headers,
            json={"query": "x" * 4_097},
        ),
        client.post(
            "/v1/evidence/search",
            headers={**headers, "Content-Length": "16385"},
            content='{"query":"bounded"}',
        ),
    ]

    assert [response.status_code for response in cases] == [400, 400, 400, 413]
    assert backend.calls == []


def test_search_bounds_results_and_redacts_unsafe_provenance(tmp_path):
    accounts = AccountStore(tmp_path / "accounts.db")
    user = accounts.upsert_user("microsoft", "alice-subject")
    token = accounts.create_api_key(user.user_id, scopes={"knowledge.search"}).token
    backend = RecordingBackend(
        {
            user.user_id: [
                {
                    "id": "safe-file",
                    "text": "0123456789EXTRA",
                    "title": "Indexed report",
                    "uri": "file://indexed/report.pdf",
                    "kind": "file",
                    "metadata": {
                        "filename": "report.pdf",
                        "cursor": "secret-cursor",
                        "access_token": "secret-token",
                        "path": "/Users/alice/private/report.pdf",
                    },
                },
                {
                    "id": "unsafe-file",
                    "text": "abcdefghijk",
                    "uri": "file:///Users/alice/private/secret.txt",
                    "kind": "file",
                },
                {"id": "third", "text": "must not be returned", "kind": "file"},
            ]
        }
    )
    limits = EvidenceSearchLimits(
        max_content_chars=10,
        max_excerpt_chars=4,
        max_limit=2,
        default_limit=2,
    )
    client = TestClient(create_evidence_search_app(accounts, backend, limits=limits))

    response = client.post(
        "/v1/evidence/search",
        headers={"Authorization": f"Bearer {token}"},
        json={"query": "report", "limit": 2},
    )

    assert response.status_code == 200
    hits = response.json()["hits"]
    assert len(hits) == 2
    assert hits[0]["content"] == "0123456789"
    assert hits[0]["excerpt"] == "0123"
    assert hits[0]["uri"] == "file://indexed/report.pdf"
    assert hits[0]["metadata"] == {"filename": "report.pdf"}
    assert hits[1]["uri"] is None
    assert "secret" not in response.text
    assert "must not be returned" not in response.text


def test_search_redacts_backend_type_errors_as_provider_failures(tmp_path):
    accounts = AccountStore(tmp_path / "accounts.db")
    user = accounts.upsert_user("microsoft", "alice-subject")
    token = accounts.create_api_key(user.user_id, scopes={"knowledge.search"}).token

    class FailingBackend:
        def recall(self, **_kwargs):
            raise TypeError("Bearer secret-token at /Users/alice/private/index.db")

    client = TestClient(create_evidence_search_app(accounts, FailingBackend()))

    response = client.post(
        "/v1/evidence/search",
        headers={"Authorization": f"Bearer {token}"},
        json={"query": "report"},
    )

    assert response.status_code == 502
    assert response.json() == {
        "error": {"code": "provider_error", "message": "Evidence search is unavailable."}
    }
    assert "secret-token" not in response.text
    assert "/Users/alice" not in response.text
