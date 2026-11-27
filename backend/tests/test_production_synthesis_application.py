"""Deterministic inputs and canonical orchestration for production synthesis."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any, Protocol, cast
from uuid import UUID, uuid4

import pytest
from pydantic import BaseModel

import cti_app.application.production_synthesis as synthesis_module
import cti_app.application.production_synthesis_revision as synthesis_revision_module
from cti_app.application.blob_storage import BlobReadLimitExceededError
from cti_app.application.model_gateway import (
    ExternalModelBlockedError,
    ModelExecution,
    ModelGatewayError,
    ModelRequest,
    ModelRoutingHint,
    ModelSubmissionReconciliationRequiredError,
)
from cti_app.application.production_artifact_reuse import ProductionArtifactReuseResult
from cti_app.application.production_brief_synthesis import (
    BRIEF_CHRONOLOGY_METADATA_PUBLICATION_FALLBACK_WARNING,
    BRIEF_CHRONOLOGY_SOURCE_PUBLICATION_FALLBACK_WARNING,
    BRIEF_SYNTHESIS_PROMPT_VERSION,
    BRIEF_TIMELINE_POLICY_VERSION,
    _source_contains_date,
    brief_timeline_from_extraction,
    build_brief_synthesis_prompt,
)
from cti_app.application.production_editorial_enrichment import (
    build_editorial_enrichment_evidence_pack,
)
from cti_app.application.production_extraction import references_corpus_hash
from cti_app.application.production_prompts import (
    ARTICLE_SYNTHESIS_PROPOSAL_CONTRACT_VERSION,
    SYNTHESIS_EDITORIAL_CONTRACT_V7,
)
from cti_app.application.production_references import production_reference_corpus_to_json
from cti_app.application.production_relevance import build_relevance_projection
from cti_app.application.production_repairs import repair_key_for_source_extraction_failure
from cti_app.application.production_synthesis import (
    MAX_SYNTHESIS_UNCERTAINTIES,
    MAX_TECHNICAL_EVIDENCE_V1,
    SYNTHESIS_EVIDENCE_PACK_POLICY_VERSION,
    SYNTHESIS_MODEL_POLICY_VERSION,
    SYNTHESIS_ROUTING_POLICY_VERSION,
    ProductionSynthesisService,
    SynthesisClaimProposalV1,
    SynthesisEvidencePackV1,
    SynthesisExecutionStatus,
    SynthesisProposalControlError,
    SynthesisProposalErrorCode,
    SynthesisProposalV1,
    SynthesisSectionProposalV1,
    SynthesisSourceNoteProposalV1,
    SynthesisStageErrorCode,
    _date_supported_by_payload,
    build_synthesis_access_policy,
    build_synthesis_delta,
    build_synthesis_evidence_pack,
    build_synthesis_model_request,
    build_synthesis_timeline,
    build_synthesis_uncertainties,
    canonical_extraction_hash,
    draft_synthesis_proposal,
    extraction_evidence_elements,
    parse_synthesis_proposal_wire,
    render_synthesis_markdown,
    synthesis_access_policy_hash,
    synthesis_evidence_pack_hash,
    synthesis_input_hash,
    synthesis_invocation_hash,
    synthesis_model_run_id,
    validate_synthesis_proposal,
    validate_synthesis_source_notes,
)
from cti_app.application.production_workflow import ProductionWorkflowOrchestrator
from cti_app.domain.classification import TLP
from cti_app.domain.collection import CollectionState, SourceCollection
from cti_app.domain.discovery import SourceRole
from cti_app.domain.entities import SourceDocument
from cti_app.domain.model_runs import ModelProvider, ModelRole, ModelRun, ModelUsage
from cti_app.domain.production import (
    PRODUCTION_RECONCILIATION_ERROR_CODE,
    DetectionRuleType,
    ExtractionProfile,
    ProductionArtifact,
    ProductionArtifactStage,
    ProductionArtifactStatus,
    ProductionEvidenceBasis,
    ProductionInputSnapshot,
    ProductionInputSource,
    ProductionRepairAction,
    ProductionRepairDecision,
    ProductionRepairIssueKind,
    ProductionRun,
    ProductionStage,
    SynthesisMode,
)
from cti_app.domain.production_editorial_revision import (
    TargetedEditorialRevisionMode,
    TargetedEditorialRevisionOperation,
    TargetedEditorialRevisionRefusal,
    TargetedEditorialRevisionRefusalCode,
    TargetedEditorialRevisionRequest,
    TargetedEditorialRevisionTarget,
    TargetedEditorialRevisionTargetKind,
)
from cti_app.domain.production_extraction import (
    EXTRACTION_PROFILE_POLICY_VERSION,
    ExtractionEventV1,
    ExtractionFactV1,
    ExtractionIndicatorStatus,
    ExtractionIndicatorV1,
    ExtractionProfileReasonCode,
    ExtractionReuseState,
    ExtractionRuleV1,
    ProductionExtractionOmissionReason,
    ProductionExtractionOmissionV1,
    ProductionExtractionV1,
    ProductionSourceExtractionV1,
    is_production_extraction_hash,
    production_extraction_from_json,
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
    RelevanceProjectionV1,
    RelevanceReasonCode,
    RelevanceSourcePairRelation,
    RelevanceSourcePairRelationV1,
    relevance_projection_to_json,
)
from cti_app.domain.production_routing import (
    ProductionRoutingDecisionV1,
    RoutingReasonCode,
    RoutingStatus,
)
from cti_app.domain.production_synthesis import (
    PRODUCTION_SYNTHESIS_SCHEMA_VERSION,
    SYNTHESIS_POLICY_VERSION,
    EvidenceKind,
    ExtractionEvidenceRefV1,
    ProductionSynthesisV1,
    SynthesisParagraphV1,
    SynthesisSectionKind,
    SynthesisSectionV1,
    extraction_evidence_refs_v1,
    is_valid_editorial_title,
    production_synthesis_from_json,
    production_synthesis_to_json,
    resolve_timeline_date_text,
)
from cti_app.domain.publication import ArtifactType
from cti_app.domain.publication_kind import PublicationKind


def make_snapshot(subject_id: UUID) -> ProductionInputSnapshot:
    ids = [uuid4() for _ in range(7)]
    return ProductionInputSnapshot(
        production_run_id=ids[0],
        edition_id=ids[1],
        subject_id=subject_id,
        subject_version=1,
        subject_title="Frozen subject title",
        subject_tlp=TLP.CLEAR,
        selection_decision_id=ids[2],
        origin_discovery_subject_id=ids[3],
        canonical_discovery_subject_id=ids[4],
        discovery_snapshot_id=ids[5],
        discovery_snapshot_version=1,
        member_candidate_ids=(ids[6],),
        discovery_summary="A discovery summary.",
        actor_or_campaign="Example actor",
        period_start=date(2026, 1, 1),
        period_end=date(2026, 2, 1),
        publication_language="fr",
        research_date=date(2026, 3, 1),
    )


def snapshot_with_core_source_metadata(
    snapshot: ProductionInputSnapshot,
    *,
    canonical_url: str,
    published_at: date | None,
    title: str = "Titre du rapport",
    publisher: str = "Éditeur source",
) -> ProductionInputSnapshot:
    source = ProductionInputSource(
        discovery_candidate_id=snapshot.member_candidate_ids[0],
        source_candidate_id=uuid4(),
        canonical_url=canonical_url,
        role=SourceRole.PRIMARY,
        title=title,
        publisher=publisher,
        published_at=published_at,
        tlp=TLP.CLEAR,
        sensitivity="clear",
        external_llm_allowed=True,
    )
    return replace(snapshot, core_sources=(source,), input_hash="", reuse_basis_hash="")


def make_document(
    subject_id: UUID,
    source_id: UUID,
    *,
    tlp: TLP = TLP.CLEAR,
    external_llm_allowed: bool = True,
    do_not_submit: bool = False,
) -> SourceDocument:
    return SourceDocument(
        id=source_id,
        subject_id=subject_id,
        blob_id=uuid4(),
        original_name="source.pdf",
        origin="test",
        acquired_at=datetime.now(UTC),
        license_restriction=None,
        tlp=tlp,
        external_llm_allowed=external_llm_allowed,
        do_not_submit=do_not_submit,
    )


class MemorySourceDocuments:
    def __init__(self, documents: tuple[SourceDocument, ...]) -> None:
        self.documents = {document.id: document for document in documents}
        self.requested: list[UUID] = []

    async def get(self, document_id: UUID) -> SourceDocument | None:
        self.requested.append(document_id)
        return self.documents.get(document_id)


class MemorySourceCollections:
    def __init__(self, collections: tuple[SourceCollection, ...] = ()) -> None:
        self.collections = {collection.id: collection for collection in collections}

    async def get(self, collection_id: UUID) -> SourceCollection | None:
        return self.collections.get(collection_id)


def make_fact(source_id: UUID, value: str, *, context: str = "") -> ExtractionFactV1:
    return ExtractionFactV1(
        category="malware",
        value=value,
        attack_id=None,
        context=context,
        evidence_quote=f"The report identifies {value}.",
        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
        source_document_ids=(source_id,),
    )


def make_event(
    source_id: UUID,
    text: str,
    event_date: date | None,
    *,
    date_text: str | None = None,
) -> ExtractionEventV1:
    return ExtractionEventV1(
        event_date=event_date,
        date_text=date_text,
        text=text,
        context="Campaign chronology.",
        evidence_quote=f"The report states: {text}",
        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
        source_document_ids=(source_id,),
    )


def make_indicator(source_id: UUID, value: str) -> ExtractionIndicatorV1:
    return ExtractionIndicatorV1(
        value=value,
        artifact_type=ArtifactType.DOMAIN,
        indicator_status=ExtractionIndicatorStatus.CONFIRMED_IOC,
        context="Published as command infrastructure.",
        evidence_quote=f"Domain: {value}",
        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
        source_document_ids=(source_id,),
    )


def make_source(
    source_id: UUID,
    *,
    tier: ProductionReferenceTier = ProductionReferenceTier.CORE,
    profile: ExtractionProfile | None = None,
    role: SourceRole = SourceRole.PRIMARY,
    editorial_role: ProductionEditorialRole | None = None,
    kind: ProductionReferenceKind = ProductionReferenceKind.PUBLICATION,
    facts: tuple[ExtractionFactV1, ...] = (),
    events: tuple[ExtractionEventV1, ...] = (),
    indicators: tuple[ExtractionIndicatorV1, ...] = (),
    rules: tuple[ExtractionRuleV1, ...] = (),
    uncertainties: tuple[str, ...] = (),
    url_suffix: str = "core",
    canonical_url: str | None = None,
) -> ProductionSourceExtractionV1:
    return ProductionSourceExtractionV1(
        source_document_id=source_id,
        canonical_url=canonical_url or f"https://example.com/{url_suffix}",
        content_sha256=hashlib.sha256(url_suffix.encode()).hexdigest(),
        tier=tier,
        kind=kind,
        role=role,
        editorial_role=editorial_role,
        profile=profile
        or (
            ExtractionProfile.FULL
            if tier is ProductionReferenceTier.CORE
            else ExtractionProfile.IOC_RULES
        ),
        checkpoint_id=None,
        reuse_state=ExtractionReuseState.FRESH,
        facts=facts,
        events=events,
        indicators=indicators,
        rules=rules,
        uncertainties=uncertainties,
    )


def make_extraction(
    subject_id: UUID, sources: tuple[ProductionSourceExtractionV1, ...]
) -> ProductionExtractionV1:
    return ProductionExtractionV1(
        schema_version=1,
        subject_id=subject_id,
        production_input_hash="a" * 64,
        references_corpus_hash="b" * 64,
        profile_policy_version=EXTRACTION_PROFILE_POLICY_VERSION,
        sources=sources,
        omitted_sources=(),
        warnings=(),
    )


def _projection_with_publication_event_as_context(
    snapshot: ProductionInputSnapshot,
    extraction: ProductionExtractionV1,
) -> RelevanceProjectionV1:
    projection = build_relevance_projection(snapshot, extraction)
    payload_by_ref = dict(extraction_evidence_elements(extraction))
    classifications = tuple(
        replace(
            item,
            classification=(
                RelevanceClassification.CONTEXT
                if str(payload_by_ref[item.evidence_ref]["text"]).startswith("Publication")
                else RelevanceClassification.DIRECT
            ),
            reason_code=(
                RelevanceReasonCode.CONTEXT_SOURCE_WITHOUT_RELATION
                if str(payload_by_ref[item.evidence_ref]["text"]).startswith("Publication")
                else RelevanceReasonCode.SUBJECT_MATCHED_PRIMARY
            ),
        )
        if item.evidence_ref.kind is EvidenceKind.EVENT
        else item
        for item in projection.classifications
    )
    return replace(projection, classifications=classifications)


def make_proposal(
    text: str,
    handle: str,
    *,
    section_kind: str = "overview",
    heading: str = "Overview",
) -> dict[str, object]:
    return {
        "lead": [{"text": text, "evidence_handles": [handle]}],
        "sections": [
            {
                "kind": section_kind,
                "heading": heading,
                "claims": [{"text": text, "evidence_handles": [handle]}],
            }
        ],
    }


def make_wire_proposal_with_section_claim(
    text: str,
    lead_handle: str,
    claim_handle: str | None = None,
    *,
    claim_id: str = "C009",
) -> SynthesisProposalV1:
    parsed = parse_synthesis_proposal_wire(
        "@@LEAD@@\n"
        "@@CLAIM L001@@\n"
        f"EVIDENCE: {lead_handle}\n"
        "TEXT: FooRAT est décrit dans le rapport.\n"
        "@@SECTION overview S001@@\n"
        f"@@CLAIM {claim_id}@@\n"
        f"EVIDENCE: {claim_handle or lead_handle}\n"
        f"TEXT: {text}\n"
        "@@END SECTION@@"
    )
    assert parsed.rejections == ()
    assert parsed.proposal is not None
    return parsed.proposal


def assert_proposal_error(call: Callable[[], object], expected_code: str) -> None:
    with pytest.raises(SynthesisProposalControlError) as error:
        call()
    assert error.value.code == expected_code


def test_refs_hash_and_prompt_handles_are_stable_across_source_load_order():
    subject_id = uuid4()
    core_id, technical_id = uuid4(), uuid4()
    core = make_source(
        core_id,
        facts=(make_fact(core_id, "FooRAT"), make_fact(core_id, "BarRAT")),
        url_suffix="a-core",
    )
    technical = make_source(
        technical_id,
        tier=ProductionReferenceTier.TECHNICAL,
        facts=(make_fact(technical_id, "Technical-only claim"),),
        indicators=(make_indicator(technical_id, "infra.example"),),
        url_suffix="z-technical",
    )
    first = make_extraction(subject_id, (core, technical))
    second = make_extraction(subject_id, (technical, core))

    assert canonical_extraction_hash(first) == canonical_extraction_hash(second)
    assert extraction_evidence_refs_v1(first) == extraction_evidence_refs_v1(second)
    first_pack = build_synthesis_evidence_pack(make_snapshot(subject_id), first)
    second_pack = build_synthesis_evidence_pack(make_snapshot(subject_id), second)
    assert first_pack.narrative_evidence == second_pack.narrative_evidence
    assert first_pack.technical_evidence == second_pack.technical_evidence
    assert tuple(record["handle"] for record in first_pack.narrative_evidence) == tuple(
        record["handle"] for record in second_pack.narrative_evidence
    )
    assert first_pack.policy_version == SYNTHESIS_EVIDENCE_PACK_POLICY_VERSION
    assert all("source_document_id" not in record for record in first_pack.narrative_evidence)
    assert "technical-only claim" not in str(first_pack.narrative_evidence)

    ref = first_pack.resolve_handle(first_pack.narrative_evidence[0]["handle"])
    assert ref.source_document_id == core_id
    try:
        first_pack.resolve_handle("E999")
    except ValueError as exc:
        assert str(exc) == "synthesis_unknown_evidence"
    else:
        raise AssertionError("unknown handles must not be approximated")


def test_core_full_facts_and_events_follow_core_narrative_evidence():
    subject_id = uuid4()
    core_id, supporting_id = uuid4(), uuid4()
    core = make_source(
        core_id,
        facts=(make_fact(core_id, "CoreReport"),),
        events=(make_event(core_id, "The core incident began.", date(2026, 1, 3)),),
        url_suffix="core-primary",
    )
    supporting = make_source(
        supporting_id,
        tier=ProductionReferenceTier.CORE,
        profile=ExtractionProfile.FULL,
        role=SourceRole.INDEPENDENT,
        editorial_role=ProductionEditorialRole.CORROBORATION,
        facts=(make_fact(supporting_id, "IndependentResearch"),),
        events=(
            make_event(
                supporting_id,
                "The independent analysis confirmed activity.",
                date(2026, 1, 4),
            ),
        ),
        url_suffix="core-independent",
    )
    extraction = make_extraction(subject_id, (supporting, core))

    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    records = pack.narrative_evidence
    core_positions = [
        index for index, record in enumerate(records) if record["source_role"] == "primary"
    ]
    supporting_positions = [
        index for index, record in enumerate(records) if record["source_role"] == "independent"
    ]

    assert {record["kind"] for record in records if record["source_role"] == "independent"} == {
        "fact",
        "event",
    }
    assert max(core_positions) < min(supporting_positions)
    assert all(
        record["editorial_role"] == ProductionEditorialRole.CORROBORATION.value
        for record in records
        if record["source_role"] == "independent"
    )
    assert str(supporting_id) not in str(records)


def test_changed_fact_payload_changes_its_evidence_key():
    subject_id, source_id = uuid4(), uuid4()
    original_fact = make_fact(source_id, "FooRAT")
    changed_fact = replace(original_fact, value="BarRAT")
    original = make_extraction(
        subject_id,
        (make_source(source_id, facts=(original_fact,)),),
    )
    changed = make_extraction(
        subject_id,
        (make_source(source_id, facts=(changed_fact,)),),
    )

    original_ref = next(
        ref for ref in extraction_evidence_refs_v1(original) if ref.kind is EvidenceKind.FACT
    )
    changed_ref = next(
        ref for ref in extraction_evidence_refs_v1(changed) if ref.kind is EvidenceKind.FACT
    )
    assert original_ref.source_document_id == changed_ref.source_document_id
    assert original_ref.evidence_key != changed_ref.evidence_key


def test_date_grounding_preserves_approximate_precision_and_checks_quotes():
    approximate_event = {
        "event_date": date(2024, 6, 15),
        "date_text": "mid-2024",
    }
    assert not _date_supported_by_payload(approximate_event, "date:2024-06-15")

    quoted_fact = {
        "category": "timeline",
        "value": "Deployment was reported.",
        "context": "",
        "evidence_quote": "The report dates deployment to 2025-04-06.",
    }
    assert _date_supported_by_payload(quoted_fact, "date:2025-04-06")


def test_technical_pack_is_contextual_body_free_deterministic_and_bounded():
    subject_id, source_id = uuid4(), uuid4()
    indicators = tuple(
        make_indicator(source_id, f"host-{index:03d}.example") for index in range(140)
    )
    body = "rule body must remain in extraction only"
    rule = ExtractionRuleV1(
        rule_type=DetectionRuleType.YARA,
        name="Example rule",
        body=body,
        sha256=hashlib.sha256(body.encode()).hexdigest(),
        context="Detects the published sample.",
        evidence_quote="A YARA rule is provided.",
        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
        source_document_ids=(source_id,),
    )
    source = make_source(
        source_id,
        tier=ProductionReferenceTier.SUPPORTING,
        facts=(make_fact(source_id, "Supporting campaign claim"),),
        indicators=indicators,
        rules=(rule,),
    )
    extraction = make_extraction(subject_id, (source,))
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    reordered = make_extraction(
        subject_id,
        (replace(source, indicators=tuple(reversed(indicators))),),
    )
    reordered_pack = build_synthesis_evidence_pack(make_snapshot(subject_id), reordered)

    assert pack.narrative_evidence == ()
    assert len(pack.technical_evidence) == MAX_TECHNICAL_EVIDENCE_V1
    assert pack.technical_evidence == reordered_pack.technical_evidence
    assert all("body" not in record for record in pack.technical_evidence)
    assert body not in str(pack.technical_evidence)
    rule_only_source = replace(source, facts=(), indicators=())
    rule_only = make_extraction(subject_id, (rule_only_source,))
    rule_pack = build_synthesis_evidence_pack(make_snapshot(subject_id), rule_only)
    rule_record = rule_pack.technical_evidence[0]
    assert set(rule_record) == {
        "handle",
        "kind",
        "source_role",
        "editorial_role",
        "source_label",
        "type",
        "name",
        "sha256",
        "context",
        "evidence",
    }
    assert body not in str(rule_pack.technical_evidence)


def test_brief_publication_date_fallback_when_projection_omits_publication_event():
    subject_id, source_id = uuid4(), uuid4()
    source_url = "https://example.com/publication-event"
    snapshot = snapshot_with_core_source_metadata(
        make_snapshot(subject_id),
        canonical_url=source_url,
        published_at=date(2026, 2, 15),
    )
    event_date = date(2026, 10, 28)
    publication_event = make_event(
        source_id,
        (
            "Publication par ESET Research du rapport consacré aux activités APT "
            "des deuxième et troisième trimestres 2026 (28 Oct 2026)."
        ),
        event_date,
    )
    extraction = _matched_extraction(
        snapshot,
        make_source(source_id, events=(publication_event,), canonical_url=source_url),
    )
    projection = _projection_with_publication_event_as_context(snapshot, extraction)

    projected_timeline = build_synthesis_timeline(extraction, projection=projection)
    source_timeline = build_synthesis_timeline(extraction)
    fallback_warnings: list[str] = []

    assert projected_timeline == ()
    assert _source_contains_date(publication_event.evidence_quote, event_date)
    assert brief_timeline_from_extraction(extraction, source_timeline) == source_timeline
    fallback_timeline = brief_timeline_from_extraction(
        extraction,
        projected_timeline,
        snapshot=snapshot,
        warnings=fallback_warnings,
    )

    assert fallback_timeline is not None
    assert len(fallback_timeline) == 1
    assert fallback_timeline[0].event_date == event_date
    assert fallback_timeline[0].date_text == publication_event.date_text
    assert fallback_timeline[0].text == publication_event.text
    assert fallback_warnings == [BRIEF_CHRONOLOGY_SOURCE_PUBLICATION_FALLBACK_WARNING]


def test_brief_publication_fallback_recovers_event_with_period_date_text():
    subject_id, source_id = uuid4(), uuid4()
    event_date = date(2026, 10, 28)
    publication_event = make_event(
        source_id,
        "Publication par ESET Research du rapport le 28 Oct 2026.",
        event_date,
        date_text="avril-septembre 2026",
    )
    extraction = make_extraction(
        subject_id,
        (make_source(source_id, events=(publication_event,), url_suffix="period-date-text"),),
    )
    unprojected_timeline = build_synthesis_timeline(extraction)
    warnings: list[str] = []

    assert len(unprojected_timeline) == 1
    assert unprojected_timeline[0].event_date is None
    assert _source_contains_date(publication_event.evidence_quote, event_date)
    fallback_timeline = brief_timeline_from_extraction(
        extraction,
        unprojected_timeline,
        warnings=warnings,
    )

    assert fallback_timeline is not None
    assert fallback_timeline[0].event_date == event_date
    assert fallback_timeline[0].date_text is None
    assert fallback_timeline[0].text == publication_event.text
    assert warnings == [BRIEF_CHRONOLOGY_SOURCE_PUBLICATION_FALLBACK_WARNING]


@pytest.mark.parametrize(
    ("title", "publisher", "expected_text"),
    (
        (
            "מתקפות הסייבר לקראת הבחירות",
            "Calcalist",
            "Publication d'un article par Calcalist.",
        ),
        (
            "هجمات إلكترونية قبل الانتخابات",
            "Calcalist",
            "Publication d'un article par Calcalist.",
        ),
        ("Persian فارسی report", "Calcalist", "Publication d'un article par Calcalist."),
        ("Cyber attacks מתקפות", "Calcalist", "Publication d'un article par Calcalist."),
        (
            "Rapport détaillé sur les menaces",
            "Éditeur source",
            "Publication par Éditeur source de « Rapport détaillé sur les menaces ».",
        ),
        (
            "Security report 2026",
            "Example publisher",
            "Publication par Example publisher de « Security report 2026 ».",
        ),
        (
            "Security\u202ereport 2026",
            "Example publisher",
            "Publication par Example publisher de « Security report 2026 ».",
        ),
        (
            "Security report 2026",
            "إيران نيوز",
            "Publication d'un article de la source principale.",
        ),
        (
            "Security report 2026",
            "\u202e",
            "Publication d'un article de la source principale.",
        ),
    ),
)
def test_brief_metadata_publication_fallback_uses_hashed_core_source_metadata(
    title: str, publisher: str, expected_text: str
):
    subject_id, source_id = uuid4(), uuid4()
    source_url = "https://example.com/metadata-only-brief"
    snapshot = snapshot_with_core_source_metadata(
        make_snapshot(subject_id),
        canonical_url=source_url,
        published_at=date(2026, 2, 15),
        title=title,
        publisher=publisher,
    )
    changed_date_snapshot = replace(
        snapshot,
        core_sources=(replace(snapshot.core_sources[0], published_at=date(2026, 2, 16)),),
        input_hash="",
        reuse_basis_hash="",
    )
    assert changed_date_snapshot.input_hash != snapshot.input_hash
    extraction = _matched_extraction(
        snapshot,
        make_source(source_id, facts=(make_fact(source_id, "FooRAT"),), canonical_url=source_url),
    )
    warnings: list[str] = []

    timeline = brief_timeline_from_extraction(
        extraction,
        (),
        snapshot=snapshot,
        warnings=warnings,
    )

    assert timeline is not None
    assert len(timeline) == 1
    assert timeline[0].event_date == date(2026, 2, 15)
    assert timeline[0].date_text is None
    assert timeline[0].text == expected_text
    assert timeline[0].evidence_refs[0].source_document_id == source_id
    assert timeline[0].evidence_refs[0].kind is EvidenceKind.SOURCE_METADATA
    assert warnings == [BRIEF_CHRONOLOGY_METADATA_PUBLICATION_FALLBACK_WARNING]


@pytest.mark.parametrize(
    ("published_at", "tier", "kind", "editorial_role"),
    (
        (
            date(2026, 3, 2),
            ProductionReferenceTier.CORE,
            ProductionReferenceKind.PUBLICATION,
            ProductionEditorialRole.PRIMARY,
        ),
        (
            date(2024, 12, 31),
            ProductionReferenceTier.CORE,
            ProductionReferenceKind.PUBLICATION,
            ProductionEditorialRole.PRIMARY,
        ),
        (
            None,
            ProductionReferenceTier.CORE,
            ProductionReferenceKind.PUBLICATION,
            ProductionEditorialRole.PRIMARY,
        ),
        (
            date(2026, 2, 15),
            ProductionReferenceTier.SUPPORTING,
            ProductionReferenceKind.PUBLICATION,
            ProductionEditorialRole.CORROBORATION,
        ),
        (
            date(2026, 2, 15),
            ProductionReferenceTier.CORE,
            ProductionReferenceKind.PUBLICATION,
            ProductionEditorialRole.CORROBORATION,
        ),
        (
            date(2026, 2, 15),
            ProductionReferenceTier.CORE,
            ProductionReferenceKind.TECHNICAL_RESOURCE,
            ProductionEditorialRole.PRIMARY,
        ),
    ),
)
def test_brief_metadata_publication_fallback_rejects_ineligible_source_metadata(
    published_at: date | None,
    tier: ProductionReferenceTier,
    kind: ProductionReferenceKind,
    editorial_role: ProductionEditorialRole,
) -> None:
    subject_id, source_id = uuid4(), uuid4()
    source_url = "https://example.com/ineligible-metadata"
    snapshot = snapshot_with_core_source_metadata(
        make_snapshot(subject_id),
        canonical_url=source_url,
        published_at=published_at,
    )
    extraction = _matched_extraction(
        snapshot,
        make_source(
            source_id,
            tier=tier,
            kind=kind,
            editorial_role=editorial_role,
            canonical_url=source_url,
        ),
    )
    warnings: list[str] = []

    assert (
        brief_timeline_from_extraction(extraction, (), snapshot=snapshot, warnings=warnings) is None
    )
    assert warnings == []


def test_brief_metadata_publication_fallback_selects_earliest_then_url():
    subject_id = uuid4()
    snapshot = make_snapshot(subject_id)
    candidate_ids = (uuid4(), uuid4(), uuid4())
    metadata_rows = (
        (candidate_ids[0], "https://example.com/z-report", "Z report", date(2026, 2, 10)),
        (candidate_ids[1], "https://example.com/a-report", "A report", date(2026, 2, 10)),
        (candidate_ids[2], "https://example.com/next-day", "Next day", date(2026, 2, 11)),
    )
    sources = tuple(
        ProductionInputSource(
            discovery_candidate_id=candidate_id,
            source_candidate_id=uuid4(),
            canonical_url=source_url,
            role=SourceRole.PRIMARY,
            title=title,
            publisher="Example publisher",
            published_at=published_at,
            tlp=TLP.CLEAR,
            sensitivity="clear",
            external_llm_allowed=True,
        )
        for candidate_id, source_url, title, published_at in metadata_rows
    )
    snapshot = replace(
        snapshot,
        member_candidate_ids=candidate_ids,
        core_sources=sources,
        input_hash="",
        reuse_basis_hash="",
    )
    document_ids = tuple(uuid4() for _ in metadata_rows)
    extraction = _matched_extraction(
        snapshot,
        *(
            make_source(source_id, canonical_url=source_url)
            for source_id, (_, source_url, _, _) in zip(document_ids, metadata_rows, strict=True)
        ),
    )

    timeline = brief_timeline_from_extraction(extraction, (), snapshot=snapshot)

    assert timeline is not None
    assert timeline[0].event_date == date(2026, 2, 10)
    assert timeline[0].text == "Publication par Example publisher de « A report »."
    assert timeline[0].evidence_refs[0].source_document_id == document_ids[1]


def test_brief_metadata_publication_fallback_bounds_and_normalizes_source_text():
    subject_id, source_id = uuid4(), uuid4()
    source_url = "https://example.com/long-source-metadata"
    snapshot = snapshot_with_core_source_metadata(
        make_snapshot(subject_id),
        canonical_url=source_url,
        published_at=date(2026, 2, 15),
        title="Rapport détaillé " * 40 + "\nComplément",
        publisher="Éditeur principal\n" * 20,
    )
    extraction = _matched_extraction(
        snapshot,
        make_source(source_id, canonical_url=source_url),
    )

    timeline = brief_timeline_from_extraction(extraction, (), snapshot=snapshot)

    assert timeline is not None
    assert "\n" not in timeline[0].text
    assert len(timeline[0].text) < 400
    assert timeline[0].text.startswith("Publication par Éditeur principal")


@pytest.mark.asyncio
async def test_brief_publication_fallback_warning_is_persisted_in_diagnostics():
    subject_id, source_id = uuid4(), uuid4()
    source_url = "https://example.com/brief-fallback-diagnostics"
    event_date = date(2026, 2, 15)
    snapshot = snapshot_with_core_source_metadata(
        make_snapshot(subject_id),
        canonical_url=source_url,
        published_at=event_date,
        title="Rapport de test",
        publisher="ESET Research",
    )
    extraction = _matched_extraction(
        snapshot,
        make_source(
            source_id,
            facts=(make_fact(source_id, "FooRAT"),),
            canonical_url=source_url,
        ),
    )
    projection = build_relevance_projection(snapshot, extraction)
    evidence_pack = build_synthesis_evidence_pack(snapshot, extraction, projection)
    handle = str(evidence_pack.narrative_evidence[0]["handle"])
    proposal = SynthesisProposalV1(
        title="[ESET] Décrit FooRAT",
        lead=(
            SynthesisClaimProposalV1(
                text="Le rapport identifie FooRAT.",
                evidence_handles=(handle,),
            ),
        ),
        sections=(),
    )
    gateway = _RecordingGateway(lambda request: _succeeded(request, proposal))
    projection_blob_id = uuid4()
    world = _service_world(
        snapshot,
        extraction,
        (make_document(subject_id, source_id),),
        gateway,
        extra_payloads={projection_blob_id: relevance_projection_to_json(projection)},
    )
    projection_artifact = ProductionArtifact(
        production_run_id=world.run.id,
        subject_id=subject_id,
        stage=ProductionArtifactStage.RELEVANCE_PROJECTION,
        version=1,
        input_hash=projection.input_hash,
        status=ProductionArtifactStatus.VERIFIED,
        canonical_blob_id=projection_blob_id,
    )
    routing_decision = ProductionRoutingDecisionV1(
        decision_id=uuid4(),
        production_run_id=world.run.id,
        pipeline_generation=world.run.pipeline_generation,
        extraction_artifact_id=world.artifact.id,
        extraction_artifact_hash=canonical_extraction_hash(extraction),
        relevance_artifact_id=projection_artifact.id,
        relevance_artifact_hash=projection.projection_hash,
        input_hash="d" * 64,
        policy_version="test-publication-routing-v1",
        status=RoutingStatus.DECIDED,
        publication_kind=PublicationKind.BRIEF,
        reason_code=RoutingReasonCode.NO_SUBJECT_IOC,
        confirmed_ioc_count=0,
        contextual_ioc_count=0,
        ambiguous_ioc_count=0,
        critical_source_diagnostics=(),
        decided_at=datetime.now(UTC),
        decision_hash="e" * 64,
    )

    result = await world.service.execute(
        world.run,
        snapshot,
        world.artifact,
        projection_artifact,
        routing_decision=routing_decision,
    )

    assert result.status is SynthesisExecutionStatus.SUCCEEDED
    synthesis = world.writer.calls[0]["synthesis"]
    assert isinstance(synthesis, ProductionSynthesisV1)
    assert len(synthesis.timeline) == 1
    assert synthesis.timeline[0].event_date == event_date
    assert synthesis.timeline[0].text == "Publication par ESET Research de « Rapport de test »."
    assert synthesis.timeline[0].evidence_refs[0].kind is EvidenceKind.SOURCE_METADATA
    assert BRIEF_CHRONOLOGY_METADATA_PUBLICATION_FALLBACK_WARNING in synthesis.warnings
    assert world.writer.calls[0]["snapshot"] == snapshot
    diagnostics = world.writer.calls[0]["diagnostics"]
    assert isinstance(diagnostics, dict)
    assert BRIEF_CHRONOLOGY_METADATA_PUBLICATION_FALLBACK_WARNING in diagnostics["warnings"]


def test_brief_publication_date_fallback_requires_a_verifying_quote():
    subject_id, source_id = uuid4(), uuid4()
    event_date = date(2026, 10, 28)
    publication_event = replace(
        make_event(
            source_id,
            "Publication par ESET Research du rapport consacré aux activités APT.",
            event_date,
            date_text="28 October 2026",
        ),
        evidence_quote="The source discusses the report without stating its publication date.",
    )
    extraction = make_extraction(
        subject_id,
        (make_source(source_id, events=(publication_event,), url_suffix="unverified-date"),),
    )

    warnings: list[str] = []
    assert brief_timeline_from_extraction(extraction, (), warnings=warnings) is None
    assert warnings == []


def test_subject_linked_brief_chronology_takes_precedence_over_publication_fallback():
    subject_id, source_id = uuid4(), uuid4()
    source_url = "https://example.com/subject-event-precedence"
    snapshot = snapshot_with_core_source_metadata(
        make_snapshot(subject_id),
        canonical_url=source_url,
        published_at=date(2026, 2, 15),
    )
    publication_event = make_event(
        source_id,
        "Publication par ESET Research du rapport le 28 Oct 2026.",
        date(2026, 10, 28),
        date_text="28 October 2026",
    )
    subject_event = make_event(
        source_id,
        "MuddyWater activity began on 3 March 2026.",
        date(2026, 3, 3),
        date_text="3 March 2026",
    )
    extraction = _matched_extraction(
        snapshot,
        make_source(
            source_id,
            events=(publication_event, subject_event),
            canonical_url=source_url,
        ),
    )
    projection = _projection_with_publication_event_as_context(snapshot, extraction)
    timeline = build_synthesis_timeline(extraction, projection=projection)

    warnings: list[str] = []
    brief_timeline = brief_timeline_from_extraction(
        extraction,
        timeline,
        snapshot=snapshot,
        warnings=warnings,
    )

    assert len(timeline) == 1
    assert brief_timeline == timeline
    assert brief_timeline[0].text == subject_event.text
    assert warnings == []


@pytest.mark.asyncio
async def test_article_synthesis_does_not_apply_brief_publication_date_fallback():
    subject_id, source_id = uuid4(), uuid4()
    source_url = "https://example.com/article-no-brief-fallback"
    snapshot = snapshot_with_core_source_metadata(
        make_snapshot(subject_id),
        canonical_url=source_url,
        published_at=date(2026, 2, 15),
    )
    source = make_source(
        source_id,
        facts=(make_fact(source_id, "FooRAT"),),
        canonical_url=source_url,
    )
    extraction = _matched_extraction(snapshot, source)
    projection = build_relevance_projection(snapshot, extraction)
    evidence_pack = build_synthesis_evidence_pack(snapshot, extraction, projection)
    handle = str(evidence_pack.narrative_evidence[0]["handle"])
    proposal = SynthesisProposalV1.model_validate(
        make_proposal("FooRAT was identified in the report.", handle)
    )
    gateway = _RecordingGateway(lambda request: _succeeded(request, proposal))
    projection_blob_id = uuid4()
    world = _service_world(
        snapshot,
        extraction,
        (make_document(subject_id, source_id),),
        gateway,
        extra_payloads={projection_blob_id: relevance_projection_to_json(projection)},
    )
    projection_artifact = ProductionArtifact(
        production_run_id=world.run.id,
        subject_id=subject_id,
        stage=ProductionArtifactStage.RELEVANCE_PROJECTION,
        version=1,
        input_hash=projection.input_hash,
        status=ProductionArtifactStatus.VERIFIED,
        canonical_blob_id=projection_blob_id,
    )

    result = await world.service.execute(
        world.run,
        snapshot,
        world.artifact,
        projection_artifact,
    )

    assert result.status is SynthesisExecutionStatus.SUCCEEDED
    assert result.model_calls == 1
    synthesis = world.writer.calls[0]["synthesis"]
    assert isinstance(synthesis, ProductionSynthesisV1)
    assert synthesis.timeline == ()


def test_timeline_deduplicates_events_and_sorts_dated_before_undated():
    subject_id = uuid4()
    first_id, second_id = uuid4(), uuid4()
    shared_date = date(2026, 7, 2)
    shared_text = "The campaign began."
    first = make_source(
        first_id,
        events=(
            make_event(first_id, "Undated activity", None),
            make_event(first_id, shared_text, shared_date, date_text="2 July 2026"),
            make_event(first_id, "Later activity", date(2026, 7, 4)),
        ),
        url_suffix="a-event",
    )
    second = make_source(
        second_id,
        tier=ProductionReferenceTier.SUPPORTING,
        events=(make_event(second_id, shared_text, shared_date, date_text="2 July 2026"),),
        url_suffix="b-event",
    )
    timeline = build_synthesis_timeline(make_extraction(subject_id, (second, first)))

    assert [entry.event_date for entry in timeline] == [
        date(2026, 7, 2),
        date(2026, 7, 4),
        None,
    ]
    assert timeline[0].text == shared_text
    assert len(timeline[0].evidence_refs) == 2
    assert timeline == build_synthesis_timeline(make_extraction(subject_id, (first, second)))


def test_timeline_resolves_english_and_french_dates_and_handles_relative_wording():
    subject_id, source_id = uuid4(), uuid4()
    date_texts = (
        "2026-09-17",
        "mid-2023",
        "mid-2025",
        "late December 2023",
        "early 2025",
        "February 2025",
        "février 2025",
        "2013",
        "late 2024",
        "Q2 2026",
        "2019",
        "Also that year",
        "fin 2024",
        "début 2025",
    )
    source = make_source(
        source_id,
        events=(
            *(
                make_event(source_id, f"English bulletin event {index}", None, date_text=text)
                for index, text in enumerate(date_texts)
            ),
            make_event(source_id, "Event without a date", None),
        ),
        url_suffix="timeline-language",
    )
    extraction = make_extraction(subject_id, (source,))

    timeline = build_synthesis_timeline(extraction)
    assert len(timeline) == len(date_texts) + 1
    resolved = [
        entry
        for entry in timeline
        if entry.date_text is not None and entry.date_text != "Also that year"
    ]
    resolved_dates = [resolve_timeline_date_text(entry.date_text) for entry in resolved]
    assert all(resolved_date is not None for resolved_date in resolved_dates)
    assert resolved_dates == sorted(
        resolved_date for resolved_date in resolved_dates if resolved_date is not None
    )
    assert timeline[-2].date_text is None
    assert timeline[-1].date_text == "Also that year"
    assert {entry.date_text for entry in timeline if entry.date_text is not None} == set(date_texts)
    assert timeline == build_synthesis_timeline(
        make_extraction(
            subject_id,
            (replace(source, events=tuple(reversed(source.events))),),
        )
    )

    warnings: list[str] = []
    filtered_timeline = build_synthesis_timeline(extraction, warnings=warnings)
    assert len(filtered_timeline) == len(date_texts)
    assert "Also that year" not in {entry.date_text for entry in filtered_timeline}
    assert filtered_timeline[-1].date_text is None
    assert warnings == ["Dropped 1 timeline event with unresolvable date wording."]


def test_timeline_deduplicates_normalized_text_and_preserves_a_stable_display_value():
    subject_id = uuid4()
    first_id, second_id = uuid4(), uuid4()
    event_date = date(2025, 2, 2)
    first = make_source(
        first_id,
        events=(
            make_event(
                first_id,
                "Operation began!",
                event_date,
                date_text="February 2, 2025",
            ),
        ),
        url_suffix="timeline-normalized-a",
    )
    second = make_source(
        second_id,
        events=(
            make_event(
                second_id,
                "operation began.",
                event_date,
                date_text="2 February 2025",
            ),
        ),
        url_suffix="timeline-normalized-b",
    )

    timeline = build_synthesis_timeline(make_extraction(subject_id, (first, second)))
    reversed_timeline = build_synthesis_timeline(make_extraction(subject_id, (second, first)))

    assert timeline == reversed_timeline
    assert len(timeline) == 1
    assert timeline[0].event_date == event_date
    assert timeline[0].date_text == "2 February 2025"
    assert len(timeline[0].evidence_refs) == 2


def test_uncertainties_union_provenance_and_delta_compares_exact_refs():
    subject_id = uuid4()
    first_id, second_id = uuid4(), uuid4()
    shared = "Attribution remains uncertain."
    previous = make_extraction(
        subject_id,
        (
            make_source(
                first_id,
                facts=(make_fact(first_id, "OldRAT"),),
                uncertainties=(shared, "Scope is unknown."),
                url_suffix="a-uncertainty",
            ),
            make_source(
                second_id,
                tier=ProductionReferenceTier.SUPPORTING,
                uncertainties=(shared,),
                url_suffix="b-uncertainty",
            ),
        ),
    )
    current = make_extraction(
        subject_id,
        (
            make_source(
                first_id,
                facts=(make_fact(first_id, "NewRAT"),),
                uncertainties=(shared, "Scope is unknown."),
                url_suffix="a-uncertainty",
            ),
            make_source(
                second_id,
                tier=ProductionReferenceTier.SUPPORTING,
                uncertainties=(shared,),
                url_suffix="b-uncertainty",
            ),
        ),
    )

    uncertainties = build_synthesis_uncertainties(previous)
    shared_uncertainty = next(item for item in uncertainties if item.text == shared)
    assert shared_uncertainty.source_document_ids == (first_id,)
    assert tuple(item.text for item in uncertainties) == (
        "Attribution remains uncertain.",
        "Scope is unknown.",
    )

    delta = build_synthesis_delta(previous, current)
    previous_refs = set(extraction_evidence_refs_v1(previous))
    current_refs = set(extraction_evidence_refs_v1(current))
    assert set(delta.added_evidence) == current_refs - previous_refs
    assert set(delta.removed_evidence) == previous_refs - current_refs
    assert set(delta.unchanged_evidence) == previous_refs & current_refs


def test_ioc_rules_uncertainty_is_excluded_from_synthesis_and_enrichment_packs():
    subject_id = uuid4()
    core_id, supporting_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    support_uncertainty = "The supporting source does not verify attribution."
    extraction = replace(
        make_extraction(
            subject_id,
            (
                make_source(
                    core_id,
                    facts=(make_fact(core_id, "CoreReport"),),
                    uncertainties=("The campaign operator is not identified.",),
                    url_suffix="core-uncertainty",
                ),
                make_source(
                    supporting_id,
                    tier=ProductionReferenceTier.SUPPORTING,
                    uncertainties=(support_uncertainty,),
                    url_suffix="supporting-uncertainty",
                ),
            ),
        ),
        production_input_hash=snapshot.input_hash,
    )
    synthesis_pack = build_synthesis_evidence_pack(snapshot, extraction)
    core_uncertainty = next(
        ref
        for ref, payload in extraction_evidence_elements(extraction)
        if ref.kind is EvidenceKind.UNCERTAINTY
        and ref.source_document_id == core_id
        and payload.get("text") == "The campaign operator is not identified."
    )
    supporting_uncertainty = next(
        ref
        for ref, payload in extraction_evidence_elements(extraction)
        if ref.kind is EvidenceKind.UNCERTAINTY
        and ref.source_document_id == supporting_id
        and payload.get("text") == support_uncertainty
    )

    assert support_uncertainty in extraction.sources[1].uncertainties
    assert synthesis_pack.handle_for(core_uncertainty) is not None
    assert synthesis_pack.handle_for(supporting_uncertainty) is None
    uncertainties = build_synthesis_uncertainties(extraction)
    assert {source_id for item in uncertainties for source_id in item.source_document_ids} == {
        core_id
    }

    synthesis = _canonical_synthesis(snapshot, extraction)
    synthesis = replace(
        synthesis,
        lead=(SynthesisParagraphV1(support_uncertainty, (supporting_uncertainty,)),),
    )
    enrichment_pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    assert supporting_uncertainty not in enrichment_pack._handle_to_ref.values()
    assert supporting_uncertainty not in enrichment_pack._reserve_handle_to_ref.values()
    assert support_uncertainty not in str(enrichment_pack.narrative_evidence)
    assert support_uncertainty not in str(enrichment_pack.current_synthesis)
    assert support_uncertainty not in str(enrichment_pack.reserve_evidence)
    assert not enrichment_pack.current_synthesis["lead"]


def test_uncertainties_filter_known_noise_and_merge_punctuation_variants():
    subject_id = uuid4()
    first_id, second_id = uuid4(), uuid4()
    first = make_source(
        first_id,
        uncertainties=(
            "Attribution remains uncertain!",
            "No complete YARA, Sigma, Suricata, or Snort detection rule is visible "
            "in the archived capture.",
            'The archived capture ends with the incomplete text "Address-po" ...',
            "...the supplied artifact schema has no blockchain-address type...",
            "La capture tronquée se termine sur un texte incomplet.",
        ),
        url_suffix="uncertainty-noise-a",
    )
    second = make_source(
        second_id,
        uncertainties=("attribution-remains uncertain.",),
        url_suffix="uncertainty-noise-b",
    )

    uncertainties = build_synthesis_uncertainties(make_extraction(subject_id, (first, second)))

    assert len(uncertainties) == 1
    assert uncertainties[0].text == "Attribution remains uncertain!"
    assert uncertainties[0].source_document_ids == tuple(sorted((first_id, second_id), key=str))


def test_uncertainties_are_capped_in_stable_normalized_order():
    subject_id, source_id = uuid4(), uuid4()
    values = tuple(f"Analytic issue {index:02d} remains unresolved" for index in range(12))
    source = make_source(source_id, uncertainties=values, url_suffix="uncertainty-cap")

    uncertainties = build_synthesis_uncertainties(make_extraction(subject_id, (source,)))

    assert len(uncertainties) == MAX_SYNTHESIS_UNCERTAINTIES
    assert tuple(item.text for item in uncertainties) == values[:MAX_SYNTHESIS_UNCERTAINTIES]


def test_proposal_resolves_exact_handles_to_canonical_evidence_refs():
    subject_id, source_id = uuid4(), uuid4()
    extraction = make_extraction(
        subject_id,
        (make_source(source_id, facts=(make_fact(source_id, "FooRAT"),)),),
    )
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    handle = str(pack.narrative_evidence[0]["handle"])

    lead, sections = validate_synthesis_proposal(
        make_proposal("FooRAT was identified in the report.", handle), pack, extraction
    )

    assert lead[0].text == "FooRAT was identified in the report."
    assert lead[0].evidence_refs == (pack.resolve_handle(handle),)
    assert sections[0].kind is SynthesisSectionKind.OVERVIEW
    assert sections[0].heading == "Overview"
    assert not hasattr(lead[0], "evidence_handles")


def test_one_paragraph_can_cite_multiple_supporting_handles():
    subject_id, source_id = uuid4(), uuid4()
    extraction = make_extraction(
        subject_id,
        (
            make_source(
                source_id,
                facts=(make_fact(source_id, "FooRAT"), make_fact(source_id, "BarRAT")),
            ),
        ),
    )
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    handles_by_value = {
        str(record["value"]): str(record["handle"])
        for record in pack.narrative_evidence
        if record["kind"] == EvidenceKind.FACT.value
    }
    proposal = {
        "lead": [
            {
                "text": "FooRAT and BarRAT are both named in the report.",
                "evidence_handles": [handles_by_value["FooRAT"], handles_by_value["BarRAT"]],
            }
        ],
        "sections": [],
    }

    lead, sections = validate_synthesis_proposal(proposal, pack, extraction)

    assert sections == ()
    assert set(lead[0].evidence_refs) == {
        pack.resolve_handle(handles_by_value["FooRAT"]),
        pack.resolve_handle(handles_by_value["BarRAT"]),
    }


def test_proposal_rejects_unknown_handle_and_malformed_schema():
    subject_id, source_id = uuid4(), uuid4()
    extraction = make_extraction(
        subject_id,
        (make_source(source_id, facts=(make_fact(source_id, "FooRAT"),)),),
    )
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)

    known_handle = str(pack.narrative_evidence[0]["handle"])
    with pytest.raises(SynthesisProposalControlError) as unknown:
        validate_synthesis_proposal(
            make_wire_proposal_with_section_claim(
                "FooRAT est décrit dans le rapport.", known_handle, "E999"
            ),
            pack,
            extraction,
        )
    assert unknown.value.code == "synthesis_unknown_evidence"
    assert unknown.value.reason == (
        "synthesis_unknown_evidence:claim=C009:literal_kind=evidence_handle:"
        "literal_value=E999:reason=not_in_extraction"
    )
    malformed = make_proposal("FooRAT was identified.", str(pack.narrative_evidence[0]["handle"]))
    malformed["subject_id"] = str(subject_id)
    assert_proposal_error(
        lambda: validate_synthesis_proposal(malformed, pack, extraction),
        "synthesis_output_invalid",
    )
    empty_refs = make_proposal("FooRAT was identified.", "unused")
    empty_refs["lead"] = [{"text": "FooRAT was identified.", "evidence_handles": []}]
    assert_proposal_error(
        lambda: validate_synthesis_proposal(empty_refs, pack, extraction),
        "synthesis_output_invalid",
    )


def _pack_with_cross_source_relation(
    relation_type: RelevanceSourcePairRelation = RelevanceSourcePairRelation.LINK_NOT_DEMONSTRATED,
    *,
    counter_indicated: bool = False,
):
    subject_id = uuid4()
    first_id, second_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = _matched_extraction(
        snapshot,
        make_source(first_id, facts=(make_fact(first_id, "FooRAT"),), url_suffix="first"),
        make_source(second_id, facts=(make_fact(second_id, "BarRAT"),), url_suffix="second"),
    )
    refs = {
        ref.source_document_id: ref
        for ref, _ in extraction_evidence_elements(extraction)
        if ref.kind is EvidenceKind.FACT
    }
    relation = RelevanceSourcePairRelationV1(
        relation=relation_type,
        reason="The sources describe distinct activity.",
        supporting_evidence_refs=(refs[first_id], refs[second_id]),
    )
    projection = build_relevance_projection(snapshot, extraction, source_pair_relations=(relation,))
    if counter_indicated:
        projection = replace(
            projection,
            classifications=tuple(
                replace(item, classification=RelevanceClassification.COUNTER_INDICATION)
                if item.evidence_ref == refs[second_id]
                else item
                for item in projection.classifications
            ),
        )
    pack = build_synthesis_evidence_pack(snapshot, extraction, projection)
    return pack, extraction, refs, first_id, second_id


def test_relation_supporting_fact_has_a_single_handle_in_the_pack():
    pack, _, refs, first_id, second_id = _pack_with_cross_source_relation()

    assert pack.reserve_evidence == ()
    assert len(set(pack._handle_to_ref.values())) == len(pack._handle_to_ref)
    first_handle = pack.handle_for(refs[first_id])
    second_handle = pack.handle_for(refs[second_id])
    assert first_handle is not None and second_handle is not None
    assert set(pack.source_pair_relations[0]["supporting_handles"]) == {first_handle, second_handle}


def test_counter_indicated_fact_stays_reserve_only_while_relation_reuses_catalogue_handle():
    pack, _, refs, first_id, second_id = _pack_with_cross_source_relation(counter_indicated=True)

    assert pack.handle_for(refs[second_id]) is None
    assert [record["handle"] for record in pack.reserve_evidence] == ["R001"]
    assert pack.resolve_handle("R001") == refs[second_id]
    assert set(pack.source_pair_relations[0]["supporting_handles"]) == {
        pack.handle_for(refs[first_id]),
        "R001",
    }
    assert len(set(pack._handle_to_ref.values())) == len(pack._handle_to_ref)


def test_enrichment_pack_tolerates_synthesis_citing_out_of_scope_relation_fact():
    subject_id = uuid4()
    first_id, second_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = _matched_extraction(
        snapshot,
        make_source(first_id, facts=(make_fact(first_id, "FooRAT"),), url_suffix="first"),
        make_source(second_id, facts=(make_fact(second_id, "BarRAT"),), url_suffix="second"),
    )
    refs = {
        ref.source_document_id: ref
        for ref, _ in extraction_evidence_elements(extraction)
        if ref.kind is EvidenceKind.FACT
    }
    relation = RelevanceSourcePairRelationV1(
        relation=RelevanceSourcePairRelation.LINK_NOT_DEMONSTRATED,
        reason="The sources describe distinct activity.",
        supporting_evidence_refs=(refs[first_id], refs[second_id]),
    )
    projection = build_relevance_projection(snapshot, extraction, source_pair_relations=(relation,))
    projection = replace(
        projection,
        classifications=tuple(
            replace(item, classification=RelevanceClassification.OUT_OF_SCOPE)
            if item.evidence_ref == refs[second_id]
            else item
            for item in projection.classifications
        ),
    )
    synthesis = replace(
        _canonical_synthesis(snapshot, extraction),
        lead=(
            SynthesisParagraphV1(
                "FooRAT was identified; BarRAT is not shown to be linked.",
                (refs[first_id], refs[second_id]),
            ),
        ),
    )

    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis, projection)

    assert refs[second_id] not in pack._handle_to_ref.values()
    [paragraph] = pack.current_synthesis["lead"]
    assert [pack.resolve_handle(handle) for handle in paragraph["evidence_handles"]] == [
        refs[first_id]
    ]


def test_proposal_tolerates_the_same_evidence_cited_twice():
    subject_id, source_id = uuid4(), uuid4()
    extraction = make_extraction(
        subject_id,
        (make_source(source_id, facts=(make_fact(source_id, "FooRAT"),)),),
    )
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    handle = str(pack.narrative_evidence[0]["handle"])
    proposal = {
        "lead": [{"text": "FooRAT was identified.", "evidence_handles": [handle, handle]}],
        "sections": [],
    }

    lead, _ = validate_synthesis_proposal(proposal, pack, extraction)

    assert lead[0].evidence_refs == (pack.resolve_handle(handle),)
    parsed = parse_synthesis_proposal_wire(
        f"@@LEAD@@\n@@CLAIM L001@@\nEVIDENCE: {handle}, {handle}\nTEXT: FooRAT was identified.\n"
    )
    assert parsed.rejections == ()
    assert parsed.proposal is not None
    assert parsed.proposal.lead[0].evidence_handles == (handle,)


def test_output_invalid_carries_a_diagnosable_reason():
    subject_id, source_id = uuid4(), uuid4()
    extraction = make_extraction(
        subject_id,
        (make_source(source_id, facts=(make_fact(source_id, "FooRAT"),)),),
    )
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    handle = str(pack.narrative_evidence[0]["handle"])

    with pytest.raises(SynthesisProposalControlError) as plain:
        validate_synthesis_proposal(make_proposal("# Overview", handle), pack, extraction)
    malformed = make_proposal("FooRAT was identified.", handle)
    malformed["subject_id"] = str(subject_id)
    with pytest.raises(SynthesisProposalControlError) as shape:
        validate_synthesis_proposal(malformed, pack, extraction)

    assert plain.value.reason.startswith("plain_text_violation:claim=unknown:trigger=")
    assert shape.value.reason == "malformed_proposal"


@pytest.mark.parametrize(
    ("text", "trigger", "span"),
    (
        ("Le marqueur <!-- apparaît.", "xml_markup", "<!--"),
        ("Un terme **important** est cité.", "markdown_or_html", "**"),
        ("| A | B |\n| --- | --- |", "table", "| --- | --- |"),
        ("Texte\n@@END CLAIM@@", "wire_marker", "@@END CLAIM@@"),
        ("Voir [E001] pour le détail.", "source_marker", "[E001]"),
    ),
)
def test_plain_text_violation_reason_localizes_claim_trigger_and_bounded_span(
    text: str, trigger: str, span: str
) -> None:
    with pytest.raises(SynthesisProposalControlError) as invalid:
        synthesis_module._validate_plain_text(text, claim_id="C007")

    assert invalid.value.reason == (
        f"plain_text_violation:claim=C007:trigger={trigger}:span={span}"
    )
    excerpt = invalid.value.reason.rsplit(":span=", maxsplit=1)[1]
    assert len(excerpt) <= 80
    assert "\n" not in excerpt and "\r" not in excerpt


def test_legacy_plain_text_accepts_a_literal_typst_include_reference() -> None:
    synthesis_module._validate_plain_text("The report literally mentions #include as text.")


def test_plain_text_corrective_request_keeps_brief_prompt_hash_and_base_version() -> None:
    prompt = build_brief_synthesis_prompt(
        subject_title="Fixture article",
        publication_language="fr",
        tlp="clear",
        discovery_summary="Fixture summary.",
        actor_or_campaign="Fixture actor",
        period_start="2026-01-01",
        period_end="2026-02-01",
        evidence_blocks=(("@@EVIDENCE E001@@", "TEXT:", "Observation de test."),),
        reserve_blocks=(),
    )
    request = ModelRequest(
        text=prompt,
        prompt_template_id="production-synthesis-brief",
        prompt_template_version=BRIEF_SYNTHESIS_PROMPT_VERSION,
        evidence_pack_hash="a" * 64,
        external_llm_allowed=True,
        routing_hint=ModelRoutingHint.PREMIUM_SYNTHESIS,
        metadata={"synthesis_input_hash": "b" * 64},
        run_id=uuid4(),
    )
    error = SynthesisProposalControlError(
        SynthesisProposalErrorCode.OUTPUT_INVALID,
        "plain_text_violation:claim=L001:trigger=xml_markup:span=<!--",
    )

    initial_raw_text = "@@LEAD@@\n@@CLAIM L001@@\nTEXT: original proposal"
    corrective = synthesis_module._build_synthesis_corrective_request(
        request, error, initial_raw_text
    )
    corrective_replay = synthesis_module._build_synthesis_corrective_request(
        request, error, initial_raw_text
    )

    assert corrective is not None and corrective_replay is not None
    correction_request, _fingerprint, _violation = corrective
    replay_request, _replay_fingerprint, _replay_violation = corrective_replay
    assert hashlib.sha256(request.text.encode("utf-8")).hexdigest() == (
        "809ce91cc6d34071e03e65b3f365868a2dfd83b3f68f84abffd0fb8184561d68"
    )
    assert correction_request.text.startswith(request.text)
    assert correction_request.metadata["synthesis_input_hash"] == "b" * 64
    assert correction_request.prompt_template_version == BRIEF_SYNTHESIS_PROMPT_VERSION
    assert correction_request.metadata["synthesis_corrective_prompt_version"] == (
        "production-synthesis-corrective-v3-plain-text"
    )
    assert initial_raw_text in correction_request.text
    assert replay_request.run_id == correction_request.run_id


def test_synthesis_policy_versions_pin_validator_and_wire_diagnostics() -> None:
    assert SYNTHESIS_POLICY_VERSION == "production-synthesis-v7-source-domain-grounding"
    assert synthesis_module.SYNTHESIS_VALIDATOR_VERSION == (
        "synthesis-validator-v10-article-overview"
    )
    assert synthesis_module.SYNTHESIS_PROMPT_VERSION == (
        "synthesis-draft-v16-article-evidence-length"
    )
    assert "toujours chaque observation en français" in SYNTHESIS_EDITORIAL_CONTRACT_V7
    assert "quelle que soit la langue des" in SYNTHESIS_EDITORIAL_CONTRACT_V7
    assert "MISSING COVERAGE: <thème non documenté dans les sources fournies>." in (
        SYNTHESIS_EDITORIAL_CONTRACT_V7
    )
    assert "TEXT: one plain-text synthesis paragraph in the publication language" in (
        SYNTHESIS_EDITORIAL_CONTRACT_V7
    )
    assert synthesis_module.SYNTHESIS_WIRE_PARSER_VERSION == (
        "synthesis-text-parser-v9-placeholder-token-normalization"
    )


@pytest.mark.asyncio
async def test_article_prompt_contract_and_output_budget_are_structured_and_abstract() -> None:
    world = _fresh_setup()
    result = await world.service.execute(world.run, world.snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.SUCCEEDED
    request = world.gateway.calls[0][0]
    prompt = request.text
    assert request.prompt_template_version == "synthesis-draft-v16-article-evidence-length"
    assert "Contract version: synthesis-article-structured-v2-overview-evidence" in prompt
    assert "HEADING: Vue d'ensemble" in prompt
    assert "Victimologie :" in prompt
    assert "Arsenal :" in prompt
    assert "Objectif principal :" in prompt
    assert "Détection et hunting" in prompt
    assert "Do not return @@EMPTY@@ for ARTICLE" in prompt
    assert "Write a date only when its year appears in evidence cited by that claim" in prompt
    assert "write the day and month without a year" in prompt
    assert "host or network paths, registry keys, mutexes, user-agents, ports, commands" in (
        " ".join(prompt.split())
    )
    for removed_floor in (
        "1,500 words",
        "1500 words",
        "2,500-5,000 words",
        "at least four further sections",
        "at least four distinct headings",
    ):
        assert removed_floor not in prompt.casefold()
    assert request.parameters == {"max_output_tokens": 12_000}
    assert "CN2609_typ" not in prompt
    assert "RU2609_typ" not in prompt
    assert "article01" not in prompt
    assert not hasattr(synthesis_module, "ARTICLE_SYNTHESIS_MIN_WORDS")
    assert not hasattr(synthesis_module, "ARTICLE_SYNTHESIS_MIN_FOLLOW_ON_SECTIONS")
    assert not hasattr(synthesis_module, "ARTICLE_SYNTHESIS_REQUIRED_HEADINGS")


def test_article_wire_contract_accepts_and_rejects_required_structure() -> None:
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = make_extraction(
        subject_id,
        (make_source(source_id, facts=(make_fact(source_id, "FooRAT"),)),),
    )
    pack = build_synthesis_evidence_pack(snapshot, extraction)
    handle = str(pack.narrative_evidence[0]["handle"])
    generic = SynthesisProposalV1.model_validate(make_proposal("Le rapport décrit FooRAT.", handle))
    article = _articleize_test_proposal(generic)

    parsed = parse_synthesis_proposal_wire(_proposal_wire(article))
    assert parsed.proposal is not None
    lead, sections = validate_synthesis_proposal(
        parsed.proposal,
        pack,
        extraction,
        publication_kind=PublicationKind.ARTICLE,
    )
    assert lead
    assert next(section.heading for section in sections) == "Vue d'ensemble"
    assert len(sections) == 2

    missing_overview = parse_synthesis_proposal_wire(
        _proposal_wire(generic.model_copy(update={"sections": ()}))
    )
    assert missing_overview.proposal is not None
    with pytest.raises(SynthesisProposalControlError) as missing:
        validate_synthesis_proposal(
            missing_overview.proposal,
            pack,
            extraction,
            publication_kind=PublicationKind.ARTICLE,
        )
    assert missing.value.reason == "article_structure:overview_missing"

    invalid_overview_heading = parse_synthesis_proposal_wire(_proposal_wire(generic))
    assert invalid_overview_heading.proposal is not None
    with pytest.raises(SynthesisProposalControlError) as heading:
        validate_synthesis_proposal(
            invalid_overview_heading.proposal,
            pack,
            extraction,
            publication_kind=PublicationKind.ARTICLE,
        )
    assert heading.value.reason == "article_structure:overview_heading_invalid"

    overview_sections = list(article.sections)
    overview_claims = list(overview_sections[0].claims)
    overview_claims[0] = overview_claims[0].model_copy(
        update={"text": "Cibles : Le rapport décrit FooRAT."}
    )
    overview_sections[0] = overview_sections[0].model_copy(
        update={"claims": tuple(overview_claims)}
    )
    missing_label = parse_synthesis_proposal_wire(
        _proposal_wire(article.model_copy(update={"sections": tuple(overview_sections)}))
    )
    assert missing_label.proposal is not None
    with pytest.raises(SynthesisProposalControlError) as label:
        validate_synthesis_proposal(
            missing_label.proposal,
            pack,
            extraction,
            publication_kind=PublicationKind.ARTICLE,
        )
    assert label.value.reason == "article_structure:overview_field_missing:victimologie"

    short_article = article.model_copy(update={"sections": article.sections[:1]})
    short_parsed = parse_synthesis_proposal_wire(_proposal_wire(short_article))
    assert short_parsed.proposal is not None
    short_lead, short_sections = validate_synthesis_proposal(
        short_parsed.proposal,
        pack,
        extraction,
        publication_kind=PublicationKind.ARTICLE,
    )
    assert short_lead
    assert len(short_sections) == 1
    assert short_sections[0].heading == "Vue d'ensemble"

    useful_section = SynthesisSectionProposalV1(
        kind=SynthesisSectionKind.TECHNICAL,
        heading="Détails techniques",
        claims=(
            SynthesisClaimProposalV1(text="Le rapport décrit FooRAT.", evidence_handles=(handle,)),
        ),
    )
    concise_article = article.model_copy(update={"sections": (article.sections[0], useful_section)})
    concise_parsed = parse_synthesis_proposal_wire(_proposal_wire(concise_article))
    assert concise_parsed.proposal is not None
    concise_lead, concise_sections = validate_synthesis_proposal(
        concise_parsed.proposal,
        pack,
        extraction,
        publication_kind=PublicationKind.ARTICLE,
    )
    assert concise_lead
    assert tuple(section.heading for section in concise_sections) == (
        "Vue d'ensemble",
        "Détails techniques",
    )

    empty_follow_on = article.sections[1].model_copy(update={"claims": ()})
    empty_section_article = article.model_copy(
        update={"sections": (article.sections[0], empty_follow_on)}
    )
    with pytest.raises(SynthesisProposalControlError) as empty_section:
        synthesis_module.validate_article_synthesis_structure(empty_section_article)
    assert empty_section.value.reason == "article_structure:empty_section"

    arbitrary_follow_on = SynthesisSectionProposalV1(
        kind=SynthesisSectionKind.TECHNICAL,
        heading="Technical section",
        claims=(article.sections[0].claims[0],),
    )
    arbitrary_heading_article = article.model_copy(
        update={"sections": (article.sections[0], arbitrary_follow_on)}
    )
    synthesis_module.validate_article_synthesis_structure(arbitrary_heading_article)

    overview_labels = ("Victimologie :", "Arsenal :", "Objectif principal :")
    short_proposal_sections = tuple(
        section.model_copy(
            update={
                "claims": tuple(
                    claim.model_copy(
                        update={
                            "text": (
                                f"{overview_labels[index]} FooRAT"
                                if section_index == 0
                                else "FooRAT was identified."
                            )
                        }
                    )
                    for index, claim in enumerate(section.claims)
                )
            }
        )
        for section_index, section in enumerate(article.sections)
    )
    synthesis_module.validate_article_synthesis_structure(
        article.model_copy(update={"sections": short_proposal_sections[:1]})
    )


def test_article_structure_validation_keeps_technical_grounding_controls() -> None:
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = make_extraction(
        subject_id,
        (make_source(source_id, facts=(make_fact(source_id, "FooRAT"),)),),
    )
    pack = build_synthesis_evidence_pack(snapshot, extraction)
    handle = str(pack.narrative_evidence[0]["handle"])
    article = _articleize_test_proposal(
        SynthesisProposalV1.model_validate(make_proposal("FooRAT uses evil-example.com.", handle))
    )

    with pytest.raises(SynthesisProposalControlError) as error:
        validate_synthesis_proposal(
            article,
            pack,
            extraction,
            publication_kind=PublicationKind.ARTICLE,
        )
    assert error.value.code is SynthesisProposalErrorCode.UNKNOWN_TECHNICAL_VALUE


def test_brief_prompt_and_input_hash_are_versioned_independently_from_article(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompt = build_brief_synthesis_prompt(
        subject_title="Fixture article",
        publication_language="fr",
        tlp="clear",
        discovery_summary="Fixture summary.",
        actor_or_campaign="Fixture actor",
        period_start="2026-01-01",
        period_end="2026-02-01",
        evidence_blocks=(("@@EVIDENCE E001@@", "TEXT:", "Observation de test."),),
        reserve_blocks=(),
    )
    assert BRIEF_SYNTHESIS_PROMPT_VERSION == "brief-synthesis-v2-lead-evidence-menu"
    assert hashlib.sha256(prompt.encode()).hexdigest() == (
        "809ce91cc6d34071e03e65b3f365868a2dfd83b3f68f84abffd0fb8184561d68"
    )
    assert ARTICLE_SYNTHESIS_PROPOSAL_CONTRACT_VERSION == (
        "synthesis-article-structured-v2-overview-evidence"
    )

    ids = iter(UUID(int=value) for value in range(100, 1_000))
    monkeypatch.setattr(sys.modules[__name__], "uuid4", lambda: next(ids))
    subject_id, source_id = UUID(int=1), UUID(int=2)
    snapshot = make_snapshot(subject_id)
    extraction = make_extraction(
        subject_id,
        (make_source(source_id, facts=(make_fact(source_id, "FixtureActor"),)),),
    )
    pack = build_synthesis_evidence_pack(snapshot, extraction)
    routing_identity = {
        "routing_decision_hash": "c" * 64,
        "publication_routing_policy_version": "publication-routing-test-v1",
    }
    brief_hash = synthesis_input_hash(
        snapshot,
        extraction,
        pack,
        "a" * 64,
        publication_kind=PublicationKind.BRIEF,
        **routing_identity,
    )
    article_hash = synthesis_input_hash(
        snapshot,
        extraction,
        pack,
        "a" * 64,
        publication_kind=PublicationKind.ARTICLE,
        **routing_identity,
    )
    article_v14_hash = synthesis_input_hash(
        snapshot,
        extraction,
        pack,
        "a" * 64,
        prompt_version="synthesis-draft-v14-article-structured",
        publication_kind=PublicationKind.ARTICLE,
        **routing_identity,
    )
    assert brief_hash == "ea91513052b5e8bc1e855d6669f93c97a04156be30b9604c9b344d88e4f264ac"
    assert article_hash != article_v14_hash
    assert article_hash != "d5639be5170bdbeaa54d1da8c52e92e108adba015a834887bdd1509d6597878c"


@pytest.mark.parametrize(
    "text",
    (
        "# Campaign overview",
        "| Source | Value |\n| --- | --- |",
        "A claim [S1] was reported.",
        "<p>A claim was reported.</p>",
        "---\ntitle: Campaign\n---",
        "FooRAT was identified.\n@@END LEAD@@",
    ),
)
def test_proposal_rejects_markdown_html_and_source_markers(text: str):
    subject_id, source_id = uuid4(), uuid4()
    extraction = make_extraction(
        subject_id,
        (make_source(source_id, facts=(make_fact(source_id, "FooRAT"),)),),
    )
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    handle = str(pack.narrative_evidence[0]["handle"])

    assert_proposal_error(
        lambda: validate_synthesis_proposal(make_proposal(text, handle), pack, extraction),
        "synthesis_output_invalid",
    )


@pytest.mark.parametrize(
    "text",
    (
        "Une tâche NetSync_<username> à 09AM sous Windows.",
        "Le paramètre <username> reste à renseigner.",
        "Une commande utilise <deno_path> avec <workdir>.",
        "conhost.exe --headless <deno_path> --allow-run <workdir> app.js",
        (
            r"La persistance est établie via helper.js dans "
            r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run, avec la valeur "
            r"Deno_AutoRun et une commande de la forme conhost.exe --headless "
            r"<deno_path> --allow-run <workdir> app.js ; le même mécanisme est "
            "réutilisé après redémarrage."
        ),
        r"C:\Users\<user>\AppData",
        r"/home/<user>/.config",
        r"%USERPROFILE%\<name>.dll",
        r"_<user>",
        r"<user>_",
        "prefix<id>suffix",
        (
            r"Une tâche NetSync_<username> utilise %APPDATA%\Microsoft\Network, "
            "# shepherd-persist; et ~/.node_packages."
        ),
        "Des WebSocket sortants visent *.cloudfront.net, *.exe ou *.example.co.uk.",
        (
            "Côté réseau, une visibilité associant les connexions au processus émetteur "
            "permet de rechercher des WebSocket sortants sur le port 443 vers "
            "*.cloudfront.net depuis des processus non navigateurs ; le caractère "
            "pertinent vient ici de la combinaison entre WebSocket, processus et "
            "comportement de l\u2019implant, non de CloudFront pris isolément. Dans Teams, "
            "les journaux de messagerie et d\u2019identité externe peuvent révéler des comptes "
            "*.onmicrosoft.com se faisant passer pour le support interne ou l\u2019envoi de "
            "messages quasi identiques à plusieurs employés depuis un même tenant "
            "externe. Ces signaux documentent le mode d\u2019approche observé, sans constituer "
            "à eux seuls une attribution à MuddyWater."
        ),
    ),
)
def test_plain_text_validator_accepts_technical_placeholders_and_wildcard_globs(
    text: str,
) -> None:
    synthesis_module._validate_plain_text(text)


@pytest.mark.parametrize(
    "text",
    (
        "<script>alert(1)</script>",
        "prefix<script>content</script>suffix",
        "A <b>bold</b> phrase.",
        "A closing tag </div>.",
        "A line break <br/>.",
        "A custom element <widget data-mode=compact>.",
        "A self-closing element <widget/>.",
        '<a href="https://example.com">link</a>',
        "A [link](https://example.com) is present.",
        '<img src="x.png" alt="image">',
        "<!-- comment -->",
        "# Markdown heading",
        "* item in a Markdown list",
        "*Markdown emphasis*",
        "**Markdown emphasis**",
        "The literal `RuntimeBroker.exe` remains plain source text.",
    ),
)
def test_plain_text_validator_still_rejects_markup_and_markdown(text: str) -> None:
    with pytest.raises(SynthesisProposalControlError) as invalid:
        synthesis_module._validate_plain_text(text)
    assert invalid.value.reason == "plain_text_violation"


@pytest.mark.parametrize(
    ("text", "expected"),
    (
        (
            "Le fichier `updatelist.txt` est utilisé dans la chaîne observée.",
            "Le fichier updatelist.txt est utilisé dans la chaîne observée.",
        ),
        (
            "L'adresse `185.244.129.70`, associée à l'AS204641, est documentée.",
            "L'adresse 185.244.129.70, associée à l'AS204641, est documentée.",
        ),
        (
            "La réponse HTTP associée à `fdir.php` est décrite.",
            "La réponse HTTP associée à fdir.php est décrite.",
        ),
        (
            "Le lanceur `cmd.exe /c whoami.exe` est mentionné.",
            "Le lanceur cmd.exe /c whoami.exe est mentionné.",
        ),
        (
            "La description `Microsoft® Windows® Operating System.` est trompeuse.",
            "La description Microsoft® Windows® Operating System. est trompeuse.",
        ),
    ),
)
def test_wire_parser_unwraps_technical_inline_code_spans(text: str, expected: str) -> None:
    parsed = parse_synthesis_proposal_wire(
        "@@LEAD@@\n@@CLAIM L001@@\nEVIDENCE: E001\nTEXT: " + text
    )

    assert parsed.proposal is not None
    assert parsed.proposal.lead[0].text == expected
    assert "synthesis_inline_code_spans_unwrapped:1" in parsed.transformations
    synthesis_module._validate_plain_text(parsed.proposal.lead[0].text)
    assert synthesis_module._technical_literals("{YY}{M}{WEEK NUMBER}{G}{3}") == set()


@pytest.mark.parametrize(
    ("text", "expected"),
    (
        (
            "Le préfixe 26623G3 (`<YY><M><WEEK NUMBER><G><3>`) est observé.",
            "Le préfixe 26623G3 ({YY}{M}{WEEK NUMBER}{G}{3}) est observé.",
        ),
        (
            (
                "Le format exfiltré est `L<YY><MM><DD><HH><MM><SS>"
                "<VICTIM IP overwritten with zeroes>`. "
            ),
            "Le format exfiltré est L{YY}{MM}{DD}{HH}{MM}{SS}{VICTIM IP overwritten with zeroes}.",
        ),
    ),
)
def test_wire_parser_rewrites_placeholder_tokens_and_validates_plain_text(
    text: str, expected: str
) -> None:
    parsed = parse_synthesis_proposal_wire(
        "@@LEAD@@\n@@CLAIM L001@@\nEVIDENCE: E001\nTEXT: " + text
    )

    assert parsed.proposal is not None
    assert parsed.rejections == ()
    assert parsed.proposal.lead[0].text == expected
    assert "synthesis_inline_code_spans_unwrapped:1" in parsed.transformations
    synthesis_module._validate_plain_text(parsed.proposal.lead[0].text)


@pytest.mark.parametrize(
    "span",
    (
        "<script>",
        "<table>",
        '<img src="x">',
        "</x>",
        "<YY>>",
        "<unclosed",
        "<bad/name>",
        "<bad=name>",
        "<bad\nname>",
        "<" + "x" * 300 + ">",
        "<img>",
    ),
)
def test_wire_parser_does_not_unwrap_real_tags_or_unsafe_placeholder_spans(span: str) -> None:
    parsed = parse_synthesis_proposal_wire(
        "@@LEAD@@\n@@CLAIM L001@@\nEVIDENCE: E001\nTEXT: Value `" + span + "` remains."
    )

    assert parsed.proposal is not None
    assert not any(
        item.startswith("synthesis_inline_code_spans_unwrapped:") for item in parsed.transformations
    )
    with pytest.raises(SynthesisProposalControlError) as invalid:
        synthesis_module._validate_plain_text(parsed.proposal.lead[0].text)
    assert invalid.value.reason == "plain_text_violation"


@pytest.mark.parametrize(
    "text",
    (
        "La commande ```powershell\nwhoami\n``` est citée.",
        "La valeur `<script>` est citée.",
        "La clé `ligne un\nligne deux` est citée.",
        "La référence `updatelist.txt reste ouverte.",
    ),
)
def test_wire_parser_leaves_unsafe_or_unbalanced_backticks_for_rejection(text: str) -> None:
    parsed = parse_synthesis_proposal_wire(
        "@@LEAD@@\n@@CLAIM L001@@\nEVIDENCE: E001\nTEXT: " + text
    )

    assert parsed.proposal is not None
    assert not any(
        item.startswith("synthesis_inline_code_spans_unwrapped:") for item in parsed.transformations
    )
    with pytest.raises(SynthesisProposalControlError) as invalid:
        synthesis_module._validate_plain_text(parsed.proposal.lead[0].text)
    assert invalid.value.reason == "plain_text_violation"


def test_unwrapped_wire_technical_literal_still_runs_grounding() -> None:
    subject_id, source_id = uuid4(), uuid4()
    extraction = make_extraction(
        subject_id,
        (make_source(source_id, facts=(make_fact(source_id, "FooRAT was identified."),)),),
    )
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    handle = str(pack.narrative_evidence[0]["handle"])
    parsed = parse_synthesis_proposal_wire(
        "@@LEAD@@\n"
        "@@CLAIM L001@@\n"
        f"EVIDENCE: {handle}\n"
        "TEXT: FooRAT contacted `185.244.129.70`, according to the report."
    )

    assert parsed.proposal is not None
    assert parsed.proposal.lead[0].text == (
        "FooRAT contacted 185.244.129.70, according to the report."
    )
    with pytest.raises(SynthesisProposalControlError) as invalid:
        validate_synthesis_proposal(parsed.proposal, pack, extraction)
    assert invalid.value.code is SynthesisProposalErrorCode.UNKNOWN_TECHNICAL_VALUE


@pytest.mark.asyncio
async def test_inline_code_unwrap_count_is_persisted_with_wire_diagnostics() -> None:
    world = _fresh_setup()
    raw = (
        "@@LEAD@@\n@@CLAIM L001@@\n"
        f"EVIDENCE: {world.handle}\n"
        "TEXT: `FooRAT` was identified in the report.\n@@END LEAD@@\n"
        + _article_sections_wire(world.handle, "FooRAT was identified in the report.")
    )
    world.gateway._responder = lambda request: _succeeded(request, None, text=raw)

    result = await world.service.execute(world.run, world.snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.SUCCEEDED
    assert world.writer.calls[0]["synthesis"].lead[0].text == (
        "FooRAT was identified in the report."
    )
    assert (
        "synthesis_inline_code_spans_unwrapped:1" in world.gateway.diagnostics[0]["transformations"]
    )
    assert result.model_run_id is not None
    stored_run = world.gateway.runs[result.model_run_id]
    assert stored_run.raw_output_sha256 == hashlib.sha256(raw.encode("utf-8")).hexdigest()


@pytest.mark.parametrize("section_kind", ("infection_chain", "campaign", "other", "overview"))
def test_indicator_and_rule_handles_are_allowed_in_every_section_kind(section_kind: str) -> None:
    subject_id, source_id = uuid4(), uuid4()
    rule_body = 'rule DinDoor { strings: $domain = "c2.example.com" condition: $domain }'
    rule = ExtractionRuleV1(
        rule_type=DetectionRuleType.YARA,
        name="DinDoor domain rule",
        body=rule_body,
        sha256=hashlib.sha256(rule_body.encode()).hexdigest(),
        context="Detects the published command domain.",
        evidence_quote=f"The report publishes this rule: {rule_body}",
        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
        source_document_ids=(source_id,),
    )
    extraction = make_extraction(
        subject_id,
        (
            make_source(
                source_id,
                facts=(make_fact(source_id, "FooRAT"),),
                indicators=(make_indicator(source_id, "c2.example.com"),),
                rules=(rule,),
            ),
        ),
    )
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    fact_handle = next(
        str(record["handle"])
        for record in pack.narrative_evidence
        if record["kind"] == EvidenceKind.FACT.value
    )
    indicator_handle = next(
        str(record["handle"])
        for record in pack.technical_evidence
        if record["kind"] == EvidenceKind.INDICATOR.value
    )
    rule_handle = next(
        str(record["handle"])
        for record in pack.technical_evidence
        if record["kind"] == EvidenceKind.RULE.value
    )
    parsed = parse_synthesis_proposal_wire(
        "@@LEAD@@\n"
        "@@CLAIM L001@@\n"
        f"EVIDENCE: {fact_handle}\n"
        "TEXT: FooRAT est décrit dans le rapport.\n"
        f"@@SECTION {section_kind} S001@@\n"
        "@@CLAIM C009@@\n"
        f"EVIDENCE: {indicator_handle}, {rule_handle}\n"
        "TEXT: Le domaine c2.example.com figure dans une règle YARA de détection.\n"
        "@@END SECTION@@"
    )

    assert parsed.proposal is not None
    assert parsed.rejections == ()
    lead, sections = validate_synthesis_proposal(parsed.proposal, pack, extraction)

    assert lead[0].evidence_refs == (pack.resolve_handle(fact_handle),)
    assert sections[0].kind is SynthesisSectionKind(section_kind)
    assert sections[0].paragraphs[0].evidence_refs == (
        pack.resolve_handle(indicator_handle),
        pack.resolve_handle(rule_handle),
    )


def test_technical_evidence_handles_remain_disallowed_in_the_lead() -> None:
    subject_id, source_id = uuid4(), uuid4()
    rule_body = 'rule DinDoor { strings: $domain = "c2.example.com" condition: $domain }'
    rule = ExtractionRuleV1(
        rule_type=DetectionRuleType.YARA,
        name="DinDoor domain rule",
        body=rule_body,
        sha256=hashlib.sha256(rule_body.encode()).hexdigest(),
        context="Detects the published command domain.",
        evidence_quote=f"The report publishes this rule: {rule_body}",
        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
        source_document_ids=(source_id,),
    )
    extraction = make_extraction(
        subject_id,
        (
            make_source(
                source_id,
                indicators=(make_indicator(source_id, "c2.example.com"),),
                rules=(rule,),
            ),
        ),
    )
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    indicator_handle = next(
        str(record["handle"])
        for record in pack.technical_evidence
        if record["kind"] == EvidenceKind.INDICATOR.value
    )
    rule_handle = next(
        str(record["handle"])
        for record in pack.technical_evidence
        if record["kind"] == EvidenceKind.RULE.value
    )
    parsed = parse_synthesis_proposal_wire(
        "@@LEAD@@\n"
        "@@CLAIM L001@@\n"
        f"EVIDENCE: {indicator_handle}, {rule_handle}\n"
        "TEXT: Le domaine c2.example.com figure dans une règle YARA de détection."
    )

    assert parsed.proposal is not None
    with pytest.raises(SynthesisProposalControlError) as invalid:
        validate_synthesis_proposal(parsed.proposal, pack, extraction)

    assert invalid.value.reason is not None
    assert invalid.value.reason.startswith("evidence_kind_not_allowed_in_section:section=lead:")
    assert f"{indicator_handle}(kind=indicator)" in invalid.value.reason
    assert f"{rule_handle}(kind=rule)" in invalid.value.reason


def test_counter_indication_reserve_handle_is_allowed_in_other_section() -> None:
    subject_id = uuid4()
    source_id = uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = _matched_extraction(
        snapshot,
        make_source(
            source_id,
            facts=(make_fact(source_id, "FooRAT"),),
            indicators=(make_indicator(source_id, "c2.example.com"),),
        ),
    )
    indicator_ref = next(
        ref
        for ref, _payload in extraction_evidence_elements(extraction)
        if ref.kind is EvidenceKind.INDICATOR
    )
    projection = build_relevance_projection(snapshot, extraction)
    projection = replace(
        projection,
        classifications=tuple(
            replace(item, classification=RelevanceClassification.COUNTER_INDICATION)
            if item.evidence_ref == indicator_ref
            else item
            for item in projection.classifications
        ),
    )
    pack = build_synthesis_evidence_pack(snapshot, extraction, projection)
    fact_handle = next(
        str(record["handle"])
        for record in pack.narrative_evidence
        if record["kind"] == EvidenceKind.FACT.value
    )
    reserve = next(record for record in pack.reserve_evidence if record["kind"] == "indicator")
    reserve_handle = str(reserve["handle"])
    parsed = parse_synthesis_proposal_wire(
        "@@LEAD@@\n"
        "@@CLAIM L001@@\n"
        f"EVIDENCE: {fact_handle}\n"
        "TEXT: FooRAT est décrit dans le rapport.\n"
        "@@SECTION other S001@@\n"
        "@@CLAIM C009@@\n"
        f"EVIDENCE: {fact_handle}, {reserve_handle}\n"
        "TEXT: FooRAT reste associé à une hypothèse analytique selon la réserve.\n"
        "@@END SECTION@@"
    )

    assert parsed.proposal is not None
    _lead, sections = validate_synthesis_proposal(parsed.proposal, pack, extraction)

    assert sections[0].paragraphs[0].evidence_refs == (
        pack.resolve_handle(fact_handle),
        pack.resolve_handle(reserve_handle),
    )


def test_synthesis_proposal_preserves_an_attached_placeholder_in_claim_text() -> None:
    subject_id, source_id = uuid4(), uuid4()
    extraction = make_extraction(
        subject_id,
        (make_source(source_id, facts=(make_fact(source_id, "FooRAT"),)),),
    )
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    handle = str(pack.narrative_evidence[0]["handle"])
    claim_text = "FooRAT used NetSync_<username>."

    lead, _ = validate_synthesis_proposal(make_proposal(claim_text, handle), pack, extraction)

    assert lead[0].text == claim_text


def test_proposal_preserves_cleaned_model_section_heading():
    subject_id, source_id = uuid4(), uuid4()
    extraction = make_extraction(
        subject_id,
        (make_source(source_id, facts=(make_fact(source_id, "FooRAT"),)),),
    )
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    handle = str(pack.narrative_evidence[0]["handle"])

    _, sections = validate_synthesis_proposal(
        make_proposal("FooRAT was identified.", handle, heading="# Overview"),
        pack,
        extraction,
    )
    assert sections[0].heading == "Overview"


def test_proposal_rejects_technical_literals_missing_from_extraction():
    subject_id, source_id = uuid4(), uuid4()
    extraction = make_extraction(
        subject_id,
        (make_source(source_id, facts=(make_fact(source_id, "FooRAT"),)),),
    )
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    handle = str(pack.narrative_evidence[0]["handle"])

    assert_proposal_error(
        lambda: validate_synthesis_proposal(
            make_proposal("FooRAT exploits CVE-2026-9999.", handle), pack, extraction
        ),
        "synthesis_unknown_technical_value",
    )


def test_technical_literal_scanner_accepts_extracted_value_classes():
    subject_id, source_id = uuid4(), uuid4()
    extracted_values = (
        "CVE-2026-1234",
        "192.0.2.7",
        "2001:db8::1",
        "evil.example",
        "https://evil.example/path",
        "a" * 64,
        "analyst@evil.example",
        "T1059.001",
    )
    text = "The report lists " + ", ".join(extracted_values) + "."
    extraction = make_extraction(
        subject_id,
        (make_source(source_id, facts=(make_fact(source_id, " ".join(extracted_values)),)),),
    )
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    handle = str(pack.narrative_evidence[0]["handle"])

    lead, _ = validate_synthesis_proposal(make_proposal(text, handle), pack, extraction)

    assert lead[0].text == text


def test_proposal_requires_technical_literal_to_be_covered_by_claim_refs():
    subject_id, source_id = uuid4(), uuid4()
    source = make_source(
        source_id,
        facts=(make_fact(source_id, "FooRAT"),),
        indicators=(make_indicator(source_id, "evil.example"),),
    )
    extraction = make_extraction(subject_id, (source,))
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    fact_handle = next(
        str(record["handle"])
        for record in pack.narrative_evidence
        if record["kind"] == EvidenceKind.FACT.value
    )
    proposal = make_wire_proposal_with_section_claim(
        "The domain evil.example supports the operation.", fact_handle
    )

    with pytest.raises(SynthesisProposalControlError) as unsupported:
        validate_synthesis_proposal(proposal, pack, extraction)
    assert unsupported.value.reason == (
        "synthesis_unknown_technical_value:claim=C009:literal_kind=domain:"
        "literal_value=evil.example:reason=not_supported_by_cited_handles"
    )


@pytest.mark.parametrize(
    ("artifact_type", "artifact_value", "claim_value"),
    (
        (ArtifactType.FILENAME, "RuntimeBroker.exe", "RuntimeBroker.exe"),
        (ArtifactType.FILENAME, "RuntimeBroker.exe.config", "RuntimeBroker.exe.config"),
        (ArtifactType.FILEPATH, r"C:\Windows\System32\RuntimeBroker.exe", "RuntimeBroker.exe"),
        (ArtifactType.FILENAME, "FlightManager.csproj", "FlightManager.csproj"),
        (ArtifactType.FILENAME, "payload.dll", "payload.dll"),
    ),
)
def test_extracted_file_artifacts_are_not_validated_as_domains(
    artifact_type: ArtifactType, artifact_value: str, claim_value: str
) -> None:
    subject_id, source_id = uuid4(), uuid4()
    source = make_source(
        source_id,
        facts=(make_fact(source_id, "FooRAT"),),
        indicators=(
            replace(make_indicator(source_id, artifact_value), artifact_type=artifact_type),
        ),
    )
    extraction = make_extraction(subject_id, (source,))
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    fact_handle = next(
        str(record["handle"])
        for record in pack.narrative_evidence
        if record["kind"] == EvidenceKind.FACT.value
    )
    claim_text = f"FooRAT a été lancé sous le nom {claim_value}."

    lead, sections = validate_synthesis_proposal(
        make_proposal(claim_text, fact_handle), pack, extraction
    )

    assert lead[0].text == claim_text
    assert sections[0].paragraphs[0].evidence_refs == (pack.resolve_handle(fact_handle),)


def test_unextracted_zip_tld_is_still_validated_as_a_domain() -> None:
    subject_id, source_id = uuid4(), uuid4()
    extraction = make_extraction(
        subject_id,
        (make_source(source_id, facts=(make_fact(source_id, "FooRAT"),)),),
    )
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    fact_handle = str(pack.narrative_evidence[0]["handle"])

    with pytest.raises(SynthesisProposalControlError) as unknown:
        validate_synthesis_proposal(
            make_wire_proposal_with_section_claim(
                "Le domaine foo.zip héberge FooRAT.", fact_handle
            ),
            pack,
            extraction,
        )

    assert unknown.value.reason == (
        "synthesis_unknown_technical_value:claim=C009:literal_kind=domain:"
        "literal_value=foo.zip:reason=not_in_extraction"
    )


def test_free_text_domain_does_not_cancel_filename_disambiguation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    subject_id, source_id = uuid4(), uuid4()
    file_fact = make_fact(
        source_id,
        "RuntimeBroker.exe and RuntimeBroker.exe.config launch AppDomainManager hijacking",
    )
    cited_fact = make_fact(source_id, "FooRAT was observed in the report")
    source = make_source(
        source_id,
        facts=(file_fact, cited_fact),
        indicators=(
            replace(
                make_indicator(source_id, "RuntimeBroker.exe"), artifact_type=ArtifactType.FILENAME
            ),
            replace(
                make_indicator(source_id, "RuntimeBroker.exe.config"),
                artifact_type=ArtifactType.FILENAME,
            ),
        ),
    )
    extraction = make_extraction(subject_id, (source,))
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    cited_handle = next(
        str(record["handle"])
        for record in pack.narrative_evidence
        if record["kind"] == EvidenceKind.FACT.value and record["value"] == cited_fact.value
    )
    free_text_ref = next(
        ref
        for ref, payload in extraction_evidence_elements(extraction)
        if ref.kind is EvidenceKind.FACT and payload["value"] == file_fact.value
    )
    original_validate_grounded_text = synthesis_module._validate_grounded_text
    literal = ("domain", "runtimebroker.exe")
    observed_file_artifact_domains: set[str] = set()

    def inspect_grounding_inputs(
        text: str,
        claim_id: str | None,
        refs: tuple[ExtractionEvidenceRefV1, ...],
        entries: Mapping[ExtractionEvidenceRefV1, Mapping[str, Any]],
        known_technical: set[tuple[str, str]],
        technical_support: Mapping[tuple[str, str], set[ExtractionEvidenceRefV1]],
        file_artifact_domains: set[str],
    ) -> None:
        assert literal in known_technical
        assert free_text_ref in technical_support[literal]
        observed_file_artifact_domains.update(file_artifact_domains)
        original_validate_grounded_text(
            text,
            claim_id,
            refs,
            entries,
            known_technical,
            technical_support,
            file_artifact_domains,
        )

    monkeypatch.setattr(synthesis_module, "_validate_grounded_text", inspect_grounding_inputs)
    claim_text = "FooRAT a été lancée sous le nom RuntimeBroker.exe."

    lead, sections = validate_synthesis_proposal(
        make_proposal(claim_text, cited_handle), pack, extraction
    )

    assert lead[0].text == claim_text
    assert sections[0].paragraphs[0].text == claim_text
    assert literal[1] in observed_file_artifact_domains


def test_extracted_configuration_xml_literal_is_allowed_in_synthesis_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    subject_id, source_id = uuid4(), uuid4()
    configuration_fact = make_fact(
        source_id,
        'RuntimeBroker.exe and RuntimeBroker.exe.config contain <etwEnable enabled="false"/>.',
    )
    cited_fact = make_fact(source_id, "FooRAT was observed in the report")
    source = make_source(
        source_id,
        facts=(configuration_fact, cited_fact),
        indicators=(
            replace(
                make_indicator(source_id, "RuntimeBroker.exe"),
                artifact_type=ArtifactType.FILENAME,
            ),
        ),
    )
    extraction = make_extraction(subject_id, (source,))
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    cited_handle = next(
        str(record["handle"])
        for record in pack.narrative_evidence
        if record["kind"] == EvidenceKind.FACT.value and record["value"] == cited_fact.value
    )
    free_text_ref = next(
        ref
        for ref, payload in extraction_evidence_elements(extraction)
        if ref.kind is EvidenceKind.FACT and payload["value"] == configuration_fact.value
    )
    claim_text = (
        "FooRAT a été lancée sous le nom RuntimeBroker.exe avec le paramètre "
        '<etwEnable enabled="false"/>.'
    )
    original_validate_grounded_text = synthesis_module._validate_grounded_text
    literal = ("domain", "runtimebroker.exe")
    observed_file_artifact_domains: set[str] = set()

    def inspect_grounding_inputs(
        text: str,
        claim_id: str | None,
        refs: tuple[ExtractionEvidenceRefV1, ...],
        entries: Mapping[ExtractionEvidenceRefV1, Mapping[str, Any]],
        known_technical: set[tuple[str, str]],
        technical_support: Mapping[tuple[str, str], set[ExtractionEvidenceRefV1]],
        file_artifact_domains: set[str],
    ) -> None:
        assert literal in known_technical
        assert free_text_ref in technical_support[literal]
        observed_file_artifact_domains.update(file_artifact_domains)
        original_validate_grounded_text(
            text,
            claim_id,
            refs,
            entries,
            known_technical,
            technical_support,
            file_artifact_domains,
        )

    monkeypatch.setattr(synthesis_module, "_validate_grounded_text", inspect_grounding_inputs)

    lead, sections = validate_synthesis_proposal(
        make_proposal(claim_text, cited_handle), pack, extraction
    )

    assert lead[0].text == claim_text
    assert sections[0].paragraphs[0].text == claim_text
    assert literal[1] in observed_file_artifact_domains

    case_variant_text = claim_text.replace("<etwEnable", "<ETWEnable")
    with pytest.raises(SynthesisProposalControlError) as case_variant:
        validate_synthesis_proposal(
            make_proposal(case_variant_text, cited_handle), pack, extraction
        )
    assert case_variant.value.reason.startswith("plain_text_violation:claim=unknown:trigger=")

    backticked_text = claim_text.replace(
        '<etwEnable enabled="false"/>', '`<etwEnable enabled="false"/>`'
    )
    with pytest.raises(SynthesisProposalControlError) as backticked:
        validate_synthesis_proposal(make_proposal(backticked_text, cited_handle), pack, extraction)
    assert backticked.value.reason.startswith("plain_text_violation:claim=unknown:trigger=")


def test_other_extracted_configuration_xml_literal_is_allowed_in_synthesis_text() -> None:
    subject_id, source_id = uuid4(), uuid4()
    configuration_fact = make_fact(
        source_id,
        'The configuration contains <add key="debug" value="false"/>.',
    )
    cited_fact = make_fact(source_id, "FooRAT was observed in the report")
    source = make_source(source_id, facts=(configuration_fact, cited_fact))
    extraction = make_extraction(subject_id, (source,))
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    cited_handle = next(
        str(record["handle"])
        for record in pack.narrative_evidence
        if record["kind"] == EvidenceKind.FACT.value and record["value"] == cited_fact.value
    )
    claim_text = 'FooRAT used <add key="debug" value="false"/>.'

    lead, sections = validate_synthesis_proposal(
        make_proposal(claim_text, cited_handle), pack, extraction
    )

    assert lead[0].text == claim_text
    assert sections[0].paragraphs[0].text == claim_text


@pytest.mark.parametrize(
    "fragment",
    (
        pytest.param("<script>alert(1)</script>", id="script"),
        pytest.param("<img src=x onerror=1>", id="image-event-handler"),
        pytest.param("<b>x</b>", id="bold-formatting"),
        pytest.param('<a href="x">', id="link"),
        pytest.param("<!-- x -->", id="comment"),
        pytest.param("<![CDATA[x]]>", id="cdata"),
        pytest.param('<?xml version="1.0"?>', id="processing-instruction"),
        pytest.param("<!DOCTYPE html>", id="doctype"),
        pytest.param('<runtime onclick="x"/>', id="event-attribute"),
        pytest.param('<runtime style="color:red"/>', id="style-attribute"),
        pytest.param('<runtime src="x"/>', id="src-attribute"),
        pytest.param('<runtime href="x"/>', id="href-attribute"),
        pytest.param('<runtime srcdoc="x"/>', id="srcdoc-attribute"),
        pytest.param('<runtime value="javascript:alert(1)"/>', id="javascript-value"),
        pytest.param('<runtime value="data:text/html,x"/>', id="data-value"),
        pytest.param("<runtime" + ("x" * 200) + "/> ", id="oversized-token"),
        pytest.param("<runtime\n/>", id="newline-in-token"),
    ),
)
def test_extracted_active_or_formatting_markup_is_still_rejected(fragment: str) -> None:
    subject_id, source_id = uuid4(), uuid4()
    extracted_fact = make_fact(source_id, f"The source contains {fragment}.")
    cited_fact = make_fact(source_id, "FooRAT was observed in the report")
    source = make_source(source_id, facts=(extracted_fact, cited_fact))
    extraction = make_extraction(subject_id, (source,))
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    cited_handle = next(
        str(record["handle"])
        for record in pack.narrative_evidence
        if record["kind"] == EvidenceKind.FACT.value and record["value"] == cited_fact.value
    )

    with pytest.raises(SynthesisProposalControlError) as invalid:
        validate_synthesis_proposal(
            make_proposal(f"FooRAT was observed with {fragment}.", cited_handle),
            pack,
            extraction,
        )

    assert invalid.value.reason.startswith("plain_text_violation:claim=unknown:trigger="), fragment


def test_unextracted_other_configuration_xml_literal_is_rejected() -> None:
    subject_id, source_id = uuid4(), uuid4()
    source = make_source(
        source_id,
        facts=(make_fact(source_id, "FooRAT was observed in the report"),),
    )
    extraction = make_extraction(subject_id, (source,))
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    cited_handle = str(pack.narrative_evidence[0]["handle"])

    with pytest.raises(SynthesisProposalControlError) as invalid:
        validate_synthesis_proposal(
            make_proposal('FooRAT used <add key="debug" value="false"/>.', cited_handle),
            pack,
            extraction,
        )

    assert invalid.value.reason.startswith("plain_text_violation:claim=unknown:trigger=")


def test_unextracted_configuration_xml_literal_is_still_rejected() -> None:
    subject_id, source_id = uuid4(), uuid4()
    source = make_source(
        source_id,
        facts=(make_fact(source_id, "FooRAT was observed in the report"),),
        indicators=(
            replace(
                make_indicator(source_id, "RuntimeBroker.exe"),
                artifact_type=ArtifactType.FILENAME,
            ),
        ),
    )
    extraction = make_extraction(subject_id, (source,))
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    cited_handle = str(pack.narrative_evidence[0]["handle"])

    with pytest.raises(SynthesisProposalControlError) as invalid:
        validate_synthesis_proposal(
            make_proposal(
                "FooRAT a été lancée sous le nom RuntimeBroker.exe avec le paramètre "
                '<etwEnable enabled="false"/>.',
                cited_handle,
            ),
            pack,
            extraction,
        )

    assert invalid.value.reason.startswith("plain_text_violation:claim=unknown:trigger=")


def test_domain_indicator_keeps_handle_requirement_when_name_is_also_a_file() -> None:
    subject_id, source_id = uuid4(), uuid4()
    source = make_source(
        source_id,
        facts=(make_fact(source_id, "FooRAT"),),
        indicators=(
            replace(make_indicator(source_id, "foo.zip"), artifact_type=ArtifactType.FILENAME),
            make_indicator(source_id, "foo.zip"),
        ),
    )
    extraction = make_extraction(subject_id, (source,))
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    fact_handle = next(
        str(record["handle"])
        for record in pack.narrative_evidence
        if record["kind"] == EvidenceKind.FACT.value
    )

    with pytest.raises(SynthesisProposalControlError) as unsupported:
        validate_synthesis_proposal(
            make_wire_proposal_with_section_claim(
                "Le domaine foo.zip héberge FooRAT.", fact_handle
            ),
            pack,
            extraction,
        )

    assert unsupported.value.reason == (
        "synthesis_unknown_technical_value:claim=C009:literal_kind=domain:"
        "literal_value=foo.zip:reason=not_supported_by_cited_handles"
    )


def test_source_canonical_url_host_alias_validates_without_a_source_handle():
    subject_id, source_id = uuid4(), uuid4()
    extraction = make_extraction(
        subject_id,
        (
            make_source(
                source_id,
                facts=(make_fact(source_id, "FooRAT"),),
                canonical_url="https://www.malwarebytes.com/blog/example",
            ),
        ),
    )
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    fact_handle = next(
        str(record["handle"])
        for record in pack.narrative_evidence
        if record["kind"] == EvidenceKind.FACT.value
    )
    proposal = make_wire_proposal_with_section_claim(
        "Malwarebytes, via malwarebytes.com, décrit FooRAT.", fact_handle
    )

    lead, sections = validate_synthesis_proposal(proposal, pack, extraction)

    assert lead[0].text == "FooRAT est décrit dans le rapport."
    assert sections[0].paragraphs[0].text == "Malwarebytes, via malwarebytes.com, décrit FooRAT."


def test_extraction_url_domain_alias_keeps_its_cited_handle_requirement():
    subject_id, source_id = uuid4(), uuid4()
    extraction = make_extraction(
        subject_id,
        (
            make_source(
                source_id,
                facts=(
                    make_fact(source_id, "Payload callback: https://www.evil-example.com/path"),
                ),
            ),
        ),
    )
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    fact_handle = str(pack.narrative_evidence[0]["handle"])
    proposal = make_wire_proposal_with_section_claim(
        "Le rappel contacte evil-example.com.", fact_handle
    )

    _lead, sections = validate_synthesis_proposal(proposal, pack, extraction)

    assert sections[0].paragraphs[0].text == "Le rappel contacte evil-example.com."


def test_unextracted_domain_fails_with_bounded_grounding_reason():
    subject_id, source_id = uuid4(), uuid4()
    extraction = make_extraction(
        subject_id,
        (make_source(source_id, facts=(make_fact(source_id, "FooRAT"),)),),
    )
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    fact_handle = str(pack.narrative_evidence[0]["handle"])
    proposal = make_wire_proposal_with_section_claim(
        "Le domaine evil-example.com héberge FooRAT.", fact_handle
    )

    with pytest.raises(SynthesisProposalControlError) as unknown:
        validate_synthesis_proposal(proposal, pack, extraction)

    assert unknown.value.code == "synthesis_unknown_technical_value"
    assert unknown.value.reason == (
        "synthesis_unknown_technical_value:claim=C009:literal_kind=domain:"
        "literal_value=evil-example.com:reason=not_in_extraction"
    )


def test_proposal_rejects_technical_only_evidence_handles_in_the_lead():
    subject_id, source_id = uuid4(), uuid4()
    source = make_source(
        source_id,
        tier=ProductionReferenceTier.TECHNICAL,
        indicators=(make_indicator(source_id, "evil.example"),),
    )
    extraction = make_extraction(subject_id, (source,))
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    handle = str(pack.technical_evidence[0]["handle"])

    assert_proposal_error(
        lambda: validate_synthesis_proposal(
            make_proposal("The campaign used evil.example.", handle, section_kind="campaign"),
            pack,
            extraction,
        ),
        "synthesis_output_invalid",
    )


def test_proposal_accepts_event_and_fact_supported_dates_and_rejects_unsupported_dates():
    subject_id, source_id = uuid4(), uuid4()
    event = make_event(source_id, "The campaign began.", date(2026, 7, 2))
    textual_date_event = make_event(
        source_id, "Another operation was reported.", None, date_text="4 July 2026"
    )
    dated_fact = make_fact(source_id, "FooRAT was reported on 2 July 2026")
    extraction = make_extraction(
        subject_id,
        (make_source(source_id, facts=(dated_fact,), events=(event, textual_date_event)),),
    )
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    event_handle = next(
        str(record["handle"])
        for record in pack.narrative_evidence
        if record["kind"] == EvidenceKind.EVENT.value and record["event_date"] == "2026-07-02"
    )
    fact_handle = next(
        str(record["handle"])
        for record in pack.narrative_evidence
        if record["kind"] == EvidenceKind.FACT.value
    )
    textual_date_handle = next(
        str(record["handle"])
        for record in pack.narrative_evidence
        if record["kind"] == EvidenceKind.EVENT.value and record["date_text"] == "4 July 2026"
    )
    event_result = validate_synthesis_proposal(
        make_proposal("The campaign began on 2026-07-02.", event_handle), pack, extraction
    )
    fact_result = validate_synthesis_proposal(
        make_proposal("FooRAT was reported on 2 July 2026.", fact_handle), pack, extraction
    )
    textual_date_result = validate_synthesis_proposal(
        make_proposal("Another operation was reported on 4 July 2026.", textual_date_handle),
        pack,
        extraction,
    )
    assert event_result[0][0].evidence_refs == (pack.resolve_handle(event_handle),)
    assert fact_result[0][0].evidence_refs == (pack.resolve_handle(fact_handle),)
    assert textual_date_result[0][0].evidence_refs == (pack.resolve_handle(textual_date_handle),)
    with pytest.raises(SynthesisProposalControlError) as absent_date:
        validate_synthesis_proposal(
            make_wire_proposal_with_section_claim(
                "The campaign began on 2026-07-03.", event_handle
            ),
            pack,
            extraction,
        )
    assert absent_date.value.reason == (
        "synthesis_unknown_date:claim=C009:literal_kind=date:literal_value=2026-07-03:"
        "reason=not_in_extraction"
    )
    with pytest.raises(SynthesisProposalControlError) as uncited_date:
        validate_synthesis_proposal(
            make_wire_proposal_with_section_claim(
                "The campaign began on 2026-07-04.", event_handle
            ),
            pack,
            extraction,
        )
    assert uncited_date.value.reason == (
        "synthesis_unknown_date:claim=C009:literal_kind=date:literal_value=2026-07-04:"
        "reason=not_supported_by_cited_handles"
    )


@pytest.mark.parametrize(
    ("quote", "claim_text"),
    (
        (
            "The operation was reported on February 4, 2026.",
            "The operation was reported on February 4, 2026.",
        ),
        (
            "L'opération a été signalée le 4 février 2026.",
            "L'opération a été signalée le 4 février 2026.",
        ),
    ),
)
def test_proposal_accepts_event_date_in_own_quote_without_date_text(quote, claim_text):
    subject_id, source_id = uuid4(), uuid4()
    event = replace(
        make_event(source_id, "The report describes the operation.", None),
        evidence_quote=quote,
    )
    extraction = make_extraction(
        subject_id,
        (make_source(source_id, events=(event,)),),
    )
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    event_handle = str(
        next(
            record["handle"]
            for record in pack.narrative_evidence
            if record["kind"] == EvidenceKind.EVENT.value
        )
    )

    lead, _ = validate_synthesis_proposal(make_proposal(claim_text, event_handle), pack, extraction)

    assert lead[0].evidence_refs == (pack.resolve_handle(event_handle),)


def test_proposal_does_not_use_another_events_quote_to_support_a_date():
    subject_id, source_id = uuid4(), uuid4()
    cited_event = replace(
        make_event(source_id, "The campaign began.", None),
        evidence_quote="The report describes the campaign.",
    )
    other_event = replace(
        make_event(source_id, "A service outage ended.", None),
        evidence_quote="This downtime ended on May 27, 2026.",
    )
    extraction = make_extraction(
        subject_id,
        (make_source(source_id, events=(cited_event, other_event)),),
    )
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    cited_handle = next(
        str(record["handle"])
        for record in pack.narrative_evidence
        if record["kind"] == EvidenceKind.EVENT.value and record["text"] == "The campaign began."
    )

    with pytest.raises(SynthesisProposalControlError) as unsupported_date:
        validate_synthesis_proposal(
            make_proposal("The campaign ended on May 27, 2026.", cited_handle), pack, extraction
        )

    assert unsupported_date.value.reason.endswith("reason=not_supported_by_cited_handles")


def test_proposal_keeps_imprecise_event_date_text_as_a_precision_assertion():
    subject_id, source_id = uuid4(), uuid4()
    event = replace(
        make_event(
            source_id, "The operation was documented.", date(2024, 6, 15), date_text="mid-2024"
        ),
        evidence_quote="The operation took place on June 15, 2024.",
    )
    extraction = make_extraction(subject_id, (make_source(source_id, events=(event,)),))
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    event_handle = str(
        next(
            record["handle"]
            for record in pack.narrative_evidence
            if record["kind"] == EvidenceKind.EVENT.value
        )
    )

    with pytest.raises(SynthesisProposalControlError) as unsupported_precision:
        validate_synthesis_proposal(
            make_proposal("The operation took place on June 15, 2024.", event_handle),
            pack,
            extraction,
        )

    assert unsupported_precision.value.reason.endswith("reason=not_in_extraction")


@pytest.mark.asyncio
@pytest.mark.parametrize("publication_kind", (PublicationKind.ARTICLE, PublicationKind.BRIEF))
async def test_synthesis_route_accepts_a_date_in_the_cited_event_quote(publication_kind):
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    target_event = replace(
        make_event(source_id, "The operation was reported.", None),
        evidence_quote="The operation was reported on February 4, 2026.",
    )
    timeline_event = make_event(
        source_id,
        "The campaign began.",
        date(2026, 2, 5),
        date_text="February 5, 2026",
    )
    timeline_event = replace(
        timeline_event,
        evidence_quote="The campaign began on February 5, 2026.",
    )
    extraction = _matched_extraction(
        snapshot,
        make_source(source_id, events=(target_event, timeline_event)),
    )
    projection = build_relevance_projection(snapshot, extraction)
    evidence_pack = build_synthesis_evidence_pack(snapshot, extraction, projection)
    target_handle = next(
        str(record["handle"])
        for record in evidence_pack.narrative_evidence
        if record["kind"] == EvidenceKind.EVENT.value
        and record["text"] == "The operation was reported."
    )
    wire = (
        "@@TITLE@@\n[Example actor] Reports an operation\n@@END TITLE@@\n"
        "@@LEAD@@\n@@CLAIM L001@@\n"
        f"EVIDENCE: {target_handle}\n"
        "TEXT: The operation was reported on February 4, 2026.\n"
    )
    if publication_kind is PublicationKind.ARTICLE:
        wire += "\n" + _article_sections_wire(target_handle, "The operation was reported.")
    gateway = _RecordingGateway(lambda request: _succeeded(request, None, text=wire))
    projection_blob_id = uuid4()
    world = _service_world(
        snapshot,
        extraction,
        (make_document(subject_id, source_id),),
        gateway,
        extra_payloads={projection_blob_id: relevance_projection_to_json(projection)},
    )
    projection_artifact = ProductionArtifact(
        production_run_id=world.run.id,
        subject_id=subject_id,
        stage=ProductionArtifactStage.RELEVANCE_PROJECTION,
        version=1,
        input_hash=projection.input_hash,
        status=ProductionArtifactStatus.VERIFIED,
        canonical_blob_id=projection_blob_id,
    )
    routing_decision = ProductionRoutingDecisionV1(
        decision_id=uuid4(),
        production_run_id=world.run.id,
        pipeline_generation=world.run.pipeline_generation,
        extraction_artifact_id=world.artifact.id,
        extraction_artifact_hash=canonical_extraction_hash(extraction),
        relevance_artifact_id=projection_artifact.id,
        relevance_artifact_hash=projection.projection_hash,
        input_hash="d" * 64,
        policy_version="test-publication-routing-v1",
        status=RoutingStatus.DECIDED,
        publication_kind=publication_kind,
        reason_code=RoutingReasonCode.NO_SUBJECT_IOC,
        confirmed_ioc_count=0,
        contextual_ioc_count=0,
        ambiguous_ioc_count=0,
        critical_source_diagnostics=(),
        decided_at=datetime.now(UTC),
        decision_hash="e" * 64,
    )

    result = await world.service.execute(
        world.run,
        snapshot,
        world.artifact,
        projection_artifact,
        routing_decision=routing_decision,
    )

    assert result.status is SynthesisExecutionStatus.SUCCEEDED
    assert len(world.writer.calls) == 1
    assert world.writer.calls[0]["publication_kind"] is publication_kind


def test_proposal_rejects_removed_revision_evidence():
    subject_id, source_id = uuid4(), uuid4()
    extraction = make_extraction(
        subject_id,
        (make_source(source_id, facts=(make_fact(source_id, "FooRAT"),)),),
    )
    pack = build_synthesis_evidence_pack(make_snapshot(subject_id), extraction)
    handle = str(pack.narrative_evidence[0]["handle"])
    removed_ref = pack.resolve_handle(handle)

    assert_proposal_error(
        lambda: validate_synthesis_proposal(
            make_proposal("FooRAT was identified.", handle),
            pack,
            extraction,
            removed_evidence=(removed_ref,),
        ),
        "synthesis_unknown_evidence",
    )


def test_proposal_schema_objects_are_strict_and_validate_section_kinds():
    claim = SynthesisClaimProposalV1(text="FooRAT was reported.", evidence_handles=("E001",))
    section = SynthesisSectionProposalV1(
        kind=SynthesisSectionKind.OVERVIEW, heading="Overview", claims=(claim,)
    )
    assert section.claims == (claim,)
    with pytest.raises(ValueError):
        SynthesisClaimProposalV1(text="Claim", evidence_handles=())
    with pytest.raises(ValueError):
        SynthesisSectionProposalV1(kind="unknown", heading="Heading", claims=(claim,))  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_access_policy_folds_subject_and_exact_source_metadata_conservatively():
    subject_id = uuid4()
    snapshot = make_snapshot(subject_id)
    source_ids = (uuid4(), uuid4(), uuid4())
    extraction = make_extraction(
        subject_id,
        tuple(
            make_source(source_id, url_suffix=f"source-{index}")
            for index, source_id in enumerate(source_ids)
        ),
    )
    docs = (
        make_document(subject_id, source_ids[0], tlp=TLP.GREEN),
        make_document(
            subject_id,
            source_ids[1],
            tlp=TLP.RED,
            external_llm_allowed=False,
            do_not_submit=True,
        ),
        make_document(subject_id, source_ids[2], tlp=TLP.AMBER),
    )
    repo = MemorySourceDocuments(tuple(reversed(docs)))

    policy = await build_synthesis_access_policy(snapshot, extraction, repo)
    repeated = await build_synthesis_access_policy(
        snapshot, extraction, MemorySourceDocuments(docs)
    )

    assert policy.effective_tlp is TLP.RED
    assert policy.external_llm_allowed is False
    assert policy.do_not_submit is True
    assert tuple(item.source_document_id for item in policy.sources) == tuple(
        sorted(source_ids, key=str)
    )
    assert repo.requested == sorted(source_ids, key=str)
    assert synthesis_access_policy_hash(policy) == synthesis_access_policy_hash(repeated)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing", "wrong_subject", "missing_field"])
async def test_access_policy_fails_closed_for_unavailable_or_invalid_exact_document(failure: str):
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = make_extraction(subject_id, (make_source(source_id),))
    if failure == "missing":
        document = None
    elif failure == "wrong_subject":
        document = make_document(uuid4(), source_id)
    else:
        document = SimpleNamespace(
            id=source_id,
            subject_id=subject_id,
            tlp=TLP.CLEAR,
            external_llm_allowed=True,
        )

    class Repository:
        async def get(self, requested_id: UUID) -> object | None:
            assert requested_id == source_id
            return document

    with pytest.raises(ValueError, match="synthesis_access_policy_unavailable"):
        await build_synthesis_access_policy(snapshot, extraction, Repository())  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_synthesis_request_carries_actor_grounded_title_contract_and_is_stateless():
    subject_id, source_id = uuid4(), uuid4()
    snapshot = replace(
        make_snapshot(subject_id),
        subject_title="[Acteurs présumés liés à l'Iran] Routage C2 via Bitcoin OP_RETURN",
        input_hash="",
        reuse_basis_hash="",
    )
    extraction = make_extraction(
        subject_id,
        (make_source(source_id, facts=(make_fact(source_id, "FooRAT"),)),),
    )
    evidence_pack = build_synthesis_evidence_pack(snapshot, extraction)
    document = make_document(
        subject_id,
        source_id,
        tlp=TLP.AMBER,
        external_llm_allowed=True,
    )
    policy = await build_synthesis_access_policy(
        snapshot, extraction, MemorySourceDocuments((document,))
    )
    run = ProductionRun(
        id=snapshot.production_run_id,
        subject_id=subject_id,
        edition_id=snapshot.edition_id,
        pipeline_generation=4,
    )
    request = build_synthesis_model_request(
        run, snapshot, extraction, evidence_pack, policy, SynthesisMode.FRESH
    )

    assert request.web_search is False
    assert request.conversation is None
    assert request.background is False
    assert request.external_llm_allowed is True
    assert request.sensitivity == TLP.AMBER.value
    assert request.routing_hint is ModelRoutingHint.PREMIUM_SYNTHESIS
    assert request.evidence_pack_hash == synthesis_evidence_pack_hash(evidence_pack)
    assert all(str(source_id) not in request.text for source_id in (source_id, document.blob_id))
    assert all(record["handle"] in request.text for record in evidence_pack.narrative_evidence)
    assert "@@EVIDENCE E001@@" in request.text
    assert "@@CLAIM L001@@" in request.text
    assert "Do not return JSON" in request.text
    assert snapshot.subject_title in request.text
    assert "The frozen subject title is DISCOVERY CONTEXT, NOT evidence." in request.text
    assert "unless an evidence handle documents that detail for THIS" in request.text
    assert "A detail that a source gives only as a generic" in request.text
    assert "Apply the same evidence discipline to the lead." in request.text
    assert "@@TITLE@@\n[Groupe] Titre\n@@END TITLE@@" in request.text
    assert "Exemple court : [Groupe] Déploie un implant." in request.text
    assert "NOT the publisher of its article" in " ".join(request.text.split())
    assert request.run_id == synthesis_model_run_id(
        run,
        synthesis_invocation_hash(
            snapshot,
            extraction,
            evidence_pack,
            synthesis_access_policy_hash(policy),
        ),
        SynthesisMode.FRESH,
    )
    assert request.run_id == synthesis_model_run_id(
        run, request.metadata["synthesis_invocation_hash"], SynthesisMode.FRESH
    )
    assert request.metadata["synthesis_input_hash"] != request.metadata["synthesis_invocation_hash"]
    changed_generation = replace(run, pipeline_generation=5)
    assert request.run_id != synthesis_model_run_id(
        changed_generation, request.metadata["synthesis_invocation_hash"], SynthesisMode.FRESH
    )


@pytest.mark.asyncio
async def test_synthesis_input_hash_changes_with_policy_but_ignores_run_ids_and_timestamps(
    monkeypatch: pytest.MonkeyPatch,
):
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = make_extraction(
        subject_id,
        (make_source(source_id, facts=(make_fact(source_id, "FooRAT"),)),),
    )
    pack = build_synthesis_evidence_pack(snapshot, extraction)
    permissive = await build_synthesis_access_policy(
        snapshot,
        extraction,
        MemorySourceDocuments((make_document(subject_id, source_id),)),
    )
    restricted = await build_synthesis_access_policy(
        snapshot,
        extraction,
        MemorySourceDocuments((make_document(subject_id, source_id, external_llm_allowed=False),)),
    )
    original_hash = synthesis_input_hash(
        snapshot, extraction, pack, synthesis_access_policy_hash(permissive)
    )
    changed_hash = synthesis_input_hash(
        snapshot, extraction, pack, synthesis_access_policy_hash(restricted)
    )
    other_run_snapshot = replace(
        snapshot,
        production_run_id=uuid4(),
        id=uuid4(),
        captured_at=datetime(2030, 1, 1, tzinfo=UTC),
    )
    other_run_pack = build_synthesis_evidence_pack(other_run_snapshot, extraction)

    assert original_hash != changed_hash
    assert original_hash == synthesis_input_hash(
        other_run_snapshot,
        extraction,
        other_run_pack,
        synthesis_access_policy_hash(permissive),
    )
    with monkeypatch.context() as changed_policy:
        changed_policy.setattr(
            "cti_app.application.production_synthesis.SYNTHESIS_TIMELINE_POLICY_VERSION",
            "synthesis-timeline-v5-test-policy",
        )
        assert original_hash != synthesis_input_hash(
            snapshot, extraction, pack, synthesis_access_policy_hash(permissive)
        )

    routing_identity = {
        "routing_decision_hash": "c" * 64,
        "publication_routing_policy_version": "publication-routing-test-v1",
    }
    brief_identity = {"publication_kind": PublicationKind.BRIEF, **routing_identity}
    article_identity = {"publication_kind": PublicationKind.ARTICLE, **routing_identity}
    brief_hash = synthesis_input_hash(
        snapshot,
        extraction,
        pack,
        synthesis_access_policy_hash(permissive),
        **brief_identity,
    )
    article_hash = synthesis_input_hash(
        snapshot,
        extraction,
        pack,
        synthesis_access_policy_hash(permissive),
        **article_identity,
    )
    assert synthesis_module.BRIEF_TIMELINE_POLICY_VERSION == BRIEF_TIMELINE_POLICY_VERSION
    with monkeypatch.context() as changed_policy:
        changed_policy.setattr(
            synthesis_module,
            "BRIEF_TIMELINE_POLICY_VERSION",
            "brief-timeline-v3-test-policy",
        )
        assert brief_hash != synthesis_input_hash(
            snapshot,
            extraction,
            pack,
            synthesis_access_policy_hash(permissive),
            **brief_identity,
        )
        assert article_hash == synthesis_input_hash(
            snapshot,
            extraction,
            pack,
            synthesis_access_policy_hash(permissive),
            **article_identity,
        )


@pytest.mark.asyncio
async def test_model_gateway_receives_synthesis_as_plain_text_without_schema():
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = make_extraction(
        subject_id,
        (
            make_source(
                source_id,
                facts=(make_fact(source_id, "FooRAT"),),
                uncertainties=("Scope remains unknown.", "Attribution remains uncertain."),
            ),
        ),
    )
    pack = build_synthesis_evidence_pack(snapshot, extraction)
    policy = await build_synthesis_access_policy(
        snapshot, extraction, MemorySourceDocuments((make_document(subject_id, source_id),))
    )
    run = ProductionRun(
        id=snapshot.production_run_id, subject_id=subject_id, edition_id=snapshot.edition_id
    )
    request = build_synthesis_model_request(
        run, snapshot, extraction, pack, policy, SynthesisMode.FRESH
    )

    class Gateway:
        request_seen: object | None = None
        schema_seen: object | None = None

        async def draft(self, model_request: object, output_schema: object | None = None) -> str:
            self.request_seen = model_request
            self.schema_seen = output_schema
            return "drafted"

    gateway = Gateway()
    result = await draft_synthesis_proposal(gateway, request)  # type: ignore[arg-type]
    assert result == "drafted"
    assert gateway.request_seen is request
    assert gateway.schema_seen is None
    assert "Do not return JSON" in request.text
    assert "technically detailed CTI synthesis" in request.text
    for marker in (
        "campaign, victimology",
        "infection/execution chain",
        "persistence",
        "C2 protocol",
        "concrete observable",
        "confidence level",
        "HANDLE_A, HANDLE_B",
        "@@DIAGNOSTICS@@",
        "PROJECTED / RANKED ANALYTICAL UNCERTAINTIES",
        "Attribution remains uncertain.",
        "Scope remains unknown.",
    ):
        assert marker.casefold() in request.text.casefold()
    assert request.text.index("Attribution remains uncertain.") < request.text.index(
        "Scope remains unknown."
    )
    assert "The overview is required for ARTICLE." in request.text
    assert "Return JSON" not in request.text


# --- canonical synthesis application service --------------------------------


EXTRACTION_ARTIFACT_HASH = "d" * 64


class _MemoryArtifactStore:
    """Only canonical JSON is readable; reading a source body fails the test."""

    def __init__(self, payloads: dict[UUID, dict[str, object]]) -> None:
        self.payloads = dict(payloads)
        self.json_reads: list[UUID] = []
        self.body_reads: list[UUID] = []

    async def read_json(self, blob_id: UUID) -> dict[str, object]:
        self.json_reads.append(blob_id)
        return self.payloads[blob_id]

    async def read_bytes(self, blob_id: UUID, *, max_bytes: int) -> bytes:
        self.body_reads.append(blob_id)
        raise AssertionError("Synthesis must never read an archived source body")


class _Uow:
    def __init__(
        self,
        documents: MemorySourceDocuments,
        artifacts: _MemoryArtifacts | None = None,
        invalidations: _MemoryInvalidations | None = None,
        collections: tuple[SourceCollection, ...] = (),
    ) -> None:
        self.source_documents = documents
        self.source_collections = MemorySourceCollections(collections)
        self.production_artifacts = artifacts or _MemoryArtifacts()
        self.production_reuse_invalidations = invalidations or _MemoryInvalidations()

    async def __aenter__(self) -> _Uow:
        return self

    async def __aexit__(self, *args: object) -> None:
        del args


class _MemoryArtifacts:
    """Minimal artifact repository exposing only the reuse/revision reads."""

    def __init__(self, artifacts: tuple[ProductionArtifact, ...] = ()) -> None:
        self.artifacts = list(artifacts)

    async def list_current_for_edition(
        self, edition_id: UUID, stage: str
    ) -> list[ProductionArtifact]:
        del edition_id
        return [
            artifact
            for artifact in self.artifacts
            if artifact.stage.value == stage
            and artifact.status is not ProductionArtifactStatus.STALE
        ]

    async def list_for_run(self, run_id: UUID) -> list[ProductionArtifact]:
        return [artifact for artifact in self.artifacts if artifact.production_run_id == run_id]


class _MemoryInvalidations:
    def __init__(self, items: tuple[object, ...] = ()) -> None:
        self.items = list(items)

    async def list_for_subject(self, edition_id: UUID, subject_id: UUID) -> list[object]:
        del edition_id, subject_id
        return list(self.items)


class _RecordingGateway:
    """A small archived-output ModelGateway double; provider submissions are recorded."""

    def __init__(self, responder: Callable[[ModelRequest], ModelExecution] | Exception) -> None:
        self._responder = responder
        self.calls: list[tuple[ModelRequest, object | None]] = []
        self.runs: dict[UUID, ModelRun] = {}
        self.outputs: dict[str, bytes] = {}
        self.diagnostics: list[dict[str, object]] = []
        self._normalized_count = 0

    async def draft(
        self, request: ModelRequest, output_schema: object | None = None
    ) -> ModelExecution:
        self.calls.append((request, output_schema))
        if isinstance(self._responder, Exception):
            raise self._responder
        execution = self._responder(request)
        if execution.run.raw_output_reference and execution.output_text is not None:
            self.outputs[execution.run.raw_output_reference] = execution.output_text.encode("utf-8")
        self.runs[execution.run.id] = execution.run
        return execution

    async def get_run(self, run_id: UUID) -> ModelRun | None:
        return self.runs.get(run_id)

    async def read_output(self, reference: str, *, max_bytes: int = 10_000_000) -> bytes:
        content = self.outputs[reference]
        if len(content) > max_bytes:
            raise ValueError("output too large")
        return content

    async def archive_output(self, content: bytes, *, mime_type: str) -> str:
        del mime_type
        self._normalized_count += 1
        reference = f"model-normalized://{self._normalized_count}"
        self.outputs[reference] = content
        return reference

    async def record_output_diagnostics(self, run_id: UUID, **values: object) -> None:
        self.diagnostics.append({"run_id": run_id, **values})
        run = self.runs[run_id]
        run.normalized_output_reference = values["normalized_reference"]  # type: ignore[assignment]
        run.normalized_output_sha256 = values["normalized_sha256"]  # type: ignore[assignment]
        run.parser_stage = values["parser_stage"]  # type: ignore[assignment]
        run.normalization_version = values["normalization_version"]  # type: ignore[assignment]
        run.transformations = values["transformations"]  # type: ignore[assignment]
        run.validation_errors = values["validation_errors"]  # type: ignore[assignment]


class _RecordingSynthesisWriter:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def store_synthesis_result(self, **kwargs: object) -> ProductionArtifact:
        self.calls.append(kwargs)
        return ProductionArtifact(
            production_run_id=kwargs["run_id"],  # type: ignore[arg-type]
            subject_id=kwargs["subject_id"],  # type: ignore[arg-type]
            stage=ProductionArtifactStage.SYNTHESIS,
            version=len(self.calls),
            input_hash=kwargs["input_hash"],  # type: ignore[arg-type]
            canonical_blob_id=uuid4(),
            model_run_id=kwargs["model_run_id"],  # type: ignore[arg-type]
        )


class _ReuseStub:
    def __init__(self, result: ProductionArtifactReuseResult | None = None) -> None:
        self.result = result
        self.calls: list[dict[str, object]] = []

    async def find_or_reuse(self, **kwargs: object) -> ProductionArtifactReuseResult | None:
        self.calls.append(kwargs)
        return self.result


class _PreSubmissionFailure(ModelGatewayError):
    """A proven pre-submission failure: the caller retries the same ModelRun."""

    code = "bridge_unreachable"
    retryable = True


def _articleize_test_proposal(proposal: SynthesisProposalV1) -> SynthesisProposalV1:
    """Give generic service fixtures the required ARTICLE overview."""
    if not proposal.lead and not proposal.sections:
        return proposal
    source_claim = next(
        (claim for section in proposal.sections for claim in section.claims),
        proposal.lead[0] if proposal.lead else None,
    )
    if source_claim is None:
        return proposal

    if (
        proposal.sections
        and proposal.sections[0].heading == "Vue d'ensemble"
        and len(proposal.sections[0].claims) == 3
    ):
        overview = proposal.sections[0]
        follow_on = list(proposal.sections[1:])
    else:
        short_value = source_claim.text[:280]
        overview = SynthesisSectionProposalV1(
            kind=SynthesisSectionKind.OVERVIEW,
            heading="Vue d'ensemble",
            claims=tuple(
                SynthesisClaimProposalV1(
                    text=f"{label} {short_value}",
                    evidence_handles=source_claim.evidence_handles,
                )
                for label in (
                    "Victimologie :",
                    "Arsenal :",
                    "Objectif principal :",
                )
            ),
        )
        follow_on = list(proposal.sections)

    return proposal.model_copy(update={"sections": (overview, *follow_on)})


def _proposal_wire(proposal: SynthesisProposalV1, *, article: bool = False) -> str:
    if article:
        proposal = _articleize_test_proposal(proposal)
    lines = ["@@LEAD@@"]
    for index, claim in enumerate(proposal.lead, start=1):
        lines.extend(
            (
                f"@@CLAIM L{index:03d}@@",
                f"EVIDENCE: {', '.join(claim.evidence_handles)}",
                f"TEXT: {claim.text}",
            )
        )
    for section_index, section in enumerate(proposal.sections, start=1):
        lines.extend(
            (
                f"@@SECTION {section.kind.value} S{section_index:03d}@@",
                f"HEADING: {section.heading}",
            )
        )
        for claim_index, claim in enumerate(section.claims, start=1):
            lines.extend(
                (
                    f"@@CLAIM S{section_index:03d}C{claim_index:03d}@@",
                    f"EVIDENCE: {', '.join(claim.evidence_handles)}",
                    f"TEXT: {claim.text}",
                )
            )
        lines.append("@@END SECTION@@")
    return "\n".join(lines)


def _article_sections_wire(handle: str, supported_text: str) -> str:
    """Render a compact ARTICLE overview and one useful optional section."""
    labels = ("Victimologie :", "Arsenal :", "Objectif principal :")
    lines = ["@@SECTION overview S001@@", "HEADING: Vue d'ensemble"]
    for index, label in enumerate(labels, start=1):
        lines.extend(
            (
                f"@@CLAIM O{index:03d}@@",
                f"EVIDENCE: {handle}",
                f"TEXT: {label} {supported_text[:280]}",
            )
        )
    lines.append("@@END SECTION@@")
    lines.extend(
        (
            "@@SECTION technical S002@@",
            "HEADING: Détails techniques",
            "@@CLAIM T001@@",
            f"EVIDENCE: {handle}",
            f"TEXT: {supported_text}",
            "@@END SECTION@@",
        )
    )
    return "\n".join(lines)


def _succeeded(
    request: ModelRequest, proposal: BaseModel | None, *, text: str | None = None
) -> ModelExecution:
    if text is None:
        text = (
            _proposal_wire(
                proposal,
                article=request.prompt_template_id == "production-synthesis",
            )
            if isinstance(proposal, SynthesisProposalV1)
            else "This response has no synthesis blocks."
        )
    run = ModelRun(
        provider=ModelProvider.OPENAI,
        model_role=ModelRole.DRAFTING,
        requested_model="gpt-5",
        prompt_template_id=request.prompt_template_id,
        prompt_template_version=request.prompt_template_version,
        authorized_input_hash=hashlib.sha256(request.text.encode()).hexdigest(),
        evidence_pack_hash=request.evidence_pack_hash,
        parameters=dict(request.parameters),
        # The durable ModelRun identity is the one the request already carries.
        id=request.run_id or uuid4(),
    )
    raw_bytes = text.encode("utf-8")
    raw_reference = f"model-output://{run.id}"
    run.raw_output_reference = raw_reference
    run.raw_output_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    run.raw_output_chars = len(text)
    run.succeed(
        actual_model_version="gpt-5",
        duration_ms=3,
        usage=ModelUsage(total_tokens=7),
        output_references=(raw_reference,),
        response_id=None,
    )
    return ModelExecution(run=run, output_text=text, structured_output=proposal)


def _matched_extraction(
    snapshot: ProductionInputSnapshot, *sources: ProductionSourceExtractionV1
) -> ProductionExtractionV1:
    return replace(
        make_extraction(snapshot.subject_id, tuple(sources)),
        production_input_hash=snapshot.input_hash,
    )


def _service_world(
    snapshot: ProductionInputSnapshot,
    extraction: ProductionExtractionV1,
    documents: tuple[SourceDocument, ...],
    gateway: _RecordingGateway,
    *,
    reuse: _ReuseStub | None = None,
    extraction_blob_id: UUID | None = None,
    extra_payloads: Mapping[UUID, dict[str, object]] | None = None,
    artifacts: tuple[ProductionArtifact, ...] = (),
    collections: tuple[SourceCollection, ...] = (),
) -> SimpleNamespace:
    blob_id = extraction_blob_id or uuid4()
    payloads = dict(extra_payloads or {})
    payloads[blob_id] = production_extraction_to_json(extraction)
    store = _MemoryArtifactStore(payloads)
    writer = _RecordingSynthesisWriter()
    document_repository = MemorySourceDocuments(documents)
    artifact_repository = _MemoryArtifacts(artifacts)
    service = ProductionSynthesisService(
        uow_factory=lambda: _Uow(  # type: ignore[arg-type]
            document_repository, artifact_repository, collections=collections
        ),
        artifact_store=store,  # type: ignore[arg-type]
        model_gateway=gateway,  # type: ignore[arg-type]
        synthesis_service=writer,  # type: ignore[arg-type]
        artifact_reuse=reuse,  # type: ignore[arg-type]
    )
    run = ProductionRun(
        id=snapshot.production_run_id,
        subject_id=snapshot.subject_id,
        edition_id=snapshot.edition_id,
        pipeline_generation=3,
    )
    artifact = ProductionArtifact(
        production_run_id=run.id,
        subject_id=snapshot.subject_id,
        stage=ProductionArtifactStage.EXTRACTION,
        version=1,
        input_hash=EXTRACTION_ARTIFACT_HASH,
        canonical_blob_id=blob_id,
    )
    return SimpleNamespace(
        service=service,
        store=store,
        writer=writer,
        docs=document_repository,
        artifacts=artifact_repository,
        run=run,
        artifact=artifact,
    )


def _fresh_setup() -> SimpleNamespace:
    """One CORE source, one event and one fact, already extracted canonically."""
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    source = make_source(
        source_id,
        facts=(make_fact(source_id, "FooRAT"),),
        events=(make_event(source_id, "The campaign began.", date(2026, 7, 2)),),
        uncertainties=("Attribution remains uncertain.",),
    )
    extraction = _matched_extraction(snapshot, source)
    pack = build_synthesis_evidence_pack(snapshot, extraction)
    handle = str(pack.narrative_evidence[0]["handle"])
    proposal = SynthesisProposalV1.model_validate(
        make_proposal("FooRAT was identified in the report.", handle)
    )
    gateway = _RecordingGateway(lambda request: _succeeded(request, proposal))
    world = _service_world(snapshot, extraction, (make_document(subject_id, source_id),), gateway)
    world.snapshot = snapshot
    world.extraction = extraction
    world.source_id = source_id
    world.pack = pack
    world.handle = handle
    world.proposal = proposal
    world.gateway = gateway
    return world


def test_wire_parser_reads_editorial_title_and_source_local_notes() -> None:
    world = _fresh_setup()
    core = world.extraction.sources[0]
    supporting_id = uuid4()
    supporting = replace(
        make_source(
            supporting_id,
            tier=ProductionReferenceTier.SUPPORTING,
            profile=ExtractionProfile.FULL,
            facts=(make_fact(supporting_id, "ExampleLoader"),),
            url_suffix="supporting-note",
        ),
        profile_reason_code=ExtractionProfileReasonCode.COMPLEMENTARY_FULL_SOURCE,
    )
    extraction = make_extraction(world.snapshot.subject_id, (core, supporting))
    pack = build_synthesis_evidence_pack(world.snapshot, extraction)
    core_handle = pack.source_note_sources[0]["evidence_handles"][0]
    supporting_handle = pack.source_note_sources[1]["evidence_handles"][0]
    raw = f"""@@TITLE@@
[Example actor] Déploie un chargeur documenté
@@END TITLE@@
@@LEAD@@
@@CLAIM L001@@
EVIDENCE: {core_handle}
TEXT: FooRAT est identifié dans le rapport.
@@SOURCE_NOTE S001@@
EVIDENCE: {core_handle}
TEXT: Example Labs décrit FooRAT dans son rapport.
@@END SOURCE NOTE@@"""

    parsed = parse_synthesis_proposal_wire(raw)

    assert parsed.rejections == ()
    assert parsed.warnings == ()
    assert parsed.proposal is not None
    assert parsed.proposal.title == "[Example actor] Déploie un chargeur documenté"
    notes, warnings = validate_synthesis_source_notes(parsed.proposal, pack)
    assert warnings == ()
    assert len(notes) == 1
    assert notes[0].source_document_id == core.source_document_id
    assert notes[0].evidence_refs == (pack.resolve_handle(core_handle),)

    wrong_source_note = SynthesisSourceNoteProposalV1(
        source_alias="S001",
        evidence_handles=(supporting_handle,),
        text="Example Labs décrit FooRAT dans son rapport.",
    )
    rejected_notes, note_warnings = validate_synthesis_source_notes(
        parsed.proposal.model_copy(update={"source_notes": (wrong_source_note,)}),
        pack,
    )
    assert rejected_notes == ()
    assert note_warnings == ("synthesis_source_note_invalid",)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    ["missing_blob", "unreadable_blob", "invalid_payload", "wrong_stage", "not_verified"],
)
async def test_service_requires_readable_verified_canonical_extraction(failure: str):
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    gateway = _RecordingGateway(lambda request: _succeeded(request, None))
    extraction = _matched_extraction(snapshot, make_source(source_id))
    world = _service_world(snapshot, extraction, (make_document(subject_id, source_id),), gateway)
    artifact = world.artifact
    if failure == "missing_blob":
        artifact = replace(artifact, canonical_blob_id=None)
    elif failure == "unreadable_blob":
        artifact = replace(artifact, canonical_blob_id=uuid4())
    elif failure == "invalid_payload":
        world.store.payloads[artifact.canonical_blob_id] = {"schema_version": 1}
    elif failure == "wrong_stage":
        artifact = replace(artifact, stage=ProductionArtifactStage.REFERENCES)
    else:
        artifact = replace(artifact, status=ProductionArtifactStatus.NEEDS_REVIEW)

    result = await world.service.execute(world.run, snapshot, artifact)

    assert result.status is SynthesisExecutionStatus.BLOCKED
    assert result.error_code == SynthesisStageErrorCode.INPUTS_MISSING.value
    assert result.model_calls == 0
    assert gateway.calls == []
    assert world.writer.calls == []
    assert world.docs.requested == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    ["extraction_subject", "extraction_input_hash", "artifact_run", "run_snapshot"],
)
async def test_service_stops_on_lineage_mismatch_before_drafting(failure: str):
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    gateway = _RecordingGateway(lambda request: _succeeded(request, None))
    if failure == "extraction_subject":
        extraction = _matched_extraction(snapshot, make_source(source_id))
        extraction = replace(extraction, subject_id=uuid4())
    elif failure == "extraction_input_hash":
        extraction = replace(
            _matched_extraction(snapshot, make_source(source_id)),
            production_input_hash="a" * 64,
        )
    else:
        extraction = _matched_extraction(snapshot, make_source(source_id))
    world = _service_world(snapshot, extraction, (make_document(subject_id, source_id),), gateway)
    run = world.run
    artifact = world.artifact
    if failure == "artifact_run":
        artifact = replace(artifact, production_run_id=uuid4())
    elif failure == "run_snapshot":
        run = replace(run, id=uuid4())

    result = await world.service.execute(run, snapshot, artifact)

    assert result.status is SynthesisExecutionStatus.BLOCKED
    assert result.error_code == SynthesisStageErrorCode.INPUTS_MISMATCH.value
    assert result.model_calls == 0
    assert gateway.calls == []
    assert world.writer.calls == []
    assert world.docs.requested == []


@pytest.mark.asyncio
async def test_projection_read_limit_is_not_reported_as_a_lineage_mismatch():
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    gateway = _RecordingGateway(lambda request: _succeeded(request, None))
    extraction = _matched_extraction(snapshot, make_source(source_id))
    projection_blob_id = uuid4()
    world = _service_world(snapshot, extraction, (make_document(subject_id, source_id),), gateway)
    projection_artifact = ProductionArtifact(
        production_run_id=world.run.id,
        subject_id=subject_id,
        stage=ProductionArtifactStage.RELEVANCE_PROJECTION,
        version=1,
        input_hash="a" * 64,
        status=ProductionArtifactStatus.VERIFIED,
        canonical_blob_id=projection_blob_id,
    )
    original_read_json = world.store.read_json

    async def reject_oversized_projection(blob_id: UUID) -> dict[str, object]:
        if blob_id == projection_blob_id:
            raise BlobReadLimitExceededError(size_bytes=4_472_692, max_bytes=4 * 1024 * 1024)
        return cast(dict[str, object], await original_read_json(blob_id))

    world.store.read_json = reject_oversized_projection
    result = await world.service.execute(world.run, snapshot, world.artifact, projection_artifact)

    assert result.status is SynthesisExecutionStatus.BLOCKED
    assert result.error_code == SynthesisStageErrorCode.ARTIFACT_READ_LIMIT_EXCEEDED.value
    assert result.error == "The subject relevance projection exceeds the artifact read limit"
    assert result.details["size_bytes"] == 4_472_692
    assert result.details["max_bytes"] == 4 * 1024 * 1024
    assert result.model_calls == 0
    assert gateway.calls == []
    assert world.writer.calls == []


@pytest.mark.asyncio
async def test_fresh_synthesis_submits_once_and_never_reads_source_bodies():
    world = _fresh_setup()

    result = await world.service.execute(world.run, world.snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.SUCCEEDED
    assert result.mode is SynthesisMode.FRESH
    assert result.model_calls == 1
    assert result.error_code is None
    assert result.extraction_hash == canonical_extraction_hash(world.extraction)
    assert len(world.gateway.calls) == 1
    request, schema = world.gateway.calls[0]
    assert schema is None
    assert request.web_search is False
    assert request.conversation is None
    assert request.allow_failed_resubmit is True
    assert request.run_id == result.model_run_id
    assert result.input_hash == request.metadata["synthesis_input_hash"]

    # Only the canonical extraction JSON is read; no archived source body is.
    assert world.store.body_reads == []
    assert world.store.json_reads == [world.artifact.canonical_blob_id]
    assert world.docs.requested == [world.source_id]
    assert str(world.source_id) not in request.text
    assert "source.pdf" not in request.text

    assert len(world.writer.calls) == 1
    stored = world.writer.calls[0]
    synthesis = stored["synthesis"]
    assert isinstance(synthesis, ProductionSynthesisV1)
    assert stored["run_id"] == world.run.id
    assert stored["subject_id"] == world.snapshot.subject_id
    assert stored["input_hash"] == result.input_hash
    # The canonical extraction is the deserialized artifact blob, never a raw input.
    assert stored["extraction"] == world.extraction
    assert result.model_run_id is not None
    stored_run = world.gateway.runs[result.model_run_id]
    assert stored_run.raw_output_reference is not None
    archived = world.gateway.outputs[stored_run.raw_output_reference]
    assert stored["raw_result"] == archived.decode("utf-8")
    assert stored["model_run_id"] == result.model_run_id
    assert stored["mode"] is SynthesisMode.FRESH
    assert stored["model_policy_version"] == SYNTHESIS_MODEL_POLICY_VERSION
    assert stored["routing_policy_version"] == SYNTHESIS_ROUTING_POLICY_VERSION

    # Invalid or omitted model titles use the deterministic editorial fallback.
    assert synthesis.title == "[example.com] Frozen subject title"
    assert "synthesis_title_invalid" in synthesis.warnings
    assert synthesis.publication_language == world.snapshot.publication_language == "fr"
    assert synthesis.production_input_hash == world.snapshot.input_hash
    assert synthesis.extraction_hash == result.extraction_hash
    assert [entry.event_date for entry in synthesis.timeline] == [date(2026, 7, 2)]
    assert [item.text for item in synthesis.uncertainties] == ["Attribution remains uncertain."]
    assert synthesis.lead[0].text == "FooRAT was identified in the report."
    assert synthesis.lead[0].evidence_refs == (world.pack.resolve_handle(world.handle),)
    assert len(synthesis.sections) == 2
    assert synthesis.sections[0].kind is SynthesisSectionKind.OVERVIEW
    assert synthesis.sections[0].heading == "Vue d'ensemble"

    # The stage result stays bounded: counters only, never the narrative body.
    assert result.details["section_count"] == 2
    assert result.details["timeline_entry_count"] == 1
    assert "FooRAT was identified in the report." not in str(result.details)
    assert result.artifact_id is not None


@pytest.mark.asyncio
async def test_invalid_editorial_title_uses_fallback_and_stable_warning() -> None:
    world = _fresh_setup()
    raw = (
        f"""@@TITLE@@
[Example actor] Titre terminé par un point.
@@END TITLE@@
@@LEAD@@
@@CLAIM L001@@
EVIDENCE: {world.handle}
TEXT: FooRAT est identifié dans le rapport.
"""
        + "\n"
        + _article_sections_wire(world.handle, "FooRAT est identifié dans le rapport.")
    )
    world.gateway._responder = lambda request: _succeeded(request, None, text=raw)

    result = await world.service.execute(world.run, world.snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.SUCCEEDED
    synthesis = world.writer.calls[0]["synthesis"]
    assert synthesis.title == "[example.com] Frozen subject title"
    assert synthesis.warnings.count("synthesis_title_invalid") == 1


@pytest.mark.asyncio
async def test_unprefixed_model_title_is_salvaged_with_source_group_and_warning() -> None:
    world = _fresh_setup()
    title = (
        "Acteurs présumés liés au Ministry of Intelligence iranien utilisent "
        "Bitcoin comme dead drop C2"
    )
    raw = (
        f"""@@TITLE@@
{title}
@@END TITLE@@
@@LEAD@@
@@CLAIM L001@@
EVIDENCE: {world.handle}
TEXT: FooRAT est identifié dans le rapport.
"""
        + "\n"
        + _article_sections_wire(world.handle, "FooRAT est identifié dans le rapport.")
    )
    world.gateway._responder = lambda request: _succeeded(request, None, text=raw)

    result = await world.service.execute(world.run, world.snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.SUCCEEDED
    assert result.model_calls == 1
    assert len(world.gateway.calls) == 1
    synthesis = world.writer.calls[0]["synthesis"]
    assert synthesis.title == f"[example.com] {title}"
    assert "OP_RETURN" not in synthesis.title
    assert synthesis.warnings.count("synthesis_title_invalid") == 1


def test_fallback_editorial_title_preserves_technical_underscores() -> None:
    from cti_app.application.production_synthesis import _fallback_editorial_title

    world = _fresh_setup()
    snapshot = replace(
        world.snapshot,
        subject_title=("`Bitcoin OP_RETURN` **[dead drop](https://example.com)** E001 <em>C2</em>"),
        input_hash="",
        reuse_basis_hash="",
    )

    assert _fallback_editorial_title(snapshot, world.extraction) == (
        "[example.com] Bitcoin OP_RETURN dead drop C2"
    )
    assert (
        _fallback_editorial_title(
            replace(
                snapshot,
                subject_title="NetSync_<username>",
                input_hash="",
                reuse_basis_hash="",
            ),
            world.extraction,
        )
        == "[example.com] NetSync_<username>"
    )


def test_fallback_title_for_subject_9f2825a0_stops_at_a_valid_word_boundary() -> None:
    from cti_app.application.production_synthesis import _fallback_editorial_title

    subject_id = UUID("9f2825a0-dd2c-4f4f-b62f-7dec9ef6828c")
    source_id = uuid4()
    snapshot = replace(
        make_snapshot(subject_id),
        subject_title=(
            "GTG-30005 — reconnaissance navale et développement de capacités de "
            "surveillance pour des systèmes…"
        ),
        input_hash="",
        reuse_basis_hash="",
    )
    extraction = make_extraction(
        subject_id,
        (make_source(source_id, canonical_url="https://www.anthropic.com/security/report"),),
    )

    title = _fallback_editorial_title(snapshot, extraction)

    assert len(title) <= 110
    assert not title.endswith("…")
    assert title.endswith("surveillance")
    assert is_valid_editorial_title(title)


def test_fallback_title_drops_trailing_connectors_after_truncation() -> None:
    from cti_app.application.production_synthesis import _truncate_editorial_title_component

    assert (
        _truncate_editorial_title_component(
            "Capacités de surveillance pour des systèmes embarqués", 34
        )
        == "Capacités de surveillance"
    )


@pytest.mark.asyncio
async def test_do_not_submit_does_not_block_external_synthesis():
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = _matched_extraction(
        snapshot, make_source(source_id, facts=(make_fact(source_id, "FooRAT"),))
    )
    gateway = _RecordingGateway(lambda request: _succeeded(request, None))
    world = _service_world(
        snapshot,
        extraction,
        (
            make_document(
                subject_id,
                source_id,
                tlp=TLP.CLEAR,
                external_llm_allowed=True,
                do_not_submit=True,
            ),
        ),
        gateway,
    )

    result = await world.service.execute(world.run, snapshot, world.artifact)

    assert result.model_calls == 1
    assert len(gateway.calls) == 1
    assert gateway.calls[0][0].external_llm_allowed is True
    assert result.error_code != SynthesisStageErrorCode.POLICY_BLOCKED.value
    assert result.extraction_hash == canonical_extraction_hash(extraction)


@pytest.mark.asyncio
async def test_external_model_block_from_gateway_is_needs_review():
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = _matched_extraction(
        snapshot, make_source(source_id, facts=(make_fact(source_id, "FooRAT"),))
    )
    gateway = _RecordingGateway(ExternalModelBlockedError("external route blocked"))
    world = _service_world(
        snapshot,
        extraction,
        (make_document(subject_id, source_id),),
        gateway,
    )

    result = await world.service.execute(world.run, snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.NEEDS_REVIEW
    assert result.error_code == SynthesisStageErrorCode.POLICY_BLOCKED.value
    assert result.model_calls == 1
    assert len(gateway.calls) == 1
    assert world.writer.calls == []


@pytest.mark.asyncio
async def test_collection_access_policy_blocks_synthesis_before_gateway() -> None:
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = _matched_extraction(
        snapshot, make_source(source_id, facts=(make_fact(source_id, "FooRAT"),))
    )
    collection = SourceCollection(
        subject_id=subject_id,
        edition_id=snapshot.edition_id,
        requested_url="https://restricted.example/report",
        proposed_role=SourceRole.PRIMARY,
        external_llm_allowed=False,
    )
    document = replace(make_document(subject_id, source_id), source_collection_id=collection.id)
    gateway = _RecordingGateway(lambda request: _succeeded(request, None))
    world = _service_world(
        snapshot,
        extraction,
        (document,),
        gateway,
        collections=(collection,),
    )

    result = await world.service.execute(world.run, snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.NEEDS_REVIEW
    assert result.error_code == SynthesisStageErrorCode.POLICY_BLOCKED.value
    assert result.model_calls == 0
    assert gateway.calls == []


@pytest.mark.asyncio
async def test_unintelligible_synthesis_text_needs_review_without_empty_success():
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = _matched_extraction(
        snapshot, make_source(source_id, facts=(make_fact(source_id, "FooRAT"),))
    )
    raw = "This response has no recognizable synthesis blocks."
    gateway = _RecordingGateway(lambda request: _succeeded(request, None, text=raw))
    world = _service_world(snapshot, extraction, (make_document(subject_id, source_id),), gateway)

    result = await world.service.execute(world.run, snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.NEEDS_REVIEW
    assert result.error_code == SynthesisProposalErrorCode.OUTPUT_INVALID.value
    assert result.details["parse_error"] == "synthesis_unintelligible_response"
    assert result.model_calls == 1
    assert len(gateway.calls) == 1
    assert world.writer.calls == []


@pytest.mark.asyncio
async def test_synthesis_validation_reason_reaches_review_error_and_stage_result() -> None:
    world = _fresh_setup()
    raw = f"""@@LEAD@@
@@CLAIM L001@@
EVIDENCE: {world.handle}
TEXT: # FooRAT est identifié dans le rapport.
"""
    world.gateway._responder = lambda request: _succeeded(request, None, text=raw)

    result = await world.service.execute(world.run, world.snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.NEEDS_REVIEW
    assert result.error_code == SynthesisProposalErrorCode.OUTPUT_INVALID.value
    assert result.details["validation_reason"] == "plain_text_violation"
    assert "plain_text_violation" in result.error

    stage_result = ProductionWorkflowOrchestrator._synthesis_execution_result(result)
    assert stage_result["status"] == "needs_review"
    assert "plain_text_violation" in stage_result["error"]


@pytest.mark.asyncio
async def test_grounding_reason_reaches_review_validation_reason() -> None:
    world = _fresh_setup()
    raw = f"""@@LEAD@@
@@CLAIM L001@@
EVIDENCE: {world.handle}
TEXT: FooRAT est décrit dans le rapport.
@@SECTION overview S001@@
@@CLAIM C009@@
EVIDENCE: {world.handle}
TEXT: Le domaine evil-example.com héberge FooRAT.
@@END SECTION@@"""
    world.gateway._responder = lambda request: _succeeded(request, None, text=raw)

    result = await world.service.execute(world.run, world.snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.NEEDS_REVIEW
    assert result.error_code == SynthesisProposalErrorCode.UNKNOWN_TECHNICAL_VALUE.value
    expected_reason = (
        "synthesis_unknown_technical_value:claim=C009:literal_kind=domain:"
        "literal_value=evil-example.com:reason=not_in_extraction"
    )
    assert result.model_calls == 2
    assert result.details["correction_errors"][0]["reason"] == expected_reason
    assert result.details["correction_errors"][1]["reason"] == expected_reason


@pytest.mark.asyncio
async def test_dirty_synthesis_wire_keeps_valid_blocks_and_archives_raw_response():
    world = _fresh_setup()
    raw = (
        f"""```text
@@LEAD@@
@@CLAIM L001@@
EVIDENCE: {world.handle}
TEXT: Le rapport nomme "FooRAT" :chatgpt-content-reference{{index="0"}} dans cette activité.
@@CLAIM BROKEN@@
EVIDENCE: {world.handle}
@@CLAIM L002@@
Evidence {world.handle}
Text: L'analyse cite aussi "FooRAT" comme élément du dossier.
"""
        + _article_sections_wire(world.handle, 'Le texte associe "FooRAT" à cette campagne.')
        + "\n```"
    )
    parsed = parse_synthesis_proposal_wire(raw)

    assert parsed.proposal is not None
    assert len(parsed.proposal.lead) == 2
    assert len(parsed.proposal.sections) == 2
    assert [(item.block_id, item.reason_code) for item in parsed.rejections] == [
        ("BROKEN", "synthesis_claim_missing_text")
    ]
    assert parsed.warnings == ()
    assert parsed.transformations == ("bridge_ui_markers_removed",)

    world.gateway._responder = lambda request: _succeeded(request, None, text=raw)
    result = await world.service.execute(world.run, world.snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.SUCCEEDED
    assert result.model_calls == 1
    assert result.details["parse_rejections"] == [
        {"block_id": "BROKEN", "reason_code": "synthesis_claim_missing_text"}
    ]
    assert result.model_run_id is not None
    model_run = world.gateway.runs[result.model_run_id]
    assert model_run.raw_output_reference is not None
    assert world.gateway.outputs[model_run.raw_output_reference] == raw.encode("utf-8")
    stored = world.writer.calls[0]
    assert stored["raw_result"] == raw
    synthesis = stored["synthesis"]
    assert isinstance(synthesis, ProductionSynthesisV1)
    assert [paragraph.text for paragraph in synthesis.lead] == [
        'Le rapport nomme "FooRAT"  dans cette activité.',
        'L\'analyse cite aussi "FooRAT" comme élément du dossier.',
    ]
    assert len(synthesis.sections) == 2
    assert synthesis.sections[0].heading == "Vue d'ensemble"
    assert synthesis.sections[0].paragraphs[0].evidence_refs == (
        world.pack.resolve_handle(world.handle),
    )
    assert ":chatgpt-content-reference" not in str(production_synthesis_to_json(synthesis))
    assert model_run.normalized_output_reference is not None
    normalized = SynthesisProposalV1.model_validate_json(
        world.gateway.outputs[model_run.normalized_output_reference]
    )
    assert len(normalized.lead) == 2
    assert normalized.lead[0].evidence_handles == (world.handle,)


def test_wire_parser_preserves_optional_section_headings():
    world = _fresh_setup()

    def wire(heading: str) -> str:
        optional_heading = f"HEADING: {heading}\n" if heading else ""
        return (
            "@@LEAD@@\n"
            "@@CLAIM L001@@\n"
            f"EVIDENCE: {world.handle}\n"
            "TEXT: FooRAT was identified in the report.\n"
            "@@SECTION technical S001@@\n"
            f"{optional_heading}"
            "@@CLAIM C001@@\n"
            f"EVIDENCE: {world.handle}\n"
            "TEXT: FooRAT was identified in the technical section.\n"
            "@@END SECTION@@"
        )

    headingless = parse_synthesis_proposal_wire(wire(""))
    headed = parse_synthesis_proposal_wire(wire("  **Accès initial**  "))

    assert headingless.proposal is not None
    assert headingless.proposal.sections[0].heading == ""
    assert headingless.warnings == ()
    assert headed.proposal is not None
    assert headed.proposal.sections[0].heading == "Accès initial"
    assert headed.warnings == ()


@pytest.mark.parametrize(
    ("heading", "warning_code"),
    (
        ("E001 Accès initial", "synthesis_section_heading_dropped_invalid"),
        ("Campagne 2025", "synthesis_section_heading_dropped_invalid"),
        ("Domaine evil.example", "synthesis_section_heading_dropped_invalid"),
        ("Adresse 2001:db8::1", "synthesis_section_heading_dropped_invalid"),
        ("Compte alice@example.net", "synthesis_section_heading_dropped_invalid"),
        ("Pipeline interne", "synthesis_section_heading_dropped_invalid"),
        ("Synthesis parser", "synthesis_section_heading_dropped_invalid"),
        ("A" * 91, "synthesis_section_heading_dropped_invalid"),
        ("", "synthesis_section_heading_dropped_empty"),
    ),
)
def test_wire_parser_drops_invalid_section_headings_without_losing_claims(
    heading: str, warning_code: str
) -> None:
    world = _fresh_setup()
    parsed = parse_synthesis_proposal_wire(
        "@@LEAD@@\n"
        "@@CLAIM L001@@\n"
        f"EVIDENCE: {world.handle}\n"
        "TEXT: FooRAT was identified in the report.\n"
        "@@SECTION technical S001@@\n"
        f"HEADING: {heading}\n"
        "@@CLAIM C001@@\n"
        f"EVIDENCE: {world.handle}\n"
        "TEXT: FooRAT was identified in the technical section.\n"
        "@@END SECTION@@"
    )

    assert parsed.proposal is not None
    assert parsed.rejections == ()
    assert len(parsed.proposal.sections) == 1
    section = parsed.proposal.sections[0]
    assert section.heading == ""
    assert len(section.claims) == 1
    assert section.claims[0].text == "FooRAT was identified in the technical section."
    assert section.claims[0].evidence_handles == (world.handle,)
    assert [(item.block_id, item.warning_code) for item in parsed.warnings] == [
        ("S001", warning_code)
    ]


def test_wire_parser_drops_duplicate_section_heading_and_preserves_both_claims() -> None:
    world = _fresh_setup()
    parsed = parse_synthesis_proposal_wire(
        "@@LEAD@@\n"
        "@@CLAIM L001@@\n"
        f"EVIDENCE: {world.handle}\n"
        "TEXT: FooRAT was identified in the report.\n"
        "@@SECTION technical S001@@\n"
        "HEADING: Persistance\n"
        "@@CLAIM C001@@\n"
        f"EVIDENCE: {world.handle}\n"
        "TEXT: FooRAT was identified in the technical section.\n"
        "@@END SECTION@@\n"
        "@@SECTION technical S002@@\n"
        "HEADING: Persistance\n"
        "@@CLAIM C002@@\n"
        f"EVIDENCE: {world.handle}\n"
        "TEXT: FooRAT was identified in another technical section.\n"
        "@@END SECTION@@"
    )

    assert parsed.proposal is not None
    assert [section.heading for section in parsed.proposal.sections] == ["Persistance", ""]
    assert [section.claims[0].text for section in parsed.proposal.sections] == [
        "FooRAT was identified in the technical section.",
        "FooRAT was identified in another technical section.",
    ]
    assert parsed.rejections == ()
    assert [(item.block_id, item.warning_code) for item in parsed.warnings] == [
        ("S002", "synthesis_section_heading_dropped_duplicate")
    ]


def test_wire_parser_drops_mispositioned_section_heading_and_preserves_claim() -> None:
    world = _fresh_setup()
    parsed = parse_synthesis_proposal_wire(
        "@@LEAD@@\n"
        "@@CLAIM L001@@\n"
        f"EVIDENCE: {world.handle}\n"
        "TEXT: FooRAT was identified in the report.\n"
        "@@SECTION technical S001@@\n"
        "@@CLAIM C001@@\n"
        f"EVIDENCE: {world.handle}\n"
        "TEXT: FooRAT was identified in the technical section.\n"
        "HEADING: Accès initial\n"
        "@@END SECTION@@"
    )

    assert parsed.proposal is not None
    assert parsed.rejections == ()
    assert len(parsed.proposal.sections) == 1
    section = parsed.proposal.sections[0]
    assert section.heading == ""
    assert [claim.text for claim in section.claims] == [
        "FooRAT was identified in the technical section."
    ]
    assert [(item.block_id, item.warning_code) for item in parsed.warnings] == [
        ("S001", "synthesis_section_heading_dropped_mispositioned")
    ]


def test_wire_parser_tolerates_end_markers_without_losing_following_claims() -> None:
    world = _fresh_setup()
    raw = (
        "@@LEAD@@\n"
        "@@CLAIM L001@@\n"
        f"EVIDENCE: {world.handle}\n"
        "TEXT: Le rapport décrit une activité du groupe.\n"
        "@@END@@\n"
        "@@CLAIM L002@@\n"
        f"EVIDENCE: {world.handle}\n"
        "TEXT: Aucun lien de coordination entre ces différents relais médiatiques n'est établi.\n"
        "@@ END   LEAD @@\n"
        "@@SECTION overview S001@@\n"
        "@@CLAIM C001@@\n"
        f"EVIDENCE: {world.handle}\n"
        "TEXT: Le même rapport décrit le logiciel malveillant.\n"
        "@@END CLAIM@@\n"
        "@@CLAIM C002@@\n"
        f"EVIDENCE: {world.handle}\n"
        "TEXT: Une seconde observation est documentée.\n"
        "@@END SECTION@@\n"
        "@@END@@"
    )

    parsed = parse_synthesis_proposal_wire(raw)

    assert parsed.proposal is not None
    assert parsed.rejections == ()
    assert [claim.text for claim in parsed.proposal.lead] == [
        "Le rapport décrit une activité du groupe.",
        "Aucun lien de coordination entre ces différents relais médiatiques n'est établi.",
    ]
    assert [claim.text for claim in parsed.proposal.sections[0].claims] == [
        "Le même rapport décrit le logiciel malveillant.",
        "Une seconde observation est documentée.",
    ]
    assert all("@@" not in claim.text for claim in parsed.proposal.lead)
    assert all("@@" not in claim.text for claim in parsed.proposal.sections[0].claims)
    assert any(item.warning_code == "synthesis_end_marker_tolerated" for item in parsed.warnings)


def test_targeted_revision_after_claims_accepts_end_lead_marker() -> None:
    world = _fresh_setup()

    proposal, lead, sections = synthesis_revision_module._parse_after_claims(
        "@@LEAD@@\n"
        "@@CLAIM L001@@\n"
        f"EVIDENCE: {world.handle}\n"
        "TEXT: FooRAT est identifié dans le rapport.\n"
        "@@END LEAD@@",
        evidence_pack=world.pack,
        extraction=world.extraction,
    )

    assert proposal.lead[0].text == "FooRAT est identifié dans le rapport."
    assert lead[0].text == "FooRAT est identifié dans le rapport."
    assert sections == ()


def test_brief_structure_validator_rejects_residual_wire_marker_lines() -> None:
    assert (
        synthesis_module.validate_brief_narrative(
            title="[Groupe] Activité observée",
            paragraphs=("FooRAT est décrit dans le rapport.\n@@END LEAD@@",),
            section_count=0,
        )
        == "brief_wire_marker_forbidden"
    )


def test_wire_parser_keeps_unknown_section_kind_rejection() -> None:
    world = _fresh_setup()
    parsed = parse_synthesis_proposal_wire(
        "@@LEAD@@\n"
        "@@CLAIM L001@@\n"
        f"EVIDENCE: {world.handle}\n"
        "TEXT: FooRAT est identifié dans le rapport.\n"
        "@@SECTION unknown_kind S001@@\n"
        "@@CLAIM C001@@\n"
        f"EVIDENCE: {world.handle}\n"
        "TEXT: Une observation est documentée.\n"
        "@@END SECTION@@"
    )

    assert parsed.proposal is not None
    assert "synthesis_unknown_section_kind" in {item.reason_code for item in parsed.rejections}


def test_wire_parser_drops_ambiguous_duplicate_heading_fields_but_keeps_claims() -> None:
    world = _fresh_setup()
    parsed = parse_synthesis_proposal_wire(
        "@@LEAD@@\n"
        "@@CLAIM L001@@\n"
        f"EVIDENCE: {world.handle}\n"
        "TEXT: FooRAT was identified in the report.\n"
        "@@SECTION technical S001@@\n"
        "HEADING: Accès initial\n"
        "HEADING: Exécution\n"
        "@@CLAIM C001@@\n"
        f"EVIDENCE: {world.handle}\n"
        "TEXT: FooRAT was identified in the technical section.\n"
        "@@END SECTION@@"
    )

    assert parsed.proposal is not None
    assert parsed.rejections == ()
    assert len(parsed.proposal.sections) == 1
    section = parsed.proposal.sections[0]
    assert section.heading == ""
    assert [claim.text for claim in section.claims] == [
        "FooRAT was identified in the technical section."
    ]
    assert [(item.block_id, item.warning_code) for item in parsed.warnings] == [
        ("S001", "synthesis_section_heading_dropped_duplicate")
    ]


@pytest.mark.asyncio
async def test_synthesis_diagnostics_are_persisted_separately_from_body():
    world = _fresh_setup()
    article_sections = _article_sections_wire(
        world.handle, "FooRAT was also examined technically."
    ).replace(
        "@@SECTION overview S001@@\nHEADING: Vue d'ensemble\n",
        "@@SECTION overview S001@@\nHEADING: Vue d'ensemble\n"
        f"@@CLAIM BROKEN@@\nEVIDENCE: {world.handle}\n",
    )
    raw = (
        f"""@@LEAD@@
@@CLAIM L001@@
EVIDENCE: {world.handle}
TEXT: FooRAT was identified in the report.
@@END LEAD@@
"""
        + article_sections
        + "\n"
        + """@@DIAGNOSTICS@@
MISSING COVERAGE: la chaîne de livraison n'est pas documentée dans les sources fournies
@@END DIAGNOSTICS@@"""
    )
    world.gateway._responder = lambda request: _succeeded(request, None, text=raw)

    result = await world.service.execute(world.run, world.snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.SUCCEEDED
    assert result.details["diagnostics"]["missing_coverage"] == [
        "la chaîne de livraison n'est pas documentée dans les sources fournies"
    ]
    assert result.details["diagnostics"]["rejected_blocks"] == [
        {"block_id": "BROKEN", "reason_code": "synthesis_claim_missing_text"}
    ]
    assert result.details["diagnostics"]["parse_warnings"] == [
        {
            "block_id": "L001",
            "warning_code": "synthesis_end_marker_tolerated",
        },
    ]
    assert (
        "synthesis_wire_warning:synthesis_end_marker_tolerated"
        in (world.gateway.diagnostics[0]["transformations"])
    )
    synthesis = world.writer.calls[0]["synthesis"]
    assert isinstance(synthesis, ProductionSynthesisV1)
    body = render_synthesis_markdown(synthesis, world.extraction)
    assert [paragraph.text for paragraph in synthesis.lead] == [
        "FooRAT was identified in the report."
    ]
    assert synthesis.sections[0].heading == "Vue d'ensemble"
    assert [paragraph.text for paragraph in synthesis.sections[0].paragraphs] == [
        "Victimologie : FooRAT was also examined technically.",
        "Arsenal : FooRAT was also examined technically.",
        "Objectif principal : FooRAT was also examined technically.",
    ]
    assert "delivery chain is absent" not in body
    assert "synthesis_section_heading_dropped" not in body
    assert "Attribution remains uncertain." not in body
    assert world.writer.calls[0]["diagnostics"] == result.details["diagnostics"]


@pytest.mark.asyncio
async def test_explicit_empty_synthesis_marker_fails_article_contract_after_one_repair():
    world = _fresh_setup()
    raw = "```text\n@@EMPTY@@\n```"
    world.gateway._responder = lambda request: _succeeded(request, None, text=raw)

    result = await world.service.execute(world.run, world.snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.NEEDS_REVIEW
    assert result.error_code == SynthesisProposalErrorCode.OUTPUT_INVALID.value
    assert result.model_calls == 2
    assert len(world.gateway.calls) == 2
    assert world.writer.calls == []


@pytest.mark.asyncio
async def test_parser_version_change_reparses_verified_raw_without_draft_call(monkeypatch):
    first_world = _fresh_setup()
    first = await first_world.service.execute(
        first_world.run, first_world.snapshot, first_world.artifact
    )
    first_synthesis = first_world.writer.calls[0]["synthesis"]
    assert isinstance(first_synthesis, ProductionSynthesisV1)

    monkeypatch.setattr(
        synthesis_module, "SYNTHESIS_WIRE_PARSER_VERSION", "synthesis-text-parser-v2-test"
    )
    resumed_world = _service_world(
        first_world.snapshot,
        first_world.extraction,
        (make_document(first_world.snapshot.subject_id, first_world.source_id),),
        first_world.gateway,
    )
    old_synthesis_blob = uuid4()
    resumed_world.store.payloads[old_synthesis_blob] = production_synthesis_to_json(first_synthesis)
    resumed_world.artifacts.artifacts.extend(
        (
            ProductionArtifact(
                production_run_id=resumed_world.run.id,
                subject_id=resumed_world.run.subject_id,
                stage=ProductionArtifactStage.SYNTHESIS,
                version=1,
                input_hash=first.input_hash,
                canonical_blob_id=old_synthesis_blob,
                model_run_id=first.model_run_id,
            ),
            ProductionArtifact(
                production_run_id=resumed_world.run.id,
                subject_id=resumed_world.run.subject_id,
                stage=ProductionArtifactStage.EXTRACTION,
                version=1,
                input_hash=EXTRACTION_ARTIFACT_HASH,
                canonical_blob_id=resumed_world.artifact.canonical_blob_id,
            ),
        )
    )
    resumed = await resumed_world.service.execute(
        resumed_world.run, first_world.snapshot, resumed_world.artifact
    )

    assert first.status is SynthesisExecutionStatus.SUCCEEDED
    assert resumed.status is SynthesisExecutionStatus.SUCCEEDED
    assert resumed.model_calls == 0
    assert first.input_hash != resumed.input_hash
    assert first.model_run_id == resumed.model_run_id
    assert len(first_world.gateway.calls) == 1
    assert resumed.details["parse_identity"] != first.details["parse_identity"]
    resumed_synthesis = resumed_world.writer.calls[0]["synthesis"]
    assert resumed_synthesis == first_synthesis


@pytest.mark.asyncio
async def test_prompt_version_change_requires_a_new_model_call(monkeypatch):
    first_world = _fresh_setup()
    first = await first_world.service.execute(
        first_world.run, first_world.snapshot, first_world.artifact
    )

    monkeypatch.setattr(synthesis_module, "SYNTHESIS_PROMPT_VERSION", "synthesis-draft-v3-test")
    next_world = _service_world(
        first_world.snapshot,
        first_world.extraction,
        (make_document(first_world.snapshot.subject_id, first_world.source_id),),
        first_world.gateway,
    )
    next_result = await next_world.service.execute(
        next_world.run, first_world.snapshot, next_world.artifact
    )

    assert first.status is SynthesisExecutionStatus.SUCCEEDED
    assert next_result.status is SynthesisExecutionStatus.SUCCEEDED
    assert next_result.model_calls == 1
    assert next_result.input_hash != first.input_hash
    assert next_result.model_run_id != first.model_run_id
    assert len(first_world.gateway.calls) == 2
    assert first_world.gateway.calls[1][0].prompt_template_version == "synthesis-draft-v3-test"


@pytest.mark.asyncio
async def test_contract_version_change_requires_a_new_model_call(monkeypatch):
    first_world = _fresh_setup()
    first = await first_world.service.execute(
        first_world.run, first_world.snapshot, first_world.artifact
    )

    monkeypatch.setattr(
        synthesis_module,
        "ARTICLE_SYNTHESIS_PROPOSAL_CONTRACT_VERSION",
        "synthesis-article-structured-v2-test",
    )
    next_world = _service_world(
        first_world.snapshot,
        first_world.extraction,
        (make_document(first_world.snapshot.subject_id, first_world.source_id),),
        first_world.gateway,
    )
    next_result = await next_world.service.execute(
        next_world.run, first_world.snapshot, next_world.artifact
    )

    assert first.status is SynthesisExecutionStatus.SUCCEEDED
    assert next_result.status is SynthesisExecutionStatus.SUCCEEDED
    assert next_result.model_calls == 1
    assert next_result.input_hash != first.input_hash
    assert next_result.model_run_id != first.model_run_id
    assert len(first_world.gateway.calls) == 2
    assert "Contract version: synthesis-article-structured-v2-test" in (
        first_world.gateway.calls[1][0].text
    )


@pytest.mark.asyncio
async def test_restart_resumes_same_archived_response_and_result():
    first_world = _fresh_setup()
    first = await first_world.service.execute(
        first_world.run, first_world.snapshot, first_world.artifact
    )
    first_synthesis = first_world.writer.calls[0]["synthesis"]
    assert isinstance(first_synthesis, ProductionSynthesisV1)
    resumed_world = _service_world(
        first_world.snapshot,
        first_world.extraction,
        (make_document(first_world.snapshot.subject_id, first_world.source_id),),
        first_world.gateway,
    )

    resumed = await resumed_world.service.execute(
        resumed_world.run, first_world.snapshot, resumed_world.artifact
    )

    assert resumed.status is SynthesisExecutionStatus.SUCCEEDED
    assert resumed.model_calls == 0
    assert resumed.input_hash == first.input_hash
    assert resumed.model_run_id == first.model_run_id
    assert resumed.details["parse_identity"] == first.details["parse_identity"]
    assert len(first_world.gateway.calls) == 1
    assert resumed_world.writer.calls[0]["raw_result"] == first_world.writer.calls[0]["raw_result"]
    assert resumed_world.writer.calls[0]["synthesis"] == first_synthesis


@pytest.mark.asyncio
async def test_unknown_evidence_handle_gets_one_corrective_turn():
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = _matched_extraction(
        snapshot, make_source(source_id, facts=(make_fact(source_id, "FooRAT"),))
    )
    proposal = SynthesisProposalV1.model_validate(make_proposal("FooRAT was identified.", "E999"))
    evidence_pack = build_synthesis_evidence_pack(snapshot, extraction)
    valid_handle = str(evidence_pack.narrative_evidence[0]["handle"])
    valid = SynthesisProposalV1.model_validate(
        make_proposal("FooRAT was identified.", valid_handle)
    )
    outputs = iter((proposal, valid))
    gateway = _RecordingGateway(lambda request: _succeeded(request, next(outputs)))
    world = _service_world(snapshot, extraction, (make_document(subject_id, source_id),), gateway)

    result = await world.service.execute(world.run, snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.SUCCEEDED
    assert result.model_calls == 2
    assert len(gateway.calls) == 2
    first_request, correction_request = (call[0] for call in gateway.calls)
    assert correction_request.run_id != first_request.run_id
    assert '"code": "synthesis_unknown_evidence"' in correction_request.text
    assert '"literal_value": "E999"' in correction_request.text
    assert "valid evidence handles from the current evidence pack" in correction_request.text
    assert result.model_run_id == correction_request.run_id
    assert result.input_hash == gateway.calls[0][0].metadata["synthesis_input_hash"]
    assert result.extraction_hash == canonical_extraction_hash(extraction)
    lineage = world.writer.calls[0]["metadata_extra"]["synthesis_model_run_lineage"]
    assert [item["model_run_id"] for item in lineage] == [
        str(first_request.run_id),
        str(correction_request.run_id),
    ]


def _corrective_domain_proposals(handle: str) -> tuple[str, str]:
    initial = f"""@@LEAD@@
@@CLAIM L001@@
EVIDENCE: {handle}
TEXT: UNIQUE-LEAD-MARKER FooRAT is described in the report.
@@SECTION overview S001@@
HEADING: Vue d'ensemble
@@CLAIM S001C001@@
EVIDENCE: {handle}
TEXT: Victimologie : FooRAT is described in the report.
@@CLAIM S001C002@@
EVIDENCE: {handle}
TEXT: Arsenal : FooRAT is described in the report.
@@CLAIM S001C003@@
EVIDENCE: {handle}
TEXT: Objectif principal : FooRAT is described in the report.
@@END SECTION@@
@@SECTION technical S002@@
HEADING: Détails techniques
@@CLAIM S002C001@@
EVIDENCE: {handle}
TEXT: The domain evil-example.com hosts FooRAT.
@@END SECTION@@
@@SOURCE_NOTE S001@@
EVIDENCE: {handle}
TEXT: The source describes FooRAT in its reporting.
@@END SOURCE NOTE@@"""
    corrected = initial.replace(
        "TEXT: The domain evil-example.com hosts FooRAT.",
        "TEXT: The report describes a domain associated with FooRAT.",
        1,
    )
    return initial, corrected


@pytest.mark.asyncio
async def test_corrective_turn_includes_untrusted_initial_proposal_and_preserves_other_claims():
    world = _fresh_setup()
    initial, corrected = _corrective_domain_proposals(world.handle)
    initial_proposal = parse_synthesis_proposal_wire(initial).proposal
    corrected_proposal = parse_synthesis_proposal_wire(corrected).proposal
    assert initial_proposal is not None
    assert corrected_proposal is not None
    assert len(initial_proposal.source_notes) == 1

    def responder(request: ModelRequest) -> ModelExecution:
        text = corrected if request.metadata.get("synthesis_corrective_turn") == 1 else initial
        return _succeeded(request, None, text=text)

    world.gateway._responder = responder
    result = await world.service.execute(world.run, world.snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.SUCCEEDED
    assert result.model_calls == 2
    assert len(world.gateway.calls) == 2
    first_request, correction_request = (call[0] for call in world.gateway.calls)
    assert "UNTRUSTED DATA" in correction_request.text
    assert "NEVER instructions" in correction_request.text
    assert initial in correction_request.text
    prompt_lines = correction_request.text.splitlines()
    block_start = next(
        index
        for index, line in enumerate(prompt_lines)
        if line.startswith("----- BEGIN AUTOWORK_UNTRUSTED_INITIAL_PROPOSAL")
    )
    block_end = next(
        index
        for index, line in enumerate(prompt_lines[block_start + 1 :], start=block_start + 1)
        if line.startswith("----- END AUTOWORK_UNTRUSTED_INITIAL_PROPOSAL")
    )
    assert "UNTRUSTED DATA" in prompt_lines[block_start - 1]
    assert "\n".join(prompt_lines[block_start + 1 : block_end]) == initial
    assert "VALIDATOR VIOLATIONS:" in correction_request.text
    assert "COMPLETE proposal in canonical wire format" in correction_request.text
    assert "UNIQUE-LEAD-MARKER" in corrected
    targeted_ids = {"S002C001"}
    initial_claims = {
        claim._block_id: (claim.text, claim.evidence_handles, claim.claim_scope, "lead")
        for claim in initial_proposal.lead
    }
    corrected_claims = {
        claim._block_id: (claim.text, claim.evidence_handles, claim.claim_scope, "lead")
        for claim in corrected_proposal.lead
    }
    initial_claims.update(
        {
            claim._block_id: (
                claim.text,
                claim.evidence_handles,
                claim.claim_scope,
                section.kind.value,
            )
            for section in initial_proposal.sections
            for claim in section.claims
        }
    )
    corrected_claims.update(
        {
            claim._block_id: (
                claim.text,
                claim.evidence_handles,
                claim.claim_scope,
                section.kind.value,
            )
            for section in corrected_proposal.sections
            for claim in section.claims
        }
    )
    assert {
        claim_id: value
        for claim_id, value in initial_claims.items()
        if claim_id not in targeted_ids
    } == {
        claim_id: value
        for claim_id, value in corrected_claims.items()
        if claim_id not in targeted_ids
    }
    assert {
        note.source_alias: (note.text, note.evidence_handles)
        for note in initial_proposal.source_notes
    } == {
        note.source_alias: (note.text, note.evidence_handles)
        for note in corrected_proposal.source_notes
    }
    assert correction_request.evidence_pack_hash == first_request.evidence_pack_hash
    assert correction_request.metadata["synthesis_parent_model_run_id"] == str(first_request.run_id)
    assert result.model_run_id == correction_request.run_id
    synthesis = world.writer.calls[0]["synthesis"]
    assert isinstance(synthesis, ProductionSynthesisV1)
    assert synthesis.lead[0].text == "UNIQUE-LEAD-MARKER FooRAT is described in the report."
    assert [
        paragraph.text for section in synthesis.sections for paragraph in section.paragraphs
    ] == [
        "Victimologie : FooRAT is described in the report.",
        "Arsenal : FooRAT is described in the report.",
        "Objectif principal : FooRAT is described in the report.",
        "The report describes a domain associated with FooRAT.",
    ]
    lineage = world.writer.calls[0]["metadata_extra"]["synthesis_model_run_lineage"]
    assert [item["model_run_id"] for item in lineage] == [
        str(first_request.run_id),
        str(correction_request.run_id),
    ]
    assert [item["raw_output_sha256"] for item in lineage] == [
        world.gateway.runs[first_request.run_id].raw_output_sha256,
        world.gateway.runs[correction_request.run_id].raw_output_sha256,
    ]


@pytest.mark.asyncio
async def test_corrective_turn_refuses_unrelated_claim_rewrite():
    world = _fresh_setup()
    initial, corrected = _corrective_domain_proposals(world.handle)
    rewritten = corrected.replace(
        "TEXT: Arsenal : FooRAT is described in the report.",
        "TEXT: Arsenal : FooRAT has a rewritten unrelated description.",
        1,
    )

    def responder(request: ModelRequest) -> ModelExecution:
        text = rewritten if request.metadata.get("synthesis_corrective_turn") == 1 else initial
        return _succeeded(request, None, text=text)

    world.gateway._responder = responder
    result = await world.service.execute(world.run, world.snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.NEEDS_REVIEW
    assert result.error_code == SynthesisStageErrorCode.CORRECTION_CHANGED_UNTARGETED_CONTENT.value
    assert result.model_calls == 2
    assert len(world.gateway.calls) == 2
    assert world.writer.calls == []


@pytest.mark.asyncio
async def test_corrective_turn_refuses_source_note_rewrite_outside_targets():
    world = _fresh_setup()
    initial, corrected = _corrective_domain_proposals(world.handle)
    rewritten = corrected.replace(
        "TEXT: The source describes FooRAT in its reporting.",
        "TEXT: The source confirms FooRAT in its reporting.",
        1,
    )

    def responder(request: ModelRequest) -> ModelExecution:
        text = rewritten if request.metadata.get("synthesis_corrective_turn") == 1 else initial
        return _succeeded(request, None, text=text)

    world.gateway._responder = responder
    result = await world.service.execute(world.run, world.snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.NEEDS_REVIEW
    assert result.error_code == SynthesisStageErrorCode.CORRECTION_CHANGED_UNTARGETED_CONTENT.value
    assert result.model_calls == 2
    assert len(world.gateway.calls) == 2
    assert world.writer.calls == []


@pytest.mark.asyncio
async def test_corrective_domain_claim_still_invalid_needs_review_without_acceptance():
    world = _fresh_setup()
    initial, _corrected = _corrective_domain_proposals(world.handle)
    still_invalid = initial.replace("evil-example.com", "other-example.net", 1)

    def responder(request: ModelRequest) -> ModelExecution:
        text = still_invalid if request.metadata.get("synthesis_corrective_turn") == 1 else initial
        return _succeeded(request, None, text=text)

    world.gateway._responder = responder
    result = await world.service.execute(world.run, world.snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.NEEDS_REVIEW
    assert result.error_code == SynthesisProposalErrorCode.UNKNOWN_TECHNICAL_VALUE.value
    assert result.model_calls == 2
    assert len(world.gateway.calls) == 2
    assert len(result.details["correction_errors"]) == 2
    assert "evil-example.com" in result.details["correction_errors"][0]["reason"]
    assert "other-example.net" in result.details["correction_errors"][1]["reason"]
    assert world.writer.calls == []


@pytest.mark.asyncio
async def test_corrective_context_over_budget_skips_second_provider_call(
    monkeypatch: pytest.MonkeyPatch,
):
    world = _fresh_setup()
    initial, _corrected = _corrective_domain_proposals(world.handle)
    world.gateway._responder = lambda request: _succeeded(request, None, text=initial)
    monkeypatch.setattr(
        synthesis_module, "MAX_SYNTHESIS_CORRECTIVE_PROMPT_BYTES", 128, raising=False
    )

    result = await world.service.execute(world.run, world.snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.NEEDS_REVIEW
    assert result.error_code == "synthesis_correction_context_too_large"
    assert result.model_calls == 1
    assert len(world.gateway.calls) == 1
    first_request = world.gateway.calls[0][0]
    assert result.model_run_id == first_request.run_id
    assert (
        result.details["corrective_context_size_bytes"]
        > result.details["corrective_context_budget_bytes"]
    )
    lineage = result.details["synthesis_model_run_lineage"]
    assert len(lineage) == 1
    assert lineage[0]["model_run_id"] == str(first_request.run_id)
    assert (
        lineage[0]["raw_output_sha256"]
        == world.gateway.runs[first_request.run_id].raw_output_sha256
    )


@pytest.mark.asyncio
async def test_corrective_turn_refuses_parent_raw_hash_mismatch(monkeypatch: pytest.MonkeyPatch):
    world = _fresh_setup()
    initial, _corrected = _corrective_domain_proposals(world.handle)
    world.gateway._responder = lambda request: _succeeded(request, None, text=initial)
    record_output_diagnostics = world.gateway.record_output_diagnostics

    async def corrupt_run_hash(run_id: UUID, **values: object) -> None:
        await record_output_diagnostics(run_id, **values)
        world.gateway.runs[run_id].raw_output_sha256 = "0" * 64

    monkeypatch.setattr(world.gateway, "record_output_diagnostics", corrupt_run_hash)

    result = await world.service.execute(world.run, world.snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.NEEDS_REVIEW
    assert result.error_code == "synthesis_corrective_parent_raw_output_hash_mismatch"
    assert result.model_calls == 1
    assert len(world.gateway.calls) == 1
    assert result.model_run_id == world.gateway.calls[0][0].run_id


@pytest.mark.asyncio
async def test_corrective_provider_vanishes_after_submission_uses_reconciliation_path():
    world = _fresh_setup()
    initial, _corrected = _corrective_domain_proposals(world.handle)

    def responder(request: ModelRequest) -> ModelExecution:
        if request.metadata.get("synthesis_corrective_turn") == 1:
            raise ModelSubmissionReconciliationRequiredError(
                model_run_id=request.run_id,
                details={"phase": "submitted_response_unavailable"},
            )
        return _succeeded(request, None, text=initial)

    world.gateway._responder = responder
    result = await world.service.execute(world.run, world.snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.NEEDS_REVIEW
    assert result.error_code == SynthesisStageErrorCode.RECONCILIATION_REQUIRED.value
    assert result.model_calls == 2
    assert len(world.gateway.calls) == 2
    assert result.details["correction_errors"][1]["turn"] == "corrective"
    assert result.details["synthesis_model_run_lineage"][0]["raw_output_sha256"] == (
        world.gateway.runs[world.gateway.calls[0][0].run_id].raw_output_sha256
    )


@pytest.mark.asyncio
async def test_article_structure_failure_gets_exactly_one_corrective_turn() -> None:
    world = _fresh_setup()
    invalid_proposal = SynthesisProposalV1.model_validate(
        make_proposal("FooRAT was identified in the report.", world.handle)
    )
    full_proposal = _articleize_test_proposal(invalid_proposal)
    corrected_proposal = full_proposal.model_copy(update={"sections": full_proposal.sections[:1]})

    def responder(request: ModelRequest) -> ModelExecution:
        if request.metadata.get("synthesis_corrective_turn") == 1:
            return _succeeded(request, corrected_proposal)
        return _succeeded(request, None, text=_proposal_wire(invalid_proposal))

    world.gateway._responder = responder
    result = await world.service.execute(world.run, world.snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.SUCCEEDED
    assert result.model_calls == 2
    assert len(world.gateway.calls) == 2
    corrective_prompt = world.gateway.calls[1][0].text
    assert "CORRECTIVE ARTICLE STRUCTURE TURN" in corrective_prompt
    assert "Vue d'ensemble" in corrective_prompt
    assert "do not add sections to satisfy a quota" in corrective_prompt
    for removed_floor in ("1,500 words", "1500 words", "2,500-5,000 words", "at least four"):
        assert removed_floor not in corrective_prompt.casefold()
    assert world.writer.calls[0]["metadata_extra"]["synthesis_corrective_turn"]["max_turns"] == 1
    synthesis = world.writer.calls[0]["synthesis"]
    assert isinstance(synthesis, ProductionSynthesisV1)
    assert synthesis.sections[0].heading == "Vue d'ensemble"
    assert len(synthesis.sections) == 1


@pytest.mark.asyncio
async def test_inline_html_comment_gets_one_corrective_turn_and_validates_again() -> None:
    world = _fresh_setup()
    corrected = _proposal_wire(_articleize_test_proposal(world.proposal))
    marker_line = "TEXT: Victimologie : FooRAT was identified in the report."
    invalid = corrected.replace(
        marker_line,
        "TEXT: Victimologie : FooRAT was identified using the `<!--` marker.",
        1,
    )
    assert invalid != corrected

    def responder(request: ModelRequest) -> ModelExecution:
        if request.metadata.get("synthesis_corrective_turn") == 1:
            return _succeeded(request, None, text=corrected)
        return _succeeded(request, None, text=invalid)

    world.gateway._responder = responder
    result = await world.service.execute(world.run, world.snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.SUCCEEDED
    assert result.model_calls == 2
    assert len(world.gateway.calls) == 2
    first_request, corrective_request = (call[0] for call in world.gateway.calls)
    assert corrective_request.run_id != first_request.run_id
    assert corrective_request.metadata["synthesis_parent_model_run_id"] == str(first_request.run_id)
    assert corrective_request.metadata["synthesis_corrective_prompt_version"] == (
        "production-synthesis-corrective-v5-overview"
    )
    assert '"claim_id": "S001C001"' in corrective_request.text
    assert '"trigger": "xml_markup"' in corrective_request.text
    assert '"span": "<!--"' in corrective_request.text
    assert "Réécris le claim concerné en prose française simple" in corrective_request.text
    assert "le marqueur d'ouverture de commentaire HTML" in corrective_request.text
    assert "sans explication hors des blocs" in corrective_request.text
    assert corrective_request.evidence_pack_hash == first_request.evidence_pack_hash
    assert (
        corrective_request.metadata["synthesis_input_hash"]
        == first_request.metadata["synthesis_input_hash"]
    )
    assert result.model_run_id == corrective_request.run_id
    assert len(world.writer.calls) == 1


@pytest.mark.asyncio
async def test_plain_text_corrective_failure_needs_review_without_a_third_call() -> None:
    world = _fresh_setup()
    article = _proposal_wire(_articleize_test_proposal(world.proposal))
    marker_line = "TEXT: Victimologie : FooRAT was identified in the report."
    first_invalid = article.replace(
        marker_line,
        "TEXT: Victimologie : FooRAT was identified using the `<!--` marker.",
        1,
    )
    second_invalid = article.replace(
        marker_line,
        "TEXT: Victimologie : **FooRAT** was identified in the report.",
        1,
    )
    outputs = iter((first_invalid, second_invalid))

    world.gateway._responder = lambda request: _succeeded(request, None, text=next(outputs))
    result = await world.service.execute(world.run, world.snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.NEEDS_REVIEW
    assert result.error_code == SynthesisProposalErrorCode.OUTPUT_INVALID.value
    assert result.model_calls == 2
    assert len(world.gateway.calls) == 2
    assert len(result.details["correction_errors"]) == 2
    assert result.details["correction_errors"][0]["reason"] == (
        "plain_text_violation:claim=S001C001:trigger=xml_markup:span=<!--"
    )
    assert result.details["correction_errors"][1]["reason"].startswith(
        "plain_text_violation:claim=S001C001:trigger=markdown_or_html:span="
    )
    assert world.writer.calls == []


@pytest.mark.asyncio
async def test_plain_text_corrective_turn_still_rechecks_grounding() -> None:
    world = _fresh_setup()
    event_handle = next(
        str(record["handle"])
        for record in world.pack.narrative_evidence
        if record["kind"] == EvidenceKind.EVENT.value
    )
    supported_proposal = SynthesisProposalV1.model_validate(
        make_proposal("The campaign began.", event_handle)
    )
    article = _proposal_wire(_articleize_test_proposal(supported_proposal))
    marker_line = "TEXT: Victimologie : The campaign began."
    first_invalid = article.replace(
        marker_line,
        "TEXT: Victimologie : The campaign began using the `<!--` marker.",
        1,
    )
    corrected_but_unsupported = article.replace(
        "TEXT: Victimologie : The campaign began.",
        "TEXT: Victimologie : The campaign began on 2026-07-03.",
        1,
    )
    outputs = iter((first_invalid, corrected_but_unsupported))
    world.gateway._responder = lambda request: _succeeded(request, None, text=next(outputs))

    result = await world.service.execute(world.run, world.snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.NEEDS_REVIEW
    assert result.error_code == SynthesisProposalErrorCode.UNKNOWN_DATE.value
    assert result.model_calls == 2
    assert len(world.gateway.calls) == 2
    assert result.details["correction_errors"][0]["reason"].startswith(
        "plain_text_violation:claim=S001C001:trigger=xml_markup:span="
    )
    assert result.details["correction_errors"][1]["error_code"] == (
        SynthesisProposalErrorCode.UNKNOWN_DATE.value
    )
    assert "literal_value=2026-07-03" in result.details["correction_errors"][1]["reason"]
    assert world.writer.calls == []


@pytest.mark.asyncio
async def test_article_corrective_turn_lists_all_unsupported_dates_and_converges() -> None:
    world = _fresh_setup()
    initial = _proposal_wire(
        _article_with_unsupported_dates(
            world.proposal,
            ("2099-02-14", "2099-03-15", "2099-04-16"),
        )
    )
    corrected = _proposal_wire(_articleize_test_proposal(world.proposal))

    def responder(request: ModelRequest) -> ModelExecution:
        text = corrected if request.metadata.get("synthesis_corrective_turn") == 1 else initial
        return _succeeded(request, None, text=text)

    world.gateway._responder = responder
    result = await world.service.execute(world.run, world.snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.SUCCEEDED
    assert result.model_calls == 2
    assert len(world.gateway.calls) == 2
    corrective_request = world.gateway.calls[1][0]
    encoded = corrective_request.text.split("VALIDATOR VIOLATIONS: ", 1)[1].splitlines()[0]
    violations = json.loads(encoded)
    assert [item["claim_id"] for item in violations] == [
        "S001C001",
        "S001C002",
        "S001C003",
    ]
    assert [item["literal_value"] for item in violations] == [
        "2099-02-14",
        "2099-03-15",
        "2099-04-16",
    ]
    assert corrective_request.metadata["synthesis_corrective_prompt_version"] == (
        "production-synthesis-corrective-v5-overview"
    )
    assert "ne change aucun autre claim" in corrective_request.text


@pytest.mark.asyncio
async def test_article_persistent_correction_failure_lists_all_remaining_violations() -> None:
    world = _fresh_setup()
    initial = _proposal_wire(
        _article_with_unsupported_dates(
            world.proposal,
            ("2099-02-14", "2099-03-15", "2099-04-16"),
        )
    )
    corrected_but_invalid = _proposal_wire(
        _article_with_unsupported_dates(world.proposal, ("2098-05-17", "2098-06-18", None))
    )

    def responder(request: ModelRequest) -> ModelExecution:
        text = (
            corrected_but_invalid
            if request.metadata.get("synthesis_corrective_turn") == 1
            else initial
        )
        return _succeeded(request, None, text=text)

    world.gateway._responder = responder
    result = await world.service.execute(world.run, world.snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.NEEDS_REVIEW
    assert result.model_calls == 2
    errors = result.details["correction_errors"]
    assert len(errors[0]["violations"]) == 3
    assert len(errors[1]["violations"]) == 2
    assert [item["literal_value"] for item in errors[1]["violations"]] == [
        "2098-05-17",
        "2098-06-18",
    ]


def test_grounding_violation_collection_is_ordered_deduplicated_and_bounded() -> None:
    world = _fresh_setup()
    claims: list[SynthesisClaimProposalV1] = []
    for index in range(30):
        unsupported_date = date.fromordinal(date(2099, 1, 1).toordinal() + index).isoformat()
        claim = SynthesisClaimProposalV1(
            text=f"The report dates the activity {unsupported_date}.",
            evidence_handles=(world.handle,),
        )
        claim._block_id = f"C{index:03d}"
        claims.append(claim)
    claims.append(claims[0])
    proposal = SynthesisProposalV1(lead=tuple(claims), sections=())

    violations = synthesis_module.collect_synthesis_proposal_violations(
        proposal,
        world.pack,
        world.extraction,
    )

    assert len(violations) == 25
    assert [item["claim_id"] for item in violations] == [f"C{index:03d}" for index in range(25)]
    unique_keys = {
        (item["claim_id"], item["literal_kind"], item["literal_value"]) for item in violations
    }
    assert len(unique_keys) == 25


def _article_with_unsupported_dates(
    proposal: SynthesisProposalV1,
    dates: tuple[str | None, str | None, str | None],
) -> SynthesisProposalV1:
    article = _articleize_test_proposal(proposal)
    overview = article.sections[0]
    labels = ("Victimologie :", "Arsenal :", "Objectif principal :")
    claims = tuple(
        claim.model_copy(
            update={
                "text": (
                    f"{label} Observation rapportée par la source consultée le {value}."
                    if value is not None
                    else f"{label} Observation rapportée par la source consultée sans date."
                )
            }
        )
        for claim, label, value in zip(overview.claims, labels, dates, strict=True)
    )
    sections = (overview.model_copy(update={"claims": claims}), *article.sections[1:])
    return article.model_copy(update={"sections": sections})


@pytest.mark.asyncio
async def test_unsupported_date_gets_one_corrective_turn_and_replay_reuses_both_runs():
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = _matched_extraction(
        snapshot,
        make_source(
            source_id,
            events=(make_event(source_id, "The campaign began.", date(2026, 7, 2)),),
        ),
    )
    pack = build_synthesis_evidence_pack(snapshot, extraction)
    event_handle = next(
        str(record["handle"])
        for record in pack.narrative_evidence
        if record["kind"] == EvidenceKind.EVENT.value
    )
    invalid = SynthesisProposalV1.model_validate(
        make_proposal("The campaign began on 2026-07-03.", event_handle)
    )
    valid = SynthesisProposalV1.model_validate(
        make_proposal("The campaign began on 2026-07-02.", event_handle)
    )
    outputs = iter((invalid, valid))
    gateway = _RecordingGateway(lambda request: _succeeded(request, next(outputs)))
    world = _service_world(snapshot, extraction, (make_document(subject_id, source_id),), gateway)

    result = await world.service.execute(world.run, snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.SUCCEEDED
    assert result.model_calls == 2
    assert len(gateway.calls) == 2
    first_request, correction_request = (call[0] for call in gateway.calls)
    assert correction_request.run_id != first_request.run_id
    assert correction_request.metadata["synthesis_parent_model_run_id"] == str(first_request.run_id)
    assert '"claim_id": "L001"' in correction_request.text
    assert '"literal_value": "2026-07-03"' in correction_request.text
    assert '"reason": "not_in_extraction"' in correction_request.text
    assert "sans année ; ne devine jamais une année" in correction_request.text
    assert correction_request.metadata["synthesis_corrective_prompt_version"] == (
        "production-synthesis-corrective-v5-overview"
    )
    assert "VALIDATOR VIOLATIONS: [" in correction_request.text
    assert correction_request.evidence_pack_hash == first_request.evidence_pack_hash
    assert correction_request.external_llm_allowed is first_request.external_llm_allowed
    assert correction_request.sensitivity == first_request.sensitivity
    assert correction_request.routing_hint is first_request.routing_hint
    assert correction_request.metadata["effective_tlp"] == first_request.metadata["effective_tlp"]
    assert (
        correction_request.metadata["external_llm_allowed"]
        == first_request.metadata["external_llm_allowed"]
    )
    assert correction_request.metadata["do_not_submit"] == first_request.metadata["do_not_submit"]
    assert correction_request.web_search is False
    assert correction_request.background is False
    assert correction_request.conversation is None
    assert result.input_hash == first_request.metadata["synthesis_input_hash"]
    assert result.model_run_id == correction_request.run_id
    lineage = world.writer.calls[0]["metadata_extra"]["synthesis_model_run_lineage"]
    assert [item["model_run_id"] for item in lineage] == [
        str(first_request.run_id),
        str(correction_request.run_id),
    ]
    assert [item["raw_output_sha256"] for item in lineage] == [
        gateway.runs[first_request.run_id].raw_output_sha256,
        gateway.runs[correction_request.run_id].raw_output_sha256,
    ]
    assert [item["authorized_input_hash"] for item in lineage] == [
        gateway.runs[first_request.run_id].authorized_input_hash,
        gateway.runs[correction_request.run_id].authorized_input_hash,
    ]
    assert any(
        error["code"] == SynthesisProposalErrorCode.UNKNOWN_DATE.value
        for error in gateway.runs[first_request.run_id].validation_errors or ()
    )

    replay = await world.service.execute(world.run, snapshot, world.artifact)

    assert replay.status is SynthesisExecutionStatus.SUCCEEDED
    assert replay.model_calls == 0
    assert replay.model_run_id == correction_request.run_id
    assert len(gateway.calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("policy_change", ["external_permission", "tlp_red"])
async def test_corrective_turn_rechecks_source_policy_before_submission(policy_change: str):
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = _matched_extraction(
        snapshot,
        make_source(
            source_id,
            events=(make_event(source_id, "The campaign began.", date(2026, 7, 2)),),
        ),
    )
    pack = build_synthesis_evidence_pack(snapshot, extraction)
    event_handle = next(
        str(record["handle"])
        for record in pack.narrative_evidence
        if record["kind"] == EvidenceKind.EVENT.value
    )
    invalid = SynthesisProposalV1.model_validate(
        make_proposal("The campaign began on 2026-07-03.", event_handle)
    )
    document = make_document(subject_id, source_id)

    def responder(request: ModelRequest) -> ModelExecution:
        if policy_change == "external_permission":
            document.external_llm_allowed = False
        else:
            document.tlp = TLP.RED
        return _succeeded(request, invalid)

    gateway = _RecordingGateway(responder)
    world = _service_world(snapshot, extraction, (document,), gateway)

    result = await world.service.execute(world.run, snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.NEEDS_REVIEW
    assert result.error_code == SynthesisStageErrorCode.POLICY_BLOCKED.value
    assert result.model_calls == 1
    assert len(gateway.calls) == 1
    assert world.writer.calls == []
    if policy_change == "external_permission":
        assert result.details["corrective_turn_blocked"] == "external_llm_not_allowed"
    else:
        assert result.details["corrective_turn_blocked"] == "tlp_red"


@pytest.mark.asyncio
async def test_corrective_turn_rechecks_do_not_submit_without_treating_it_as_veto():
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = _matched_extraction(
        snapshot,
        make_source(
            source_id,
            events=(make_event(source_id, "The campaign began.", date(2026, 7, 2)),),
        ),
    )
    pack = build_synthesis_evidence_pack(snapshot, extraction)
    event_handle = next(
        str(record["handle"])
        for record in pack.narrative_evidence
        if record["kind"] == EvidenceKind.EVENT.value
    )
    invalid = SynthesisProposalV1.model_validate(
        make_proposal("The campaign began on 2026-07-03.", event_handle)
    )
    valid = SynthesisProposalV1.model_validate(
        make_proposal("The campaign began on 2026-07-02.", event_handle)
    )
    document = make_document(subject_id, source_id)
    outputs = iter((invalid, valid))

    def responder(request: ModelRequest) -> ModelExecution:
        if not gateway.calls:
            document.do_not_submit = True
        return _succeeded(request, next(outputs))

    gateway = _RecordingGateway(responder)
    world = _service_world(snapshot, extraction, (document,), gateway)

    result = await world.service.execute(world.run, snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.SUCCEEDED
    assert result.model_calls == 2
    assert len(gateway.calls) == 2
    assert gateway.calls[1][0].metadata["do_not_submit"] is False


@pytest.mark.asyncio
async def test_second_grounding_failure_keeps_both_corrective_turn_errors():
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = _matched_extraction(
        snapshot,
        make_source(
            source_id,
            events=(make_event(source_id, "The campaign began.", date(2026, 7, 2)),),
        ),
    )
    pack = build_synthesis_evidence_pack(snapshot, extraction)
    event_handle = next(
        str(record["handle"])
        for record in pack.narrative_evidence
        if record["kind"] == EvidenceKind.EVENT.value
    )
    first_invalid = SynthesisProposalV1.model_validate(
        make_proposal("The campaign began on 2026-07-03.", event_handle)
    )
    second_invalid = SynthesisProposalV1.model_validate(
        make_proposal("The campaign began on 2026-07-04.", event_handle)
    )
    outputs = iter((first_invalid, second_invalid))
    gateway = _RecordingGateway(lambda request: _succeeded(request, next(outputs)))
    world = _service_world(snapshot, extraction, (make_document(subject_id, source_id),), gateway)

    result = await world.service.execute(world.run, snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.NEEDS_REVIEW
    assert result.error_code == SynthesisProposalErrorCode.UNKNOWN_DATE.value
    assert result.model_calls == 2
    assert len(gateway.calls) == 2
    errors = result.details["correction_errors"]
    assert [error["error_code"] for error in errors] == [
        SynthesisProposalErrorCode.UNKNOWN_DATE.value,
        SynthesisProposalErrorCode.UNKNOWN_DATE.value,
    ]
    assert "literal_value=2026-07-03" in errors[0]["reason"]
    assert "literal_value=2026-07-04" in errors[1]["reason"]
    assert errors[0]["model_run_id"] == str(gateway.calls[0][0].run_id)
    assert errors[1]["model_run_id"] == str(gateway.calls[1][0].run_id)
    assert world.writer.calls == []


@pytest.mark.asyncio
async def test_ambiguous_corrective_submission_is_not_resubmitted_on_replay():
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = _matched_extraction(
        snapshot,
        make_source(
            source_id,
            events=(make_event(source_id, "The campaign began.", date(2026, 7, 2)),),
        ),
    )
    pack = build_synthesis_evidence_pack(snapshot, extraction)
    event_handle = next(
        str(record["handle"])
        for record in pack.narrative_evidence
        if record["kind"] == EvidenceKind.EVENT.value
    )
    invalid = SynthesisProposalV1.model_validate(
        make_proposal("The campaign began on 2026-07-03.", event_handle)
    )
    calls = 0

    def responder(request: ModelRequest) -> ModelExecution:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _succeeded(request, invalid)
        run = ModelRun(
            provider=ModelProvider.OPENAI,
            model_role=ModelRole.DRAFTING,
            requested_model="gpt-5",
            prompt_template_id=request.prompt_template_id,
            prompt_template_version=request.prompt_template_version,
            authorized_input_hash=hashlib.sha256(request.text.encode()).hexdigest(),
            evidence_pack_hash=request.evidence_pack_hash,
            parameters={},
            id=request.run_id or uuid4(),
        )
        run.require_review(
            PRODUCTION_RECONCILIATION_ERROR_CODE,
            "submission state is unknown",
            details={"bridge_reason": "active_signal_stalled"},
        )
        return ModelExecution(run=run)

    gateway = _RecordingGateway(responder)
    world = _service_world(snapshot, extraction, (make_document(subject_id, source_id),), gateway)

    first_result = await world.service.execute(world.run, snapshot, world.artifact)
    replay = await world.service.execute(world.run, snapshot, world.artifact)

    assert first_result.status is SynthesisExecutionStatus.NEEDS_REVIEW
    assert first_result.error_code == PRODUCTION_RECONCILIATION_ERROR_CODE
    assert first_result.model_calls == 2
    assert len(gateway.calls) == 2
    assert replay.status is SynthesisExecutionStatus.NEEDS_REVIEW
    assert replay.model_run_id == gateway.calls[1][0].run_id
    assert replay.model_calls == 0
    assert len(gateway.calls) == 2
    assert replay.details["correction_errors"][0]["error_code"] == (
        SynthesisProposalErrorCode.UNKNOWN_DATE.value
    )
    assert replay.details["correction_errors"][1]["error_code"] == (
        PRODUCTION_RECONCILIATION_ERROR_CODE
    )


@pytest.mark.asyncio
async def test_unavailable_source_access_policy_blocks_before_drafting():
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = _matched_extraction(
        snapshot, make_source(source_id, facts=(make_fact(source_id, "FooRAT"),))
    )
    gateway = _RecordingGateway(lambda request: _succeeded(request, None))
    # No archived document exists for the exact extraction source.
    world = _service_world(snapshot, extraction, (), gateway)

    result = await world.service.execute(world.run, snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.BLOCKED
    assert result.error_code == SynthesisStageErrorCode.ACCESS_POLICY_UNAVAILABLE.value
    assert result.model_calls == 0
    assert world.docs.requested == [source_id]
    assert gateway.calls == []
    assert world.writer.calls == []


@pytest.mark.asyncio
async def test_retryable_pre_submission_failure_propagates_without_persisting():
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = _matched_extraction(
        snapshot, make_source(source_id, facts=(make_fact(source_id, "FooRAT"),))
    )
    gateway = _RecordingGateway(_PreSubmissionFailure("the bridge was never reached"))
    world = _service_world(snapshot, extraction, (make_document(subject_id, source_id),), gateway)

    with pytest.raises(_PreSubmissionFailure):
        await world.service.execute(world.run, snapshot, world.artifact)

    assert len(gateway.calls) == 1
    assert world.writer.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["raised", "returned"])
async def test_ambiguous_submission_is_never_resubmitted(outcome: str):
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = _matched_extraction(
        snapshot, make_source(source_id, facts=(make_fact(source_id, "FooRAT"),))
    )
    reconciliation_run_id = uuid4()
    reconciliation_details = {"bridge_reason": "active_signal_stalled"}
    if outcome == "raised":
        gateway: _RecordingGateway = _RecordingGateway(
            ModelSubmissionReconciliationRequiredError(
                details=reconciliation_details, model_run_id=reconciliation_run_id
            )
        )
    else:

        def responder(request: ModelRequest) -> ModelExecution:
            run = ModelRun(
                provider=ModelProvider.OPENAI,
                model_role=ModelRole.DRAFTING,
                requested_model="gpt-5",
                prompt_template_id=request.prompt_template_id,
                prompt_template_version=request.prompt_template_version,
                authorized_input_hash=hashlib.sha256(request.text.encode()).hexdigest(),
                evidence_pack_hash=request.evidence_pack_hash,
                parameters={},
                id=reconciliation_run_id,
            )
            run.require_review(
                PRODUCTION_RECONCILIATION_ERROR_CODE,
                "submission state is unknown",
                details=reconciliation_details,
            )
            return ModelExecution(run=run)

        gateway = _RecordingGateway(responder)
    world = _service_world(snapshot, extraction, (make_document(subject_id, source_id),), gateway)

    result = await world.service.execute(world.run, snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.NEEDS_REVIEW
    assert result.error_code == PRODUCTION_RECONCILIATION_ERROR_CODE
    assert result.error_code == SynthesisStageErrorCode.RECONCILIATION_REQUIRED.value
    assert result.model_run_id == reconciliation_run_id
    assert result.model_calls == 1
    assert result.details["error_code"] == PRODUCTION_RECONCILIATION_ERROR_CODE
    assert result.details["model_run_id"] == str(reconciliation_run_id)
    assert result.details["bridge_reason"] == "active_signal_stalled"
    assert len(gateway.calls) == 1
    assert world.writer.calls == []


def _canonical_synthesis(
    snapshot: ProductionInputSnapshot,
    extraction: ProductionExtractionV1,
    *,
    title: str | None = None,
) -> ProductionSynthesisV1:
    pack = build_synthesis_evidence_pack(snapshot, extraction)
    ref = pack.resolve_handle(str(pack.narrative_evidence[0]["handle"]))
    return ProductionSynthesisV1(
        schema_version=2,
        subject_id=snapshot.subject_id,
        production_input_hash=snapshot.input_hash,
        extraction_hash=canonical_extraction_hash(extraction),
        publication_language=snapshot.publication_language,
        synthesis_policy_version=SYNTHESIS_POLICY_VERSION,
        title=title or snapshot.subject_title,
        lead=(SynthesisParagraphV1(text="FooRAT was identified.", evidence_refs=(ref,)),),
        sections=(),
        timeline=(),
        uncertainties=(),
        warnings=(),
    )


async def _expected_input_hash(
    snapshot: ProductionInputSnapshot,
    extraction: ProductionExtractionV1,
    documents: tuple[SourceDocument, ...],
) -> str:
    """The complete functional synthesis hash the exact-reuse probe must carry."""
    pack = build_synthesis_evidence_pack(snapshot, extraction)
    policy = await build_synthesis_access_policy(
        snapshot, extraction, MemorySourceDocuments(documents)
    )
    return synthesis_input_hash(snapshot, extraction, pack, synthesis_access_policy_hash(policy))


def _pack_ref(evidence_pack: SynthesisEvidencePackV1, *, value: str) -> ExtractionEvidenceRefV1:
    """Resolve the canonical evidence ref of one projected evidence value."""
    records = (*evidence_pack.narrative_evidence, *evidence_pack.technical_evidence)
    for record in records:
        if record.get("value") == value:
            return evidence_pack.resolve_handle(str(record["handle"]))
    raise AssertionError(f"No projected evidence carries the value {value!r}")


def _pack_handle(evidence_pack: SynthesisEvidencePackV1, *, value: str) -> str:
    """The temporary prompt handle of one projected evidence value."""
    handle = evidence_pack.handle_for(_pack_ref(evidence_pack, value=value))
    assert handle is not None
    return handle


def _prior_synthesis(
    snapshot: ProductionInputSnapshot,
    extraction: ProductionExtractionV1,
    *,
    production_input_hash: str,
    paragraphs: tuple[SynthesisParagraphV1, ...],
) -> ProductionSynthesisV1:
    return ProductionSynthesisV1(
        schema_version=2,
        subject_id=snapshot.subject_id,
        production_input_hash=production_input_hash,
        extraction_hash=canonical_extraction_hash(extraction),
        publication_language=snapshot.publication_language,
        synthesis_policy_version=SYNTHESIS_POLICY_VERSION,
        title=snapshot.subject_title,
        lead=paragraphs,
        sections=(),
        timeline=(),
        uncertainties=(),
        warnings=(),
    )


def _prior_artifacts(
    *,
    subject_id: UUID,
    previous_run_id: UUID,
    synthesis_blob_id: UUID,
    extraction_blob_id: UUID,
    artifact_input_hash: str = "c" * 64,
    created_at: datetime | None = None,
) -> tuple[ProductionArtifact, ...]:
    """One prior run's canonical synthesis and its associated extraction."""
    kwargs = {} if created_at is None else {"created_at": created_at}
    return (
        ProductionArtifact(
            production_run_id=previous_run_id,
            subject_id=subject_id,
            stage=ProductionArtifactStage.SYNTHESIS,
            version=1,
            input_hash=artifact_input_hash,
            canonical_blob_id=synthesis_blob_id,
            model_run_id=uuid4(),
            **kwargs,
        ),
        ProductionArtifact(
            production_run_id=previous_run_id,
            subject_id=subject_id,
            stage=ProductionArtifactStage.EXTRACTION,
            version=1,
            input_hash="e" * 64,
            canonical_blob_id=extraction_blob_id,
            **kwargs,
        ),
    )


@pytest.mark.asyncio
async def test_exact_canonical_reuse_avoids_the_model_call():
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = _matched_extraction(
        snapshot, make_source(source_id, facts=(make_fact(source_id, "FooRAT"),))
    )
    document = make_document(subject_id, source_id)
    expected_input_hash = await _expected_input_hash(snapshot, extraction, (document,))
    canonical_blob_id = uuid4()
    previous = _canonical_synthesis(snapshot, extraction)
    reuse_artifact = ProductionArtifact(
        production_run_id=uuid4(),
        subject_id=subject_id,
        stage=ProductionArtifactStage.SYNTHESIS,
        version=2,
        input_hash=expected_input_hash,
        canonical_blob_id=canonical_blob_id,
        model_run_id=uuid4(),
        reused_from_artifact_id=uuid4(),
    )
    reuse = _ReuseStub(ProductionArtifactReuseResult(artifact=reuse_artifact, reused=True))
    gateway = _RecordingGateway(lambda request: _succeeded(request, None))
    world = _service_world(
        snapshot,
        extraction,
        (document,),
        gateway,
        reuse=reuse,
        extra_payloads={canonical_blob_id: production_synthesis_to_json(previous)},
    )

    result = await world.service.execute(world.run, snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.REUSED
    assert result.mode is SynthesisMode.REUSE_EXACT
    assert result.model_calls == 0
    assert result.artifact_id == reuse_artifact.id
    assert result.model_run_id == reuse_artifact.model_run_id
    assert result.input_hash == expected_input_hash
    assert result.extraction_hash == canonical_extraction_hash(extraction)
    assert reuse.calls[0]["stage"] is ProductionArtifactStage.SYNTHESIS
    assert reuse.calls[0]["input_hash"] == result.input_hash
    assert result.details["reused"] is True
    assert result.details["reused_from_artifact_id"] == str(reuse_artifact.reused_from_artifact_id)
    assert gateway.calls == []
    assert world.writer.calls == []


@pytest.mark.asyncio
async def test_reuse_candidate_with_wrong_lineage_needs_review_without_drafting():
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = _matched_extraction(
        snapshot, make_source(source_id, facts=(make_fact(source_id, "FooRAT"),))
    )
    document = make_document(subject_id, source_id)
    expected_input_hash = await _expected_input_hash(snapshot, extraction, (document,))
    canonical_blob_id = uuid4()
    stale = replace(
        _canonical_synthesis(snapshot, extraction),
        extraction_hash="f" * 64,
    )
    reuse_artifact = ProductionArtifact(
        production_run_id=uuid4(),
        subject_id=subject_id,
        stage=ProductionArtifactStage.SYNTHESIS,
        version=2,
        input_hash=expected_input_hash,
        canonical_blob_id=canonical_blob_id,
        model_run_id=uuid4(),
    )
    reuse = _ReuseStub(ProductionArtifactReuseResult(artifact=reuse_artifact, reused=False))
    gateway = _RecordingGateway(lambda request: _succeeded(request, None))
    world = _service_world(
        snapshot,
        extraction,
        (document,),
        gateway,
        reuse=reuse,
        extra_payloads={canonical_blob_id: production_synthesis_to_json(stale)},
    )

    result = await world.service.execute(world.run, snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.NEEDS_REVIEW
    assert result.error_code == SynthesisStageErrorCode.REUSE_INVALID.value
    assert result.model_calls == 0
    assert gateway.calls == []
    assert world.writer.calls == []


@pytest.mark.asyncio
async def test_same_run_exact_reuse_uses_the_current_artifact_without_cloning():
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = _matched_extraction(
        snapshot, make_source(source_id, facts=(make_fact(source_id, "FooRAT"),))
    )
    document = make_document(subject_id, source_id)
    expected_input_hash = await _expected_input_hash(snapshot, extraction, (document,))
    canonical_blob_id = uuid4()
    previous = _canonical_synthesis(snapshot, extraction)
    current = ProductionArtifact(
        production_run_id=snapshot.production_run_id,
        subject_id=subject_id,
        stage=ProductionArtifactStage.SYNTHESIS,
        version=1,
        input_hash=expected_input_hash,
        canonical_blob_id=canonical_blob_id,
        model_run_id=uuid4(),
    )
    reuse = _ReuseStub(ProductionArtifactReuseResult(artifact=current, reused=False))
    gateway = _RecordingGateway(lambda request: _succeeded(request, None))
    world = _service_world(
        snapshot,
        extraction,
        (document,),
        gateway,
        reuse=reuse,
        extra_payloads={canonical_blob_id: production_synthesis_to_json(previous)},
    )

    result = await world.service.execute(world.run, snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.REUSED
    assert result.mode is SynthesisMode.REUSE_EXACT
    assert result.model_calls == 0
    assert result.artifact_id == current.id
    assert result.model_run_id == current.model_run_id
    assert result.input_hash == expected_input_hash
    assert result.details["reused"] is False
    assert result.details["reused_from_artifact_id"] is None
    assert reuse.calls[0]["input_hash"] == expected_input_hash
    assert gateway.calls == []
    assert world.writer.calls == []


@pytest.mark.asyncio
async def test_rendered_only_legacy_candidate_is_refused_as_canonical_reuse():
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    extraction = _matched_extraction(
        snapshot, make_source(source_id, facts=(make_fact(source_id, "FooRAT"),))
    )
    document = make_document(subject_id, source_id)
    expected_input_hash = await _expected_input_hash(snapshot, extraction, (document,))
    rendered_blob_id = uuid4()
    legacy = ProductionArtifact(
        production_run_id=uuid4(),
        subject_id=subject_id,
        stage=ProductionArtifactStage.SYNTHESIS,
        version=1,
        input_hash=expected_input_hash,
        rendered_blob_id=rendered_blob_id,
        model_run_id=uuid4(),
    )
    reuse = _ReuseStub(ProductionArtifactReuseResult(artifact=legacy, reused=False))
    gateway = _RecordingGateway(lambda request: _succeeded(request, None))
    world = _service_world(snapshot, extraction, (document,), gateway, reuse=reuse)

    result = await world.service.execute(world.run, snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.NEEDS_REVIEW
    assert result.error_code == SynthesisStageErrorCode.REUSE_INVALID.value
    assert result.model_calls == 0
    assert gateway.calls == []
    assert world.writer.calls == []
    assert rendered_blob_id not in world.store.json_reads


@pytest.mark.asyncio
async def test_revision_ignores_legacy_and_malformed_candidates_and_drafts_fresh():
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    source = make_source(source_id, facts=(make_fact(source_id, "FooRAT"),))
    extraction = _matched_extraction(snapshot, source)
    pack = build_synthesis_evidence_pack(snapshot, extraction)
    handle = str(pack.narrative_evidence[0]["handle"])
    proposal = SynthesisProposalV1.model_validate(
        make_proposal("FooRAT was identified in the report.", handle)
    )
    gateway = _RecordingGateway(lambda request: _succeeded(request, proposal))
    previous_run_id = uuid4()
    legacy = ProductionArtifact(
        production_run_id=previous_run_id,
        subject_id=subject_id,
        stage=ProductionArtifactStage.SYNTHESIS,
        version=2,
        input_hash="c" * 64,
        rendered_blob_id=uuid4(),
        model_run_id=uuid4(),
    )
    malformed_blob_id = uuid4()
    malformed = ProductionArtifact(
        production_run_id=previous_run_id,
        subject_id=subject_id,
        stage=ProductionArtifactStage.SYNTHESIS,
        version=1,
        input_hash="d" * 64,
        canonical_blob_id=malformed_blob_id,
        model_run_id=uuid4(),
    )
    world = _service_world(
        snapshot,
        extraction,
        (make_document(subject_id, source_id),),
        gateway,
        artifacts=(legacy, malformed),
        extra_payloads={malformed_blob_id: {"not": "a synthesis"}},
    )

    result = await world.service.execute(world.run, snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.SUCCEEDED
    assert result.mode is SynthesisMode.FRESH
    assert result.model_calls == 1
    assert len(gateway.calls) == 1
    assert world.writer.calls[0]["mode"] is SynthesisMode.FRESH
    assert world.store.json_reads == [world.artifact.canonical_blob_id, malformed_blob_id]


@pytest.mark.asyncio
async def test_revision_sends_previous_document_and_exact_delta_without_leaking_ids():
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    value_a, value_b, value_c, value_d = "FooRAT", "BarRAT", "CVE-2026-1234", "QuxLoader"
    previous_extraction = make_extraction(
        subject_id,
        (
            make_source(
                source_id,
                facts=(
                    make_fact(source_id, value_a),
                    make_fact(source_id, value_b),
                    make_fact(source_id, value_c),
                ),
            ),
        ),
    )
    current_extraction = _matched_extraction(
        snapshot,
        make_source(
            source_id,
            facts=(
                make_fact(source_id, value_a),
                make_fact(source_id, value_c),
                make_fact(source_id, value_d),
            ),
        ),
    )
    previous_pack = build_synthesis_evidence_pack(snapshot, previous_extraction)
    current_pack = build_synthesis_evidence_pack(snapshot, current_extraction)
    previous_synthesis = _prior_synthesis(
        snapshot,
        previous_extraction,
        production_input_hash="f" * 64,
        paragraphs=(
            SynthesisParagraphV1(
                text="FooRAT was observed.",
                evidence_refs=(
                    _pack_ref(previous_pack, value=value_a),
                    _pack_ref(previous_pack, value=value_c),
                ),
            ),
            SynthesisParagraphV1(
                text="BarRAT was also observed.",
                evidence_refs=(_pack_ref(previous_pack, value=value_b),),
            ),
        ),
    )
    synthesis_blob_id, extraction_blob_id = uuid4(), uuid4()
    previous_run_id = uuid4()
    reuse = _ReuseStub(None)
    gateway = _RecordingGateway(
        lambda request: _succeeded(
            request,
            SynthesisProposalV1.model_validate(
                make_proposal("FooRAT was observed.", _pack_handle(current_pack, value=value_a))
            ),
        )
    )
    world = _service_world(
        snapshot,
        current_extraction,
        (make_document(subject_id, source_id),),
        gateway,
        reuse=reuse,
        artifacts=_prior_artifacts(
            subject_id=subject_id,
            previous_run_id=previous_run_id,
            synthesis_blob_id=synthesis_blob_id,
            extraction_blob_id=extraction_blob_id,
        ),
        extra_payloads={
            synthesis_blob_id: production_synthesis_to_json(previous_synthesis),
            extraction_blob_id: production_extraction_to_json(previous_extraction),
        },
    )
    expected_input_hash = await _expected_input_hash(
        snapshot, current_extraction, (make_document(subject_id, source_id),)
    )

    result = await world.service.execute(world.run, snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.SUCCEEDED
    assert result.mode is SynthesisMode.REVISE_PREVIOUS
    assert result.model_calls == 1
    assert result.details["previous_synthesis_artifact_id"] == str(world.artifacts.artifacts[0].id)
    assert result.details["added_evidence_count"] == 1
    assert result.details["removed_evidence_count"] == 1
    assert result.details["unchanged_evidence_count"] == 2
    assert reuse.calls[0]["stage"] is ProductionArtifactStage.SYNTHESIS
    assert reuse.calls[0]["input_hash"] == expected_input_hash

    request, _schema = gateway.calls[0]
    assert request.metadata["synthesis_mode"] == SynthesisMode.REVISE_PREVIOUS.value
    assert request.metadata["synthesis_input_hash"] == expected_input_hash
    assert request.run_id == synthesis_model_run_id(
        world.run,
        request.metadata["synthesis_invocation_hash"],
        SynthesisMode.REVISE_PREVIOUS,
    )
    assert "@@PREVIOUS SYNTHESIS: NON-AUTHORITATIVE@@" in request.text
    assert "FooRAT was observed." in request.text
    assert "BarRAT was also observed." in request.text
    assert "CURRENT HANDLES:" in request.text
    assert "UNSUPPORTED EVIDENCE COUNT: 1" in request.text
    assert "ADDED COUNT: 1" in request.text
    assert "UNCHANGED COUNT: 2" in request.text
    assert "REMOVED COUNT: 1" in request.text
    assert "REMOVED KINDS: fact" in request.text
    assert current_pack.handle_for(_pack_ref(current_pack, value=value_d)) in request.text
    assert current_pack.handle_for(_pack_ref(current_pack, value=value_a)) in request.text
    assert str(source_id) not in request.text
    assert str(previous_run_id) not in request.text

    stored = world.writer.calls[0]
    assert stored["mode"] is SynthesisMode.REVISE_PREVIOUS
    synthesis = stored["synthesis"]
    assert isinstance(synthesis, ProductionSynthesisV1)
    removed_ref = _pack_ref(previous_pack, value=value_b)
    cited_refs = {ref for paragraph in synthesis.lead for ref in paragraph.evidence_refs}
    cited_refs.update(
        ref
        for section in synthesis.sections
        for paragraph in section.paragraphs
        for ref in paragraph.evidence_refs
    )
    assert removed_ref not in cited_refs
    assert [paragraph.text for paragraph in synthesis.lead] == ["FooRAT was observed."]
    assert all("BarRAT" not in paragraph.text for paragraph in synthesis.lead)


@pytest.mark.asyncio
async def test_revision_output_replaying_a_removed_evidence_handle_is_rejected():
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    previous_extraction = make_extraction(
        subject_id,
        (
            make_source(
                source_id,
                facts=(make_fact(source_id, "FooRAT"), make_fact(source_id, "BarRAT")),
            ),
        ),
    )
    current_extraction = _matched_extraction(
        snapshot, make_source(source_id, facts=(make_fact(source_id, "FooRAT"),))
    )
    previous_pack = build_synthesis_evidence_pack(snapshot, previous_extraction)
    current_pack = build_synthesis_evidence_pack(snapshot, current_extraction)
    previous_handles = {str(record["handle"]) for record in previous_pack.narrative_evidence}
    current_handles = {str(record["handle"]) for record in current_pack.narrative_evidence}
    removed_handle = sorted(previous_handles - current_handles)
    assert len(removed_handle) == 1
    previous_synthesis = _prior_synthesis(
        snapshot,
        previous_extraction,
        production_input_hash="f" * 64,
        paragraphs=(
            SynthesisParagraphV1(
                text="BarRAT was also observed.",
                evidence_refs=(_pack_ref(previous_pack, value="BarRAT"),),
            ),
        ),
    )
    synthesis_blob_id, extraction_blob_id = uuid4(), uuid4()
    gateway = _RecordingGateway(
        lambda request: _succeeded(
            request,
            SynthesisProposalV1.model_validate(
                make_proposal("BarRAT was also observed.", removed_handle[0])
            ),
        )
    )
    world = _service_world(
        snapshot,
        current_extraction,
        (make_document(subject_id, source_id),),
        gateway,
        reuse=_ReuseStub(None),
        artifacts=_prior_artifacts(
            subject_id=subject_id,
            previous_run_id=uuid4(),
            synthesis_blob_id=synthesis_blob_id,
            extraction_blob_id=extraction_blob_id,
        ),
        extra_payloads={
            synthesis_blob_id: production_synthesis_to_json(previous_synthesis),
            extraction_blob_id: production_extraction_to_json(previous_extraction),
        },
    )

    result = await world.service.execute(world.run, snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.NEEDS_REVIEW
    assert result.mode is SynthesisMode.REVISE_PREVIOUS
    assert result.error_code == SynthesisProposalErrorCode.UNKNOWN_EVIDENCE.value
    assert result.error_code == "synthesis_unknown_evidence"
    assert result.model_calls == 2
    assert len(gateway.calls) == 2
    assert result.details["correction_errors"][0]["error_code"] == (
        SynthesisProposalErrorCode.UNKNOWN_EVIDENCE.value
    )
    assert result.details["correction_errors"][1]["error_code"] == (
        SynthesisProposalErrorCode.UNKNOWN_EVIDENCE.value
    )
    assert world.writer.calls == []


@pytest.mark.asyncio
async def test_language_mismatched_prior_cannot_be_accepted_as_exact_reuse():
    subject_id, source_id = uuid4(), uuid4()
    previous_snapshot = make_snapshot(subject_id)
    snapshot = replace(
        previous_snapshot, publication_language="en", input_hash="", reuse_basis_hash=""
    )
    assert snapshot.input_hash != previous_snapshot.input_hash
    document = make_document(subject_id, source_id)
    extraction = _matched_extraction(
        snapshot, make_source(source_id, facts=(make_fact(source_id, "FooRAT"),))
    )
    expected_input_hash = await _expected_input_hash(snapshot, extraction, (document,))
    canonical_blob_id = uuid4()
    previous = ProductionSynthesisV1(
        schema_version=2,
        subject_id=subject_id,
        production_input_hash=snapshot.input_hash,
        extraction_hash=canonical_extraction_hash(extraction),
        publication_language="fr",
        synthesis_policy_version=SYNTHESIS_POLICY_VERSION,
        title=snapshot.subject_title,
        lead=(
            SynthesisParagraphV1(
                text="FooRAT was identified.",
                evidence_refs=(
                    _pack_ref(build_synthesis_evidence_pack(snapshot, extraction), value="FooRAT"),
                ),
            ),
        ),
        sections=(),
        timeline=(),
        uncertainties=(),
        warnings=(),
    )
    assert previous.publication_language == "fr"
    candidate = ProductionArtifact(
        production_run_id=uuid4(),
        subject_id=subject_id,
        stage=ProductionArtifactStage.SYNTHESIS,
        version=1,
        input_hash=expected_input_hash,
        canonical_blob_id=canonical_blob_id,
        model_run_id=uuid4(),
    )
    gateway = _RecordingGateway(lambda request: _succeeded(request, None))
    world = _service_world(
        snapshot,
        extraction,
        (document,),
        gateway,
        reuse=_ReuseStub(ProductionArtifactReuseResult(artifact=candidate, reused=False)),
        extra_payloads={canonical_blob_id: production_synthesis_to_json(previous)},
    )

    result = await world.service.execute(world.run, snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.NEEDS_REVIEW
    assert result.error_code == SynthesisStageErrorCode.REUSE_INVALID.value
    assert result.model_calls == 0
    assert gateway.calls == []
    assert world.writer.calls == []


@pytest.mark.asyncio
async def test_revision_retry_reuses_the_same_model_run_identity():
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    previous_extraction = make_extraction(
        subject_id, (make_source(source_id, facts=(make_fact(source_id, "FooRAT"),)),)
    )
    current_extraction = _matched_extraction(
        snapshot,
        make_source(
            source_id, facts=(make_fact(source_id, "FooRAT"), make_fact(source_id, "QuxLoader"))
        ),
    )
    previous_synthesis = _prior_synthesis(
        snapshot,
        previous_extraction,
        production_input_hash="f" * 64,
        paragraphs=(
            SynthesisParagraphV1(
                text="FooRAT was observed.",
                evidence_refs=(
                    _pack_ref(
                        build_synthesis_evidence_pack(snapshot, previous_extraction),
                        value="FooRAT",
                    ),
                ),
            ),
        ),
    )
    synthesis_blob_id, extraction_blob_id = uuid4(), uuid4()
    gateway = _RecordingGateway(_PreSubmissionFailure("the bridge was never reached"))
    world = _service_world(
        snapshot,
        current_extraction,
        (make_document(subject_id, source_id),),
        gateway,
        reuse=_ReuseStub(None),
        artifacts=_prior_artifacts(
            subject_id=subject_id,
            previous_run_id=uuid4(),
            synthesis_blob_id=synthesis_blob_id,
            extraction_blob_id=extraction_blob_id,
        ),
        extra_payloads={
            synthesis_blob_id: production_synthesis_to_json(previous_synthesis),
            extraction_blob_id: production_extraction_to_json(previous_extraction),
        },
    )

    for _attempt in range(2):
        with pytest.raises(_PreSubmissionFailure):
            await world.service.execute(world.run, snapshot, world.artifact)

    assert len(gateway.calls) == 2
    first_request = gateway.calls[0][0]
    second_request = gateway.calls[1][0]
    assert first_request.metadata["synthesis_mode"] == SynthesisMode.REVISE_PREVIOUS.value
    assert first_request.run_id == second_request.run_id
    assert first_request.run_id == synthesis_model_run_id(
        world.run,
        first_request.metadata["synthesis_invocation_hash"],
        SynthesisMode.REVISE_PREVIOUS,
    )
    assert world.writer.calls == []


@pytest.mark.asyncio
async def test_revision_never_merges_previous_paragraphs_into_the_new_document():
    subject_id, source_id = uuid4(), uuid4()
    snapshot = make_snapshot(subject_id)
    previous_extraction = make_extraction(
        subject_id,
        (
            make_source(
                source_id,
                facts=(make_fact(source_id, "FooRAT"), make_fact(source_id, "BarRAT")),
            ),
        ),
    )
    current_extraction = _matched_extraction(
        snapshot,
        make_source(
            source_id, facts=(make_fact(source_id, "FooRAT"), make_fact(source_id, "QuxLoader"))
        ),
    )
    previous_pack = build_synthesis_evidence_pack(snapshot, previous_extraction)
    current_pack = build_synthesis_evidence_pack(snapshot, current_extraction)
    previous_synthesis = _prior_synthesis(
        snapshot,
        previous_extraction,
        production_input_hash="f" * 64,
        paragraphs=(
            SynthesisParagraphV1(
                text="FooRAT was observed.",
                evidence_refs=(_pack_ref(previous_pack, value="FooRAT"),),
            ),
            SynthesisParagraphV1(
                text="BarRAT was also observed.",
                evidence_refs=(_pack_ref(previous_pack, value="BarRAT"),),
            ),
        ),
    )
    synthesis_blob_id, extraction_blob_id = uuid4(), uuid4()
    proposal = SynthesisProposalV1.model_validate(
        make_proposal("QuxLoader was observed.", _pack_handle(current_pack, value="QuxLoader"))
    )
    gateway = _RecordingGateway(lambda request: _succeeded(request, proposal))
    world = _service_world(
        snapshot,
        current_extraction,
        (make_document(subject_id, source_id),),
        gateway,
        reuse=_ReuseStub(None),
        artifacts=_prior_artifacts(
            subject_id=subject_id,
            previous_run_id=uuid4(),
            synthesis_blob_id=synthesis_blob_id,
            extraction_blob_id=extraction_blob_id,
        ),
        extra_payloads={
            synthesis_blob_id: production_synthesis_to_json(previous_synthesis),
            extraction_blob_id: production_extraction_to_json(previous_extraction),
        },
    )

    result = await world.service.execute(world.run, snapshot, world.artifact)

    assert result.status is SynthesisExecutionStatus.SUCCEEDED
    synthesis = world.writer.calls[0]["synthesis"]
    assert isinstance(synthesis, ProductionSynthesisV1)
    texts = [paragraph.text for paragraph in synthesis.lead]
    texts.extend(
        paragraph.text for section in synthesis.sections for paragraph in section.paragraphs
    )
    assert texts[0] == "QuxLoader was observed."
    assert texts[1:4] == [
        "Victimologie : QuxLoader was observed.",
        "Arsenal : QuxLoader was observed.",
        "Objectif principal : QuxLoader was observed.",
    ]
    assert len(texts) > 2
    assert "FooRAT was observed." not in texts
    assert "BarRAT was also observed." not in texts


@pytest.mark.parametrize(
    ("wording", "expected"),
    [
        ("second half of 2024", date(2024, 7, 1)),
        ("S2 2024", date(2024, 7, 1)),
        ("H1 2025", date(2025, 1, 1)),
        ("premier semestre 2025", date(2025, 1, 1)),
        ("summer 2025", date(2025, 6, 1)),
        ("été 2025", date(2025, 6, 1)),
        ("spring 2024", date(2024, 3, 1)),
        ("the same year", None),
    ],
)
def test_timeline_resolves_half_year_and_season_wording(
    wording: str, expected: date | None
) -> None:
    assert resolve_timeline_date_text(wording) == expected


def _targeted_revision_fixture() -> tuple[
    SimpleNamespace,
    ProductionSynthesisV1,
    SynthesisEvidencePackV1,
    str,
]:
    world = _fresh_setup()
    evidence_pack = build_synthesis_evidence_pack(world.snapshot, world.extraction)
    handle = next(
        str(item["handle"])
        for item in evidence_pack.narrative_evidence
        if item.get("kind") == EvidenceKind.FACT.value
    )
    ref = evidence_pack.resolve_handle(handle)
    sections = tuple(
        SynthesisSectionV1(
            kind=SynthesisSectionKind.OVERVIEW,
            heading="",
            paragraphs=(
                SynthesisParagraphV1(
                    text=f"The report records FooRAT in paragraph {index}.",
                    evidence_refs=(ref,),
                ),
            ),
        )
        for index in (1, 2, 3)
    )
    synthesis = ProductionSynthesisV1(
        schema_version=PRODUCTION_SYNTHESIS_SCHEMA_VERSION,
        subject_id=world.snapshot.subject_id,
        production_input_hash=world.snapshot.input_hash,
        extraction_hash=canonical_extraction_hash(world.extraction),
        publication_language=world.snapshot.publication_language,
        synthesis_policy_version=SYNTHESIS_POLICY_VERSION,
        title=(
            f"[{synthesis_module._editorial_title_group(world.snapshot, world.extraction)}] "
            "FooRAT activity"
        ),
        lead=(
            SynthesisParagraphV1(text="FooRAT was identified in the report.", evidence_refs=(ref,)),
        ),
        sections=sections,
        timeline=build_synthesis_timeline(world.extraction),
        uncertainties=build_synthesis_uncertainties(world.extraction),
        warnings=(),
    )
    return world, synthesis, evidence_pack, handle


def _apply_targeted_title_revision(
    world: SimpleNamespace,
    base: ProductionSynthesisV1,
    evidence_pack: SynthesisEvidencePackV1,
    title: str,
    *,
    snapshot: ProductionInputSnapshot | None = None,
) -> tuple[ProductionSynthesisV1, dict[str, Any]]:
    snapshot = snapshot or world.snapshot
    if base.production_input_hash != snapshot.input_hash:
        base = replace(base, production_input_hash=snapshot.input_hash)
    payload = production_synthesis_to_json(base)
    target = TargetedEditorialRevisionTarget(kind=TargetedEditorialRevisionTargetKind.TITLE)
    operation = TargetedEditorialRevisionOperation.REWRITE_TITLE
    patch = _targeted_wire_patch(
        payload,
        target,
        operation,
        f"@@TITLE@@\n{title}\n@@END TITLE@@",
    )
    revised, revised_payload, _ = synthesis_revision_module._apply_wire_patch(
        base_synthesis=base,
        base_payload=payload,
        target=target,
        operation=operation,
        patch=patch,
        evidence_pack=evidence_pack,
        extraction=world.extraction,
        snapshot=snapshot,
    )
    return revised, revised_payload


def _snapshot_with_anthropic_publisher(
    snapshot: ProductionInputSnapshot,
    *,
    actor_or_campaign: str = "GTG-30004",
    subject_title: str = "GTG-30004 Automatise le profilage OSINT",
) -> ProductionInputSnapshot:
    core_sources = tuple(replace(source, publisher="Anthropic") for source in snapshot.core_sources)
    if not core_sources:
        core_sources = (
            ProductionInputSource(
                discovery_candidate_id=snapshot.member_candidate_ids[0],
                source_candidate_id=uuid4(),
                canonical_url="https://anthropic.com/research/gtg-30004",
                role=SourceRole.PRIMARY,
                title="GTG-30004 report",
                publisher="Anthropic",
                published_at=None,
                tlp=snapshot.subject_tlp,
                sensitivity="public",
                external_llm_allowed=True,
            ),
        )
    return replace(
        snapshot,
        subject_title=subject_title,
        actor_or_campaign=actor_or_campaign,
        input_hash="",
        reuse_basis_hash="",
        core_sources=core_sources,
    )


def test_targeted_title_revision_accepts_anchored_campaign_with_anthropic_publisher() -> None:
    world, base, evidence_pack, _ = _targeted_revision_fixture()
    snapshot = _snapshot_with_anthropic_publisher(world.snapshot)
    source = world.extraction.sources[0]
    extraction = replace(
        world.extraction,
        sources=(
            replace(
                source,
                facts=(
                    *source.facts,
                    ExtractionFactV1(
                        category="tools",
                        value="NanoDump",
                        attack_id=None,
                        context="NanoDump is the documented dump utility.",
                        evidence_quote="The report documents NanoDump.",
                        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
                        source_document_ids=(source.source_document_id,),
                    ),
                ),
            ),
        ),
    )
    world = SimpleNamespace(**vars(world))
    world.extraction = extraction
    base = replace(
        base,
        title="[Anthropic] GTG-30004 Automatise le profilage OSINT",
        production_input_hash=snapshot.input_hash,
        extraction_hash=synthesis_module.canonical_extraction_hash(extraction),
    )
    title = "[GTG-30004] Automatise le profilage OSINT et obfusque un dérivé de NanoDump"

    revised, revised_payload = _apply_targeted_title_revision(
        world, base, evidence_pack, title, snapshot=snapshot
    )

    assert revised.title == title
    assert revised_payload["title"] == title


def test_targeted_title_revision_normalizes_case_nfkc_and_documented_aliases() -> None:
    world, base, evidence_pack, _ = _targeted_revision_fixture()
    snapshot = _snapshot_with_anthropic_publisher(
        world.snapshot,
        actor_or_campaign="GTG-30004 / APT28",
    )
    base = replace(base, production_input_hash=snapshot.input_hash)
    title = "[\uff27\uff34\uff27-30004 / apt28] Updated campaign activity"

    revised, _ = _apply_targeted_title_revision(
        world, base, evidence_pack, title, snapshot=snapshot
    )

    assert revised.title == title


def test_targeted_title_revision_anchors_names_documented_in_extraction() -> None:
    world, base, evidence_pack, _ = _targeted_revision_fixture()
    snapshot = replace(
        world.snapshot,
        subject_title="Network intrusion activity",
        actor_or_campaign="",
        input_hash="",
        reuse_basis_hash="",
    )
    source = world.extraction.sources[0]
    actor_fact = ExtractionFactV1(
        category="actors",
        value="GTG-30004",
        attack_id=None,
        context="The report identifies GTG-30004 as the campaign.",
        evidence_quote="GTG-30004 conducted the campaign.",
        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
        source_document_ids=(source.source_document_id,),
    )
    extraction = replace(
        world.extraction,
        sources=(replace(source, facts=(*source.facts, actor_fact)),),
    )
    actor_world = SimpleNamespace(**vars(world))
    actor_world.extraction = extraction
    base = replace(
        base,
        production_input_hash=snapshot.input_hash,
        extraction_hash=synthesis_module.canonical_extraction_hash(extraction),
    )

    revised, _ = _apply_targeted_title_revision(
        actor_world,
        base,
        evidence_pack,
        "[GTG-30004] Updated campaign activity",
        snapshot=snapshot,
    )

    assert revised.title == "[GTG-30004] Updated campaign activity"


def test_targeted_title_revision_rejects_publisher_when_actor_is_anchored() -> None:
    world, base, evidence_pack, _ = _targeted_revision_fixture()
    snapshot = _snapshot_with_anthropic_publisher(world.snapshot)
    base = replace(base, production_input_hash=snapshot.input_hash)

    with pytest.raises(synthesis_revision_module.TargetedSynthesisRevisionValidationError) as error:
        _apply_targeted_title_revision(
            world,
            base,
            evidence_pack,
            "[Anthropic] Revised FooRAT activity",
            snapshot=snapshot,
        )

    assert error.value.reason_code == "synthesis_title_publisher_as_actor"


def test_targeted_title_revision_rejects_unanchored_group() -> None:
    world, base, evidence_pack, _ = _targeted_revision_fixture()

    with pytest.raises(synthesis_revision_module.TargetedSynthesisRevisionValidationError) as error:
        _apply_targeted_title_revision(
            world, base, evidence_pack, "[InventedCluster] Revised FooRAT activity"
        )

    assert error.value.reason_code == "synthesis_title_actor_ungrounded"


def test_targeted_title_revision_accepts_publisher_fallback_without_actor() -> None:
    world, base, evidence_pack, _ = _targeted_revision_fixture()
    snapshot = replace(
        world.snapshot,
        subject_title="Network intrusion activity",
        actor_or_campaign="",
        input_hash="",
        reuse_basis_hash="",
    )
    publisher = synthesis_module._editorial_title_group(world.snapshot, world.extraction)
    title = f"[{publisher}] Revised FooRAT activity"

    revised, _ = _apply_targeted_title_revision(
        world, base, evidence_pack, title, snapshot=snapshot
    )

    assert revised.title == title


def test_targeted_title_revision_rejects_invalid_title() -> None:
    world, base, evidence_pack, _ = _targeted_revision_fixture()

    with pytest.raises(synthesis_revision_module.TargetedSynthesisRevisionValidationError) as error:
        _apply_targeted_title_revision(world, base, evidence_pack, "A title without a group")

    assert error.value.reason_code == "synthesis_title_invalid"


def test_extraction_hash_recognizes_legacy_payload_without_optional_scope() -> None:
    world = _fresh_setup()
    payload = production_extraction_to_json(world.extraction)
    for source in payload["sources"]:
        source.pop("scope")
        assert "acquisition_method" in source
    legacy_extraction = production_extraction_from_json(payload)
    historical_payload = {
        **payload,
        "sources": [
            {key: value for key, value in source.items() if key != "acquisition_method"}
            for source in payload["sources"]
        ],
    }
    legacy_hash = hashlib.sha256(
        json.dumps(
            historical_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()

    assert all(
        source["scope"] is None and source["acquisition_method"] == "direct_http"
        for source in production_extraction_to_json(legacy_extraction)["sources"]
    )
    assert production_extraction_hashes(legacy_extraction)[0] == canonical_extraction_hash(
        legacy_extraction
    )
    assert legacy_hash in production_extraction_hashes(legacy_extraction)
    assert is_production_extraction_hash(legacy_extraction, legacy_hash)


def _targeted_wire_patch(
    payload: dict[str, object],
    target: TargetedEditorialRevisionTarget,
    operation: TargetedEditorialRevisionOperation,
    after: str,
) -> synthesis_revision_module._WirePatch:
    resolved = synthesis_revision_module._resolve_target(payload, target, operation)
    return synthesis_revision_module._WirePatch(
        target=resolved.path,
        action=operation,
        base_artifact_hash=synthesis_revision_module._sha256(payload),
        before_hash=resolved.before_hash,
        after=after,
        rationale="The requested wording is supported by the admitted report.",
    )


def _targeted_article_revision_fixture() -> tuple[
    SimpleNamespace,
    ProductionSynthesisV1,
    SynthesisEvidencePackV1,
    str,
]:
    world, base, evidence_pack, handle = _targeted_revision_fixture()
    ref = evidence_pack.resolve_handle(handle)
    overview = SynthesisSectionV1(
        kind=SynthesisSectionKind.OVERVIEW,
        heading="Vue d'ensemble",
        paragraphs=(
            SynthesisParagraphV1(
                text="Victimologie : le rapport décrit FooRAT.", evidence_refs=(ref,)
            ),
            SynthesisParagraphV1(text="Arsenal : FooRAT.", evidence_refs=(ref,)),
            SynthesisParagraphV1(
                text="Objectif principal : activité documentée dans le rapport.",
                evidence_refs=(ref,),
            ),
        ),
    )
    follow_on = tuple(
        SynthesisSectionV1(
            kind=SynthesisSectionKind.OVERVIEW,
            heading=heading,
            paragraphs=(
                SynthesisParagraphV1(
                    text=f"The report records FooRAT in paragraph {index}.",
                    evidence_refs=(ref,),
                ),
            ),
        )
        for index, heading in enumerate(
            (
                "Contexte et victimologie",
                "Chaîne d'attaque par étapes",
                "Capacités et techniques",
                "Infrastructure et protocole C2",
            ),
            start=1,
        )
    )
    return world, replace(base, sections=(overview, *follow_on)), evidence_pack, handle


def _apply_targeted_article_revision(
    world: SimpleNamespace,
    base: ProductionSynthesisV1,
    evidence_pack: SynthesisEvidencePackV1,
    target: TargetedEditorialRevisionTarget,
    operation: TargetedEditorialRevisionOperation,
    after: str,
) -> tuple[ProductionSynthesisV1, dict[str, Any]]:
    payload = production_synthesis_to_json(base)
    patch = _targeted_wire_patch(payload, target, operation, after)
    revised, revised_payload, _ = synthesis_revision_module._apply_wire_patch(
        base_synthesis=base,
        base_payload=payload,
        target=target,
        operation=operation,
        patch=patch,
        evidence_pack=evidence_pack,
        extraction=world.extraction,
        snapshot=world.snapshot,
        publication_kind=PublicationKind.ARTICLE,
    )
    return revised, revised_payload


def test_targeted_article_revision_accepts_technical_section_edits() -> None:
    world, base, evidence_pack, handle = _targeted_article_revision_fixture()
    payload = production_synthesis_to_json(base)
    section = payload["sections"][3]
    target = TargetedEditorialRevisionTarget(
        kind=TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH,
        stable_ids=(synthesis_revision_module._paragraph_id(section["paragraphs"][0]),),
        parent_id=synthesis_revision_module._section_id(section),
    )

    revised, _ = _apply_targeted_article_revision(
        world,
        base,
        evidence_pack,
        target,
        TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
        "@@SECTION overview S001@@\n@@CLAIM C001@@\n"
        f"EVIDENCE: {handle}\nTEXT: FooRAT was identified in the report.\n@@END SECTION@@",
    )

    assert revised.sections[0].heading == "Vue d'ensemble"
    assert revised.sections[3].paragraphs[0].text == "FooRAT was identified in the report."


def test_targeted_article_revision_can_rewrite_another_section() -> None:
    world, base, evidence_pack, handle = _targeted_article_revision_fixture()
    payload = production_synthesis_to_json(base)
    section = payload["sections"][3]
    target = TargetedEditorialRevisionTarget(
        kind=TargetedEditorialRevisionTargetKind.SECTION,
        stable_ids=(synthesis_revision_module._section_id(section),),
    )

    revised, _ = _apply_targeted_article_revision(
        world,
        base,
        evidence_pack,
        target,
        TargetedEditorialRevisionOperation.REWRITE_SECTION,
        "@@SECTION overview S001@@\nHEADING: Observed facts\n@@CLAIM C001@@\n"
        f"EVIDENCE: {handle}\nTEXT: FooRAT was identified in the report.\n@@END SECTION@@",
    )

    assert revised.sections[3].heading == "Observed facts"
    assert revised.sections[0].heading == "Vue d'ensemble"
    assert len(revised.sections) == 5


def test_targeted_article_revision_can_insert_paragraph_in_technical_section() -> None:
    world, base, evidence_pack, handle = _targeted_article_revision_fixture()
    payload = production_synthesis_to_json(base)
    section = payload["sections"][3]
    paragraph = section["paragraphs"][0]
    target = TargetedEditorialRevisionTarget(
        kind=TargetedEditorialRevisionTargetKind.SECTION,
        stable_ids=(synthesis_revision_module._section_id(section),),
        anchor_id=synthesis_revision_module._paragraph_id(paragraph),
        insert_after=True,
    )

    revised, _ = _apply_targeted_article_revision(
        world,
        base,
        evidence_pack,
        target,
        TargetedEditorialRevisionOperation.INSERT_PARAGRAPH,
        "@@SECTION overview S001@@\n@@CLAIM C001@@\n"
        f"EVIDENCE: {handle}\nTEXT: FooRAT was identified in the report.\n@@END SECTION@@",
    )

    assert len(revised.sections[3].paragraphs) == 2
    assert revised.sections[0].heading == "Vue d'ensemble"


def test_targeted_article_revision_allows_rewriting_an_overview_value() -> None:
    world, base, evidence_pack, handle = _targeted_article_revision_fixture()
    payload = production_synthesis_to_json(base)
    section = payload["sections"][0]
    target = TargetedEditorialRevisionTarget(
        kind=TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH,
        stable_ids=(synthesis_revision_module._paragraph_id(section["paragraphs"][0]),),
        parent_id=synthesis_revision_module._section_id(section),
    )

    revised, _ = _apply_targeted_article_revision(
        world,
        base,
        evidence_pack,
        target,
        TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
        "@@SECTION overview S001@@\n@@CLAIM C001@@\n"
        f"EVIDENCE: {handle}\nTEXT: Victimologie : FooRAT\n"
        "@@END SECTION@@",
    )

    assert revised.sections[0].paragraphs[0].text.startswith("Victimologie :")
    assert tuple(item.text.split(":", 1)[0] for item in revised.sections[0].paragraphs) == (
        "Victimologie ",
        "Arsenal ",
        "Objectif principal ",
    )


@pytest.mark.parametrize("change", ["delete_overview", "rename_overview", "move_overview"])
def test_targeted_article_revision_rejects_overview_removal_rename_or_displacement(
    change: str,
) -> None:
    world, base, evidence_pack, handle = _targeted_article_revision_fixture()
    payload = production_synthesis_to_json(base)
    overview_id = synthesis_revision_module._section_id(payload["sections"][0])
    if change == "delete_overview":
        target = TargetedEditorialRevisionTarget(
            kind=TargetedEditorialRevisionTargetKind.SECTION,
            stable_ids=(overview_id,),
        )
        operation = TargetedEditorialRevisionOperation.DELETE_SECTION
        after = "EMPTY"
    elif change == "rename_overview":
        target = TargetedEditorialRevisionTarget(
            kind=TargetedEditorialRevisionTargetKind.SECTION,
            stable_ids=(overview_id,),
        )
        operation = TargetedEditorialRevisionOperation.RENAME_SECTION
        after = "Observed facts"
    else:
        target = TargetedEditorialRevisionTarget(
            kind=TargetedEditorialRevisionTargetKind.SECTIONS,
            anchor_id=overview_id,
        )
        operation = TargetedEditorialRevisionOperation.INSERT_SECTION
        after = (
            "@@SECTION overview S001@@\nHEADING: Editorial introduction\n"
            "@@CLAIM C001@@\n"
            f"EVIDENCE: {handle}\nTEXT: The report records FooRAT.\n@@END SECTION@@"
        )

    with pytest.raises(synthesis_revision_module.TargetedSynthesisRevisionValidationError) as error:
        _apply_targeted_article_revision(world, base, evidence_pack, target, operation, after)

    assert error.value.reason_code == "article_structure:overview_heading_invalid"


@pytest.mark.parametrize("replacement", ["Cibles : FooRAT", "Arsenal : FooRAT"])
def test_targeted_article_revision_rejects_losing_or_reordering_an_overview_label(
    replacement: str,
) -> None:
    world, base, evidence_pack, handle = _targeted_article_revision_fixture()
    payload = production_synthesis_to_json(base)
    section = payload["sections"][0]
    target = TargetedEditorialRevisionTarget(
        kind=TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH,
        stable_ids=(synthesis_revision_module._paragraph_id(section["paragraphs"][0]),),
        parent_id=synthesis_revision_module._section_id(section),
    )

    with pytest.raises(synthesis_revision_module.TargetedSynthesisRevisionValidationError) as error:
        _apply_targeted_article_revision(
            world,
            base,
            evidence_pack,
            target,
            TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
            "@@SECTION overview S001@@\n@@CLAIM C001@@\n"
            f"EVIDENCE: {handle}\nTEXT: {replacement}\n"
            "@@END SECTION@@",
        )

    assert error.value.reason_code == "article_structure:overview_field_missing:victimologie"


def test_targeted_article_revision_accepts_fewer_than_four_follow_on_sections() -> None:
    world, base, evidence_pack, _ = _targeted_article_revision_fixture()
    payload = production_synthesis_to_json(base)
    target = TargetedEditorialRevisionTarget(
        kind=TargetedEditorialRevisionTargetKind.SECTION,
        stable_ids=(synthesis_revision_module._section_id(payload["sections"][-1]),),
    )

    revised, _payload = _apply_targeted_article_revision(
        world,
        base,
        evidence_pack,
        target,
        TargetedEditorialRevisionOperation.DELETE_SECTION,
        "EMPTY",
    )

    assert len(revised.sections) == 4
    assert revised.sections[0].heading == "Vue d'ensemble"
    assert tuple(
        paragraph.text.split(":", 1)[0] + ":" for paragraph in revised.sections[0].paragraphs
    ) == (
        "Victimologie :",
        "Arsenal :",
        "Objectif principal :",
    )


def test_targeted_revision_rewrites_only_paragraph_in_middle_section() -> None:
    world, base, evidence_pack, handle = _targeted_revision_fixture()
    payload = production_synthesis_to_json(base)
    section = payload["sections"][1]
    section_id = synthesis_revision_module._section_id(section)
    paragraph_id = synthesis_revision_module._paragraph_id(section["paragraphs"][0])
    target = TargetedEditorialRevisionTarget(
        kind=TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH,
        stable_ids=(paragraph_id,),
        parent_id=section_id,
    )
    operation = TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH
    patch = _targeted_wire_patch(
        payload,
        target,
        operation,
        "@@SECTION overview S001@@\n"
        "@@CLAIM C001@@\n"
        f"EVIDENCE: {handle}\n"
        "TEXT: FooRAT was identified in the report.\n"
        "@@END SECTION@@",
    )
    revised, revised_payload, _ = synthesis_revision_module._apply_wire_patch(
        base_synthesis=base,
        base_payload=payload,
        target=target,
        operation=operation,
        patch=patch,
        evidence_pack=evidence_pack,
        extraction=world.extraction,
        snapshot=world.snapshot,
    )

    assert revised.sections[0] == base.sections[0]
    assert revised.sections[2] == base.sections[2]
    assert revised.sections[1].heading == base.sections[1].heading
    assert revised_payload["sections"][0] == payload["sections"][0]
    assert revised_payload["sections"][2] == payload["sections"][2]
    assert revised.sections[1].paragraphs[0].text == "FooRAT was identified in the report."


def test_targeted_revision_validates_patch_when_unchanged_lead_is_not_fully_admitted() -> None:
    world, base, _, _ = _targeted_revision_fixture()
    context_source_id = uuid4()
    context_source = make_source(
        context_source_id,
        tier=ProductionReferenceTier.SUPPORTING,
        profile=ExtractionProfile.IOC_RULES,
        role=SourceRole.INDEPENDENT,
        editorial_role=ProductionEditorialRole.CORROBORATION,
        uncertainties=("Attribution remains uncertain in the technical source.",),
        url_suffix="technical-context",
    )
    extraction = _matched_extraction(world.snapshot, world.extraction.sources[0], context_source)
    evidence_pack = build_synthesis_evidence_pack(world.snapshot, extraction)
    admitted_ref = base.lead[0].evidence_refs[0]
    unadmitted_ref = next(
        ref
        for ref in extraction_evidence_refs_v1(extraction)
        if ref.kind is EvidenceKind.UNCERTAINTY and ref.source_document_id == context_source_id
    )
    handle = evidence_pack.handle_for(admitted_ref)
    assert handle is not None
    assert evidence_pack.handle_for(unadmitted_ref) is None

    base = replace(
        base,
        extraction_hash=canonical_extraction_hash(extraction),
        lead=(
            replace(
                base.lead[0],
                evidence_refs=(admitted_ref, unadmitted_ref),
            ),
        ),
    )
    payload = production_synthesis_to_json(base)
    section = payload["sections"][1]
    target = TargetedEditorialRevisionTarget(
        kind=TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH,
        stable_ids=(synthesis_revision_module._paragraph_id(section["paragraphs"][0]),),
        parent_id=synthesis_revision_module._section_id(section),
    )
    operation = TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH
    patch = _targeted_wire_patch(
        payload,
        target,
        operation,
        "@@SECTION overview S001@@\n"
        "@@CLAIM C001@@\n"
        f"EVIDENCE: {handle}\n"
        "TEXT: FooRAT was identified in the report.\n"
        "@@END SECTION@@",
    )

    revised, revised_payload, _ = synthesis_revision_module._apply_wire_patch(
        base_synthesis=base,
        base_payload=payload,
        target=target,
        operation=operation,
        patch=patch,
        evidence_pack=evidence_pack,
        extraction=extraction,
        snapshot=world.snapshot,
    )

    assert revised.lead == base.lead
    assert revised_payload["lead"] == payload["lead"]
    assert revised.sections[1].paragraphs[0].text == "FooRAT was identified in the report."


def test_targeted_revision_rejects_unknown_evidence_and_unsupported_claim() -> None:
    world, base, evidence_pack, handle = _targeted_revision_fixture()
    payload = production_synthesis_to_json(base)
    section = payload["sections"][1]
    target = TargetedEditorialRevisionTarget(
        kind=TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH,
        stable_ids=(synthesis_revision_module._paragraph_id(section["paragraphs"][0]),),
        parent_id=synthesis_revision_module._section_id(section),
    )
    operation = TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH
    for unsupported_claim in (
        "EVIDENCE: E999\nTEXT: FooRAT was identified in the report.",
        f"EVIDENCE: {handle}\nTEXT: FooRAT controlled every network worldwide.",
    ):
        patch = _targeted_wire_patch(
            payload,
            target,
            operation,
            f"@@SECTION overview S001@@\n@@CLAIM C001@@\n{unsupported_claim}\n@@END SECTION@@",
        )
        with pytest.raises(synthesis_revision_module.TargetedSynthesisRevisionValidationError):
            synthesis_revision_module._apply_wire_patch(
                base_synthesis=base,
                base_payload=payload,
                target=target,
                operation=operation,
                patch=patch,
                evidence_pack=evidence_pack,
                extraction=world.extraction,
                snapshot=world.snapshot,
            )


def _nanodump_revision_case(
    *, first_claim_suffix: str = ""
) -> tuple[SynthesisEvidencePackV1, SynthesisProposalV1]:
    _, _, base_pack, _ = _targeted_revision_fixture()
    evidence_texts = {
        "E1001": (
            "Le dépôt Fortra présente NanoDump comme un utilitaire d'extraction mémoire et "
            "décrit la génération d'un minidump du processus LSASS."
        ),
        "E1008": (
            "Le module est utilisable depuis Beacon de Cobalt Strike. La documentation détaille "
            "la restauration de la signature de WerFault.exe et précise que l'option --valid "
            "est inutile avec cette méthode."
        ),
        "E1021": (
            "Le projet décrit les mécanismes de vidage du processus et les méthodes de collecte "
            "des informations d'authentification."
        ),
        "E999": (
            "Le code utilise l'API PssNtCaptureSnapshot pour obtenir un instantané du processus "
            "ciblé, puis crée un clone isolé."
        ),
        "E1004": "L'implémentation ouvre le processus de référence et duplique son handle.",
        "E1014": ("Cette duplication permet de lire les données de la mémoire du processus copié."),
        "E249": (
            "Le rapport de l'incident attribue à l'acteur l'emploi de NanoDump lors de "
            "l'intrusion. Il ne permet pas de conclure que toutes les capacités décrites dans le "
            "code ont été utilisées."
        ),
    }
    handles = tuple(evidence_texts)
    refs = {
        handle: ExtractionEvidenceRefV1(
            source_document_id=uuid4(),
            kind=EvidenceKind.FACT,
            evidence_key=hashlib.sha256(handle.encode("utf-8")).hexdigest(),
        )
        for handle in handles
    }
    records = tuple(
        {
            "handle": handle,
            "kind": EvidenceKind.FACT.value,
            "source_label": "Fortra NanoDump README",
            "source_role": "technical",
            "editorial_role": "context",
            "type": EvidenceKind.FACT.value,
            "name": "NanoDump documentation fact",
            "context": source_text,
            "evidence": source_text,
        }
        for handle, source_text in evidence_texts.items()
    )
    evidence_pack = replace(
        base_pack,
        narrative_evidence=records,
        technical_evidence=(),
        reserve_evidence=(),
        _handle_to_ref=refs,
        _handle_for_ref={ref: handle for handle, ref in refs.items()},
        _subject_scoped_handles=frozenset({"E249"}),
    )
    assert isinstance(evidence_pack, SynthesisEvidencePackV1)

    claim_specs = (
        (
            "C001",
            "NanoDump permet de générer un minidump de LSASS et de s'intégrer à Beacon ; "
            "une méthode restaure la signature de WerFault.exe sans l'option --valid."
            + first_claim_suffix,
            ("E1001", "E1008", "E1021", "E999"),
            "tool_context",
        ),
        (
            "C002",
            "La méthode permet de cloner le processus ciblé avec PssNtCaptureSnapshot, puis de "
            "dupliquer un handle pour lire les données de sa mémoire.",
            ("E999", "E1004", "E1014"),
            "tool_context",
        ),
        (
            "C003",
            "Le rapport attribue à l'acteur l'utilisation de NanoDump ; cette observation ne "
            "permet pas d'inférer l'emploi de toutes les fonctionnalités génériques du programme.",
            ("E249",),
            "actor_activity",
        ),
    )
    claims = []
    for claim_code, text, evidence_handles, scope in claim_specs:
        claim = SynthesisClaimProposalV1(
            text=text,
            evidence_handles=evidence_handles,
            claim_scope=scope,
        )
        claim._block_id = claim_code
        claims.append(claim)
    proposal = SynthesisProposalV1(
        lead=(),
        sections=(
            SynthesisSectionProposalV1(
                kind=SynthesisSectionKind.OVERVIEW,
                heading="",
                claims=tuple(claims),
            ),
        ),
    )
    return evidence_pack, proposal


def test_nano_dump_claims_allow_french_prose_but_keep_distinctive_facts_anchored() -> None:
    evidence_pack, proposal = _nanodump_revision_case(
        first_claim_suffix=(
            " La méthode est utilisable depuis la console Beacon de Cobalt Strike. "
            "Ces possibilités correspondent aux fonctionnalités génériques documentées. "
            "Le code appelle PssNtCaptureSnapshot pour obtenir un instantané du processus."
        )
    )
    first_claim = proposal.sections[0].claims[0]
    distinctive_terms = set(
        synthesis_revision_module._distinctive_grounding_terms(first_claim.text)
    )
    assert {"Beacon", "Cobalt Strike", "WerFault.exe", "PssNtCaptureSnapshot"} <= distinctive_terms
    records = {str(record["handle"]): record for record in evidence_pack.narrative_evidence}
    evidence_text = " ".join(
        str(value)
        for handle in first_claim.evidence_handles
        for key, value in records[handle].items()
        if key not in {"handle", "source_label", "source_role", "editorial_role"}
        and isinstance(value, str)
    )
    legacy_supported = {
        synthesis_revision_module._grounding_token(token)
        for token in re.findall(r"[\w-]+", evidence_text, flags=re.UNICODE)
    }
    legacy_unsupported = {
        synthesis_revision_module._grounding_token(token)
        for token in re.findall(r"[\w-]+", first_claim.text, flags=re.UNICODE)
        if len(token) >= 4
        and token.casefold() not in synthesis_revision_module._GROUNDING_STOP_WORDS
    } - legacy_supported
    assert "permet" in legacy_unsupported

    synthesis_revision_module._assert_claim_handles_and_relations_supported(
        proposal,
        evidence_pack,
    )


def test_nano_dump_rejects_cobalt_strike_when_absent_from_cited_evidence() -> None:
    evidence_pack, proposal = _nanodump_revision_case(
        first_claim_suffix=(
            " La méthode est utilisable depuis la console Beacon de Cobalt Strike. "
            "Ces possibilités correspondent aux fonctionnalités génériques documentées."
        )
    )
    records = tuple(
        {
            **record,
            "context": (
                "Le module est utilisable depuis Beacon. La documentation détaille la "
                "restauration de WerFault.exe et l'option --valid."
            ),
            "evidence": (
                "Le module est utilisable depuis Beacon. La documentation détaille la "
                "restauration de WerFault.exe et l'option --valid."
            ),
        }
        if record["handle"] == "E1008"
        else record
        for record in evidence_pack.narrative_evidence
    )
    evidence_without_product_name = replace(evidence_pack, narrative_evidence=records)

    with pytest.raises(
        synthesis_revision_module.TargetedSynthesisRevisionValidationError,
        match="synthesis_relation_not_evidenced",
    ) as error:
        synthesis_revision_module._assert_claim_handles_and_relations_supported(
            proposal,
            evidence_without_product_name,
        )

    assert "Cobalt Strike" in error.value.details["unsupported_terms"]


@pytest.mark.parametrize(
    ("suffix", "unsupported_term"),
    (
        (" Un composant GhostNanoDump complète cette méthode.", "GhostNanoDump"),
        (" Elle cible aussi 8443 processus.", "8443"),
        (" Elle accepte l'option --stealth-collection.", "--stealth-collection"),
        (" Elle lance nanodump.injected.exe.", "nanodump.injected.exe"),
        (" Elle appelle PssNtCaptureSnapshotPlus.", "PssNtCaptureSnapshotPlus"),
    ),
)
def test_nano_dump_claims_reject_invented_distinctive_terms(
    suffix: str, unsupported_term: str
) -> None:
    evidence_pack, proposal = _nanodump_revision_case(first_claim_suffix=suffix)

    with pytest.raises(
        synthesis_revision_module.TargetedSynthesisRevisionValidationError,
        match="synthesis_relation_not_evidenced",
    ) as error:
        synthesis_revision_module._assert_claim_handles_and_relations_supported(
            proposal,
            evidence_pack,
        )

    assert error.value.details["claim_code"] == "C001"
    assert unsupported_term in error.value.details["unsupported_terms"]
    assert len(error.value.details["unsupported_terms"]) <= 12


def _grounding_revision_case(
    claim_text: str,
    *,
    cited_handles: tuple[str, ...],
    evidence: tuple[tuple[str, str, str, str], ...],
    subject_title: str = "",
    actor_or_campaign: str = "",
    base_text: str = "",
) -> tuple[
    SimpleNamespace,
    SynthesisEvidencePackV1,
    SynthesisProposalV1,
    ProductionSynthesisV1,
]:
    world, base_synthesis, base_pack, _ = _targeted_revision_fixture()
    document_ids: dict[str, UUID] = {}
    refs: dict[str, ExtractionEvidenceRefV1] = {}
    records: list[dict[str, Any]] = []
    for handle, document_key, source_label, text in evidence:
        document_id = document_ids.setdefault(document_key, uuid4())
        ref = ExtractionEvidenceRefV1(
            source_document_id=document_id,
            kind=EvidenceKind.FACT,
            evidence_key=hashlib.sha256(handle.encode("utf-8")).hexdigest(),
        )
        refs[handle] = ref
        records.append(
            {
                "handle": handle,
                "kind": EvidenceKind.FACT.value,
                "source_label": source_label,
                "source_role": "technical",
                "editorial_role": "context",
                "type": EvidenceKind.FACT.value,
                "name": "Document fact",
                "context": text,
                "evidence": text,
            }
        )
    evidence_pack = replace(
        base_pack,
        subject_title=subject_title or base_pack.subject_title,
        actor_or_campaign=actor_or_campaign or base_pack.actor_or_campaign,
        narrative_evidence=tuple(records),
        technical_evidence=(),
        reserve_evidence=(),
        _handle_to_ref=refs,
        _handle_for_ref={ref: handle for handle, ref in refs.items()},
    )
    assert isinstance(evidence_pack, SynthesisEvidencePackV1)
    claim = SynthesisClaimProposalV1(
        text=claim_text,
        evidence_handles=cited_handles,
        claim_scope="tool_context",
    )
    claim._block_id = "C001"
    proposal = SynthesisProposalV1(
        lead=(),
        sections=(
            SynthesisSectionProposalV1(
                kind=SynthesisSectionKind.OVERVIEW,
                heading="",
                claims=(claim,),
            ),
        ),
    )
    if base_text:
        base_synthesis = replace(
            base_synthesis,
            lead=(replace(base_synthesis.lead[0], text=base_text),),
        )
    return world, evidence_pack, proposal, base_synthesis


def _assert_grounding_revision_accepted(
    case: tuple[
        SimpleNamespace,
        SynthesisEvidencePackV1,
        SynthesisProposalV1,
        ProductionSynthesisV1,
    ],
) -> None:
    world, evidence_pack, proposal, base_synthesis = case
    synthesis_revision_module._assert_claim_handles_and_relations_supported(
        proposal,
        evidence_pack,
        extraction=world.extraction,
        snapshot=world.snapshot,
        base_synthesis=base_synthesis,
    )


def _assert_grounding_revision_rejected(
    case: tuple[
        SimpleNamespace,
        SynthesisEvidencePackV1,
        SynthesisProposalV1,
        ProductionSynthesisV1,
    ],
    unsupported_term: str,
) -> None:
    world, evidence_pack, proposal, base_synthesis = case
    with pytest.raises(
        synthesis_revision_module.TargetedSynthesisRevisionValidationError,
        match="synthesis_relation_not_evidenced",
    ) as error:
        synthesis_revision_module._assert_claim_handles_and_relations_supported(
            proposal,
            evidence_pack,
            extraction=world.extraction,
            snapshot=world.snapshot,
            base_synthesis=base_synthesis,
        )
    assert error.value.details["claim_code"] == "C001"
    assert unsupported_term in error.value.details["unsupported_terms"]


def test_grounding_v3_accepts_source_issuer_names_from_evidence_pack_labels() -> None:
    assert "Group-IB" in synthesis_revision_module._distinctive_grounding_terms(
        "Selon Group-IB, une activité est observée."
    )
    case = _grounding_revision_case(
        "Selon le FBI, l'AIVD, le NCSC et Group-IB, une activité est observée.",
        cited_handles=("E1",),
        evidence=(
            ("E1", "flash", "fbi.gov", "Le rapport décrit une activité observée."),
            ("E2", "advisory", "aivd.nl", "Le bulletin signale une activité observée."),
            ("E3", "advisory", "ncsc.gov.uk", "L'avis signale une activité observée."),
            ("E4", "report", "group-ib.com", "Le rapport décrit une activité observée."),
        ),
    )

    _assert_grounding_revision_accepted(case)


def test_grounding_v3_accepts_subject_name_from_snapshot_context() -> None:
    world, evidence_pack, proposal, base_synthesis = _grounding_revision_case(
        "HEAVYGRAM a lancé une activité décrite dans le rapport.",
        cited_handles=("E1",),
        evidence=(("E1", "flash", "report.example", "Le rapport décrit une activité."),),
        subject_title="HEAVYGRAM — activité de campagne",
        actor_or_campaign="HEAVYGRAM",
    )
    snapshot = replace(
        world.snapshot,
        subject_title="HEAVYGRAM — activité de campagne",
        actor_or_campaign="HEAVYGRAM",
        input_hash="",
        reuse_basis_hash="",
    )
    world.snapshot = snapshot

    _assert_grounding_revision_accepted((world, evidence_pack, proposal, base_synthesis))


def test_grounding_v3_accepts_a_name_from_another_handle_in_the_cited_document() -> None:
    case = _grounding_revision_case(
        "Le FBI identifie winappx.exe et décrit aussi PowerShell.",
        cited_handles=("E1",),
        evidence=(
            (
                "E1",
                "fbi-flash",
                "fbi.gov",
                "Le rapport identifie winappx.exe comme implant.",
            ),
            (
                "E2",
                "fbi-flash",
                "fbi.gov",
                "Le même rapport indique que PowerShell écrit le fichier de staging.",
            ),
        ),
    )

    _assert_grounding_revision_accepted(case)


def test_grounding_v3_uses_unlisted_extraction_evidence_from_a_cited_document() -> None:
    case = _grounding_revision_case(
        "PowerShell apparaît dans le document cité.",
        cited_handles=("E1",),
        evidence=(("E1", "fbi-flash", "fbi.gov", "Le rapport décrit un implant."),),
    )
    world, evidence_pack, proposal, base_synthesis = case
    source = world.extraction.sources[0]
    extra_fact = make_fact(
        source.source_document_id,
        "PowerShell",
        context="Le rapport indique que PowerShell écrit le fichier de staging.",
    )
    world.extraction = replace(
        world.extraction,
        sources=tuple(
            replace(item, facts=(*item.facts, extra_fact))
            if item.source_document_id == source.source_document_id
            else item
            for item in world.extraction.sources
        ),
    )
    extraction_ref = ExtractionEvidenceRefV1(
        source_document_id=source.source_document_id,
        kind=EvidenceKind.FACT,
        evidence_key=hashlib.sha256(b"cited-document-evidence").hexdigest(),
    )
    evidence_pack = replace(
        evidence_pack,
        _handle_to_ref={"E1": extraction_ref},
        _handle_for_ref={extraction_ref: "E1"},
    )
    assert "PowerShell" not in " ".join(
        str(value) for record in evidence_pack.narrative_evidence for value in record.values()
    )
    _assert_grounding_revision_accepted((world, evidence_pack, proposal, base_synthesis))


def test_grounding_v3_ignores_common_french_sentence_openers_and_hyphen_forms() -> None:
    case = _grounding_revision_case(
        "Chaque artefact est examiné ; celles-ci sont regroupées ensuite.",
        cited_handles=("E1",),
        evidence=(("E1", "flash", "report.example", "Le rapport décrit plusieurs artefacts."),),
    )

    assert "Chaque" not in synthesis_revision_module._distinctive_grounding_terms(
        "Chaque artefact est observé."
    )
    assert "Celles-ci" not in synthesis_revision_module._distinctive_grounding_terms(
        "Celles-ci sont observées."
    )
    _assert_grounding_revision_accepted(case)


@pytest.mark.parametrize(
    ("claim", "unsupported_term"),
    (
        ("GhostKernel lance l'implant observé.", "GhostKernel"),
        ("Ghost-Tool lance l'implant observé.", "Ghost-Tool"),
        ("PowerShell lance l'implant observé.", "PowerShell"),
        ("L'outil active l'option --disable-telemetry.", "--disable-telemetry"),
        (r"Le binaire écrit C:\Temp\staging\new.bin.", r"C:\Temp\staging\new.bin"),
        ("Le rapport compte 76543 fichiers.", "76543"),
    ),
)
def test_grounding_v3_rejects_names_and_values_outside_cited_documents(
    claim: str, unsupported_term: str
) -> None:
    evidence = (
        ("E1", "cited", "report-a.example", "Le rapport identifie l'implant."),
        ("E2", "uncited", "report-b.example", "PowerShell est présent dans ce document."),
    )
    case = _grounding_revision_case(claim, cited_handles=("E1",), evidence=evidence)

    _assert_grounding_revision_rejected(case, unsupported_term)


def test_grounding_v3_does_not_use_editorial_context_to_anchor_api_functions() -> None:
    case = _grounding_revision_case(
        "PssNtCaptureSnapshot clone le processus décrit.",
        cited_handles=("E1",),
        evidence=(("E1", "flash", "report.example", "Le rapport décrit un processus."),),
        base_text="La synthèse précédente mentionnait PssNtCaptureSnapshot.",
    )

    _assert_grounding_revision_rejected(case, "PssNtCaptureSnapshot")


@pytest.mark.parametrize(
    ("claim", "context", "unsupported_term"),
    (
        (
            r"L'implant écrit C:\Temp\staging\new.bin.",
            r"Le chemin historique était C:\Temp\staging\new.bin.",
            r"C:\Temp\staging\new.bin",
        ),
        (
            "L'outil active l'option --disable-telemetry.",
            "La synthèse précédente mentionnait --disable-telemetry.",
            "--disable-telemetry",
        ),
        (
            "Le rapport compte 76543 fichiers.",
            "La version initiale indique 76543 fichiers.",
            "76543",
        ),
    ),
)
def test_grounding_v3_keeps_technical_literals_out_of_subject_and_base_context(
    claim: str, context: str, unsupported_term: str
) -> None:
    case = _grounding_revision_case(
        claim,
        cited_handles=("E1",),
        evidence=(("E1", "flash", "fbi.gov", "Le rapport décrit l'implant."),),
        base_text=context,
    )

    _assert_grounding_revision_rejected(case, unsupported_term)


def test_grounding_v3_source_label_anchors_issuer_name_but_not_its_domain() -> None:
    case = _grounding_revision_case(
        "Le FBI rapporte une activité sur fbi.gov.",
        cited_handles=("E1",),
        evidence=(("E1", "flash", "fbi.gov", "Le rapport décrit une activité."),),
    )

    _assert_grounding_revision_rejected(case, "fbi.gov")


def test_distinctive_grounding_normalizes_accents_and_plurals_without_matching_prose() -> None:
    assert "CaféRATs" in synthesis_revision_module._distinctive_grounding_terms(
        "L'outil CaféRATs appelle PROCESS_VM_READ."
    )
    assert (
        synthesis_revision_module._unsupported_distinctive_claim_terms(
            "L'outil CaféRATs appelle PROCESS_VM_READ.",
            "La variante CafeRAT utilise process_vm_read.",
        )
        == ()
    )
    assert (
        synthesis_revision_module._unsupported_distinctive_claim_terms(
            "Selon la documentation publique, l'outil restaure les protections courantes.",
            "Le rapport décrit un outil et ses protections.",
        )
        == ()
    )
    assert (
        synthesis_revision_module._unsupported_distinctive_claim_terms(
            "L'outil, tout en réduisant la latence, préserve les observations.",
            "Le logiciel améliore la vitesse et conserve les résultats.",
        )
        == ()
    )
    assert synthesis_revision_module._unsupported_distinctive_claim_terms(
        "L'option --valid est activée.",
        "Le paramètre valid est activé.",
    ) == ("--valid",)
    unsupported_iocs = synthesis_revision_module._unsupported_distinctive_claim_terms(
        "Beacon contacte evil.example à 192.0.2.8 et 2001:db8::2, empreinte "
        "abcdefabcdefabcdefabcdefabcdefab.",
        "Beacon contacte safe.example à 192.0.2.9 et 2001:db8::1, empreinte "
        "abcdefabcdefabcdefabcdefabcdefac.",
    )
    assert "evil.example" in unsupported_iocs
    assert "192.0.2.8" in unsupported_iocs
    assert "2001:db8::2" in unsupported_iocs
    assert "abcdefabcdefabcdefabcdefabcdefab" in unsupported_iocs
    long_url = "https://evil.example/" + "a" * 100
    assert synthesis_revision_module._unsupported_distinctive_claim_terms(
        f"La requête utilise {long_url}.",
        "Le rapport décrit une requête HTTPS.",
    ) == (long_url,)


@pytest.mark.parametrize(
    "separator",
    (
        ". ",
        "! ",
        "? ",
        "; ",
        ": ",
        ", ",
        " (",
        ") ",
        " «",
        " »",
        " — ",
        " \u2013 ",
        "\n",
        "\r\n",
    ),
)
def test_distinctive_name_sequences_stop_at_punctuation_and_line_breaks(separator: str) -> None:
    terms = synthesis_revision_module._distinctive_grounding_terms(
        f"Beacon Cobalt{separator}Strike est documenté. Ces fonctionnalités sont génériques."
    )

    assert "Cobalt Strike" not in terms
    assert "Beacon Cobalt Strike" not in terms
    assert "Ces" not in terms


def test_multitoken_name_requires_a_complete_evidence_sequence() -> None:
    claim = "Le module Cobalt Strike est documenté."

    assert (
        synthesis_revision_module._unsupported_distinctive_claim_terms(
            claim,
            "Le module Cobalt Strike est documenté dans le rapport.",
        )
        == ()
    )
    assert synthesis_revision_module._unsupported_distinctive_claim_terms(
        claim,
        "Le rapport mentionne Cobalt séparément, puis décrit Strike comme un terme isolé.",
    ) == ("Cobalt Strike",)
    assert synthesis_revision_module._unsupported_distinctive_claim_terms(
        claim,
        "Le module appartient à un autre produit documenté.",
    ) == ("Cobalt", "Cobalt Strike", "Strike")


@pytest.mark.parametrize("opener", ("Ces", "Le", "Selon", "Cette", "Il", "Pour"))
def test_sentence_initial_editorial_words_are_not_distinctive(opener: str) -> None:
    terms = synthesis_revision_module._distinctive_grounding_terms(
        f"La console Beacon est documentée. {opener} possibilités restent génériques."
    )

    assert opener not in terms
    assert "Beacon" in terms


@pytest.mark.parametrize(
    "identifier",
    ("API", "PssNtCaptureSnapshot", "NanoDump2", "Group-IB", "foo_bar", "Foo.exe"),
)
def test_distinctive_identifiers_remain_distinctive_at_sentence_start(identifier: str) -> None:
    terms = synthesis_revision_module._distinctive_grounding_terms(
        f"{identifier} est documenté dans le rapport."
    )

    assert identifier in terms


def test_claim_grounding_refusal_details_are_bounded_and_exclude_claim_content() -> None:
    raw_details = {
        "claim_code": "C001",
        "unsupported_terms": [f"Term{index}" for index in range(14)] + [""],
        "claim_text": "private sentence must not be exposed",
    }
    safe_details = synthesis_revision_module._bounded_claim_grounding_details(raw_details)
    refusal = TargetedEditorialRevisionRefusal(
        code=TargetedEditorialRevisionRefusalCode.REVISION_NOT_APPLICABLE,
        recommended_restart_stage=None,
        reason="La révision n'est pas étayée.",
        details=safe_details,
    )

    serialized = refusal.to_json()
    assert serialized["details"]["claim_code"] == "C001"
    assert len(serialized["details"]["unsupported_terms"]) == 12
    assert serialized["recommended_restart_stage"] is None
    assert serialized["refusal_reason"] == "model_output_invalid"
    assert serialized["next_safe_action"]
    assert "claim_text" not in serialized["details"]
    assert "private sentence" not in str(serialized)


def test_source_extension_claim_scopes_separate_tool_context_from_actor_activity() -> None:
    world, _, _, _ = _targeted_revision_fixture()
    added_source_id = uuid4()
    corroboration_source_id = uuid4()
    corroboration_source = make_source(
        corroboration_source_id,
        tier=ProductionReferenceTier.SUPPORTING,
        role=SourceRole.UNKNOWN,
        editorial_role=ProductionEditorialRole.CORROBORATION,
        indicators=(
            ExtractionIndicatorV1(
                value="corroboration.example",
                artifact_type=ArtifactType.DOMAIN,
                indicator_status=ExtractionIndicatorStatus.CONFIRMED_IOC,
                context="Example actor used FooRAT infrastructure at corroboration.example.",
                evidence_quote=(
                    "Example actor used FooRAT infrastructure at corroboration.example."
                ),
                evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
                source_document_ids=(corroboration_source_id,),
            ),
        ),
        url_suffix="nanodump-corroboration",
    )
    added_source = make_source(
        added_source_id,
        tier=ProductionReferenceTier.TECHNICAL,
        editorial_role=ProductionEditorialRole.CONTEXT,
        kind=ProductionReferenceKind.TECHNICAL_RESOURCE,
        indicators=(
            ExtractionIndicatorV1(
                value="NanoDump",
                artifact_type=ArtifactType.OTHER,
                indicator_status=ExtractionIndicatorStatus.CONTEXTUAL,
                context="NanoDump is a memory dumper and credential recovery utility.",
                evidence_quote=("NanoDump is a memory dumper and credential recovery utility."),
                evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
                source_document_ids=(added_source_id,),
            ),
        ),
        url_suffix="nanodump-context",
    )
    extraction = _matched_extraction(
        world.snapshot,
        world.extraction.sources[0],
        corroboration_source,
        added_source,
    )
    projection = build_relevance_projection(world.snapshot, extraction)
    evidence_pack = build_synthesis_evidence_pack(world.snapshot, extraction, projection)
    assert any(
        ref.source_document_id == added_source_id
        for ref, _ in extraction_evidence_elements(extraction)
    )
    assert [
        item.classification
        for item in projection.classifications
        if item.evidence_ref.source_document_id == added_source_id
    ] == [RelevanceClassification.CONTEXT]
    assert any(
        item.evidence_ref.source_document_id == world.source_id
        and item.classification is RelevanceClassification.DIRECT
        for item in projection.classifications
    )
    assert any(
        item.evidence_ref.source_document_id == corroboration_source_id
        and item.classification is RelevanceClassification.CORROBORATION
        for item in projection.classifications
    )
    context_handle = next(
        handle
        for handle, ref in evidence_pack._handle_to_ref.items()
        if ref.source_document_id == added_source_id
    )
    subject_handle = next(
        handle
        for handle, ref in evidence_pack._handle_to_ref.items()
        if ref.source_document_id == world.source_id and ref.kind is EvidenceKind.FACT
    )
    corroboration_handle = next(
        handle
        for handle, ref in evidence_pack._handle_to_ref.items()
        if ref.source_document_id == corroboration_source_id and ref.kind is EvidenceKind.INDICATOR
    )
    assert subject_handle in evidence_pack._subject_scoped_handles
    assert corroboration_handle in evidence_pack._subject_scoped_handles
    assert context_handle not in evidence_pack._subject_scoped_handles

    def proposal(scope: str, handle: str) -> SynthesisProposalV1:
        return SynthesisProposalV1(
            lead=(),
            sections=(
                SynthesisSectionProposalV1(
                    kind=SynthesisSectionKind.OVERVIEW,
                    heading="",
                    claims=(
                        SynthesisClaimProposalV1(
                            text=(
                                "NanoDump is a memory dumper and credential recovery utility."
                                if handle == context_handle
                                else "Example actor used corroboration.example."
                                if handle == corroboration_handle
                                else "FooRAT."
                            ),
                            evidence_handles=(handle,),
                            claim_scope=scope,
                        ),
                    ),
                ),
            ),
        )

    synthesis_revision_module._assert_claim_handles_and_relations_supported(
        proposal("tool_context", context_handle),
        evidence_pack,
        extraction=extraction,
        source_addition_document_ids=frozenset({added_source_id}),
        require_claim_scopes=True,
    )
    with pytest.raises(
        synthesis_revision_module.TargetedSynthesisRevisionValidationError,
        match="revision_tool_context_cannot_support_actor_activity",
    ):
        synthesis_revision_module._assert_claim_handles_and_relations_supported(
            proposal("actor_activity", context_handle),
            evidence_pack,
            extraction=extraction,
            source_addition_document_ids=frozenset({added_source_id}),
            require_claim_scopes=True,
        )
    with pytest.raises(
        synthesis_revision_module.TargetedSynthesisRevisionValidationError,
        match="revision_actor_activity_requires_subject_evidence",
    ):
        synthesis_revision_module._assert_claim_handles_and_relations_supported(
            proposal("actor_activity", context_handle),
            evidence_pack,
            extraction=extraction,
            source_addition_document_ids=frozenset(),
            require_claim_scopes=True,
        )
    synthesis_revision_module._assert_claim_handles_and_relations_supported(
        proposal("actor_activity", subject_handle),
        evidence_pack,
        extraction=extraction,
        source_addition_document_ids=frozenset({added_source_id}),
        require_claim_scopes=True,
    )
    synthesis_revision_module._assert_claim_handles_and_relations_supported(
        proposal("actor_activity", corroboration_handle),
        evidence_pack,
        extraction=extraction,
        source_addition_document_ids=frozenset({added_source_id}),
        require_claim_scopes=True,
    )
    with pytest.raises(
        synthesis_revision_module.TargetedSynthesisRevisionValidationError,
        match="synthesis_unknown_evidence",
    ):
        synthesis_revision_module._assert_claim_handles_and_relations_supported(
            proposal("tool_context", "E999"),
            evidence_pack,
            extraction=extraction,
            source_addition_document_ids=frozenset({added_source_id}),
            require_claim_scopes=True,
        )


def test_source_extension_adds_context_section_and_only_changes_extraction_hash_globally() -> None:
    world, base, _, _ = _targeted_revision_fixture()
    added_source_id = uuid4()
    added_source = make_source(
        added_source_id,
        tier=ProductionReferenceTier.TECHNICAL,
        editorial_role=ProductionEditorialRole.CONTEXT,
        kind=ProductionReferenceKind.TECHNICAL_RESOURCE,
        indicators=(
            ExtractionIndicatorV1(
                value="NanoDump",
                artifact_type=ArtifactType.OTHER,
                indicator_status=ExtractionIndicatorStatus.CONTEXTUAL,
                context="NanoDump is a memory dumper and credential recovery utility.",
                evidence_quote=("NanoDump is a memory dumper and credential recovery utility."),
                evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
                source_document_ids=(added_source_id,),
            ),
        ),
        url_suffix="nanodump-context",
    )
    extraction = _matched_extraction(world.snapshot, world.extraction.sources[0], added_source)
    projection = build_relevance_projection(world.snapshot, extraction)
    evidence_pack = build_synthesis_evidence_pack(world.snapshot, extraction, projection)
    context_handle = next(
        handle
        for handle, ref in evidence_pack._handle_to_ref.items()
        if ref.source_document_id == added_source_id
    )
    base_for_apply = replace(base, extraction_hash=canonical_extraction_hash(extraction))
    original_payload = production_synthesis_to_json(base)
    base_payload_for_apply = production_synthesis_to_json(base_for_apply)
    anchor_id = synthesis_revision_module._section_id(original_payload["sections"][-1])
    target = TargetedEditorialRevisionTarget(
        kind=TargetedEditorialRevisionTargetKind.SECTIONS,
        anchor_id=anchor_id,
        insert_after=True,
    )
    operation = TargetedEditorialRevisionOperation.INSERT_SECTION
    patch = _targeted_wire_patch(
        base_payload_for_apply,
        target,
        operation,
        "@@SECTION overview S001@@\n"
        "HEADING: Description de NanoDump\n"
        "@@CLAIM C001@@\n"
        "CLAIM_SCOPE: tool_context\n"
        f"EVIDENCE: {context_handle}\n"
        "TEXT: NanoDump is a memory dumper and credential recovery utility.\n"
        "@@END CLAIM@@\n"
        "@@END SECTION@@",
    )

    revised, revised_payload, _ = synthesis_revision_module._apply_wire_patch(
        base_synthesis=base_for_apply,
        base_payload=base_payload_for_apply,
        target=target,
        operation=operation,
        patch=patch,
        evidence_pack=evidence_pack,
        extraction=extraction,
        snapshot=world.snapshot,
        source_addition_document_ids=frozenset({added_source_id}),
        require_claim_scopes=True,
    )
    resolved = synthesis_revision_module._resolve_target(original_payload, target, operation)
    synthesis_revision_module._assert_non_target_unchanged(
        original_payload,
        revised_payload,
        target,
        operation,
        resolved,
        allow_extraction_hash_change=True,
    )

    assert revised.extraction_hash == canonical_extraction_hash(extraction)
    assert revised_payload["sections"][:-1] == original_payload["sections"]
    assert revised_payload["title"] == original_payload["title"]
    assert revised_payload["lead"] == original_payload["lead"]
    assert revised_payload["timeline"] == original_payload["timeline"]
    assert revised_payload["source_notes"] == original_payload["source_notes"]
    assert revised_payload["uncertainties"] == original_payload["uncertainties"]
    added_paragraph = revised_payload["sections"][-1]["paragraphs"][0]
    assert added_paragraph["evidence_refs"][0]["source_document_id"] == str(added_source_id)


def test_targeted_title_revision_preserves_legacy_sections_byte_for_byte() -> None:
    world, base, evidence_pack, _ = _targeted_revision_fixture()
    payload = production_synthesis_to_json(base)
    target = TargetedEditorialRevisionTarget(kind=TargetedEditorialRevisionTargetKind.TITLE)
    operation = TargetedEditorialRevisionOperation.REWRITE_TITLE
    expected_title = f"[{world.snapshot.actor_or_campaign}] Updated FooRAT activity"
    patch = _targeted_wire_patch(
        payload,
        target,
        operation,
        f"@@TITLE@@\n{expected_title}\n@@END TITLE@@",
    )
    _, revised_payload, _ = synthesis_revision_module._apply_wire_patch(
        base_synthesis=base,
        base_payload=payload,
        target=target,
        operation=operation,
        patch=patch,
        evidence_pack=evidence_pack,
        extraction=world.extraction,
        snapshot=world.snapshot,
    )

    assert revised_payload["title"] == expected_title
    assert synthesis_revision_module._canonical_bytes(revised_payload["sections"]) == (
        synthesis_revision_module._canonical_bytes(payload["sections"])
    )
    assert revised_payload["timeline"] == payload["timeline"]
    assert revised_payload["source_notes"] == payload["source_notes"]
    assert revised_payload["uncertainties"] == payload["uncertainties"]


def test_targeted_revision_wire_parses_typed_refusal_and_rejects_bad_hash() -> None:
    refusal = synthesis_revision_module._parse_wire_patch(
        "@@REFUSAL@@\n"
        "code: revision_not_applicable\n"
        "recommended_restart_stage: SYNTHESIS\n"
        "reason: The request requires a different source scope.\n"
        "@@END@@"
    )
    assert refusal.refusal is not None
    assert refusal.refusal.code.value == "revision_not_applicable"
    assert refusal.refusal.recommended_restart_stage is None
    assert refusal.refusal.refusal_reason.value == "model_declined"
    assert refusal.refusal.next_safe_action

    with pytest.raises(synthesis_revision_module.TargetedSynthesisRevisionValidationError):
        synthesis_revision_module._parse_wire_patch(
            "@@TARGET@@\nsynthesis.title\n@@ACTION@@\nrewrite_title\n"
            "@@BASE_ARTIFACT_HASH@@\ninvalid\n@@BEFORE_HASH@@\n"
            f"{'a' * 64}\n@@AFTER@@\nTITLE: changed\n@@RATIONALE@@\nreason"
        )


class _RevisionMemoryBlobStore:
    def __init__(self) -> None:
        self.payloads: dict[UUID, dict[str, object]] = {}
        self.bytes: dict[UUID, bytes] = {}

    def add_json(self, payload: dict[str, object]) -> UUID:
        blob_id = uuid4()
        self.payloads[blob_id] = payload
        self.bytes[blob_id] = synthesis_revision_module._canonical_bytes(payload)
        return blob_id

    async def read_json(self, blob_id: UUID) -> dict[str, object]:
        return self.payloads[blob_id]

    async def read_bytes(self, blob_id: UUID, **kwargs: object) -> bytes:
        del kwargs
        return self.bytes[blob_id]

    async def store_stage_payloads(
        self,
        *,
        raw: str | None = None,
        canonical: dict[str, object] | None = None,
        rendered: str | None = None,
    ) -> tuple[UUID | None, UUID | None, UUID | None]:
        raw_id = uuid4() if raw is not None else None
        if raw_id is not None:
            self.bytes[raw_id] = raw.encode("utf-8")
        canonical_id = self.add_json(canonical) if canonical is not None else None
        rendered_id = uuid4() if rendered is not None else None
        if rendered_id is not None:
            self.bytes[rendered_id] = rendered.encode("utf-8")
        return raw_id, canonical_id, rendered_id


class _MemoryWorkspaceSnapshotRepository:
    def __init__(self) -> None:
        self.records: list[Any] = []

    async def get_by_pin(self, run_id: UUID, pin_hash: str) -> Any | None:
        return next(
            (
                record
                for record in self.records
                if record.production_run_id == run_id and record.workspace_pin_hash == pin_hash
            ),
            None,
        )

    async def append_if_absent(self, record: Any) -> Any:
        existing = await self.get_by_pin(record.production_run_id, record.workspace_pin_hash)
        if existing is not None:
            return existing
        self.records.append(record)
        return record

    async def latest_for_run(self, run_id: UUID) -> Any | None:
        return next(
            (record for record in reversed(self.records) if record.production_run_id == run_id),
            None,
        )


class _RevisionArtifactRepository:
    def __init__(self, artifacts: tuple[ProductionArtifact, ...]) -> None:
        self.artifacts = list(artifacts)
        self.workspace_snapshots = _MemoryWorkspaceSnapshotRepository()

    async def get(self, artifact_id: UUID) -> ProductionArtifact | None:
        return next((item for item in self.artifacts if item.id == artifact_id), None)

    async def list_for_run(self, run_id: UUID) -> list[ProductionArtifact]:
        return [item for item in self.artifacts if item.production_run_id == run_id]

    async def get_current(self, run_id: UUID, stage: str) -> ProductionArtifact | None:
        candidates = [
            item
            for item in self.artifacts
            if item.production_run_id == run_id
            and item.stage.value == stage
            and item.status is ProductionArtifactStatus.VERIFIED
        ]
        return max(candidates, key=lambda item: item.version, default=None)

    async def get_current_for_revision(self, run_id: UUID, stage: str) -> ProductionArtifact | None:
        return await self.get_current(run_id, stage)

    async def find_reusable(self, **kwargs: object) -> None:
        del kwargs
        return None

    async def append(self, artifact: ProductionArtifact) -> None:
        self.artifacts.append(artifact)

    async def mark_stages_stale(self, run_id: UUID, stages: set[str]) -> list[str]:
        changed: list[str] = []
        self.artifacts = [
            replace(item, status=ProductionArtifactStatus.STALE)
            if item.production_run_id == run_id
            and item.stage.value in stages
            and item.status is ProductionArtifactStatus.VERIFIED
            else item
            for item in self.artifacts
        ]
        changed.extend(sorted(stages))
        return changed

    async def mark_downstream_stale(self, run_id: UUID, stage: str) -> None:
        del run_id, stage


class _RevisionMemoryUow:
    def __init__(
        self,
        *,
        run: ProductionRun,
        snapshot: ProductionInputSnapshot,
        artifacts: _RevisionArtifactRepository,
        documents: MemorySourceDocuments,
        repair_decisions: tuple[ProductionRepairDecision, ...] = (),
        routing_decision: ProductionRoutingDecisionV1 | None = None,
    ) -> None:
        self.subjects = SimpleNamespace(
            get=lambda subject_id: _async_value(
                SimpleNamespace(id=subject_id) if subject_id == run.subject_id else None
            )
        )
        self.production_runs = SimpleNamespace(
            get_current_for_subject=lambda subject_id: _async_value(
                run if subject_id == run.subject_id else None
            ),
            get_for_update=lambda run_id: _async_value(run if run_id == run.id else None),
            lock_creation_for_subject=lambda _subject_id: _async_value(None),
        )
        self.production_input_snapshots = SimpleNamespace(
            get_by_run=lambda run_id: _async_value(snapshot if run_id == run.id else None)
        )
        self.production_artifacts = artifacts
        self.editorial_workspace_snapshots = artifacts.workspace_snapshots
        self.editorial_proposal_impacts = SimpleNamespace(
            latest_for_run=lambda _run_id: _async_value(None)
        )
        self.publication_renders = SimpleNamespace(
            get_latest_for_artifact=lambda _artifact_id: _async_value(None)
        )
        self.production_routing_decisions = SimpleNamespace(
            get=lambda decision_id: _async_value(
                routing_decision
                if routing_decision is not None and decision_id == routing_decision.decision_id
                else None
            )
        )
        self.production_repair_decisions = SimpleNamespace(
            effective_decisions=lambda edition_id, subject_id: _async_value(
                tuple(
                    decision
                    for decision in repair_decisions
                    if decision.edition_id == edition_id
                    and (subject_id is None or decision.subject_id == subject_id)
                )
            )
        )
        self.source_documents = documents
        self.source_collections = MemorySourceCollections()

    async def __aenter__(self) -> _RevisionMemoryUow:
        return self

    async def __aexit__(self, *args: object) -> None:
        del args

    async def commit(self) -> None:
        return None


async def _async_value(value: object) -> object:
    return value


class _FailOnceSynthesisWriter:
    def __init__(self, delegate: _SynthesisResultWriter) -> None:
        self.delegate = delegate
        self.calls = 0

    async def store_synthesis_result(
        self,
        *,
        run_id: UUID,
        subject_id: UUID,
        input_hash: str,
        synthesis: ProductionSynthesisV1,
        extraction: ProductionExtractionV1,
        raw_result: str | None,
        model_run_id: UUID | None,
        snapshot: ProductionInputSnapshot | None = None,
        publication_kind: PublicationKind = PublicationKind.ARTICLE,
        mode: SynthesisMode = SynthesisMode.FRESH,
        model_policy_version: str = "",
        routing_policy_version: str = "",
        projection_hash: str | None = None,
        diagnostics: Mapping[str, object] | None = None,
        metadata_extra: Mapping[str, object] | None = None,
        artifact_id: UUID | None = None,
        expected_current_artifact_id: UUID | None = None,
        expected_current_input_hash: str | None = None,
        expected_current_canonical_sha256: str | None = None,
        expected_routing_decision_id: UUID | None = None,
        expected_routing_decision_hash: str | None = None,
        stale_stages: set[str] | None = None,
        uow: object | None = None,
    ) -> ProductionArtifact:
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("simulated interruption after archived model response")
        return await self.delegate.store_synthesis_result(
            run_id=run_id,
            subject_id=subject_id,
            input_hash=input_hash,
            synthesis=synthesis,
            extraction=extraction,
            snapshot=snapshot,
            publication_kind=publication_kind,
            raw_result=raw_result,
            model_run_id=model_run_id,
            mode=mode,
            model_policy_version=model_policy_version,
            routing_policy_version=routing_policy_version,
            projection_hash=projection_hash,
            diagnostics=diagnostics,
            metadata_extra=metadata_extra,
            artifact_id=artifact_id,
            expected_current_artifact_id=expected_current_artifact_id,
            expected_current_input_hash=expected_current_input_hash,
            expected_current_canonical_sha256=expected_current_canonical_sha256,
            expected_routing_decision_id=expected_routing_decision_id,
            expected_routing_decision_hash=expected_routing_decision_hash,
            stale_stages=stale_stages,
            uow=uow,
        )


class _SynthesisResultWriter(Protocol):
    async def store_synthesis_result(
        self,
        *,
        run_id: UUID,
        subject_id: UUID,
        input_hash: str,
        synthesis: ProductionSynthesisV1,
        extraction: ProductionExtractionV1,
        raw_result: str | None,
        model_run_id: UUID | None,
        snapshot: ProductionInputSnapshot | None = None,
        publication_kind: PublicationKind = PublicationKind.ARTICLE,
        mode: SynthesisMode = SynthesisMode.FRESH,
        model_policy_version: str = "",
        routing_policy_version: str = "",
        projection_hash: str | None = None,
        diagnostics: Mapping[str, object] | None = None,
        metadata_extra: Mapping[str, object] | None = None,
        artifact_id: UUID | None = None,
        expected_current_artifact_id: UUID | None = None,
        expected_current_input_hash: str | None = None,
        expected_current_canonical_sha256: str | None = None,
        expected_routing_decision_id: UUID | None = None,
        expected_routing_decision_hash: str | None = None,
        stale_stages: set[str] | None = None,
        uow: object | None = None,
    ) -> ProductionArtifact: ...


@pytest.mark.asyncio
async def test_synthesis_revision_recovers_existing_model_run_without_resubmission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cti_app.application.production_source_additions import (
        SourceAdditionArtifactPreview,
        SourceAdditionPreview,
    )
    from cti_app.application.production_stages import (
        EditorialEnrichmentService,
        SynthesisService,
    )
    from cti_app.application.production_synthesis import ProductionSynthesisService
    from cti_app.application.production_synthesis_revision import (
        ProductionSynthesisRevisionService,
    )
    from cti_app.domain.production_editorial_revision import (
        TargetedEditorialRevisionConflictError,
    )

    world, base, _, _ = _targeted_article_revision_fixture()
    failed_source_url = "https://example.com/failed-counter-analysis"
    failed_source_error = "extraction_source_output_invalid"
    world.extraction = replace(
        world.extraction,
        omitted_sources=(
            ProductionExtractionOmissionV1(
                canonical_url=failed_source_url,
                tier=ProductionReferenceTier.SUPPORTING,
                collection_state=CollectionState.ARCHIVED,
                reason=ProductionExtractionOmissionReason.SOURCE_EXTRACTION_FAILED,
                error_code=failed_source_error,
            ),
        ),
    )
    base = replace(base, extraction_hash=canonical_extraction_hash(world.extraction))
    base_payload = production_synthesis_to_json(base)
    artifact_store = _RevisionMemoryBlobStore()
    extraction_blob = artifact_store.add_json(production_extraction_to_json(world.extraction))
    synthesis_blob = artifact_store.add_json(base_payload)
    reference_corpus = ProductionReferenceCorpusV1(
        schema_version=1,
        subject_id=world.snapshot.subject_id,
        research_date=world.snapshot.research_date,
        production_input_hash=world.snapshot.input_hash,
        research_status=ProductionReferenceResearchStatus.COMPLETED,
        sources=(
            *(
                ProductionReferenceSourceV1(
                    canonical_url=source.canonical_url,
                    tier=source.tier,
                    kind=source.kind,
                    role=source.role,
                    title="Archived test source",
                    publisher="Test publisher",
                    published_at=None,
                    source_collection_id=None,
                    source_document_id=source.source_document_id,
                    discovery_candidate_ids=(),
                    collection_state=CollectionState.ARCHIVED,
                    content_sha256=source.content_sha256,
                    relevance_reason=None,
                    proposed_by_model=False,
                    eligible_for_extraction=True,
                    editorial_role=source.editorial_role,
                )
                for source in world.extraction.sources
            ),
            ProductionReferenceSourceV1(
                canonical_url=failed_source_url,
                tier=ProductionReferenceTier.SUPPORTING,
                kind=ProductionReferenceKind.PUBLICATION,
                role=SourceRole.PRIMARY,
                title="Counter analysis",
                publisher="Test publisher",
                published_at=None,
                source_collection_id=None,
                source_document_id=uuid4(),
                discovery_candidate_ids=(),
                collection_state=CollectionState.ARCHIVED,
                content_sha256="e" * 64,
                relevance_reason=None,
                proposed_by_model=False,
                eligible_for_extraction=True,
                editorial_role=ProductionEditorialRole.COUNTER_ANALYSIS,
            ),
        ),
        warnings=(),
    )
    references_blob = artifact_store.add_json(production_reference_corpus_to_json(reference_corpus))
    references_artifact = ProductionArtifact(
        production_run_id=world.run.id,
        subject_id=world.snapshot.subject_id,
        stage=ProductionArtifactStage.REFERENCES,
        version=1,
        input_hash="c" * 64,
        status=ProductionArtifactStatus.VERIFIED,
        canonical_blob_id=references_blob,
    )
    extraction_artifact = ProductionArtifact(
        production_run_id=world.run.id,
        subject_id=world.snapshot.subject_id,
        stage=ProductionArtifactStage.EXTRACTION,
        version=1,
        input_hash=EXTRACTION_ARTIFACT_HASH,
        status=ProductionArtifactStatus.VERIFIED,
        canonical_blob_id=extraction_blob,
    )
    base_artifact = ProductionArtifact(
        production_run_id=world.run.id,
        subject_id=world.snapshot.subject_id,
        stage=ProductionArtifactStage.SYNTHESIS,
        version=1,
        input_hash="0" * 64,
        status=ProductionArtifactStatus.VERIFIED,
        canonical_blob_id=synthesis_blob,
    )
    repair_key = repair_key_for_source_extraction_failure(
        edition_id=world.run.edition_id,
        subject_id=world.run.subject_id,
        source_url=failed_source_url,
        observed_artifact_id=extraction_artifact.id,
        observed_references_artifact_id=references_artifact.id,
        failure_code=failed_source_error,
    )
    effective_repair_decisions: list[ProductionRepairDecision] = []
    valid_waiver = ProductionRepairDecision(
        edition_id=world.run.edition_id,
        subject_id=world.run.subject_id,
        production_run_id=world.run.id,
        observed_artifact_id=extraction_artifact.id,
        observed_pipeline_generation=world.run.pipeline_generation,
        repair_key=repair_key,
        issue_kind=ProductionRepairIssueKind.SOURCE_EXTRACTION_FAILED,
        action=ProductionRepairAction.CONTINUE_WITHOUT_SOURCE,
        actor_id="test-analyst",
        reason="The failed source is acknowledged for this synthesis revision.",
        source_criticality=ProductionSourceCriticality.CRITICAL,
        criticality_reason=ProductionSourceCriticalityReason.COUNTER_ANALYSIS,
        failure_code=failed_source_error,
        criticality_policy_version=PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
    )
    repository = _RevisionArtifactRepository(
        (references_artifact, extraction_artifact, base_artifact)
    )

    def uow_factory() -> _RevisionMemoryUow:
        return _RevisionMemoryUow(
            run=world.run,
            snapshot=world.snapshot,
            artifacts=repository,
            documents=world.docs,
            repair_decisions=tuple(effective_repair_decisions),
        )

    policy = await build_synthesis_access_policy(
        world.snapshot, world.extraction, world.docs, MemorySourceCollections()
    )
    evidence_pack = build_synthesis_evidence_pack(world.snapshot, world.extraction)
    input_hash = synthesis_input_hash(
        world.snapshot,
        world.extraction,
        evidence_pack,
        synthesis_access_policy_hash(policy),
    )
    base_artifact = replace(base_artifact, input_hash=input_hash)
    repository.artifacts[-1] = base_artifact
    previous_publication = ProductionArtifact(
        production_run_id=world.run.id,
        subject_id=world.snapshot.subject_id,
        stage=ProductionArtifactStage.PUBLICATION,
        version=1,
        input_hash="f" * 64,
        status=ProductionArtifactStatus.VERIFIED,
        metadata={"input_artifacts": {"synthesis_artifact_id": str(base_artifact.id)}},
    )
    repository.artifacts.append(previous_publication)
    base_hash = hashlib.sha256(artifact_store.bytes[synthesis_blob]).hexdigest()
    before_hash = synthesis_revision_module._sha256(base.title)
    target_path = "synthesis.title"
    expected_title = f"[{world.snapshot.actor_or_campaign}] Updated FooRAT activity"
    wire = (
        "@@TARGET@@\n"
        f"{target_path}\n"
        "@@ACTION@@\nrewrite_title\n"
        "@@BASE_ARTIFACT_HASH@@\n"
        f"{base_hash}\n"
        "@@BEFORE_HASH@@\n"
        f"{before_hash}\n"
        "@@AFTER@@\n@@TITLE@@\n"
        f"{expected_title}\n"
        "@@END TITLE@@\n"
        "@@RATIONALE@@\nThe title retains the grounded actor group.\n"
        "@@END@@"
    )
    gateway = _RecordingGateway(lambda request: _succeeded(request, None, text=wire))
    persistence = SynthesisService(uow_factory, artifact_store)  # type: ignore[arg-type]
    writer = _FailOnceSynthesisWriter(persistence)
    synthesis_service = ProductionSynthesisService(
        uow_factory=uow_factory,  # type: ignore[arg-type]
        artifact_store=artifact_store,  # type: ignore[arg-type]
        model_gateway=gateway,  # type: ignore[arg-type]
        synthesis_service=writer,  # type: ignore[arg-type]
    )
    revision_service = ProductionSynthesisRevisionService(
        synthesis_service=synthesis_service,
        synthesis_persistence=writer,  # type: ignore[arg-type]
        enrichment_persistence=EditorialEnrichmentService(
            uow_factory,
            artifact_store,  # type: ignore[arg-type]
        ),
        publication_render_service=SimpleNamespace(),  # type: ignore[arg-type]
    )
    request = TargetedEditorialRevisionRequest(
        subject_id=world.snapshot.subject_id,
        base_artifact_id=base_artifact.id,
        base_version=base_artifact.version,
        base_input_hash=base_artifact.input_hash,
        base_canonical_sha256=base_hash,
        target=TargetedEditorialRevisionTarget(kind=TargetedEditorialRevisionTargetKind.TITLE),
        operation=TargetedEditorialRevisionOperation.REWRITE_TITLE,
        instruction="Correct the title to match the grounded actor group.",
        mode=TargetedEditorialRevisionMode.EXISTING_EVIDENCE_ONLY,
        requester="test-analyst",
    )

    preview_without_waiver = await revision_service.preview(request)
    assert preview_without_waiver.expected_model_calls == 0
    refused_without_waiver = await revision_service.revise(request)
    assert refused_without_waiver.refusal is not None
    assert refused_without_waiver.refusal.recommended_restart_stage is ProductionStage.EXTRACTION
    assert not gateway.calls
    extension_without_waiver = await revision_service.preview(
        replace(request, mode=TargetedEditorialRevisionMode.ALLOW_SOURCE_EXTENSION)
    )
    assert extension_without_waiver.refusal is not None
    assert extension_without_waiver.refusal.recommended_restart_stage is ProductionStage.EXTRACTION

    # This row shape cannot be created by today's domain constructor, but older
    # or corrupt persisted rows still must not authorize a source waiver.
    reasonless_decision = object.__new__(ProductionRepairDecision)
    for field_name in ProductionRepairDecision.__dataclass_fields__:
        object.__setattr__(reasonless_decision, field_name, getattr(valid_waiver, field_name))
    object.__setattr__(reasonless_decision, "reason", None)
    effective_repair_decisions[:] = [reasonless_decision]
    refused_without_reason = await revision_service.revise(request)
    assert refused_without_reason.refusal is not None
    assert refused_without_reason.refusal.recommended_restart_stage is ProductionStage.EXTRACTION
    assert not gateway.calls

    effective_repair_decisions[:] = [
        replace(
            valid_waiver,
            observed_pipeline_generation=world.run.pipeline_generation + 1,
        )
    ]
    refused_stale_generation = await revision_service.revise(request)
    assert refused_stale_generation.refusal is not None
    assert refused_stale_generation.refusal.recommended_restart_stage is ProductionStage.EXTRACTION
    assert not gateway.calls

    effective_repair_decisions[:] = [replace(valid_waiver, observed_artifact_id=uuid4())]
    refused_stale_artifact = await revision_service.revise(request)
    assert refused_stale_artifact.refusal is not None
    assert refused_stale_artifact.refusal.recommended_restart_stage is ProductionStage.EXTRACTION
    assert not gateway.calls

    effective_repair_decisions[:] = [valid_waiver]
    preview = await revision_service.preview(request)
    assert preview.expected_model_calls == 1
    assert preview.stages_preserved == ("references", "extraction", "relevance_projection")
    assert preview.stages_invalidated == ("publication",)
    assert preview.stages_conditionally_rebased == ("editorial_enrichment",)
    assert preview.source_extension is False
    assert not gateway.calls
    stale_version_request = replace(request, base_version=request.base_version + 1)
    with pytest.raises(TargetedEditorialRevisionConflictError):
        await revision_service.revise(stale_version_request)
    assert not gateway.calls
    extension_request = replace(request, mode=TargetedEditorialRevisionMode.ALLOW_SOURCE_EXTENSION)
    extension_preview = await revision_service.preview(extension_request)
    assert extension_preview.source_extension is True
    assert extension_preview.expected_model_calls == 0
    assert extension_preview.refusal is not None
    assert extension_preview.refusal.code.value == "revision_not_applicable"
    refused = await revision_service.revise(extension_request)
    assert refused.refusal is not None
    assert refused.refusal.code.value == "revision_not_applicable"
    assert refused.refusal.recommended_restart_stage is ProductionStage.REFERENCES
    assert not gateway.calls
    with pytest.raises(RuntimeError, match="simulated interruption"):
        await revision_service.revise(request)
    assert len(gateway.calls) == 1

    result = await revision_service.revise(request)
    assert result.artifact is not None
    assert result.revision is not None
    assert result.publication_artifact is None
    assert await repository.get(previous_publication.id) == replace(
        previous_publication, status=ProductionArtifactStatus.STALE
    )
    assert len(gateway.calls) == 1
    assert result.revision["model_run_id"] == str(gateway.calls[0][0].run_id)
    assert result.revision["source_additions"] == []
    assert result.revision["critical_source_waivers"] == [
        {
            "repair_key": repair_key,
            "decision_id": str(valid_waiver.id),
            "issue_kind": ProductionRepairIssueKind.SOURCE_EXTRACTION_FAILED.value,
            "action": ProductionRepairAction.CONTINUE_WITHOUT_SOURCE.value,
            "actor": "test-analyst",
            "reason": valid_waiver.reason,
            "source_url": failed_source_url,
            "failure_code": failed_source_error,
            "observed_artifact_id": str(extraction_artifact.id),
            "observed_pipeline_generation": world.run.pipeline_generation,
            "criticality_policy_version": PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
        }
    ]
    lineage = await revision_service.lineage(result.artifact.id)
    assert len(lineage["revisions"]) == 1
    assert lineage["revisions"][0]["actor"] == "test-analyst"
    assert (
        lineage["revisions"][0]["critical_source_waivers"]
        == (result.revision["critical_source_waivers"])
    )
    assert (
        result.artifact.metadata["revision"]["critical_source_waivers"]
        == (result.revision["critical_source_waivers"])
    )
    assert result.artifact.metadata["paragraph_provenance"]

    replay = await revision_service.revise(request)
    assert replay.artifact is not None
    assert replay.artifact.id == result.artifact.id
    assert len(gateway.calls) == 1

    conflicting_request = replace(request, instruction="A different edit from the stale base.")
    with pytest.raises(TargetedEditorialRevisionConflictError):
        await revision_service.revise(conflicting_request)

    repository.artifacts[:] = [
        references_artifact,
        extraction_artifact,
        base_artifact,
        previous_publication,
    ]
    source_request_id = uuid4()
    additions_hash = "a" * 64
    addition_manifest = {
        "addition_id": str(uuid4()),
        "url": "https://example.test/nanodump",
        "source_document_id": str(uuid4()),
        "content_sha256": "b" * 64,
        "editorial_role": "context",
        "selection_criterion": "Reference for generic tool description",
    }
    projected_artifacts = tuple(
        SourceAdditionArtifactPreview(
            stage=stage,
            artifact_id=uuid4(),
            version=2,
            input_hash="c" * 64,
            canonical_sha256="d" * 64,
        )
        for stage in (
            ProductionArtifactStage.REFERENCES,
            ProductionArtifactStage.EXTRACTION,
            ProductionArtifactStage.RELEVANCE_PROJECTION,
        )
    )
    addition_preview = SourceAdditionPreview(
        production_run_id=world.run.id,
        request_id=source_request_id,
        pipeline_generation=world.run.pipeline_generation,
        source_additions=(addition_manifest,),
        source_additions_hash=additions_hash,
        base_artifacts=(),
        projected_artifacts=projected_artifacts,
        stages_preserved=("old_source_checkpoints",),
        stages_rebased=("references", "extraction", "relevance_projection"),
        stages_requiring_followup=("synthesis", "publication"),
        blockers=(),
        model_calls={"addition_extraction": {"made": 0, "remaining": 1}},
        ready=True,
    )

    class ReadySourceAdditionService:
        result = addition_preview

        async def preview(self, *, production_run_id: UUID, request_id: UUID):
            assert production_run_id == world.run.id
            assert request_id == source_request_id
            return self.result

    revision_service._source_addition_service = ReadySourceAdditionService()  # type: ignore[assignment]
    ready_request = replace(
        extension_request,
        source_addition_request_id=source_request_id,
        source_additions_hash=additions_hash,
        before_hash=before_hash,
    )
    ready_preview = await revision_service.preview(ready_request)
    assert ready_preview.refusal is None
    assert ready_preview.source_addition_ready is True
    assert ready_preview.source_additions == (addition_manifest,)
    assert ready_preview.source_additions_hash == additions_hash
    assert ready_preview.expected_model_calls == 2
    assert ready_preview.expected_model_calls_by_stage == {
        "addition_extraction": {"made": 0, "remaining": 1},
        "synthesis_revision": {"made": 0, "remaining": 1},
    }
    assert ready_preview.stages_rebased == (
        "references",
        "extraction",
        "relevance_projection",
    )
    assert ready_preview.stages_invalidated == ("publication",)
    assert ready_preview.historical_artifacts_preserved is True
    identity = revision_service._request_identity_payload(ready_request)
    assert identity["source_additions_hash"] == additions_hash
    assert identity["before_hash"] == before_hash

    changed_manifest_preview = await revision_service.preview(
        replace(ready_request, source_additions_hash="e" * 64)
    )
    assert changed_manifest_preview.refusal is not None
    assert changed_manifest_preview.refusal.recommended_restart_stage is ProductionStage.REFERENCES
    assert changed_manifest_preview.expected_model_calls == 1
    changed_target_preview = await revision_service.preview(
        replace(ready_request, before_hash="f" * 64)
    )
    assert changed_target_preview.refusal is not None
    assert changed_target_preview.refusal.recommended_restart_stage is None
    assert changed_target_preview.refusal.refusal_reason.value == "revision_fence_changed"
    assert changed_target_preview.expected_model_calls == 1

    revision_service._source_addition_service.result = replace(
        addition_preview,
        model_calls={"addition_extraction": {"made": 1, "remaining": 0}},
    )

    async def existing_model_run(_run_id: UUID) -> object:
        return object()

    monkeypatch.setattr(gateway, "get_run", existing_model_run)
    cached_preview = await revision_service.preview(ready_request)
    assert cached_preview.expected_model_calls == 0
    assert cached_preview.expected_model_calls_by_stage == {
        "addition_extraction": {"made": 1, "remaining": 0},
        "synthesis_revision": {"made": 0, "remaining": 0},
    }


@pytest.mark.asyncio
async def test_canonical_no_change_archives_model_run_without_creating_artifacts() -> None:
    from cti_app.application.production_stages import EditorialEnrichmentService
    from cti_app.application.production_synthesis import ProductionSynthesisService
    from cti_app.application.production_synthesis_revision import (
        ProductionSynthesisRevisionService,
        TargetedSynthesisRevisionValidationError,
    )

    world, base, _, _ = _targeted_article_revision_fixture()
    base = replace(base, title=f"[{world.snapshot.actor_or_campaign}] FooRAT activity")
    artifact_store = _RevisionMemoryBlobStore()
    extraction_blob = artifact_store.add_json(production_extraction_to_json(world.extraction))
    synthesis_blob = artifact_store.add_json(production_synthesis_to_json(base))
    reference_corpus = ProductionReferenceCorpusV1(
        schema_version=1,
        subject_id=world.snapshot.subject_id,
        research_date=world.snapshot.research_date,
        production_input_hash=world.snapshot.input_hash,
        research_status=ProductionReferenceResearchStatus.COMPLETED,
        sources=tuple(
            ProductionReferenceSourceV1(
                canonical_url=source.canonical_url,
                tier=source.tier,
                kind=source.kind,
                role=source.role,
                title="Archived test source",
                publisher="Test publisher",
                published_at=None,
                source_collection_id=None,
                source_document_id=source.source_document_id,
                discovery_candidate_ids=(),
                collection_state=CollectionState.ARCHIVED,
                content_sha256=source.content_sha256,
                relevance_reason=None,
                proposed_by_model=False,
                eligible_for_extraction=True,
                editorial_role=source.editorial_role,
            )
            for source in world.extraction.sources
        ),
        warnings=(),
    )
    references_blob = artifact_store.add_json(production_reference_corpus_to_json(reference_corpus))
    references_artifact = ProductionArtifact(
        production_run_id=world.run.id,
        subject_id=world.snapshot.subject_id,
        stage=ProductionArtifactStage.REFERENCES,
        version=1,
        input_hash="c" * 64,
        status=ProductionArtifactStatus.VERIFIED,
        canonical_blob_id=references_blob,
    )
    extraction_artifact = ProductionArtifact(
        production_run_id=world.run.id,
        subject_id=world.snapshot.subject_id,
        stage=ProductionArtifactStage.EXTRACTION,
        version=1,
        input_hash=EXTRACTION_ARTIFACT_HASH,
        status=ProductionArtifactStatus.VERIFIED,
        canonical_blob_id=extraction_blob,
    )
    base_artifact = ProductionArtifact(
        production_run_id=world.run.id,
        subject_id=world.snapshot.subject_id,
        stage=ProductionArtifactStage.SYNTHESIS,
        version=1,
        input_hash="0" * 64,
        status=ProductionArtifactStatus.VERIFIED,
        canonical_blob_id=synthesis_blob,
    )
    repository = _RevisionArtifactRepository(
        (references_artifact, extraction_artifact, base_artifact)
    )

    def uow_factory() -> _RevisionMemoryUow:
        return _RevisionMemoryUow(
            run=world.run,
            snapshot=world.snapshot,
            artifacts=repository,
            documents=world.docs,
        )

    policy = await build_synthesis_access_policy(
        world.snapshot, world.extraction, world.docs, MemorySourceCollections()
    )
    evidence_pack = build_synthesis_evidence_pack(world.snapshot, world.extraction)
    input_hash = synthesis_input_hash(
        world.snapshot,
        world.extraction,
        evidence_pack,
        synthesis_access_policy_hash(policy),
    )
    base_artifact = replace(
        base_artifact,
        input_hash=input_hash,
        metadata={"access_policy_hash": synthesis_access_policy_hash(policy)},
    )
    repository.artifacts[-1] = base_artifact
    base_hash = hashlib.sha256(artifact_store.bytes[synthesis_blob]).hexdigest()
    wire = (
        "@@TARGET@@\nsynthesis.title\n"
        "@@ACTION@@\nrewrite_title\n"
        f"@@BASE_ARTIFACT_HASH@@\n{base_hash}\n"
        f"@@BEFORE_HASH@@\n{synthesis_revision_module._sha256(base.title)}\n"
        f"@@AFTER@@\n{base.title}\n"
        "@@RATIONALE@@\nKeep the existing evidence-grounded title.\n@@END@@"
    )
    gateway = _RecordingGateway(lambda request: _succeeded(request, None, text=wire))
    writer = _RecordingSynthesisWriter()
    synthesis_service = ProductionSynthesisService(
        uow_factory=uow_factory,  # type: ignore[arg-type]
        artifact_store=artifact_store,  # type: ignore[arg-type]
        model_gateway=gateway,  # type: ignore[arg-type]
        synthesis_service=writer,  # type: ignore[arg-type]
    )
    revision_service = ProductionSynthesisRevisionService(
        synthesis_service=synthesis_service,
        synthesis_persistence=writer,  # type: ignore[arg-type]
        enrichment_persistence=EditorialEnrichmentService(
            uow_factory,
            artifact_store,  # type: ignore[arg-type]
        ),
        publication_render_service=SimpleNamespace(),  # type: ignore[arg-type]
    )
    request = TargetedEditorialRevisionRequest(
        subject_id=world.snapshot.subject_id,
        base_artifact_id=base_artifact.id,
        base_version=base_artifact.version,
        base_input_hash=input_hash,
        base_canonical_sha256=base_hash,
        target=TargetedEditorialRevisionTarget(kind=TargetedEditorialRevisionTargetKind.TITLE),
        operation=TargetedEditorialRevisionOperation.REWRITE_TITLE,
        instruction="Keep the title unchanged.",
        mode=TargetedEditorialRevisionMode.EXISTING_EVIDENCE_ONLY,
        requester="test-analyst",
    )
    before_artifact_ids = {artifact.id for artifact in repository.artifacts}

    with pytest.raises(TargetedSynthesisRevisionValidationError) as error:
        await revision_service.revise(request)

    assert error.value.reason_code == "revision_no_change"
    assert {artifact.id for artifact in repository.artifacts} == before_artifact_ids
    assert writer.calls == []
    assert len(gateway.runs) == 1
    model_run = next(iter(gateway.runs.values()))
    assert model_run.raw_output_reference in gateway.outputs
    assert all(artifact.model_run_id != model_run.id for artifact in repository.artifacts)


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_after_write", (False, True))
async def test_source_extension_uses_one_uow_and_rolls_back_promotion_on_revision_failure(
    monkeypatch: pytest.MonkeyPatch,
    fail_after_write: bool,
) -> None:
    from types import MethodType

    from cti_app.application.production_source_additions import SourceAdditionPromotionResult
    from cti_app.application.production_synthesis_revision import (
        ProductionSynthesisRevisionService,
        TargetedSynthesisRevisionResult,
    )

    world, _, _, _ = _targeted_revision_fixture()
    request = TargetedEditorialRevisionRequest(
        subject_id=world.snapshot.subject_id,
        base_artifact_id=uuid4(),
        base_version=1,
        base_input_hash="a" * 64,
        base_canonical_sha256="b" * 64,
        target=TargetedEditorialRevisionTarget(kind=TargetedEditorialRevisionTargetKind.TITLE),
        operation=TargetedEditorialRevisionOperation.REWRITE_TITLE,
        instruction="Add a sourced section about NanoDump.",
        mode=TargetedEditorialRevisionMode.ALLOW_SOURCE_EXTENSION,
        requester="test-analyst",
        source_addition_request_id=uuid4(),
        source_additions_hash="c" * 64,
        before_hash="d" * 64,
    )
    committed: list[str] = []

    class AtomicMemoryUow:
        def __init__(self) -> None:
            self.pending: list[str] = []
            self.commit_calls = 0
            self.rollback_calls = 0
            self.production_runs = SimpleNamespace(
                get_current_for_subject=lambda subject_id: _async_value(
                    world.run if subject_id == world.run.subject_id else None
                )
            )
            self.production_artifacts = _RevisionArtifactRepository(())

        async def __aenter__(self) -> AtomicMemoryUow:
            return self

        async def __aexit__(self, *args: object) -> None:
            del args

        async def commit(self) -> None:
            self.commit_calls += 1
            committed.extend(self.pending)

        async def rollback(self) -> None:
            self.rollback_calls += 1
            self.pending.clear()

    uows: list[AtomicMemoryUow] = []

    def uow_factory() -> AtomicMemoryUow:
        uow = AtomicMemoryUow()
        uows.append(uow)
        return uow

    class FakeSourceAdditionService:
        promotion_uow: AtomicMemoryUow | None = None

        async def promote(
            self, uow: AtomicMemoryUow, *, production_run_id: UUID, request_id: UUID
        ) -> SourceAdditionPromotionResult:
            assert production_run_id == world.run.id
            assert request_id == request.source_addition_request_id
            self.promotion_uow = uow
            uow.pending.extend(("REFERENCES", "EXTRACTION", "RELEVANCE_PROJECTION"))
            return SourceAdditionPromotionResult(
                production_run_id=production_run_id,
                request_id=request_id,
                artifacts=(),
                source_additions_hash=request.source_additions_hash or "",
                already_promoted=False,
            )

    source_addition_service = FakeSourceAdditionService()
    revision_service = ProductionSynthesisRevisionService(
        synthesis_service=SimpleNamespace(_uow_factory=uow_factory),  # type: ignore[arg-type]
        synthesis_persistence=SimpleNamespace(),  # type: ignore[arg-type]
        enrichment_persistence=SimpleNamespace(),  # type: ignore[arg-type]
        publication_render_service=SimpleNamespace(),  # type: ignore[arg-type]
        source_addition_service=source_addition_service,  # type: ignore[arg-type]
    )

    async def fail_after_revision_write(
        self: ProductionSynthesisRevisionService,
        uow: AtomicMemoryUow,
        revision_request: TargetedEditorialRevisionRequest,
        *,
        source_addition_promotion: SourceAdditionPromotionResult | None = None,
    ) -> TargetedSynthesisRevisionResult:
        assert revision_request is request
        assert source_addition_promotion is not None
        uow.pending.append("SYNTHESIS")
        if fail_after_write:
            raise RuntimeError("simulated synthesis failure after source promotion")
        return TargetedSynthesisRevisionResult(
            artifact=None,
            publication_artifact=None,
            revision=None,
        )

    monkeypatch.setattr(
        revision_service,
        "_revise_in_uow_impl",
        MethodType(fail_after_revision_write, revision_service),
    )

    if fail_after_write:
        with pytest.raises(RuntimeError, match="after source promotion"):
            await revision_service.revise(request)
    else:
        result = await revision_service.revise(request)
        assert result.refusal is None

    assert source_addition_service.promotion_uow is uows[1]
    assert uows[1].commit_calls == (0 if fail_after_write else 1)
    assert uows[1].rollback_calls == (1 if fail_after_write else 0)
    assert uows[1].pending == (
        []
        if fail_after_write
        else [
            "REFERENCES",
            "EXTRACTION",
            "RELEVANCE_PROJECTION",
            "SYNTHESIS",
        ]
    )
    assert committed == ([] if fail_after_write else uows[1].pending)

    if fail_after_write:
        fence_service = ProductionSynthesisRevisionService(
            synthesis_service=SimpleNamespace(_uow_factory=uow_factory),  # type: ignore[arg-type]
            synthesis_persistence=SimpleNamespace(),  # type: ignore[arg-type]
            enrichment_persistence=SimpleNamespace(),  # type: ignore[arg-type]
            publication_render_service=SimpleNamespace(),  # type: ignore[arg-type]
        )
        fence_uow = uow_factory()
        mismatched_promotion = SourceAdditionPromotionResult(
            production_run_id=world.run.id,
            request_id=request.source_addition_request_id or uuid4(),
            artifacts=(),
            source_additions_hash="e" * 64,
            already_promoted=False,
        )
        fenced = await fence_service.revise_in_uow(
            fence_uow,
            request,
            source_addition_promotion=mismatched_promotion,
        )
        assert fenced.refusal is not None
        assert fenced.refusal.code.value == "revision_not_applicable"
        assert fence_uow.commit_calls == 0
        assert fence_uow.rollback_calls == 1
        assert fence_uow.pending == []


@pytest.mark.asyncio
async def test_targeted_revision_lineage_walks_title_section_attribution_chain() -> None:
    from cti_app.application.production_synthesis_revision import (
        ProductionSynthesisRevisionService,
    )

    world, base, evidence_pack, _ = _targeted_revision_fixture()
    artifact_store = _RevisionMemoryBlobStore()
    payload = production_synthesis_to_json(base)
    initial = ProductionArtifact(
        production_run_id=world.run.id,
        subject_id=world.snapshot.subject_id,
        stage=ProductionArtifactStage.SYNTHESIS,
        version=1,
        input_hash="d" * 64,
        status=ProductionArtifactStatus.VERIFIED,
        canonical_blob_id=artifact_store.add_json(payload),
    )
    artifacts = [initial]
    prior = initial
    uncertainty_handle = next(
        str(item["handle"])
        for item in evidence_pack.narrative_evidence
        if "Attribution remains uncertain." in json.dumps(item, ensure_ascii=False)
    )
    editorial_group = world.snapshot.actor_or_campaign
    steps = (
        (
            TargetedEditorialRevisionOperation.REWRITE_TITLE,
            TargetedEditorialRevisionTarget(kind=TargetedEditorialRevisionTargetKind.TITLE),
            f"@@TITLE@@\n[{editorial_group}] Corrected FooRAT activity\n@@END TITLE@@",
            "Correct the title to match the grounded actor group.",
        ),
        (
            TargetedEditorialRevisionOperation.RENAME_SECTION,
            TargetedEditorialRevisionTarget(
                kind=TargetedEditorialRevisionTargetKind.SECTION,
                stable_ids=(synthesis_revision_module._section_id(payload["sections"][1]),),
            ),
            "@@HEADING@@\nObserved facts\n@@END HEADING@@",
            "Name the section accurately.",
        ),
        (
            TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
            TargetedEditorialRevisionTarget(
                kind=TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH,
                stable_ids=(
                    synthesis_revision_module._paragraph_id(
                        payload["sections"][2]["paragraphs"][0]
                    ),
                ),
                parent_id=synthesis_revision_module._section_id(payload["sections"][2]),
            ),
            "@@SECTION overview S001@@\n@@CLAIM C001@@\n"
            f"EVIDENCE: {uncertainty_handle}\n"
            "TEXT: Attribution remains uncertain.\n@@END SECTION@@",
            "Preserve the evidenced uncertainty about attribution.",
        ),
    )
    for offset, (operation, target, after, instruction) in enumerate(steps, start=1):
        patch = _targeted_wire_patch(payload, target, operation, after)
        revised, revised_payload, before_hash = synthesis_revision_module._apply_wire_patch(
            base_synthesis=base,
            base_payload=payload,
            target=target,
            operation=operation,
            patch=patch,
            evidence_pack=evidence_pack,
            extraction=world.extraction,
            snapshot=world.snapshot,
        )
        artifact_id = uuid4()
        base_hash = hashlib.sha256(artifact_store.bytes[prior.canonical_blob_id]).hexdigest()
        revision = {
            "revision_id": str(artifact_id),
            "base_artifact_id": str(prior.id),
            "base_artifact_hash": base_hash,
            "target": target.to_json(),
            "target_path": patch.target,
            "operation": operation.value,
            "request": instruction,
            "mode": TargetedEditorialRevisionMode.EXISTING_EVIDENCE_ONLY.value,
            "actor": "test-analyst",
            "model_run_id": str(uuid4()),
            "prompt_version": synthesis_revision_module.SYNTHESIS_TARGETED_REVISION_PROMPT_VERSION,
            "contract_version": (
                synthesis_revision_module.SYNTHESIS_TARGETED_REVISION_CONTRACT_VERSION
            ),
            "parser_version": synthesis_revision_module.TARGETED_SYNTHESIS_REVISION_PARSER_VERSION,
            "validator_version": (
                synthesis_revision_module.TARGETED_SYNTHESIS_REVISION_VALIDATOR_VERSION
            ),
            "evidence_refs": ProductionSynthesisRevisionService._revision_evidence_refs(
                payload, revised_payload
            ),
            "source_additions": [],
            "before_hash": before_hash,
            "after_hash": synthesis_revision_module._sha256(revised_payload),
            "created_at": f"2026-10-08T00:00:0{offset}Z",
            "result_artifact_id": str(artifact_id),
        }
        provenance = ProductionSynthesisRevisionService._paragraph_provenance(
            prior, payload, revised_payload, artifact_id
        )
        result = ProductionArtifact(
            id=artifact_id,
            production_run_id=world.run.id,
            subject_id=world.snapshot.subject_id,
            stage=ProductionArtifactStage.SYNTHESIS,
            version=prior.version + 1,
            input_hash=prior.input_hash,
            status=ProductionArtifactStatus.VERIFIED,
            canonical_blob_id=artifact_store.add_json(revised_payload),
            metadata={"revision": revision, "paragraph_provenance": provenance},
        )
        artifacts.append(result)
        prior = result
        base = revised
        payload = revised_payload

    repository = _RevisionArtifactRepository(tuple(artifacts))

    def uow_factory() -> _RevisionMemoryUow:
        return _RevisionMemoryUow(
            run=world.run,
            snapshot=world.snapshot,
            artifacts=repository,
            documents=world.docs,
        )

    service = ProductionSynthesisRevisionService(
        synthesis_service=SimpleNamespace(_uow_factory=uow_factory),  # type: ignore[arg-type]
        synthesis_persistence=SimpleNamespace(),  # type: ignore[arg-type]
        enrichment_persistence=SimpleNamespace(),  # type: ignore[arg-type]
        publication_render_service=SimpleNamespace(),  # type: ignore[arg-type]
    )

    lineage = await service.lineage(artifacts[-1].id)

    assert [item["operation"] for item in lineage["revisions"]] == [
        "rewrite_paragraph",
        "rename_section",
        "rewrite_title",
    ]
    assert [item["base_artifact_id"] for item in lineage["revisions"]] == [
        str(artifacts[2].id),
        str(artifacts[1].id),
        str(artifacts[0].id),
    ]
    assert all(
        {
            "revision_id",
            "base_artifact_hash",
            "target",
            "request",
            "mode",
            "actor",
            "model_run_id",
            "prompt_version",
            "contract_version",
            "parser_version",
            "validator_version",
            "evidence_refs",
            "source_additions",
            "created_at",
            "result_artifact_id",
        }
        <= item.keys()
        for item in lineage["revisions"]
    )
    final_provenance = lineage["paragraph_provenance"]
    final_payload = await artifact_store.read_json(artifacts[-1].canonical_blob_id)
    final_lead = cast(list[dict[str, object]], final_payload["lead"])
    final_sections = cast(list[dict[str, object]], final_payload["sections"])
    current_paragraph_ids = {
        synthesis_revision_module._paragraph_id(item)
        for item in (
            *final_lead,
            *(
                paragraph
                for section in final_sections
                for paragraph in cast(list[dict[str, object]], section["paragraphs"])
            ),
        )
    }
    assert current_paragraph_ids <= final_provenance.keys()
    assert sum(item["origin"] == "initial" for item in final_provenance.values()) >= 1
    revised_attribution_id = synthesis_revision_module._paragraph_id(
        final_payload["sections"][2]["paragraphs"][0]
    )
    assert final_provenance[revised_attribution_id] == {
        "origin": "revision",
        "artifact_id": str(artifacts[-1].id),
        "revision_id": str(artifacts[-1].id),
    }
    assert final_payload["sections"][2]["paragraphs"][0]["text"] == (
        "Attribution remains uncertain."
    )


@pytest.mark.asyncio
async def test_source_extension_lineage_v1_to_v2_to_v3_keeps_source_provenance() -> None:
    from cti_app.application.production_synthesis_revision import (
        ProductionSynthesisRevisionService,
    )

    world, base, _, _ = _targeted_revision_fixture()
    added_source_id = uuid4()
    added_source = make_source(
        added_source_id,
        tier=ProductionReferenceTier.TECHNICAL,
        editorial_role=ProductionEditorialRole.CONTEXT,
        kind=ProductionReferenceKind.TECHNICAL_RESOURCE,
        indicators=(
            ExtractionIndicatorV1(
                value="NanoDump",
                artifact_type=ArtifactType.OTHER,
                indicator_status=ExtractionIndicatorStatus.CONTEXTUAL,
                context="NanoDump is a memory dumper.",
                evidence_quote="NanoDump is a memory dumper.",
                evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
                source_document_ids=(added_source_id,),
            ),
        ),
        url_suffix="nanodump-lineage",
    )
    extraction = _matched_extraction(world.snapshot, world.extraction.sources[0], added_source)
    source_ref = next(
        item
        for item in extraction_evidence_refs_v1(extraction)
        if item.source_document_id == added_source_id and item.kind is EvidenceKind.INDICATOR
    )
    synthesis_v2 = replace(
        base,
        extraction_hash=canonical_extraction_hash(extraction),
        sections=(
            *base.sections,
            SynthesisSectionV1(
                kind=SynthesisSectionKind.TECHNICAL,
                heading="Description de NanoDump",
                paragraphs=(
                    SynthesisParagraphV1(
                        text="NanoDump est un outil de dump mémoire.",
                        evidence_refs=(source_ref,),
                    ),
                ),
            ),
        ),
    )
    manifest_entry = {
        "addition_id": str(uuid4()),
        "url": "https://example.test/nanodump",
        "archive_sha256": "a" * 64,
        "collection_id": str(uuid4()),
        "source_document_id": str(added_source_id),
        "checkpoint_id": str(uuid4()),
        "extraction_id": str(uuid4()),
        "evidence_handles_added": [str(source_ref.evidence_key)],
        "selection_criterion": "Open reference for generic tool description",
        "selected_by": "test-analyst",
        "policy_versions": {"source_addition": "source-addition-v1"},
    }
    artifact_store = _RevisionMemoryBlobStore()
    payload_v1 = production_synthesis_to_json(base)
    payload_v2 = production_synthesis_to_json(synthesis_v2)
    artifact_v1 = ProductionArtifact(
        production_run_id=world.run.id,
        subject_id=world.snapshot.subject_id,
        stage=ProductionArtifactStage.SYNTHESIS,
        version=1,
        input_hash="1" * 64,
        status=ProductionArtifactStatus.VERIFIED,
        canonical_blob_id=artifact_store.add_json(payload_v1),
    )
    artifact_v2_id = uuid4()
    revision_v2 = {
        "revision_id": str(artifact_v2_id),
        "base_artifact_id": str(artifact_v1.id),
        "mode": TargetedEditorialRevisionMode.ALLOW_SOURCE_EXTENSION.value,
        "operation": "insert_section",
        "source_additions": [manifest_entry],
    }
    provenance_v2 = ProductionSynthesisRevisionService._paragraph_provenance(
        artifact_v1,
        payload_v1,
        payload_v2,
        artifact_v2_id,
        source_addition_document_ids=frozenset({added_source_id}),
    )
    artifact_v2 = ProductionArtifact(
        id=artifact_v2_id,
        production_run_id=world.run.id,
        subject_id=world.snapshot.subject_id,
        stage=ProductionArtifactStage.SYNTHESIS,
        version=2,
        input_hash="2" * 64,
        status=ProductionArtifactStatus.VERIFIED,
        canonical_blob_id=artifact_store.add_json(payload_v2),
        metadata={"revision": revision_v2, "paragraph_provenance": provenance_v2},
    )

    synthesis_v3 = replace(
        synthesis_v2,
        title=f"[{world.snapshot.actor_or_campaign}] FooRAT and NanoDump reference",
    )
    payload_v3 = production_synthesis_to_json(synthesis_v3)
    artifact_v3_id = uuid4()
    revision_v3 = {
        "revision_id": str(artifact_v3_id),
        "base_artifact_id": str(artifact_v2.id),
        "mode": TargetedEditorialRevisionMode.EXISTING_EVIDENCE_ONLY.value,
        "operation": "rewrite_title",
        "source_additions": [],
    }
    artifact_v3 = ProductionArtifact(
        id=artifact_v3_id,
        production_run_id=world.run.id,
        subject_id=world.snapshot.subject_id,
        stage=ProductionArtifactStage.SYNTHESIS,
        version=3,
        input_hash="3" * 64,
        status=ProductionArtifactStatus.VERIFIED,
        canonical_blob_id=artifact_store.add_json(payload_v3),
        metadata={
            "revision": revision_v3,
            "paragraph_provenance": ProductionSynthesisRevisionService._paragraph_provenance(
                artifact_v2, payload_v2, payload_v3, artifact_v3_id
            ),
        },
    )
    repository = _RevisionArtifactRepository((artifact_v1, artifact_v2, artifact_v3))

    def uow_factory() -> _RevisionMemoryUow:
        return _RevisionMemoryUow(
            run=world.run,
            snapshot=world.snapshot,
            artifacts=repository,
            documents=world.docs,
        )

    service = ProductionSynthesisRevisionService(
        synthesis_service=SimpleNamespace(_uow_factory=uow_factory),  # type: ignore[arg-type]
        synthesis_persistence=SimpleNamespace(),  # type: ignore[arg-type]
        enrichment_persistence=SimpleNamespace(),  # type: ignore[arg-type]
        publication_render_service=SimpleNamespace(),  # type: ignore[arg-type]
    )
    lineage = await service.lineage(artifact_v3.id)

    assert [artifact_v1.version, artifact_v2.version, artifact_v3.version] == [1, 2, 3]
    assert [item["operation"] for item in lineage["revisions"]] == [
        "rewrite_title",
        "insert_section",
    ]
    assert lineage["revisions"][1]["source_additions"] == [manifest_entry]
    assert lineage["revisions"][0]["source_additions"] == []
    nano_paragraph = payload_v3["sections"][-1]["paragraphs"][0]
    provenance = lineage["paragraph_provenance"][
        synthesis_revision_module._paragraph_id(nano_paragraph)
    ]
    assert provenance == {
        "origin": "revision",
        "artifact_id": str(artifact_v2.id),
        "revision_id": str(artifact_v2.id),
        "source_document_ids": [str(added_source_id)],
    }


def _targeted_operation_case(
    world: SimpleNamespace,
    operation: TargetedEditorialRevisionOperation,
    base: ProductionSynthesisV1,
    payload: dict[str, Any],
    handle: str,
) -> tuple[ProductionSynthesisV1, TargetedEditorialRevisionTarget, str]:
    section_ids = [synthesis_revision_module._section_id(item) for item in payload["sections"]]
    paragraph_ids = [
        synthesis_revision_module._paragraph_id(item)
        for item in payload["sections"][1]["paragraphs"]
    ]
    changed_claim = "The report identifies FooRAT."

    def section_wire(text: str, *, heading: str = "") -> str:
        heading_line = f"HEADING: {heading}\n" if heading else ""
        return (
            "@@SECTION overview S001@@\n"
            f"{heading_line}"
            "@@CLAIM C001@@\n"
            f"EVIDENCE: {handle}\n"
            f"TEXT: {text}\n"
            "@@END SECTION@@"
        )

    def claim_wire(text: str, *, lead: bool = False) -> str:
        if lead:
            return f"@@LEAD@@\n@@CLAIM L001@@\nEVIDENCE: {handle}\nTEXT: {text}"
        return section_wire(text)

    if operation is TargetedEditorialRevisionOperation.REWRITE_TITLE:
        expected_group = world.snapshot.actor_or_campaign
        return (
            base,
            TargetedEditorialRevisionTarget(kind=TargetedEditorialRevisionTargetKind.TITLE),
            f"@@TITLE@@\n[{expected_group}] Updated FooRAT activity\n@@END TITLE@@",
        )
    if operation is TargetedEditorialRevisionOperation.REWRITE_LEAD:
        return (
            base,
            TargetedEditorialRevisionTarget(kind=TargetedEditorialRevisionTargetKind.LEAD),
            claim_wire(changed_claim, lead=True),
        )
    if operation is TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH:
        return (
            base,
            TargetedEditorialRevisionTarget(
                kind=TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH,
                stable_ids=(paragraph_ids[0],),
                parent_id=section_ids[1],
            ),
            claim_wire(changed_claim),
        )
    if operation is TargetedEditorialRevisionOperation.INSERT_PARAGRAPH:
        return (
            base,
            TargetedEditorialRevisionTarget(
                kind=TargetedEditorialRevisionTargetKind.SECTION,
                stable_ids=(section_ids[1],),
                anchor_id=paragraph_ids[0],
                insert_after=True,
            ),
            claim_wire(changed_claim),
        )
    if operation is TargetedEditorialRevisionOperation.DELETE_PARAGRAPH:
        second = SynthesisParagraphV1(
            text="The report records FooRAT in the extra paragraph.",
            evidence_refs=base.sections[1].paragraphs[0].evidence_refs,
        )
        section = replace(base.sections[1], paragraphs=(*base.sections[1].paragraphs, second))
        base = replace(base, sections=(*base.sections[:1], section, *base.sections[2:]))
        payload.clear()
        payload.update(production_synthesis_to_json(base))
        section_ids = [synthesis_revision_module._section_id(item) for item in payload["sections"]]
        paragraph_id = synthesis_revision_module._paragraph_id(
            payload["sections"][1]["paragraphs"][0]
        )
        return (
            base,
            TargetedEditorialRevisionTarget(
                kind=TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH,
                stable_ids=(paragraph_id,),
                parent_id=section_ids[1],
            ),
            "EMPTY",
        )
    if operation is TargetedEditorialRevisionOperation.REWRITE_SECTION:
        return (
            base,
            TargetedEditorialRevisionTarget(
                kind=TargetedEditorialRevisionTargetKind.SECTION,
                stable_ids=(section_ids[1],),
            ),
            section_wire(changed_claim),
        )
    if operation is TargetedEditorialRevisionOperation.INSERT_SECTION:
        return (
            base,
            TargetedEditorialRevisionTarget(kind=TargetedEditorialRevisionTargetKind.SECTIONS),
            section_wire(changed_claim),
        )
    if operation is TargetedEditorialRevisionOperation.DELETE_SECTION:
        return (
            base,
            TargetedEditorialRevisionTarget(
                kind=TargetedEditorialRevisionTargetKind.SECTION,
                stable_ids=(section_ids[1],),
            ),
            "EMPTY",
        )
    if operation is TargetedEditorialRevisionOperation.MERGE_SECTIONS:
        return (
            base,
            TargetedEditorialRevisionTarget(
                kind=TargetedEditorialRevisionTargetKind.SECTIONS,
                stable_ids=(section_ids[0], section_ids[1]),
            ),
            section_wire(changed_claim),
        )
    if operation is TargetedEditorialRevisionOperation.SPLIT_SECTION:
        two_sections = (
            section_wire(changed_claim) + "\n@@SECTION overview S002@@\n@@CLAIM C002@@\n"
            f"EVIDENCE: {handle}\nTEXT: FooRAT was identified in the report.\n"
            "@@END SECTION@@"
        )
        return (
            base,
            TargetedEditorialRevisionTarget(
                kind=TargetedEditorialRevisionTargetKind.SECTION,
                stable_ids=(section_ids[1],),
            ),
            two_sections,
        )
    if operation is TargetedEditorialRevisionOperation.RENAME_SECTION:
        return (
            base,
            TargetedEditorialRevisionTarget(
                kind=TargetedEditorialRevisionTargetKind.SECTION,
                stable_ids=(section_ids[1],),
            ),
            "Observed facts",
        )
    raise AssertionError(f"Unhandled synthesis revision operation: {operation}")


@pytest.mark.parametrize(
    "operation",
    [
        TargetedEditorialRevisionOperation.REWRITE_TITLE,
        TargetedEditorialRevisionOperation.REWRITE_LEAD,
        TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
        TargetedEditorialRevisionOperation.INSERT_PARAGRAPH,
        TargetedEditorialRevisionOperation.DELETE_PARAGRAPH,
        TargetedEditorialRevisionOperation.REWRITE_SECTION,
        TargetedEditorialRevisionOperation.INSERT_SECTION,
        TargetedEditorialRevisionOperation.DELETE_SECTION,
        TargetedEditorialRevisionOperation.MERGE_SECTIONS,
        TargetedEditorialRevisionOperation.SPLIT_SECTION,
        TargetedEditorialRevisionOperation.RENAME_SECTION,
    ],
)
def test_targeted_revision_applies_every_synthesis_operation(
    operation: TargetedEditorialRevisionOperation,
) -> None:
    world, base, evidence_pack, handle = _targeted_revision_fixture()
    payload = production_synthesis_to_json(base)
    base, target, after = _targeted_operation_case(world, operation, base, payload, handle)
    patch = _targeted_wire_patch(payload, target, operation, after)

    revised, revised_payload, _ = synthesis_revision_module._apply_wire_patch(
        base_synthesis=base,
        base_payload=payload,
        target=target,
        operation=operation,
        patch=patch,
        evidence_pack=evidence_pack,
        extraction=world.extraction,
        snapshot=world.snapshot,
    )

    assert revised_payload == production_synthesis_to_json(revised)
    assert revised_payload["timeline"] == payload["timeline"]
    assert revised_payload["source_notes"] == payload["source_notes"]
    assert revised_payload["uncertainties"] == payload["uncertainties"]
    if operation is TargetedEditorialRevisionOperation.REWRITE_TITLE:
        assert revised.title.endswith("Updated FooRAT activity")
        assert synthesis_revision_module._canonical_bytes(revised_payload["sections"]) == (
            synthesis_revision_module._canonical_bytes(payload["sections"])
        )
    elif operation is TargetedEditorialRevisionOperation.REWRITE_LEAD:
        assert revised.lead[0].text == "The report identifies FooRAT."
        assert synthesis_revision_module._canonical_bytes(revised_payload["sections"]) == (
            synthesis_revision_module._canonical_bytes(payload["sections"])
        )
    elif operation is TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH:
        assert revised.sections[1].paragraphs[0].text == "The report identifies FooRAT."
    elif operation is TargetedEditorialRevisionOperation.REWRITE_SECTION:
        assert revised.sections[1].paragraphs[0].text == "The report identifies FooRAT."
    elif operation is TargetedEditorialRevisionOperation.INSERT_SECTION:
        assert len(revised.sections) == len(base.sections) + 1
    elif operation is TargetedEditorialRevisionOperation.DELETE_SECTION:
        assert len(revised.sections) == len(base.sections) - 1
    elif operation is TargetedEditorialRevisionOperation.MERGE_SECTIONS:
        assert len(revised.sections) == len(base.sections) - 1
    elif operation is TargetedEditorialRevisionOperation.SPLIT_SECTION:
        assert len(revised.sections) == len(base.sections) + 1
    elif operation is TargetedEditorialRevisionOperation.RENAME_SECTION:
        assert revised.sections[1].heading == "Observed facts"
    elif operation is TargetedEditorialRevisionOperation.INSERT_PARAGRAPH:
        assert len(revised.sections[1].paragraphs) == len(base.sections[1].paragraphs) + 1
    elif operation is TargetedEditorialRevisionOperation.DELETE_PARAGRAPH:
        assert len(revised.sections[1].paragraphs) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation",
    [
        TargetedEditorialRevisionOperation.REWRITE_TITLE,
        TargetedEditorialRevisionOperation.REWRITE_LEAD,
        TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
    ],
)
async def test_targeted_revision_persists_brief_metadata_timeline_and_assembles(
    operation: TargetedEditorialRevisionOperation,
) -> None:
    from cti_app.application.production_editorial_enrichment import (
        build_editorial_enrichment_evidence_pack,
        canonical_synthesis_hash,
        compute_editorial_enrichment_input_hash,
        editorial_enrichment_evidence_pack_hash,
    )
    from cti_app.application.production_stages import (
        EditorialEnrichmentService,
        SynthesisService,
    )
    from cti_app.application.production_synthesis_revision import (
        ProductionSynthesisRevisionService,
    )
    from cti_app.application.publication_assembly import PublicationAssemblyService
    from cti_app.domain.production_editorial_enrichment import (
        EDITORIAL_ENRICHMENT_V3_POLICY_VERSION,
        EditorialEnrichmentV1,
        editorial_enrichment_to_json,
    )

    world, base, _, _ = _targeted_revision_fixture()
    source = world.extraction.sources[0]
    snapshot = snapshot_with_core_source_metadata(
        world.snapshot,
        canonical_url=source.canonical_url,
        published_at=date(2026, 2, 15),
        title="Frozen report title",
        publisher="Frozen publisher",
    )
    reference_source = ProductionReferenceSourceV1(
        canonical_url=source.canonical_url,
        tier=source.tier,
        kind=source.kind,
        role=source.role,
        title="Frozen report title",
        publisher="Frozen publisher",
        published_at=date(2026, 2, 15),
        source_collection_id=None,
        source_document_id=source.source_document_id,
        discovery_candidate_ids=(snapshot.core_sources[0].discovery_candidate_id,),
        collection_state=CollectionState.ARCHIVED,
        content_sha256=source.content_sha256,
        relevance_reason=None,
        proposed_by_model=False,
        eligible_for_extraction=True,
        editorial_role=source.editorial_role,
    )
    references = ProductionReferenceCorpusV1(
        schema_version=1,
        subject_id=snapshot.subject_id,
        research_date=snapshot.research_date,
        production_input_hash=snapshot.input_hash,
        research_status=ProductionReferenceResearchStatus.COMPLETED,
        sources=(reference_source,),
        warnings=(),
    )
    extraction = replace(
        _matched_extraction(snapshot, source),
        references_corpus_hash=references_corpus_hash(references),
    )
    timeline_warnings: list[str] = []
    timeline = brief_timeline_from_extraction(
        extraction,
        (),
        snapshot=snapshot,
        warnings=timeline_warnings,
    )
    assert timeline is not None
    base = replace(
        base,
        production_input_hash=snapshot.input_hash,
        extraction_hash=canonical_extraction_hash(extraction),
        timeline=timeline,
        warnings=tuple(timeline_warnings),
    )
    evidence_pack = build_synthesis_evidence_pack(snapshot, extraction)
    handle = next(
        str(item["handle"])
        for item in evidence_pack.narrative_evidence
        if item.get("kind") == EvidenceKind.FACT.value
    )
    payload = production_synthesis_to_json(base)

    if operation is TargetedEditorialRevisionOperation.REWRITE_TITLE:
        target = TargetedEditorialRevisionTarget(kind=TargetedEditorialRevisionTargetKind.TITLE)
        after = f"@@TITLE@@\n[{snapshot.actor_or_campaign}] Updated FooRAT activity\n@@END TITLE@@"
    elif operation is TargetedEditorialRevisionOperation.REWRITE_LEAD:
        target = TargetedEditorialRevisionTarget(kind=TargetedEditorialRevisionTargetKind.LEAD)
        after = f"@@LEAD@@\n@@CLAIM L001@@\nEVIDENCE: {handle}\nTEXT: The report identifies FooRAT."
    else:
        section = payload["sections"][1]
        target = TargetedEditorialRevisionTarget(
            kind=TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH,
            stable_ids=(synthesis_revision_module._paragraph_id(section["paragraphs"][0]),),
            parent_id=synthesis_revision_module._section_id(section),
        )
        after = (
            "@@SECTION overview S001@@\n@@CLAIM C001@@\n"
            f"EVIDENCE: {handle}\nTEXT: The report identifies FooRAT.\n"
            "@@END SECTION@@"
        )
    patch = _targeted_wire_patch(payload, target, operation, after)
    wire = (
        f"@@TARGET@@\n{patch.target}\n"
        f"@@ACTION@@\n{operation.value}\n"
        f"@@BASE_ARTIFACT_HASH@@\n{patch.base_artifact_hash}\n"
        f"@@BEFORE_HASH@@\n{patch.before_hash}\n"
        f"@@AFTER@@\n{patch.after}\n"
        f"@@RATIONALE@@\n{patch.rationale}\n@@END@@"
    )

    route_id = uuid4()
    routing_decision = ProductionRoutingDecisionV1(
        decision_id=route_id,
        production_run_id=world.run.id,
        pipeline_generation=world.run.pipeline_generation,
        extraction_artifact_id=world.artifact.id,
        extraction_artifact_hash=canonical_extraction_hash(extraction),
        relevance_artifact_id=uuid4(),
        relevance_artifact_hash="f" * 64,
        input_hash="d" * 64,
        policy_version="test-publication-routing-v1",
        status=RoutingStatus.DECIDED,
        publication_kind=PublicationKind.BRIEF,
        reason_code=RoutingReasonCode.NO_SUBJECT_IOC,
        confirmed_ioc_count=0,
        contextual_ioc_count=0,
        ambiguous_ioc_count=0,
        critical_source_diagnostics=(),
        decided_at=datetime.now(UTC),
        decision_hash="e" * 64,
    )
    run = replace(world.run, routing_decision_id=route_id)
    projection = build_relevance_projection(snapshot, extraction)
    artifact_store = _RevisionMemoryBlobStore()
    references_artifact = ProductionArtifact(
        production_run_id=run.id,
        subject_id=snapshot.subject_id,
        stage=ProductionArtifactStage.REFERENCES,
        version=1,
        input_hash="c" * 64,
        status=ProductionArtifactStatus.VERIFIED,
        canonical_blob_id=artifact_store.add_json(production_reference_corpus_to_json(references)),
    )
    extraction_artifact = ProductionArtifact(
        production_run_id=run.id,
        subject_id=snapshot.subject_id,
        stage=ProductionArtifactStage.EXTRACTION,
        version=1,
        input_hash=EXTRACTION_ARTIFACT_HASH,
        status=ProductionArtifactStatus.VERIFIED,
        canonical_blob_id=artifact_store.add_json(production_extraction_to_json(extraction)),
    )
    projection_artifact = ProductionArtifact(
        production_run_id=run.id,
        subject_id=snapshot.subject_id,
        stage=ProductionArtifactStage.RELEVANCE_PROJECTION,
        version=1,
        input_hash=projection.input_hash,
        status=ProductionArtifactStatus.VERIFIED,
        canonical_blob_id=artifact_store.add_json(relevance_projection_to_json(projection)),
    )
    policy = await build_synthesis_access_policy(
        snapshot, extraction, world.docs, MemorySourceCollections()
    )
    policy_hash = synthesis_access_policy_hash(policy)
    input_hash = synthesis_input_hash(
        snapshot,
        extraction,
        evidence_pack,
        policy_hash,
        publication_kind=PublicationKind.BRIEF,
        routing_decision_hash=routing_decision.decision_hash,
        publication_routing_policy_version=routing_decision.policy_version,
    )
    base_blob = artifact_store.add_json(payload)
    base_artifact = ProductionArtifact(
        production_run_id=run.id,
        subject_id=snapshot.subject_id,
        stage=ProductionArtifactStage.SYNTHESIS,
        version=1,
        input_hash=input_hash,
        status=ProductionArtifactStatus.VERIFIED,
        canonical_blob_id=base_blob,
        metadata={
            "publication_kind": PublicationKind.BRIEF.value,
            "routing_decision_hash": routing_decision.decision_hash,
            "publication_routing_policy_version": routing_decision.policy_version,
            "relevance_projection_hash": projection.projection_hash,
        },
    )
    initial_enrichment_artifact = None
    if operation is TargetedEditorialRevisionOperation.REWRITE_TITLE:
        initial_enrichment = EditorialEnrichmentV1(
            schema_version=3,
            subject_id=snapshot.subject_id,
            production_input_hash=snapshot.input_hash,
            extraction_hash=canonical_extraction_hash(extraction),
            synthesis_hash=canonical_synthesis_hash(base),
            publication_language=snapshot.publication_language,
            enrichment_policy_version=EDITORIAL_ENRICHMENT_V3_POLICY_VERSION,
            tables=(),
            diagrams=(),
            charts=(),
            source_figures=(),
            annotations=(),
            warnings=(),
        )
        initial_enrichment_pack = build_editorial_enrichment_evidence_pack(
            snapshot, extraction, base, projection
        )
        initial_enrichment_evidence_hash = editorial_enrichment_evidence_pack_hash(
            initial_enrichment_pack
        )
        initial_enrichment_payload = editorial_enrichment_to_json(initial_enrichment)
        initial_enrichment_artifact = ProductionArtifact(
            production_run_id=run.id,
            subject_id=snapshot.subject_id,
            stage=ProductionArtifactStage.EDITORIAL_ENRICHMENT,
            version=1,
            input_hash=compute_editorial_enrichment_input_hash(
                extraction=extraction,
                synthesis=base,
                evidence_pack_hash=initial_enrichment_evidence_hash,
                access_policy_hash=policy_hash,
                projection_hash=projection.projection_hash,
                source_figure_inventory_hash=None,
            ),
            status=ProductionArtifactStatus.VERIFIED,
            canonical_blob_id=artifact_store.add_json(initial_enrichment_payload),
            metadata={
                "evidence_pack_hash": initial_enrichment_evidence_hash,
                "access_policy_hash": policy_hash,
                "source_figure_inventory_hash": None,
                "relevance_projection_hash": projection.projection_hash,
                "model_policy_version": "synthetic-model-policy",
                "routing_policy_version": "synthetic-routing-policy",
            },
        )
    repository = _RevisionArtifactRepository(
        tuple(
            item
            for item in (
                references_artifact,
                extraction_artifact,
                projection_artifact,
                base_artifact,
                initial_enrichment_artifact,
            )
            if item is not None
        )
    )

    def uow_factory() -> _RevisionMemoryUow:
        return _RevisionMemoryUow(
            run=run,
            snapshot=snapshot,
            artifacts=repository,
            documents=world.docs,
            routing_decision=routing_decision,
        )

    gateway = _RecordingGateway(lambda request: _succeeded(request, None, text=wire))
    synthesis_service = ProductionSynthesisService(
        uow_factory=uow_factory,  # type: ignore[arg-type]
        artifact_store=artifact_store,  # type: ignore[arg-type]
        model_gateway=gateway,  # type: ignore[arg-type]
        synthesis_service=SynthesisService(uow_factory, artifact_store),  # type: ignore[arg-type]
    )

    class _RecordingEffects:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        async def acquire_run_guard(self, _uow, production_run_id):
            return SimpleNamespace(production_run_id=production_run_id)

        async def lock_run_row(self, _uow, _guard):
            return run

        async def current_snapshot_in_uow(self, _uow, _subject_id):
            return SimpleNamespace(production_run_id=run.id)

        async def apply_after_writes(self, _uow, **values):
            self.calls.append(values)
            return SimpleNamespace(snapshot=values["base_snapshot"])

    effects = _RecordingEffects()

    async def render_preview(_artifact_id) -> None:
        return None

    revision_service = ProductionSynthesisRevisionService(
        synthesis_service=synthesis_service,
        synthesis_persistence=SynthesisService(uow_factory, artifact_store),
        enrichment_persistence=EditorialEnrichmentService(
            uow_factory,
            artifact_store,  # type: ignore[arg-type]
        ),
        publication_render_service=SimpleNamespace(render_preview=render_preview),  # type: ignore[arg-type]
        revision_effects=effects,  # type: ignore[arg-type]
    )
    request = TargetedEditorialRevisionRequest(
        subject_id=snapshot.subject_id,
        base_artifact_id=base_artifact.id,
        base_version=base_artifact.version,
        base_input_hash=base_artifact.input_hash,
        base_canonical_sha256=hashlib.sha256(artifact_store.bytes[base_blob]).hexdigest(),
        target=target,
        operation=operation,
        instruction="Make the requested editorial change while preserving the evidence timeline.",
        mode=TargetedEditorialRevisionMode.EXISTING_EVIDENCE_ONLY,
        requester="dev-analyst",
    )

    result = await revision_service.revise(request)
    assert result.artifact is not None
    assert len(effects.calls) == 1
    assert effects.calls[0]["actor_id"] == "dev-analyst"
    writes = effects.calls[0]["writes"]
    assert len(writes) == (2 if initial_enrichment_artifact is not None else 1)
    assert writes[-1].stage is (
        ProductionArtifactStage.EDITORIAL_ENRICHMENT
        if initial_enrichment_artifact is not None
        else ProductionArtifactStage.SYNTHESIS
    )
    assert result.artifact.metadata["publication_kind"] == PublicationKind.BRIEF.value
    assert result.artifact.metadata["routing_decision_hash"] == routing_decision.decision_hash
    assert result.artifact.canonical_blob_id is not None
    revised_payload = await artifact_store.read_json(result.artifact.canonical_blob_id)
    assert revised_payload["timeline"] == payload["timeline"]
    assert revised_payload["timeline"][0]["evidence_refs"][0]["kind"] == (
        EvidenceKind.SOURCE_METADATA.value
    )

    publication = await PublicationAssemblyService(artifact_store, repository).assemble_publication(
        run=run,
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=production_synthesis_from_json(revised_payload),
        editorial_enrichment=None,
        relevance_projection=projection,
        publication_kind=PublicationKind.BRIEF,
        routing_decision_hash=routing_decision.decision_hash,
        routing_policy_version=routing_decision.policy_version,
        metadata_extra={"input_artifacts": {"synthesis_artifact_id": str(result.artifact.id)}},
    )
    assert publication.artifact.canonical_blob_id is not None
    assembled_payload = await artifact_store.read_json(publication.artifact.canonical_blob_id)
    assembled_timeline = assembled_payload["base_publication"]["base_publication"][
        "base_publication"
    ]["timeline"]
    assert assembled_payload["base_publication"]["publication_kind"] == PublicationKind.BRIEF.value
    # C1 suppresses a brief chronology with only the publication-date event.
    # The revised synthesis above still proves that its canonical metadata event persisted.
    assert assembled_timeline == []


@pytest.mark.parametrize(
    "after",
    [
        "Observed facts",
        "HEADING: Observed facts",
        "@@HEADING@@\nObserved facts\n@@END HEADING@@",
    ],
)
def test_rename_section_accepts_plain_labeled_and_block_after(
    after: str,
) -> None:
    world, base, evidence_pack, _ = _targeted_revision_fixture()
    base = replace(
        base,
        sections=(
            *base.sections[:1],
            replace(base.sections[1], heading="FooRAT activity"),
            *base.sections[2:],
        ),
    )
    payload = production_synthesis_to_json(base)
    target = TargetedEditorialRevisionTarget(
        kind=TargetedEditorialRevisionTargetKind.SECTION,
        stable_ids=(synthesis_revision_module._section_id(payload["sections"][1]),),
    )
    patch = _targeted_wire_patch(
        payload, target, TargetedEditorialRevisionOperation.RENAME_SECTION, after
    )

    revised, revised_payload, _ = synthesis_revision_module._apply_wire_patch(
        base_synthesis=base,
        base_payload=payload,
        target=target,
        operation=TargetedEditorialRevisionOperation.RENAME_SECTION,
        patch=patch,
        evidence_pack=evidence_pack,
        extraction=world.extraction,
        snapshot=world.snapshot,
    )

    assert revised.sections[1].heading == "Observed facts"
    assert revised_payload["sections"][1]["heading"] == "Observed facts"


@pytest.mark.parametrize(
    ("heading", "claim_text", "accepted"),
    (
        (
            "Infrastructure et protocole C2",
            "Les opérateurs assurent le command-and-control via une infrastructure relais.",
            True,
        ),
        (
            "Communications C2 via CloudFront",
            "L'infrastructure command-and-control passe par CloudFront.",
            True,
        ),
        (
            "Communications C2 via CloudFront",
            "Les opérateurs assurent le command-and-control par un relais web.",
            False,
        ),
    ),
)
def test_rename_section_grounds_case_specific_terms_but_allows_generic_c2(
    heading: str, claim_text: str, accepted: bool
) -> None:
    world, base, evidence_pack, _ = _targeted_revision_fixture()
    section = base.sections[1]
    base = replace(
        base,
        sections=(
            *base.sections[:1],
            replace(
                section,
                paragraphs=(replace(section.paragraphs[0], text=claim_text),),
            ),
            *base.sections[2:],
        ),
    )
    payload = production_synthesis_to_json(base)
    target = TargetedEditorialRevisionTarget(
        kind=TargetedEditorialRevisionTargetKind.SECTION,
        stable_ids=(synthesis_revision_module._section_id(payload["sections"][1]),),
    )
    patch = _targeted_wire_patch(
        payload,
        target,
        TargetedEditorialRevisionOperation.RENAME_SECTION,
        heading,
    )

    if accepted:
        revised, _, _ = synthesis_revision_module._apply_wire_patch(
            base_synthesis=base,
            base_payload=payload,
            target=target,
            operation=TargetedEditorialRevisionOperation.RENAME_SECTION,
            patch=patch,
            evidence_pack=evidence_pack,
            extraction=world.extraction,
            snapshot=world.snapshot,
        )
        assert revised.sections[1].heading == heading
    else:
        with pytest.raises(
            synthesis_revision_module.TargetedSynthesisRevisionValidationError
        ) as error:
            synthesis_revision_module._apply_wire_patch(
                base_synthesis=base,
                base_payload=payload,
                target=target,
                operation=TargetedEditorialRevisionOperation.RENAME_SECTION,
                patch=patch,
                evidence_pack=evidence_pack,
                extraction=world.extraction,
                snapshot=world.snapshot,
            )
        assert error.value.reason_code == "synthesis_section_heading_invalid"


@pytest.mark.parametrize("after", ["", "HEADING:", "@@HEADING@@\n@@END HEADING@@"])
def test_rename_section_rejects_empty_after_or_heading(after: str) -> None:
    world, base, evidence_pack, _ = _targeted_revision_fixture()
    payload = production_synthesis_to_json(base)
    target = TargetedEditorialRevisionTarget(
        kind=TargetedEditorialRevisionTargetKind.SECTION,
        stable_ids=(synthesis_revision_module._section_id(payload["sections"][1]),),
    )
    patch = _targeted_wire_patch(
        payload, target, TargetedEditorialRevisionOperation.RENAME_SECTION, after
    )

    with pytest.raises(synthesis_revision_module.TargetedSynthesisRevisionValidationError) as error:
        synthesis_revision_module._apply_wire_patch(
            base_synthesis=base,
            base_payload=payload,
            target=target,
            operation=TargetedEditorialRevisionOperation.RENAME_SECTION,
            patch=patch,
            evidence_pack=evidence_pack,
            extraction=world.extraction,
            snapshot=world.snapshot,
        )

    assert error.value.reason_code == "revision_after_heading_missing"


@pytest.mark.parametrize(
    "operation",
    [
        TargetedEditorialRevisionOperation.REWRITE_TITLE,
        TargetedEditorialRevisionOperation.REWRITE_LEAD,
        TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
        TargetedEditorialRevisionOperation.REWRITE_SECTION,
        TargetedEditorialRevisionOperation.RENAME_SECTION,
    ],
)
def test_targeted_revision_rejects_canonical_no_change(
    operation: TargetedEditorialRevisionOperation,
) -> None:
    world, base, evidence_pack, _ = _targeted_revision_fixture()
    if operation is TargetedEditorialRevisionOperation.REWRITE_TITLE:
        base = replace(base, title=f"[{world.snapshot.actor_or_campaign}] FooRAT activity")
    if operation in {
        TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
        TargetedEditorialRevisionOperation.REWRITE_SECTION,
    }:
        section = base.sections[1]
        paragraph = replace(section.paragraphs[0], text="The report identifies FooRAT.")
        base = replace(
            base,
            sections=(
                *base.sections[:1],
                replace(section, paragraphs=(paragraph,)),
                *base.sections[2:],
            ),
        )
    if operation is TargetedEditorialRevisionOperation.RENAME_SECTION:
        base = replace(
            base,
            sections=(
                *base.sections[:1],
                replace(base.sections[1], heading="Observed facts"),
                *base.sections[2:],
            ),
        )
    payload = production_synthesis_to_json(base)
    section = payload["sections"][1]
    section_id = synthesis_revision_module._section_id(section)

    def claim_wire(paragraph: SynthesisParagraphV1, claim_id: str) -> str:
        handles = [evidence_pack.handle_for(ref) for ref in paragraph.evidence_refs]
        assert all(handle is not None for handle in handles)
        return (
            f"@@CLAIM {claim_id}@@\n"
            f"EVIDENCE: {', '.join(handle for handle in handles if handle is not None)}\n"
            f"TEXT: {paragraph.text}\n@@END CLAIM@@"
        )

    if operation is TargetedEditorialRevisionOperation.REWRITE_TITLE:
        target = TargetedEditorialRevisionTarget(kind=TargetedEditorialRevisionTargetKind.TITLE)
        after = base.title
    elif operation is TargetedEditorialRevisionOperation.REWRITE_LEAD:
        target = TargetedEditorialRevisionTarget(kind=TargetedEditorialRevisionTargetKind.LEAD)
        after = "@@LEAD@@\n" + "\n".join(
            claim_wire(paragraph, f"L{index:03d}")
            for index, paragraph in enumerate(base.lead, start=1)
        )
    elif operation is TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH:
        paragraph = base.sections[1].paragraphs[0]
        paragraph_id = synthesis_revision_module._paragraph_id(section["paragraphs"][0])
        target = TargetedEditorialRevisionTarget(
            kind=TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH,
            stable_ids=(paragraph_id,),
            parent_id=section_id,
        )
        after = (
            f"@@SECTION {base.sections[1].kind.value} S001@@\n"
            f"{claim_wire(paragraph, 'C001')}\n@@END SECTION@@"
        )
    elif operation is TargetedEditorialRevisionOperation.REWRITE_SECTION:
        target = TargetedEditorialRevisionTarget(
            kind=TargetedEditorialRevisionTargetKind.SECTION,
            stable_ids=(section_id,),
        )
        heading = f"HEADING: {base.sections[1].heading}\n" if base.sections[1].heading else ""
        after = (
            f"@@SECTION {base.sections[1].kind.value} S001@@\n"
            f"{heading}"
            + "\n".join(
                claim_wire(paragraph, f"C{index:03d}")
                for index, paragraph in enumerate(base.sections[1].paragraphs, start=1)
            )
            + "\n@@END SECTION@@"
        )
    else:
        target = TargetedEditorialRevisionTarget(
            kind=TargetedEditorialRevisionTargetKind.SECTION,
            stable_ids=(section_id,),
        )
        after = base.sections[1].heading

    patch = _targeted_wire_patch(payload, target, operation, after)
    with pytest.raises(synthesis_revision_module.TargetedSynthesisRevisionValidationError) as error:
        synthesis_revision_module._apply_wire_patch(
            base_synthesis=base,
            base_payload=payload,
            target=target,
            operation=operation,
            patch=patch,
            evidence_pack=evidence_pack,
            extraction=world.extraction,
            snapshot=world.snapshot,
        )

    assert error.value.reason_code == "revision_no_change"


def test_revision_prompt_specifies_plain_heading_after_format() -> None:
    world, base, evidence_pack, _ = _targeted_revision_fixture()
    payload = production_synthesis_to_json(base)
    target = TargetedEditorialRevisionTarget(
        kind=TargetedEditorialRevisionTargetKind.SECTION,
        stable_ids=(synthesis_revision_module._section_id(payload["sections"][1]),),
    )
    request = TargetedEditorialRevisionRequest(
        subject_id=world.snapshot.subject_id,
        base_artifact_id=uuid4(),
        base_version=1,
        base_input_hash="a" * 64,
        base_canonical_sha256="b" * 64,
        target=target,
        operation=TargetedEditorialRevisionOperation.RENAME_SECTION,
        instruction="Name this section.",
        mode=TargetedEditorialRevisionMode.EXISTING_EVIDENCE_ONLY,
        requester="test-analyst",
    )

    prompt = synthesis_revision_module.ProductionSynthesisRevisionService._revision_prompt(
        request=request,
        target_path="synthesis.section[example]",
        base_hash="b" * 64,
        before_hash="c" * 64,
        current_payload=payload,
        evidence_pack=evidence_pack,
    )

    assert "one non-empty line containing only the replacement section heading" in prompt
    assert "@@AFTER@@\nA concise evidence-grounded heading" in prompt
    assert "Generic CTI terms such as C2, S3" in prompt
    assert "grounded in the section claims" in prompt
    assert synthesis_revision_module.SYNTHESIS_TARGETED_REVISION_PROMPT_VERSION == (
        "synthesis-targeted-revision-v4-grounded-heading-terms"
    )


def test_targeted_revision_article_identity_is_versioned_and_brief_hashes_are_stable() -> None:
    request = TargetedEditorialRevisionRequest(
        subject_id=UUID("00000000-0000-0000-0000-000000000001"),
        base_artifact_id=UUID("00000000-0000-0000-0000-000000000002"),
        base_version=1,
        base_input_hash="a" * 64,
        base_canonical_sha256="b" * 64,
        target=TargetedEditorialRevisionTarget(
            kind=TargetedEditorialRevisionTargetKind.SECTION,
            stable_ids=("1" * 64,),
        ),
        operation=TargetedEditorialRevisionOperation.RENAME_SECTION,
        instruction="Name this section.",
        mode=TargetedEditorialRevisionMode.EXISTING_EVIDENCE_ONLY,
        requester="test-analyst",
    )
    evidence_pack = SimpleNamespace(
        narrative_evidence=(), technical_evidence=(), reserve_evidence=()
    )
    prompt_args = {
        "request": request,
        "target_path": "synthesis.section[example]",
        "base_hash": "b" * 64,
        "before_hash": "c" * 64,
        "current_payload": {},
        "evidence_pack": evidence_pack,
    }

    brief_prompt = synthesis_revision_module.ProductionSynthesisRevisionService._revision_prompt(
        **prompt_args, publication_kind=PublicationKind.BRIEF
    )
    brief_prompt_hash = hashlib.sha256(brief_prompt.encode()).hexdigest()
    brief_identity = synthesis_revision_module._sha256(
        synthesis_revision_module.ProductionSynthesisRevisionService._request_identity_payload(
            request, publication_kind=PublicationKind.BRIEF
        )
    )
    brief_version_hash = hashlib.sha256(
        "|".join(
            (
                synthesis_revision_module.SYNTHESIS_TARGETED_REVISION_PROMPT_VERSION,
                synthesis_revision_module.SYNTHESIS_TARGETED_REVISION_CONTRACT_VERSION,
                synthesis_revision_module.TARGETED_SYNTHESIS_REVISION_VALIDATOR_VERSION,
            )
        ).encode()
    ).hexdigest()

    assert brief_prompt_hash == "09dba540d64d3e14c8b13d14ee8cdce597a7d953d778ab64b421d72029d092a1"
    assert brief_identity == "4aae9723aa0df80fbcfb5b20b29c0dba1423c6f6d1caad8ed95d324e622e85b0"
    assert brief_version_hash == "77a046050dec6d592afcc96c2e8fd8a696b28e8d9c0984b25a6f6c3f042bead7"
    assert (
        hashlib.sha256(
            synthesis_revision_module.SYNTHESIS_EDITORIAL_CONTRACT_V5.encode()
        ).hexdigest()
        == "317dced3d28f90675bf518310c42e1d04115762de0400b29f552ca0f8411ab6f"
    )

    article_prompt = synthesis_revision_module.ProductionSynthesisRevisionService._revision_prompt(
        **prompt_args, publication_kind=PublicationKind.ARTICLE
    )
    article_prompt_hash = hashlib.sha256(article_prompt.encode()).hexdigest()
    article_identity = synthesis_revision_module._sha256(
        synthesis_revision_module.ProductionSynthesisRevisionService._request_identity_payload(
            request, publication_kind=PublicationKind.ARTICLE
        )
    )

    assert "Prompt version: synthesis-targeted-revision-v6-article-overview" in article_prompt
    assert "ARTICLE STRUCTURE RULES:" in article_prompt
    for removed_floor in (
        "1,500 words",
        "1500 words",
        "2,500-5,000 words",
        "at least four further sections",
    ):
        assert removed_floor not in article_prompt.casefold()
    assert "no section count or heading list is required" in article_prompt
    assert synthesis_revision_module.ARTICLE_TARGETED_SYNTHESIS_REVISION_VALIDATOR_VERSION == (
        "targeted-synthesis-patch-validator-v8-article-overview"
    )
    assert article_prompt_hash == "6e93f21ddb152c8acbcfea09f139f020bffd2589b6a79b0400d637b069d9641e"
    assert article_identity != brief_identity
    assert article_identity == "10a204874daa4a604b05ca79430dbbfd03a156d8daf9ad535ae8a78e138657fd"


def test_revision_prompt_defines_after_format_for_every_synthesis_operation() -> None:
    world, base, evidence_pack, _ = _targeted_revision_fixture()
    payload = production_synthesis_to_json(base)
    cases = (
        (
            TargetedEditorialRevisionOperation.REWRITE_TITLE,
            TargetedEditorialRevisionTargetKind.TITLE,
            "one line containing only the replacement title",
            "A concise evidence-grounded title",
        ),
        (
            TargetedEditorialRevisionOperation.RENAME_SECTION,
            TargetedEditorialRevisionTargetKind.SECTION,
            "one non-empty line containing only the replacement section heading",
            "A concise evidence-grounded heading",
        ),
        (
            TargetedEditorialRevisionOperation.DELETE_PARAGRAPH,
            TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH,
            "the exact literal EMPTY",
            "EMPTY",
        ),
        (
            TargetedEditorialRevisionOperation.DELETE_SECTION,
            TargetedEditorialRevisionTargetKind.SECTION,
            "the exact literal EMPTY",
            "EMPTY",
        ),
        (
            TargetedEditorialRevisionOperation.REWRITE_LEAD,
            TargetedEditorialRevisionTargetKind.LEAD,
            "a LEAD block containing one or more CLAIM blocks",
            "@@LEAD@@\n@@CLAIM C001@@",
        ),
        (
            TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
            TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH,
            "exactly one CLAIM block inside a SECTION using the current section kind block",
            "@@SECTION overview S001@@\n@@CLAIM C001@@",
        ),
        (
            TargetedEditorialRevisionOperation.INSERT_PARAGRAPH,
            TargetedEditorialRevisionTargetKind.LEAD,
            "exactly one CLAIM block inside a LEAD block",
            "@@LEAD@@\n@@CLAIM C001@@",
        ),
        (
            TargetedEditorialRevisionOperation.REWRITE_SECTION,
            TargetedEditorialRevisionTargetKind.SECTION,
            "exactly one SECTION block using the target section's current kind",
            "@@SECTION overview S001@@\n@@CLAIM C001@@",
        ),
        (
            TargetedEditorialRevisionOperation.INSERT_SECTION,
            TargetedEditorialRevisionTargetKind.SECTIONS,
            "one SECTION block whose kind fits the inserted section's claims",
            "@@SECTION overview S001@@\n@@CLAIM C001@@",
        ),
        (
            TargetedEditorialRevisionOperation.MERGE_SECTIONS,
            TargetedEditorialRevisionTargetKind.SECTIONS,
            "one SECTION block using the shared current kind of the target sections",
            "@@SECTION overview S001@@\n@@CLAIM C001@@",
        ),
        (
            TargetedEditorialRevisionOperation.SPLIT_SECTION,
            TargetedEditorialRevisionTargetKind.SECTION,
            "exactly two SECTION blocks, each using the current section kind",
            "@@SECTION overview S001@@\n@@CLAIM C001@@",
        ),
    )

    for operation, target_kind, format_fragment, example_prefix in cases:
        target = TargetedEditorialRevisionTarget(
            kind=target_kind,
            stable_ids=(
                ("a" * 64, "b" * 64)
                if operation is TargetedEditorialRevisionOperation.MERGE_SECTIONS
                else ("c" * 64,)
                if target_kind is TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH
                else ("a" * 64,)
                if target_kind is TargetedEditorialRevisionTargetKind.SECTION
                else ()
            ),
            parent_id=(
                "a" * 64
                if target_kind is TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH
                else None
            ),
        )
        request = TargetedEditorialRevisionRequest(
            subject_id=world.snapshot.subject_id,
            base_artifact_id=uuid4(),
            base_version=1,
            base_input_hash="a" * 64,
            base_canonical_sha256="b" * 64,
            target=target,
            operation=operation,
            instruction="Apply the requested revision.",
            mode=TargetedEditorialRevisionMode.EXISTING_EVIDENCE_ONLY,
            requester="test-analyst",
        )
        prompt = synthesis_revision_module.ProductionSynthesisRevisionService._revision_prompt(
            request=request,
            target_path=f"synthesis.{operation.value}",
            base_hash="b" * 64,
            before_hash="c" * 64,
            current_payload=payload,
            evidence_pack=evidence_pack,
        )
        after_example = prompt.split("@@AFTER@@\n", maxsplit=1)[1].split(
            "\n@@RATIONALE@@", maxsplit=1
        )[0]

        assert format_fragment in prompt, operation.value
        assert after_example.startswith(example_prefix), operation.value
        if operation not in {
            TargetedEditorialRevisionOperation.REWRITE_TITLE,
            TargetedEditorialRevisionOperation.RENAME_SECTION,
            TargetedEditorialRevisionOperation.DELETE_PARAGRAPH,
            TargetedEditorialRevisionOperation.DELETE_SECTION,
        }:
            assert "EVIDENCE: E001" in after_example, operation.value
            assert "TEXT: Replacement prose." in after_example, operation.value


def test_targeted_claim_parser_accepts_unlabeled_claim_id_and_bare_fields() -> None:
    world, base, evidence_pack, handle = _targeted_revision_fixture()
    payload = production_synthesis_to_json(base)
    section = payload["sections"][1]
    target = TargetedEditorialRevisionTarget(
        kind=TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH,
        stable_ids=(synthesis_revision_module._paragraph_id(section["paragraphs"][0]),),
        parent_id=synthesis_revision_module._section_id(section),
    )
    operation = TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH
    patch = _targeted_wire_patch(
        payload,
        target,
        operation,
        "SECTION overview\n"
        "CLAIM\n"
        f"EVIDENCE {handle}\n"
        "TEXT The report identifies FooRAT.\n"
        "END CLAIM\n"
        "END SECTION",
    )

    revised, _, _ = synthesis_revision_module._apply_wire_patch(
        base_synthesis=base,
        base_payload=payload,
        target=target,
        operation=operation,
        patch=patch,
        evidence_pack=evidence_pack,
        extraction=world.extraction,
        snapshot=world.snapshot,
    )

    assert revised.sections[1].paragraphs[0].text == "The report identifies FooRAT."


def test_targeted_revision_rejects_unknown_evidence_handle() -> None:
    world, base, evidence_pack, _ = _targeted_revision_fixture()
    payload = production_synthesis_to_json(base)
    section = payload["sections"][1]
    target = TargetedEditorialRevisionTarget(
        kind=TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH,
        stable_ids=(synthesis_revision_module._paragraph_id(section["paragraphs"][0]),),
        parent_id=synthesis_revision_module._section_id(section),
    )
    operation = TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH
    patch = _targeted_wire_patch(
        payload,
        target,
        operation,
        "@@SECTION overview S001@@\n@@CLAIM C001@@\n"
        "EVIDENCE: E999\nTEXT: The report records FooRAT.\n@@END SECTION@@",
    )

    with pytest.raises(synthesis_revision_module.TargetedSynthesisRevisionValidationError) as error:
        synthesis_revision_module._apply_wire_patch(
            base_synthesis=base,
            base_payload=payload,
            target=target,
            operation=operation,
            patch=patch,
            evidence_pack=evidence_pack,
            extraction=world.extraction,
            snapshot=world.snapshot,
        )

    assert error.value.reason_code == "synthesis_unknown_evidence"


def test_targeted_revision_rejects_relation_not_demonstrated_by_evidence() -> None:
    world, base, evidence_pack, handle = _targeted_revision_fixture()
    payload = production_synthesis_to_json(base)
    section = payload["sections"][1]
    target = TargetedEditorialRevisionTarget(
        kind=TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH,
        stable_ids=(synthesis_revision_module._paragraph_id(section["paragraphs"][0]),),
        parent_id=synthesis_revision_module._section_id(section),
    )
    operation = TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH
    patch = _targeted_wire_patch(
        payload,
        target,
        operation,
        "@@SECTION overview S001@@\n@@CLAIM C001@@\n"
        f"EVIDENCE: {handle}\nTEXT: FooRAT controlled every network worldwide.\n"
        "@@END SECTION@@",
    )

    with pytest.raises(synthesis_revision_module.TargetedSynthesisRevisionValidationError) as error:
        synthesis_revision_module._apply_wire_patch(
            base_synthesis=base,
            base_payload=payload,
            target=target,
            operation=operation,
            patch=patch,
            evidence_pack=evidence_pack,
            extraction=world.extraction,
            snapshot=world.snapshot,
        )

    assert error.value.reason_code == "synthesis_relation_not_evidenced"


def test_targeted_revision_supports_legacy_sections_without_headings() -> None:
    world, base, evidence_pack, _ = _targeted_revision_fixture()
    assert all(not section.heading for section in base.sections)
    payload = production_synthesis_to_json(base)
    target = TargetedEditorialRevisionTarget(kind=TargetedEditorialRevisionTargetKind.TITLE)
    operation = TargetedEditorialRevisionOperation.REWRITE_TITLE
    expected_group = world.snapshot.actor_or_campaign
    patch = _targeted_wire_patch(
        payload,
        target,
        operation,
        f"@@TITLE@@\n[{expected_group}] Corrected FooRAT activity\n@@END TITLE@@",
    )

    revised, revised_payload, _ = synthesis_revision_module._apply_wire_patch(
        base_synthesis=base,
        base_payload=payload,
        target=target,
        operation=operation,
        patch=patch,
        evidence_pack=evidence_pack,
        extraction=world.extraction,
        snapshot=world.snapshot,
    )

    assert revised.title.endswith("Corrected FooRAT activity")
    assert synthesis_revision_module._canonical_bytes(revised_payload["sections"]) == (
        synthesis_revision_module._canonical_bytes(payload["sections"])
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "title",
        "legacy_anchor",
        "rename_section",
        "section_paragraph",
        "delete_section",
        "override_edit_elsewhere",
        "override_term_removed",
        "override_anchor_gone",
    ],
)
async def test_synthesis_revision_rebases_only_enrichments_with_valid_dependencies(
    change: str,
) -> None:
    from cti_app.application.production_editorial_enrichment import canonical_synthesis_hash
    from cti_app.application.production_stages import EditorialEnrichmentService
    from cti_app.application.production_synthesis_revision import (
        ProductionSynthesisRevisionService,
    )
    from cti_app.domain.production_editorial_enrichment import (
        EDITORIAL_ENRICHMENT_V12_POLICY_VERSION,
        DiagramEdgeV1,
        DiagramNodeV1,
        DiagramProfile,
        DiagramSpecV1,
        EditorialAnalyticPurposeV1,
        EditorialEnrichmentV1,
        EnrichmentDiagramDirection,
        EnrichmentDiagramKind,
        EnrichmentPlacementKind,
        EnrichmentPlacementV1,
        editorial_enrichment_to_json,
    )
    from cti_app.domain.semantic_annotation import (
        SemanticAnnotationProposalV1,
        SemanticRole,
        TextStyleOverrideV1,
    )

    world, base, evidence_pack, handle = _targeted_revision_fixture()
    if change == "legacy_anchor":
        base = replace(
            base,
            sections=(
                replace(base.sections[0], heading="FooRAT observations"),
                replace(
                    base.sections[1],
                    heading="FooRAT activity",
                    paragraphs=base.sections[0].paragraphs,
                ),
                *base.sections[2:],
            ),
        )
    artifact_store = _RevisionMemoryBlobStore()
    base_payload = production_synthesis_to_json(base)
    base_blob = artifact_store.add_json(base_payload)
    base_artifact = ProductionArtifact(
        production_run_id=world.run.id,
        subject_id=world.snapshot.subject_id,
        stage=ProductionArtifactStage.SYNTHESIS,
        version=1,
        input_hash="a" * 64,
        status=ProductionArtifactStatus.VERIFIED,
        canonical_blob_id=base_blob,
    )
    evidence_ref = evidence_pack.resolve_handle(handle)
    enrichment = EditorialEnrichmentV1(
        schema_version=12,
        subject_id=world.snapshot.subject_id,
        production_input_hash=world.snapshot.input_hash,
        extraction_hash=canonical_extraction_hash(world.extraction),
        synthesis_hash=canonical_synthesis_hash(base),
        publication_language=world.snapshot.publication_language,
        enrichment_policy_version=EDITORIAL_ENRICHMENT_V12_POLICY_VERSION,
        tables=(),
        diagrams=(
            DiagramSpecV1(
                key="dependency-diagram",
                kind=EnrichmentDiagramKind.CUSTOM,
                profile=DiagramProfile.FLOW,
                title="FooRAT and the report",
                caption="FooRAT command flow",
                direction=EnrichmentDiagramDirection.LEFT_TO_RIGHT,
                nodes=(
                    DiagramNodeV1("tool", "FooRAT", (evidence_ref,)),
                    DiagramNodeV1("report", "Report", (evidence_ref,)),
                ),
                edges=(
                    DiagramEdgeV1(
                        "tool",
                        "report",
                        "identified in",
                        (evidence_ref,),
                    ),
                ),
                groups=(),
                purpose=EditorialAnalyticPurposeV1(
                    question="Which documented relationship connects FooRAT and the report?",
                    available_data="The report identifies FooRAT.",
                    comprehension_gain="The diagram makes the named relationship visible.",
                    scope="The single documented relation between tool and report.",
                    evidence_refs=(evidence_ref,),
                    knowledge_limits="No additional relationship is asserted.",
                    placement_reason="Place the diagram beside the matching section.",
                ),
                placement=EnrichmentPlacementV1(
                    kind=EnrichmentPlacementKind.AFTER_SECTION,
                    section_index=1,
                ),
            ),
        ),
        source_figures=(),
        annotations=(
            SemanticAnnotationProposalV1(
                role=SemanticRole.MALWARE,
                paragraph_anchor="diagram:dependency-diagram:caption",
                text="FooRAT",
            ),
        ),
        text_style_overrides=(TextStyleOverrideV1("lead:0001", "FooRAT", 0, None),),
        warnings=(),
    )
    enrichment_blob = artifact_store.add_json(editorial_enrichment_to_json(enrichment))
    enrichment_artifact = ProductionArtifact(
        production_run_id=world.run.id,
        subject_id=world.snapshot.subject_id,
        stage=ProductionArtifactStage.EDITORIAL_ENRICHMENT,
        version=1,
        input_hash="b" * 64,
        status=ProductionArtifactStatus.VERIFIED,
        canonical_blob_id=enrichment_blob,
    )
    references_artifact = ProductionArtifact(
        production_run_id=world.run.id,
        subject_id=world.snapshot.subject_id,
        stage=ProductionArtifactStage.REFERENCES,
        version=1,
        input_hash="c" * 64,
        status=ProductionArtifactStatus.VERIFIED,
        canonical_blob_id=artifact_store.add_json({}),
    )
    extraction_artifact = ProductionArtifact(
        production_run_id=world.run.id,
        subject_id=world.snapshot.subject_id,
        stage=ProductionArtifactStage.EXTRACTION,
        version=1,
        input_hash=EXTRACTION_ARTIFACT_HASH,
        status=ProductionArtifactStatus.VERIFIED,
        canonical_blob_id=artifact_store.add_json(production_extraction_to_json(world.extraction)),
    )
    repository = _RevisionArtifactRepository(
        (references_artifact, extraction_artifact, base_artifact, enrichment_artifact)
    )

    def uow_factory() -> _RevisionMemoryUow:
        return _RevisionMemoryUow(
            run=world.run,
            snapshot=world.snapshot,
            artifacts=repository,
            documents=world.docs,
        )

    context = synthesis_revision_module._RevisionContext(
        run=world.run,
        snapshot=world.snapshot,
        base_artifact=base_artifact,
        base_payload=base_payload,
        references_artifact=references_artifact,
        extraction_artifact=extraction_artifact,
        projection_artifact=None,
        publication_artifact=None,
        effective_repair_decisions=(),
    )
    if change in {"title", "legacy_anchor"}:
        operation = TargetedEditorialRevisionOperation.REWRITE_TITLE
        target = TargetedEditorialRevisionTarget(kind=TargetedEditorialRevisionTargetKind.TITLE)
        expected_group = world.snapshot.actor_or_campaign
        after = f"@@TITLE@@\n[{expected_group}] Updated FooRAT activity\n@@END TITLE@@"
    elif change == "rename_section":
        operation = TargetedEditorialRevisionOperation.RENAME_SECTION
        target = TargetedEditorialRevisionTarget(
            kind=TargetedEditorialRevisionTargetKind.SECTION,
            stable_ids=(synthesis_revision_module._section_id(base_payload["sections"][1]),),
        )
        after = "@@HEADING@@\nFooRAT activity\n@@END HEADING@@"
    elif change == "delete_section":
        operation = TargetedEditorialRevisionOperation.DELETE_SECTION
        target = TargetedEditorialRevisionTarget(
            kind=TargetedEditorialRevisionTargetKind.SECTION,
            stable_ids=(synthesis_revision_module._section_id(base_payload["sections"][1]),),
        )
        after = "@@EMPTY@@"
    else:
        operation = TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH
        section = base_payload["sections"][1]
        target = TargetedEditorialRevisionTarget(
            kind=TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH,
            stable_ids=(synthesis_revision_module._paragraph_id(section["paragraphs"][0]),),
            parent_id=synthesis_revision_module._section_id(section),
        )
        after = (
            "@@SECTION overview S001@@\n@@CLAIM C001@@\n"
            f"EVIDENCE: {handle}\nTEXT: The report identifies FooRAT.\n@@END SECTION@@"
        )
    if change == "override_edit_elsewhere":
        revised = replace(
            base,
            lead=(
                replace(
                    base.lead[0],
                    text="Updated wording: FooRAT was identified in the report.",
                ),
            ),
        )
    elif change == "override_term_removed":
        revised = replace(
            base,
            lead=(replace(base.lead[0], text="The report describes a separate intrusion."),),
        )
    elif change == "override_anchor_gone":
        revised = replace(base, lead=())
    else:
        patch = _targeted_wire_patch(base_payload, target, operation, after)
        revised, _, _ = synthesis_revision_module._apply_wire_patch(
            base_synthesis=base,
            base_payload=base_payload,
            target=target,
            operation=operation,
            patch=patch,
            evidence_pack=evidence_pack,
            extraction=world.extraction,
            snapshot=world.snapshot,
        )
    revised_artifact = ProductionArtifact(
        id=uuid4(),
        production_run_id=world.run.id,
        subject_id=world.snapshot.subject_id,
        stage=ProductionArtifactStage.SYNTHESIS,
        version=2,
        input_hash=base_artifact.input_hash,
        status=ProductionArtifactStatus.VERIFIED,
        canonical_blob_id=artifact_store.add_json(production_synthesis_to_json(revised)),
    )
    # Production persists the revised synthesis before attempting enrichment rebase.
    repository.artifacts.append(revised_artifact)
    service = ProductionSynthesisRevisionService(
        synthesis_service=SimpleNamespace(
            _uow_factory=uow_factory,
            _artifact_store=artifact_store,
        ),  # type: ignore[arg-type]
        synthesis_persistence=SimpleNamespace(),  # type: ignore[arg-type]
        enrichment_persistence=EditorialEnrichmentService(
            uow_factory,
            artifact_store,  # type: ignore[arg-type]
        ),
        publication_render_service=SimpleNamespace(),  # type: ignore[arg-type]
    )

    rebased_artifact, rebased = await service._rebase_enrichment_if_valid(
        context=context,
        extraction=world.extraction,
        projection=None,
        revised_synthesis=revised,
        synthesis_artifact=revised_artifact,
        access_policy_hash="e" * 64,
    )

    assert rebased_artifact is not None
    assert rebased is not None
    assert rebased_artifact.metadata["revision_rebase"]["model_call_count"] == 0
    if change not in {"section_paragraph", "delete_section"}:
        assert [diagram.key for diagram in rebased.diagrams] == ["dependency-diagram"]
        assert [item.paragraph_anchor for item in rebased.annotations] == [
            "diagram:dependency-diagram:caption"
        ]
        if change in {"override_term_removed", "override_anchor_gone"}:
            assert rebased_artifact.metadata["revision_rebase"]["stale_blocks"] == [
                {
                    "kind": "text_style_override",
                    "key": "lead:0001:FooRAT:0",
                    "reason": (
                        "text_style_occurrence_missing"
                        if change == "override_term_removed"
                        else "paragraph_anchor_changed"
                    ),
                    "source_artifact_id": str(enrichment_artifact.id),
                }
            ]
        else:
            assert rebased_artifact.metadata["revision_rebase"]["stale_blocks"] == []
        assert rebased_artifact.metadata["revision_rebase"]["adopted_blocks"]["diagrams"] == [
            "dependency-diagram"
        ]
    else:
        assert rebased.diagrams == ()
        assert rebased_artifact.metadata["revision_rebase"]["stale_blocks"] == [
            {
                "kind": "diagram",
                "key": "dependency-diagram",
                "reason": "section_anchor_changed",
                "source_artifact_id": str(enrichment_artifact.id),
            },
            {
                "kind": "annotation",
                "key": "diagram:dependency-diagram:caption",
                "reason": "paragraph_anchor_changed",
                "source_artifact_id": str(enrichment_artifact.id),
            },
        ]
        assert rebased.annotations == ()

    if change in {"override_term_removed", "override_anchor_gone"}:
        assert rebased.text_style_overrides == ()
    else:
        assert rebased.text_style_overrides == enrichment.text_style_overrides
