"""Unit coverage for canonical cross-run production artifact reuse."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, ClassVar, cast
from uuid import UUID, uuid4

import pytest

from cti_app.application import production_context as production_context_module
from cti_app.application import production_extraction, production_workflow
from cti_app.application import production_synthesis as production_synthesis_module
from cti_app.application.diagnostics import DiagnosticsLog
from cti_app.application.model_gateway import ModelExecution, ModelGatewayError, ModelRequest
from cti_app.application.production_artifact_reuse import (
    ProductionArtifactReuseService,
    cross_run_reuse_allowed,
)
from cti_app.application.production_artifact_store import (
    ProductionArtifactStore,
    ProductionReuseStorageUnavailableError,
)
from cti_app.application.production_brief_synthesis import (
    BRIEF_SYNTHESIS_PROMPT_VERSION,
    _source_contains_date,
    brief_timeline_from_extraction,
    build_brief_synthesis_prompt,
)
from cti_app.application.production_extraction import extraction_input_hash
from cti_app.application.production_references import (
    production_reference_corpus_from_json,
)
from cti_app.application.production_relevance import build_relevance_projection
from cti_app.application.production_routing import compute_brief_routing_feasibility
from cti_app.application.production_stages import ReferenceResearchService
from cti_app.application.production_synthesis import (
    ProductionSynthesisExecution,
    SynthesisExecutionStatus,
    build_synthesis_evidence_pack,
    build_synthesis_timeline,
    canonical_extraction_hash,
    extraction_evidence_elements,
    render_synthesis_markdown,
    synthesis_input_hash,
)
from cti_app.application.production_workflow import (
    ProductionWorkflowOrchestrator,
    _complete_assembly_after_qa,
    _references_input_hash,
    production_references_model_run_id,
)
from cti_app.domain import production_routing as production_routing_domain
from cti_app.domain.classification import TLP
from cti_app.domain.collection import CollectionState, SourceCollection, SourceOriginKind
from cti_app.domain.discovery import SourceRole
from cti_app.domain.entities import SourceDocument
from cti_app.domain.model_runs import ModelProvider, ModelRole, ModelRun, ModelUsage
from cti_app.domain.production import (
    PRODUCTION_RECONCILIATION_ERROR_CODE,
    ExtractionProfile,
    ProductionArtifact,
    ProductionArtifactStage,
    ProductionArtifactStatus,
    ProductionEvidenceBasis,
    ProductionInputSnapshot,
    ProductionInputSource,
    ProductionReuseInvalidation,
    ProductionRun,
    ProductionRunStatus,
    ProductionStage,
    SynthesisMode,
)
from cti_app.domain.production_editorial_enrichment import editorial_enrichment_to_json
from cti_app.domain.production_extraction import (
    EXTRACTION_PROFILE_POLICY_VERSION,
    ExtractionEventV1,
    ExtractionFactV1,
    ExtractionIndicatorStatus,
    ExtractionIndicatorV1,
    ExtractionReuseState,
    ProductionExtractionOmissionReason,
    ProductionExtractionOmissionV1,
    ProductionExtractionV1,
    ProductionSourceExtractionV1,
    production_extraction_hashes,
    production_extraction_to_json,
)
from cti_app.domain.production_references import (
    PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
    ProductionReferenceKind,
    ProductionReferenceTier,
    ProductionSourceCriticality,
    ProductionSourceCriticalityReason,
)
from cti_app.domain.production_relevance import (
    RelevanceClassification,
    RelevanceReasonCode,
    relevance_projection_to_json,
)
from cti_app.domain.production_synthesis import (
    EvidenceKind,
    ExtractionEvidenceRefV1,
    SynthesisTimelineEntryV1,
    extraction_evidence_refs_v1,
    production_synthesis_from_json,
)
from cti_app.domain.publication import ArtifactType
from cti_app.domain.publication_kind import PublicationKind
from cti_app.infrastructure.legitimate_services import load_legitimate_services
from tests.editorial_enrichment_support import build_empty_editorial_enrichment
from tests.test_production_synthesis_storage import canonical_pair


class _Artifacts:
    def __init__(self, items: list[ProductionArtifact]) -> None:
        self.items = items
        self.not_before: datetime | None = None
        self.stale: list[tuple[UUID, str]] = []

    async def get_current(self, run_id: UUID, stage: str) -> ProductionArtifact | None:
        matches = [
            item
            for item in self.items
            if item.production_run_id == run_id
            and item.stage.value == stage
            and item.status is not ProductionArtifactStatus.STALE
        ]
        return max(matches, key=lambda item: item.version, default=None)

    async def mark_downstream_stale(self, run_id: UUID, stage: str) -> None:
        self.stale.append((run_id, stage))

    async def mark_stages_stale(self, run_id: UUID, stages: set[str]) -> list[str]:
        self.stale.extend((run_id, stage) for stage in sorted(stages))
        for artifact in self.items:
            if artifact.production_run_id == run_id and artifact.stage.value in stages:
                artifact.status = ProductionArtifactStatus.STALE
        return sorted(stages)

    async def find_reusable(
        self,
        *,
        edition_id: UUID,
        subject_id: UUID,
        stage: str,
        input_hash: str,
        not_before: datetime | None = None,
    ) -> ProductionArtifact | None:
        self.not_before = not_before
        matches = [
            item
            for item in self.items
            if item.subject_id == subject_id
            and item.stage.value == stage
            and item.input_hash == input_hash
            and item.status is ProductionArtifactStatus.VERIFIED
            and item.canonical_blob_id is not None
            and (not_before is None or item.created_at > not_before)
        ]
        return max(matches, key=lambda item: item.created_at, default=None)

    async def list_for_run(self, run_id: UUID) -> list[ProductionArtifact]:
        return [item for item in self.items if item.production_run_id == run_id]

    async def append(self, item: ProductionArtifact) -> None:
        self.items.append(item)


class _Invalidations:
    def __init__(self, items: list[ProductionReuseInvalidation] | None = None) -> None:
        self.items = items or []

    async def list_for_subject(
        self, edition_id: UUID, subject_id: UUID
    ) -> list[ProductionReuseInvalidation]:
        return [
            item
            for item in self.items
            if item.edition_id == edition_id and item.subject_id == subject_id
        ]


class _Uow:
    def __init__(self, artifacts: _Artifacts, invalidations: _Invalidations) -> None:
        self.production_artifacts = artifacts
        self.production_reuse_invalidations = invalidations
        self.commits = 0

    async def __aenter__(self) -> _Uow:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1


class _Store:
    def __init__(self, readable: set[UUID]) -> None:
        self.readable = readable
        self.reads: list[UUID] = []

    async def read_bytes(self, blob_id: UUID) -> bytes:
        self.reads.append(blob_id)
        if blob_id not in self.readable:
            raise FileNotFoundError(blob_id)
        return b"payload"


class _UnavailableStore:
    async def read_bytes(self, blob_id: UUID) -> bytes:
        raise ProductionReuseStorageUnavailableError(f"storage unavailable for {blob_id}")


class _JSONStore(_Store):
    def __init__(self, readable: set[UUID], payload: dict[str, Any]) -> None:
        super().__init__(readable)
        self.payload = payload

    async def read_json(self, blob_id: UUID) -> dict[str, Any]:
        if blob_id not in self.readable:
            raise FileNotFoundError(blob_id)
        return self.payload


class _WorkflowUow:
    def __init__(self, run: ProductionRun) -> None:
        self.production_runs = self
        self.run = run
        self.production_input_snapshots = self

    async def __aenter__(self) -> _WorkflowUow:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def get(self, run_id: UUID) -> ProductionRun | None:
        return self.run if run_id == self.run.id else None

    async def get_by_run(self, run_id: UUID) -> object | None:
        return object() if run_id == self.run.id else None


def _run(*, edition_id: UUID, subject_id: UUID, status: ProductionRunStatus) -> ProductionRun:
    return ProductionRun(
        id=uuid4(),
        edition_id=edition_id,
        subject_id=subject_id,
        status=status,
    )


def _artifact(
    run: ProductionRun,
    *,
    stage: ProductionArtifactStage = ProductionArtifactStage.REFERENCES,
    version: int = 1,
    created_at: datetime | None = None,
    status: ProductionArtifactStatus = ProductionArtifactStatus.VERIFIED,
    canonical_blob_id: UUID | None = None,
    rendered_blob_id: UUID | None = None,
) -> ProductionArtifact:
    return ProductionArtifact(
        id=uuid4(),
        production_run_id=run.id,
        subject_id=run.subject_id,
        stage=stage,
        version=version,
        input_hash="a" * 64,
        status=status,
        raw_blob_id=uuid4(),
        canonical_blob_id=canonical_blob_id or uuid4(),
        rendered_blob_id=rendered_blob_id,
        model_run_id=uuid4(),
        conversation_turn_id=uuid4(),
        created_at=created_at or datetime.now(UTC),
    )


@pytest.mark.asyncio
async def test_cross_run_hit_clones_identity_and_reuses_every_blob() -> None:
    edition_id, subject_id = uuid4(), uuid4()
    source_run = _run(
        edition_id=edition_id,
        subject_id=subject_id,
        status=ProductionRunStatus.READY,
    )
    target_run = _run(
        edition_id=edition_id,
        subject_id=subject_id,
        status=ProductionRunStatus.RUNNING,
    )
    source = _artifact(source_run)
    artifacts = _Artifacts([source])
    uow = _Uow(artifacts, _Invalidations())
    store = _Store({cast(UUID, source.canonical_blob_id)})
    service = ProductionArtifactReuseService(cast(Any, lambda: uow), cast(Any, store))

    result = await service.find_or_reuse(
        run=target_run,
        stage=ProductionArtifactStage.REFERENCES,
        input_hash=source.input_hash,
    )

    assert result is not None and result.reused
    assert result.artifact.id != source.id
    assert result.artifact.production_run_id == target_run.id
    assert result.artifact.reused_from_artifact_id == source.id
    assert result.artifact.canonical_blob_id == source.canonical_blob_id
    assert result.artifact.raw_blob_id == source.raw_blob_id
    assert result.artifact.model_run_id == source.model_run_id
    assert source.reused_from_artifact_id is None
    assert uow.commits == 1


@pytest.mark.asyncio
async def test_missing_required_blob_is_a_miss_and_does_not_append() -> None:
    edition_id, subject_id = uuid4(), uuid4()
    source_run = _run(
        edition_id=edition_id,
        subject_id=subject_id,
        status=ProductionRunStatus.READY,
    )
    target_run = _run(
        edition_id=edition_id,
        subject_id=subject_id,
        status=ProductionRunStatus.RUNNING,
    )
    source = _artifact(source_run)
    artifacts = _Artifacts([source])
    uow = _Uow(artifacts, _Invalidations())
    service = ProductionArtifactReuseService(cast(Any, lambda: uow), cast(Any, _Store(set())))

    result = await service.find_or_reuse(
        run=target_run,
        stage=ProductionArtifactStage.REFERENCES,
        input_hash=source.input_hash,
    )

    assert result is None
    assert artifacts.items == [source]
    assert uow.commits == 0


@pytest.mark.asyncio
async def test_same_run_needs_review_is_not_a_cache_hit() -> None:
    edition_id, subject_id = uuid4(), uuid4()
    run = _run(edition_id=edition_id, subject_id=subject_id, status=ProductionRunStatus.RUNNING)
    current = _artifact(run, status=ProductionArtifactStatus.NEEDS_REVIEW)
    artifacts = _Artifacts([current])
    uow = _Uow(artifacts, _Invalidations())
    service = ProductionArtifactReuseService(
        cast(Any, lambda: uow), cast(Any, _Store({cast(UUID, current.canonical_blob_id)}))
    )

    result = await service.find_or_reuse(
        run=run,
        stage=ProductionArtifactStage.REFERENCES,
        input_hash=current.input_hash,
        allow_cross_run=False,
    )

    assert result is None
    assert uow.commits == 0


@pytest.mark.asyncio
async def test_same_run_verified_artifact_without_required_blob_is_a_miss() -> None:
    edition_id, subject_id = uuid4(), uuid4()
    run = _run(edition_id=edition_id, subject_id=subject_id, status=ProductionRunStatus.RUNNING)
    current = _artifact(run)
    current.canonical_blob_id = None
    artifacts = _Artifacts([current])
    uow = _Uow(artifacts, _Invalidations())
    service = ProductionArtifactReuseService(cast(Any, lambda: uow), cast(Any, _Store(set())))

    result = await service.find_or_reuse(
        run=run,
        stage=ProductionArtifactStage.REFERENCES,
        input_hash=current.input_hash,
        allow_cross_run=False,
    )

    assert result is None
    assert artifacts.items == [current]
    assert uow.commits == 0


@pytest.mark.asyncio
async def test_storage_outage_is_retryable_and_not_a_cache_miss() -> None:
    edition_id, subject_id = uuid4(), uuid4()
    source_run = _run(
        edition_id=edition_id,
        subject_id=subject_id,
        status=ProductionRunStatus.READY,
    )
    target_run = _run(
        edition_id=edition_id,
        subject_id=subject_id,
        status=ProductionRunStatus.RUNNING,
    )
    source = _artifact(source_run)
    artifacts = _Artifacts([source])
    uow = _Uow(artifacts, _Invalidations())
    service = ProductionArtifactReuseService(cast(Any, lambda: uow), cast(Any, _UnavailableStore()))

    with pytest.raises(ProductionReuseStorageUnavailableError) as error:
        await service.find_or_reuse(
            run=target_run,
            stage=ProductionArtifactStage.REFERENCES,
            input_hash=source.input_hash,
        )

    assert error.value.code == "production_reuse_storage_unavailable"
    assert error.value.retryable is True
    assert artifacts.items == [source]
    assert uow.commits == 0


@pytest.mark.asyncio
async def test_storage_outage_stage_is_transient_without_model_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run(edition_id=uuid4(), subject_id=uuid4(), status=ProductionRunStatus.RUNNING)
    run.current_stage = ProductionStage.REFERENCES
    uow = _WorkflowUow(run)

    class SentinelModel:
        called = False

        async def execute(self, *args: object, **kwargs: object) -> object:
            del args, kwargs
            self.called = True
            raise AssertionError("model must not be called while storage is unavailable")

    sentinel = SentinelModel()
    orchestrator = ProductionWorkflowOrchestrator(
        cast(Any, lambda: uow), model_gateway=cast(Any, sentinel)
    )

    async def unavailable(*args: object, **kwargs: object) -> dict[str, Any]:
        del args, kwargs
        raise ProductionReuseStorageUnavailableError("temporary storage outage")

    monkeypatch.setattr(orchestrator, "_execute_references_stage", unavailable)
    result = await orchestrator.execute_stage(run.id, ProductionStage.REFERENCES)

    assert result["status"] == "transient_error"
    assert result["error_code"] == "production_reuse_storage_unavailable"
    assert sentinel.called is False


@pytest.mark.asyncio
async def test_invalidation_cutoff_excludes_old_candidate() -> None:
    edition_id, subject_id = uuid4(), uuid4()
    source_run = _run(
        edition_id=edition_id,
        subject_id=subject_id,
        status=ProductionRunStatus.READY,
    )
    target_run = _run(
        edition_id=edition_id,
        subject_id=subject_id,
        status=ProductionRunStatus.RUNNING,
    )
    source = _artifact(source_run, created_at=datetime.now(UTC) - timedelta(minutes=2))
    invalidation = ProductionReuseInvalidation(
        edition_id=edition_id,
        subject_id=subject_id,
        from_stage=ProductionStage.EXTRACTION,
        actor_id="operator",
        correlation_id="corr",
        occurred_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    artifacts = _Artifacts([source])
    uow = _Uow(artifacts, _Invalidations([invalidation]))
    service = ProductionArtifactReuseService(
        cast(Any, lambda: uow), cast(Any, _Store({cast(UUID, source.canonical_blob_id)}))
    )

    result = await service.find_or_reuse(
        run=target_run,
        stage=ProductionArtifactStage.EXTRACTION,
        input_hash=source.input_hash,
    )

    assert result is None
    assert artifacts.not_before == invalidation.occurred_at


@pytest.mark.asyncio
@pytest.mark.parametrize("canonical_subject_matches", [True, False])
async def test_editorial_enrichment_reuse_validates_canonical_subject(
    canonical_subject_matches: bool,
) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    source_run = _run(
        edition_id=edition_id,
        subject_id=subject_id,
        status=ProductionRunStatus.READY,
    )
    target_run = _run(
        edition_id=edition_id,
        subject_id=subject_id,
        status=ProductionRunStatus.RUNNING,
    )
    source = _artifact(
        source_run,
        stage=ProductionArtifactStage.EDITORIAL_ENRICHMENT,
    )
    payload_subject = subject_id if canonical_subject_matches else uuid4()
    synthesis, extraction = canonical_pair(payload_subject)
    enrichment = build_empty_editorial_enrichment(extraction=extraction, synthesis=synthesis)
    store = _JSONStore(
        {cast(UUID, source.canonical_blob_id)},
        editorial_enrichment_to_json(enrichment),
    )
    artifacts = _Artifacts([source])
    uow = _Uow(artifacts, _Invalidations())
    service = ProductionArtifactReuseService(cast(Any, lambda: uow), cast(Any, store))

    result = await service.find_or_reuse(
        run=target_run,
        stage=ProductionArtifactStage.EDITORIAL_ENRICHMENT,
        input_hash=source.input_hash,
    )

    assert (result is not None) is canonical_subject_matches
    if result is not None:
        assert result.reused is True
        assert result.artifact.reused_from_artifact_id == source.id
        assert result.artifact.model_run_id == source.model_run_id


def test_same_run_cache_has_priority_and_force_only_disables_cross_run() -> None:
    edition_id, subject_id = uuid4(), uuid4()
    run = _run(edition_id=edition_id, subject_id=subject_id, status=ProductionRunStatus.RUNNING)
    run.force_recompute_from_stage = ProductionStage.EXTRACTION

    assert cross_run_reuse_allowed(run, ProductionArtifactStage.REFERENCES)
    assert not cross_run_reuse_allowed(run, ProductionArtifactStage.EXTRACTION)
    assert not cross_run_reuse_allowed(run, ProductionArtifactStage.SYNTHESIS)

    run.force_recompute_from_stage = ProductionStage.EDITORIAL_ENRICHMENT
    assert cross_run_reuse_allowed(run, ProductionArtifactStage.SYNTHESIS)
    assert not cross_run_reuse_allowed(run, ProductionArtifactStage.EDITORIAL_ENRICHMENT)


def test_snapshot_reuse_basis_excludes_research_date() -> None:
    values: dict[str, object] = {
        "production_run_id": uuid4(),
        "subject_id": uuid4(),
        "edition_id": uuid4(),
        "subject_version": 1,
        "subject_title": "Subject",
        "subject_tlp": TLP.CLEAR,
        "selection_decision_id": uuid4(),
        "origin_discovery_subject_id": uuid4(),
        "canonical_discovery_subject_id": uuid4(),
        "discovery_snapshot_id": uuid4(),
        "discovery_snapshot_version": 1,
        "member_candidate_ids": (),
        "discovery_summary": "Description",
        "actor_or_campaign": "Actor",
        "period_start": date(2026, 8, 1),
        "period_end": date(2026, 8, 31),
        "publication_language": "fr",
        "core_sources": (),
        "captured_at": datetime.now(UTC),
    }
    first = ProductionInputSnapshot(**values, research_date=date(2026, 8, 29))
    second_values = dict(values)
    second_values["production_run_id"] = uuid4()
    second = ProductionInputSnapshot(
        **second_values,
        research_date=date(2026, 8, 30),
    )
    assert first.reuse_basis_hash == second.reuse_basis_hash
    assert first.input_hash != second.input_hash
    changed_language = ProductionInputSnapshot(
        **{**values, "production_run_id": uuid4(), "publication_language": "en"},
        research_date=date(2026, 8, 30),
    )
    assert first.reuse_basis_hash != changed_language.reuse_basis_hash
    assert first.input_hash != changed_language.input_hash


def test_references_hash_tracks_functional_snapshot_and_ignores_run_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate_id = uuid4()
    source = ProductionInputSource(
        discovery_candidate_id=candidate_id,
        source_candidate_id=uuid4(),
        canonical_url="https://example.test/article",
        role=SourceRole.PRIMARY,
        title="Article",
        publisher="Publisher",
        published_at=date(2026, 8, 1),
        tlp=TLP.AMBER,
        sensitivity="public",
        external_llm_allowed=True,
    )
    snapshot = ProductionInputSnapshot(
        production_run_id=uuid4(),
        subject_id=uuid4(),
        edition_id=uuid4(),
        subject_version=1,
        subject_title="Subject",
        subject_tlp=TLP.CLEAR,
        selection_decision_id=uuid4(),
        origin_discovery_subject_id=uuid4(),
        canonical_discovery_subject_id=uuid4(),
        discovery_snapshot_id=uuid4(),
        discovery_snapshot_version=1,
        member_candidate_ids=(candidate_id,),
        discovery_summary="Description",
        actor_or_campaign="Actor",
        period_start=date(2026, 8, 1),
        period_end=date(2026, 8, 31),
        publication_language="fr",
        research_date=date(2026, 8, 29),
        core_sources=(source,),
        captured_at=datetime.now(UTC),
    )
    base = _references_input_hash(
        snapshot=snapshot,
        research_date=snapshot.research_date,
    )
    assert base == _references_input_hash(
        snapshot=replace(snapshot, production_run_id=uuid4(), input_hash="", reuse_basis_hash=""),
        research_date=snapshot.research_date,
    )
    # The research date is functional: two runs of the same Subject on two
    # different dates are two different corpus computations.
    assert (
        _references_input_hash(
            snapshot=snapshot,
            research_date=date(2026, 8, 30),
        )
        != base
    )
    for changed in (
        replace(snapshot, discovery_snapshot_version=2, input_hash="", reuse_basis_hash=""),
        replace(snapshot, discovery_summary="Changed", input_hash="", reuse_basis_hash=""),
        replace(
            snapshot,
            core_sources=(replace(source, canonical_url="https://other.test"),),
            input_hash="",
            reuse_basis_hash="",
        ),
        replace(
            snapshot,
            core_sources=(replace(source, publisher="Other publisher"),),
            input_hash="",
            reuse_basis_hash="",
        ),
    ):
        assert (
            _references_input_hash(
                snapshot=changed,
                research_date=changed.research_date,
            )
            != base
        )
    for version_name in (
        "REFERENCES_PROMPT_VERSION",
        "PRODUCTION_REFERENCE_PARSER_VERSION",
        "PRODUCTION_REFERENCE_CORPUS_SCHEMA_VERSION",
        "REFERENCES_ROUTING_POLICY_VERSION",
    ):
        monkeypatch.setattr(production_workflow, version_name, "next")
        assert (
            _references_input_hash(
                snapshot=snapshot,
                research_date=snapshot.research_date,
            )
            != base
        ), version_name
        monkeypatch.undo()


def test_production_references_model_run_id_is_stable_per_run_and_input() -> None:
    run_id = uuid4()
    other_run_id = uuid4()
    references_input_hash = "a" * 64

    identity = production_references_model_run_id(run_id, references_input_hash)

    assert identity == production_references_model_run_id(run_id, references_input_hash)
    assert identity != production_references_model_run_id(other_run_id, references_input_hash)
    assert identity != production_references_model_run_id(run_id, "b" * 64)


def test_extraction_hash_tracks_the_corpus_and_functional_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = extraction_input_hash(references_corpus_hash="b" * 64)
    assert base == extraction_input_hash(references_corpus_hash="b" * 64)
    assert base != extraction_input_hash(references_corpus_hash="c" * 64)
    for version_name in (
        "PRODUCTION_EXTRACTION_SERVICE_VERSION",
        "EXTRACTION_PROFILE_POLICY_VERSION",
        "Q2_EXTRACTION_CONTRACT_VERSION",
        "SOURCE_TEXT_CONTRACT_VERSION",
        "CANONICAL_IOC_RULES_BATCH_PROMPT_VERSION",
        "EXTRACTION_RESPONSE_PARSER_VERSION",
        "ARTIFACT_VERIFIER_VERSION",
        "EXTRACTION_MODEL_POLICY_VERSION",
        "EXTRACTION_ROUTING_POLICY_VERSION",
    ):
        monkeypatch.setattr(production_extraction, version_name, "next")
        assert extraction_input_hash(references_corpus_hash="b" * 64) != base, version_name
        monkeypatch.undo()


def test_synthesis_hash_tracks_extraction_and_every_policy_version() -> None:
    run = _synthesis_run()
    snapshot = _synthesis_snapshot(run)
    extraction = _synthesis_extraction(snapshot, uuid4())
    pack = build_synthesis_evidence_pack(snapshot, extraction)
    base = synthesis_input_hash(snapshot, extraction, pack, "a" * 64)

    assert base == synthesis_input_hash(snapshot, extraction, pack, "a" * 64)
    assert base != synthesis_input_hash(snapshot, extraction, pack, "b" * 64)
    for version in (
        "prompt_version",
        "validator_version",
        "model_policy_version",
        "routing_policy_version",
    ):
        changed = synthesis_input_hash(snapshot, extraction, pack, "a" * 64, **{version: "changed"})
        assert base != changed, version
    changed_extraction = replace(extraction, warnings=("changed",))
    assert base != synthesis_input_hash(snapshot, changed_extraction, pack, "a" * 64)


# --- AW-010 REFERENCES corpus production, persistence and rebuild -----------


_RAW_REFERENCES = """# REFERENCES
editorial-title: Legacy title kept for the temporary projection

## SOURCE S1

title: Core publication
url: https://core.example/report
publisher: Core Publisher
published-at: 2026-08-01
role: relay
editorial-role: context
kind: publication
reason: Duplicates a snapshot core URL

## SOURCE S2

title: Technical annex
url: https://annex.example/iocs
publisher: Annex publisher
published-at: 2026-08-02
role: independent
editorial-role: context
kind: technical_resource
reason: IOC annex for the same incident

## EVENT R1

date: 2026-08-02
sources: S1, S2
text: Legacy event kept for the temporary projection

# UNCERTAINTIES
- kept for the temporary projection
"""


class _BlobStore:
    """In-memory artifact store with real canonical bytes and JSON reads."""

    def __init__(self) -> None:
        self.blobs: dict[UUID, bytes] = {}
        self.sha256s: dict[UUID, str] = {}
        self.reads: list[UUID] = []

    def put(self, content: bytes) -> UUID:
        blob_id = uuid4()
        self.blobs[blob_id] = content
        self.sha256s[blob_id] = hashlib.sha256(content).hexdigest()
        return blob_id

    async def read_bytes(self, blob_id: UUID) -> bytes:
        self.reads.append(blob_id)
        return self.blobs[blob_id]

    async def read_text(self, blob_id: UUID) -> str:
        return (await self.read_bytes(blob_id)).decode("utf-8")

    async def read_json(self, blob_id: UUID) -> dict[str, Any]:
        return cast(dict[str, Any], json.loads((await self.read_bytes(blob_id)).decode("utf-8")))

    async def store_stage_payloads(
        self,
        *,
        raw: str | None = None,
        canonical: dict[str, Any] | None = None,
        rendered: str | None = None,
    ) -> tuple[UUID | None, UUID | None, UUID | None]:
        raw_id = self.put(raw.encode("utf-8")) if raw else None
        canonical_id = (
            self.put(ProductionArtifactStore.canonical_json_bytes(canonical))
            if canonical is not None
            else None
        )
        rendered_id = self.put(rendered.encode("utf-8")) if rendered else None
        return raw_id, canonical_id, rendered_id


class _CollectionsRepository:
    def __init__(self, items: list[SourceCollection] | None = None) -> None:
        self.items = list(items or [])

    async def list_for_subject(self, subject_id: UUID) -> list[SourceCollection]:
        return [item for item in self.items if item.subject_id == subject_id]


class _DocumentsRepository:
    def __init__(self, items: list[Any] | None = None) -> None:
        self.items = list(items or [])

    async def list_for_subject(self, subject_id: UUID) -> list[Any]:
        del subject_id
        return list(self.items)


class _CorpusUow:
    def __init__(
        self,
        artifacts: _Artifacts,
        *,
        collections: list[SourceCollection] | None = None,
        documents: list[Any] | None = None,
    ) -> None:
        self.production_artifacts = artifacts
        self.production_reuse_invalidations = _Invalidations()
        self.source_collections = _CollectionsRepository(collections)
        self.source_documents = _DocumentsRepository(documents)
        self.commits = 0

    async def __aenter__(self) -> _CorpusUow:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1


class _ResearchGateway:
    """A gateway double that counts research submissions."""

    def __init__(self, response: str) -> None:
        self.response = response
        self.requests: list[Any] = []

    async def research(self, request: Any) -> Any:
        self.requests.append(request)
        return SimpleNamespace(
            output_text=self.response,
            run=SimpleNamespace(id=request.run_id),
        )


def _core_snapshot(subject_id: UUID, *urls: str) -> ProductionInputSnapshot:
    core_sources = tuple(
        ProductionInputSource(
            discovery_candidate_id=uuid4(),
            source_candidate_id=uuid4(),
            canonical_url=url,
            role=SourceRole.PRIMARY,
            title=f"Core {index}",
            publisher="Core publisher",
            published_at=date(2026, 8, 1),
            tlp=TLP.AMBER,
            sensitivity="public",
            external_llm_allowed=True,
        )
        for index, url in enumerate(urls, start=1)
    )
    return ProductionInputSnapshot(
        production_run_id=uuid4(),
        subject_id=subject_id,
        edition_id=uuid4(),
        subject_version=1,
        subject_title="Subject",
        subject_tlp=TLP.CLEAR,
        selection_decision_id=uuid4(),
        origin_discovery_subject_id=subject_id,
        canonical_discovery_subject_id=subject_id,
        discovery_snapshot_id=uuid4(),
        discovery_snapshot_version=1,
        member_candidate_ids=tuple(source.discovery_candidate_id for source in core_sources),
        discovery_summary="Description",
        actor_or_campaign="Actor",
        period_start=date(2026, 8, 1),
        period_end=date(2026, 8, 31),
        publication_language="fr",
        research_date=date(2026, 8, 29),
        core_sources=core_sources,
        captured_at=datetime.now(UTC),
    )


def _archived_collection(
    subject_id: UUID, url: str, *, digest: str = "a" * 64
) -> tuple[SourceCollection, Any]:
    collection = SourceCollection(
        subject_id=subject_id,
        edition_id=uuid4(),
        requested_url=url,
        canonical_url=url,
        origin_kind=SourceOriginKind.REFERENCE_RESEARCH,
        proposed_role=SourceRole.PRIMARY,
        state=CollectionState.ARCHIVED,
    )
    document = SimpleNamespace(id=uuid4(), decoded_sha256=digest)
    collection.source_document_id = document.id
    return collection, document


def _corpus_orchestrator(
    monkeypatch: pytest.MonkeyPatch,
    *,
    uow: _CorpusUow,
    store: _BlobStore,
    gateway: Any | None = None,
    collection_service: Any | None = None,
    external_llm_allowed: bool = True,
    use_actual_context: bool = False,
) -> ProductionWorkflowOrchestrator:
    async def production_context(*args: object, **kwargs: object) -> Any:
        del args, kwargs
        return SimpleNamespace(
            subject_title="Subject",
            subject_description="Description",
            actor_info="Actor",
            technical_summary="Summary",
            period_start="2026-08-01",
            period_end="2026-08-31",
            core_sources_text="",
            supporting_sources_text="",
            external_llm_allowed=external_llm_allowed,
            effective_tlp=TLP.CLEAR,
        )

    if use_actual_context:
        monkeypatch.setattr(
            production_workflow,
            "build_subject_production_context",
            production_context_module.build_subject_production_context,
        )
    else:
        monkeypatch.setattr(
            production_workflow, "build_subject_production_context", production_context
        )
    orchestrator = ProductionWorkflowOrchestrator.__new__(ProductionWorkflowOrchestrator)
    factory = cast(Any, lambda: uow)
    orchestrator._uow_factory = factory
    orchestrator._artifact_store = cast(Any, store)
    orchestrator._model_gateway = gateway
    orchestrator._collection_service = collection_service
    orchestrator._diagnostics = DiagnosticsLog(None)
    orchestrator._correlation_id = "-"
    orchestrator._references = ReferenceResearchService(factory, cast(Any, store))
    orchestrator._artifact_reuse = ProductionArtifactReuseService(factory, cast(Any, store))
    return orchestrator


def _run_for(snapshot: ProductionInputSnapshot, *, status: ProductionRunStatus) -> ProductionRun:
    run = ProductionRun(
        subject_id=snapshot.subject_id,
        edition_id=snapshot.edition_id,
        status=status,
    )
    run.research_date = snapshot.research_date
    return run


@pytest.mark.asyncio
async def test_references_stage_is_stateless_and_persists_only_the_corpus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core_url = "https://core.example/report"
    snapshot = _core_snapshot(uuid4(), core_url)
    core_collection, core_document = _archived_collection(
        snapshot.subject_id, core_url, digest="c" * 64
    )
    artifacts = _Artifacts([])
    uow = _CorpusUow(artifacts, collections=[core_collection], documents=[core_document])
    store = _BlobStore()
    gateway = _ResearchGateway(_RAW_REFERENCES)
    run = _run_for(snapshot, status=ProductionRunStatus.RUNNING)
    orchestrator = _corpus_orchestrator(monkeypatch, uow=uow, store=store, gateway=gateway)

    result = await orchestrator._execute_references_stage(run, None, snapshot)

    assert result["status"] == "success", result
    assert result["core_source_count"] == 1
    assert result["technical_source_count"] == 1
    assert result["eligible_source_count"] == 1
    assert result["unavailable_source_count"] == 1
    assert result["warnings"] == ["supporting_source_unavailable:https://annex.example/iocs"]
    # One stateless research request: no conversation, exact retry identity.
    assert len(gateway.requests) == 1
    request = gateway.requests[0]
    assert request.conversation is None
    assert request.web_search is True
    assert request.routing_hint is production_workflow.ModelRoutingHint.WEB_RESEARCH
    assert request.run_id == production_references_model_run_id(
        run.id,
        _references_input_hash(snapshot=snapshot, research_date=run.research_date),
    )

    artifact = max(artifacts.items, key=lambda item: item.version)
    assert artifact.stage is ProductionArtifactStage.REFERENCES
    assert artifact.version == 1
    assert artifact.model_run_id == request.run_id
    assert artifact.metadata["schema_version"] == 1
    assert artifact.metadata["core_source_count"] == 1
    assert artifact.metadata["supporting_source_count"] == 0
    assert artifact.metadata["technical_source_count"] == 1
    assert artifact.metadata["eligible_source_count"] == 1
    assert artifact.metadata["unavailable_source_count"] == 1
    assert artifact.metadata["research_model_run_id"] == str(request.run_id)
    assert (
        artifact.metadata["parser_version"]
        == production_workflow.PRODUCTION_REFERENCE_PARSER_VERSION
    )
    assert "repair_source_index" not in artifact.metadata
    assert "event_count" not in artifact.metadata
    assert "source_count" not in artifact.metadata
    assert artifact.conversation_turn_id is None

    payload = await store.read_json(cast(UUID, artifact.canonical_blob_id))
    assert set(payload) == {
        "schema_version",
        "subject_id",
        "research_date",
        "production_input_hash",
        "research_status",
        "sources",
        "warnings",
    }
    assert payload["production_input_hash"] == snapshot.input_hash
    assert "production_run_id" not in json.dumps(payload)
    corpus = production_reference_corpus_from_json(payload)
    assert [source.tier for source in corpus.sources] == [
        ProductionReferenceTier.CORE,
        ProductionReferenceTier.TECHNICAL,
    ]
    # The core always wins a duplicated URL, including its snapshot role.
    assert corpus.sources[0].role is SourceRole.PRIMARY
    assert corpus.sources[0].proposed_by_model is False
    assert corpus.sources[0].source_document_id == core_document.id
    assert corpus.sources[0].content_sha256 == "c" * 64
    assert corpus.sources[0].eligible_for_extraction is True
    assert corpus.sources[1].proposed_by_model is True
    assert corpus.sources[1].relevance_reason == "IOC annex for the same incident"
    assert corpus.sources[1].eligible_for_extraction is False
    assert await store.read_text(cast(UUID, artifact.raw_blob_id)) == _RAW_REFERENCES
    assert artifacts.stale == [(run.id, "references")]


@pytest.mark.asyncio
async def test_manual_archive_rebuilds_the_corpus_without_a_model_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core_url = "https://core.example/report"
    annex_url = "https://annex.example/iocs"
    snapshot = _core_snapshot(uuid4(), core_url)
    core_collection, core_document = _archived_collection(
        snapshot.subject_id, core_url, digest="c" * 64
    )
    artifacts = _Artifacts([])
    uow = _CorpusUow(artifacts, collections=[core_collection], documents=[core_document])
    store = _BlobStore()
    gateway = _ResearchGateway(_RAW_REFERENCES)
    run = _run_for(snapshot, status=ProductionRunStatus.RUNNING)
    orchestrator = _corpus_orchestrator(monkeypatch, uow=uow, store=store, gateway=gateway)

    first = await orchestrator._execute_references_stage(run, None, snapshot)
    assert first["status"] == "success"
    assert first["eligible_source_count"] == 1
    assert len(gateway.requests) == 1

    noop = await orchestrator._execute_references_stage(run, None, snapshot)
    assert noop["status"] == "cached"
    assert len(artifacts.items) == 1
    assert len(gateway.requests) == 1

    annex_collection, annex_document = _archived_collection(
        snapshot.subject_id, annex_url, digest="e" * 64
    )
    uow.source_collections.items.append(annex_collection)
    uow.source_documents.items.append(annex_document)

    rebuilt = await orchestrator._execute_references_stage(run, None, snapshot)

    assert rebuilt["status"] == "success"
    assert rebuilt["rebuilt"] is True
    assert rebuilt["eligible_source_count"] == 2
    assert rebuilt["unavailable_source_count"] == 0
    # The rebuild replays the RAW, never the model.
    assert len(gateway.requests) == 1
    assert sorted(item.version for item in artifacts.items) == [1, 2]
    current = max(artifacts.items, key=lambda item: item.version)
    corpus = production_reference_corpus_from_json(
        await store.read_json(cast(UUID, current.canonical_blob_id))
    )
    annex = next(source for source in corpus.sources if source.canonical_url == annex_url)
    assert annex.eligible_for_extraction is True
    assert annex.content_sha256 == "e" * 64
    assert annex.source_document_id == annex_document.id
    assert corpus.warnings == ()

    # And a second rebuild of the very same state is a no-op again.
    again = await orchestrator._execute_references_stage(run, None, snapshot)
    assert again["status"] == "cached"
    assert sorted(item.version for item in artifacts.items) == [1, 2]
    assert len(gateway.requests) == 1


@pytest.mark.asyncio
async def test_references_cross_run_reuse_skips_research_entirely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core_url = "https://core.example/report"
    snapshot = _core_snapshot(uuid4(), core_url)
    core_collection, core_document = _archived_collection(
        snapshot.subject_id, core_url, digest="c" * 64
    )
    artifacts = _Artifacts([])
    uow = _CorpusUow(artifacts, collections=[core_collection], documents=[core_document])
    store = _BlobStore()
    gateway = _ResearchGateway(_RAW_REFERENCES)
    first_run = _run_for(snapshot, status=ProductionRunStatus.READY)
    orchestrator = _corpus_orchestrator(monkeypatch, uow=uow, store=store, gateway=gateway)
    await orchestrator._execute_references_stage(first_run, None, snapshot)
    assert len(gateway.requests) == 1
    source_artifact = artifacts.items[0]

    second_run = _run_for(snapshot, status=ProductionRunStatus.RUNNING)
    assert second_run.id != first_run.id

    result = await orchestrator._execute_references_stage(second_run, None, snapshot)

    assert result["status"] == "reused", result
    assert len(gateway.requests) == 1
    cloned = [item for item in artifacts.items if item.production_run_id == second_run.id]
    assert len(cloned) == 1
    assert cloned[0].canonical_blob_id == source_artifact.canonical_blob_id
    payload = await store.read_json(cast(UUID, cloned[0].canonical_blob_id))
    serialized = json.dumps(payload)
    assert str(first_run.id) not in serialized
    assert str(second_run.id) not in serialized


@pytest.mark.asyncio
async def test_no_usable_core_source_is_needs_review_with_a_persisted_corpus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core_url = "https://core.example/report"
    snapshot = _core_snapshot(uuid4(), core_url)
    artifacts = _Artifacts([])
    uow = _CorpusUow(artifacts)
    store = _BlobStore()
    gateway = _ResearchGateway(_RAW_REFERENCES)
    run = _run_for(snapshot, status=ProductionRunStatus.RUNNING)
    orchestrator = _corpus_orchestrator(monkeypatch, uow=uow, store=store, gateway=gateway)

    result = await orchestrator._execute_references_stage(run, None, snapshot)

    assert result["status"] == "needs_review"
    assert result["error_code"] == "references_no_usable_core_source"
    assert result["eligible_source_count"] == 0
    assert len(artifacts.items) == 1
    corpus = production_reference_corpus_from_json(
        await store.read_json(cast(UUID, artifacts.items[0].canonical_blob_id))
    )
    # The corpus is persisted, and both inaccessible sources stay in it.
    assert [source.canonical_url for source in corpus.sources] == [
        core_url,
        "https://annex.example/iocs",
    ]
    assert corpus.warnings == (
        f"core_source_unavailable:{core_url}",
        "supporting_source_unavailable:https://annex.example/iocs",
    )
    assert artifacts.stale == [(run.id, "references")]


@pytest.mark.asyncio
async def test_external_policy_blocks_references_without_a_model_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = _core_snapshot(uuid4(), "https://core.example/report")
    artifacts = _Artifacts([])
    uow = _CorpusUow(artifacts)
    store = _BlobStore()
    gateway = _ResearchGateway(_RAW_REFERENCES)
    run = _run_for(snapshot, status=ProductionRunStatus.RUNNING)
    orchestrator = _corpus_orchestrator(
        monkeypatch,
        uow=uow,
        store=store,
        gateway=gateway,
        external_llm_allowed=False,
    )

    result = await orchestrator._execute_references_stage(run, None, snapshot)

    assert result["status"] == "needs_review"
    assert result["error_code"] == "external_llm_blocked"
    assert gateway.requests == []
    assert artifacts.items == []


@pytest.mark.asyncio
async def test_document_access_policy_blocks_references_before_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://core.example/report"
    snapshot = _core_snapshot(uuid4(), url)
    collection, archived = _archived_collection(snapshot.subject_id, url)
    document = SourceDocument(
        id=archived.id,
        subject_id=snapshot.subject_id,
        blob_id=uuid4(),
        original_name="source.pdf",
        origin="test",
        acquired_at=datetime.now(UTC),
        license_restriction=None,
        tlp=TLP.CLEAR,
        do_not_submit=False,
        external_llm_allowed=False,
        source_collection_id=collection.id,
    )
    artifacts = _Artifacts([])
    uow = _CorpusUow(artifacts, collections=[collection], documents=[document])
    gateway = _ResearchGateway(_RAW_REFERENCES)
    orchestrator = _corpus_orchestrator(
        monkeypatch,
        uow=uow,
        store=_BlobStore(),
        gateway=gateway,
        use_actual_context=True,
    )

    result = await orchestrator._execute_references_stage(
        _run_for(snapshot, status=ProductionRunStatus.RUNNING), None, snapshot
    )

    assert result["status"] == "needs_review"
    assert result["error_code"] == "external_llm_blocked"
    assert gateway.requests == []
    assert artifacts.items == []


@pytest.mark.asyncio
async def test_references_rebuild_never_upgrades_a_legacy_imported_artifact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = _core_snapshot(uuid4(), "https://core.example/report")
    store = _BlobStore()
    raw_id, canonical_id, _ = await store.store_stage_payloads(
        raw="# REFERENCES\n",
        canonical={
            "parser_version": "production-markdown-v4",
            "schema_version": "2",
            "editorial_title": None,
            "sources": [],
            "events": [],
            "uncertainties": [],
        },
    )
    run = _run_for(snapshot, status=ProductionRunStatus.RUNNING)
    imported = ProductionArtifact(
        production_run_id=run.id,
        subject_id=snapshot.subject_id,
        stage=ProductionArtifactStage.REFERENCES,
        version=1,
        input_hash=_references_input_hash(snapshot=snapshot, research_date=run.research_date),
        status=ProductionArtifactStatus.VERIFIED,
        raw_blob_id=raw_id,
        canonical_blob_id=canonical_id,
    )
    artifacts = _Artifacts([imported])
    uow = _CorpusUow(artifacts)
    gateway = _ResearchGateway(_RAW_REFERENCES)
    orchestrator = _corpus_orchestrator(monkeypatch, uow=uow, store=store, gateway=gateway)

    result = await orchestrator._execute_references_stage(run, None, snapshot)

    assert result["status"] == "cached"
    assert result["artifact_id"] == str(imported.id)
    assert artifacts.items == [imported]
    assert gateway.requests == []


@pytest.mark.asyncio
async def test_references_retry_reuses_the_same_model_run_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retry after a lost response must not become a second submission."""
    snapshot = _core_snapshot(uuid4(), "https://core.example/report")
    core_collection, core_document = _archived_collection(
        snapshot.subject_id, "https://core.example/report", digest="c" * 64
    )
    artifacts = _Artifacts([])
    uow = _CorpusUow(artifacts, collections=[core_collection], documents=[core_document])
    store = _BlobStore()

    class FlakyGateway(_ResearchGateway):
        def __init__(self) -> None:
            super().__init__(_RAW_REFERENCES)
            self.failures = 1

        async def research(self, request: Any) -> Any:
            self.requests.append(request)
            if self.failures:
                self.failures -= 1
                raise ModelGatewayError("provider response lost after submission")
            return SimpleNamespace(
                output_text=self.response,
                run=SimpleNamespace(id=request.run_id),
            )

    gateway = FlakyGateway()
    run = _run_for(snapshot, status=ProductionRunStatus.RUNNING)
    orchestrator = _corpus_orchestrator(monkeypatch, uow=uow, store=store, gateway=gateway)

    first = await orchestrator._execute_references_stage(run, None, snapshot)
    assert first["status"] in {"transient_error", "terminal_error"}
    assert artifacts.items == []

    second = await orchestrator._execute_references_stage(run, None, snapshot)

    assert second["status"] == "success"
    assert len(gateway.requests) == 2
    # The same functional run identity, so the gateway can re-read the
    # persisted ModelRun instead of posting the prompt twice.
    assert gateway.requests[0].run_id == gateway.requests[1].run_id
    assert len(artifacts.items) == 1


# --- canonical Synthesis orchestration (AW-012 cutover) ----------------------


class _SynthesisArtifacts:
    """Synthesis may read extraction plus its exact relevance projection."""

    _READABLE_STAGES: ClassVar[frozenset[str]] = frozenset(
        {"extraction", "relevance_projection", "synthesis"}
    )

    def __init__(self, items: list[ProductionArtifact] | None = None) -> None:
        self.items = list(items or [])
        self.requested: list[tuple[UUID, str]] = []
        self.appended: list[ProductionArtifact] = []
        self.stale: list[tuple[UUID, str]] = []

    async def get_current(self, run_id: UUID, stage: str) -> ProductionArtifact | None:
        self.requested.append((run_id, stage))
        if stage not in self._READABLE_STAGES:
            raise AssertionError(f"canonical synthesis must not read the {stage} artifact")
        matches = [
            item
            for item in self.items
            if item.production_run_id == run_id
            and item.stage.value == stage
            and item.status is not ProductionArtifactStatus.STALE
        ]
        return max(matches, key=lambda item: item.version, default=None)

    async def find_reusable(
        self,
        *,
        edition_id: UUID,
        subject_id: UUID,
        stage: str,
        input_hash: str,
        not_before: datetime | None = None,
    ) -> ProductionArtifact | None:
        del edition_id
        matches = [
            item
            for item in self.items
            if item.subject_id == subject_id
            and item.stage.value == stage
            and item.input_hash == input_hash
            and item.status is ProductionArtifactStatus.VERIFIED
            and item.canonical_blob_id is not None
            and (not_before is None or item.created_at > not_before)
        ]
        return max(matches, key=lambda item: item.created_at, default=None)

    async def list_for_run(self, run_id: UUID) -> list[ProductionArtifact]:
        return [item for item in self.items if item.production_run_id == run_id]

    async def append(self, item: ProductionArtifact) -> None:
        self.appended.append(item)
        self.items.append(item)

    async def mark_downstream_stale(self, run_id: UUID, stage: str) -> None:
        self.stale.append((run_id, stage))

    async def mark_stages_stale(self, run_id: UUID, stages: set[str]) -> list[str]:
        self.stale.extend((run_id, stage) for stage in sorted(stages))
        for artifact in self.items:
            if artifact.production_run_id == run_id and artifact.stage.value in stages:
                artifact.status = ProductionArtifactStatus.STALE
        return sorted(stages)


class _SynthesisRuns:
    def __init__(self, runs: dict[UUID, ProductionRun]) -> None:
        self.runs = runs

    async def get(self, run_id: UUID) -> ProductionRun | None:
        return self.runs.get(run_id)

    async def get_for_update(self, run_id: UUID) -> ProductionRun | None:
        return self.runs.get(run_id)

    async def save(self, run: ProductionRun) -> None:
        self.runs[run.id] = run


class _SynthesisSnapshots:
    def __init__(self, snapshots: dict[UUID, ProductionInputSnapshot]) -> None:
        self.snapshots = snapshots

    async def get_by_run(self, run_id: UUID) -> ProductionInputSnapshot | None:
        return self.snapshots.get(run_id)


class _SynthesisDocuments:
    def __init__(self, documents: list[SourceDocument]) -> None:
        self.documents = {document.id: document for document in documents}

    async def get(self, document_id: UUID) -> SourceDocument | None:
        return self.documents.get(document_id)


class _SynthesisCollections:
    async def get(self, _collection_id: UUID) -> SourceCollection | None:
        return None


class _SynthesisBlobs:
    def __init__(self, store: _BlobStore) -> None:
        self.store = store

    async def get(self, blob_id: UUID) -> SimpleNamespace | None:
        sha256 = self.store.sha256s.get(blob_id)
        if sha256 is None:
            return None
        return SimpleNamespace(descriptor=SimpleNamespace(sha256=sha256))


class _SynthesisRoutingDecisions:
    def __init__(self, runs: dict[UUID, ProductionRun]) -> None:
        self.runs = runs
        self.decisions: dict[UUID, Any] = {}

    async def get(self, decision_id: UUID) -> Any | None:
        return self.decisions.get(decision_id)

    async def append_and_adopt(self, decision: Any, *, expected_version: int) -> Any:
        run = self.runs[decision.production_run_id]
        assert run.version == expected_version
        assert run.pipeline_generation == decision.pipeline_generation
        self.decisions[decision.decision_id] = decision
        run.routing_decision_id = decision.decision_id
        run.version += 1
        return decision


class _SynthesisRepairDecisions:
    def __init__(self) -> None:
        self.decisions: tuple[Any, ...] = ()
        self.requested: list[tuple[UUID, UUID]] = []

    async def effective_decisions(self, edition_id: UUID, subject_id: UUID) -> tuple[Any, ...]:
        self.requested.append((edition_id, subject_id))
        return self.decisions


class _SynthesisUow:
    """Only the frozen snapshot, the extraction and its documents are reachable."""

    def __init__(
        self,
        *,
        runs: dict[UUID, ProductionRun],
        snapshots: dict[UUID, ProductionInputSnapshot],
        artifacts: _SynthesisArtifacts,
        store: _BlobStore,
        documents: list[SourceDocument] | None = None,
    ) -> None:
        self.production_runs = _SynthesisRuns(runs)
        self.production_input_snapshots = _SynthesisSnapshots(snapshots)
        self.production_artifacts = artifacts
        self.blobs = _SynthesisBlobs(store)
        self.production_routing_decisions = _SynthesisRoutingDecisions(runs)
        self.production_repair_decisions = _SynthesisRepairDecisions()
        self.production_reuse_invalidations = _Invalidations()
        self.source_documents = _SynthesisDocuments(list(documents or []))
        self.source_collections = _SynthesisCollections()
        self.commits = 0

    async def __aenter__(self) -> _SynthesisUow:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1


class _SynthesisGateway:
    """A drafting gateway double returning text blocks; every request is recorded."""

    def __init__(self, proposal: dict[str, object]) -> None:
        self.proposal = proposal
        self.proposals: list[dict[str, object]] = []
        self.requests: list[ModelRequest] = []
        self.runs: dict[UUID, ModelRun] = {}
        self.outputs: dict[str, bytes] = {}

    def _wire_text(self, proposal: dict[str, object] | None = None) -> str:
        proposal = self.proposal if proposal is None else proposal
        lines: list[str] = []
        title = proposal.get("title")
        if isinstance(title, str):
            lines.extend(("@@TITLE@@", title, "@@END TITLE@@"))
        lines.append("@@LEAD@@")
        lead = cast(list[dict[str, Any]], proposal["lead"])
        for index, claim in enumerate(lead, start=1):
            lines.extend(
                (
                    f"@@CLAIM L{index:03d}@@",
                    f"EVIDENCE: {', '.join(claim['evidence_handles'])}",
                    f"TEXT: {claim['text']}",
                )
            )
        lines.append("@@END LEAD@@")
        sections = cast(list[dict[str, Any]], proposal.get("sections", []))
        for section_index, section in enumerate(sections, start=1):
            section_kind = cast(str, section["kind"])
            lines.extend(
                (
                    f"@@SECTION {section_kind} S{section_index:03d}@@",
                    f"HEADING: {section['heading']}",
                )
            )
            claims = cast(list[dict[str, Any]], section["claims"])
            for claim_index, claim in enumerate(claims, start=1):
                lines.extend(
                    (
                        f"@@CLAIM S{section_index:03d}C{claim_index:03d}@@",
                        f"EVIDENCE: {', '.join(claim['evidence_handles'])}",
                        f"TEXT: {claim['text']}",
                    )
                )
            lines.append("@@END SECTION@@")
        return "\n".join(lines)

    async def draft(
        self, request: ModelRequest, output_schema: object | None = None
    ) -> ModelExecution:
        self.requests.append(request)
        proposal = self.proposals.pop(0) if self.proposals else self.proposal
        text = self._wire_text(proposal)
        raw_bytes = text.encode("utf-8")
        run = ModelRun(
            provider=ModelProvider.OPENAI,
            model_role=ModelRole.DRAFTING,
            requested_model="gpt-5",
            prompt_template_id=request.prompt_template_id,
            prompt_template_version=request.prompt_template_version,
            authorized_input_hash=hashlib.sha256(request.text.encode("utf-8")).hexdigest(),
            evidence_pack_hash=request.evidence_pack_hash,
            parameters=dict(request.parameters),
            id=request.run_id or uuid4(),
        )
        reference = f"model-output://{run.id}"
        run.raw_output_reference = reference
        run.raw_output_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        run.raw_output_chars = len(text)
        run.succeed(
            actual_model_version="gpt-5",
            duration_ms=3,
            usage=ModelUsage(total_tokens=7),
            output_references=(reference,),
            response_id=None,
        )
        self.outputs[reference] = raw_bytes
        self.runs[run.id] = run
        return ModelExecution(run=run, output_text=text)

    async def get_run(self, run_id: UUID) -> ModelRun | None:
        return self.runs.get(run_id)

    async def read_output(self, reference: str, *, max_bytes: int = 10_000_000) -> bytes:
        return self.outputs[reference]

    async def archive_output(self, content: bytes, *, mime_type: str) -> str:
        del mime_type
        reference = f"model-normalized://{len(self.outputs)}"
        self.outputs[reference] = content
        return reference

    async def record_output_diagnostics(self, run_id: UUID, **values: object) -> None:
        run = self.runs[run_id]
        run.normalized_output_reference = values["normalized_reference"]  # type: ignore[assignment]
        run.normalized_output_sha256 = values["normalized_sha256"]  # type: ignore[assignment]
        run.parser_stage = values["parser_stage"]  # type: ignore[assignment]
        run.normalization_version = values["normalization_version"]  # type: ignore[assignment]
        run.transformations = values["transformations"]  # type: ignore[assignment]
        run.validation_errors = values["validation_errors"]  # type: ignore[assignment]


class _RefusingDraftGateway:
    """Exact reuse must never reach the model, so any draft call fails the test."""

    def __init__(self) -> None:
        self.requests: list[ModelRequest] = []

    async def draft(
        self, request: ModelRequest, output_schema: object | None = None
    ) -> ModelExecution:
        self.requests.append(request)
        raise AssertionError("exact synthesis reuse must not submit a drafting request")


def _synthesis_run(
    *, subject_id: UUID | None = None, edition_id: UUID | None = None
) -> ProductionRun:
    run = ProductionRun(
        subject_id=subject_id or uuid4(),
        edition_id=edition_id or uuid4(),
        status=ProductionRunStatus.RUNNING,
    )
    run.current_stage = ProductionStage.SYNTHESIS
    return run


def _synthesis_snapshot(run: ProductionRun) -> ProductionInputSnapshot:
    return ProductionInputSnapshot(
        production_run_id=run.id,
        edition_id=run.edition_id,
        subject_id=run.subject_id,
        subject_version=1,
        subject_title="Frozen subject title",
        subject_tlp=TLP.CLEAR,
        selection_decision_id=uuid4(),
        origin_discovery_subject_id=run.subject_id,
        canonical_discovery_subject_id=run.subject_id,
        discovery_snapshot_id=uuid4(),
        discovery_snapshot_version=1,
        member_candidate_ids=(uuid4(),),
        discovery_summary="A discovery summary.",
        actor_or_campaign="Example actor",
        period_start=date(2026, 1, 1),
        period_end=date(2026, 2, 1),
        publication_language="fr",
        research_date=date(2026, 3, 1),
    )


def _synthesis_source_document(subject_id: UUID, source_id: UUID) -> SourceDocument:
    return SourceDocument(
        id=source_id,
        subject_id=subject_id,
        blob_id=uuid4(),
        original_name="vendor-report.pdf",
        origin="test",
        acquired_at=datetime.now(UTC),
        license_restriction=None,
        tlp=TLP.CLEAR,
        external_llm_allowed=True,
        do_not_submit=False,
    )


def _synthesis_extraction(
    snapshot: ProductionInputSnapshot, source_id: UUID
) -> ProductionExtractionV1:
    source = ProductionSourceExtractionV1(
        source_document_id=source_id,
        canonical_url="https://vendor.example/report",
        content_sha256=hashlib.sha256(b"vendor report").hexdigest(),
        tier=ProductionReferenceTier.CORE,
        kind=ProductionReferenceKind.PUBLICATION,
        role=SourceRole.PRIMARY,
        profile=ExtractionProfile.FULL,
        checkpoint_id=None,
        reuse_state=ExtractionReuseState.FRESH,
        facts=(
            ExtractionFactV1(
                category="malware",
                value="FooRAT",
                attack_id=None,
                context="Initial access",
                evidence_quote="The report identifies FooRAT.",
                evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
                source_document_ids=(source_id,),
            ),
        ),
        events=(
            ExtractionEventV1(
                event_date=date(2026, 7, 2),
                date_text=None,
                text="The campaign began.",
                context="Campaign chronology.",
                evidence_quote="On 2026-07-02 the campaign began.",
                evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
                source_document_ids=(source_id,),
            ),
        ),
        indicators=(
            ExtractionIndicatorV1(
                value="ioc.example",
                artifact_type=ArtifactType.DOMAIN,
                indicator_status=ExtractionIndicatorStatus.CONFIRMED_IOC,
                context="The report identifies this command server.",
                evidence_quote="The report identifies ioc.example as the command server.",
                evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
                source_document_ids=(source_id,),
            ),
        ),
        rules=(),
        uncertainties=("Attribution remains uncertain.",),
    )
    return ProductionExtractionV1(
        schema_version=1,
        subject_id=snapshot.subject_id,
        production_input_hash=snapshot.input_hash,
        references_corpus_hash="b" * 64,
        profile_policy_version=EXTRACTION_PROFILE_POLICY_VERSION,
        sources=(source,),
        omitted_sources=(),
        warnings=(),
    )


def _synthesis_proposal(handles: dict[str, str]) -> dict[str, object]:
    return {
        "lead": [
            {
                "text": "FooRAT was identified.",
                "evidence_handles": [handles["fact"], handles["event"]],
            }
        ],
        "sections": [],
    }


def _article_synthesis_proposal(handles: dict[str, str]) -> dict[str, object]:
    short_claim = "FooRAT was identified."
    fact_handles = [handles["fact"]]
    follow_on_headings = (
        "Contexte et victimologie",
        "Chaîne d'attaque par étapes",
        "Capacités et techniques",
        "Détection et hunting",
    )
    follow_on_sections: list[dict[str, Any]] = []
    for index, heading in enumerate(follow_on_headings):
        text = (
            " ".join([short_claim] * 500) if index == len(follow_on_headings) - 1 else short_claim
        )
        follow_on_sections.append(
            {
                "kind": "technical",
                "heading": heading,
                "claims": [{"text": text, "evidence_handles": fact_handles}],
            }
        )
    overview_labels = ("Victimologie :", "Arsenal :", "Objectif principal :")
    return {
        "lead": [
            {
                "text": "FooRAT was identified.",
                "evidence_handles": [handles["fact"], handles["event"]],
            }
        ],
        "sections": [
            {
                "kind": "overview",
                "heading": "Vue d'ensemble",
                "claims": [
                    {"text": f"{label} FooRAT", "evidence_handles": fact_handles}
                    for label in overview_labels
                ],
            },
            *follow_on_sections,
        ],
    }


def _synthesis_world() -> SimpleNamespace:
    """One canonical extraction, ready for the SYNTHESIS stage."""
    run = _synthesis_run()
    snapshot = _synthesis_snapshot(run)
    source_id = uuid4()
    extraction = _synthesis_extraction(snapshot, source_id)
    document = _synthesis_source_document(run.subject_id, source_id)
    store = _BlobStore()
    extraction_blob_id = store.put(
        ProductionArtifactStore.canonical_json_bytes(production_extraction_to_json(extraction))
    )
    extraction_artifact = ProductionArtifact(
        production_run_id=run.id,
        subject_id=run.subject_id,
        stage=ProductionArtifactStage.EXTRACTION,
        version=1,
        input_hash="c" * 64,
        canonical_blob_id=extraction_blob_id,
    )
    projection = build_relevance_projection(snapshot, extraction)
    projection_blob_id = store.put(
        ProductionArtifactStore.canonical_json_bytes(relevance_projection_to_json(projection))
    )
    projection_artifact = ProductionArtifact(
        production_run_id=run.id,
        subject_id=run.subject_id,
        stage=ProductionArtifactStage.RELEVANCE_PROJECTION,
        version=1,
        input_hash=projection.input_hash,
        canonical_blob_id=projection_blob_id,
    )
    artifacts = _SynthesisArtifacts([extraction_artifact, projection_artifact])
    uow = _SynthesisUow(
        runs={run.id: run},
        snapshots={run.id: snapshot},
        artifacts=artifacts,
        store=store,
        documents=[document],
    )
    pack = build_synthesis_evidence_pack(snapshot, extraction, projection)
    handles = {str(entry["kind"]): str(entry["handle"]) for entry in pack.narrative_evidence}
    gateway = _SynthesisGateway(_article_synthesis_proposal(handles))
    orchestrator = ProductionWorkflowOrchestrator(
        cast(Any, lambda: uow),
        model_gateway=cast(Any, gateway),
        artifact_store=cast(Any, store),
    )
    return SimpleNamespace(
        run=run,
        snapshot=snapshot,
        extraction=extraction,
        source_id=source_id,
        document=document,
        extraction_blob_id=extraction_blob_id,
        extraction_artifact=extraction_artifact,
        projection=projection,
        projection_artifact=projection_artifact,
        artifacts=artifacts,
        uow=uow,
        store=store,
        pack=pack,
        gateway=gateway,
        orchestrator=orchestrator,
    )


def _brief_synthesis_world(
    *,
    with_chronology: bool = True,
    with_contextual_indicator: bool = False,
    external_llm_allowed: bool = True,
    source_date_text: str = "2026-07-02",
    source_quote: str = "Le 2026-07-02, la campagne commence.",
    events: tuple[ExtractionEventV1, ...] | None = None,
) -> SimpleNamespace:
    world = _synthesis_world()
    source = world.extraction.sources[0]
    event_values = (
        tuple(replace(event, source_document_ids=(world.source_id,)) for event in events)
        if events is not None
        else (
            (
                replace(
                    source.events[0],
                    date_text=source_date_text,
                    text="La campagne commence.",
                    context="Chronologie de la campagne.",
                    evidence_quote=source_quote,
                ),
            )
            if with_chronology
            else ()
        )
    )
    source = replace(
        source,
        facts=(
            replace(
                source.facts[0],
                context="accès initial",
                evidence_quote="Le rapport identifie FooRAT.",
            ),
        ),
        events=event_values,
        indicators=(
            (
                ExtractionIndicatorV1(
                    value="context.example",
                    artifact_type=ArtifactType.DOMAIN,
                    indicator_status=ExtractionIndicatorStatus.CONTEXTUAL,
                    context="A contextual domain mentioned in the report.",
                    evidence_quote="The report mentions context.example as context.",
                    evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
                    source_document_ids=(world.source_id,),
                ),
            )
            if with_contextual_indicator
            else ()
        ),
    )
    extraction = replace(world.extraction, sources=(source,))
    extraction_blob_id = world.store.put(
        ProductionArtifactStore.canonical_json_bytes(production_extraction_to_json(extraction))
    )
    extraction_artifact = replace(
        world.extraction_artifact,
        input_hash=canonical_extraction_hash(extraction),
        canonical_blob_id=extraction_blob_id,
    )
    world.artifacts.items[0] = extraction_artifact
    projection = build_relevance_projection(world.snapshot, extraction)
    projection_blob_id = world.store.put(
        ProductionArtifactStore.canonical_json_bytes(relevance_projection_to_json(projection))
    )
    projection_artifact = replace(
        world.projection_artifact,
        input_hash=projection.input_hash,
        canonical_blob_id=projection_blob_id,
    )
    world.artifacts.items[1] = projection_artifact
    world.uow.source_documents.documents[world.document.id] = replace(
        world.document,
        external_llm_allowed=external_llm_allowed,
    )
    world.extraction = extraction
    world.extraction_artifact = extraction_artifact
    world.extraction_blob_id = extraction_blob_id
    world.projection = projection
    world.projection_artifact = projection_artifact
    world.pack = build_synthesis_evidence_pack(world.snapshot, extraction, projection)
    handles = {str(entry["kind"]): str(entry["handle"]) for entry in world.pack.narrative_evidence}
    evidence_handles = [handles["fact"]]
    if "event" in handles:
        evidence_handles.append(handles["event"])
    world.gateway.proposal = {
        "title": "[Groupe] Activité FooRAT observée",
        "lead": [
            {
                "text": (
                    "Le rapport identifie FooRAT et situe le début de la campagne "
                    "au 2 juillet 2026."
                    if "event" in handles
                    else "Le rapport identifie FooRAT."
                ),
                "evidence_handles": evidence_handles,
            }
        ],
        "sections": [],
    }
    return world


@pytest.mark.asyncio
async def test_synthesis_stage_uses_extraction_and_only_its_relevance_projection() -> None:
    world = _synthesis_world()
    for legacy_input in (
        "load_reference_projection",
        "legacy_technical_extraction_from_payload",
        "reference_report_to_json",
    ):
        assert not hasattr(production_workflow, legacy_input)

    result = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)

    assert result["status"] == "success"
    assert result["mode"] == "fresh"
    assert {stage for _, stage in world.artifacts.requested} == {
        "extraction",
        "relevance_projection",
        "synthesis",
    }
    assert not hasattr(world.run, "synthesis_conversation_id")
    assert len(world.gateway.requests) == 1
    request = world.gateway.requests[0]
    assert request.web_search is False
    assert request.conversation is None
    assert request.run_id is not None
    stored = world.artifacts.appended[-1]
    assert stored.stage is ProductionArtifactStage.SYNTHESIS
    assert stored.model_run_id is not None
    assert stored.canonical_blob_id is not None
    canonical = production_synthesis_from_json(
        await world.store.read_json(stored.canonical_blob_id)
    )
    assert canonical.title == f"[vendor.example] {world.snapshot.subject_title}"
    assert "synthesis_title_invalid" in canonical.warnings
    assert canonical.publication_language == "fr"
    assert canonical.lead[0].text == "FooRAT was identified."
    assert canonical.timeline[0].event_date == date(2026, 7, 2)


def _install_source_loss_route(world: SimpleNamespace, repair_decision_id: UUID):
    repair_key = "e" * 64
    source_url = "https://missing.example/report"
    world.extraction_artifact.metadata["deterministic_verification"] = {
        "source_loss_diagnostics": [
            {
                "source_id": None,
                "source_url": source_url,
                "failure_code": "extraction_timeout",
                "tier": ProductionReferenceTier.SUPPORTING.value,
                "source_criticality": ProductionSourceCriticality.CRITICAL.value,
                "criticality_reason": ProductionSourceCriticalityReason.COVERAGE_UNKNOWN.value,
                "criticality_policy_version": PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
            }
        ]
    }
    world.extraction = replace(
        world.extraction,
        omitted_sources=(
            ProductionExtractionOmissionV1(
                canonical_url=source_url,
                tier=ProductionReferenceTier.SUPPORTING,
                collection_state=CollectionState.FAILED_TERMINAL,
                reason=ProductionExtractionOmissionReason.SOURCE_EXTRACTION_FAILED,
                error_code="extraction_timeout",
            ),
        ),
    )
    extraction_blob_id = world.store.put(
        ProductionArtifactStore.canonical_json_bytes(
            production_extraction_to_json(world.extraction)
        )
    )
    world.extraction_artifact = replace(
        world.extraction_artifact,
        canonical_blob_id=extraction_blob_id,
    )
    world.artifacts.items = [
        world.extraction_artifact if item.id == world.extraction_artifact.id else item
        for item in world.artifacts.items
    ]
    world.extraction_blob_id = extraction_blob_id
    world.projection = build_relevance_projection(world.snapshot, world.extraction)
    projection_blob_id = world.store.put(
        ProductionArtifactStore.canonical_json_bytes(relevance_projection_to_json(world.projection))
    )
    world.projection_artifact = replace(
        world.projection_artifact,
        input_hash=world.projection.input_hash,
        canonical_blob_id=projection_blob_id,
    )
    world.artifacts.items = [
        world.projection_artifact if item.id == world.projection_artifact.id else item
        for item in world.artifacts.items
    ]
    diagnostic = production_routing_domain.RoutingCriticalSourceDiagnosticV1(
        source_id=None,
        source_url=source_url,
        failure_code="extraction_timeout",
        tier=ProductionReferenceTier.SUPPORTING.value,
        criticality=ProductionSourceCriticality.CRITICAL,
        criticality_reason=ProductionSourceCriticalityReason.COVERAGE_UNKNOWN.value,
        policy_version=PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
        repair_key=repair_key,
        observed_artifact_id=world.extraction_artifact.id,
        observed_pipeline_generation=world.run.pipeline_generation,
        expected_effective_decision_id=repair_decision_id,
        repair_decision_id=repair_decision_id,
        repair_decision_actor_id="analyst@example.test",
        repair_decision_reason="The source is unavailable and remaining coverage is sufficient.",
        remaining_control_code=(
            production_routing_domain.RoutingRemainingControlCode.NO_ROUTING_BLOCK
        ),
        human_waiver_path=production_routing_domain.RoutingHumanWaiverPath.CONSUMED_BY_ROUTING,
    )
    extraction_input = production_routing_domain.ProductionRoutingArtifactInputV1(
        artifact=world.extraction_artifact,
        artifact_hash=production_extraction_hashes(world.extraction)[0],
        payload=world.extraction,
    )
    relevance_input = production_routing_domain.ProductionRoutingArtifactInputV1(
        artifact=world.projection_artifact,
        artifact_hash=world.projection.projection_hash,
        payload=world.projection,
    )
    route = production_routing_domain.decide_publication_routing(
        production_run_id=world.run.id,
        subject_id=world.run.subject_id,
        pipeline_generation=world.run.pipeline_generation,
        extraction_input=extraction_input,
        relevance_input=relevance_input,
        legitimate_services=load_legitimate_services(),
        decided_at=datetime.now(UTC),
        brief_feasibility=compute_brief_routing_feasibility(
            extraction=world.extraction,
            projection=world.projection,
            snapshot=world.snapshot,
        ),
        critical_source_diagnostics=(diagnostic,),
    )
    world.run.routing_decision_id = route.decision_id
    world.uow.production_routing_decisions.decisions[route.decision_id] = route
    return route, repair_key


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "extraction_artifact_id",
        "extraction_artifact_hash",
        "relevance_artifact_id",
        "relevance_artifact_hash",
    ],
)
async def test_synthesis_rejects_source_loss_route_with_changed_artifact_identity(
    change: str,
) -> None:
    world = _synthesis_world()
    repair_decision_id = uuid4()
    route, repair_key = _install_source_loss_route(world, repair_decision_id)
    world.uow.production_repair_decisions.decisions = (
        SimpleNamespace(id=repair_decision_id, repair_key=repair_key),
    )
    if change == "extraction_artifact_id":
        world.artifacts.items.append(replace(world.extraction_artifact, id=uuid4(), version=2))
        stale_route = route
    elif change == "relevance_artifact_id":
        world.artifacts.items.append(replace(world.projection_artifact, id=uuid4(), version=2))
        stale_route = route
    else:
        stale_route = replace(route, **{change: "f" * 64})
    world.uow.production_routing_decisions.decisions[route.decision_id] = stale_route

    result = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)

    assert result["status"] == "needs_review"
    assert result["error_code"] == "production_routing_decision_stale"
    assert world.gateway.requests == []
    assert world.artifacts.appended == []
    assert all(stage != "references" for _, stage in world.artifacts.requested)


@pytest.mark.asyncio
async def test_synthesis_rejects_source_loss_route_when_repair_decision_was_superseded() -> None:
    world = _synthesis_world()
    consumed_decision_id = uuid4()
    route, repair_key = _install_source_loss_route(world, consumed_decision_id)
    world.uow.production_repair_decisions.decisions = (
        SimpleNamespace(id=uuid4(), repair_key=repair_key),
    )

    result = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)

    assert result["status"] == "needs_review"
    assert result["error_code"] == "production_routing_decision_stale"
    assert world.uow.production_repair_decisions.requested == [
        (world.run.edition_id, world.run.subject_id)
    ]
    assert world.gateway.requests == []
    assert world.artifacts.appended == []
    assert all(stage != "references" for _, stage in world.artifacts.requested)
    assert route.decision_id == world.run.routing_decision_id


@pytest.mark.asyncio
async def test_synthesis_accepts_source_loss_route_when_artifacts_and_repair_decision_match() -> (
    None
):
    world = _synthesis_world()
    repair_decision_id = uuid4()
    _route, repair_key = _install_source_loss_route(world, repair_decision_id)
    world.uow.production_repair_decisions.decisions = (
        SimpleNamespace(id=repair_decision_id, repair_key=repair_key),
    )

    result = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)

    assert result["status"] == "success"
    assert world.uow.production_repair_decisions.requested == [
        (world.run.edition_id, world.run.subject_id)
    ]
    assert len(world.gateway.requests) == 1
    assert len(world.artifacts.appended) == 1
    assert all(stage != "references" for _, stage in world.artifacts.requested)


@pytest.mark.asyncio
async def test_synthesis_retry_re_adopts_valid_source_loss_route_for_downstream_stages() -> None:
    world = _synthesis_world()
    original_generation = world.run.pipeline_generation
    repair_decision_id = uuid4()
    original_route, repair_key = _install_source_loss_route(world, repair_decision_id)
    world.uow.production_repair_decisions.decisions = (
        SimpleNamespace(id=repair_decision_id, repair_key=repair_key),
    )
    world.run.pipeline_generation += 1

    result = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)

    assert result["status"] == "success", result
    assert world.run.routing_decision_id != original_route.decision_id
    rebound = world.uow.production_routing_decisions.decisions[world.run.routing_decision_id]
    assert rebound.pipeline_generation == original_generation + 1
    assert rebound.critical_source_diagnostics[0].repair_decision_id == repair_decision_id
    assert (
        rebound.critical_source_diagnostics[0].observed_pipeline_generation == original_generation
    )
    assert len(world.gateway.requests) == 1
    assert len(world.artifacts.appended) == 1
    assert all(stage != "references" for _, stage in world.artifacts.requested)

    editorial_route = await world.orchestrator._ensure_current_routing_decision(world.run)
    assert editorial_route == rebound
    assembly_result = await _complete_assembly_after_qa(
        world.uow,
        run_id=world.run.id,
        captured_route=rebound,
        qa_result={"passed": True},
    )
    assert assembly_result["status"] == "success"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["artifact", "repair_decision"])
async def test_synthesis_retry_rejects_source_loss_route_if_inputs_or_waiver_changed(
    change: str,
) -> None:
    world = _synthesis_world()
    consumed_decision_id = uuid4()
    route, repair_key = _install_source_loss_route(world, consumed_decision_id)
    effective_decision_id = consumed_decision_id
    if change == "artifact":
        world.artifacts.items.append(replace(world.extraction_artifact, id=uuid4(), version=2))
    else:
        effective_decision_id = uuid4()
    world.uow.production_repair_decisions.decisions = (
        SimpleNamespace(id=effective_decision_id, repair_key=repair_key),
    )
    world.run.pipeline_generation += 1

    result = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)

    assert result["status"] == "needs_review"
    assert result["error_code"] == "production_routing_decision_stale"
    assert world.run.routing_decision_id == route.decision_id
    assert len(world.uow.production_routing_decisions.decisions) == 1
    assert world.gateway.requests == []
    assert world.artifacts.appended == []
    assert all(stage != "references" for _, stage in world.artifacts.requested)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["artifact", "repair_decision"])
async def test_downstream_rejects_re_adopted_route_after_input_or_waiver_changes(
    change: str,
) -> None:
    world = _synthesis_world()
    repair_decision_id = uuid4()
    _route, repair_key = _install_source_loss_route(world, repair_decision_id)
    world.uow.production_repair_decisions.decisions = (
        SimpleNamespace(id=repair_decision_id, repair_key=repair_key),
    )
    world.run.pipeline_generation += 1

    synthesis = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)

    assert synthesis["status"] == "success", synthesis
    if change == "artifact":
        world.artifacts.items.append(replace(world.extraction_artifact, id=uuid4(), version=2))
    else:
        world.uow.production_repair_decisions.decisions = (
            SimpleNamespace(id=uuid4(), repair_key=repair_key),
        )

    assembly = await world.orchestrator._execute_assembly_stage(
        world.run,
        snapshot=world.snapshot,
    )

    assert assembly["status"] == "needs_review"
    assert assembly["error_code"] == "production_routing_decision_stale"


def test_brief_prompt_is_french_and_treats_word_count_as_a_target() -> None:
    prompt = build_brief_synthesis_prompt(
        subject_title="Incident FooRAT",
        publication_language="fr",
        tlp="CLEAR",
        discovery_summary="Résumé de découverte",
        actor_or_campaign="Campagne exemple",
        period_start="2026-01-01",
        period_end="2026-01-31",
        evidence_blocks=(("@@EVIDENCE E001@@", "Extrait source."),),
        reserve_blocks=(),
    )

    assert "Rédige en français" in prompt
    assert "200 à 450 mots" in prompt
    assert "jamais une limite ou un filtre" in prompt
    assert "N'ajoute ni overview, ni catégorie vide, ni liste d'IOC" in prompt
    assert BRIEF_SYNTHESIS_PROMPT_VERSION in prompt


@pytest.mark.parametrize(
    ("event_date", "value"),
    (
        (date(2026, 10, 7), "Wednesday, October 7, 2026, in protest"),
        (date(2026, 10, 7), "October 7 2026"),
        (date(2026, 10, 7), "7 October 2026"),
        (date(2026, 10, 7), "7th October 2026"),
        (date(2026, 10, 7), "7th of October 2026"),
        (date(2026, 10, 7), "October 7th, 2026"),
        (date(2026, 10, 7), "7 octobre 2026"),
        (date(2026, 10, 1), "October 1st, 2026"),
        (date(2026, 10, 2), "October 2nd, 2026"),
        (date(2026, 10, 3), "October 3rd, 2026"),
        (date(2026, 10, 4), "October 4th, 2026"),
        (date(2026, 10, 11), "October 11th, 2026"),
        (date(2026, 10, 21), "October 21st, 2026"),
        (date(2026, 10, 1), "1er octobre 2026"),
        (date(2026, 10, 17), "Saturday, October 17, 2026"),
        (date(2026, 10, 7), "2026-10-07"),
        (date(2026, 10, 7), "07/10/2026"),
        (date(2026, 10, 7), "7/10/2026"),
        (date(2026, 10, 7), "07-10-2026"),
    ),
)
def test_source_contains_date_matches_calendar_date_forms(event_date: date, value: str) -> None:
    assert _source_contains_date(value, event_date)


@pytest.mark.parametrize(
    ("event_date", "value"),
    (
        (date(2026, 10, 7), "October 8, 2026"),
        (date(2026, 10, 7), "November 7, 2026"),
        (date(2026, 10, 7), "October 7, 2025"),
        (date(2026, 10, 7), "17 October 2026"),
        (date(2026, 10, 7), "17th October 2026"),
        (date(2026, 10, 7), "October 17th, 2026"),
        (date(2026, 10, 7), "2026"),
    ),
)
def test_source_contains_date_rejects_partial_or_different_dates(
    event_date: date, value: str
) -> None:
    assert not _source_contains_date(value, event_date)


def test_brief_timeline_requires_source_date_and_caps_at_four_entries() -> None:
    world = _brief_synthesis_world()
    event_ref = next(
        ref
        for ref in extraction_evidence_refs_v1(world.extraction)
        if ref.kind is EvidenceKind.EVENT
    )
    grounded = SynthesisTimelineEntryV1(
        event_date=date(2026, 7, 2),
        date_text=None,
        text="La campagne commence.",
        evidence_refs=(event_ref,),
    )
    fabricated = replace(grounded, event_date=date(2026, 7, 3))
    other_entries = (
        replace(grounded, text="A separate diplomatic meeting took place."),
        replace(grounded, text="A technical report identified another operation."),
        replace(grounded, text="Researchers published additional campaign details."),
        replace(grounded, text="Officials issued a distinct public statement."),
        replace(grounded, text="A separate advisory documented another event."),
    )

    assert brief_timeline_from_extraction(world.extraction, (grounded,)) == (grounded,)
    assert brief_timeline_from_extraction(world.extraction, (fabricated,)) is None
    assert (
        brief_timeline_from_extraction(
            world.extraction,
            other_entries,
        )
        == other_entries[:4]
    )


def _brief_extraction_with_timeline_texts(
    *texts: str,
) -> tuple[ProductionExtractionV1, tuple[ExtractionEvidenceRefV1, ...]]:
    world = _brief_synthesis_world()
    source = world.extraction.sources[0]
    events = tuple(replace(source.events[0], text=text) for text in texts)
    extraction = replace(
        world.extraction,
        sources=(replace(source, events=events),),
    )
    event_refs = tuple(
        ref for ref in extraction_evidence_refs_v1(extraction) if ref.kind is EvidenceKind.EVENT
    )
    return extraction, event_refs


def test_brief_timeline_merges_near_duplicate_text_and_keeps_both_evidence_refs() -> None:
    first_text = (
        "Le gouvernement français convoque l'ambassadeur chinois à Paris après la publication "
        "officielle du rapport détaillé sur les activités diplomatiques le 2 juillet 2026."
    )
    second_text = first_text.replace("après la publication", "après publication")
    extraction, event_refs = _brief_extraction_with_timeline_texts(first_text, second_text)
    entries = tuple(
        SynthesisTimelineEntryV1(
            event_date=date(2026, 7, 2),
            date_text=None,
            text=text,
            evidence_refs=(event_ref,),
        )
        for text, event_ref in zip((first_text, second_text), event_refs, strict=True)
    )

    timeline = brief_timeline_from_extraction(extraction, entries)

    assert timeline == (replace(entries[0], evidence_refs=event_refs),)


def test_brief_timeline_keeps_distinct_same_date_events_separate() -> None:
    first_text = (
        "Le gouvernement français convoque l'ambassadeur chinois à Paris après la publication "
        "officielle du rapport détaillé sur les activités diplomatiques le 2 juillet 2026."
    )
    second_text = first_text.replace("convoque", "rappelle")
    extraction, event_refs = _brief_extraction_with_timeline_texts(first_text, second_text)
    entries = tuple(
        SynthesisTimelineEntryV1(
            event_date=date(2026, 7, 2),
            date_text=None,
            text=text,
            evidence_refs=(event_ref,),
        )
        for text, event_ref in zip((first_text, second_text), event_refs, strict=True)
    )

    assert brief_timeline_from_extraction(extraction, entries) == entries


@pytest.mark.parametrize(
    ("source_date_text", "source_quote"),
    (
        ("July 2, 2026", "July 3, 2026"),
        ("July 3, 2026", "July 2, 2026"),
    ),
)
def test_brief_timeline_requires_quote_and_date_text_to_match_independently(
    source_date_text: str, source_quote: str
) -> None:
    world = _brief_synthesis_world(
        source_date_text=source_date_text,
        source_quote=source_quote,
    )
    event_ref = next(
        ref
        for ref in extraction_evidence_refs_v1(world.extraction)
        if ref.kind is EvidenceKind.EVENT
    )
    entry = SynthesisTimelineEntryV1(
        event_date=date(2026, 7, 2),
        date_text=None,
        text="La campagne commence.",
        evidence_refs=(event_ref,),
    )

    assert brief_timeline_from_extraction(world.extraction, (entry,)) is None


@pytest.mark.parametrize(
    ("source_date_text", "source_quote"),
    (
        ("July 2, 2026", "Thursday, July 2, 2026, in protest"),
        ("2 juillet 2026", "Le 2 juillet 2026"),
    ),
)
def test_brief_timeline_accepts_calendar_dates_in_quote_and_date_text(
    source_date_text: str, source_quote: str
) -> None:
    world = _brief_synthesis_world(
        source_date_text=source_date_text,
        source_quote=source_quote,
    )
    event_ref = next(
        ref
        for ref in extraction_evidence_refs_v1(world.extraction)
        if ref.kind is EvidenceKind.EVENT
    )
    entry = SynthesisTimelineEntryV1(
        event_date=date(2026, 7, 2),
        date_text=None,
        text="La campagne commence.",
        evidence_refs=(event_ref,),
    )

    assert brief_timeline_from_extraction(world.extraction, (entry,)) == (entry,)


@pytest.mark.asyncio
async def test_brief_synthesis_uses_shared_gateway_and_source_dated_timeline() -> None:
    world = _brief_synthesis_world()

    result = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)

    assert result["status"] == "success"
    assert len(world.gateway.requests) == 1
    request = world.gateway.requests[0]
    assert request.prompt_template_version == BRIEF_SYNTHESIS_PROMPT_VERSION
    assert request.metadata["publication_kind"] == "brief"
    assert request.metadata["routing_decision_hash"]
    assert "Rédige en français" in request.text
    stored = world.artifacts.appended[-1]
    assert stored.canonical_blob_id is not None
    canonical = production_synthesis_from_json(
        await world.store.read_json(stored.canonical_blob_id)
    )
    assert canonical.title == "[Groupe] Activité FooRAT observée"
    assert canonical.sections == ()
    assert len(canonical.timeline) == 1
    assert canonical.timeline[0].event_date == date(2026, 7, 2)


@pytest.mark.asyncio
async def test_brief_lead_corrects_a_technical_indicator_handle() -> None:
    world = _brief_synthesis_world(with_contextual_indicator=True)
    indicator_handle = str(world.pack.technical_evidence[0]["handle"])
    fact_handle = str(world.pack.narrative_evidence[0]["handle"])
    world.gateway.proposals = [
        {
            "title": "[Groupe] Activité FooRAT observée",
            "lead": [
                {
                    "text": "Le rapport mentionne context.example.",
                    "evidence_handles": [indicator_handle],
                }
            ],
            "sections": [],
        },
        {
            "title": "[Groupe] Activité FooRAT observée",
            "lead": [
                {
                    "text": "Le rapport identifie FooRAT.",
                    "evidence_handles": [fact_handle],
                }
            ],
            "sections": [],
        },
    ]

    result = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)

    assert result["status"] == "success"
    assert len(world.gateway.requests) == 2
    initial_prompt = world.gateway.requests[0].text
    corrective_instructions = world.gateway.requests[1].text.split(
        "CORRECTIVE BRIEF LEAD EVIDENCE TURN", 1
    )[1]
    assert indicator_handle not in initial_prompt
    assert "handles fact/event du CURRENT EVIDENCE PACK" in initial_prompt
    assert "CURRENT EVIDENCE PACK ou les handles explicitement listés" in (corrective_instructions)
    assert world.gateway.requests[1].metadata["synthesis_corrective_prompt_version"] == (
        "production-brief-synthesis-corrective-v1-lead-evidence"
    )
    assert world.gateway.requests[0].metadata["publication_kind"] == PublicationKind.BRIEF.value
    assert world.run.routing_decision_id is not None
    route = world.uow.production_routing_decisions.decisions[world.run.routing_decision_id]
    assert route.reason_code is production_routing_domain.RoutingReasonCode.NO_SUBJECT_IOC


def _first_observation_events() -> tuple[ExtractionEventV1, ...]:
    dates = [
        date(2017, 10, 31),
        date(2019, 1, 1),
        date(2019, 1, 12),
        date(2019, 10, 30),
        date(2022, 9, 15),
        date(2024, 3, 8),
        date(2026, 7, 15),
    ]
    dates.extend(date(2020, 1, 1) + timedelta(days=index) for index in range(53))
    unique_dates = tuple(dict.fromkeys(dates))
    campaign_names = {
        4: "Victory Against Traitors",
        5: "Tailgate",
        6: "Sail",
    }
    return tuple(
        ExtractionEventV1(
            event_date=event_date,
            date_text=event_date.isoformat(),
            text=(
                "Première observation renseignée pour la campagne "
                f"« {campaign_names.get(index, f'Campaign {index:02}')} » "
                f"({event_date.isoformat()})."
            ),
            context="Date de première observation de la campagne.",
            evidence_quote=f"Première observation le {event_date.isoformat()}.",
            evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
            source_document_ids=(uuid4(),),
        )
        for index, event_date in enumerate(unique_dates)
    )


@pytest.mark.asyncio
async def test_brief_timeline_prefers_grounded_events_cited_by_validated_lead() -> None:
    events = _first_observation_events()
    world = _brief_synthesis_world(events=events)
    event_refs_by_text = {
        str(payload["text"]): ref
        for ref, payload in extraction_evidence_elements(world.extraction)
        if ref.kind is EvidenceKind.EVENT
    }
    cited_refs = tuple(event_refs_by_text[str(events[index].text)] for index in (4, 5, 6))
    handles = tuple(world.pack.handle_for(ref) for ref in cited_refs)
    assert all(handle is not None for handle in handles)
    world.gateway.proposal = {
        "title": "[Groupe] Trois campagnes documentées",
        "lead": [
            {
                "text": ("Le rapport documente Victory Against Traitors, Tailgate et Sail."),
                "evidence_handles": list(handles),
            }
        ],
    }

    result = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)

    assert result["status"] == "success"
    stored = world.artifacts.appended[-1]
    assert stored.canonical_blob_id is not None
    assert world.gateway.requests[0].metadata["synthesis_input_hash"] == stored.input_hash
    canonical = production_synthesis_from_json(
        await world.store.read_json(stored.canonical_blob_id)
    )
    assert [entry.event_date for entry in canonical.timeline] == [
        date(2022, 9, 15),
        date(2024, 3, 8),
        date(2026, 7, 15),
    ]
    assert set(
        canonical.timeline[0].evidence_refs
        + canonical.timeline[1].evidence_refs
        + canonical.timeline[2].evidence_refs
    ) == set(cited_refs)


def test_brief_timeline_fallback_ranks_direct_relevance_then_period_proximity() -> None:
    events = _first_observation_events()
    world = _brief_synthesis_world(events=events)
    ref_by_text = {
        str(payload["text"]): ref
        for ref, payload in extraction_evidence_elements(world.extraction)
        if ref.kind is EvidenceKind.EVENT
    }
    index_by_ref = {ref_by_text[event.text]: index for index, event in enumerate(events)}
    classifications = []
    for item in world.projection.classifications:
        if item.evidence_ref.kind is not EvidenceKind.EVENT:
            classifications.append(item)
            continue
        index = index_by_ref[item.evidence_ref]
        if index < 4:
            classification = RelevanceClassification.CONTEXT
            reason = RelevanceReasonCode.CONTEXT_SOURCE_WITHOUT_RELATION
        elif index in {4, 5}:
            classification = RelevanceClassification.DIRECT
            reason = RelevanceReasonCode.SUBJECT_MATCHED_PRIMARY
        elif index == 7:
            classification = RelevanceClassification.INDETERMINATE
            reason = RelevanceReasonCode.SUBJECT_LINK_NOT_DEMONSTRATED
        elif index == 8:
            classification = RelevanceClassification.OUT_OF_SCOPE
            reason = RelevanceReasonCode.EXPLICIT_OTHER_ACTOR
        elif index == 9:
            classification = RelevanceClassification.COUNTER_INDICATION
            reason = RelevanceReasonCode.EXPLICIT_SUBJECT_DENIAL
        else:
            classification = RelevanceClassification.DIRECT
            reason = RelevanceReasonCode.PRIMARY_CORE_DEFAULT
        classifications.append(replace(item, classification=classification, reason_code=reason))
    projection = replace(world.projection, classifications=tuple(classifications))

    timeline = brief_timeline_from_extraction(
        world.extraction,
        build_synthesis_timeline(world.extraction),
        snapshot=world.snapshot,
        projection=projection,
    )

    assert timeline is not None
    assert [entry.event_date for entry in timeline] == [
        events[index].event_date for index in (59, 4, 5, 6)
    ]
    assert set(ref for entry in timeline for ref in entry.evidence_refs) == {
        ref_by_text[events[index].text] for index in (59, 4, 5, 6)
    }


def _assume_brief_route_feasible(monkeypatch: pytest.MonkeyPatch) -> None:
    """Simulate routing and synthesis disagreeing, to keep the synthesis-side guard covered."""
    import cti_app.application.production_routing as routing_module
    from cti_app.domain.production_routing import BriefRoutingFeasibilityV1

    monkeypatch.setattr(
        routing_module,
        "compute_brief_routing_feasibility",
        lambda **_kwargs: BriefRoutingFeasibilityV1(dated_entry_count=1),
    )


@pytest.mark.asyncio
async def test_brief_without_source_dated_chronology_stops_at_routing_without_call() -> None:
    world = _brief_synthesis_world(with_chronology=False)

    result = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)

    assert result["status"] == "needs_review"
    assert result["error_code"] == "publication_routing_needs_review"
    assert world.gateway.requests == []
    assert world.artifacts.appended == []


@pytest.mark.asyncio
async def test_brief_without_source_dated_chronology_goes_to_review_without_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _assume_brief_route_feasible(monkeypatch)
    world = _brief_synthesis_world(with_chronology=False)

    result = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)

    assert result["status"] == "needs_review"
    assert result["error_code"] == "brief_chronology_unavailable"
    assert result["details"]["diagnostic"] == (
        "brief_timeline_requires_1_to_4_source_dated_entries"
    )
    assert world.gateway.requests == []
    assert world.artifacts.appended == []


@pytest.mark.asyncio
async def test_brief_synthesis_rejects_date_text_absent_from_source_quote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _assume_brief_route_feasible(monkeypatch)
    world = _brief_synthesis_world(source_date_text="2026-07-03")

    result = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)

    assert result["status"] == "needs_review"
    assert result["error_code"] == "brief_chronology_unavailable"
    assert result["details"]["diagnostic"] == (
        "brief_timeline_requires_1_to_4_source_dated_entries"
    )
    assert world.gateway.requests == []
    assert world.artifacts.appended == []


@pytest.mark.asyncio
async def test_brief_synthesis_requires_a_complete_date_literal_in_source_quote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _assume_brief_route_feasible(monkeypatch)
    world = _brief_synthesis_world(source_quote="Le 2026-07-020, la campagne commence.")

    result = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)

    assert result["status"] == "needs_review"
    assert result["error_code"] == "brief_chronology_unavailable"
    assert result["details"]["diagnostic"] == (
        "brief_timeline_requires_1_to_4_source_dated_entries"
    )
    assert world.gateway.requests == []
    assert world.artifacts.appended == []


@pytest.mark.parametrize(
    ("source_date_text", "source_quote"),
    (
        ("April 2026", "The campaign began in April 2026."),
        ("avril 2026", "La campagne a commencé en avril 2026."),
        ("March and April 2026", "Activity continued in March and April 2026."),
        ("mars\u2013avril 2026", "L'activité s'est poursuivie en mars\u2013avril 2026."),
    ),
)
@pytest.mark.asyncio
async def test_brief_synthesis_accepts_source_grounded_month_precision_and_keeps_label(
    source_date_text: str,
    source_quote: str,
) -> None:
    world = _brief_synthesis_world(
        source_date_text=source_date_text,
        source_quote=source_quote,
    )
    world.gateway.proposal["lead"][0]["text"] = "Le rapport identifie FooRAT."

    result = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)

    assert result["status"] == "success"
    synthesis = production_synthesis_from_json(
        await world.store.read_json(world.artifacts.appended[-1].canonical_blob_id)
    )
    assert len(synthesis.timeline) == 1
    assert synthesis.timeline[0].event_date is None
    assert synthesis.timeline[0].date_text == source_date_text
    rendered = render_synthesis_markdown(synthesis, world.extraction)
    assert f"- {source_date_text}: " in rendered
    assert "1 April 2026" not in rendered
    assert "1 avril 2026" not in rendered


def test_brief_timeline_orders_day_precision_before_month_precision_in_same_month() -> None:
    world = _brief_synthesis_world()
    source = world.extraction.sources[0]
    event = source.events[0]
    day_event = replace(
        event,
        event_date=date(2026, 4, 20),
        date_text="April 20, 2026",
        text="The report records a precise event.",
        evidence_quote="The report describes an event on April 20, 2026.",
    )
    month_event = replace(
        event,
        event_date=date(2026, 4, 1),
        date_text="April 2026",
        text="The report records activity across the month.",
        evidence_quote="The report describes activity in April 2026.",
    )
    extraction = replace(
        world.extraction,
        sources=(replace(source, events=(month_event, day_event)),),
    )

    timeline = brief_timeline_from_extraction(extraction, build_synthesis_timeline(extraction))

    assert timeline is not None
    assert [entry.text for entry in timeline] == [
        "The report records a precise event.",
        "The report records activity across the month.",
    ]


@pytest.mark.parametrize(
    ("source_date_text", "source_quote"),
    (
        ("April", "The campaign began in April."),
        ("April 2026", "The April introduction of FooRAT."),
        ("April 2026", "The event happened in May 2026."),
    ),
)
@pytest.mark.asyncio
async def test_brief_synthesis_rejects_month_without_matching_month_and_year_quote(
    monkeypatch: pytest.MonkeyPatch,
    source_date_text: str,
    source_quote: str,
) -> None:
    _assume_brief_route_feasible(monkeypatch)
    world = _brief_synthesis_world(
        source_date_text=source_date_text,
        source_quote=source_quote,
    )

    result = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)

    assert result["status"] == "needs_review"
    assert result["error_code"] == "brief_chronology_unavailable"
    assert result["details"]["diagnostic"] == (
        "brief_timeline_requires_1_to_4_source_dated_entries"
    )
    assert world.gateway.requests == []
    assert world.artifacts.appended == []


@pytest.mark.asyncio
async def test_brief_external_llm_policy_blocks_drafting() -> None:
    world = _brief_synthesis_world(external_llm_allowed=False)

    result = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)

    assert result["status"] == "needs_review"
    assert result["error_code"] == "synthesis_policy_blocked"
    assert result["details"]["external_llm_allowed"] is False
    assert world.gateway.requests == []


@pytest.mark.asyncio
async def test_brief_prompt_version_change_invalidates_only_synthesis(monkeypatch) -> None:
    world = _brief_synthesis_world()
    first = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)
    assert first["status"] == "success"
    assert len(world.gateway.requests) == 1

    monkeypatch.setattr(
        production_synthesis_module,
        "BRIEF_SYNTHESIS_PROMPT_VERSION",
        "brief-synthesis-test-next",
    )
    second = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)

    assert second["status"] == "success"
    assert len(world.gateway.requests) == 2
    assert world.gateway.requests[-1].prompt_template_version == "brief-synthesis-test-next"
    assert "Prompt version: brief-synthesis-test-next" in world.gateway.requests[-1].text
    assert len(world.artifacts.appended) == 2
    assert all(item.stage is ProductionArtifactStage.SYNTHESIS for item in world.artifacts.appended)
    assert world.extraction_artifact in world.artifacts.items
    assert world.projection_artifact in world.artifacts.items


@pytest.mark.asyncio
async def test_routing_policy_version_change_reuses_same_kind_synthesis(monkeypatch) -> None:
    world = _brief_synthesis_world()
    first = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)
    assert first["status"] == "success"
    original_synthesis = world.artifacts.appended[-1]
    prior_route_id = world.run.routing_decision_id
    stale_before_route_bump = list(world.artifacts.stale)
    assert prior_route_id is not None

    next_policy_version = "subject-publication-routing-test-next"
    monkeypatch.setattr(production_workflow, "ROUTING_POLICY_VERSION", next_policy_version)
    monkeypatch.setattr(production_routing_domain, "ROUTING_POLICY_VERSION", next_policy_version)

    second = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)

    assert second["status"] == "cached"
    assert len(world.gateway.requests) == 1
    assert len(world.uow.production_routing_decisions.decisions) == 2
    assert world.run.routing_decision_id != prior_route_id
    assert original_synthesis.status is ProductionArtifactStatus.VERIFIED
    assert {stage for _, stage in world.artifacts.stale[len(stale_before_route_bump) :]} == {
        ProductionArtifactStage.PUBLICATION.value
    }
    assert world.extraction_artifact.status is ProductionArtifactStatus.VERIFIED
    assert world.projection_artifact.status is ProductionArtifactStatus.VERIFIED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("world_factory", "new_kind"),
    [
        (_synthesis_world, PublicationKind.BRIEF),
        (_brief_synthesis_world, PublicationKind.ARTICLE),
    ],
)
async def test_publication_kind_change_stales_synthesis_and_descendants(
    monkeypatch: pytest.MonkeyPatch,
    world_factory: Any,
    new_kind: PublicationKind,
) -> None:
    world = world_factory()
    first = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)
    assert first["status"] == "success"
    stale_before_route_change = list(world.artifacts.stale)
    prior_id = world.run.routing_decision_id
    assert prior_id is not None

    next_policy_version = "subject-publication-routing-kind-change"
    monkeypatch.setattr(production_workflow, "ROUTING_POLICY_VERSION", next_policy_version)
    next_id = uuid4()
    next_route = SimpleNamespace(
        decision_id=next_id,
        decision_hash="b" * 64,
        policy_version=next_policy_version,
        publication_kind=new_kind,
        production_run_id=world.run.id,
        pipeline_generation=world.run.pipeline_generation,
    )

    async def adopt_changed_kind(**_kwargs: object) -> object:
        world.run.routing_decision_id = next_id
        return next_route

    monkeypatch.setattr(
        production_workflow,
        "decide_and_adopt_production_routing",
        adopt_changed_kind,
    )

    adopted = await world.orchestrator._ensure_current_routing_decision(world.run)

    assert adopted is next_route
    assert world.run.routing_decision_id == next_id
    assert {stage for _, stage in world.artifacts.stale[len(stale_before_route_change) :]} == {
        ProductionArtifactStage.SYNTHESIS.value,
        ProductionArtifactStage.EDITORIAL_ENRICHMENT.value,
        ProductionArtifactStage.PUBLICATION.value,
    }


@pytest.mark.asyncio
async def test_publication_renderer_version_change_does_not_call_synthesis(monkeypatch) -> None:
    world = _brief_synthesis_world()
    first = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)
    assert first["status"] == "success"
    assert len(world.gateway.requests) == 1

    monkeypatch.setattr(
        "cti_app.application.publication_rendering.PUBLICATION_RENDERER_VERSION",
        "publication-test-next",
    )
    replay = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)

    assert replay["status"] == "cached"
    assert len(world.gateway.requests) == 1


@pytest.mark.asyncio
async def test_synthesis_stage_exact_replay_returns_zero_additional_drafting_calls() -> None:
    first = _synthesis_world()
    result = await first.orchestrator.execute_stage(first.run.id, ProductionStage.SYNTHESIS)
    assert result["status"] == "success"
    source_artifact = first.artifacts.appended[-1]
    reused = await first.orchestrator.execute_stage(first.run.id, ProductionStage.SYNTHESIS)

    assert reused["status"] == "cached"
    assert reused["artifact_id"] == str(source_artifact.id)
    assert len(first.gateway.requests) == 1
    assert first.artifacts.appended[-1] is source_artifact
    # The replay retains its exact routing and projection identity.
    assert source_artifact.metadata["relevance_projection_hash"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["decision_id", "decision_hash"])
async def test_inflight_synthesis_discards_result_when_route_changes(change: str) -> None:
    world = _synthesis_world()
    original_draft = world.gateway.draft

    async def draft_then_change_route(request: ModelRequest, output_schema: object = None):
        execution = await original_draft(request, output_schema)
        captured_id = world.run.routing_decision_id
        assert captured_id is not None
        current = world.uow.production_routing_decisions.decisions[captured_id]
        if change == "decision_id":
            current = SimpleNamespace(
                decision_hash="b" * 64,
                production_run_id=world.run.id,
                pipeline_generation=world.run.pipeline_generation,
            )
            current_id = uuid4()
            world.uow.production_routing_decisions.decisions[current_id] = current
            world.run.routing_decision_id = current_id
        else:
            world.uow.production_routing_decisions.decisions[captured_id] = SimpleNamespace(
                decision_hash="b" * 64,
                production_run_id=world.run.id,
                pipeline_generation=world.run.pipeline_generation,
            )
        return execution

    world.gateway.draft = draft_then_change_route

    result = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)

    assert result["status"] == "needs_review"
    assert result["error_code"] == "production_routing_decision_stale"
    assert len(world.gateway.requests) == 1
    assert world.artifacts.appended == []
    assert world.run.status is ProductionRunStatus.RUNNING


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["decision_id", "decision_hash"])
async def test_assembly_qa_cannot_mark_ready_after_route_changes(change: str) -> None:
    run = _synthesis_run()
    captured_id = uuid4()
    captured_route = SimpleNamespace(
        decision_id=captured_id,
        decision_hash="a" * 64,
        production_run_id=run.id,
        pipeline_generation=run.pipeline_generation,
    )
    run.routing_decision_id = captured_id
    if change == "decision_id":
        current_id = uuid4()
        current_route = SimpleNamespace(
            decision_id=current_id,
            decision_hash="b" * 64,
            production_run_id=run.id,
            pipeline_generation=run.pipeline_generation,
        )
        run.routing_decision_id = current_id
    else:
        current_route = SimpleNamespace(
            decision_id=captured_id,
            decision_hash="b" * 64,
            production_run_id=run.id,
            pipeline_generation=run.pipeline_generation,
        )

    class Runs:
        def __init__(self) -> None:
            self.saved = 0

        async def get_for_update(self, run_id: UUID) -> ProductionRun | None:
            return run if run_id == run.id else None

        async def save(self, saved_run: ProductionRun) -> None:
            assert saved_run is run
            self.saved += 1

    class Routes:
        async def get(self, decision_id: UUID) -> object | None:
            return current_route if decision_id == run.routing_decision_id else None

    class Uow:
        def __init__(self) -> None:
            self.production_runs = Runs()
            self.production_routing_decisions = Routes()
            self.commits = 0

        async def commit(self) -> None:
            self.commits += 1

    uow = Uow()

    result = await _complete_assembly_after_qa(
        uow,
        run_id=run.id,
        captured_route=captured_route,
        qa_result={"passed": True},
    )

    assert result["status"] == "needs_review"
    assert result["error_code"] == "production_routing_decision_stale"
    assert run.status is ProductionRunStatus.RUNNING
    assert uow.production_runs.saved == 0
    assert uow.commits == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["invalid_payload", "not_verified"])
async def test_synthesis_stage_rejects_an_invalid_canonical_extraction(failure: str) -> None:
    world = _synthesis_world()
    if failure == "invalid_payload":
        world.store.blobs[world.extraction_blob_id] = b'{"schema_version": 1}'
    else:
        world.artifacts.items = [
            replace(world.extraction_artifact, status=ProductionArtifactStatus.NEEDS_REVIEW)
        ]

    result = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)

    assert result["status"] == "needs_review"
    assert result["error_code"] == "publication_routing_needs_review"
    assert world.gateway.requests == []
    assert world.artifacts.appended == []


@pytest.mark.asyncio
async def test_synthesis_stage_allows_one_corrective_grounding_turn() -> None:
    world = _synthesis_world()
    world.gateway.proposal = {
        "lead": [{"text": "FooRAT was identified.", "evidence_handles": ["E999"]}],
        "sections": [],
    }

    result = await world.orchestrator.execute_stage(world.run.id, ProductionStage.SYNTHESIS)

    assert result["status"] == "needs_review"
    assert result["error_code"] == "synthesis_unknown_evidence"
    # The second submission is the one bounded corrective turn.
    assert len(world.gateway.requests) == 2
    assert world.gateway.requests[1].run_id != world.gateway.requests[0].run_id
    assert world.artifacts.appended == []


def test_synthesis_stage_result_preserves_submission_reconciliation() -> None:
    model_run_id = uuid4()
    execution = ProductionSynthesisExecution(
        status=SynthesisExecutionStatus.NEEDS_REVIEW,
        mode=SynthesisMode.FRESH,
        model_run_id=model_run_id,
        input_hash="a" * 64,
        extraction_hash="b" * 64,
        model_calls=1,
        error_code=PRODUCTION_RECONCILIATION_ERROR_CODE,
        error="A provider submission may have been accepted and must be reconciled",
        details={
            "error_code": PRODUCTION_RECONCILIATION_ERROR_CODE,
            "model_run_id": str(model_run_id),
        },
    )

    result = ProductionWorkflowOrchestrator._synthesis_execution_result(execution)

    assert result["status"] == "needs_review"
    assert result["error_code"] == PRODUCTION_RECONCILIATION_ERROR_CODE
    assert result["details"]["model_run_id"] == str(model_run_id)
    assert result["model_calls"] == 1
