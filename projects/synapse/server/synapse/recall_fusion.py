"""Deterministic rank-only fusion for Synapse and MemPalace recall results."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from .mempalace_recall import (
    ProviderFailure,
    ProviderRecallResult,
    RecallHit,
)

DEFAULT_RRF_K = 60
DEFAULT_PROVIDER_ORDER = ("synapse", "mempalace")


@dataclass(frozen=True)
class FusedRecallHit:
    hit: RecallHit
    provider_rank: int
    rrf_score: float


@dataclass(frozen=True)
class FusedRecallResult:
    hits: tuple[FusedRecallHit, ...]
    failures: tuple[ProviderFailure, ...]
    available_providers: tuple[str, ...]
    rrf_k: int = DEFAULT_RRF_K


def fuse_recall_results(
    results: Iterable[ProviderRecallResult],
    *,
    k: int = DEFAULT_RRF_K,
    provider_order: tuple[str, ...] = DEFAULT_PROVIDER_ORDER,
) -> FusedRecallResult:
    """Fuse ranked provider results without interpreting their native scores.

    Every provider hit remains a separate output, including identical IDs or
    content.  RRF is therefore a rank contribution used to interleave result
    lists, not an entity-resolution or deduplication step.
    """
    if k < 1:
        raise ValueError("RRF k must be positive")

    collected = tuple(results)
    seen_providers: set[str] = set()
    for result in collected:
        if result.provider in seen_providers:
            raise ValueError(f"duplicate provider result list: {result.provider}")
        seen_providers.add(result.provider)
        for hit in result.hits:
            if hit.provider != result.provider:
                raise ValueError(
                    f"hit provider {hit.provider!r} does not match result provider "
                    f"{result.provider!r}"
                )
    priority = {provider: index for index, provider in enumerate(provider_order)}

    def provider_key(result: ProviderRecallResult) -> tuple[int, str]:
        return (priority.get(result.provider, len(priority)), result.provider)

    ordered = sorted(enumerate(collected), key=lambda pair: (provider_key(pair[1]), pair[0]))
    fused: list[tuple[FusedRecallHit, int, int]] = []
    failures: list[tuple[ProviderFailure, tuple[int, str], int]] = []
    available: list[str] = []

    sequence = 0
    for original_index, result in ordered:
        pkey = provider_key(result)
        if result.failure is not None:
            failures.append((result.failure, pkey, original_index))
            continue
        if result.provider not in available:
            available.append(result.provider)
        for rank, hit in enumerate(result.hits, start=1):
            fused.append(
                (
                    FusedRecallHit(hit=hit, provider_rank=rank, rrf_score=1.0 / (k + rank)),
                    pkey[0],
                    sequence,
                )
            )
            sequence += 1

    fused.sort(
        key=lambda entry: (
            -entry[0].rrf_score,
            entry[1],
            entry[0].hit.provider,
            entry[0].provider_rank,
            entry[2],
        )
    )
    failures.sort(key=lambda entry: (entry[1], entry[2]))
    return FusedRecallResult(
        hits=tuple(entry[0] for entry in fused),
        failures=tuple(entry[0] for entry in failures),
        available_providers=tuple(available),
        rrf_k=k,
    )
