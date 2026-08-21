"""Read-only, per-user retrieval and grounded ASK orchestration."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import quote

from .a2a_knowledge_agent import AskResult, AuthenticatedUserContext, Citation
from .agent_harness import AgentHarness, RetrievedContent
from .mempalace_recall import ProviderFailure, ProviderRecallResult, RecallHit
from .recall_fusion import FusedRecallHit, fuse_recall_results

_SOURCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,255}$")
_CITATION_RE = re.compile(r"\[([A-Za-z0-9][A-Za-z0-9_.:@-]{0,255})\]")


@dataclass(frozen=True, slots=True)
class SynapseSemanticHit:
    """A raw result from a user's Synapse semantic/wiki recall backend."""

    source_id: str
    content: str
    uri: str | None = None
    title: str | None = None
    score: Any = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class GeneratedAnswer:
    """Bounded generator output with explicit evidence IDs."""

    text: str
    citation_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class KnowledgeRuntimeLimits:
    max_query_chars: int = 4_096
    provider_limit: int = 8
    max_hits: int = 12
    max_excerpt_chars: int = 600
    max_answer_chars: int = 4_000
    max_prompt_chars: int = 24_000
    max_citations: int = 64
    max_citation_id_bytes: int = 4_096

    def __post_init__(self) -> None:
        values = (
            self.max_query_chars,
            self.provider_limit,
            self.max_hits,
            self.max_excerpt_chars,
            self.max_answer_chars,
            self.max_prompt_chars,
            self.max_citations,
            self.max_citation_id_bytes,
        )
        if any(isinstance(value, bool) or not isinstance(value, int) or value <= 0 for value in values):
            raise ValueError("knowledge runtime limits must be positive integers")


class SynapseRecallBackend(Protocol):
    def recall(
        self, *, user: AuthenticatedUserContext, query: str, limit: int
    ) -> Sequence[SynapseSemanticHit | Mapping[str, Any]] | ProviderRecallResult: ...


class MemPalaceRecallBackend(Protocol):
    def recall(
        self, *, user: AuthenticatedUserContext, query: str, limit: int
    ) -> ProviderRecallResult: ...


class AgentHarnessProvider(Protocol):
    def __call__(self, user: AuthenticatedUserContext) -> AgentHarness: ...


class KnowledgeRuntimeError(RuntimeError):
    """A safe, provider-detail-free ASK failure."""


_LOCAL_MODEL_SYSTEM_RULE = (
    "Return only one strict JSON object with exactly these fields: "
    '{"answer":string,"citation_ids":string[]}. Do not call tools, include '
    "prose outside the object, or add fields."
)
_JSON_FENCE_RE = re.compile(r"\A\s*```json\s*\n(.*?)\n```\s*\Z", re.DOTALL)
_MAX_LOCAL_MODEL_TOKENS = 16_384


class LocalModelGenerator:
    """Strict adapter for an injected OpenAI-compatible chat-completions client."""

    def __init__(
        self,
        client: Any,
        *,
        model: str,
        max_tokens: int,
        max_response_chars: int = 32_768,
        max_response_bytes: int = 65_536,
        max_citations: int = 64,
        max_citation_id_bytes: int = 4_096,
    ) -> None:
        if not isinstance(model, str) or not model.strip():
            raise ValueError("local model must be a non-empty string")
        if (
            isinstance(max_tokens, bool)
            or not isinstance(max_tokens, int)
            or not 1 <= max_tokens <= _MAX_LOCAL_MODEL_TOKENS
        ):
            raise ValueError(
                f"local model max_tokens must be between 1 and {_MAX_LOCAL_MODEL_TOKENS}"
            )
        self._client = client
        self._model = model
        self._max_tokens = max_tokens
        response_limits = (
            max_response_chars,
            max_response_bytes,
            max_citations,
            max_citation_id_bytes,
        )
        if any(
            isinstance(value, bool) or not isinstance(value, int) or value <= 0
            for value in response_limits
        ):
            raise ValueError("local model response limits must be positive integers")
        self._max_response_chars = max_response_chars
        self._max_response_bytes = max_response_bytes
        self._max_citations = max_citations
        self._max_citation_id_bytes = max_citation_id_bytes

    def generate(self, prompt: str, *, max_chars: int) -> GeneratedAnswer:
        if not isinstance(prompt, str):
            raise TypeError("local model prompt must be a string")
        if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars <= 0:
            raise ValueError("local model max_chars must be a positive integer")
        succeeded, response = self._request(prompt)
        if not succeeded:
            raise KnowledgeRuntimeError("local model request failed") from None
        generated = self._decode(response, max_chars)
        if generated is None:
            raise KnowledgeRuntimeError("local model returned invalid output") from None
        return generated

    def _request(self, prompt: str) -> tuple[bool, Any]:
        try:
            response = self._client.chat.completions.create(
                model=self._model,
                messages=[
                    {"role": "system", "content": _LOCAL_MODEL_SYSTEM_RULE},
                    {"role": "user", "content": prompt},
                ],
                max_tokens=self._max_tokens,
                temperature=0,
                tools=[],
                tool_choice="none",
            )
        except Exception:  # noqa: BLE001 - never expose provider details or chained causes
            return False, None
        return True, response

    def _decode(self, response: Any, max_chars: int) -> GeneratedAnswer | None:
        try:
            if len(response.choices) != 1:
                raise ValueError
            message = response.choices[0].message
            if getattr(message, "tool_calls", None):
                raise ValueError
            content = message.content
            if not isinstance(content, str) or not content.strip():
                raise ValueError
            if (
                len(content) > self._max_response_chars
                or len(content.encode("utf-8")) > self._max_response_bytes
            ):
                raise ValueError
            payload = _parse_generated_json(content)
            if set(payload) != {"answer", "citation_ids"}:
                raise ValueError
            answer = payload["answer"]
            citation_ids = payload["citation_ids"]
            if not isinstance(answer, str) or not answer or len(answer) > max_chars:
                raise ValueError
            if not isinstance(citation_ids, list) or any(
                not isinstance(source_id, str) or not _SOURCE_ID_RE.fullmatch(source_id)
                for source_id in citation_ids
            ):
                raise ValueError
            if len(citation_ids) != len(set(citation_ids)):
                raise ValueError
            if (
                len(citation_ids) > self._max_citations
                or sum(len(source_id.encode("utf-8")) for source_id in citation_ids)
                > self._max_citation_id_bytes
            ):
                raise ValueError
        except Exception:  # noqa: BLE001 - malformed provider output is a safe boundary error
            return None
        return GeneratedAnswer(answer, tuple(citation_ids))


def _parse_generated_json(content: str) -> dict[str, Any]:
    fenced = _JSON_FENCE_RE.fullmatch(content)
    encoded = fenced.group(1) if fenced else content
    if "```" in encoded:
        raise ValueError

    def strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        parsed: dict[str, Any] = {}
        for key, value in pairs:
            if key in parsed:
                raise ValueError
            parsed[key] = value
        return parsed

    payload = json.loads(encoded, object_pairs_hook=strict_object)
    if not isinstance(payload, dict):
        raise TypeError
    return payload


@dataclass(frozen=True, slots=True)
class _Evidence:
    source_id: str
    fused: FusedRecallHit
    uri: str
    title: str
    metadata: Mapping[str, Any]


class KnowledgeRuntime:
    """Answer from fused user-scoped evidence without exposing mutation tools."""

    def __init__(
        self,
        synapse: SynapseRecallBackend,
        mempalace: MemPalaceRecallBackend,
        harness_for_user: AgentHarnessProvider,
        generator: LocalModelGenerator,
        *,
        limits: KnowledgeRuntimeLimits | None = None,
    ) -> None:
        self._synapse = synapse
        self._mempalace = mempalace
        self._harness_for_user = harness_for_user
        self._generator = generator
        self._limits = limits or KnowledgeRuntimeLimits()

    def ask(self, *, user: AuthenticatedUserContext, payload: Mapping[str, Any]) -> AskResult:
        query = self._query(payload)
        synapse_result = self._recall_synapse(user, query)
        palace_result = self._recall_mempalace(user, query)
        fused = fuse_recall_results((synapse_result, palace_result))
        safe_failures = tuple(
            {"provider": failure.provider, "code": failure.code, "stage": failure.stage}
            for failure in fused.failures
        )
        evidence = tuple(
            self._evidence(item, safe_failures)
            for item in fused.hits[: self._limits.max_hits]
        )
        if not evidence:
            return AskResult(
                "I don't have sufficient retrieved evidence to answer that question.", ()
            )

        retrieved = tuple(
            RetrievedContent(
                source_type="wiki" if item.fused.hit.provider == "synapse" else "mempalace",
                source_id=item.source_id,
                content=item.fused.hit.content,
            )
            for item in evidence
        )
        harness_prompt = self._harness_for_user(user).assemble_prompt(retrieved)
        prompt = self._question_prompt(harness_prompt, query, tuple(item.source_id for item in evidence))
        try:
            generated = self._generator.generate(prompt, max_chars=self._limits.max_answer_chars)
        except Exception:  # noqa: BLE001 - redact provider details at the local-model boundary
            raise KnowledgeRuntimeError("local answer generation failed") from None
        return self._grounded_result(generated, evidence)

    def _query(self, payload: Mapping[str, Any]) -> str:
        if not isinstance(payload, Mapping):
            raise TypeError("ask payload must be an object")
        values = [payload.get(name) for name in ("query", "text") if payload.get(name) is not None]
        if len(values) != 1 or not isinstance(values[0], str):
            raise ValueError("ask requires exactly one text query")
        query = values[0].strip()
        if not query:
            raise ValueError("ask query must not be empty")
        if len(query) > self._limits.max_query_chars:
            raise ValueError("ask query exceeds the character limit")
        return query

    def _recall_synapse(
        self, user: AuthenticatedUserContext, query: str
    ) -> ProviderRecallResult:
        try:
            raw = self._synapse.recall(user=user, query=query, limit=self._limits.provider_limit)
            if isinstance(raw, ProviderRecallResult):
                if raw.provider != "synapse":
                    raise ValueError("Synapse backend returned the wrong provider")
                return raw
            hits = tuple(self._normalize_synapse_hit(item) for item in raw)
            return ProviderRecallResult(provider="synapse", hits=hits)
        except Exception as exc:  # noqa: BLE001 - provider failure is preserved locally
            return ProviderRecallResult(
                provider="synapse",
                failure=ProviderFailure("synapse", "recall_error", "recall", str(exc)),
            )

    def _recall_mempalace(
        self, user: AuthenticatedUserContext, query: str
    ) -> ProviderRecallResult:
        try:
            result = self._mempalace.recall(
                user=user, query=query, limit=self._limits.provider_limit
            )
            if not isinstance(result, ProviderRecallResult) or result.provider != "mempalace":
                raise TypeError("MemPalace backend returned an invalid result")
            return result
        except Exception as exc:  # noqa: BLE001 - provider failure is preserved locally
            return ProviderRecallResult(
                provider="mempalace",
                failure=ProviderFailure("mempalace", "recall_error", "recall", str(exc)),
            )

    @staticmethod
    def _normalize_synapse_hit(hit: SynapseSemanticHit | Mapping[str, Any]) -> RecallHit:
        if isinstance(hit, Mapping):
            source_id = hit.get("source_id", hit.get("id"))
            content = hit.get("content", hit.get("text", hit.get("snippet")))
            score = hit.get("score", hit.get("activation"))
            uri = hit.get("uri", hit.get("path"))
            title = hit.get("title")
            explicit_metadata = hit.get("metadata", {})
            if not isinstance(explicit_metadata, Mapping):
                raise TypeError("Synapse recall metadata must be an object")
            metadata = dict(explicit_metadata)
            for key in ("kind", "step", "query_id"):
                if key in hit:
                    metadata[key] = hit[key]
            hit = SynapseSemanticHit(
                source_id=source_id if isinstance(source_id, str) else "",
                content=content if isinstance(content, str) else "",
                uri=uri if isinstance(uri, str) else None,
                title=title if isinstance(title, str) else None,
                score=score,
                metadata=metadata,
            )
        if not isinstance(hit, SynapseSemanticHit):
            raise TypeError("Synapse recall hits must be semantic hit values")
        if not hit.source_id or not hit.content:
            raise ValueError("Synapse recall hit must have source identity and content")
        return RecallHit(
            provider="synapse",
            provider_id=hit.source_id,
            content=hit.content,
            native_score=hit.score,
            provenance={
                "provider": "synapse",
                "source_id": hit.source_id,
                "uri": hit.uri,
                "title": hit.title,
                "metadata": dict(hit.metadata),
            },
        )

    def _evidence(
        self, fused: FusedRecallHit, failures: tuple[dict[str, str], ...]
    ) -> _Evidence:
        hit = fused.hit
        source_id = _stable_source_id(hit)
        provenance = hit.provenance if isinstance(hit.provenance, Mapping) else {}
        raw_metadata = provenance.get("metadata", {})
        metadata = dict(raw_metadata) if isinstance(raw_metadata, Mapping) else {}
        for key in (
            "drawer_id",
            "wing",
            "room",
            "source_file",
            "created_at",
            "authored_at",
        ):
            value = provenance.get(key)
            if key in provenance and (
                isinstance(value, (str, int, float, bool)) or value is None
            ):
                metadata[key] = value
        metadata.update(
            {
                "provider_rank": fused.provider_rank,
                "rrf_score": fused.rrf_score,
                "native_score": hit.native_score,
                "partial_failures": [dict(failure) for failure in failures],
            }
        )
        uri = provenance.get("uri")
        if not isinstance(uri, str) or not uri:
            uri = f"{hit.provider}://recall/{quote(source_id, safe=':@-._')}"
        title = provenance.get("title")
        if not isinstance(title, str) or not title:
            title = f"{hit.provider.title()} recall"
        return _Evidence(source_id, fused, uri, title, metadata)

    def _question_prompt(self, harness_prompt: str, query: str, source_ids: tuple[str, ...]) -> str:
        instruction = {
            "citation_format": "Place [source_id] after every factual claim.",
            "directive": "Use only retrieved evidence. Do not invent facts or request writes.",
            "kind": "ask",
            "query": query,
            "source_ids": list(source_ids),
        }
        encoded = json.dumps(instruction, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        prompt = f"{harness_prompt}\n\nSYNAPSE-ASK-V1 {len(encoded.encode('utf-8'))}:{encoded}"
        if len(prompt) > self._limits.max_prompt_chars:
            raise KnowledgeRuntimeError("assembled ask prompt exceeded its limit")
        return prompt

    def _grounded_result(
        self, generated: GeneratedAnswer, evidence: tuple[_Evidence, ...]
    ) -> AskResult:
        if not isinstance(generated, GeneratedAnswer) or not isinstance(generated.text, str):
            raise KnowledgeRuntimeError("local answer generation returned invalid output")
        answer = generated.text.strip()
        if not answer or len(answer) > self._limits.max_answer_chars:
            raise KnowledgeRuntimeError("local answer generation returned invalid output")
        marker_ids = tuple(_CITATION_RE.findall(answer))
        unique_ids = tuple(dict.fromkeys(marker_ids))
        if unique_ids != generated.citation_ids:
            raise KnowledgeRuntimeError("answer citation markers do not match citation IDs")
        by_id = {item.source_id: item for item in evidence}
        if not marker_ids or any(source_id not in by_id for source_id in marker_ids):
            raise KnowledgeRuntimeError("answer cites unavailable evidence")
        if (
            len(unique_ids) > self._limits.max_citations
            or sum(len(source_id.encode("utf-8")) for source_id in unique_ids)
            > self._limits.max_citation_id_bytes
        ):
            raise KnowledgeRuntimeError("answer citation limits exceeded")
        citations = tuple(
            Citation(
                title=by_id[source_id].title,
                uri=by_id[source_id].uri,
                excerpt=by_id[source_id].fused.hit.content[: self._limits.max_excerpt_chars],
                provider=by_id[source_id].fused.hit.provider,
                source_id=source_id,
                metadata=by_id[source_id].metadata,
            )
            for source_id in unique_ids
        )
        return AskResult(answer, citations)


def _stable_source_id(hit: RecallHit) -> str:
    provider_id = hit.provider_id
    if provider_id is not None:
        candidate = f"{hit.provider}:{provider_id}"
        if _SOURCE_ID_RE.fullmatch(candidate):
            return candidate
    import hashlib

    digest = hashlib.sha256(
        f"{hit.provider}\0{provider_id or ''}\0{hit.content}".encode()
    ).hexdigest()[:24]
    return f"{hit.provider}:{digest}"
