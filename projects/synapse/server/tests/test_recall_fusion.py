import pytest

from synapse.mempalace_recall import (
    ProviderFailure,
    ProviderRecallResult,
    RecallHit,
)
from synapse.recall_fusion import fuse_recall_results


def hit(provider, provider_id, content, native_score):
    return RecallHit(
        provider=provider,
        provider_id=provider_id,
        content=content,
        native_score=native_score,
        provenance={"provider": provider, "raw": {"id": provider_id}},
    )


def test_rrf_uses_only_provider_local_rank_with_k_60_and_deterministic_ties():
    synapse = ProviderRecallResult(
        provider="synapse",
        hits=(
            hit("synapse", "s1", "synapse first", -9999),
            hit("synapse", "s2", "synapse second", 9999),
        ),
    )
    mempalace = ProviderRecallResult(
        provider="mempalace",
        hits=(
            hit("mempalace", "m1", "memory first", 0.00001),
            hit("mempalace", "m2", "memory second", 1.0),
        ),
    )

    fused = fuse_recall_results([mempalace, synapse])

    assert [(item.hit.provider, item.hit.provider_id) for item in fused.hits] == [
        ("synapse", "s1"),
        ("mempalace", "m1"),
        ("synapse", "s2"),
        ("mempalace", "m2"),
    ]
    assert fused.hits[0].rrf_score == pytest.approx(1 / 61)
    assert fused.hits[2].rrf_score == pytest.approx(1 / 62)
    assert [item.provider_rank for item in fused.hits] == [1, 1, 2, 2]


def test_fusion_preserves_duplicate_content_and_complete_hit_provenance():
    first = hit("synapse", "same-id", "identical", 0.9)
    second = hit("mempalace", "same-id", "identical", 12.3)

    fused = fuse_recall_results(
        [
            ProviderRecallResult(provider="synapse", hits=(first,)),
            ProviderRecallResult(provider="mempalace", hits=(second,)),
        ]
    )

    assert len(fused.hits) == 2
    assert fused.hits[0].hit is first
    assert fused.hits[1].hit is second
    assert fused.hits[0].hit.provenance == {"provider": "synapse", "raw": {"id": "same-id"}}
    assert fused.hits[1].hit.provenance == {
        "provider": "mempalace",
        "raw": {"id": "same-id"},
    }


def test_failed_provider_does_not_hide_available_results():
    failure = ProviderFailure(
        provider="mempalace",
        code="transport_error",
        stage="transport",
        message="offline",
    )
    fused = fuse_recall_results(
        [
            ProviderRecallResult(
                provider="synapse", hits=(hit("synapse", "s1", "available", 0.4),)
            ),
            ProviderRecallResult(provider="mempalace", failure=failure),
        ]
    )

    assert [item.hit.content for item in fused.hits] == ["available"]
    assert fused.failures == (failure,)
    assert fused.available_providers == ("synapse",)


def test_fusion_rejects_duplicate_provider_result_lists():
    with pytest.raises(ValueError, match="duplicate provider"):
        fuse_recall_results(
            [
                ProviderRecallResult(provider="synapse"),
                ProviderRecallResult(provider="synapse"),
            ]
        )


def test_fusion_rejects_hits_labeled_as_a_different_provider():
    mismatched = ProviderRecallResult(
        provider="synapse",
        hits=(hit("mempalace", "m1", "wrong list", 0.5),),
    )

    with pytest.raises(ValueError, match="hit provider"):
        fuse_recall_results([mismatched])
