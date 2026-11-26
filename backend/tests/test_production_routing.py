from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from cti_app.application import production_routing as production_routing_app
from cti_app.application.production_artifact_store import ProductionArtifactStore
from cti_app.application.production_references import production_reference_corpus_to_json
from cti_app.application.production_repair_keys import (
    repair_key_for_source_extraction_failure,
    repair_key_for_supplemental_source,
)
from cti_app.application.production_repairs import (
    ProductionRepairAdjudicationService,
    ProductionRepairDecisionService,
)
from cti_app.application.production_routing import (
    _projection_has_incomplete_coverage,
    _resolve_source_repair_dispositions,
    brief_feasibility_for_routing,
    compute_brief_routing_feasibility,
    redecide_production_routing,
    source_loss_route_matches_current_inputs,
)
from cti_app.domain.classification import TLP
from cti_app.domain.collection import CollectionState, SourceAcquisitionMethod
from cti_app.domain.discovery import SourceRole
from cti_app.domain.editions import EditionStatus
from cti_app.domain.legitimate_services import LegitimateServiceRegistry
from cti_app.domain.production import (
    ExtractionProfile,
    ProductionArtifact,
    ProductionArtifactStage,
    ProductionArtifactStatus,
    ProductionInputSnapshot,
    ProductionInputSource,
    ProductionRepairAction,
    ProductionRepairDecision,
    ProductionRepairIssueKind,
    ProductionRunStatus,
)
from cti_app.domain.production_extraction import (
    PRODUCTION_EXTRACTION_SCHEMA_VERSION,
    ExtractionEventV1,
    ExtractionFactV1,
    ExtractionIndicatorStatus,
    ExtractionIndicatorV1,
    ExtractionReuseState,
    ProductionEvidenceBasis,
    ProductionExtractionOmissionReason,
    ProductionExtractionOmissionV1,
    ProductionExtractionV1,
    ProductionSourceExtractionV1,
    production_extraction_hashes,
    production_extraction_to_json,
)
from cti_app.domain.production_references import (
    PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
    ProductionEditorialRole,
    ProductionReferenceCorpusV1,
    ProductionReferenceKind,
    ProductionReferenceResearchStatus,
    ProductionReferenceSourceV1,
    ProductionReferenceTier,
    ProductionSourceCriticality,
    ProductionSourceCriticalityReason,
)
from cti_app.domain.production_relevance import (
    RelevanceClassification,
    RelevanceClassificationItemV1,
    RelevanceDecisionProvenance,
    RelevanceProjectionV1,
    RelevanceReasonCode,
    relevance_projection_to_json,
)
from cti_app.domain.production_routing import (
    ROUTING_POLICY_VERSION,
    BriefRoutingFeasibilityV1,
    ProductionRoutingArtifactInputV1,
    ProductionRoutingDecisionV1,
    RoutingCriticalSourceDiagnosticV1,
    RoutingHumanWaiverPath,
    RoutingReasonCode,
    RoutingRemainingControlCode,
    RoutingStatus,
    RoutingWaiverUnavailableReason,
    decide_publication_routing,
)
from cti_app.domain.production_synthesis import (
    EvidenceKind,
    extraction_evidence_elements,
    extraction_evidence_refs_v1,
)
from cti_app.domain.publication import ArtifactType
from cti_app.domain.publication_kind import PublicationKind
from cti_app.domain.subject_ioc_eligibility import is_subject_ioc_eligible
from cti_app.infrastructure.database.repositories.production_routing import (
    SqlAlchemyProductionRoutingDecisionRepository,
    _decision_values,
)

RUN_ID = uuid4()
SUBJECT_ID = uuid4()
NOW = datetime(2026, 11, 5, 12, tzinfo=UTC)
_SERVICES = LegitimateServiceRegistry(())


def _indicator(
    value: str,
    artifact_type: ArtifactType = ArtifactType.DOMAIN,
    status: ExtractionIndicatorStatus = ExtractionIndicatorStatus.CONFIRMED_IOC,
    *,
    source_id=None,
    evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
) -> ExtractionIndicatorV1:
    source_id = source_id or uuid4()
    return ExtractionIndicatorV1(
        value=value,
        artifact_type=artifact_type,
        indicator_status=status,
        context="Observed as command infrastructure.",
        evidence_quote=f"The report identifies {value}.",
        evidence_basis=evidence_basis,
        source_document_ids=(source_id,),
    )


def _source(
    *,
    source_id,
    indicators=(),
    facts=(),
    events=(),
    tier=ProductionReferenceTier.CORE,
    editorial_role=ProductionEditorialRole.PRIMARY,
) -> ProductionSourceExtractionV1:
    return ProductionSourceExtractionV1(
        source_document_id=source_id,
        canonical_url=f"https://source-{str(source_id)[:8]}.example/report",
        content_sha256="a" * 64,
        tier=tier,
        kind=ProductionReferenceKind.PUBLICATION,
        role=SourceRole.PRIMARY if tier is ProductionReferenceTier.CORE else SourceRole.INDEPENDENT,
        profile=ExtractionProfile.FULL,
        checkpoint_id=None,
        reuse_state=ExtractionReuseState.FRESH,
        facts=tuple(facts),
        events=tuple(events),
        indicators=tuple(indicators),
        rules=(),
        uncertainties=(),
        editorial_role=editorial_role,
    )


def _extraction(
    *,
    indicators=(),
    facts=(),
    events=(),
    subject_id: UUID = SUBJECT_ID,
    tier=ProductionReferenceTier.CORE,
    editorial_role=ProductionEditorialRole.PRIMARY,
    omitted_sources=(),
    production_input_hash: str = "b" * 64,
) -> ProductionExtractionV1:
    source_id = uuid4()
    bound_indicators = tuple(
        ExtractionIndicatorV1(
            value=item.value,
            artifact_type=item.artifact_type,
            indicator_status=item.indicator_status,
            context=item.context,
            evidence_quote=item.evidence_quote,
            evidence_basis=item.evidence_basis,
            source_document_ids=(source_id,),
        )
        for item in indicators
    )
    bound_facts = tuple(
        ExtractionFactV1(
            category="malware",
            value=f"Malware {index}",
            attack_id=None,
            context="Observed in the reporting.",
            evidence_quote=f"The source names malware {index}.",
            evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
            source_document_ids=(source_id,),
        )
        for index, _fact in enumerate(facts, start=1)
    )
    bound_events = tuple(replace(event, source_document_ids=(source_id,)) for event in events)
    return ProductionExtractionV1(
        schema_version=PRODUCTION_EXTRACTION_SCHEMA_VERSION,
        subject_id=subject_id,
        production_input_hash=production_input_hash,
        references_corpus_hash="c" * 64,
        profile_policy_version="test-routing-profile-v1",
        sources=(
            _source(
                source_id=source_id,
                indicators=bound_indicators,
                facts=bound_facts,
                events=bound_events,
                tier=tier,
                editorial_role=editorial_role,
            ),
        ),
        omitted_sources=tuple(omitted_sources),
        warnings=(),
    )


def _projection(
    extraction: ProductionExtractionV1,
    *,
    decisions: dict[str, tuple[RelevanceClassification, RelevanceReasonCode]] | None = None,
) -> RelevanceProjectionV1:
    decisions = decisions or {}
    refs = extraction_evidence_refs_v1(extraction)
    payload_by_ref = dict(extraction_evidence_elements(extraction))
    classes = []
    for ref in refs:
        payload = payload_by_ref[ref]
        chosen = decisions.get(str(payload.get("value")))
        if chosen is None:
            chosen = (
                RelevanceClassification.DIRECT,
                RelevanceReasonCode.SUBJECT_MATCHED_PRIMARY,
            )
        classes.append(
            RelevanceClassificationItemV1(
                evidence_ref=ref,
                classification=chosen[0],
                reason_code=chosen[1],
                supporting_evidence_refs=(ref,),
                provenance=RelevanceDecisionProvenance.DETERMINISTIC_POLICY,
            )
        )
    return RelevanceProjectionV1(
        subject_id=extraction.subject_id,
        production_input_hash=extraction.production_input_hash,
        extraction_hash=production_extraction_hashes(extraction)[0],
        input_hash="d" * 64,
        extraction_evidence_refs=refs,
        classifications=tuple(classes),
    )


def _inputs(
    extraction: ProductionExtractionV1,
    projection: RelevanceProjectionV1,
    *,
    generation: int = 0,
    extraction_artifact: ProductionArtifact | None = None,
    projection_artifact: ProductionArtifact | None = None,
    projection_validation_error: RoutingReasonCode | None = None,
    diagnostics: tuple[RoutingCriticalSourceDiagnosticV1, ...] = (),
    brief_feasibility: BriefRoutingFeasibilityV1 | None = None,
    now: datetime = NOW,
):
    extraction_artifact = extraction_artifact or ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.EXTRACTION,
        version=1,
        input_hash="e" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )
    projection_artifact = projection_artifact or ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.RELEVANCE_PROJECTION,
        version=1,
        input_hash="f" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )
    decision = decide_publication_routing(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        pipeline_generation=generation,
        extraction_input=ProductionRoutingArtifactInputV1(
            extraction_artifact,
            production_extraction_hashes(extraction)[0],
            extraction,
        ),
        relevance_input=ProductionRoutingArtifactInputV1(
            projection_artifact,
            projection.projection_hash,
            projection,
            projection_validation_error,
        ),
        legitimate_services=_SERVICES,
        decided_at=now,
        brief_feasibility=brief_feasibility or BriefRoutingFeasibilityV1(dated_entry_count=1),
        critical_source_diagnostics=diagnostics,
    )
    return decision


def _dated_event(event_date: date = date(2026, 11, 1)) -> ExtractionEventV1:
    iso_date = event_date.isoformat()
    return ExtractionEventV1(
        event_date=event_date,
        date_text=iso_date,
        text="The source reported this event.",
        context="A source-verified dated event.",
        evidence_quote=f"The report published on {iso_date} describes this event.",
        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
        source_document_ids=(uuid4(),),
    )


def _snapshot_for_extraction(
    extraction: ProductionExtractionV1,
    *,
    published_at: date | None,
) -> ProductionInputSnapshot:
    member_id = uuid4()
    source = ProductionInputSource(
        discovery_candidate_id=member_id,
        source_candidate_id=uuid4(),
        canonical_url=extraction.sources[0].canonical_url,
        role=SourceRole.PRIMARY,
        title="Frozen source title",
        publisher="Frozen publisher",
        published_at=published_at,
        tlp=TLP.CLEAR,
        sensitivity="public",
        external_llm_allowed=True,
    )
    return ProductionInputSnapshot(
        production_run_id=RUN_ID,
        edition_id=uuid4(),
        subject_id=extraction.subject_id,
        subject_version=1,
        subject_title="Frozen subject title",
        subject_tlp=TLP.CLEAR,
        selection_decision_id=uuid4(),
        origin_discovery_subject_id=uuid4(),
        canonical_discovery_subject_id=uuid4(),
        discovery_snapshot_id=uuid4(),
        discovery_snapshot_version=1,
        member_candidate_ids=(member_id,),
        discovery_summary="Frozen discovery summary.",
        actor_or_campaign="Example actor",
        period_start=date(2026, 10, 1),
        period_end=date(2026, 11, 5),
        publication_language="fr",
        research_date=date(2026, 11, 5),
        core_sources=(source,),
    )


@pytest.mark.parametrize(
    ("extraction", "decisions", "expected_kind", "expected_reason"),
    [
        (_extraction(), {}, PublicationKind.BRIEF, RoutingReasonCode.NO_SUBJECT_IOC),
        (
            _extraction(facts=("a", "b", "c")),
            {},
            PublicationKind.BRIEF,
            RoutingReasonCode.NO_SUBJECT_IOC,
        ),
        (
            _extraction(indicators=(_indicator("CVE-2026-12345", ArtifactType.CVE),)),
            {},
            PublicationKind.BRIEF,
            RoutingReasonCode.NO_SUBJECT_IOC,
        ),
        (
            _extraction(
                indicators=(_indicator("https://source.example/report", ArtifactType.URL),)
            ),
            {
                "https://source.example/report": (
                    RelevanceClassification.CONTEXT,
                    RelevanceReasonCode.FOOTER_CONTACT,
                )
            },
            PublicationKind.BRIEF,
            RoutingReasonCode.NO_SUBJECT_IOC,
        ),
        (
            _extraction(indicators=(_indicator("c2.example"),)),
            {
                "c2.example": (
                    RelevanceClassification.DIRECT,
                    RelevanceReasonCode.MALICIOUS_SUBJECT_RELATION,
                )
            },
            PublicationKind.ARTICLE,
            RoutingReasonCode.SUBJECT_IOC_CONFIRMED,
        ),
        (
            _extraction(indicators=(_indicator("one.example"), _indicator("two.example"))),
            {
                "one.example": (
                    RelevanceClassification.DIRECT,
                    RelevanceReasonCode.MALICIOUS_SUBJECT_RELATION,
                ),
                "two.example": (
                    RelevanceClassification.DIRECT,
                    RelevanceReasonCode.MALICIOUS_SUBJECT_RELATION,
                ),
            },
            PublicationKind.ARTICLE,
            RoutingReasonCode.SUBJECT_IOC_CONFIRMED,
        ),
        (
            _extraction(
                indicators=(
                    _indicator("contextual.example", status=ExtractionIndicatorStatus.CONTEXTUAL),
                )
            ),
            {},
            PublicationKind.BRIEF,
            RoutingReasonCode.NO_SUBJECT_IOC,
        ),
        (
            _extraction(indicators=(_indicator("other-campaign.example"),)),
            {
                "other-campaign.example": (
                    RelevanceClassification.OUT_OF_SCOPE,
                    RelevanceReasonCode.INDICATOR_SECTION_OTHER_CASE,
                )
            },
            PublicationKind.BRIEF,
            RoutingReasonCode.NO_SUBJECT_IOC,
        ),
        (
            _extraction(
                indicators=(_indicator("secondary.example"),),
                tier=ProductionReferenceTier.SUPPORTING,
                editorial_role=ProductionEditorialRole.CORROBORATION,
            ),
            {
                "secondary.example": (
                    RelevanceClassification.CORROBORATION,
                    RelevanceReasonCode.MALICIOUS_SUBJECT_CORROBORATION,
                )
            },
            PublicationKind.ARTICLE,
            RoutingReasonCode.SUBJECT_IOC_CONFIRMED,
        ),
        (
            _extraction(indicators=(_indicator("original-only.example"),)),
            {
                "original-only.example": (
                    RelevanceClassification.INDETERMINATE,
                    RelevanceReasonCode.SUBJECT_LINK_NOT_DEMONSTRATED,
                )
            },
            PublicationKind.BRIEF,
            RoutingReasonCode.NO_SUBJECT_IOC,
        ),
    ],
)
def test_routing_article_brief_scenarios(extraction, decisions, expected_kind, expected_reason):
    decision = _inputs(extraction, _projection(extraction, decisions=decisions))
    assert decision.status is RoutingStatus.DECIDED
    assert decision.publication_kind is expected_kind
    assert decision.reason_code is expected_reason


def test_no_subject_ioc_without_dated_brief_feasibility_needs_review():
    extraction = _extraction()
    projection = _projection(extraction)
    feasibility = compute_brief_routing_feasibility(
        extraction=extraction,
        projection=projection,
        snapshot=None,
    )

    decision = _inputs(
        extraction,
        projection,
        brief_feasibility=feasibility,
    )

    assert feasibility.dated_entry_count == 0
    assert feasibility.missing_source_urls == (extraction.sources[0].canonical_url,)
    assert feasibility.needs == ("dated source acquisition or an eligible publication date",)
    assert decision.status is RoutingStatus.NEEDS_REVIEW
    assert decision.publication_kind is None
    assert decision.reason_code is RoutingReasonCode.BRIEF_EVIDENCE_CHRONOLOGY_MISSING
    diagnostic = decision.critical_source_diagnostics[0]
    assert diagnostic.source_url == extraction.sources[0].canonical_url
    assert diagnostic.tier == ProductionReferenceTier.CORE.value
    assert diagnostic.editorial_role is ProductionEditorialRole.PRIMARY
    assert diagnostic.failure_code == "brief_chronology_source_undated"


def test_no_subject_ioc_with_source_verified_dated_event_is_a_brief():
    extraction = _extraction(events=(_dated_event(),))
    projection = _projection(extraction)
    feasibility = compute_brief_routing_feasibility(
        extraction=extraction,
        projection=projection,
        snapshot=None,
    )

    decision = _inputs(extraction, projection, brief_feasibility=feasibility)

    assert feasibility.dated_entry_count == 1
    assert decision.status is RoutingStatus.DECIDED
    assert decision.publication_kind is PublicationKind.BRIEF
    assert decision.reason_code is RoutingReasonCode.NO_SUBJECT_IOC


def test_no_subject_ioc_with_source_verified_month_precision_event_is_a_brief():
    extraction = _extraction()
    source = extraction.sources[0]
    month_event = replace(
        _dated_event(date(2026, 4, 1)),
        date_text="April 2026",
        evidence_quote="The report describes activity in April 2026.",
        source_document_ids=(source.source_document_id,),
    )
    extraction = replace(extraction, sources=(replace(source, events=(month_event,)),))
    projection = _projection(extraction)

    feasibility = compute_brief_routing_feasibility(
        extraction=extraction,
        projection=projection,
        snapshot=None,
    )
    decision = _inputs(extraction, projection, brief_feasibility=feasibility)

    assert feasibility.dated_entry_count == 1
    assert decision.status is RoutingStatus.DECIDED
    assert decision.publication_kind is PublicationKind.BRIEF
    assert decision.reason_code is RoutingReasonCode.NO_SUBJECT_IOC


def test_no_subject_ioc_with_eligible_snapshot_publication_date_is_a_brief():
    extraction = _extraction()
    snapshot = _snapshot_for_extraction(extraction, published_at=date(2026, 10, 20))
    extraction = replace(extraction, production_input_hash=snapshot.input_hash)
    projection = _projection(extraction)
    feasibility = compute_brief_routing_feasibility(
        extraction=extraction,
        projection=projection,
        snapshot=snapshot,
    )

    decision = _inputs(extraction, projection, brief_feasibility=feasibility)

    assert feasibility.dated_entry_count == 1
    assert decision.status is RoutingStatus.DECIDED
    assert decision.publication_kind is PublicationKind.BRIEF
    assert decision.reason_code is RoutingReasonCode.NO_SUBJECT_IOC


@pytest.mark.asyncio
async def test_application_routing_loads_the_run_snapshot_for_brief_feasibility(monkeypatch):
    extraction = _extraction()
    snapshot = _snapshot_for_extraction(extraction, published_at=date(2026, 10, 20))
    extraction = replace(extraction, production_input_hash=snapshot.input_hash)
    projection = _projection(extraction)
    extraction_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.EXTRACTION,
        version=1,
        input_hash="e" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )
    projection_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.RELEVANCE_PROJECTION,
        version=1,
        input_hash="f" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )

    async def load_extraction_input(**_kwargs):
        return (
            ProductionRoutingArtifactInputV1(
                extraction_artifact,
                production_extraction_hashes(extraction)[0],
                extraction,
            ),
            (),
        )

    async def load_relevance_input(**_kwargs):
        return ProductionRoutingArtifactInputV1(
            projection_artifact,
            projection.projection_hash,
            projection,
        )

    monkeypatch.setattr(production_routing_app, "_load_extraction_input", load_extraction_input)
    monkeypatch.setattr(production_routing_app, "_load_relevance_input", load_relevance_input)
    monkeypatch.setattr(production_routing_app, "load_legitimate_services", lambda: _SERVICES)

    snapshot_reads: list[UUID] = []
    adopted = []

    async def get_run(run_id):
        assert run_id == RUN_ID
        return SimpleNamespace(id=RUN_ID, subject_id=SUBJECT_ID, pipeline_generation=0)

    async def get_snapshot(run_id):
        snapshot_reads.append(run_id)
        return snapshot

    async def append_and_adopt(decision, *, expected_version):
        assert expected_version == 4
        adopted.append(decision)
        return decision

    class FakeUow:
        production_runs = SimpleNamespace(get=get_run)
        production_input_snapshots = SimpleNamespace(get_by_run=get_snapshot)
        production_routing_decisions = SimpleNamespace(append_and_adopt=append_and_adopt)

        async def commit(self):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    decision = await production_routing_app.decide_and_adopt_production_routing(
        uow_factory=FakeUow,
        artifact_store=object(),
        production_run_id=RUN_ID,
        expected_version=4,
        decided_at=NOW,
    )

    assert snapshot_reads == [RUN_ID]
    assert adopted == [decision]
    assert decision.status is RoutingStatus.DECIDED
    assert decision.publication_kind is PublicationKind.BRIEF


@pytest.mark.asyncio
async def test_mismatched_snapshot_with_dated_event_needs_provenance_review(monkeypatch):
    extraction = _extraction(events=(_dated_event(),))
    snapshot = _snapshot_for_extraction(extraction, published_at=None)
    extraction = replace(extraction, production_input_hash=snapshot.input_hash)
    projection = _projection(extraction)
    mismatched_snapshot = replace(
        snapshot,
        discovery_summary="A different frozen discovery summary.",
        input_hash="",
        reuse_basis_hash="",
    )
    extraction_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.EXTRACTION,
        version=1,
        input_hash="e" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )
    projection_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.RELEVANCE_PROJECTION,
        version=1,
        input_hash="f" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )

    async def load_extraction_input(**_kwargs):
        return (
            ProductionRoutingArtifactInputV1(
                extraction_artifact,
                production_extraction_hashes(extraction)[0],
                extraction,
            ),
            (),
        )

    async def load_relevance_input(**_kwargs):
        return ProductionRoutingArtifactInputV1(
            projection_artifact,
            projection.projection_hash,
            projection,
        )

    monkeypatch.setattr(production_routing_app, "_load_extraction_input", load_extraction_input)
    monkeypatch.setattr(production_routing_app, "_load_relevance_input", load_relevance_input)
    monkeypatch.setattr(production_routing_app, "load_legitimate_services", lambda: _SERVICES)

    async def get_run(run_id):
        assert run_id == RUN_ID
        return SimpleNamespace(id=RUN_ID, subject_id=SUBJECT_ID, pipeline_generation=0)

    async def get_snapshot(run_id):
        assert run_id == RUN_ID
        return mismatched_snapshot

    async def append_and_adopt(decision, *, expected_version):
        assert expected_version == 4
        return decision

    class FakeUow:
        production_runs = SimpleNamespace(get=get_run)
        production_input_snapshots = SimpleNamespace(get_by_run=get_snapshot)
        production_routing_decisions = SimpleNamespace(append_and_adopt=append_and_adopt)

        async def commit(self):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    decision = await production_routing_app.decide_and_adopt_production_routing(
        uow_factory=FakeUow,
        artifact_store=object(),
        production_run_id=RUN_ID,
        expected_version=4,
        decided_at=NOW,
    )

    assert decision.status is RoutingStatus.NEEDS_REVIEW
    assert decision.publication_kind is None
    assert decision.reason_code is RoutingReasonCode.PROVENANCE_MISMATCH


@pytest.mark.asyncio
async def test_relevance_artifact_input_hash_mismatch_needs_provenance_review(monkeypatch):
    extraction = _extraction()
    projection = _projection(extraction)
    extraction_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.EXTRACTION,
        version=1,
        input_hash="e" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )
    projection_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.RELEVANCE_PROJECTION,
        version=1,
        input_hash="f" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )

    async def load_payload(**_kwargs):
        return projection_artifact, relevance_projection_to_json(projection), None

    monkeypatch.setattr(production_routing_app, "_load_artifact_payload", load_payload)
    relevance_input = await production_routing_app._load_relevance_input(
        uow=object(),
        artifact_store=object(),
        run_id=RUN_ID,
    )
    decision = decide_publication_routing(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        pipeline_generation=0,
        extraction_input=ProductionRoutingArtifactInputV1(
            extraction_artifact,
            production_extraction_hashes(extraction)[0],
            extraction,
        ),
        relevance_input=relevance_input,
        legitimate_services=_SERVICES,
        decided_at=NOW,
        brief_feasibility=BriefRoutingFeasibilityV1(dated_entry_count=1),
    )

    assert relevance_input.validation_error is RoutingReasonCode.PROVENANCE_MISMATCH
    assert decision.status is RoutingStatus.NEEDS_REVIEW
    assert decision.publication_kind is None
    assert decision.reason_code is RoutingReasonCode.PROVENANCE_MISMATCH


def test_confirmed_subject_ioc_routes_to_article_when_brief_is_infeasible():
    extraction = _extraction(indicators=(_indicator("c2.example"),))
    projection = _projection(
        extraction,
        decisions={
            "c2.example": (
                RelevanceClassification.DIRECT,
                RelevanceReasonCode.MALICIOUS_SUBJECT_RELATION,
            )
        },
    )
    feasibility = compute_brief_routing_feasibility(
        extraction=extraction,
        projection=projection,
        snapshot=None,
    )

    decision = _inputs(extraction, projection, brief_feasibility=feasibility)

    assert feasibility.dated_entry_count == 0
    assert decision.status is RoutingStatus.DECIDED
    assert decision.publication_kind is PublicationKind.ARTICLE
    assert decision.reason_code is RoutingReasonCode.SUBJECT_IOC_CONFIRMED


def test_adding_a_source_verified_date_changes_routing_hash_and_replays_stably():
    extraction_without_date = _extraction()
    projection_without_date = _projection(extraction_without_date)
    old_extraction_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.EXTRACTION,
        version=1,
        input_hash="e" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )
    old_projection_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.RELEVANCE_PROJECTION,
        version=1,
        input_hash="f" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )
    infeasible = compute_brief_routing_feasibility(
        extraction=extraction_without_date,
        projection=projection_without_date,
        snapshot=None,
    )
    first = _inputs(
        extraction_without_date,
        projection_without_date,
        extraction_artifact=old_extraction_artifact,
        projection_artifact=old_projection_artifact,
        brief_feasibility=infeasible,
    )

    source = extraction_without_date.sources[0]
    dated_source = replace(
        source,
        events=(
            replace(
                _dated_event(),
                source_document_ids=(source.source_document_id,),
            ),
        ),
    )
    extraction_with_date = replace(extraction_without_date, sources=(dated_source,))
    projection_with_date = _projection(extraction_with_date)
    new_extraction_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.EXTRACTION,
        version=2,
        input_hash="a" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )
    new_projection_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.RELEVANCE_PROJECTION,
        version=2,
        input_hash="b" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )
    feasible = compute_brief_routing_feasibility(
        extraction=extraction_with_date,
        projection=projection_with_date,
        snapshot=None,
    )
    recomputed = _inputs(
        extraction_with_date,
        projection_with_date,
        extraction_artifact=new_extraction_artifact,
        projection_artifact=new_projection_artifact,
        brief_feasibility=feasible,
    )
    replay = _inputs(
        extraction_with_date,
        projection_with_date,
        extraction_artifact=new_extraction_artifact,
        projection_artifact=new_projection_artifact,
        brief_feasibility=feasible,
    )

    assert first.reason_code is RoutingReasonCode.BRIEF_EVIDENCE_CHRONOLOGY_MISSING
    assert recomputed.publication_kind is PublicationKind.BRIEF
    assert recomputed.input_hash != first.input_hash
    assert recomputed.decision_hash != first.decision_hash
    assert recomputed.policy_version == "subject-publication-routing-v6-source-disposition-v1"
    assert replay.input_hash == recomputed.input_hash
    assert replay.decision_hash == recomputed.decision_hash
    assert replay.decision_id == recomputed.decision_id


def test_core_archived_direct_source_does_not_require_review():
    extraction = _extraction()
    direct_source = replace(
        extraction.sources[0],
        acquisition_method=SourceAcquisitionMethod.DIRECT_HTTP,
    )
    extraction = replace(extraction, sources=(direct_source,))

    decision = _inputs(extraction, _projection(extraction))

    assert decision.status is RoutingStatus.DECIDED
    assert decision.publication_kind is PublicationKind.BRIEF
    assert decision.reason_code is RoutingReasonCode.NO_SUBJECT_IOC
    assert decision.critical_source_diagnostics == ()


@pytest.mark.parametrize(
    "method",
    (
        SourceAcquisitionMethod.INDEPENDENT_CORROBORATION,
        SourceAcquisitionMethod.BRIDGE_TRANSCRIPTION,
        SourceAcquisitionMethod.VISUAL_OCR,
        SourceAcquisitionMethod.THIRD_PARTY_EXTRACTION,
    ),
)
@pytest.mark.parametrize("confirmed_ioc", (False, True))
def test_alternative_core_provenance_has_distinct_reason_and_diagnostic(method, confirmed_ioc):
    indicators = (_indicator("derived.example"),) if confirmed_ioc else ()
    extraction = _extraction(indicators=indicators)
    source = replace(extraction.sources[0], acquisition_method=method)
    extraction = replace(extraction, sources=(source,))
    decisions = (
        {
            "derived.example": (
                RelevanceClassification.DIRECT,
                RelevanceReasonCode.MALICIOUS_SUBJECT_RELATION,
            )
        }
        if confirmed_ioc
        else None
    )

    decision = _inputs(extraction, _projection(extraction, decisions=decisions))

    assert decision.status is RoutingStatus.NEEDS_REVIEW
    assert decision.publication_kind is None
    assert decision.reason_code is RoutingReasonCode.CRITICAL_SOURCE_ALTERNATIVE_PROVENANCE
    assert decision.confirmed_ioc_count == int(confirmed_ioc)
    diagnostic = decision.critical_source_diagnostics[0]
    assert diagnostic.source_id == str(source.source_document_id)
    assert diagnostic.source_url == source.canonical_url
    assert diagnostic.tier == ProductionReferenceTier.CORE.value
    assert diagnostic.criticality is ProductionSourceCriticality.CRITICAL
    assert diagnostic.criticality_reason == ProductionSourceCriticalityReason.CORE_TIER.value
    assert diagnostic.editorial_role is source.editorial_role
    assert diagnostic.acquisition_method is method
    assert diagnostic.omission_collection_state is None
    assert diagnostic.omission_error_code is None
    assert diagnostic.to_json()["collection_state"] is None
    assert diagnostic.to_json()["error_code"] is None
    assert diagnostic.to_json()["remaining_control_code"] == "human_review_required"
    assert diagnostic.to_json()["human_waiver_path"] == "not_consumed_by_routing"
    assert decision.policy_version == "subject-publication-routing-v6-source-disposition-v1"


def test_critical_source_omission_needs_review_with_explicit_diagnostic():
    omission = ProductionExtractionOmissionV1(
        canonical_url="https://critical.example/report",
        tier=ProductionReferenceTier.CORE,
        collection_state=CollectionState.BLOCKED,
        reason=ProductionExtractionOmissionReason.REFERENCE_NOT_ELIGIBLE,
        error_code=None,
    )
    extraction = _extraction(omitted_sources=(omission,))
    decision = _inputs(extraction, _projection(extraction))
    assert decision.status is RoutingStatus.NEEDS_REVIEW
    assert decision.publication_kind is None
    assert decision.reason_code is RoutingReasonCode.CRITICAL_SOURCE_INACCESSIBLE
    diagnostic = decision.critical_source_diagnostics[0]
    assert diagnostic.source_url == omission.canonical_url
    assert diagnostic.omission_collection_state is CollectionState.BLOCKED
    assert diagnostic.omission_error_code is None
    assert diagnostic.to_json()["collection_state"] == CollectionState.BLOCKED.value
    assert diagnostic.to_json()["error_code"] is None
    assert diagnostic.to_json()["remaining_control_code"] == "human_review_required"
    assert diagnostic.to_json()["human_waiver_path"] == "not_consumed_by_routing"


def test_supporting_critical_missing_or_unreadable_has_specific_reason_and_omission_details():
    cases = (
        (
            ProductionExtractionOmissionReason.REFERENCE_NOT_ELIGIBLE,
            CollectionState.BLOCKED,
            None,
            RoutingReasonCode.CRITICAL_SOURCE_INACCESSIBLE,
        ),
        (
            ProductionExtractionOmissionReason.SOURCE_EXTRACTION_FAILED,
            CollectionState.ARCHIVED,
            "extraction_source_text_unreadable",
            RoutingReasonCode.CRITICAL_SOURCE_UNREADABLE,
        ),
    )
    for index, (omission_reason, state, error_code, expected_reason) in enumerate(cases):
        url = f"https://supporting-critical-{index}.example/report"
        omission = ProductionExtractionOmissionV1(
            canonical_url=url,
            tier=ProductionReferenceTier.SUPPORTING,
            collection_state=state,
            reason=omission_reason,
            error_code=error_code,
        )
        extraction = _extraction(omitted_sources=(omission,))
        diagnostic = RoutingCriticalSourceDiagnosticV1(
            source_id=f"supporting-{index}",
            source_url=url,
            failure_code=error_code or omission_reason.value,
            tier=ProductionReferenceTier.SUPPORTING.value,
            criticality=ProductionSourceCriticality.CRITICAL,
            criticality_reason=ProductionSourceCriticalityReason.COVERAGE_UNKNOWN.value,
            policy_version=PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
        )

        decision = _inputs(
            extraction,
            _projection(extraction),
            diagnostics=(diagnostic,),
        )

        assert decision.status is RoutingStatus.NEEDS_REVIEW
        assert decision.reason_code is expected_reason
        persisted = next(
            item for item in decision.critical_source_diagnostics if item.source_url == url
        )
        assert persisted.omission_collection_state is state
        assert persisted.omission_error_code == error_code
        assert persisted.to_json()["collection_state"] == state.value
        assert persisted.to_json()["error_code"] == error_code


def test_supporting_secondary_missing_source_does_not_block_routing():
    omission = ProductionExtractionOmissionV1(
        canonical_url="https://secondary.example/missing",
        tier=ProductionReferenceTier.SUPPORTING,
        collection_state=CollectionState.BLOCKED,
        reason=ProductionExtractionOmissionReason.REFERENCE_NOT_ELIGIBLE,
        error_code=None,
    )
    extraction = _extraction(omitted_sources=(omission,))
    diagnostic = RoutingCriticalSourceDiagnosticV1(
        source_id="secondary-id",
        source_url=omission.canonical_url,
        failure_code=omission.reason.value,
        tier=ProductionReferenceTier.SUPPORTING.value,
        criticality=ProductionSourceCriticality.SECONDARY,
        criticality_reason=ProductionSourceCriticalityReason.REDUNDANT_CORROBORATION.value,
        policy_version=PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
    )

    decision = _inputs(extraction, _projection(extraction), diagnostics=(diagnostic,))

    assert decision.status is RoutingStatus.DECIDED
    assert decision.publication_kind is PublicationKind.BRIEF
    assert decision.reason_code is RoutingReasonCode.NO_SUBJECT_IOC
    persisted = decision.critical_source_diagnostics[0]
    assert persisted.to_json()["remaining_control_code"] == "no_routing_block"


def test_historical_critical_source_missing_reason_still_deserializes():
    assert RoutingReasonCode("critical_source_missing") is RoutingReasonCode.CRITICAL_SOURCE_MISSING
    assert ROUTING_POLICY_VERSION == "subject-publication-routing-v6-source-disposition-v1"


def _routing_decision_with_expanded_source_diagnostic() -> ProductionRoutingDecisionV1:
    extraction = _extraction()
    diagnostic = RoutingCriticalSourceDiagnosticV1(
        source_id="source-roundtrip",
        source_url="https://source.example/report?token=private",
        failure_code="extraction_source_text_unreadable",
        tier=ProductionReferenceTier.CORE.value,
        criticality=ProductionSourceCriticality.CRITICAL,
        criticality_reason=ProductionSourceCriticalityReason.CORE_TIER.value,
        policy_version=PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
        editorial_role=ProductionEditorialRole.PRIMARY,
        acquisition_method=SourceAcquisitionMethod.DIRECT_HTTP,
        omission_collection_state=CollectionState.ARCHIVED,
        omission_error_code="extraction_source_text_unreadable",
        remaining_control_code=RoutingRemainingControlCode.HUMAN_REVIEW_REQUIRED,
        human_waiver_path=RoutingHumanWaiverPath.NOT_CONSUMED_BY_ROUTING,
    )
    return cast(
        ProductionRoutingDecisionV1,
        _inputs(extraction, _projection(extraction), diagnostics=(diagnostic,)),
    )


async def _read_routing_row(row: SimpleNamespace) -> ProductionRoutingDecisionV1 | None:
    session = AsyncMock()
    session.get = AsyncMock(return_value=row)
    repository = SqlAlchemyProductionRoutingDecisionRepository(cast(AsyncSession, session))
    return await repository.get(row.id)


@pytest.mark.asyncio
async def test_routing_repository_reader_round_trips_expanded_diagnostics() -> None:
    decision = _routing_decision_with_expanded_source_diagnostic()
    persisted_row = SimpleNamespace(**_decision_values(decision))

    hydrated = await _read_routing_row(persisted_row)

    assert hydrated == decision


@pytest.mark.asyncio
async def test_routing_repository_reader_defaults_historical_diagnostic_fields() -> None:
    decision = _routing_decision_with_expanded_source_diagnostic()
    values = _decision_values(decision)
    historical_diagnostic = dict(values["critical_source_diagnostics"][0])
    for key in (
        "editorial_role",
        "acquisition_method",
        "collection_state",
        "error_code",
        "repair_key",
        "observed_artifact_id",
        "observed_pipeline_generation",
        "expected_effective_decision_id",
        "repair_decision_id",
        "repair_decision_actor_id",
        "repair_decision_reason",
        "waiver_unavailable_reason",
        "remaining_control_code",
        "human_waiver_path",
    ):
        del historical_diagnostic[key]
    values["critical_source_diagnostics"] = [historical_diagnostic]
    values["reason_code"] = RoutingReasonCode.CRITICAL_SOURCE_MISSING.value
    historical_row = SimpleNamespace(**values)

    hydrated = await _read_routing_row(historical_row)

    assert hydrated is not None
    assert hydrated.reason_code is RoutingReasonCode.CRITICAL_SOURCE_MISSING
    diagnostic = hydrated.critical_source_diagnostics[0]
    assert diagnostic.editorial_role is None
    assert diagnostic.acquisition_method is None
    assert diagnostic.omission_collection_state is None
    assert diagnostic.omission_error_code is None
    assert diagnostic.remaining_control_code is RoutingRemainingControlCode.HUMAN_REVIEW_REQUIRED
    assert diagnostic.human_waiver_path is RoutingHumanWaiverPath.NOT_CONSUMED_BY_ROUTING


def test_confirmed_subject_ioc_routes_article_despite_critical_source_omission():
    omission = ProductionExtractionOmissionV1(
        canonical_url="https://critical.example/report",
        tier=ProductionReferenceTier.CORE,
        collection_state=CollectionState.ARCHIVED,
        reason=ProductionExtractionOmissionReason.REFERENCE_NOT_ELIGIBLE,
        error_code=None,
    )
    extraction = _extraction(
        indicators=(_indicator("c2.example"),),
        omitted_sources=(omission,),
    )
    decision = _inputs(
        extraction,
        _projection(
            extraction,
            decisions={
                "c2.example": (
                    RelevanceClassification.DIRECT,
                    RelevanceReasonCode.MALICIOUS_SUBJECT_RELATION,
                )
            },
        ),
    )
    assert decision.status is RoutingStatus.DECIDED, (
        decision.reason_code,
        decision.confirmed_ioc_count,
        decision.critical_source_diagnostics,
    )
    assert decision.publication_kind is PublicationKind.ARTICLE
    assert decision.reason_code is RoutingReasonCode.SUBJECT_IOC_CONFIRMED
    assert decision.confirmed_ioc_count == 1
    assert len(decision.critical_source_diagnostics) == 1


def test_bridge_transcribed_core_source_keeps_ioc_contextual_and_needs_review():
    extraction = _extraction(
        indicators=(
            _indicator(
                "c2.example",
                status=ExtractionIndicatorStatus.UNVERIFIED_CONTEXTUAL,
                evidence_basis=ProductionEvidenceBasis.UNVERIFIED_MODEL_OUTPUT,
            ),
        )
    )
    bridge_source = replace(
        extraction.sources[0],
        acquisition_method=SourceAcquisitionMethod.BRIDGE_TRANSCRIPTION,
    )
    extraction = replace(extraction, sources=(bridge_source,))

    decision = _inputs(extraction, _projection(extraction))

    assert decision.status is RoutingStatus.NEEDS_REVIEW
    assert decision.publication_kind is None
    assert decision.reason_code is RoutingReasonCode.CRITICAL_SOURCE_ALTERNATIVE_PROVENANCE
    assert decision.confirmed_ioc_count == 0
    assert decision.contextual_ioc_count == 1
    assert extraction.sources[0].indicators[0].evidence_basis is (
        ProductionEvidenceBasis.UNVERIFIED_MODEL_OUTPUT
    )


def test_bridge_core_source_blocks_article_promotion_from_another_confirmed_ioc():
    extraction = _extraction(indicators=(_indicator("first.example"),))
    bridge_source = replace(
        extraction.sources[0],
        acquisition_method=SourceAcquisitionMethod.BRIDGE_TRANSCRIPTION,
    )
    direct_source_id = uuid4()
    direct_source = _source(
        source_id=direct_source_id,
        indicators=(_indicator("second.example", source_id=direct_source_id),),
    )
    extraction = replace(extraction, sources=(bridge_source, direct_source))

    decision = _inputs(
        extraction,
        _projection(
            extraction,
            decisions={
                "first.example": (
                    RelevanceClassification.DIRECT,
                    RelevanceReasonCode.MALICIOUS_SUBJECT_RELATION,
                ),
                "second.example": (
                    RelevanceClassification.DIRECT,
                    RelevanceReasonCode.MALICIOUS_SUBJECT_RELATION,
                ),
            },
        ),
    )

    assert decision.status is RoutingStatus.NEEDS_REVIEW
    assert decision.reason_code is RoutingReasonCode.CRITICAL_SOURCE_ALTERNATIVE_PROVENANCE
    assert decision.publication_kind is None
    assert decision.confirmed_ioc_count == 2


@pytest.mark.parametrize(
    "method",
    (
        SourceAcquisitionMethod.INDEPENDENT_CORROBORATION,
        SourceAcquisitionMethod.VISUAL_OCR,
        SourceAcquisitionMethod.THIRD_PARTY_EXTRACTION,
    ),
)
def test_derived_core_sources_force_review_even_with_confirmed_indicator(method):
    extraction = _extraction(indicators=(_indicator("derived.example"),))
    extraction = replace(
        extraction,
        sources=(replace(extraction.sources[0], acquisition_method=method),),
    )

    decision = _inputs(
        extraction,
        _projection(
            extraction,
            decisions={
                "derived.example": (
                    RelevanceClassification.DIRECT,
                    RelevanceReasonCode.MALICIOUS_SUBJECT_RELATION,
                )
            },
        ),
    )

    assert decision.status is RoutingStatus.NEEDS_REVIEW
    assert decision.reason_code is RoutingReasonCode.CRITICAL_SOURCE_ALTERNATIVE_PROVENANCE
    assert decision.publication_kind is None
    assert decision.confirmed_ioc_count == 1


def test_unaccounted_source_extraction_failure_needs_review():
    omission = ProductionExtractionOmissionV1(
        canonical_url="https://secondary.example/report",
        tier=ProductionReferenceTier.SUPPORTING,
        collection_state=CollectionState.ARCHIVED,
        reason=ProductionExtractionOmissionReason.SOURCE_EXTRACTION_FAILED,
        error_code="source_failed",
    )
    extraction = _extraction(omitted_sources=(omission,))
    decision = _inputs(extraction, _projection(extraction))
    assert decision.status is RoutingStatus.NEEDS_REVIEW
    assert decision.reason_code is RoutingReasonCode.INCOMPLETE_EXTRACTION
    assert decision.publication_kind is None


def test_incomplete_projection_needs_review():
    extraction = _extraction(indicators=(_indicator("c2.example"),))
    projection = _projection(extraction)
    decision = _inputs(
        extraction,
        projection,
        projection_validation_error=RoutingReasonCode.INCOMPLETE_PROJECTION,
    )
    assert decision.status is RoutingStatus.NEEDS_REVIEW
    assert decision.reason_code is RoutingReasonCode.INCOMPLETE_PROJECTION
    assert decision.publication_kind is None


def test_application_recognizes_incomplete_projection_coverage():
    extraction = _extraction(indicators=(_indicator("c2.example"),))
    payload = relevance_projection_to_json(_projection(extraction))
    payload["classifications"].pop()
    assert _projection_has_incomplete_coverage(payload)


def test_projection_with_foreign_extraction_provenance_needs_review():
    extraction = _extraction(indicators=(_indicator("c2.example"),))
    foreign_extraction = _extraction(indicators=(_indicator("other.example"),))
    decision = _inputs(extraction, _projection(foreign_extraction))
    assert decision.status is RoutingStatus.NEEDS_REVIEW
    assert decision.reason_code is RoutingReasonCode.PROVENANCE_MISMATCH


def test_decision_hash_and_id_are_deterministic_across_replays():
    extraction = _extraction(indicators=(_indicator("c2.example"),))
    projection = _projection(
        extraction,
        decisions={
            "c2.example": (
                RelevanceClassification.DIRECT,
                RelevanceReasonCode.MALICIOUS_SUBJECT_RELATION,
            )
        },
    )
    extraction_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.EXTRACTION,
        version=1,
        input_hash="e" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )
    projection_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.RELEVANCE_PROJECTION,
        version=1,
        input_hash="f" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )
    first = _inputs(
        extraction,
        projection,
        extraction_artifact=extraction_artifact,
        projection_artifact=projection_artifact,
        now=NOW,
    )
    replay = _inputs(
        extraction,
        projection,
        extraction_artifact=extraction_artifact,
        projection_artifact=projection_artifact,
        now=NOW + timedelta(minutes=10),
    )
    assert replay.input_hash == first.input_hash
    assert replay.decision_hash == first.decision_hash
    assert replay.decision_id == first.decision_id
    assert replay.decided_at != first.decided_at


def test_brief_feasibility_changes_routing_hashes_and_replays_stably():
    extraction = _extraction()
    projection = _projection(extraction)
    extraction_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.EXTRACTION,
        version=1,
        input_hash="e" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )
    projection_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.RELEVANCE_PROJECTION,
        version=1,
        input_hash="f" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )
    first_feasibility = BriefRoutingFeasibilityV1(dated_entry_count=1)
    changed_feasibility = BriefRoutingFeasibilityV1(dated_entry_count=2)

    first = _inputs(
        extraction,
        projection,
        extraction_artifact=extraction_artifact,
        projection_artifact=projection_artifact,
        brief_feasibility=first_feasibility,
    )
    changed = _inputs(
        extraction,
        projection,
        extraction_artifact=extraction_artifact,
        projection_artifact=projection_artifact,
        brief_feasibility=changed_feasibility,
    )
    replay = _inputs(
        extraction,
        projection,
        extraction_artifact=extraction_artifact,
        projection_artifact=projection_artifact,
        brief_feasibility=first_feasibility,
    )

    assert first.input_hash != changed.input_hash
    assert first.decision_hash != changed.decision_hash
    assert replay.input_hash == first.input_hash
    assert replay.decision_hash == first.decision_hash
    assert replay.decision_id == first.decision_id


def test_decision_hash_is_deterministic_across_source_order():
    extraction = _extraction(facts=("first",))
    other_source = _extraction(facts=("second",)).sources[0]
    extraction = replace(extraction, sources=(*extraction.sources, other_source))
    reordered = replace(extraction, sources=tuple(reversed(extraction.sources)))
    extraction_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.EXTRACTION,
        version=1,
        input_hash="e" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )
    projection_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.RELEVANCE_PROJECTION,
        version=1,
        input_hash="f" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )

    first = _inputs(
        extraction,
        _projection(extraction),
        extraction_artifact=extraction_artifact,
        projection_artifact=projection_artifact,
    )
    replay = _inputs(
        reordered,
        _projection(reordered),
        extraction_artifact=extraction_artifact,
        projection_artifact=projection_artifact,
    )

    assert replay.input_hash == first.input_hash
    assert replay.decision_hash == first.decision_hash
    assert replay.decision_id == first.decision_id


def test_requalification_brief_article_brief_keeps_distinct_history_inputs():
    brief_extraction = _extraction(facts=("one",))
    brief_one = _inputs(brief_extraction, _projection(brief_extraction))
    article_extraction = _extraction(indicators=(_indicator("c2.example"),))
    article_projection = _projection(
        article_extraction,
        decisions={
            "c2.example": (
                RelevanceClassification.DIRECT,
                RelevanceReasonCode.MALICIOUS_SUBJECT_RELATION,
            )
        },
    )
    article = _inputs(article_extraction, article_projection)
    brief_again_extraction = _extraction(facts=("two",))
    brief_two = _inputs(brief_again_extraction, _projection(brief_again_extraction))
    assert [brief_one.publication_kind, article.publication_kind, brief_two.publication_kind] == [
        PublicationKind.BRIEF,
        PublicationKind.ARTICLE,
        PublicationKind.BRIEF,
    ]
    assert len({brief_one.input_hash, article.input_hash, brief_two.input_hash}) == 3
    assert len({brief_one.decision_id, article.decision_id, brief_two.decision_id}) == 3


def test_subject_ioc_eligibility_shared_helper_rejects_non_subject_sources():
    extraction = _extraction(indicators=(_indicator("example.test"),))
    projection = _projection(
        extraction,
        decisions={
            "example.test": (
                RelevanceClassification.CONTEXT,
                RelevanceReasonCode.SUBJECT_LINK_NOT_DEMONSTRATED,
            )
        },
    )
    indicator = extraction.sources[0].indicators[0]
    ref = next(
        ref
        for ref, payload in extraction_evidence_elements(extraction)
        if ref.kind is EvidenceKind.INDICATOR and payload["value"] == indicator.value
    )
    assert not is_subject_ioc_eligible(
        indicator_status=indicator.indicator_status,
        artifact_type=indicator.artifact_type,
        value=indicator.value,
        relevance=projection.classification_for(ref),
        legitimate_services=_SERVICES,
    )


def test_secondary_critical_source_diagnostic_blocks_routing():
    omission = ProductionExtractionOmissionV1(
        canonical_url="https://secondary.example/report",
        tier=ProductionReferenceTier.SUPPORTING,
        collection_state=CollectionState.ARCHIVED,
        reason=ProductionExtractionOmissionReason.SOURCE_EXTRACTION_FAILED,
        error_code="source_failed",
    )
    extraction = _extraction(omitted_sources=(omission,))
    projection = _projection(extraction)
    diagnostic = RoutingCriticalSourceDiagnosticV1(
        source_id="secondary-id",
        source_url="https://secondary.example/report",
        failure_code="source_failed",
        tier=ProductionReferenceTier.SUPPORTING.value,
        criticality=ProductionSourceCriticality.CRITICAL,
        criticality_reason=ProductionSourceCriticalityReason.COVERAGE_UNKNOWN.value,
        policy_version=PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
    )
    decision = _inputs(extraction, projection, diagnostics=(diagnostic,))
    assert decision.status is RoutingStatus.NEEDS_REVIEW
    assert decision.reason_code is RoutingReasonCode.CRITICAL_SOURCE_UNREADABLE


def test_diagnostic_order_does_not_change_canonical_input_or_decision_hash():
    omissions = tuple(
        ProductionExtractionOmissionV1(
            canonical_url=f"https://secondary-{name}.example/report",
            tier=ProductionReferenceTier.SUPPORTING,
            collection_state=CollectionState.ARCHIVED,
            reason=ProductionExtractionOmissionReason.SOURCE_EXTRACTION_FAILED,
            error_code=f"failed-{name}",
        )
        for name in ("a", "b")
    )
    extraction = _extraction(omitted_sources=omissions)
    projection = _projection(extraction)
    diagnostics = tuple(
        RoutingCriticalSourceDiagnosticV1(
            source_id=f"source-{name}",
            source_url=f"https://secondary-{name}.example/report",
            failure_code=f"failed-{name}",
            tier=ProductionReferenceTier.SUPPORTING.value,
            criticality=ProductionSourceCriticality.CRITICAL,
            criticality_reason=ProductionSourceCriticalityReason.COVERAGE_UNKNOWN.value,
            policy_version=PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
        )
        for name in ("a", "b")
    )
    extraction_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.EXTRACTION,
        version=1,
        input_hash="e" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )
    projection_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.RELEVANCE_PROJECTION,
        version=1,
        input_hash="f" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )
    first = _inputs(
        extraction,
        projection,
        extraction_artifact=extraction_artifact,
        projection_artifact=projection_artifact,
        diagnostics=diagnostics,
    )
    replay = _inputs(
        extraction,
        projection,
        extraction_artifact=extraction_artifact,
        projection_artifact=projection_artifact,
        diagnostics=tuple(reversed(diagnostics)),
    )
    assert replay.input_hash == first.input_hash
    assert replay.decision_hash == first.decision_hash


def test_feasibility_helper_turns_a_mismatched_snapshot_into_a_provenance_error():
    extraction = _extraction(events=(_dated_event(),))
    snapshot = _snapshot_for_extraction(extraction, published_at=None)
    extraction = replace(extraction, production_input_hash=snapshot.input_hash)
    projection = _projection(extraction)
    mismatched = replace(
        snapshot,
        discovery_summary="A different frozen discovery summary.",
        input_hash="",
        reuse_basis_hash="",
    )

    feasibility, lineage_error = brief_feasibility_for_routing(
        extraction=extraction, projection=projection, snapshot=mismatched
    )
    assert lineage_error is RoutingReasonCode.PROVENANCE_MISMATCH
    assert feasibility.dated_entry_count == 0
    assert feasibility.reason == "brief_feasibility_inputs_unavailable"

    # A matching snapshot and a genuinely absent snapshot evaluate normally.
    for valid_snapshot in (snapshot, None):
        feasibility, lineage_error = brief_feasibility_for_routing(
            extraction=extraction, projection=projection, snapshot=valid_snapshot
        )
        assert lineage_error is None
        assert feasibility.dated_entry_count >= 1


def test_validation_errors_are_part_of_the_input_hash():
    extraction = _extraction(indicators=(_indicator("c2.example"),))
    projection = _projection(extraction)
    # Same artifact identities in every call: only the validation error may differ.
    artifacts = {
        "extraction_artifact": ProductionArtifact(
            production_run_id=RUN_ID,
            subject_id=SUBJECT_ID,
            stage=ProductionArtifactStage.EXTRACTION,
            version=1,
            input_hash="e" * 64,
            status=ProductionArtifactStatus.VERIFIED,
        ),
        "projection_artifact": ProductionArtifact(
            production_run_id=RUN_ID,
            subject_id=SUBJECT_ID,
            stage=ProductionArtifactStage.RELEVANCE_PROJECTION,
            version=1,
            input_hash="f" * 64,
            status=ProductionArtifactStatus.VERIFIED,
        ),
    }
    clean = _inputs(extraction, projection, **artifacts)
    flagged = _inputs(
        extraction,
        projection,
        projection_validation_error=RoutingReasonCode.PROVENANCE_MISMATCH,
        **artifacts,
    )
    again = _inputs(
        extraction,
        projection,
        projection_validation_error=RoutingReasonCode.PROVENANCE_MISMATCH,
        **artifacts,
    )

    assert flagged.reason_code is RoutingReasonCode.PROVENANCE_MISMATCH
    assert flagged.input_hash != clean.input_hash
    assert flagged.decision_hash != clean.decision_hash
    assert again.input_hash == flagged.input_hash
    assert again.decision_hash == flagged.decision_hash


@pytest.mark.asyncio
async def test_exact_current_source_repair_disposition_is_audited_and_source_local() -> None:
    edition_id = uuid4()
    omission = ProductionExtractionOmissionV1(
        canonical_url="https://missing.example/report",
        tier=ProductionReferenceTier.SUPPORTING,
        collection_state=CollectionState.UNAVAILABLE,
        reason=ProductionExtractionOmissionReason.SOURCE_EXTRACTION_FAILED,
        error_code="extraction_timeout",
    )
    extraction = _extraction(omitted_sources=(omission,))
    artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.EXTRACTION,
        version=1,
        input_hash="e" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )
    diagnostic = RoutingCriticalSourceDiagnosticV1(
        source_id=None,
        source_url=omission.canonical_url,
        failure_code="extraction_timeout",
        tier=ProductionReferenceTier.SUPPORTING.value,
        criticality=ProductionSourceCriticality.CRITICAL,
        criticality_reason=ProductionSourceCriticalityReason.COVERAGE_UNKNOWN.value,
        policy_version=PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
    )
    repair_key = repair_key_for_source_extraction_failure(
        edition_id=edition_id,
        subject_id=SUBJECT_ID,
        source_url=omission.canonical_url,
        observed_artifact_id=artifact.id,
        observed_references_artifact_id=None,
        failure_code="extraction_timeout",
    )
    repair = ProductionRepairDecision(
        edition_id=edition_id,
        subject_id=SUBJECT_ID,
        production_run_id=RUN_ID,
        observed_artifact_id=artifact.id,
        observed_pipeline_generation=0,
        repair_key=repair_key,
        issue_kind=ProductionRepairIssueKind.SOURCE_EXTRACTION_FAILED,
        action=ProductionRepairAction.CONTINUE_WITHOUT_SOURCE,
        actor_id="analyst@example.test",
        reason="The archived report is unavailable and remaining coverage is sufficient.",
        source_criticality=ProductionSourceCriticality.CRITICAL,
        criticality_reason=ProductionSourceCriticalityReason.COVERAGE_UNKNOWN,
        failure_code="extraction_timeout",
        criticality_policy_version=PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
    )
    current = await _resolve_source_repair_dispositions(
        uow=SimpleNamespace(),
        run=SimpleNamespace(
            id=RUN_ID,
            subject_id=SUBJECT_ID,
            edition_id=edition_id,
            pipeline_generation=0,
        ),
        extraction_input=ProductionRoutingArtifactInputV1(
            artifact, production_extraction_hashes(extraction)[0], extraction
        ),
        references_artifact=None,
        reference_corpus=None,
        diagnostics=(diagnostic,),
        effective_decisions=(repair,),
    )
    consumed = current[0]
    assert consumed.repair_key == repair_key
    assert consumed.expected_effective_decision_id == repair.id
    assert consumed.repair_decision_id == repair.id
    assert consumed.repair_decision_actor_id == repair.actor_id
    assert consumed.repair_decision_reason == repair.reason
    assert consumed.human_waiver_path is RoutingHumanWaiverPath.CONSUMED_BY_ROUTING
    assert consumed.remaining_control_code is RoutingRemainingControlCode.NO_ROUTING_BLOCK
    assert consumed.waiver_unavailable_reason is None

    projection = _projection(extraction)
    projection_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.RELEVANCE_PROJECTION,
        version=1,
        input_hash="f" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )
    route_artifacts = {
        "extraction_artifact": artifact,
        "projection_artifact": projection_artifact,
    }
    waived_route = _inputs(extraction, projection, diagnostics=current, **route_artifacts)
    blocked_route = _inputs(extraction, projection, diagnostics=(diagnostic,), **route_artifacts)
    assert waived_route.status is RoutingStatus.DECIDED
    assert waived_route.input_hash != blocked_route.input_hash
    assert waived_route.decision_hash != blocked_route.decision_hash
    assert (
        _inputs(extraction, projection, diagnostics=current, **route_artifacts).decision_hash
        == waived_route.decision_hash
    )

    stale_repair = replace(repair, observed_artifact_id=uuid4())
    stale = await _resolve_source_repair_dispositions(
        uow=SimpleNamespace(),
        run=SimpleNamespace(
            id=RUN_ID,
            subject_id=SUBJECT_ID,
            edition_id=edition_id,
            pipeline_generation=0,
        ),
        extraction_input=ProductionRoutingArtifactInputV1(
            artifact, production_extraction_hashes(extraction)[0], extraction
        ),
        references_artifact=None,
        reference_corpus=None,
        diagnostics=(diagnostic,),
        effective_decisions=(stale_repair,),
    )
    assert stale[0].human_waiver_path is RoutingHumanWaiverPath.NOT_CONSUMED_BY_ROUTING
    assert stale[0].repair_decision_id is None
    assert stale[0].waiver_unavailable_reason is RoutingWaiverUnavailableReason.REPAIR_ISSUE_STALE


@pytest.mark.asyncio
async def test_current_q1_and_q2_issues_without_decisions_expose_first_waiver_fences() -> None:
    edition_id = uuid4()
    q1_url = "https://missing.example/q1"
    q2_url = "https://missing.example/q2"
    extraction = _extraction(
        omitted_sources=(
            ProductionExtractionOmissionV1(
                canonical_url=q1_url,
                tier=ProductionReferenceTier.SUPPORTING,
                collection_state=CollectionState.UNAVAILABLE,
                reason=ProductionExtractionOmissionReason.SOURCE_EXTRACTION_FAILED,
                error_code="q1_timeout",
            ),
        )
    )
    artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.EXTRACTION,
        version=3,
        input_hash="e" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )
    references_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.REFERENCES,
        version=2,
        input_hash="c" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )
    q2_source = ProductionReferenceSourceV1(
        canonical_url=q2_url,
        tier=ProductionReferenceTier.SUPPORTING,
        kind=ProductionReferenceKind.PUBLICATION,
        role=SourceRole.PRIMARY,
        title="Q2 report",
        publisher="Publisher",
        published_at=None,
        source_collection_id=uuid4(),
        source_document_id=None,
        discovery_candidate_ids=(),
        collection_state=CollectionState.FAILED_TERMINAL,
        content_sha256=None,
        relevance_reason="Primary source for this finding",
        proposed_by_model=True,
        eligible_for_extraction=False,
        editorial_role=ProductionEditorialRole.PRIMARY,
    )
    corpus = ProductionReferenceCorpusV1(
        schema_version=1,
        subject_id=SUBJECT_ID,
        research_date=date(2026, 11, 1),
        production_input_hash="b" * 64,
        research_status=ProductionReferenceResearchStatus.COMPLETED,
        sources=(q2_source,),
        warnings=(),
    )
    diagnostics = (
        RoutingCriticalSourceDiagnosticV1(
            source_id=None,
            source_url=q1_url,
            failure_code="q1_timeout",
            tier=ProductionReferenceTier.SUPPORTING.value,
            criticality=ProductionSourceCriticality.CRITICAL,
            criticality_reason=ProductionSourceCriticalityReason.COVERAGE_UNKNOWN.value,
            policy_version=PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
        ),
        RoutingCriticalSourceDiagnosticV1(
            source_id=None,
            source_url=q2_url,
            failure_code="q2_failed",
            tier=ProductionReferenceTier.SUPPORTING.value,
            criticality=ProductionSourceCriticality.CRITICAL,
            criticality_reason=ProductionSourceCriticalityReason.PRIMARY_ROLE.value,
            policy_version=PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
        ),
    )
    uow = SimpleNamespace(
        source_collections=SimpleNamespace(
            get_by_canonical_url=lambda _subject_id, _url: _async_result(
                SimpleNamespace(failure_reason_code="q2_failed")
            )
        )
    )
    resolved = await _resolve_source_repair_dispositions(
        uow=uow,
        run=SimpleNamespace(
            id=RUN_ID,
            subject_id=SUBJECT_ID,
            edition_id=edition_id,
            pipeline_generation=4,
        ),
        extraction_input=ProductionRoutingArtifactInputV1(
            artifact, production_extraction_hashes(extraction)[0], extraction
        ),
        references_artifact=references_artifact,
        reference_corpus=corpus,
        diagnostics=diagnostics,
        effective_decisions=(),
    )

    route = _inputs(
        extraction,
        _projection(extraction),
        generation=4,
        extraction_artifact=artifact,
        diagnostics=resolved,
    )
    projected = route.critical_source_diagnostics
    assert len(projected) == 2
    for diagnostic in projected:
        assert diagnostic.repair_key is not None
        assert diagnostic.observed_artifact_id == (
            artifact.id if diagnostic.source_url == q1_url else references_artifact.id
        )
        assert diagnostic.observed_pipeline_generation == 4
        assert diagnostic.expected_effective_decision_id is None
        assert diagnostic.waiver_unavailable_reason is None


def _supplemental_routing_case(
    *,
    collection_state: CollectionState = CollectionState.FAILED_TERMINAL,
    failure_code: str = "access_blocked",
):
    edition_id = uuid4()
    source_url = "https://core.example/unarchived-reference"
    extraction = _extraction(events=(_dated_event(),))
    extraction_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.EXTRACTION,
        version=3,
        input_hash="e" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )
    references_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.REFERENCES,
        version=2,
        input_hash="c" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )
    source = ProductionReferenceSourceV1(
        canonical_url=source_url,
        tier=ProductionReferenceTier.CORE,
        kind=ProductionReferenceKind.PUBLICATION,
        role=SourceRole.PRIMARY,
        title="Core report",
        publisher="Publisher",
        published_at=None,
        source_collection_id=None,
        source_document_id=None,
        discovery_candidate_ids=(),
        collection_state=collection_state,
        content_sha256=None,
        relevance_reason=None,
        proposed_by_model=False,
        eligible_for_extraction=False,
        editorial_role=ProductionEditorialRole.PRIMARY,
    )
    corpus = ProductionReferenceCorpusV1(
        schema_version=1,
        subject_id=SUBJECT_ID,
        research_date=date(2026, 11, 1),
        production_input_hash="b" * 64,
        research_status=ProductionReferenceResearchStatus.COMPLETED,
        sources=(source,),
        warnings=(),
    )
    diagnostic = RoutingCriticalSourceDiagnosticV1(
        source_id=None,
        source_url=source_url,
        failure_code="reference_not_eligible",
        tier=ProductionReferenceTier.CORE.value,
        criticality=ProductionSourceCriticality.CRITICAL,
        criticality_reason=ProductionSourceCriticalityReason.CORE_TIER.value,
        policy_version=PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
    )
    collection = SimpleNamespace(
        id=uuid4(),
        canonical_url=source_url,
        state=collection_state,
        error_reason="blocked by the collector",
        failure_reason_code=failure_code,
    )
    run = SimpleNamespace(
        id=RUN_ID,
        subject_id=SUBJECT_ID,
        edition_id=edition_id,
        pipeline_generation=0,
        status=ProductionRunStatus.READY,
        requires_reconciliation=False,
        routing_decision_id=None,
        version=1,
    )
    uow = SimpleNamespace(
        source_collections=SimpleNamespace(
            get_by_canonical_url=lambda _subject_id, _url: _async_result(collection)
        )
    )
    return (
        run,
        extraction,
        extraction_artifact,
        references_artifact,
        corpus,
        diagnostic,
        collection,
        uow,
    )


@pytest.mark.asyncio
async def test_unarchived_core_reference_binds_supplemental_issue_by_collection_code() -> None:
    (
        run,
        extraction,
        extraction_artifact,
        references_artifact,
        corpus,
        diagnostic,
        _collection,
        uow,
    ) = _supplemental_routing_case()

    (resolved,) = await _resolve_source_repair_dispositions(
        uow=uow,
        run=run,
        extraction_input=ProductionRoutingArtifactInputV1(
            extraction_artifact,
            production_extraction_hashes(extraction)[0],
            extraction,
        ),
        references_artifact=references_artifact,
        reference_corpus=corpus,
        diagnostics=(diagnostic,),
        effective_decisions=(),
    )

    assert resolved.failure_code == "reference_not_eligible"
    assert resolved.repair_key == repair_key_for_supplemental_source(
        edition_id=run.edition_id,
        subject_id=run.subject_id,
        source_url=diagnostic.source_url,
    )
    assert resolved.observed_artifact_id == references_artifact.id
    assert resolved.waiver_unavailable_reason is None
    projection = _inputs(
        extraction,
        _projection(extraction),
        extraction_artifact=extraction_artifact,
        diagnostics=(resolved,),
    )
    assert projection.critical_source_diagnostics[0].repair_key == resolved.repair_key


@pytest.mark.asyncio
async def test_supplemental_waiver_consumption_matches_collection_failure_and_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (
        run,
        extraction,
        extraction_artifact,
        references_artifact,
        corpus,
        diagnostic,
        collection,
        uow,
    ) = _supplemental_routing_case()
    repair_key = repair_key_for_supplemental_source(
        edition_id=run.edition_id,
        subject_id=run.subject_id,
        source_url=diagnostic.source_url,
    )
    projection = _projection(extraction)
    projection_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.RELEVANCE_PROJECTION,
        version=1,
        input_hash="f" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )

    async def load_extraction(**_kwargs: object):
        return (
            ProductionRoutingArtifactInputV1(
                extraction_artifact,
                production_extraction_hashes(extraction)[0],
                extraction,
            ),
            (diagnostic,),
        )

    async def load_projection(**_kwargs: object):
        return ProductionRoutingArtifactInputV1(
            projection_artifact, projection.projection_hash, projection
        )

    async def load_references(**_kwargs: object):
        return references_artifact, corpus

    monkeypatch.setattr(production_routing_app, "_load_extraction_input", load_extraction)
    monkeypatch.setattr(production_routing_app, "_load_relevance_input", load_projection)
    monkeypatch.setattr(production_routing_app, "_load_reference_corpus", load_references)
    monkeypatch.setattr(production_routing_app, "load_legitimate_services", lambda: _SERVICES)

    issue = SimpleNamespace(
        repair_key=repair_key,
        kind=ProductionRepairIssueKind.SUPPLEMENTAL_SOURCE_UNARCHIVED,
        production_run_id=run.id,
        observed_artifact_id=references_artifact.id,
        observed_pipeline_generation=run.pipeline_generation,
        subject_id=run.subject_id,
        source_criticality=ProductionSourceCriticality.CRITICAL,
        criticality_reason=ProductionSourceCriticalityReason.CORE_TIER,
        failure_code=collection.failure_reason_code,
        criticality_policy_version=PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
    )

    class _IssueService:
        async def get_supplemental_source_issue(self, *_args: object):
            return issue

    class _DecisionRepository:
        def __init__(self) -> None:
            self.items: list[ProductionRepairDecision] = []

        async def effective_decisions(self, _edition_id: UUID, _subject_id: UUID):
            latest = {item.repair_key: item for item in self.items}
            return tuple(latest.values())

        async def append(self, decision: ProductionRepairDecision) -> None:
            self.items.append(decision)

    decision_repository = _DecisionRepository()
    uow.production_repair_decisions = decision_repository

    async def get_open_edition(_edition_id: UUID):
        return SimpleNamespace(state=EditionStatus.OPEN)

    async def get_run(_run_id: UUID):
        return run

    async def get_artifact(artifact_id: UUID):
        return references_artifact if artifact_id == references_artifact.id else None

    async def get_current_artifact(_run_id: UUID, stage: str):
        return references_artifact if stage == ProductionArtifactStage.REFERENCES.value else None

    uow.editions = SimpleNamespace(get_for_update=get_open_edition)
    uow.production_runs = SimpleNamespace(get_for_update=get_run, get=get_run)
    uow.production_artifacts = SimpleNamespace(
        get=get_artifact,
        get_current=get_current_artifact,
    )
    uow.production_input_snapshots = SimpleNamespace(get_by_run=lambda _run_id: _async_result(None))
    uow.commits = 0

    async def commit() -> None:
        uow.commits += 1

    uow.commit = commit

    historical_id = uuid4()
    historical_hash = "a" * 64
    run.routing_decision_id = historical_id
    historical_route = SimpleNamespace(
        production_run_id=run.id,
        pipeline_generation=run.pipeline_generation,
        decision_hash=historical_hash,
    )

    class _RoutingRepository:
        def __init__(self) -> None:
            self.items: dict[UUID, object] = {historical_id: historical_route}

        async def get(self, decision_id: UUID):
            return self.items.get(decision_id)

        async def append_and_adopt(self, decision, *, expected_version: int):
            assert expected_version == 1
            self.items[decision.decision_id] = decision
            run.routing_decision_id = decision.decision_id
            run.version += 1
            return decision

    uow.production_routing_decisions = _RoutingRepository()

    class _Context:
        async def __aenter__(self):
            return uow

        async def __aexit__(self, *_args: object):
            return None

    def uow_factory():
        return _Context()

    adjudication = ProductionRepairAdjudicationService(
        uow_factory,
        issue_service=cast(Any, _IssueService()),
        decision_service=ProductionRepairDecisionService(uow_factory),
    )
    decision = await adjudication.decide_current_issue(
        edition_id=run.edition_id,
        subject_id=run.subject_id,
        repair_key=repair_key,
        action=ProductionRepairAction.CONTINUE_WITHOUT_SOURCE,
        observed_artifact_id=references_artifact.id,
        observed_pipeline_generation=run.pipeline_generation,
        expected_effective_decision_id=None,
        actor_id="analyst@example.test",
        reason="The source loss was reviewed and documented.",
    )
    assert decision.failure_code == "access_blocked"
    assert decision.observed_artifact_id == references_artifact.id
    assert decision.observed_pipeline_generation == run.pipeline_generation

    route = await redecide_production_routing(
        uow_factory=uow_factory,
        artifact_store=cast(ProductionArtifactStore, object()),
        production_run_id=run.id,
        expected_routing_decision_id=historical_id,
        expected_decision_hash=historical_hash,
        expected_pipeline_generation=run.pipeline_generation,
        expected_run_version=1,
        decided_at=NOW,
    )
    (resolved,) = route.critical_source_diagnostics
    assert resolved.repair_decision_id == decision.id
    assert resolved.human_waiver_path is RoutingHumanWaiverPath.CONSUMED_BY_ROUTING
    assert (
        route.status is RoutingStatus.DECIDED
        or route.reason_code is not RoutingReasonCode.CRITICAL_SOURCE_MISSING
    )
    assert await source_loss_route_matches_current_inputs(
        uow=uow,
        artifact_store=cast(ProductionArtifactStore, object()),
        run=run,
        decision=route,
        extraction_artifact=extraction_artifact,
        relevance_artifact=projection_artifact,
    )


@pytest.mark.asyncio
async def test_supplemental_decision_does_not_bind_after_failure_change_or_archive() -> None:
    for state, current_failure_code, should_bind in (
        (CollectionState.FAILED_TERMINAL, "collector_failed", True),
        (CollectionState.ARCHIVED, "access_blocked", False),
    ):
        (
            run,
            extraction,
            extraction_artifact,
            references_artifact,
            corpus,
            diagnostic,
            _collection,
            uow,
        ) = _supplemental_routing_case(
            collection_state=state,
            failure_code=current_failure_code,
        )
        repair_key = repair_key_for_supplemental_source(
            edition_id=run.edition_id,
            subject_id=run.subject_id,
            source_url=diagnostic.source_url,
        )
        previous_decision = ProductionRepairDecision(
            edition_id=run.edition_id,
            subject_id=run.subject_id,
            production_run_id=run.id,
            observed_artifact_id=references_artifact.id,
            observed_pipeline_generation=run.pipeline_generation,
            repair_key=repair_key,
            issue_kind=ProductionRepairIssueKind.SUPPLEMENTAL_SOURCE_UNARCHIVED,
            action=ProductionRepairAction.CONTINUE_WITHOUT_SOURCE,
            actor_id="analyst@example.test",
            reason="The source was reviewed against the issue shown at the time.",
            source_criticality=ProductionSourceCriticality.CRITICAL,
            criticality_reason=ProductionSourceCriticalityReason.CORE_TIER,
            failure_code="access_blocked",
            criticality_policy_version=PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
        )

        (resolved,) = await _resolve_source_repair_dispositions(
            uow=uow,
            run=run,
            extraction_input=ProductionRoutingArtifactInputV1(
                extraction_artifact,
                production_extraction_hashes(extraction)[0],
                extraction,
            ),
            references_artifact=references_artifact,
            reference_corpus=corpus,
            diagnostics=(diagnostic,),
            effective_decisions=(previous_decision,),
        )

        assert resolved.repair_key == (repair_key if should_bind else None)
        assert resolved.repair_decision_id is None
        assert resolved.human_waiver_path is RoutingHumanWaiverPath.NOT_CONSUMED_BY_ROUTING
        assert resolved.waiver_unavailable_reason is (
            RoutingWaiverUnavailableReason.REPAIR_ISSUE_IDENTITY_MISMATCH
            if should_bind
            else RoutingWaiverUnavailableReason.NO_CURRENT_REPAIR_ISSUE
        )


@pytest.mark.asyncio
async def test_historical_v2_critical_source_missing_route_can_be_redecided(monkeypatch) -> None:
    historical_extraction = _extraction(
        omitted_sources=(
            ProductionExtractionOmissionV1(
                canonical_url="https://core.example/report",
                tier=ProductionReferenceTier.SUPPORTING,
                collection_state=CollectionState.UNAVAILABLE,
                reason=ProductionExtractionOmissionReason.SOURCE_EXTRACTION_FAILED,
                error_code="critical_source_missing",
            ),
        )
    )
    historical_diagnostic = RoutingCriticalSourceDiagnosticV1(
        source_id="core-source",
        source_url="https://core.example/report",
        failure_code="critical_source_missing",
        tier=ProductionReferenceTier.SUPPORTING.value,
        criticality=ProductionSourceCriticality.CRITICAL,
        criticality_reason=ProductionSourceCriticalityReason.COVERAGE_UNKNOWN.value,
        policy_version=PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
    )
    historical = replace(
        _inputs(
            historical_extraction,
            _projection(historical_extraction),
            diagnostics=(historical_diagnostic,),
        ),
        policy_version="subject-publication-routing-v2-bridge-evidence-v1",
        reason_code=RoutingReasonCode.CRITICAL_SOURCE_MISSING,
    )
    run = SimpleNamespace(
        id=RUN_ID,
        subject_id=SUBJECT_ID,
        edition_id=uuid4(),
        version=7,
        pipeline_generation=0,
        routing_decision_id=historical.decision_id,
    )
    current_extraction = _extraction(indicators=(_indicator("c2.example"),))
    current_projection = _projection(
        current_extraction,
        decisions={
            "c2.example": (
                RelevanceClassification.DIRECT,
                RelevanceReasonCode.MALICIOUS_SUBJECT_RELATION,
            )
        },
    )
    extraction_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.EXTRACTION,
        version=2,
        input_hash="1" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )
    relevance_artifact = ProductionArtifact(
        production_run_id=RUN_ID,
        subject_id=SUBJECT_ID,
        stage=ProductionArtifactStage.RELEVANCE_PROJECTION,
        version=2,
        input_hash="2" * 64,
        status=ProductionArtifactStatus.VERIFIED,
    )

    async def load_extraction(**_kwargs):
        return (
            ProductionRoutingArtifactInputV1(
                extraction_artifact,
                production_extraction_hashes(current_extraction)[0],
                current_extraction,
            ),
            (),
        )

    async def load_relevance(**_kwargs):
        return ProductionRoutingArtifactInputV1(
            relevance_artifact, current_projection.projection_hash, current_projection
        )

    async def load_references(**_kwargs):
        return None, None

    async def no_repair_decisions(*_args):
        return ()

    monkeypatch.setattr(production_routing_app, "_load_extraction_input", load_extraction)
    monkeypatch.setattr(production_routing_app, "_load_relevance_input", load_relevance)
    monkeypatch.setattr(production_routing_app, "_load_reference_corpus", load_references)
    monkeypatch.setattr(
        production_routing_app,
        "_effective_source_repair_decisions",
        no_repair_decisions,
    )

    class _HistoricalDecisionRepository:
        def __init__(self) -> None:
            self.rows = {historical.decision_id: historical}

        async def get(self, decision_id: UUID):
            return self.rows.get(decision_id)

        async def append_and_adopt(self, decision, *, expected_version: int):
            assert expected_version == 7
            self.rows[decision.decision_id] = decision
            run.routing_decision_id = decision.decision_id
            run.version += 1
            return decision

    class _Uow:
        def __init__(self) -> None:
            self.production_runs = SimpleNamespace(
                get_for_update=lambda _run_id: _async_result(run)
            )
            self.production_routing_decisions = _HistoricalDecisionRepository()
            self.production_input_snapshots = SimpleNamespace(
                get_by_run=lambda _run_id: _async_result(None)
            )
            self.commits = 0

        async def commit(self) -> None:
            self.commits += 1

    uow = _Uow()

    class _Context:
        async def __aenter__(self):
            return uow

        async def __aexit__(self, *_args):
            return None

    decision = await redecide_production_routing(
        uow_factory=lambda: _Context(),
        artifact_store=cast(ProductionArtifactStore, object()),
        production_run_id=RUN_ID,
        expected_routing_decision_id=historical.decision_id,
        expected_decision_hash=historical.decision_hash,
        expected_pipeline_generation=0,
        expected_run_version=7,
        decided_at=NOW,
    )
    assert historical.policy_version == "subject-publication-routing-v2-bridge-evidence-v1"
    assert historical.reason_code is RoutingReasonCode.CRITICAL_SOURCE_MISSING
    assert decision.policy_version == ROUTING_POLICY_VERSION
    assert decision.policy_version == "subject-publication-routing-v6-source-disposition-v1"
    assert decision.status is RoutingStatus.DECIDED, decision.reason_code
    assert decision.extraction_artifact_id == extraction_artifact.id
    assert decision.relevance_artifact_id == relevance_artifact.id
    assert run.routing_decision_id == decision.decision_id
    assert run.version == 8
    assert uow.commits == 1


@pytest.mark.asyncio
async def test_redecision_loads_references_and_binds_unarchived_core_omission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(production_routing_app, "load_legitimate_services", lambda: _SERVICES)
    source_url = "https://core.example/unarchived-reference"
    omission = ProductionExtractionOmissionV1(
        canonical_url=source_url,
        tier=ProductionReferenceTier.CORE,
        collection_state=CollectionState.BLOCKED,
        reason=ProductionExtractionOmissionReason.REFERENCE_NOT_ELIGIBLE,
        error_code=None,
    )
    extraction = _extraction(events=(_dated_event(),), omitted_sources=(omission,))
    projection = _projection(extraction)
    corpus = ProductionReferenceCorpusV1(
        schema_version=1,
        subject_id=SUBJECT_ID,
        research_date=date(2026, 11, 1),
        production_input_hash="b" * 64,
        research_status=ProductionReferenceResearchStatus.COMPLETED,
        sources=(
            ProductionReferenceSourceV1(
                canonical_url=source_url,
                tier=ProductionReferenceTier.CORE,
                kind=ProductionReferenceKind.PUBLICATION,
                role=SourceRole.PRIMARY,
                title="Core report",
                publisher="Publisher",
                published_at=None,
                source_collection_id=None,
                source_document_id=None,
                discovery_candidate_ids=(),
                collection_state=CollectionState.BLOCKED,
                content_sha256=None,
                relevance_reason=None,
                proposed_by_model=False,
                eligible_for_extraction=False,
                editorial_role=ProductionEditorialRole.PRIMARY,
            ),
        ),
        warnings=(),
    )

    class _CanonicalCatalog:
        def __init__(self) -> None:
            self.contents: dict[UUID, bytes] = {}
            self.reads: list[UUID] = []

        async def ingest(self, source, *, logical_bucket: str, mime_type: str):
            del logical_bucket, mime_type
            blob_id = uuid4()
            self.contents[blob_id] = source.read()
            return SimpleNamespace(id=blob_id)

        async def read(self, blob_id: UUID, *, max_bytes: int | None = None) -> bytes:
            del max_bytes
            self.reads.append(blob_id)
            return self.contents[blob_id]

    catalog = _CanonicalCatalog()
    artifact_store = ProductionArtifactStore(cast(Any, catalog))
    extraction_blob_id = await artifact_store.put_json(
        production_extraction_to_json(extraction), bucket="test-canonical"
    )
    relevance_blob_id = await artifact_store.put_json(
        relevance_projection_to_json(projection), bucket="test-canonical"
    )
    references_blob_id = await artifact_store.put_json(
        production_reference_corpus_to_json(corpus), bucket="test-canonical"
    )

    def _artifact(
        stage: ProductionArtifactStage, blob_id: UUID, input_hash: str
    ) -> ProductionArtifact:
        return ProductionArtifact(
            production_run_id=RUN_ID,
            subject_id=SUBJECT_ID,
            stage=stage,
            version=1,
            input_hash=input_hash,
            canonical_blob_id=blob_id,
            status=ProductionArtifactStatus.VERIFIED,
            metadata={"deterministic_verification": {"source_loss_diagnostics": []}},
        )

    extraction_artifact = _artifact(
        ProductionArtifactStage.EXTRACTION,
        extraction_blob_id,
        production_extraction_hashes(extraction)[0],
    )
    relevance_artifact = _artifact(
        ProductionArtifactStage.RELEVANCE_PROJECTION,
        relevance_blob_id,
        projection.input_hash,
    )
    references_artifact = _artifact(
        ProductionArtifactStage.REFERENCES,
        references_blob_id,
        "c" * 64,
    )
    unbound_route = _inputs(
        extraction,
        projection,
        extraction_artifact=extraction_artifact,
        projection_artifact=relevance_artifact,
    )
    run = SimpleNamespace(
        id=RUN_ID,
        subject_id=SUBJECT_ID,
        edition_id=uuid4(),
        version=4,
        pipeline_generation=0,
        routing_decision_id=unbound_route.decision_id,
    )

    artifacts_by_stage = {
        ProductionArtifactStage.EXTRACTION.value: extraction_artifact,
        ProductionArtifactStage.RELEVANCE_PROJECTION.value: relevance_artifact,
        ProductionArtifactStage.REFERENCES.value: references_artifact,
    }

    class _RoutingRepository:
        def __init__(self) -> None:
            self.rows = {unbound_route.decision_id: unbound_route}

        async def get(self, decision_id: UUID):
            return self.rows.get(decision_id)

        async def append_and_adopt(self, decision, *, expected_version: int):
            assert expected_version == 4
            self.rows[decision.decision_id] = decision
            run.routing_decision_id = decision.decision_id
            run.version += 1
            return decision

    class _Uow:
        def __init__(self) -> None:
            self.production_runs = SimpleNamespace(
                get_for_update=lambda _run_id: _async_result(run)
            )
            self.production_routing_decisions = _RoutingRepository()
            self.production_artifacts = SimpleNamespace(
                get_current=lambda _run_id, stage: _async_result(artifacts_by_stage.get(stage))
            )
            self.blobs = SimpleNamespace(
                get=lambda blob_id: _async_result(
                    SimpleNamespace(
                        descriptor=SimpleNamespace(
                            sha256=hashlib.sha256(catalog.contents[blob_id]).hexdigest()
                        )
                    )
                )
            )
            self.production_repair_decisions = SimpleNamespace(
                effective_decisions=lambda *_args: _async_result(())
            )
            self.source_collections = SimpleNamespace(
                get_by_canonical_url=lambda *_args: _async_result(
                    SimpleNamespace(
                        state=CollectionState.BLOCKED,
                        failure_reason_code="access_blocked",
                    )
                )
            )
            self.production_input_snapshots = SimpleNamespace(
                get_by_run=lambda _run_id: _async_result(None)
            )

        async def commit(self) -> None:
            return None

    uow = _Uow()

    class _Context:
        async def __aenter__(self):
            return uow

        async def __aexit__(self, *_args):
            return None

    decision = await redecide_production_routing(
        uow_factory=lambda: _Context(),
        artifact_store=artifact_store,
        production_run_id=RUN_ID,
        expected_routing_decision_id=unbound_route.decision_id,
        expected_decision_hash=unbound_route.decision_hash,
        expected_pipeline_generation=0,
        expected_run_version=4,
        decided_at=NOW,
    )

    (diagnostic,) = decision.critical_source_diagnostics
    assert diagnostic.source_url == source_url
    assert diagnostic.failure_code == "reference_not_eligible"
    assert diagnostic.repair_key == repair_key_for_supplemental_source(
        edition_id=run.edition_id,
        subject_id=SUBJECT_ID,
        source_url=source_url,
    )
    assert diagnostic.observed_artifact_id == references_artifact.id
    assert diagnostic.waiver_unavailable_reason is None
    assert decision.input_hash != unbound_route.input_hash
    assert references_blob_id in catalog.reads
    assert run.routing_decision_id == decision.decision_id
    assert run.version == 5


async def _async_result(value):
    return value
