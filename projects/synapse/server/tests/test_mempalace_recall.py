import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from synapse.mempalace_recall import MemPalaceRecallAdapter


class FakeTransport:
    def __init__(self, response):
        self.response = response
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def rpc_result(payload):
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [{"type": "text", "text": json.dumps(payload)}],
                "isError": False,
            },
        }
    )


def test_recall_parses_both_json_layers_and_preserves_verbatim_content_and_provenance():
    content = "  First line\n\nSecond line  "
    item = {
        "drawer_id": "memory-7",
        "text": content,
        "similarity": 0.875,
        "distance": 0.125,
        "effective_distance": 0.11,
        "bm25_score": 1.2,
        "closet_boost": 0.35,
        "matched_via": "drawer",
        "wing": "personal",
        "room": "journal",
        "source_path": "/palace/journal/session.jsonl",
        "created_at": "2026-08-20T10:00:00Z",
    }
    transport = FakeTransport(rpc_result({"results": [item], "query_time_ms": 3}))

    result = MemPalaceRecallAdapter(transport).recall("remember this", limit=5)

    assert result.failure is None
    assert len(result.hits) == 1
    hit = result.hits[0]
    assert hit.provider == "mempalace"
    assert hit.provider_id == "memory-7"
    assert hit.content == content
    assert hit.native_score == {
        "similarity": 0.875,
        "distance": 0.125,
        "effective_distance": 0.11,
        "bm25_score": 1.2,
        "closet_boost": 0.35,
        "matched_via": "drawer",
    }
    assert hit.provenance["drawer_id"] == "memory-7"
    assert hit.provenance["source_path"] == "/palace/journal/session.jsonl"
    assert hit.provenance["item"] == item
    assert hit.provenance["inner_payload"]["query_time_ms"] == 3
    assert hit.provenance["outer_response"]["jsonrpc"] == "2.0"
    assert hit.provenance["inner_text"] == json.dumps({"results": [item], "query_time_ms": 3})
    assert hit.provenance["raw_outer_response"] == transport.response
    assert hit.provenance["request"] == transport.requests[0]
    assert transport.requests == [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "mempalace_search",
                "arguments": {"query": "remember this", "limit": 5},
            },
        }
    ]


@pytest.mark.parametrize(
    ("response", "stage", "code"),
    [
        (RuntimeError("stdio closed"), "transport", "transport_error"),
        ("not-json", "outer_json", "invalid_outer_json"),
        (
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "error": {"code": -32603, "message": "backend unavailable", "data": {"retry": True}},
                }
            ),
            "json_rpc",
            "rpc_error",
        ),
        (
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {"content": [{"type": "text", "text": "not-inner-json"}]},
                }
            ),
            "inner_json",
            "invalid_inner_json",
        ),
        (
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {"content": {"type": "text", "text": "{}"}},
                }
            ),
            "json_rpc",
            "invalid_rpc_result",
        ),
        (
            rpc_result({"results": ["not-an-object"]}),
            "payload",
            "invalid_recall_payload",
        ),
    ],
)
def test_recall_returns_provider_local_structured_failures(response, stage, code):
    result = MemPalaceRecallAdapter(FakeTransport(response)).recall("query")

    assert result.provider == "mempalace"
    assert result.hits == ()
    assert result.failure is not None
    assert result.failure.provider == "mempalace"
    assert result.failure.stage == stage
    assert result.failure.code == code
    assert result.failure.message


def test_adapter_cannot_be_redirected_to_a_mutating_tool():
    with pytest.raises(TypeError):
        MemPalaceRecallAdapter(FakeTransport(rpc_result({"results": []})), tool_name="delete")


def test_mcp_is_error_is_a_structured_provider_failure():
    response = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [{"type": "text", "text": "permission denied"}],
                "isError": True,
            },
        }
    )

    result = MemPalaceRecallAdapter(FakeTransport(response)).recall("query")

    assert result.failure is not None
    assert result.failure.code == "tool_error"
    assert result.failure.details["text"] == "permission denied"


@pytest.mark.parametrize(
    ("jsonrpc", "response_id"),
    [("1.0", 1), (None, 1), ("2.0", 2), ("2.0", True)],
)
def test_recall_rejects_wrong_jsonrpc_version_or_non_exact_request_id(jsonrpc, response_id):
    response = json.loads(rpc_result({"results": []}))
    if jsonrpc is None:
        response.pop("jsonrpc")
    else:
        response["jsonrpc"] = jsonrpc
    response["id"] = response_id

    result = MemPalaceRecallAdapter(FakeTransport(json.dumps(response))).recall("query")

    assert result.failure is not None
    assert result.failure.code == "invalid_rpc_envelope"
    assert result.failure.stage == "json_rpc"


def test_concurrent_recalls_allocate_unique_request_ids():
    class SlowInt(int):
        def __add__(self, other):
            time.sleep(0.005)
            return SlowInt(super().__add__(other))

    requests = []

    def transport(request):
        requests.append(request)
        return {
            "jsonrpc": "2.0",
            "id": request["id"],
            "result": {
                "content": [{"type": "text", "text": json.dumps({"results": []})}],
                "isError": False,
            },
        }

    adapter = MemPalaceRecallAdapter(transport)
    adapter._next_id = SlowInt(1)

    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(adapter.recall, [f"query-{index}" for index in range(32)]))

    assert all(result.failure is None for result in results)
    assert sorted(request["id"] for request in requests) == list(range(1, 33))


def test_inner_mempalace_error_payload_is_a_tool_failure():
    inner_error = {"error": {"code": "search_failed", "message": "index unavailable"}}

    result = MemPalaceRecallAdapter(FakeTransport(rpc_result(inner_error))).recall("query")

    assert result.failure is not None
    assert result.failure.code == "tool_error"
    assert result.failure.stage == "tool"
    assert result.failure.message == "index unavailable"
    assert result.failure.details == inner_error["error"]
