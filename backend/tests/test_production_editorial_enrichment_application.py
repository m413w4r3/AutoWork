from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from pydantic import BaseModel

import cti_app.api.production as production_api
import cti_app.application.production_editorial_enrichment as enrichment_module
import cti_app.application.production_enrichment_revision as revision_module
from cti_app.application.diagram_compilation import (
    CompiledDiagram,
    DiagramCompilerProcessError,
)
from cti_app.application.editorial_enrichment_candidate import remove_target, replace_target
from cti_app.application.model_gateway import (
    ModelExecution,
    ModelGatewayError,
    ModelRequest,
    ModelRoutingHint,
    ModelSubmissionReconciliationRequiredError,
    StructuredOutputError,
)
from cti_app.application.production_artifact_reuse import ProductionArtifactReuseResult
from cti_app.application.production_artifact_store import ProductionArtifactStore
from cti_app.application.production_editorial_enrichment import (
    EDITORIAL_ENRICHMENT_EVIDENCE_PACK_POLICY_VERSION,
    EDITORIAL_ENRICHMENT_GENERATOR_VERSION,
    EDITORIAL_ENRICHMENT_PROMPT_VERSION,
    EDITORIAL_ENRICHMENT_PROPOSAL_CONTRACT_VERSION,
    EDITORIAL_ENRICHMENT_VALIDATOR_VERSION,
    AnalyticPurposeProposalV1,
    AnnotationProposalV1,
    EditorialEnrichmentEvidencePackV1,
    EditorialEnrichmentExecutionStatus,
    EditorialEnrichmentProposalControlError,
    EditorialEnrichmentProposalV1,
    EditorialEnrichmentStageErrorCode,
    EditorialFigureCatalogEntry,
    EnrichmentPlacementProposalV1,
    ProductionEditorialEnrichmentExecution,
    ProductionEditorialEnrichmentService,
    TableColumnProposalV1,
    TableProposalV1,
    TableRowProposalV1,
    build_editorial_enrichment_evidence_pack,
    build_editorial_enrichment_model_request,
    build_editorial_figure_catalog,
    build_source_figure_inventory_diagnostics,
    canonical_synthesis_hash,
    compute_editorial_enrichment_input_hash,
    compute_editorial_enrichment_invocation_hash,
    editorial_enrichment_evidence_pack_hash,
    editorial_enrichment_model_run_id,
    editorial_enrichment_output_contract_example,
    parse_editorial_enrichment_proposal_wire,
    revalidate_editorial_enrichment_quality,
    semantic_annotation_anchor_texts,
    validate_editorial_enrichment_proposal,
)
from cti_app.application.production_enrichment_revision import (
    EditorialEnrichmentRevisionValidationError,
    ProductionEditorialEnrichmentRevisionService,
)
from cti_app.application.production_prompts import EDITORIAL_ENRICHMENT_REVISION_PROMPT_VERSION
from cti_app.application.production_relevance import build_relevance_projection
from cti_app.application.production_repairs import repair_key_for_source_extraction_failure
from cti_app.application.production_stages import EditorialEnrichmentService, compute_input_hash
from cti_app.application.production_synthesis import (
    build_synthesis_access_policy,
    canonical_extraction_hash,
    synthesis_access_policy_hash,
)
from cti_app.application.production_synthesis_revision import (
    ProductionSynthesisRevisionService,
)
from cti_app.application.source_figure_inventory import (
    ArchivedFigureAsset,
    ArchivedFigureSource,
    SourceFigureCatalogMetadata,
    SourceFigureInventory,
    SourceFigureInventoryResult,
    SourceFigureTruncationDiagnostic,
    load_archived_source_figure_inventory,
)
from cti_app.application.source_media_extraction import extract_source_media_observations
from cti_app.domain.blobs import BlobDescriptor, BlobRecord
from cti_app.domain.classification import TLP
from cti_app.domain.collection import CollectionState, SourceCollection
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
    ProductionRepairAction,
    ProductionRepairDecision,
    ProductionRepairIssueKind,
    ProductionRun,
)
from cti_app.domain.production_editorial_enrichment import (
    EDITORIAL_ENRICHMENT_V8_CURRENT_POLICY_VERSION,
    ChartKind,
    DiagramEdgeV1,
    DiagramNodeRole,
    DiagramNodeV1,
    DiagramProfile,
    DiagramRelationDirection,
    DiagramRelationType,
    EditorialEnrichmentElementKind,
    EditorialEnrichmentRevisionAction,
    EditorialEnrichmentRevisionOutcome,
    EditorialMediaType,
    EnrichmentDiagramDirection,
    EnrichmentPlacementKind,
    EnrichmentPlacementV1,
    EnrichmentTableKind,
    ResolvedSourceFigureV1,
    SourceFigureDecision,
    SourceFigureLocatorV1,
    TableColumnV1,
    TableRowV1,
    TableSpecV1,
    editorial_enrichment_from_json,
    editorial_enrichment_to_json,
    source_figure_id,
)
from cti_app.domain.production_editorial_revision import (
    TargetedEditorialRevisionConflictError,
    TargetedEditorialRevisionMode,
    TargetedEditorialRevisionOperation,
    TargetedEditorialRevisionPlacement,
    TargetedEditorialRevisionPlacementKind,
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
    ExtractionReuseState,
    ProductionExtractionOmissionReason,
    ProductionExtractionOmissionV1,
    ProductionExtractionV1,
    ProductionSourceExtractionV1,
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
    RelevanceSourcePairRelation,
    RelevanceSourcePairRelationV1,
)
from cti_app.domain.production_synthesis import (
    PRODUCTION_SYNTHESIS_SCHEMA_VERSION,
    SYNTHESIS_POLICY_VERSION,
    EvidenceKind,
    ProductionSynthesisV1,
    SynthesisParagraphV1,
    SynthesisSectionKind,
    SynthesisSectionV1,
    extraction_evidence_refs_v1,
    production_synthesis_to_json,
)
from cti_app.domain.publication import ArtifactType
from cti_app.domain.publication_kind import PublicationKind
from cti_app.domain.semantic_annotation import SemanticAnnotationProposalV1, SemanticRole
from cti_app.domain.source_media import (
    SourceFigureProvenanceDiagnostic,
    SourceFigureProvenanceStage,
    SourceMediaReasonCode,
    SourceMediaRecord,
    SourceMediaStatus,
)

_SUBJECT_ID = UUID("a0a4f09c-1107-4ae1-8311-bf43fd2a2ce0")
_DOCUMENT_ID = UUID("b8f83b7b-7088-409a-9667-4f93758c18e1")
_INPUT_HASH = "a" * 64


class _MemorySourceDocuments:
    def __init__(self, documents: tuple[SourceDocument, ...]) -> None:
        self.documents = {document.id: document for document in documents}

    async def get(self, document_id: UUID) -> SourceDocument | None:
        return self.documents.get(document_id)

    async def list_for_subject(self, subject_id: UUID) -> tuple[SourceDocument, ...]:
        return tuple(
            document for document in self.documents.values() if document.subject_id == subject_id
        )


class _MemorySourceCollections:
    def __init__(self, collections: tuple[SourceCollection, ...] = ()) -> None:
        self.collections = {collection.id: collection for collection in collections}

    async def get(self, collection_id: UUID) -> SourceCollection | None:
        return self.collections.get(collection_id)


def _snapshot(
    *, run_id: UUID | None = None, subject_id: UUID = _SUBJECT_ID
) -> ProductionInputSnapshot:
    ids = [uuid4() for _ in range(7)]
    return ProductionInputSnapshot(
        production_run_id=run_id or ids[0],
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


def _source(
    document_id: UUID = _DOCUMENT_ID,
    *,
    facts: tuple[ExtractionFactV1, ...] | None = None,
    events: tuple[ExtractionEventV1, ...] = (),
    indicators: tuple[ExtractionIndicatorV1, ...] = (),
    tier: ProductionReferenceTier = ProductionReferenceTier.CORE,
    profile: ExtractionProfile = ExtractionProfile.FULL,
    role: SourceRole = SourceRole.PRIMARY,
    editorial_role: ProductionEditorialRole | None = None,
    kind: ProductionReferenceKind = ProductionReferenceKind.PUBLICATION,
    url_suffix: str = "report",
) -> ProductionSourceExtractionV1:
    if facts is None:
        facts = (
            ExtractionFactV1(
                category="malware",
                value="ExampleRAT",
                attack_id=None,
                context="ExampleRAT launches execution.",
                evidence_quote="ExampleRAT launches execution.",
                evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
                source_document_ids=(document_id,),
            ),
        )
    return ProductionSourceExtractionV1(
        source_document_id=document_id,
        canonical_url=f"https://example.test/{url_suffix}",
        content_sha256="b" * 64,
        tier=tier,
        kind=kind,
        role=role,
        editorial_role=editorial_role,
        profile=profile,
        checkpoint_id=None,
        reuse_state=ExtractionReuseState.FRESH,
        facts=facts,
        events=events,
        indicators=indicators,
        rules=(),
        uncertainties=(),
    )


def _extraction(
    *,
    facts: tuple[ExtractionFactV1, ...] | None = None,
    subject_id: UUID = _SUBJECT_ID,
    input_hash: str = _INPUT_HASH,
    sources: tuple[ProductionSourceExtractionV1, ...] | None = None,
) -> ProductionExtractionV1:
    return ProductionExtractionV1(
        schema_version=1,
        subject_id=subject_id,
        production_input_hash=input_hash,
        references_corpus_hash="c" * 64,
        profile_policy_version=EXTRACTION_PROFILE_POLICY_VERSION,
        sources=sources or (_source(facts=facts),),
        omitted_sources=(),
        warnings=(),
    )


def _synthesis(extraction: ProductionExtractionV1) -> ProductionSynthesisV1:
    ref = extraction_evidence_refs_v1(extraction)[0]
    return ProductionSynthesisV1(
        schema_version=PRODUCTION_SYNTHESIS_SCHEMA_VERSION,
        subject_id=extraction.subject_id,
        production_input_hash=extraction.production_input_hash,
        extraction_hash=canonical_extraction_hash(extraction),
        publication_language="fr",
        synthesis_policy_version=SYNTHESIS_POLICY_VERSION,
        title="Frozen subject title",
        lead=(),
        sections=(
            SynthesisSectionV1(
                SynthesisSectionKind.OVERVIEW,
                "Overview",
                (SynthesisParagraphV1("ExampleRAT was observed.", (ref,)),),
            ),
        ),
        timeline=(),
        uncertainties=(),
        warnings=(),
    )


def _synthesis_with_anchor(
    extraction: ProductionExtractionV1, sentence: str
) -> ProductionSynthesisV1:
    fact_refs = tuple(
        ref for ref in extraction_evidence_refs_v1(extraction) if ref.kind is EvidenceKind.FACT
    )
    return replace(
        _synthesis(extraction),
        sections=(
            SynthesisSectionV1(
                SynthesisSectionKind.OVERVIEW,
                "Overview",
                (SynthesisParagraphV1(sentence, fact_refs),),
            ),
        ),
    )


def _confirmed_ioc(
    value: str,
    context: str,
    artifact_type: ArtifactType = ArtifactType.IP,
) -> ExtractionIndicatorV1:
    return ExtractionIndicatorV1(
        value=value,
        artifact_type=artifact_type,
        indicator_status=ExtractionIndicatorStatus.CONFIRMED_IOC,
        context=context,
        evidence_quote=context,
        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
        source_document_ids=(_DOCUMENT_ID,),
    )


def _quality_inputs(
    anchor: str = "The loader downloads the payload and starts execution.",
    indicators: tuple[ExtractionIndicatorV1, ...] | None = None,
) -> tuple[
    ProductionInputSnapshot,
    ProductionExtractionV1,
    ProductionSynthesisV1,
    EditorialEnrichmentEvidencePackV1,
]:
    snapshot = _snapshot()
    facts = (
        ExtractionFactV1(
            category="malware",
            value="ExampleRAT",
            attack_id=None,
            context="ExampleRAT launches execution.",
            evidence_quote="ExampleRAT launches execution.",
            evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
            source_document_ids=(_DOCUMENT_ID,),
        ),
        ExtractionFactV1(
            category="infection_chain",
            value=anchor,
            attack_id=None,
            context=anchor,
            evidence_quote=anchor,
            evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
            source_document_ids=(_DOCUMENT_ID,),
        ),
    )
    confirmed_indicators = indicators or (
        _confirmed_ioc("203.0.113.5", "C2 endpoint 203.0.113.5"),
        _confirmed_ioc("198.51.100.7", "Update server 198.51.100.7"),
    )
    extraction = _extraction(
        input_hash=snapshot.input_hash,
        sources=(_source(facts=facts, indicators=confirmed_indicators),),
    )
    synthesis = _synthesis_with_anchor(extraction, anchor)
    projection = build_relevance_projection(snapshot, extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis, projection)
    return snapshot, extraction, synthesis, pack


def _figure_inventory(
    extraction: ProductionExtractionV1,
    *,
    decision: SourceFigureDecision = SourceFigureDecision.ACCEPTED,
    figure_label: str = "ExampleRAT execution architecture",
    source_caption: str | None = "ExampleRAT execution architecture",
    alt_text: str | None = "ExampleRAT flow",
) -> SourceFigureInventoryResult:
    source = extraction.sources[0]
    locator = SourceFigureLocatorV1(
        page=2,
        section="Network overview",
        figure_label=figure_label,
        original_asset_url="https://cdn.example.test/example-rat.png",
    )
    digest = "f" * 64
    figure = ResolvedSourceFigureV1(
        figure_id=source_figure_id(
            source_document_id=source.source_document_id,
            sha256=digest,
            source=source.canonical_url,
            locator=locator,
        ),
        blob_id=UUID(int=601) if decision is SourceFigureDecision.ACCEPTED else None,
        sha256=digest,
        mime_type="image/png",
        byte_size=4096,
        source_document_id=source.source_document_id,
        source=source.canonical_url,
        provenance=f"archived source document {source.source_document_id}; figure context",
        locator=locator,
        decision=decision,
        decision_reason=(
            "accepted_for_review"
            if decision is SourceFigureDecision.ACCEPTED
            else "boilerplate_pattern"
        ),
    )
    return SourceFigureInventoryResult(
        figures=(figure,),
        policy_sha256="d" * 64,
        catalog_metadata={
            figure.figure_id: SourceFigureCatalogMetadata(
                alt_text=alt_text,
                caption_text=source_caption,
                nearby_heading_text="Network overview",
                anchor="figure:2:network-overview",
                width=640,
                height=400,
            )
        },
        provenance_diagnostics=(
            SourceFigureProvenanceDiagnostic(
                stage=SourceFigureProvenanceStage.DISCOVERED,
                source_document_id=source.source_document_id,
                figure_id=figure.figure_id,
            ),
            *(
                (
                    SourceFigureProvenanceDiagnostic(
                        stage=SourceFigureProvenanceStage.ARCHIVED,
                        source_document_id=source.source_document_id,
                        figure_id=figure.figure_id,
                        blob_id=figure.blob_id,
                        sha256=figure.sha256,
                    ),
                )
                if decision is SourceFigureDecision.ACCEPTED and figure.blob_id is not None
                else ()
            ),
        ),
    )


def _archived_article_figure_inventory(
    extraction: ProductionExtractionV1,
    *,
    navigation_count: int = 700,
    figure_count: int = 8,
) -> SourceFigureInventoryResult:
    extraction_source = extraction.sources[0]
    navigation = (
        "<nav>"
        + "".join(
            f'<img src="/navigation/{index}.png" alt="menu icon {index}">'
            for index in range(navigation_count)
        )
        + "</nav>"
    )

    def figure_markup(index: int) -> str:
        caption = (
            "ExampleRAT execution architecture"
            if index == 0
            else f"ExampleRAT architecture graph {index}"
        )
        return (
            f'<figure><img src="figure-{index}.png" alt="Infrastructure graph {index}">'
            f"<figcaption>{caption}</figcaption></figure>"
        )

    article_figures = "".join(figure_markup(index) for index in range(figure_count))
    content = (
        "<html><body>" + navigation + f"<article>{article_figures}</article>" + "</body></html>"
    ).encode()
    archived_source = ArchivedFigureSource(
        source_document_id=extraction_source.source_document_id,
        source_url=extraction_source.canonical_url,
        mime_type="text/html",
        blob_id=uuid4(),
        sha256=hashlib.sha256(content).hexdigest(),
        byte_size=len(content),
        content=content,
    )
    source_directory = extraction_source.canonical_url.rsplit("/", 1)[0]
    assets = tuple(
        ArchivedFigureAsset(
            source_document_id=extraction_source.source_document_id,
            source_url=f"{source_directory}/figure-{index}.png",
            blob_id=UUID(int=700 + index),
            sha256=hashlib.sha256(f"archived content graph {index}".encode()).hexdigest(),
            mime_type="image/png",
            byte_size=4096,
            width=800,
            height=600,
        )
        for index in range(figure_count)
    )
    return SourceFigureInventory().inventory((archived_source,), assets)


def _shared_proxy_figure_inventory(
    extraction: ProductionExtractionV1,
) -> SourceFigureInventoryResult:
    source = extraction.sources[0]
    proxy_url = "https://images.example.test/_next/image?url=%2Fgraph.png&w=1200&q=75"
    figures = []
    metadata = {}
    for index in range(2):
        digest = hashlib.sha256(f"different archived graph {index}".encode()).hexdigest()
        locator = SourceFigureLocatorV1(
            page=2,
            section="Infrastructure",
            figure_label=f"Infrastructure graph {index}",
            original_asset_url=proxy_url,
        )
        figure = ResolvedSourceFigureV1(
            figure_id=source_figure_id(
                source_document_id=source.source_document_id,
                sha256=digest,
                source=source.canonical_url,
                locator=locator,
            ),
            blob_id=UUID(int=801 + index),
            sha256=digest,
            mime_type="image/png",
            byte_size=4096,
            source_document_id=source.source_document_id,
            source=source.canonical_url,
            provenance="archived proxy response with occurrence hash",
            locator=locator,
            decision=SourceFigureDecision.ACCEPTED,
            decision_reason="accepted_for_review",
        )
        figures.append(figure)
        metadata[figure.figure_id] = SourceFigureCatalogMetadata(
            alt_text=locator.figure_label,
            caption_text=locator.figure_label,
            nearby_heading_text=locator.section,
            width=800,
            height=600,
            in_article_body=True,
        )
    return SourceFigureInventoryResult(figures=tuple(figures), catalog_metadata=metadata)


def test_accepted_ioc_profile_source_figure_gets_a_catalog_handle() -> None:
    snapshot = _snapshot()
    source = _source(
        facts=(),
        tier=ProductionReferenceTier.TECHNICAL,
        kind=ProductionReferenceKind.TECHNICAL_RESOURCE,
        profile=ExtractionProfile.IOC_RULES,
    )
    extraction = _extraction(sources=(source,), input_hash=snapshot.input_hash)
    inventory = _figure_inventory(extraction)

    catalog = build_editorial_figure_catalog(extraction, inventory)
    diagnostics = build_source_figure_inventory_diagnostics(inventory, catalog)

    assert [entry.handle for entry in catalog] == ["F001"]
    assert diagnostics["accepted"][0]["handle"] == "F001"


def _proposal(handle: str, *, anchor_block_id: UUID | None = None) -> EditorialEnrichmentProposalV1:
    placement = (
        EnrichmentPlacementProposalV1(
            kind=EnrichmentPlacementKind.AFTER_PARAGRAPH,
            anchor_block_id=anchor_block_id,
        )
        if anchor_block_id is not None
        else EnrichmentPlacementProposalV1(kind=EnrichmentPlacementKind.AFTER_LEAD)
    )
    wire_placement = (
        {"kind": "after_paragraph", "anchor_block_id": str(anchor_block_id)}
        if anchor_block_id is not None
        else {"kind": "after_section", "section_index": 0}
    )
    return EditorialEnrichmentProposalV1(
        tables=(
            TableProposalV1(
                key="tools_table",
                kind=EnrichmentTableKind.TOOLS,
                title="Observed tools",
                columns=(
                    TableColumnProposalV1(key="name", label="Name"),
                    TableColumnProposalV1(key="role", label="Role"),
                ),
                rows=(
                    TableRowProposalV1(cells=("ExampleRAT", "malware"), evidence_handles=(handle,)),
                    TableRowProposalV1(
                        cells=("ExampleRAT", "launches execution"), evidence_handles=(handle,)
                    ),
                ),
                placement=placement,
                purpose=AnalyticPurposeProposalV1(
                    question="Which named tool is documented?",
                    available_data="The report names ExampleRAT.",
                    comprehension_gain="A compact row pairs the tool with its role.",
                    scope="The single named tool in this evidence item.",
                    evidence_handles=(handle,),
                    knowledge_limits="No additional tool behavior is documented.",
                    placement_reason="Place after the opening paragraph introducing the tool.",
                ),
            ),
        ),
        diagrams=(
            {
                "key": "infection_chain",
                "kind": "infection_chain",
                "profile": "flow",
                "title": "Observed sequence",
                "caption": "ExampleRAT launches the documented execution step.",
                "direction": "left_to_right",
                "nodes": [
                    {"node_id": "malware", "label": "ExampleRAT", "evidence_handles": [handle]},
                    {"node_id": "execution", "label": "Execution", "evidence_handles": [handle]},
                ],
                "edges": [
                    {
                        "source_node_id": "malware",
                        "target_node_id": "execution",
                        "label": "launches",
                        "relation_type": "factual",
                        "direction": "directed",
                        "evidence_handles": [handle],
                    }
                ],
                "placement": wire_placement,
                "purpose": {
                    "question": "Does ExampleRAT launch an execution step?",
                    "available_data": "The source states that ExampleRAT launches execution.",
                    "comprehension_gain": "A short sequence shows the documented action.",
                    "scope": "Only the two endpoints in this evidence item.",
                    "evidence_handles": [handle],
                    "knowledge_limits": "No later infection stages are documented.",
                    "placement_reason": "Place beside the paragraph describing execution.",
                },
            },
        ),
    )


def test_evidence_pack_is_stable_private_and_resolves_exact_refs() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)

    first = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    second = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)

    assert editorial_enrichment_evidence_pack_hash(
        first
    ) == editorial_enrichment_evidence_pack_hash(second)
    assert first.narrative_evidence[0]["handle"] == "E001"
    assert first.resolve_handle("E001") == extraction_evidence_refs_v1(extraction)[0]
    assert "source_document_id" not in json.dumps([dict(item) for item in first.narrative_evidence])
    assert all("body" not in record for record in first.technical_evidence)


def test_headings_invalidate_enrichment_lineage_without_changing_paragraph_anchors() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    base = _synthesis(extraction)
    headingless = replace(
        base,
        sections=(replace(base.sections[0], heading=""),),
    )
    headed = replace(
        headingless,
        sections=(replace(headingless.sections[0], heading="Accès initial"),),
    )

    legacy_pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, headingless)
    headed_pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, headed)

    assert canonical_synthesis_hash(headingless) != canonical_synthesis_hash(headed)
    assert editorial_enrichment_evidence_pack_hash(legacy_pack) != (
        editorial_enrichment_evidence_pack_hash(headed_pack)
    )
    assert semantic_annotation_anchor_texts(headingless) == semantic_annotation_anchor_texts(headed)
    legacy_section = legacy_pack.current_synthesis["sections"][0]
    headed_section = headed_pack.current_synthesis["sections"][0]
    assert legacy_section["paragraphs"] == headed_section["paragraphs"]
    assert legacy_section["heading"] == ""
    assert headed_section["heading"] == "Accès initial"


def test_source_pair_relation_uncertainty_from_non_full_source_gets_reserve_handle() -> None:
    snapshot = _snapshot()
    primary_id, annex_id = uuid4(), uuid4()
    primary = _source(
        primary_id,
        editorial_role=ProductionEditorialRole.PRIMARY,
    )
    annex = replace(
        _source(
            annex_id,
            facts=(),
            tier=ProductionReferenceTier.TECHNICAL,
            kind=ProductionReferenceKind.TECHNICAL_RESOURCE,
            profile=ExtractionProfile.IOC_RULES,
            editorial_role=ProductionEditorialRole.CONTEXT,
            url_suffix="technical-annex",
        ),
        uncertainties=("The annex does not establish a link to the activity.",),
    )
    extraction = _extraction(
        input_hash=snapshot.input_hash,
        sources=(primary, annex),
    )
    refs = extraction_evidence_refs_v1(extraction)
    fact_ref = next(ref for ref in refs if ref.kind is EvidenceKind.FACT)
    uncertainty_ref = next(ref for ref in refs if ref.kind is EvidenceKind.UNCERTAINTY)
    relation = RelevanceSourcePairRelationV1(
        relation=RelevanceSourcePairRelation.LINK_NOT_DEMONSTRATED,
        reason="The technical annex does not establish the source relationship.",
        supporting_evidence_refs=(fact_ref, uncertainty_ref),
    )
    projection = build_relevance_projection(
        snapshot,
        extraction,
        source_pair_relations=(relation,),
    )

    pack = build_editorial_enrichment_evidence_pack(
        snapshot,
        extraction,
        _synthesis(extraction),
        projection,
    )

    relation_record = next(
        item
        for item in pack.source_pair_relations
        if item["relation"] == RelevanceSourcePairRelation.LINK_NOT_DEMONSTRATED.value
    )
    supporting_handles = set(relation_record["supporting_handles"])
    assert pack.policy_version == "editorial-enrichment-evidence-pack-v8-relation-support"
    assert pack.policy_version == EDITORIAL_ENRICHMENT_EVIDENCE_PACK_POLICY_VERSION
    assert {pack._reserve_handle_to_ref[handle] for handle in supporting_handles} == {
        fact_ref,
        uncertainty_ref,
    }
    assert supporting_handles <= {str(item["handle"]) for item in pack.reserve_evidence}
    uncertainty_record = next(
        item for item in pack.reserve_evidence if item["kind"] == EvidenceKind.UNCERTAINTY.value
    )
    assert uncertainty_record["text"] == "The annex does not establish a link to the activity."


def test_core_full_narrative_evidence_is_available_after_primary_core():
    snapshot = _snapshot()
    core_id, supporting_id, annex_id = uuid4(), uuid4(), uuid4()
    core = _source(
        core_id,
        facts=(
            ExtractionFactV1(
                category="actors",
                value="Core actor",
                attack_id=None,
                context="",
                evidence_quote="Core actor",
                evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
                source_document_ids=(core_id,),
            ),
        ),
        events=(
            ExtractionEventV1(
                event_date=date(2026, 1, 2),
                date_text=None,
                text="The core operation began.",
                context="",
                evidence_quote="The core operation began.",
                evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
                source_document_ids=(core_id,),
            ),
        ),
        url_suffix="core",
    )
    supporting = _source(
        supporting_id,
        tier=ProductionReferenceTier.CORE,
        profile=ExtractionProfile.FULL,
        role=SourceRole.INDEPENDENT,
        editorial_role=ProductionEditorialRole.CORROBORATION,
        facts=(
            ExtractionFactV1(
                category="malware",
                value="Independent tool",
                attack_id=None,
                context="",
                evidence_quote="Independent tool",
                evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
                source_document_ids=(supporting_id,),
            ),
        ),
        events=(
            ExtractionEventV1(
                event_date=date(2026, 1, 3),
                date_text=None,
                text="Independent analysis confirmed the activity.",
                context="",
                evidence_quote="Independent analysis confirmed the activity.",
                evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
                source_document_ids=(supporting_id,),
            ),
        ),
        url_suffix="corroborating-core",
    )
    annex = _source(
        annex_id,
        tier=ProductionReferenceTier.TECHNICAL,
        kind=ProductionReferenceKind.TECHNICAL_RESOURCE,
        profile=ExtractionProfile.IOC_RULES,
        editorial_role=ProductionEditorialRole.CONTEXT,
        facts=(
            ExtractionFactV1(
                category="files",
                value="Annex-only narrative must stay technical",
                attack_id=None,
                context="",
                evidence_quote="Annex-only narrative must stay technical",
                evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
                source_document_ids=(annex_id,),
            ),
        ),
        indicators=(
            ExtractionIndicatorV1(
                value="annex.example",
                artifact_type=ArtifactType.DOMAIN,
                indicator_status=ExtractionIndicatorStatus.CONFIRMED_IOC,
                context="Published in an IOC annex.",
                evidence_quote="annex.example",
                evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
                source_document_ids=(annex_id,),
            ),
        ),
        url_suffix="technical-annex",
    )
    extraction = _extraction(
        subject_id=snapshot.subject_id,
        input_hash=snapshot.input_hash,
        sources=(supporting, annex, core),
    )
    synthesis = _synthesis(extraction)

    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    core_positions = [
        index
        for index, record in enumerate(pack.narrative_evidence)
        if record["source_role"] == "primary"
    ]
    supporting_positions = [
        index
        for index, record in enumerate(pack.narrative_evidence)
        if record["source_role"] == "independent"
    ]

    independent_kinds = {
        record["kind"]
        for record in pack.narrative_evidence
        if record["source_role"] == "independent"
    }
    assert independent_kinds == {
        "fact",
        "event",
    }
    assert max(core_positions) < min(supporting_positions)
    assert all(
        record["editorial_role"] == ProductionEditorialRole.CORROBORATION.value
        for record in pack.narrative_evidence
        if record["source_role"] == "independent"
    )
    assert "Annex-only narrative must stay technical" not in str(pack.narrative_evidence)
    assert [record["value"] for record in pack.technical_evidence] == ["annex.example"]
    assert str(supporting_id) not in json.dumps([dict(item) for item in pack.narrative_evidence])
    assert str(annex_id) not in json.dumps([dict(item) for item in pack.technical_evidence])


def test_proposal_materializes_tables_diagrams_and_empty_decisions() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)

    enrichment = validate_editorial_enrichment_proposal(
        _proposal("E001"), pack, extraction, synthesis
    )
    empty = validate_editorial_enrichment_proposal(
        {"tables": [], "diagrams": []}, pack, extraction, synthesis
    )

    assert len(enrichment.tables) == len(enrichment.diagrams) == 1
    assert enrichment.source_figures == ()
    assert enrichment.tables[0].rows[0].evidence_refs == (pack.resolve_handle("E001"),)
    assert empty.tables == empty.diagrams == empty.source_figures == ()


def test_strict_proposal_rejects_extra_keys_missing_evidence_and_unknown_handles() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)

    with pytest.raises(EditorialEnrichmentProposalControlError) as extra:
        validate_editorial_enrichment_proposal(
            {"tables": [], "diagrams": [], "source_figures": []}, pack, extraction, synthesis
        )
    assert extra.value.code is EditorialEnrichmentStageErrorCode.OUTPUT_INVALID

    malformed = _proposal("E001").model_dump(mode="json")
    del malformed["tables"][0]["rows"][0]["evidence_handles"]
    with pytest.raises(EditorialEnrichmentProposalControlError) as missing:
        validate_editorial_enrichment_proposal(malformed, pack, extraction, synthesis)
    assert missing.value.code is EditorialEnrichmentStageErrorCode.OUTPUT_INVALID

    with pytest.raises(EditorialEnrichmentProposalControlError) as unknown:
        validate_editorial_enrichment_proposal(_proposal("E999"), pack, extraction, synthesis)
    assert unknown.value.code is EditorialEnrichmentStageErrorCode.UNKNOWN_EVIDENCE


def _colliding_proposal(collision: str) -> dict[str, object]:
    proposal = _proposal("E001").model_dump(mode="json")
    if collision == "duplicate_table_keys":
        duplicate = dict(proposal["tables"][0])
        duplicate["purpose"] = {
            **duplicate["purpose"],
            "question": "Which different named tool is documented?",
        }
        proposal["tables"] = [proposal["tables"][0], duplicate]
    else:
        proposal["diagrams"][0]["key"] = proposal["tables"][0]["key"]
    return proposal


@pytest.mark.parametrize("collision", ["duplicate_table_keys", "table_key_equals_diagram_key"])
def test_global_key_collision_is_output_invalid_not_a_raw_domain_error(collision: str) -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)

    with pytest.raises(EditorialEnrichmentProposalControlError) as caught:
        validate_editorial_enrichment_proposal(
            _colliding_proposal(collision), pack, extraction, synthesis
        )

    assert caught.value.code is EditorialEnrichmentStageErrorCode.OUTPUT_INVALID
    assert "Editorial enrichment keys must be globally unique" in str(caught.value)


@pytest.mark.parametrize(
    "groups",
    (
        [{"group_id": "empty", "label": "Empty", "node_ids": []}],
        [
            {"group_id": "first", "label": "First", "node_ids": ["malware"]},
            {"group_id": "second", "label": "Second", "node_ids": ["malware", "execution"]},
        ],
        [{"group_id": "stage", "label": "Stage", "node_ids": ["malware", "malware"]}],
    ),
)
def test_invalid_diagram_groups_are_output_invalid_not_a_raw_domain_error(
    groups: list[dict[str, object]],
) -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    proposal = _proposal("E001").model_dump(mode="json")
    proposal["diagrams"][0]["groups"] = groups

    validation_rejections: list[enrichment_module.EditorialEnrichmentValidationRejection] = []
    enrichment = validate_editorial_enrichment_proposal(
        proposal,
        pack,
        extraction,
        synthesis,
        validation_rejections=validation_rejections,
    )

    assert len(enrichment.tables) == 1
    assert enrichment.diagrams == ()
    assert len(validation_rejections) == 1
    assert validation_rejections[0].kind == "DIAGRAM"
    assert validation_rejections[0].reason_code.endswith(
        EditorialEnrichmentStageErrorCode.OUTPUT_INVALID.value
    )


def test_prompt_output_contract_example_satisfies_the_enforced_contract() -> None:
    contract = editorial_enrichment_output_contract_example()

    assert isinstance(contract, str)
    assert "COLUMN C001" in contract and "ROW R001" in contract
    assert "NODE N001" in contract and "RELATION L001" in contract
    assert "ROLE: infrastructure" in contract
    assert "TITLE: Résolution via une adresse Bitcoin" in contract
    assert "RELATION_TYPE is required" in contract
    assert "factual | inference | comparison" in contract
    assert "PROFILE: FLOW" in contract
    assert "DIRECTION: directed" in contract
    assert "NO USEFUL ENRICHMENT" in contract
    assert "FIGURE P001" in contract and "NEEDS N001" in contract
    assert "EVIDENCE: E001" in contract
    assert "D2" in contract
    assert "CHART" in contract
    assert "CHART accepte KIND timeline ou bar." in contract
    assert (
        "Une représentation existante de la source est prioritaire sur une représentation "
        "reconstruite, lorsque les deux répondent à la même question analytique."
    ) in contract
    assert "Deux enrichissements ne doivent pas répondre à la même question analytique." in contract

    article_contract = editorial_enrichment_output_contract_example(
        publication_kind=PublicationKind.ARTICLE,
        maximum_figure_proposals=9,
    )
    brief_contract = editorial_enrichment_output_contract_example(
        publication_kind=PublicationKind.BRIEF,
        maximum_figure_proposals=9,
    )
    assert "au moins deux TABLE utiles" in article_contract
    assert "au moins un DIAGRAMME" in article_contract
    assert "timeline à dates exactes" in article_contract
    assert "FIGURE SOURCE archivées pertinentes" in article_contract
    assert "TABLE MINIMUM NOT MET" in article_contract
    assert "DIAGRAM OMITTED" in article_contract
    assert "ne dépasse jamais 9" in article_contract
    assert "Règles ARTICLE R7" not in brief_contract
    assert "TABLE MINIMUM NOT MET" not in brief_contract
    assert "FIGURE SOURCE proposées ne dépasse jamais 3" in brief_contract
    assert "aucun minimum de table" in brief_contract.casefold()
    assert "N'effectue aucune recherche Web" in brief_contract


def test_prompt_uses_analytic_intent_without_row_or_node_quotas() -> None:
    snapshot = _snapshot()
    run = ProductionRun(subject_id=_SUBJECT_ID, edition_id=uuid4())
    snapshot = replace(snapshot, production_run_id=run.id)
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    document = _document()
    import asyncio

    access_policy = asyncio.run(
        build_synthesis_access_policy(snapshot, extraction, _MemorySourceDocuments((document,)))
    )
    request = build_editorial_enrichment_model_request(
        run, snapshot, extraction, synthesis, pack, access_policy
    )
    prompt_payload = json.loads(request.text)

    for field in (
        "PURPOSE",
        "DATA",
        "GAIN",
        "SCOPE",
        "PURPOSE_EVIDENCE",
        "LIMITS",
        "PLACEMENT",
        "PLACEMENT_REASON",
    ):
        assert field in request.text
    assert "comprehension gain" in request.text.lower() or "avantage sur le paragraphe" in (
        request.text.lower()
    )
    assert "table_rows" not in request.text
    assert "diagram_nodes" not in request.text
    assert "row or node target exists" in request.text
    assert "control-plane and data-plane" in request.text
    assert "diagram_node_roles" in prompt_payload["editorial_guidance"]
    assert prompt_payload["editorial_guidance"]["diagram_profiles"] == {
        "flow": (
            "Documented infection, exploitation, exfiltration, C2, and malware-loading sequences."
        ),
        "architecture": "Victim, proxy, backend, C2, and framework components.",
        "relationship": (
            "Document, file, URL, domain, IP, sample, parent, and hunting pivots; "
            "composition reference: figure 21 of the Russian bulletin."
        ),
    }
    assert "nœud est un nom court" in request.text
    assert "caption qui porte le détail utile" in request.text.lower()
    assert "Les comparaisons sont toujours undirected" in request.text
    assert "aucun groupe décoratif" in request.text
    assert "diagrammes : choisis PROFILE" in request.text
    assert prompt_payload["editorial_guidance"]["diagram_layout_budgets"]["maximum_nodes"] == 8
    layout_budgets = prompt_payload["editorial_guidance"]["diagram_layout_budgets"]
    assert "vertical_when_nodes_over" not in layout_budgets
    assert "vertical_when_label_characters_over" not in layout_budgets
    assert "plus de 4 nœuds" not in request.text
    assert "infection_chain aux étapes ordonnées d'une intrusion" in request.text
    assert "Détermine intérieurement une question analytique" in request.text
    assert "ne produis pas de bloc QUESTION" in request.text
    assert "DIRECTION est une préférence de rendu" in request.text
    assert "CHART accepte KIND timeline ou bar." in request.text
    assert "plusieurs valeurs exactes doivent être consultées rapidement" in request.text
    assert "Domaine | Date | Acteur" in request.text
    assert "pour comprendre leur répartition dans le temps, choisis CHART" in request.text
    assert "Aucun quota minimal de médias ne s'applique" in request.text
    assert prompt_payload["editorial_guidance"]["analytic_validation_policy_version"] == (
        enrichment_module.EDITORIAL_ENRICHMENT_ANALYTIC_POLICY_VERSION
    )


def test_parser_keeps_table_rows_unbounded_and_accepts_eight_diagram_nodes() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    proposal = _proposal("E001")
    table = proposal.tables[0].model_copy(
        update={
            "rows": tuple(
                TableRowProposalV1(
                    cells=(f"Item {index:03d}", f"Detail {index:03d}"),
                    evidence_handles=("E001",),
                )
                for index in range(1, 52)
            )
        }
    )
    diagram = proposal.diagrams[0]
    nodes = (
        *diagram.nodes,
        *(
            diagram.nodes[0].model_copy(
                update={"node_id": f"component_{index}", "label": f"Component {index}"}
            )
            for index in range(3, 9)
        ),
    )
    diagram = diagram.model_copy(
        update={"nodes": nodes, "direction": EnrichmentDiagramDirection.TOP_TO_BOTTOM}
    )
    proposal = proposal.model_copy(update={"tables": (table,), "diagrams": (diagram,)})

    result = parse_editorial_enrichment_proposal_wire(_proposal_to_wire(proposal), pack)

    assert result.proposal is not None
    assert len(result.proposal.tables[0].rows) == 51
    assert len(result.proposal.diagrams[0].nodes) == 8


def test_diagram_with_long_labels_normalizes_to_top_to_bottom_direction() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    wire = _proposal_to_wire(_proposal("E001")).replace(
        "LABEL: ExampleRAT", "LABEL: Résolution Bitcoin serveur C2 iranien", 1
    )
    pack = replace(
        pack,
        narrative_evidence=(
            {
                "handle": "E001",
                "context": (
                    "Résolution Bitcoin serveur C2 iranien launches execution. "
                    "The documented execution stage is stated here."
                ),
            },
        ),
    )

    result = parse_editorial_enrichment_proposal_wire(wire, pack)

    assert result.proposal is not None
    assert len(result.proposal.diagrams) == 1
    assert result.proposal.diagrams[0].direction is EnrichmentDiagramDirection.TOP_TO_BOTTOM
    assert "editorial_enrichment_diagram_direction_normalized" in result.transformations


@pytest.mark.parametrize("label_kind", ("relation", "group"))
def test_diagram_relation_and_group_labels_normalize_to_top_to_bottom_direction(
    label_kind: str,
) -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    proposal_payload = _proposal("E001").model_dump(mode="json")
    diagram_payload = proposal_payload["diagrams"][0]
    if label_kind == "relation":
        diagram_payload["edges"][0]["label"] = "ExampleRAT launches execution through"
        pack = replace(
            pack,
            narrative_evidence=(
                {
                    "handle": "E001",
                    "context": (
                        "ExampleRAT launches execution through the documented execution stage."
                    ),
                },
            ),
        )
    else:
        diagram_payload["groups"] = [
            {
                "group_id": "source-group",
                "label": "x" * 31,
                "node_ids": ["malware"],
            }
        ]
    proposal = EditorialEnrichmentProposalV1.model_validate(proposal_payload)

    result = parse_editorial_enrichment_proposal_wire(_proposal_to_wire(proposal), pack)

    assert result.proposal is not None
    assert len(result.proposal.diagrams) == 1
    assert result.proposal.diagrams[0].direction is EnrichmentDiagramDirection.TOP_TO_BOTTOM
    assert "editorial_enrichment_diagram_direction_normalized" in result.transformations


def test_purpose_is_required_and_duplicate_questions_reject_only_one_sibling() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    wire = _proposal_to_wire(_proposal("E001"))

    missing_purpose = wire.replace("PURPOSE: Which named tool is documented?", "PURPOSE:", 1)
    missing_result = parse_editorial_enrichment_proposal_wire(missing_purpose, pack)
    assert missing_result.proposal is not None
    assert missing_result.proposal.tables == ()
    assert len(missing_result.proposal.diagrams) == 1
    assert "editorial_enrichment_analytic_purpose_missing_or_invalid" in {
        item.reason_code for item in missing_result.rejections
    }

    duplicate_purpose = wire.replace(
        "PURPOSE: Does ExampleRAT launch an execution step?",
        "PURPOSE: Which named tool is documented?!",
        1,
    )
    duplicate_result = parse_editorial_enrichment_proposal_wire(duplicate_purpose, pack)
    assert duplicate_result.proposal is not None
    assert len(duplicate_result.proposal.tables) == 1
    assert duplicate_result.proposal.diagrams == ()
    assert "editorial_enrichment_duplicate_analytic_purpose" in {
        item.reason_code for item in duplicate_result.rejections
    }


def test_fixture_a_source_figure_wins_over_duplicate_analytic_media() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    catalog = build_editorial_figure_catalog(extraction, _figure_inventory(extraction))
    question = "What execution action does ExampleRAT perform?"
    proposal_wire = _proposal_to_wire(_proposal("E001"))
    table_wire = _top_wire_block(proposal_wire, "TABLE T001").replace(
        "PURPOSE: Which named tool is documented?", f"PURPOSE: {question}", 1
    )
    diagram_wire = _top_wire_block(proposal_wire, "DIAGRAM D001").replace(
        "PURPOSE: Does ExampleRAT launch an execution step?", f"PURPOSE: {question}", 1
    )
    chart_wire = f"""CHART C001
KEY: execution_timeline
KIND: timeline
TITLE: ExampleRAT execution events
PURPOSE: {question}
DATA: E001 describes the execution event.
GAIN: A time axis makes the recorded event easy to locate.
SCOPE: The one event stated in E001.
PURPOSE_EVIDENCE: E001
LIMITS: No other event is included.
PLACEMENT: after_lead
PLACEMENT_REASON: Place beside the execution description.
POINT P001
DATE: 2026-01-03
LABEL: ExampleRAT
SERIES: ExampleRAT execution
EVIDENCE: E001
END POINT
END CHART"""
    wire = "\n\n".join(
        (_figure_wire(purpose_question=question), table_wire, diagram_wire, chart_wire)
    )

    parsed = parse_editorial_enrichment_proposal_wire(wire, pack, figure_catalog=catalog)

    assert parsed.proposal is not None
    assert len(parsed.proposal.figures) == 1
    assert parsed.proposal.tables == ()
    assert parsed.proposal.diagrams == ()
    assert parsed.proposal.charts == ()
    assert {item.reason_code for item in parsed.rejections} == {
        "editorial_enrichment_source_figure_preferred_over_reconstruction"
    }
    assert any(
        warning.startswith("editorial_enrichment_source_figure_preferred_over_reconstruction:F001:")
        for warning in parsed.warnings
    )
    assert any(
        warning.startswith(
            "editorial_enrichment_source_figure_preferred_over_reconstruction:F001:TABLE:T001"
        )
        for warning in parsed.warnings
    )

    enrichment = validate_editorial_enrichment_proposal(
        parsed.proposal,
        pack,
        extraction,
        synthesis,
        figure_catalog=catalog,
        warnings=parsed.warnings,
    )
    figure = next(item for item in enrichment.source_figures if item.purpose is not None)
    payload = editorial_enrichment_to_json(enrichment)
    restored = editorial_enrichment_from_json(payload)
    assert figure.purpose is not None
    assert restored.source_figures[-1].purpose == figure.purpose


def test_table_duplicate_chart_is_rejected_before_and_after_repair() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    table_wire = _top_wire_block(_proposal_to_wire(_proposal("E001")), "TABLE T001")
    question = next(
        line.removeprefix("PURPOSE: ")
        for line in table_wire.splitlines()
        if line.startswith("PURPOSE: ")
    )
    chart_wire = f"""CHART C001
KEY: execution_timeline
KIND: timeline
TITLE: ExampleRAT execution events
PURPOSE: {question}
DATA: E001 describes the execution event.
GAIN: A time axis makes the recorded event easy to locate.
SCOPE: The one event stated in E001.
PURPOSE_EVIDENCE: E001
LIMITS: No other event is included.
PLACEMENT: after_lead
PLACEMENT_REASON: Place beside the execution description.
POINT P001
DATE: 2026-01-03
LABEL: ExampleRAT
SERIES: ExampleRAT execution
EVIDENCE: E001
END POINT
END CHART"""

    for wire in (f"{table_wire}\n\n{chart_wire}", f"{chart_wire}\n\n{table_wire}"):
        parsed = parse_editorial_enrichment_proposal_wire(wire, pack)
        assert parsed.proposal is not None
        assert parsed.proposal.tables == ()
        assert len(parsed.proposal.charts) == 1
        assert "editorial_enrichment_table_duplicates_chart" in {
            item.reason_code for item in parsed.rejections
        }
        assert any(
            warning.startswith("editorial_enrichment_table_duplicates_chart:")
            for warning in parsed.warnings
        )

    first_pass = parse_editorial_enrichment_proposal_wire(f"{chart_wire}\n\n{table_wire}", pack)
    repair_pass = parse_editorial_enrichment_proposal_wire(table_wire, pack)
    merged, repaired, _unexpected = enrichment_module._merge_repaired_editorial_enrichment_proposal(
        first_pass, repair_pass, first_pass.rejected_blocks
    )

    assert merged.proposal is not None
    assert merged.proposal.tables == ()
    assert len(merged.proposal.charts) == 1
    assert repaired == ()
    assert "editorial_enrichment_table_duplicates_chart" in {
        item.reason_code for item in merged.rejections
    }
    assert any(
        warning.startswith("editorial_enrichment_table_duplicates_chart:")
        for warning in merged.warnings
    )


def test_repaired_table_duplicate_source_figure_is_rejected() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    catalog = build_editorial_figure_catalog(extraction, _figure_inventory(extraction))
    question = "What execution action does ExampleRAT perform?"
    table_wire = _top_wire_block(_proposal_to_wire(_proposal("E001")), "TABLE T001")
    table_wire = table_wire.replace(
        "PURPOSE: Which named tool is documented?", f"PURPOSE: {question}", 1
    )
    figure_wire = _figure_wire(purpose_question=question)
    first_pass = parse_editorial_enrichment_proposal_wire(
        f"{figure_wire}\n\n{table_wire}", pack, figure_catalog=catalog
    )
    repair_pass = parse_editorial_enrichment_proposal_wire(table_wire, pack)
    merged, repaired, _unexpected = enrichment_module._merge_repaired_editorial_enrichment_proposal(
        first_pass, repair_pass, first_pass.rejected_blocks
    )

    assert merged.proposal is not None
    assert len(merged.proposal.figures) == 1
    assert merged.proposal.tables == ()
    assert repaired == ()
    assert "editorial_enrichment_source_figure_preferred_over_reconstruction" in {
        item.reason_code for item in merged.rejections
    }
    assert any(
        warning.startswith(
            "editorial_enrichment_source_figure_preferred_over_reconstruction:F001:TABLE:tools_table"
        )
        for warning in merged.warnings
    )


def test_repaired_source_figure_rejects_an_already_accepted_duplicate_table() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    catalog = build_editorial_figure_catalog(extraction, _figure_inventory(extraction))
    question = "What execution action does ExampleRAT perform?"
    table_wire = _top_wire_block(_proposal_to_wire(_proposal("E001")), "TABLE T001")
    table_wire = table_wire.replace(
        "PURPOSE: Which named tool is documented?", f"PURPOSE: {question}", 1
    )
    invalid_figure_wire = _figure_wire(purpose_question=question).replace(
        "REASON: The source figure clarifies the execution context.\n", ""
    )
    first_pass = parse_editorial_enrichment_proposal_wire(
        f"{table_wire}\n\n{invalid_figure_wire}", pack, figure_catalog=catalog
    )
    repair_pass = parse_editorial_enrichment_proposal_wire(
        _figure_wire(purpose_question=question), pack, figure_catalog=catalog
    )
    merged, repaired, _unexpected = enrichment_module._merge_repaired_editorial_enrichment_proposal(
        first_pass, repair_pass, first_pass.rejected_blocks
    )

    assert merged.proposal is not None
    assert len(merged.proposal.figures) == 1
    assert merged.proposal.tables == ()
    assert repaired == (("FIGURE", "P001"),)
    assert "editorial_enrichment_source_figure_preferred_over_reconstruction" in {
        item.reason_code for item in merged.rejections
    }
    assert any(
        warning.startswith(
            "editorial_enrichment_source_figure_preferred_over_reconstruction:F001:TABLE:tools_table"
        )
        for warning in merged.warnings
    )


def test_fixture_b_c2_without_source_figure_keeps_the_diagram() -> None:
    text = "ExampleRAT sends commands to c2.example.test through DNS."
    fact = ExtractionFactV1(
        category="infrastructure",
        value=text,
        attack_id=None,
        context=text,
        evidence_quote=text,
        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
        source_document_ids=(_DOCUMENT_ID,),
    )
    snapshot = _snapshot()
    extraction = _extraction(facts=(fact,), input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    wire = """DIAGRAM D001
KEY: c2_flow
KIND: network_flow
TITLE: Communication avec le serveur C2
PURPOSE: How does ExampleRAT contact its C2 server?
DATA: ExampleRAT sends commands to c2.example.test through DNS.
GAIN: Two nodes make the documented communication path visible.
SCOPE: The single communication path stated in E001.
PURPOSE_EVIDENCE: E001
LIMITS: No other C2 endpoint is documented.
DIRECTION: left_to_right
PLACEMENT: after_lead
PLACEMENT_REASON: Place beside the paragraph that describes the C2 communication.
NODE N001
ID: implant
ROLE: malware_tool
LABEL: ExampleRAT
EVIDENCE: E001
END NODE
NODE N002
ID: c2
ROLE: infrastructure
LABEL: c2.example.test
EVIDENCE: E001
END NODE
RELATION L001
FROM: implant
TO: c2
RELATION_TYPE: factual
LABEL: sends commands to
EVIDENCE: E001
END RELATION
END DIAGRAM"""

    parsed = parse_editorial_enrichment_proposal_wire(wire, pack)

    assert parsed.proposal is not None
    assert parsed.proposal.tables == ()
    assert len(parsed.proposal.diagrams) == 1
    assert parsed.proposal.figures == ()


def test_fixture_c_domain_registration_wire_produces_and_roundtrips_one_chart() -> None:
    snapshot = _snapshot()
    fact_text = (
        "Registered domains alpha.example and beta.example were first registered on "
        "2026-08-25 and 2026-08-27, respectively."
    )
    fact = ExtractionFactV1(
        category="infrastructure",
        value=fact_text,
        attack_id=None,
        context=fact_text,
        evidence_quote=fact_text,
        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
        source_document_ids=(_DOCUMENT_ID,),
    )
    extraction = _extraction(facts=(fact,), input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    contract = editorial_enrichment_output_contract_example()
    wire = """CHART C001
KEY: domains_created_in_time
KIND: timeline
TITLE: Domain registrations over time
CAPTION: Registration dates reported for two domains.
PURPOSE: When were these domains first registered?
DATA: The report gives two domain registration dates.
GAIN: A time axis places the reported registrations in sequence.
SCOPE: Only the two domain registration dates in the supplied evidence.
PURPOSE_EVIDENCE: E001
LIMITS: No activity between these dates is inferred.
PLACEMENT: after_lead
PLACEMENT_REASON: Place beside the infrastructure analysis.
POINT P001
DATE: 2026-08-25
LABEL: alpha.example
SERIES: Registered domains
EVIDENCE: E001
END POINT
POINT P002
DATE: 2026-08-27
LABEL: beta.example
SERIES: Registered domains
EVIDENCE: E001
END POINT
END CHART"""
    parsed = parse_editorial_enrichment_proposal_wire(wire, pack)
    assert parsed.proposal is not None
    assert len(parsed.proposal.charts) == 1
    enrichment = validate_editorial_enrichment_proposal(
        parsed.proposal, pack, extraction, synthesis
    )
    payload = editorial_enrichment_to_json(enrichment)
    restored = editorial_enrichment_from_json(payload)

    assert EditorialMediaType.CHART.value == "chart"
    assert "les informations sont-elles principalement temporelles" in contract
    assert "OUI → CHART" in contract
    assert "ce contrat n'accepte pas encore" not in contract
    assert "CHART C001" in contract and "POINT P001" in contract
    assert enrichment.charts[0].key == "domains_created_in_time"
    assert len(restored.charts) == 1
    assert restored.charts[0].points == enrichment.charts[0].points

    for invalid_wire in (
        wire.replace("DATE: 2026-08-25", "DATE: 2026-08-24", 1),
        wire.replace("LABEL: alpha.example", "LABEL: gamma.example", 1),
        wire.replace("SERIES: Registered domains", "SERIES: Unrelated series", 1),
    ):
        invalid = parse_editorial_enrichment_proposal_wire(invalid_wire, pack)
        assert invalid.proposal is not None
        validation_rejections = []
        enrichment = validate_editorial_enrichment_proposal(
            invalid.proposal,
            pack,
            extraction,
            synthesis,
            validation_rejections=validation_rejections,
        )
        assert enrichment.charts == ()
        assert len(validation_rejections) == 1
        assert validation_rejections[0].kind == "CHART"

    missing_evidence = parse_editorial_enrichment_proposal_wire(
        wire.replace("EVIDENCE: E001\nEND POINT", "END POINT", 1), pack
    )
    assert missing_evidence.proposal is None
    assert missing_evidence.error_code == "editorial_enrichment_no_valid_blocks"


def test_evidence_backed_bar_chart_wire_parses_exact_values_axes_and_unit() -> None:
    snapshot = _snapshot()
    fact_text = "Alpha had 12 endpoints and Beta had 18 endpoints."
    fact = ExtractionFactV1(
        category="other_technical",
        value=fact_text,
        attack_id=None,
        context=fact_text,
        evidence_quote=fact_text,
        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
        source_document_ids=(_DOCUMENT_ID,),
    )
    extraction = _extraction(facts=(fact,), input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    wire = """CHART C001
KEY: reported_endpoint_counts
KIND: bar
TITLE: Comptes rapportés
CAPTION: Deux catégories documentées.
PURPOSE: Quels nombres sont rapportés pour Alpha et Beta ?
DATA: La source donne deux nombres exacts avec la même unité.
GAIN: La comparaison rend les nombres et leur écart visibles.
SCOPE: Alpha et Beta tels que cités.
PURPOSE_EVIDENCE: E001
LIMITS: Aucune autre catégorie n'est extrapolée.
PLACEMENT: after_lead
PLACEMENT_REASON: Présenter la comparaison après le résumé.
CATEGORY_AXIS_LABEL: Catégorie
VALUE_AXIS_LABEL: Nombre rapporté
UNIT: endpoints
POINT P001
LABEL: Alpha
VALUE: 12
SERIES: endpoints
EVIDENCE: E001
END POINT
POINT P002
LABEL: Beta
VALUE: 18
SERIES: endpoints
EVIDENCE: E001
END POINT
END CHART"""

    parsed = parse_editorial_enrichment_proposal_wire(wire, pack)

    assert parsed.proposal is not None, parsed.rejections
    assert len(parsed.proposal.charts) == 1
    chart_proposal = parsed.proposal.charts[0]
    assert chart_proposal.kind is ChartKind.BAR
    assert [point.value for point in chart_proposal.points] == [Decimal("12"), Decimal("18")]
    assert chart_proposal.category_axis_label == "Catégorie"
    assert chart_proposal.value_axis_label == "Nombre rapporté"
    assert chart_proposal.unit == "endpoints"
    enrichment = validate_editorial_enrichment_proposal(
        parsed.proposal,
        pack,
        extraction,
        synthesis,
    )
    serialized = editorial_enrichment_to_json(enrichment)
    assert serialized["schema_version"] == 10
    assert serialized["charts"][0]["points"][0]["value"] == "12"
    assert serialized["charts"][0]["unit"] == "endpoints"


def _bar_chart_proposal_payload(
    *,
    evidence_handles: tuple[str, ...],
    point_handles: tuple[tuple[str, ...], tuple[str, ...]],
    title: str = "Reported endpoint counts",
) -> dict[str, object]:
    return {
        "charts": [
            {
                "key": "reported_endpoint_counts",
                "kind": "bar",
                "title": title,
                "caption": "The two documented counts.",
                "placement": {"kind": EnrichmentPlacementKind.AFTER_LEAD},
                "purpose": {
                    "question": "Which endpoint counts are reported?",
                    "available_data": "The two cited endpoint counts.",
                    "comprehension_gain": "Compare the documented counts.",
                    "scope": "Only the two cited records.",
                    "evidence_handles": evidence_handles,
                    "knowledge_limits": "No additional count is inferred.",
                    "placement_reason": "Place beside the count summary.",
                },
                "points": [
                    {
                        "label": "Alpha",
                        "date": None,
                        "series": "endpoints",
                        "evidence_handles": point_handles[0],
                        "value": Decimal("12"),
                    },
                    {
                        "label": "Beta",
                        "date": None,
                        "series": "endpoints",
                        "evidence_handles": point_handles[1],
                        "value": Decimal("18"),
                    },
                ],
                "category_axis_label": "Category",
                "value_axis_label": "Reported count",
                "unit": "endpoints",
            }
        ]
    }


def _bar_chart_validation_inputs(
    texts: tuple[str, ...],
) -> tuple[
    ProductionInputSnapshot,
    ProductionExtractionV1,
    ProductionSynthesisV1,
    EditorialEnrichmentEvidencePackV1,
    dict[str, str],
]:
    snapshot = _snapshot()
    facts = tuple(
        ExtractionFactV1(
            category="other_technical",
            value=text,
            attack_id=None,
            context=text,
            evidence_quote=text,
            evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
            source_document_ids=(_DOCUMENT_ID,),
        )
        for text in texts
    )
    extraction = _extraction(facts=facts, input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    handles_by_text = {str(item["value"]): str(item["handle"]) for item in pack.narrative_evidence}
    return snapshot, extraction, synthesis, pack, handles_by_text


def test_bridge_bar_point_requires_value_and_unit_in_the_same_evidence() -> None:
    _, extraction, synthesis, pack, handles = _bar_chart_validation_inputs(
        ("Alpha reported 12 observations.", "Beta reported 18 endpoints.")
    )
    alpha_handle = handles["Alpha reported 12 observations."]
    beta_handle = handles["Beta reported 18 endpoints."]
    split_evidence = EditorialEnrichmentProposalV1.model_validate(
        _bar_chart_proposal_payload(
            evidence_handles=(alpha_handle, beta_handle),
            point_handles=((alpha_handle, beta_handle), (beta_handle,)),
        )
    )

    with pytest.raises(EditorialEnrichmentProposalControlError) as caught:
        validate_editorial_enrichment_proposal(
            split_evidence,
            pack,
            extraction,
            synthesis,
            _drop_invalid_blocks=False,
        )

    assert caught.value.code is EditorialEnrichmentStageErrorCode.UNKNOWN_TECHNICAL_VALUE
    assert caught.value.diagnostic_code == "bar_chart_value_not_evidenced"

    _, same_extraction, same_synthesis, same_pack, same_handles = _bar_chart_validation_inputs(
        ("Alpha reported 12 endpoints and Beta reported 18 endpoints.",)
    )
    same_handle = same_handles["Alpha reported 12 endpoints and Beta reported 18 endpoints."]
    same_evidence = EditorialEnrichmentProposalV1.model_validate(
        _bar_chart_proposal_payload(
            evidence_handles=(same_handle,),
            point_handles=((same_handle,), (same_handle,)),
        )
    )
    result = validate_editorial_enrichment_proposal(
        same_evidence,
        same_pack,
        same_extraction,
        same_synthesis,
    )
    assert len(result.charts) == 1


def test_bridge_bar_chart_rejects_raw_urls_in_display_text() -> None:
    _, extraction, synthesis, pack, handles = _bar_chart_validation_inputs(
        ("Alpha reported 12 endpoints and Beta reported 18 endpoints.",)
    )
    handle = handles["Alpha reported 12 endpoints and Beta reported 18 endpoints."]
    proposal = EditorialEnrichmentProposalV1.model_validate(
        _bar_chart_proposal_payload(
            evidence_handles=(handle,),
            point_handles=((handle,), (handle,)),
            title="https://example.test/report",
        )
    )

    with pytest.raises(EditorialEnrichmentProposalControlError) as caught:
        validate_editorial_enrichment_proposal(
            proposal,
            pack,
            extraction,
            synthesis,
            _drop_invalid_blocks=False,
        )

    assert caught.value.code is EditorialEnrichmentStageErrorCode.OUTPUT_INVALID
    assert caught.value.diagnostic_code == "bar_chart_raw_url_forbidden"


def test_bridge_table_rejects_raw_urls_in_display_text() -> None:
    _, extraction, synthesis, pack, handles = _bar_chart_validation_inputs(
        ("Alpha reported 12 endpoints and Beta reported 18 endpoints.",)
    )
    handle = handles["Alpha reported 12 endpoints and Beta reported 18 endpoints."]
    proposal = EditorialEnrichmentProposalV1.model_validate(
        {
            "tables": [
                {
                    "key": "reported_endpoint_counts",
                    "kind": "custom",
                    "title": "www.example.test/report",
                    "caption": "The two documented counts.",
                    "columns": [
                        {"key": "category", "label": "Category"},
                        {"key": "count", "label": "Count"},
                    ],
                    "rows": [
                        {"cells": ["Alpha", "12"], "evidence_handles": [handle]},
                        {"cells": ["Beta", "18"], "evidence_handles": [handle]},
                    ],
                    "placement": {"kind": EnrichmentPlacementKind.AFTER_LEAD},
                    "purpose": {
                        "question": "Which counts are reported?",
                        "available_data": "The two cited counts.",
                        "comprehension_gain": "Compare the documented counts.",
                        "scope": "Only the two cited records.",
                        "evidence_handles": [handle],
                        "knowledge_limits": "No additional count is inferred.",
                        "placement_reason": "Place beside the count summary.",
                    },
                }
            ]
        }
    )

    with pytest.raises(EditorialEnrichmentProposalControlError) as caught:
        validate_editorial_enrichment_proposal(
            proposal,
            pack,
            extraction,
            synthesis,
            _drop_invalid_blocks=False,
        )

    assert caught.value.code is EditorialEnrichmentStageErrorCode.OUTPUT_INVALID
    assert caught.value.diagnostic_code == "table_raw_url_forbidden"


def test_enrichment_diagnostic_code_does_not_expose_chart_keys() -> None:
    assert (
        enrichment_module._editorial_enrichment_diagnostic_code(
            "chart_purpose_evidence_not_used_by_points:client_case_alpha",
            fallback=EditorialEnrichmentStageErrorCode.OUTPUT_INVALID.value,
        )
        == "chart_purpose_evidence_not_used_by_points"
    )


def test_fixture_d_structured_exfiltration_mapping_keeps_one_table() -> None:
    text = (
        "Credentials are collected during exfiltration at the collection step under "
        "identifier account_id. Passwords are exfiltrated during credential theft under "
        "identifier password_list."
    )
    fact = ExtractionFactV1(
        category="other_technical",
        value=text,
        attack_id=None,
        context=text,
        evidence_quote=text,
        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
        source_document_ids=(_DOCUMENT_ID,),
    )
    snapshot = _snapshot()
    extraction = _extraction(facts=(fact,), input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    wire = """TABLE T001
KEY: exfiltration_mapping
KIND: custom
TITLE: Correspondances d'exfiltration documentées
PURPOSE: Which information is exfiltrated at each step and under which identifier?
DATA: E001 pairs each information type with its step and identifier.
GAIN: The three fields make each documented mapping easy to consult.
SCOPE: The two information mappings in E001.
PURPOSE_EVIDENCE: E001
LIMITS: Only the two mappings stated in E001 are included.
PLACEMENT: after_lead
PLACEMENT_REASON: Place beside the paragraph describing the exfiltration mappings.
COLUMN C001
KEY: information
LABEL: Information
END COLUMN
COLUMN C002
KEY: step
LABEL: Step
END COLUMN
COLUMN C003
KEY: identifier
LABEL: Identifier
END COLUMN
ROW R001
CELL: Credentials
CELL: collection
CELL: account_id
EVIDENCE: E001
END ROW
ROW R002
CELL: Passwords
CELL: credential theft
CELL: password_list
EVIDENCE: E001
END ROW
END TABLE"""

    parsed = parse_editorial_enrichment_proposal_wire(wire, pack)

    assert parsed.proposal is not None
    assert len(parsed.proposal.tables) == 1
    assert len(parsed.proposal.tables[0].rows) == 2
    assert [column.label for column in parsed.proposal.tables[0].columns] == [
        "Information",
        "Step",
        "Identifier",
    ]
    assert parsed.proposal.diagrams == ()
    assert parsed.proposal.figures == ()


def test_single_row_table_is_rejected_with_code_and_warning() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    table_wire = _top_wire_block(_proposal_to_wire(_proposal("E001")), "TABLE T001")
    one_row_wire = table_wire.split("ROW R001_002", maxsplit=1)[0] + "END TABLE"

    parsed = parse_editorial_enrichment_proposal_wire(one_row_wire, pack)

    assert parsed.proposal is None
    assert "editorial_enrichment_table_single_row" in {
        item.reason_code for item in parsed.rejections
    }
    assert "editorial_enrichment_table_single_row:T001" in parsed.warnings


def test_projected_ioc_only_table_is_rejected_and_valid_sibling_survives() -> None:
    _snapshot_value, _extraction_value, _synthesis_value, pack = _quality_inputs()
    ioc_handles = {
        str(record["value"]): str(record["handle"])
        for record in pack.technical_evidence
        if record.get("kind") == EvidenceKind.INDICATOR.value
    }
    fact_handle = next(
        str(record["handle"])
        for record in pack.narrative_evidence
        if record.get("value") == "ExampleRAT"
    )
    ioc_wire = _ioc_table_wire(
        (
            ("203.0.113[.]5", "IP", ioc_handles["203.0.113.5"]),
            ("198.51.100[.]7", "IP", ioc_handles["198.51.100.7"]),
        )
    )
    valid_sibling = _top_wire_block(_proposal_to_wire(_proposal(fact_handle)), "TABLE T001")

    parsed = parse_editorial_enrichment_proposal_wire(f"{ioc_wire}\n\n{valid_sibling}", pack)

    assert parsed.error_code is None
    assert parsed.proposal is not None
    assert [table.key for table in parsed.proposal.tables] == ["tools_table"]
    rejection = next(item for item in parsed.rejected_blocks if item.block_id == "T900")
    assert rejection.reason_codes == ("editorial_enrichment_table_ioc_republication",)
    assert any(
        item.reason_code == "editorial_enrichment_table_ioc_republication"
        for item in parsed.rejections
    )


def test_defanged_projected_iocs_match_across_indicator_types() -> None:
    values = (
        ("evil[.]test", "Domain", ArtifactType.DOMAIN),
        ("hxxps://cdn[.]evil[.]test/update", "URL", ArtifactType.URL),
        ("A" * 64, "SHA-256", ArtifactType.HASH),
        ("analyst[at]evil[.]test", "Email", ArtifactType.EMAIL),
        ("203.0.113[.]5", "IP", ArtifactType.IP),
    )
    indicators = tuple(
        _confirmed_ioc(value, f"Observed indicator {value}", artifact_type)
        for value, _label, artifact_type in values
    )
    snapshot, extraction, synthesis, _projected_pack = _quality_inputs(indicators=indicators)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    handles = {
        str(record["value"]): str(record["handle"])
        for record in pack.technical_evidence
        if record.get("kind") == EvidenceKind.INDICATOR.value
    }
    wire = _ioc_table_wire(
        tuple((value, label, handles[value]) for value, label, _artifact_type in values)
    )

    parsed = parse_editorial_enrichment_proposal_wire(wire, pack)

    assert parsed.proposal is None
    assert parsed.rejections[0].reason_code == "editorial_enrichment_table_ioc_republication"


def test_projected_ioc_table_with_varying_analytic_attribute_is_accepted() -> None:
    _snapshot_value, _extraction_value, _synthesis_value, pack = _quality_inputs()
    ioc_handles = {
        str(record["value"]): str(record["handle"])
        for record in pack.technical_evidence
        if record.get("kind") == EvidenceKind.INDICATOR.value
    }
    wire = _ioc_table_wire(
        (
            ("203.0.113.5", "C2 endpoint", ioc_handles["203.0.113.5"]),
            ("198.51.100.7", "Update server", ioc_handles["198.51.100.7"]),
        ),
        attribute_label="Role",
    )

    parsed = parse_editorial_enrichment_proposal_wire(wire, pack)

    assert parsed.error_code is None
    assert parsed.proposal is not None
    assert [table.key for table in parsed.proposal.tables] == ["projected_iocs"]
    assert "editorial_enrichment_table_ioc_republication" not in {
        item.reason_code for item in parsed.rejections
    }


def test_direct_validation_drops_ioc_republication_as_one_block() -> None:
    _snapshot_value, extraction, synthesis, pack = _quality_inputs()
    ioc_handles = {
        str(record["value"]): str(record["handle"])
        for record in pack.technical_evidence
        if record.get("kind") == EvidenceKind.INDICATOR.value
    }
    table = _proposal(
        next(
            str(record["handle"])
            for record in pack.narrative_evidence
            if record.get("value") == "ExampleRAT"
        )
    ).tables[0]
    ioc_table = table.model_copy(
        update={
            "rows": (
                TableRowProposalV1(
                    cells=("203.0.113.5", "IP"),
                    evidence_handles=(ioc_handles["203.0.113.5"],),
                ),
                TableRowProposalV1(
                    cells=("198.51.100.7", "IP"),
                    evidence_handles=(ioc_handles["198.51.100.7"],),
                ),
            )
        }
    )
    proposal = EditorialEnrichmentProposalV1(tables=(ioc_table,))
    validation_rejections = []

    enrichment = validate_editorial_enrichment_proposal(
        proposal,
        pack,
        extraction,
        synthesis,
        validation_rejections=validation_rejections,
    )

    assert enrichment.tables == ()
    assert len(validation_rejections) == 1
    assert validation_rejections[0].reason_code == "editorial_enrichment_table_ioc_republication"


def test_trivial_single_assertion_diagram_is_rejected_without_dropping_table() -> None:
    anchor = "The loader downloads the payload and starts execution."
    _snapshot_value, _extraction_value, _synthesis_value, pack = _quality_inputs(anchor)
    evidence_handle = next(
        str(record["handle"]) for record in pack.narrative_evidence if record.get("value") == anchor
    )
    fact_handle = next(
        str(record["handle"])
        for record in pack.narrative_evidence
        if record.get("value") == "ExampleRAT"
    )
    trivial = _diagram_wire_for_quality(
        (
            ("loader", "Loader", "unknown"),
            ("payload", "Payload", "unknown"),
            ("execution", "Execution", "unknown"),
        ),
        (("loader", "payload", "downloads"), ("payload", "execution", "starts")),
        evidence_handle=evidence_handle,
    )
    valid_sibling = _top_wire_block(_proposal_to_wire(_proposal(fact_handle)), "TABLE T001")

    parsed = parse_editorial_enrichment_proposal_wire(f"{trivial}\n\n{valid_sibling}", pack)

    assert parsed.error_code is None
    assert parsed.proposal is not None
    assert parsed.proposal.diagrams == ()
    assert [table.key for table in parsed.proposal.tables] == ["tools_table"]
    rejection = next(item for item in parsed.rejected_blocks if item.block_id == "D900")
    assert rejection.reason_codes == ("editorial_enrichment_diagram_trivial",)


def test_branch_and_role_distinct_pipeline_diagrams_are_accepted() -> None:
    branch_anchor = "The loader downloads the payload, starts execution, and writes configuration."
    _snapshot_value, _extraction_value, _synthesis_value, branch_pack = _quality_inputs(
        branch_anchor
    )
    branch_handle = next(
        str(record["handle"])
        for record in branch_pack.narrative_evidence
        if record.get("value") == branch_anchor
    )
    branch_wire = _diagram_wire_for_quality(
        (
            ("loader", "Loader", "unknown"),
            ("payload", "Payload", "unknown"),
            ("execution", "Execution", "unknown"),
            ("configuration", "Configuration", "unknown"),
        ),
        (
            ("loader", "payload", "downloads"),
            ("loader", "execution", "starts"),
            ("execution", "configuration", "writes"),
        ),
        evidence_handle=branch_handle,
        key="branching_flow",
    )
    branch_result = parse_editorial_enrichment_proposal_wire(branch_wire, branch_pack)

    assert branch_result.proposal is not None
    assert [diagram.key for diagram in branch_result.proposal.diagrams] == ["branching_flow"]
    assert "editorial_enrichment_diagram_trivial" not in {
        item.reason_code for item in branch_result.rejections
    }

    pipeline_anchor = "The operator deploys a loader that contacts C2 and exfiltrates data."
    _snapshot_value, _extraction_value, _synthesis_value, pipeline_pack = _quality_inputs(
        pipeline_anchor
    )
    pipeline_handle = next(
        str(record["handle"])
        for record in pipeline_pack.narrative_evidence
        if record.get("value") == pipeline_anchor
    )
    pipeline_wire = _diagram_wire_for_quality(
        (
            ("operator", "Operator", "actor"),
            ("loader", "Loader", "malware_tool"),
            ("c2", "C2", "infrastructure"),
            ("data", "Data", "data_artifact"),
        ),
        (
            ("operator", "loader", "deploys"),
            ("loader", "c2", "contacts"),
            ("c2", "data", "exfiltrates"),
        ),
        evidence_handle=pipeline_handle,
        key="documented_pipeline",
    )
    pipeline_result = parse_editorial_enrichment_proposal_wire(pipeline_wire, pipeline_pack)

    assert pipeline_result.proposal is not None
    assert [diagram.key for diagram in pipeline_result.proposal.diagrams] == ["documented_pipeline"]

    convergence_anchor = (
        "The Qom unit builds a collection interface that sends records to central Arman. "
        "The Sabzevar unit routes its interface through a relay before that relay feeds "
        "central Arman."
    )
    _snapshot_value, _extraction_value, _synthesis_value, convergence_pack = _quality_inputs(
        convergence_anchor
    )
    convergence_handle = next(
        str(record["handle"])
        for record in convergence_pack.narrative_evidence
        if record.get("value") == convergence_anchor
    )
    convergence_wire = _diagram_wire_for_quality(
        (
            ("unit_one", "Qom unit", "unknown"),
            ("qom_interface", "Qom collection interface", "unknown"),
            ("unit_two", "Sabzevar unit", "unknown"),
            ("sabzevar_interface", "Sabzevar interface", "unknown"),
            ("relay", "Relay", "unknown"),
            ("arman", "Central Arman system", "unknown"),
        ),
        (
            ("unit_one", "qom_interface", "builds"),
            ("qom_interface", "arman", "sends records to"),
            ("unit_two", "sabzevar_interface", "routes"),
            ("sabzevar_interface", "relay", "through"),
            ("relay", "arman", "feeds"),
        ),
        evidence_handle=convergence_handle,
        key="shared_architecture",
    )
    convergence_result = parse_editorial_enrichment_proposal_wire(
        convergence_wire, convergence_pack
    )

    assert convergence_result.proposal is not None
    assert [diagram.key for diagram in convergence_result.proposal.diagrams] == [
        "shared_architecture"
    ]


def test_single_hop_branch_and_convergence_that_repeat_anchor_are_rejected() -> None:
    branch_anchor = "The actor directs the OSINT team and leads a parallel malware effort."
    _snapshot_value, _extraction_value, _synthesis_value, branch_pack = _quality_inputs(
        branch_anchor
    )
    branch_handle = next(
        str(record["handle"])
        for record in branch_pack.narrative_evidence
        if record.get("value") == branch_anchor
    )
    branch_wire = _diagram_wire_for_quality(
        (
            ("actor", "The actor", "actor"),
            ("osint", "OSINT team", "technique_step"),
            ("malware", "Malware effort", "malware_tool"),
        ),
        (
            ("actor", "osint", "directs"),
            ("actor", "malware", "leads in parallel"),
        ),
        evidence_handle=branch_handle,
        key="repeated_branch",
    )
    parsed_branch = parse_editorial_enrichment_proposal_wire(branch_wire, branch_pack)

    convergence_anchor = "The Qom unit and Sabzevar unit build interfaces for central Arman."
    _snapshot_value, _extraction_value, _synthesis_value, convergence_pack = _quality_inputs(
        convergence_anchor
    )
    convergence_handle = next(
        str(record["handle"])
        for record in convergence_pack.narrative_evidence
        if record.get("value") == convergence_anchor
    )
    convergence_wire = _diagram_wire_for_quality(
        (
            ("qom", "Qom unit", "actor"),
            ("sabzevar", "Sabzevar unit", "actor"),
            ("arman", "Central Arman", "infrastructure"),
        ),
        (
            ("qom", "arman", "builds interfaces for"),
            ("sabzevar", "arman", "builds interfaces for"),
        ),
        evidence_handle=convergence_handle,
        key="repeated_convergence",
    )
    parsed_convergence = parse_editorial_enrichment_proposal_wire(
        convergence_wire, convergence_pack
    )

    assert parsed_branch.proposal is None
    assert parsed_branch.rejections[0].reason_code == "editorial_enrichment_diagram_trivial"
    assert parsed_convergence.proposal is None
    assert parsed_convergence.rejections[0].reason_code == "editorial_enrichment_diagram_trivial"


def test_existing_enrichment_quality_revalidation_is_read_only_and_model_free() -> None:
    snapshot, extraction, synthesis, pack = _quality_inputs()
    projection = build_relevance_projection(snapshot, extraction)
    fact_handle = next(
        str(record["handle"])
        for record in pack.narrative_evidence
        if record.get("value") == "ExampleRAT"
    )
    enrichment = validate_editorial_enrichment_proposal(
        _proposal(fact_handle), pack, extraction, synthesis
    )
    ioc_ref_by_value = {
        str(record["value"]): pack.resolve_handle(str(record["handle"]))
        for record in pack.technical_evidence
        if record.get("kind") == EvidenceKind.INDICATOR.value
    }
    table = replace(
        enrichment.tables[0],
        key="ioc_republication",
        rows=(
            TableRowV1(
                cells=("203.0.113.5", "IP"),
                evidence_refs=(ioc_ref_by_value["203.0.113.5"],),
            ),
            TableRowV1(
                cells=("198.51.100.7", "IP"),
                evidence_refs=(ioc_ref_by_value["198.51.100.7"],),
            ),
        ),
    )
    fact_ref = enrichment.diagrams[0].nodes[0].evidence_refs[0]
    graph = replace(
        enrichment.diagrams[0],
        key="trivial_graph",
        nodes=(
            DiagramNodeV1("loader", "Loader", (fact_ref,)),
            DiagramNodeV1("payload", "Payload", (fact_ref,)),
            DiagramNodeV1("execution", "Execution", (fact_ref,)),
        ),
        edges=(
            DiagramEdgeV1(
                "loader",
                "payload",
                "downloads",
                (fact_ref,),
                DiagramRelationType.FACTUAL,
                DiagramRelationDirection.DIRECTED,
            ),
            DiagramEdgeV1(
                "payload",
                "execution",
                "starts",
                (fact_ref,),
                DiagramRelationType.FACTUAL,
                DiagramRelationDirection.DIRECTED,
            ),
        ),
        groups=(),
        placement=EnrichmentPlacementV1(EnrichmentPlacementKind.AFTER_SECTION, 0),
    )
    existing_artifact = replace(enrichment, tables=(table,), diagrams=(graph,))
    before = json.dumps(editorial_enrichment_to_json(existing_artifact), sort_keys=True)

    rejections = revalidate_editorial_enrichment_quality(
        existing_artifact,
        extraction=extraction,
        synthesis=synthesis,
        projection=projection,
    )
    stored_lineage_rejections = revalidate_editorial_enrichment_quality(
        existing_artifact,
        extraction=extraction,
        synthesis=synthesis,
        projection=projection,
        expected_extraction_hash=enrichment.extraction_hash,
        expected_projection_hash=projection.projection_hash,
        expected_synthesis_hash=enrichment.synthesis_hash,
    )

    assert {(item.kind, item.block_id, item.reason_code) for item in rejections} == {
        ("TABLE", "ioc_republication", "editorial_enrichment_table_ioc_republication"),
        ("DIAGRAM", "trivial_graph", "editorial_enrichment_diagram_trivial"),
    }
    assert stored_lineage_rejections == rejections
    assert json.dumps(editorial_enrichment_to_json(existing_artifact), sort_keys=True) == before


def test_fixture_e_trivial_prose_accepts_nothing() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)

    parsed = parse_editorial_enrichment_proposal_wire("NO USEFUL ENRICHMENT", pack)

    assert parsed.proposal is not None
    assert parsed.proposal.figures == ()
    assert parsed.proposal.tables == ()
    assert parsed.proposal.diagrams == ()
    assert parsed.proposal.annotations == ()
    assert parsed.proposal.resource_needs == ()


def test_paraphrase_only_table_is_rejected_while_a_valid_table_sibling_survives() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    wire = _proposal_to_wire(_proposal("E001"))
    wire = wire.replace(
        "CELL: ExampleRAT\nCELL: malware",
        "CELL: ExampleRAT was observed.\nCELL: ExampleRAT was observed.",
        1,
    )
    wire = wire.replace(
        "CELL: ExampleRAT\nCELL: launches execution",
        "CELL: ExampleRAT was observed.\nCELL: ExampleRAT was observed.",
        1,
    )
    wire += """
TABLE T002
KEY: documented_action
KIND: custom
TITLE: Documented action
PURPOSE: Which action is stated in the evidence?
DATA: ExampleRAT launches execution.
GAIN: The pair distinguishes the named actor from the action.
SCOPE: One action from E001.
PURPOSE_EVIDENCE: E001
LIMITS: No later stage is described.
PLACEMENT: after_lead
PLACEMENT_REASON: Place after the paragraph introducing the action.
COLUMN C003
KEY: actor
LABEL: Actor
END COLUMN
COLUMN C004
KEY: action
LABEL: Action
END COLUMN
ROW R002
CELL: ExampleRAT
CELL: launches execution
EVIDENCE: E001
END ROW
ROW R003
CELL: ExampleRAT
CELL: execution
EVIDENCE: E001
END ROW
END TABLE
"""

    result = parse_editorial_enrichment_proposal_wire(wire, pack)

    assert result.proposal is not None
    assert [item.key for item in result.proposal.tables] == ["documented_action"]
    assert {item.reason_code for item in result.rejections} >= {
        "editorial_enrichment_table_paraphrase_only"
    }
    assert "editorial_enrichment_table_paraphrase_only:T001" in result.warnings


def test_relation_without_endpoint_support_is_rejected_without_dropping_table() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    wire = _proposal_to_wire(_proposal("E001"))
    wire = wire.replace("LABEL: ExampleRAT", "LABEL: OP_RETURN", 1)
    wire = wire.replace("LABEL: Execution", "LABEL: JSON-RPC", 1)

    result = parse_editorial_enrichment_proposal_wire(wire, pack)

    assert result.proposal is not None
    assert len(result.proposal.tables) == 1
    assert result.proposal.diagrams == ()
    assert "editorial_enrichment_diagram_relation_endpoint_unsupported" in {
        item.reason_code for item in result.rejections
    }


def test_shared_known_handle_attested_on_grounded_nodes_supports_relationship() -> None:
    snapshot = _snapshot()

    def fact(value: str, category: str) -> ExtractionFactV1:
        return ExtractionFactV1(
            category=category,
            value=value,
            attack_id=None,
            context="",
            evidence_quote=value,
            evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
            source_document_ids=(_DOCUMENT_ID,),
        )

    source_value = "API des bots Telegram"
    target_value = "HEAVYGRAM (RuntimeSSH.exe)"
    relation_value = "Le préfixe C2 @@ transmet une chaîne à run_command()."
    extraction = _extraction(
        facts=(
            fact(source_value, "infrastructure"),
            fact(target_value, "malware"),
            fact(relation_value, "commands"),
        ),
        input_hash=snapshot.input_hash,
    )
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    handles_by_value = {str(item["value"]): str(item["handle"]) for item in pack.narrative_evidence}
    source_handle = handles_by_value[source_value]
    target_handle = handles_by_value[target_value]
    relation_handle = handles_by_value[relation_value]
    wire = _proposal_to_wire(_proposal(relation_handle))
    wire = wire.replace("KIND: infection_chain", "KIND: custom", 1)
    wire = wire.replace(
        f"LABEL: ExampleRAT\nROLE: unknown\nEVIDENCE: {relation_handle}",
        f"LABEL: API des bots Telegram\nROLE: unknown\n"
        f"EVIDENCE: {source_handle}, {relation_handle}",
        1,
    )
    wire = wire.replace(
        f"LABEL: Execution\nROLE: unknown\nEVIDENCE: {relation_handle}",
        f"LABEL: HEAVYGRAM (RuntimeSSH.exe)\nROLE: unknown\n"
        f"EVIDENCE: {target_handle}, {relation_handle}",
        1,
    )
    wire = wire.replace("LABEL: launches", "LABEL: commande C2", 1)

    result = parse_editorial_enrichment_proposal_wire(wire, pack)

    assert result.proposal is not None
    assert len(result.proposal.diagrams) == 1
    assert result.proposal.diagrams[0].edges[0].evidence_handles == (relation_handle,)
    assert "editorial_enrichment_diagram_relation_endpoint_unsupported" not in {
        item.reason_code for item in result.rejections
    }


def test_multilingual_record_covers_diagram_alias_labels() -> None:
    snapshot = _snapshot()
    fact = ExtractionFactV1(
        category="infection_chain",
        value=(
            "Le package colorized_terminal est dans une archive trojanisée d'un coding challenge."
        ),
        attack_id=None,
        context="",
        evidence_quote=(
            "The attackers bundled the trojanized colorized_terminal package directly "
            "in the coding challenge archive."
        ),
        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
        source_document_ids=(_DOCUMENT_ID,),
    )
    extraction = _extraction(facts=(fact,), input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    assert not enrichment_module._record_is_foreign_to(pack.narrative_evidence[0], "fr")
    wire = _proposal_to_wire(_proposal("E001"))
    wire = wire.replace("LABEL: ExampleRAT", "LABEL: Archives de défis piégés", 1)
    wire = wire.replace("LABEL: Execution", "LABEL: colorized_terminal / pretty-log", 1)
    wire = wire.replace("LABEL: launches", "LABEL: contiennent les paquets piégés", 1)

    result = parse_editorial_enrichment_proposal_wire(wire, pack)

    assert result.proposal is not None
    assert len(result.proposal.diagrams) == 1
    assert not any(
        item.reason_code.startswith("editorial_enrichment_diagram_relation_")
        for item in result.rejections
    )


def test_file_extension_alone_does_not_ground_diagram_endpoint() -> None:
    snapshot = _snapshot()
    fact = ExtractionFactV1(
        category="commands",
        value="winappx.exe executes a payload.",
        attack_id=None,
        context="",
        evidence_quote="winappx.exe executes a payload.",
        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
        source_document_ids=(_DOCUMENT_ID,),
    )
    extraction = _extraction(facts=(fact,), input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    wire = _proposal_to_wire(_proposal("E001"))
    wire = wire.replace("LABEL: ExampleRAT", "LABEL: RuntimeSSH.exe", 1)
    wire = wire.replace("LABEL: Execution", "LABEL: winappx.exe", 1)
    wire = wire.replace("LABEL: launches", "LABEL: executes", 1)

    result = parse_editorial_enrichment_proposal_wire(wire, pack)

    assert result.proposal is not None
    assert result.proposal.diagrams == ()
    assert "editorial_enrichment_diagram_relation_endpoint_unsupported" in {
        item.reason_code for item in result.rejections
    }


def test_factual_relation_needs_both_endpoints_in_the_same_cited_evidence_item() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    second_ref = replace(pack.resolve_handle("E001"), evidence_key="e" * 64)
    separated_pack = replace(
        pack,
        narrative_evidence=(
            *pack.narrative_evidence,
            {"handle": "E002", "context": "OP_RETURN appears in a separate observation."},
        ),
        _handle_to_ref={**pack._handle_to_ref, "E002": second_ref},
    )
    wire = _proposal_to_wire(_proposal("E001")).replace(
        "KIND: infection_chain", "KIND: component_relationship", 1
    )
    wire = wire.replace(
        "ID: execution\nLABEL: Execution\nROLE: unknown\nEVIDENCE: E001",
        "ID: execution\nLABEL: OP_RETURN\nROLE: unknown\nEVIDENCE: E002",
        1,
    )
    wire = wire.replace(
        "LABEL: launches\nEVIDENCE: E001\nEND RELATION",
        "LABEL: launches\nEVIDENCE: E001, E002\nEND RELATION",
        1,
    )

    result = parse_editorial_enrichment_proposal_wire(wire, separated_pack)

    assert result.proposal is not None
    assert len(result.proposal.tables) == 1
    assert result.proposal.diagrams == ()
    assert "editorial_enrichment_diagram_relation_without_endpoint_support" in {
        item.reason_code for item in result.rejections
    }


def test_inference_relation_is_explicit_and_kept_with_supporting_handles() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    wire = _proposal_to_wire(_proposal("E001"))
    wire = wire.replace("KIND: infection_chain", "KIND: component_relationship", 1)
    wire = wire.replace("RELATION_TYPE: factual", "RELATION_TYPE: inference", 1)

    result = parse_editorial_enrichment_proposal_wire(wire, pack)

    assert result.proposal is not None
    assert result.proposal.diagrams[0].edges[0].relation_type.value == "inference"
    assert result.proposal.diagrams[0].edges[0].evidence_handles == ("E001",)


def test_link_not_demonstrated_projection_rejects_a_factual_cross_source_edge() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    first_ref = pack.resolve_handle("E001")
    second_ref = replace(first_ref, source_document_id=uuid4(), evidence_key="e" * 64)
    contradictory_pack = replace(
        pack,
        narrative_evidence=(
            *pack.narrative_evidence,
            {"handle": "E002", "context": "Execution is mentioned by source B."},
        ),
        reserve_evidence=(
            {"handle": "R001", "context": "ExampleRAT is mentioned."},
            {"handle": "R002", "context": "Execution is mentioned."},
        ),
        source_pair_relations=(
            {
                "relation": "link_not_demonstrated",
                "reason": "The two source observations are not linked.",
                "supporting_handles": ("R001", "R002"),
            },
        ),
        _handle_to_ref={**pack._handle_to_ref, "E002": second_ref},
        _reserve_handle_to_ref={"R001": first_ref, "R002": second_ref},
    )
    wire = _proposal_to_wire(_proposal("E001")).replace(
        "ID: execution\nLABEL: Execution\nROLE: unknown\nEVIDENCE: E001",
        "ID: execution\nLABEL: Execution\nROLE: unknown\nEVIDENCE: E002",
        1,
    )

    result = parse_editorial_enrichment_proposal_wire(wire, contradictory_pack)

    assert result.proposal is not None
    assert result.proposal.diagrams == ()
    assert "editorial_enrichment_relation_contradicts_projection" in {
        item.reason_code for item in result.rejections
    }


def test_comparison_is_not_an_infection_sequence_and_sequences_need_relation_evidence() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    wire = _proposal_to_wire(_proposal("E001"))
    comparison = wire.replace("KIND: infection_chain", "KIND: custom", 1)
    comparison = comparison.replace("RELATION_TYPE: factual", "RELATION_TYPE: comparison", 1)
    comparison = comparison.replace("DIRECTION: directed", "DIRECTION: undirected", 1)
    comparison = comparison.replace("LABEL: launches", "LABEL: comparison of observations", 1)
    comparison_result = parse_editorial_enrichment_proposal_wire(comparison, pack)
    assert comparison_result.proposal is not None
    assert comparison_result.proposal.diagrams[0].edges[0].relation_type.value == "comparison"

    false_sequence = wire.replace("LABEL: launches", "LABEL: triggers a later stage", 1)
    sequence_result = parse_editorial_enrichment_proposal_wire(false_sequence, pack)
    assert sequence_result.proposal is not None
    assert sequence_result.proposal.diagrams == ()
    assert "editorial_enrichment_infection_chain_sequence_not_documented" in {
        item.reason_code for item in sequence_result.rejections
    }

    comparison_sequence = comparison.replace("KIND: custom", "KIND: infection_chain", 1)
    invalid_result = parse_editorial_enrichment_proposal_wire(comparison_sequence, pack)
    assert invalid_result.proposal is not None
    assert invalid_result.proposal.diagrams == ()
    assert "editorial_enrichment_comparison_cannot_be_infection_chain" in {
        item.reason_code for item in invalid_result.rejections
    }


def test_diagram_profiles_are_typed_and_old_wire_gets_a_legacy_hint() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    wire = _proposal_to_wire(_proposal("E001"))

    architecture = parse_editorial_enrichment_proposal_wire(
        wire.replace("PROFILE: flow", "PROFILE: architecture", 1), pack
    )
    assert architecture.proposal is not None
    assert architecture.proposal.diagrams[0].profile is DiagramProfile.ARCHITECTURE

    invalid = parse_editorial_enrichment_proposal_wire(
        wire.replace("PROFILE: flow", "PROFILE: terminal", 1), pack
    )
    assert invalid.proposal is not None
    assert invalid.proposal.diagrams == ()
    assert "editorial_enrichment_diagram_missing_or_invalid_field" in {
        item.reason_code for item in invalid.rejections
    }

    legacy = wire.replace("PROFILE: flow\n", "", 1).replace("DIRECTION: directed\n", "", 1)
    parsed_legacy = parse_editorial_enrichment_proposal_wire(legacy, pack)
    assert parsed_legacy.proposal is not None
    assert parsed_legacy.proposal.diagrams[0].profile is DiagramProfile.FLOW
    assert (
        parsed_legacy.proposal.diagrams[0].edges[0].direction is DiagramRelationDirection.DIRECTED
    )
    assert any("diagram_profile_missing" in warning for warning in parsed_legacy.warnings)
    assert any("relation_direction_missing" in warning for warning in parsed_legacy.warnings)


def test_comparison_relation_cannot_request_directional_arrows() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    wire = _proposal_to_wire(_proposal("E001"))
    wire = wire.replace("KIND: infection_chain", "KIND: custom", 1)
    wire = wire.replace("RELATION_TYPE: factual", "RELATION_TYPE: comparison", 1)
    wire = wire.replace("LABEL: launches", "LABEL: comparison of observations", 1)

    result = parse_editorial_enrichment_proposal_wire(wire, pack)

    assert result.proposal is not None
    assert result.proposal.diagrams == ()
    assert "editorial_enrichment_comparison_direction_invalid" in {
        item.reason_code for item in result.rejections
    }


def test_zero_tables_and_diagrams_are_a_valid_explicit_empty_decision() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)

    result = parse_editorial_enrichment_proposal_wire("NO USEFUL ENRICHMENT", pack)

    assert result.explicit_empty is True
    assert result.proposal is not None
    assert result.proposal.tables == result.proposal.diagrams == ()


def _figure_wire(
    *,
    handle: str = "F001",
    caption: str = "ExampleRAT execution architecture",
    purpose_question: str = "What execution action does ExampleRAT perform?",
    placement: str | None = "after_section",
    section_index: int = 0,
    anchor_block_id: UUID | None = None,
    extra: str = "",
) -> str:
    lines = [
        "FIGURE P001",
        f"FIGURE_HANDLE: {handle}",
        f"CAPTION: {caption}",
        f"PURPOSE: {purpose_question}",
        "DATA: ExampleRAT launches execution.",
        "GAIN: The figure clarifies the execution action.",
        "SCOPE: The launch of execution by ExampleRAT.",
        "PURPOSE_EVIDENCE: E001",
        "LIMITS: The evidence states only that ExampleRAT launches execution.",
        "PLACEMENT_REASON: Place beside the statement that ExampleRAT launches execution.",
        "EVIDENCE: E001",
    ]
    if placement is not None:
        lines.append(f"PLACEMENT: {placement}")
    if placement == "after_section":
        lines.append(f"SECTION_INDEX: {section_index}")
    elif placement == "after_paragraph" and anchor_block_id is not None:
        lines.append(f"ANCHOR_BLOCK_ID: {anchor_block_id}")
    lines.extend(
        ["REASON: The source figure clarifies the execution context.", extra, "END FIGURE"]
    )
    return "\n".join(line for line in lines if line)


def test_figure_proposal_selects_local_asset_with_the_model_written_caption() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    inventory = _figure_inventory(extraction)
    catalog = build_editorial_figure_catalog(extraction, inventory)
    model_caption = "Architecture diagram for ExampleRAT execution"
    parsed = parse_editorial_enrichment_proposal_wire(
        _figure_wire(caption=model_caption), pack, figure_catalog=catalog
    )

    assert parsed.proposal is not None
    enrichment = validate_editorial_enrichment_proposal(
        parsed.proposal, pack, extraction, synthesis, figure_catalog=catalog
    )

    selected = enrichment.source_figures[0]
    assert selected.inclusion_status.value == "included"
    assert selected.caption == model_caption
    assert selected.resolved_figure is not None
    assert selected.resolved_figure.sha256 == "f" * 64
    assert selected.resolved_figure.blob_id == UUID(int=601)
    assert selected.provenance == inventory.figures[0].provenance
    assert "editorial_enrichment_figure_caption_downgraded:F001" not in enrichment.warnings
    trace = enrichment.figure_decisions[0]
    assert trace.decision.value == "included_by_model"
    assert trace.actor.value == "model_proposal"
    assert trace.reason == "The source figure clarifies the execution context."
    assert trace.evidence_refs == (pack.resolve_handle("E001"),)


@pytest.mark.parametrize(
    ("wire", "decision", "reason"),
    [
        (
            _figure_wire(handle="F999"),
            SourceFigureDecision.ACCEPTED,
            "editorial_enrichment_unknown_figure_handle",
        ),
        (
            _figure_wire(),
            SourceFigureDecision.REJECTED,
            "editorial_enrichment_figure_excluded_by_rule",
        ),
        (
            _figure_wire(placement=None),
            SourceFigureDecision.ACCEPTED,
            "editorial_enrichment_figure_placement_missing",
        ),
        (
            _figure_wire(section_index=9),
            SourceFigureDecision.ACCEPTED,
            "editorial_enrichment_figure_placement_anchor_unknown",
        ),
    ],
)
def test_figure_wire_rejects_unknown_excluded_or_unplaced_candidates(
    wire: str, decision: SourceFigureDecision, reason: str
) -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    catalog = build_editorial_figure_catalog(
        extraction, _figure_inventory(extraction, decision=decision)
    )

    parsed = parse_editorial_enrichment_proposal_wire(wire, pack, figure_catalog=catalog)

    assert parsed.proposal is None
    assert reason in {item.reason_code for item in parsed.rejections}


def test_figure_evidence_from_another_source_is_rejected() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    original_ref = pack.resolve_handle("E001")
    wrong_source_ref = replace(
        original_ref,
        source_document_id=UUID("90000000-0000-0000-0000-000000000009"),
    )
    wrong_source_pack = replace(
        pack,
        _handle_to_ref={**pack._handle_to_ref, "E002": wrong_source_ref},
    )
    catalog = build_editorial_figure_catalog(extraction, _figure_inventory(extraction))

    parsed = parse_editorial_enrichment_proposal_wire(
        _figure_wire().replace("EVIDENCE: E001", "EVIDENCE: E002"),
        wrong_source_pack,
        figure_catalog=catalog,
    )

    assert parsed.proposal is None
    assert "editorial_enrichment_figure_evidence_source_mismatch" in {
        item.reason_code for item in parsed.rejections
    }


def test_figure_caption_falls_back_to_source_caption_then_alt_text() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    source_caption_inventory = _figure_inventory(
        extraction,
        source_caption="Original caption from the article",
        alt_text="Useful alt description",
    )
    source_catalog = build_editorial_figure_catalog(extraction, source_caption_inventory)
    no_model_caption = _figure_wire().replace("CAPTION: ExampleRAT execution architecture\n", "")

    source_fallback = parse_editorial_enrichment_proposal_wire(
        no_model_caption, pack, figure_catalog=source_catalog
    )
    assert source_fallback.proposal is not None
    source_enrichment = validate_editorial_enrichment_proposal(
        source_fallback.proposal,
        pack,
        extraction,
        synthesis,
        figure_catalog=source_catalog,
    )
    assert source_enrichment.source_figures[0].caption == "Original caption from the article"

    alt_inventory = _figure_inventory(
        extraction, source_caption=None, alt_text="Useful alt description"
    )
    alt_catalog = build_editorial_figure_catalog(extraction, alt_inventory)
    alt_fallback = parse_editorial_enrichment_proposal_wire(
        no_model_caption, pack, figure_catalog=alt_catalog
    )
    assert alt_fallback.proposal is not None
    alt_enrichment = validate_editorial_enrichment_proposal(
        alt_fallback.proposal, pack, extraction, synthesis, figure_catalog=alt_catalog
    )
    assert alt_enrichment.source_figures[0].caption == "Useful alt description"


def test_figure_without_any_caption_fallback_is_not_published() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    catalog = build_editorial_figure_catalog(
        extraction,
        _figure_inventory(extraction, source_caption=None, alt_text=None),
    )

    parsed = parse_editorial_enrichment_proposal_wire(
        _figure_wire().replace("CAPTION: ExampleRAT execution architecture\n", ""),
        pack,
        figure_catalog=catalog,
    )

    assert parsed.proposal is None
    assert "editorial_enrichment_figure_caption_missing" in {
        item.reason_code for item in parsed.rejections
    }


def test_model_cannot_replace_figure_handle_with_an_image_url() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    catalog = build_editorial_figure_catalog(extraction, _figure_inventory(extraction))

    parsed = parse_editorial_enrichment_proposal_wire(
        _figure_wire(extra="IMAGE_URL: https://invented.example/image.png"),
        pack,
        figure_catalog=catalog,
    )

    assert parsed.proposal is None
    assert "editorial_enrichment_unknown_field" in {item.reason_code for item in parsed.rejections}


def test_two_catalog_figures_allow_only_the_relevant_one_to_be_selected() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    inventory = _figure_inventory(extraction, figure_label="BlueMoon exploitation chain")
    first = inventory.accepted[0]
    second = first.model_copy(
        update={
            "figure_id": UUID(int=702),
            "locator": replace(first.locator, figure_label="Unrelated marketing banner"),
        }
    )
    metadata = inventory.catalog_metadata[first.figure_id]
    inventory = replace(
        inventory,
        figures=(first, second),
        catalog_metadata={first.figure_id: metadata, second.figure_id: metadata},
    )
    catalog = build_editorial_figure_catalog(extraction, inventory)
    wire = _figure_wire(
        caption="Chaîne d'exploitation BlueMoon, du leurre aux charges post-exploitation."
    )

    parsed = parse_editorial_enrichment_proposal_wire(wire, pack, figure_catalog=catalog)

    assert parsed.proposal is not None
    enrichment = validate_editorial_enrichment_proposal(
        parsed.proposal, pack, extraction, synthesis, figure_catalog=catalog
    )
    assert len(enrichment.source_figures) == 1
    assert enrichment.source_figures[0].resolved_figure == first
    assert enrichment.figure_decisions[1].decision.value == "not_selected_by_model"


def test_empty_figure_response_is_valid_and_model_cannot_supply_hash_or_image() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    catalog = build_editorial_figure_catalog(extraction, _figure_inventory(extraction))

    empty = parse_editorial_enrichment_proposal_wire(
        "NO USEFUL ENRICHMENT", pack, figure_catalog=catalog
    )
    altered = parse_editorial_enrichment_proposal_wire(
        _figure_wire(extra="SHA256: " + "0" * 64), pack, figure_catalog=catalog
    )

    assert empty.proposal is not None and empty.proposal.figures == ()
    assert altered.proposal is None
    assert "editorial_enrichment_unknown_field" in {item.reason_code for item in altered.rejections}
    enrichment = validate_editorial_enrichment_proposal(
        empty.proposal, pack, extraction, synthesis, figure_catalog=catalog
    )
    assert "editorial_enrichment_no_figure_selected" in enrichment.warnings


def test_figure_selection_uses_accepted_catalog_bound_instead_of_three() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    base_inventory = _figure_inventory(extraction)
    template = base_inventory.accepted[0]
    figures = tuple(
        template.model_copy(
            update={
                "figure_id": UUID(int=700 + index),
                "locator": replace(template.locator, figure_label=f"Candidate {index}"),
            }
        )
        for index in range(9)
    )
    inventory = replace(
        base_inventory,
        figures=figures,
        catalog_metadata={
            figure.figure_id: base_inventory.catalog_metadata[template.figure_id]
            for figure in figures
        },
    )
    catalog = build_editorial_figure_catalog(extraction, inventory)

    over_limit = "\n\n".join(
        _figure_wire(
            handle=f"F{index:03d}",
            purpose_question=f"Which documented execution detail does figure {index} show?",
        ).replace("FIGURE P001", f"FIGURE P{index:03d}")
        for index in range(1, 5)
    )
    parsed = parse_editorial_enrichment_proposal_wire(
        over_limit,
        pack,
        figure_catalog=catalog,
        maximum_figure_proposals=9,
    )
    brief_parsed = parse_editorial_enrichment_proposal_wire(
        over_limit, pack, figure_catalog=catalog
    )
    assert parsed.proposal is not None
    assert len(parsed.proposal.figures) == 4
    assert "editorial_enrichment_figure_limit_exceeded" not in {
        item.reason_code for item in parsed.rejections
    }
    assert brief_parsed.proposal is not None
    assert len(brief_parsed.proposal.figures) == 3
    assert "editorial_enrichment_figure_limit_exceeded" in {
        item.reason_code for item in brief_parsed.rejections
    }


def test_annotation_wire_blocks_validate_anchor_and_segment_then_persist() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    wire = (
        "ANNOTATION A001\n"
        "CATEGORY: malware\n"
        "PARAGRAPH_ANCHOR: section:0:paragraph:0001\n"
        "EXACT_TEXT: ExampleRAT\n"
        "END ANNOTATION"
    )

    parsed = parse_editorial_enrichment_proposal_wire(wire, pack)
    assert parsed.proposal is not None
    assert parsed.proposal.annotations == (
        AnnotationProposalV1(
            role=SemanticRole.MALWARE,
            paragraph_anchor="section:0:paragraph:0001",
            text="ExampleRAT",
        ),
    )
    enrichment = validate_editorial_enrichment_proposal(
        parsed.proposal, pack, extraction, synthesis
    )
    assert enrichment.annotations[0].text == "ExampleRAT"
    assert enrichment.schema_version == 10
    assert editorial_enrichment_from_json(editorial_enrichment_to_json(enrichment)) == enrichment


@pytest.mark.parametrize(
    ("anchor", "segment", "reason"),
    [
        (
            "lead:0001",
            "ExampleRAT",
            "editorial_enrichment_annotation_anchor_unknown",
        ),
        (
            "section:0:paragraph:0001",
            "MissingFamily",
            "editorial_enrichment_annotation_text_not_found",
        ),
    ],
)
def test_annotation_wire_rejects_wrong_anchor_or_missing_exact_segment(
    anchor: str, segment: str, reason: str
) -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    wire = (
        "ANNOTATION A001\nCATEGORY: malware\n"
        f"PARAGRAPH_ANCHOR: {anchor}\nEXACT_TEXT: {segment}\nEND ANNOTATION"
    )

    parsed = parse_editorial_enrichment_proposal_wire(wire, pack)

    assert parsed.proposal is None
    assert [item.reason_code for item in parsed.rejections] == [reason]


def test_annotation_wire_rejects_unknown_category_with_reason_code() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    wire = (
        "ANNOTATION A001\nCATEGORY: typst\n"
        "PARAGRAPH_ANCHOR: section:0:paragraph:0001\n"
        "EXACT_TEXT: ExampleRAT\nEND ANNOTATION"
    )

    parsed = parse_editorial_enrichment_proposal_wire(wire, pack)

    assert parsed.proposal is None
    assert [item.reason_code for item in parsed.rejections] == [
        "editorial_enrichment_annotation_category_unknown"
    ]


def test_evidence_must_support_technical_literals_on_the_same_element() -> None:
    source_id = _DOCUMENT_ID
    snapshot = _snapshot()
    facts = (
        ExtractionFactV1(
            category="malware",
            value="ExampleRAT",
            attack_id=None,
            context="",
            evidence_quote="ExampleRAT",
            evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
            source_document_ids=(source_id,),
        ),
        ExtractionFactV1(
            category="infrastructure",
            value="203.0.113.9",
            attack_id=None,
            context="C2 address",
            evidence_quote="203.0.113.9",
            evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
            source_document_ids=(source_id,),
        ),
    )
    extraction = _extraction(facts=facts, input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    example_handle = next(
        handle
        for handle, ref in pack._handle_to_ref.items()
        if _all_evidence_payload(extraction, ref)["value"] == "ExampleRAT"
    )
    proposal = {
        "tables": [
            {
                "key": "network_table",
                "kind": "infrastructure",
                "title": "Network infrastructure",
                "columns": [
                    {"key": "indicator", "label": "Indicator"},
                    {"key": "role", "label": "Role"},
                ],
                "rows": [
                    {"cells": ["203.0.113.9", "C2"], "evidence_handles": [example_handle]},
                    {"cells": ["ExampleRAT", "malware"], "evidence_handles": [example_handle]},
                ],
                "placement": {"kind": "after_lead"},
                "purpose": {
                    "question": "Which infrastructure indicator is recorded?",
                    "available_data": "One infrastructure observation is present.",
                    "comprehension_gain": "The row pairs the literal and its role.",
                    "scope": "Only the indicator cited by this row.",
                    "evidence_handles": [example_handle],
                    "knowledge_limits": "No additional indicator details are stated.",
                    "placement_reason": "Place with the paragraph introducing infrastructure.",
                },
            }
        ],
        "diagrams": [],
    }

    validation_rejections = []
    enrichment = validate_editorial_enrichment_proposal(
        proposal,
        pack,
        extraction,
        synthesis,
        validation_rejections=validation_rejections,
    )
    assert enrichment.tables == ()
    assert len(validation_rejections) == 1
    assert validation_rejections[0].kind == "TABLE"
    assert validation_rejections[0].reason_code.endswith(
        EditorialEnrichmentStageErrorCode.UNKNOWN_TECHNICAL_VALUE.value
    )


def test_www_host_alias_remains_grounded_in_its_cited_extraction_handle() -> None:
    source_id = _DOCUMENT_ID
    snapshot = _snapshot()
    source_url = "https://www.malwarebytes.com/article"
    source_url_fact = ExtractionFactV1(
        category="infrastructure",
        value=source_url,
        attack_id=None,
        context="",
        evidence_quote=source_url,
        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
        source_document_ids=(source_id,),
    )
    extraction = _extraction(facts=(source_url_fact,), input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    source_url_handle = next(
        handle
        for handle, ref in pack._handle_to_ref.items()
        if _all_evidence_payload(extraction, ref)["value"] == source_url
    )
    proposal = _proposal(source_url_handle).model_dump(mode="json")
    proposal["diagrams"] = []
    table = proposal["tables"][0]
    table["title"] = "Publisher domain"
    table["rows"] = [
        {"cells": ["malwarebytes.com", "publisher"], "evidence_handles": [source_url_handle]},
        {"cells": ["malwarebytes.com", "canonical host"], "evidence_handles": [source_url_handle]},
    ]
    table["purpose"] = {
        "question": "Which source domain is recorded?",
        "available_data": "The extraction contains one source URL.",
        "comprehension_gain": "The table identifies its host.",
        "scope": "Only the domain shown in the captured URL.",
        "evidence_handles": [source_url_handle],
        "knowledge_limits": "No additional source properties are stated.",
        "placement_reason": "Place with the source discussion.",
    }

    enrichment = validate_editorial_enrichment_proposal(
        proposal,
        pack,
        extraction,
        synthesis,
    )

    assert len(enrichment.tables) == 1
    assert enrichment.tables[0].rows[0].cells[0] == "malwarebytes.com"


def _all_evidence_payload(extraction: ProductionExtractionV1, wanted: object) -> dict[str, object]:
    from cti_app.application.production_synthesis import _all_evidence_entries

    return dict(_all_evidence_entries(extraction)[wanted])


@pytest.mark.parametrize(
    "cell",
    [
        "| name | value |",
        "```mermaid\nflowchart LR\n```",
        "<b>HTML</b>",
        "a -> b",
        "digraph { a -> b }",
        "\\begin{tikzpicture}",
        "#set page(width: 10cm)",
    ],
)
def test_renderer_and_markup_syntax_is_rejected(cell: str) -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    proposal = {
        "tables": [
            {
                "key": "bad_table",
                "kind": "custom",
                "title": "Text table",
                "columns": [{"key": "left", "label": "Left"}, {"key": "right", "label": "Right"}],
                "rows": [{"cells": [cell, "plain"], "evidence_handles": ["E001"]}],
                "placement": {"kind": "after_lead"},
            }
        ],
        "diagrams": [],
    }
    with pytest.raises(EditorialEnrichmentProposalControlError):
        validate_editorial_enrichment_proposal(proposal, pack, extraction, synthesis)


def test_model_request_is_stateless_versioned_and_uses_exact_route() -> None:
    run = ProductionRun(subject_id=_SUBJECT_ID, edition_id=uuid4())
    snapshot = _snapshot(run_id=run.id)
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    source = SourceDocument(
        id=_DOCUMENT_ID,
        subject_id=_SUBJECT_ID,
        blob_id=uuid4(),
        original_name="source.pdf",
        origin="test",
        acquired_at=datetime.now(UTC),
        license_restriction=None,
        tlp=TLP.CLEAR,
        external_llm_allowed=True,
        do_not_submit=False,
    )

    async def create_policy():
        return await build_synthesis_access_policy(
            snapshot, extraction, _MemorySourceDocuments((source,))
        )

    import asyncio

    access_policy = asyncio.run(create_policy())
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    inventory = _archived_article_figure_inventory(extraction)
    figure_catalog = build_editorial_figure_catalog(extraction, inventory)
    request = build_editorial_enrichment_model_request(
        run,
        snapshot,
        extraction,
        synthesis,
        pack,
        access_policy,
        figure_catalog=figure_catalog,
        publication_kind=PublicationKind.ARTICLE,
    )

    assert request.web_search is False
    assert request.background is False
    assert request.conversation is None
    assert request.routing_hint.value == "editorial_enrichment"
    assert request.prompt_template_version == EDITORIAL_ENRICHMENT_PROMPT_VERSION
    assert request.run_id == editorial_enrichment_model_run_id(
        run, request.metadata["editorial_enrichment_invocation_hash"]
    )
    assert str(source.id) not in request.text
    assert str(extraction.sources[0].source_document_id) not in request.text
    # The model receives archived context and evidence, with no page or asset URL.
    assert extraction.sources[0].canonical_url not in request.text
    assert "F001" in request.text
    prompt_figures = json.loads(request.text)["figure_catalog"]
    accepted_prompt_figures = [
        item for item in prompt_figures if item["decision"] == SourceFigureDecision.ACCEPTED.value
    ]
    assert [item["handle"] for item in accepted_prompt_figures] == [
        f"F{index:03d}" for index in range(1, 9)
    ]
    assert len(inventory.accepted) == 8
    assert len(inventory.figures) <= 128 + 128
    assert inventory.functional_hash() is not None
    assert inventory.rejected_before_limit_count == 700
    assert inventory.truncated_count == 0
    inventory_diagnostics = build_source_figure_inventory_diagnostics(inventory, figure_catalog)
    assert inventory_diagnostics["counts"]["accepted"] == 8
    assert inventory_diagnostics["counts"]["rejected"] == 700
    assert inventory_diagnostics["counts"]["rejected_before_limit"] == 700
    assert inventory_diagnostics["counts"]["truncated"] == 0
    assert inventory_diagnostics["rejected_before_limit"]["by_reason"] == {
        "navigation_landmark": 700
    }
    assert len(inventory_diagnostics["rejected_before_limit"]["candidates"]) == 128
    assert all(item["handle"] is not None for item in inventory_diagnostics["accepted"])
    assert '"asset_url":null' in request.text

    proxy_inventory = _shared_proxy_figure_inventory(extraction)
    proxy_catalog = build_editorial_figure_catalog(extraction, proxy_inventory)
    assert len({entry.figure.locator.original_asset_url for entry in proxy_catalog}) == 1
    assert [entry.handle for entry in proxy_catalog] == ["F001", "F002"]
    proxy_diagnostics = build_source_figure_inventory_diagnostics(proxy_inventory, proxy_catalog)
    assert len({item["archived_location"] for item in proxy_diagnostics["accepted"]}) == 1
    assert [item["handle"] for item in proxy_diagnostics["accepted"]] == ["F001", "F002"]
    reversed_proxy_inventory = replace(
        proxy_inventory, figures=tuple(reversed(proxy_inventory.figures))
    )
    assert [
        (entry.figure.sha256, entry.handle)
        for entry in build_editorial_figure_catalog(extraction, reversed_proxy_inventory)
    ] == [(entry.figure.sha256, entry.handle) for entry in proxy_catalog]
    proxy_request = build_editorial_enrichment_model_request(
        run,
        snapshot,
        extraction,
        synthesis,
        pack,
        access_policy,
        figure_catalog=proxy_catalog,
        publication_kind=PublicationKind.ARTICLE,
    )
    proxy_prompt_figures = json.loads(proxy_request.text)["figure_catalog"]
    assert [item["handle"] for item in proxy_prompt_figures] == ["F001", "F002"]
    assert len({item["archived_sha256"] for item in proxy_prompt_figures}) == 2

    brief_request = build_editorial_enrichment_model_request(
        run,
        snapshot,
        extraction,
        synthesis,
        pack,
        access_policy,
        figure_catalog=figure_catalog,
        resource_search_enabled=True,
        publication_kind=PublicationKind.BRIEF,
    )
    assert brief_request.web_search is False
    assert brief_request.parameters["maximum_figure_proposals"] == 3
    assert extraction.sources[0].canonical_url not in brief_request.text
    assert '"source_page_url":null' in brief_request.text
    assert '"asset_url":null' in brief_request.text
    assert "n'effectue aucune recherche Web" in brief_request.text
    assert '"source_page_url":null' in request.text
    assert '"source_caption":"ExampleRAT execution architecture"' in request.text
    assert '"evidence":["E001"]' in request.text
    assert '"width":800' in request.text and '"height":600' in request.text
    assert "ExampleRAT execution architecture" in request.text
    assert "blob_id" not in request.text
    assert "RELATION_TYPE: factual | inference | comparison" in request.text
    assert EDITORIAL_ENRICHMENT_GENERATOR_VERSION == "model-text-blocks-v11-brief-enrichment"
    assert EDITORIAL_ENRICHMENT_PROPOSAL_CONTRACT_VERSION == (
        "editorial-enrichment-block-contract-v16-evidence-backed-bars"
    )

    assert "au moins deux TABLE utiles" in request.text
    assert "au moins un DIAGRAMME" in request.text
    assert "en français" in request.text
    assert "TABLE MINIMUM NOT MET" in request.text
    assert "DIAGRAM OMITTED" in request.text
    assert "Figures sources ARTICLE" in request.text
    assert "sélectionne zéro ou une image" not in request.text
    assert "capture de code ou artefact directement informative" in request.text
    assert "image d'un article adjacent" in request.text
    assert "SOURCE_PAGE_URL" not in request.text and "ASSET_URL" not in request.text

    revision_request = ProductionEditorialEnrichmentRevisionService._model_request(
        request_identity="c" * 64,
        request_identity_payload={"base_input_hash": "d" * 64},
        action=EditorialEnrichmentRevisionAction.CHOOSE_ANOTHER_FIGURE,
        instruction="Choose a clearer figure.",
        element_kind=EditorialEnrichmentElementKind.FIGURE,
        element_key="F001",
        base_element={
            "key": "F001",
            "source_document_id": str(source.id),
            "source_url": extraction.sources[0].canonical_url,
            "caption": "Evidence from https://cdn.example.test/example-rat.png",
            "locator": {"original_asset_url": "https://cdn.example.test/example-rat.png"},
            "resolved_figure": {"figure_id": str(figure_catalog[0].figure.figure_id)},
        },
        element_evidence_handles=[],
        evidence_pack=pack,
        evidence_pack_hash=editorial_enrichment_evidence_pack_hash(pack),
        figure_catalog=figure_catalog,
        access_policy=access_policy,
    )
    assert revision_request.prompt_template_version == EDITORIAL_ENRICHMENT_REVISION_PROMPT_VERSION
    assert str(source.id) not in revision_request.text
    assert extraction.sources[0].canonical_url not in revision_request.text
    assert "https://cdn.example.test/example-rat.png" not in revision_request.text


def test_functional_hash_and_model_run_identity_bind_policy_generation_and_pack() -> None:
    run = ProductionRun(subject_id=_SUBJECT_ID, edition_id=uuid4())
    extraction = _extraction()
    synthesis = _synthesis(extraction)
    invocation_left = compute_editorial_enrichment_invocation_hash(
        extraction=extraction,
        synthesis=synthesis,
        evidence_pack_hash="1" * 64,
        access_policy_hash="2" * 64,
    )
    invocation_right = compute_editorial_enrichment_invocation_hash(
        extraction=extraction,
        synthesis=synthesis,
        evidence_pack_hash="3" * 64,
        access_policy_hash="2" * 64,
    )

    assert invocation_left != invocation_right
    assert editorial_enrichment_model_run_id(
        run, invocation_left
    ) != editorial_enrichment_model_run_id(run, invocation_right)
    assert editorial_enrichment_model_run_id(
        run, invocation_left
    ) == editorial_enrichment_model_run_id(run, invocation_left)
    assert EditorialEnrichmentExecutionStatus.NEEDS_REVIEW.value == "needs_review"


def test_parser_version_changes_artifact_identity_but_not_invocation_identity() -> None:
    extraction = _extraction()
    synthesis = _synthesis(extraction)
    common = {
        "extraction": extraction,
        "synthesis": synthesis,
        "evidence_pack_hash": "1" * 64,
        "access_policy_hash": "2" * 64,
    }

    invocation_v1 = compute_editorial_enrichment_invocation_hash(**common)
    invocation_v2 = compute_editorial_enrichment_invocation_hash(
        **common, prompt_version=EDITORIAL_ENRICHMENT_PROMPT_VERSION
    )
    artifact_v1 = compute_editorial_enrichment_input_hash(**common, parser_version="wire-v1")
    artifact_v2 = compute_editorial_enrichment_input_hash(**common, parser_version="wire-v2")

    assert invocation_v1 == invocation_v2
    assert artifact_v1 != artifact_v2


def test_validator_version_changes_artifact_identity_without_changing_invocation_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extraction = _extraction()
    synthesis = _synthesis(extraction)
    common = {
        "extraction": extraction,
        "synthesis": synthesis,
        "evidence_pack_hash": "1" * 64,
        "access_policy_hash": "2" * 64,
    }
    invocation_before = compute_editorial_enrichment_invocation_hash(**common)
    artifact_before = compute_editorial_enrichment_input_hash(**common)

    monkeypatch.setattr(
        enrichment_module,
        "EDITORIAL_ENRICHMENT_VALIDATOR_VERSION",
        "editorial-enrichment-validator-v15-final-block-isolation-test",
    )
    invocation_after = compute_editorial_enrichment_invocation_hash(**common)
    artifact_after = compute_editorial_enrichment_input_hash(**common)

    assert EDITORIAL_ENRICHMENT_VALIDATOR_VERSION == (
        "editorial-enrichment-validator-v19-evidence-backed-bars"
    )
    assert invocation_before == invocation_after
    assert artifact_before != artifact_after


def test_resource_search_setting_changes_artifact_identity_without_changing_primary_call() -> None:
    extraction = _extraction()
    synthesis = _synthesis(extraction)
    common = {
        "extraction": extraction,
        "synthesis": synthesis,
        "evidence_pack_hash": "1" * 64,
        "access_policy_hash": "2" * 64,
    }

    primary_call = compute_editorial_enrichment_invocation_hash(**common)
    off = compute_editorial_enrichment_input_hash(**common, resource_search_enabled=False)
    on = compute_editorial_enrichment_input_hash(**common, resource_search_enabled=True)

    assert off != on
    assert primary_call == compute_editorial_enrichment_invocation_hash(**common)


@pytest.mark.parametrize(
    ("label", "code"),
    [
        ("<b>C2</b>", EditorialEnrichmentStageErrorCode.OUTPUT_INVALID),
        ("evil.example", EditorialEnrichmentStageErrorCode.UNKNOWN_TECHNICAL_VALUE),
        ("CVE-2026-1234", EditorialEnrichmentStageErrorCode.UNKNOWN_TECHNICAL_VALUE),
    ],
)
def test_column_labels_carry_no_evidence_so_they_cannot_state_facts(
    label: str, code: EditorialEnrichmentStageErrorCode
) -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    proposal = _proposal("E001").model_dump(mode="json")
    proposal["tables"][0]["columns"][0]["label"] = label

    validation_rejections = []
    enrichment = validate_editorial_enrichment_proposal(
        proposal,
        pack,
        extraction,
        synthesis,
        validation_rejections=validation_rejections,
    )
    assert enrichment.tables == ()
    assert len(enrichment.diagrams) == 1
    assert len(validation_rejections) == 1
    assert validation_rejections[0].kind == "TABLE"
    assert validation_rejections[0].reason_code.endswith(code.value)


# --- ProductionEditorialEnrichmentService -----------------------------------


class _MemoryArtifactStore:
    def __init__(self) -> None:
        self.payloads: dict[UUID, dict[str, object] | bytes] = {}

    def put(self, payload: dict[str, object]) -> UUID:
        blob_id = uuid4()
        self.payloads[blob_id] = payload
        return blob_id

    async def read_json(self, blob_id: UUID) -> dict[str, object]:
        payload = self.payloads[blob_id]
        if isinstance(payload, bytes):
            value = json.loads(payload)
            assert isinstance(value, dict)
            return value
        return payload

    async def read_bytes(self, blob_id: UUID, *, max_bytes: int | None = None) -> bytes:
        del max_bytes
        payload = self.payloads[blob_id]
        if isinstance(payload, bytes):
            return payload
        return ProductionArtifactStore.canonical_json_bytes(payload)

    async def store_stage_payloads(
        self,
        *,
        raw: str | None = None,
        canonical: dict[str, object] | None = None,
        rendered: str | None = None,
    ) -> tuple[UUID | None, UUID | None, UUID | None]:
        raw_id = None
        canonical_id = None
        rendered_id = None
        if raw is not None:
            raw_id = uuid4()
            self.payloads[raw_id] = raw.encode("utf-8")
        if canonical is not None:
            canonical_id = self.put(canonical)
        if rendered is not None:
            rendered_id = uuid4()
            self.payloads[rendered_id] = rendered.encode("utf-8")
        return raw_id, canonical_id, rendered_id


class _MemoryMediaAssetStore:
    async def store_diagram(self, compiled: CompiledDiagram, *, source: str) -> SimpleNamespace:
        del source
        return SimpleNamespace(asset_id=uuid4())

    async def put(self, *_: object, **__: object) -> SimpleNamespace:
        return SimpleNamespace(asset_id=uuid4())


class _MemoryDiagramCompiler:
    async def compile(self, diagram: object) -> CompiledDiagram:
        key = diagram.key  # type: ignore[attr-defined]
        source = f"{key}: source".encode()
        svg = f"<svg>{key}</svg>".encode()
        return CompiledDiagram(
            diagram_key=key,
            source_format="d2",
            source_bytes=source,
            source_sha256=hashlib.sha256(source).hexdigest(),
            media_type="image/svg+xml",
            media_bytes=svg,
            media_sha256=hashlib.sha256(svg).hexdigest(),
            compiler="d2",
            compiler_version="0.9.0",
            compiler_policy_version="diagram-d2-svg-v3-relation-semantics",
        )


class _Uow:
    def __init__(
        self,
        documents: _MemorySourceDocuments,
        collections: tuple[SourceCollection, ...] = (),
        *,
        workspace: SimpleNamespace | None = None,
    ) -> None:
        self.source_documents = documents
        self.source_collections = _MemorySourceCollections(collections)
        self.blobs = _MemoryBlobs()
        self.source_media_candidates = _MemorySourceMediaCandidates()
        if workspace is not None:
            self.subjects = SimpleNamespace(get=self._get_workspace_subject)
            self.production_runs = SimpleNamespace(
                get_current_for_subject=self._get_workspace_run,
                lock_creation_for_subject=self._lock_workspace_run_creation,
            )
            self.production_artifacts = _MemoryWorkspaceArtifacts(workspace.artifacts)
            self.editorial_workspace_snapshots = workspace.snapshots
            self.editorial_proposal_impacts = SimpleNamespace(
                latest_for_run=self._latest_editorial_impact
            )
            self.publication_renders = SimpleNamespace(
                get_latest_for_artifact=self._latest_publication_render
            )
            self._workspace = workspace

    async def _get_workspace_subject(self, subject_id: UUID) -> object | None:
        if self._workspace.subject_id != subject_id:
            return None
        return SimpleNamespace(id=subject_id)

    async def _get_workspace_run(self, subject_id: UUID) -> ProductionRun | None:
        if self._workspace.subject_id != subject_id:
            return None
        return cast(ProductionRun, self._workspace.run)

    async def _lock_workspace_run_creation(self, _subject_id: UUID) -> None:
        return None

    async def _latest_editorial_impact(self, _run_id: UUID) -> None:
        return None

    async def _latest_publication_render(self, _artifact_id: UUID) -> None:
        return None

    async def __aenter__(self) -> _Uow:
        return self

    async def __aexit__(self, *args: object) -> None:
        del args


class _MemoryBlobs:
    async def get(self, blob_id: UUID) -> None:
        del blob_id
        return None


class _MemorySourceMediaCandidates:
    def __init__(self, records: tuple[SourceMediaRecord, ...] = ()) -> None:
        self.calls: list[tuple[UUID, str]] = []
        self.records = records

    async def list_for_subject_policy(
        self, subject_id: UUID, policy_sha256: str
    ) -> tuple[SourceMediaRecord, ...]:
        self.calls.append((subject_id, policy_sha256))
        return self.records


class _MemoryWorkspaceArtifacts:
    def __init__(self, artifacts: tuple[ProductionArtifact, ...]) -> None:
        self.artifacts = list(artifacts)

    async def get_current(self, run_id: UUID, stage: str) -> ProductionArtifact | None:
        candidates = [
            item
            for item in self.artifacts
            if item.production_run_id == run_id
            and item.stage.value == stage
            and item.status is not ProductionArtifactStatus.STALE
        ]
        return max(candidates, key=lambda item: item.version, default=None)

    async def get_current_for_revision(self, run_id: UUID, stage: str) -> ProductionArtifact | None:
        return await self.get_current(run_id, stage)

    async def list_for_run(self, run_id: UUID) -> tuple[ProductionArtifact, ...]:
        return tuple(item for item in self.artifacts if item.production_run_id == run_id)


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


class _RecordingGateway:
    def __init__(self, responder: Callable[[ModelRequest], ModelExecution] | Exception) -> None:
        self._responder = responder
        self.calls: list[tuple[ModelRequest, object]] = []
        self.runs: dict[UUID, ModelRun] = {}
        self.outputs: dict[str, bytes] = {}
        self.diagnostics: list[dict[str, object]] = []

    async def draft(
        self, request: ModelRequest, output_schema: object | None = None
    ) -> ModelExecution:
        self.calls.append((request, output_schema))
        if isinstance(self._responder, Exception):
            raise self._responder
        if request.prompt_template_version == enrichment_module.SEMANTIC_ANNOTATION_PROMPT_VERSION:
            execution = _succeeded_text(request, "NO ANNOTATIONS")
        else:
            execution = self._responder(request)
        if execution.output_text is None:
            return execution
        raw = execution.output_text.encode("utf-8")
        reference = f"model-output://{execution.run.id}"
        execution.run.raw_output_reference = reference
        execution.run.raw_output_sha256 = hashlib.sha256(raw).hexdigest()
        execution.run.raw_output_chars = len(execution.output_text)
        execution.run.output_references = (reference,)
        self.outputs[reference] = raw
        self.runs[execution.run.id] = execution.run
        return execution

    async def get_run(self, run_id: UUID) -> ModelRun | None:
        return self.runs.get(run_id)

    async def read_output(self, reference: str, *, max_bytes: int = 10_000_000) -> bytes:
        del max_bytes
        return self.outputs[reference]

    async def archive_output(self, content: bytes, *, mime_type: str) -> str:
        del mime_type
        reference = f"model-normalized://{uuid4()}"
        self.outputs[reference] = content
        return reference

    async def record_output_diagnostics(
        self,
        run_id: UUID,
        *,
        normalized_reference: str | None,
        normalized_sha256: str | None,
        parser_stage: str | None,
        normalization_version: str | None,
        transformations: tuple[str, ...],
        validation_errors: tuple[dict[str, object], ...],
    ) -> None:
        run = self.runs[run_id]
        run.normalized_output_reference = normalized_reference
        run.normalized_output_sha256 = normalized_sha256
        run.parser_stage = parser_stage
        run.normalization_version = normalization_version
        run.transformations = transformations
        run.validation_errors = validation_errors  # type: ignore[assignment]
        self.diagnostics.append(
            {
                "run_id": run_id,
                "parser_stage": parser_stage,
                "normalization_version": normalization_version,
                "transformations": transformations,
                "validation_errors": validation_errors,
            }
        )


class _RecordingWriter:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def store_editorial_enrichment_result(self, **kwargs: object) -> ProductionArtifact:
        self.calls.append(kwargs)
        return ProductionArtifact(
            production_run_id=kwargs["run_id"],  # type: ignore[arg-type]
            subject_id=kwargs["subject_id"],  # type: ignore[arg-type]
            stage=ProductionArtifactStage.EDITORIAL_ENRICHMENT,
            version=len(self.calls),
            input_hash=kwargs["input_hash"],  # type: ignore[arg-type]
            canonical_blob_id=uuid4(),
            model_run_id=kwargs["model_run_id"],  # type: ignore[arg-type]
        )


class _LineageCheckingWriter(_RecordingWriter):
    def __init__(self, *, fail_first_store: bool = False) -> None:
        super().__init__()
        self.fail_first_store = fail_first_store

    async def store_editorial_enrichment_result(self, **kwargs: object) -> ProductionArtifact:
        expected_hash = compute_editorial_enrichment_input_hash(
            extraction=kwargs["extraction"],  # type: ignore[arg-type]
            synthesis=kwargs["synthesis"],  # type: ignore[arg-type]
            evidence_pack_hash=kwargs["evidence_pack_hash"],  # type: ignore[arg-type]
            access_policy_hash=kwargs["access_policy_hash"],  # type: ignore[arg-type]
            projection_hash=kwargs.get("projection_hash"),  # type: ignore[arg-type]
            source_figure_inventory_hash=kwargs.get("source_figure_inventory_hash"),  # type: ignore[arg-type]
            resource_search_enabled=kwargs.get("resource_search_enabled", False),  # type: ignore[arg-type]
        )
        if kwargs["input_hash"] != expected_hash:
            raise ValueError("editorial_enrichment_lineage_mismatch")
        if self.fail_first_store:
            self.fail_first_store = False
            raise RuntimeError("simulated_storage_failure")
        return await super().store_editorial_enrichment_result(**kwargs)


class _ReuseStub:
    def __init__(self, result: ProductionArtifactReuseResult | None = None) -> None:
        self.result = result
        self.calls: list[dict[str, object]] = []

    async def find_or_reuse(self, **kwargs: object) -> ProductionArtifactReuseResult | None:
        self.calls.append(kwargs)
        return self.result


class _PreSubmissionFailure(ModelGatewayError):
    code = "bridge_unreachable"
    retryable = True


def _model_run(request: ModelRequest) -> ModelRun:
    return ModelRun(
        provider=ModelProvider.OPENAI,
        model_role=ModelRole.DRAFTING,
        requested_model="gpt-5",
        prompt_template_id=request.prompt_template_id,
        prompt_template_version=request.prompt_template_version,
        authorized_input_hash=hashlib.sha256(request.text.encode()).hexdigest(),
        evidence_pack_hash=request.evidence_pack_hash,
        parameters=dict(request.parameters),
        id=request.run_id or uuid4(),
    )


def _succeeded(request: ModelRequest, proposal: BaseModel | None) -> ModelExecution:
    run = _model_run(request)
    run.succeed(
        actual_model_version="gpt-5",
        duration_ms=3,
        usage=ModelUsage(total_tokens=7),
        output_references=("model-output://1",),
        response_id=None,
    )
    output_text = (
        _proposal_to_wire(proposal)
        if isinstance(proposal, EditorialEnrichmentProposalV1)
        else "raw answer"
    )
    return ModelExecution(
        run=run,
        output_text=_registered_anchor_model_response(request, output_text),
        structured_output=None,
    )


def _succeeded_text(request: ModelRequest, output_text: str) -> ModelExecution:
    run = _model_run(request)
    run.succeed(
        actual_model_version="gpt-5",
        duration_ms=3,
        usage=ModelUsage(total_tokens=7),
        output_references=("model-output://1",),
        response_id=None,
    )
    return ModelExecution(
        run=run,
        output_text=_registered_anchor_model_response(request, output_text),
        structured_output=None,
    )


def _registered_anchor_model_response(request: ModelRequest, output_text: str) -> str:
    try:
        payload = json.loads(request.text)
    except (json.JSONDecodeError, TypeError):
        return output_text
    admitted_pack = payload.get("admitted_evidence_pack")
    synthesis = payload.get("current_synthesis")
    if synthesis is None and isinstance(admitted_pack, dict):
        synthesis = admitted_pack.get("current_synthesis")
    if not isinstance(synthesis, dict):
        return output_text
    paragraphs = [
        *synthesis.get("lead", ()),
        *(
            paragraph
            for section in synthesis.get("sections", ())
            for paragraph in section.get("paragraphs", ())
        ),
    ]
    anchor_id = next(
        (
            str(paragraph["block_id"])
            for paragraph in paragraphs
            if isinstance(paragraph, dict) and paragraph.get("block_id") is not None
        ),
        None,
    )
    target = payload.get("target")
    target_placement = target.get("placement") if isinstance(target, dict) else None
    if (
        isinstance(target_placement, dict)
        and target_placement.get("kind") == "after_paragraph"
        and target_placement.get("anchor_block_id") is not None
    ):
        target_anchor_id = str(target_placement["anchor_block_id"])
        if target_anchor_id in {
            str(paragraph.get("block_id"))
            for paragraph in paragraphs
            if isinstance(paragraph, dict) and paragraph.get("block_id") is not None
        }:
            anchor_id = target_anchor_id
    if anchor_id is None:
        return output_text
    normalized: list[str] = []
    replace_following_placement_details = False
    for line in output_text.splitlines():
        if replace_following_placement_details and (
            line.startswith("SECTION_INDEX:") or line.startswith("ANCHOR_BLOCK_ID:")
        ):
            replace_following_placement_details = False
            continue
        replace_following_placement_details = False
        if line.startswith("PLACEMENT:") and line.split(":", 1)[1].strip() in {
            "after_lead",
            "after_paragraph",
            "after_section",
        }:
            normalized.extend(("PLACEMENT: after_paragraph", f"ANCHOR_BLOCK_ID: {anchor_id}"))
            replace_following_placement_details = True
            continue
        normalized.append(line)
    return "\n".join(normalized)


def _proposal_to_wire(proposal: EditorialEnrichmentProposalV1) -> str:
    payload = proposal.model_dump(mode="json")
    lines: list[str] = []
    for index, table in enumerate(payload["tables"], start=1):
        lines.extend(
            [
                f"TABLE T{index:03d}",
                f"KEY: {table['key']}",
                f"KIND: {table['kind']}",
                f"TITLE: {table['title']}",
            ]
        )
        purpose = table["purpose"]
        lines.extend(
            [
                f"PURPOSE: {purpose['question']}",
                f"DATA: {purpose['available_data']}",
                f"GAIN: {purpose['comprehension_gain']}",
                f"SCOPE: {purpose['scope']}",
                f"PURPOSE_EVIDENCE: {', '.join(purpose['evidence_handles'])}",
                f"LIMITS: {purpose['knowledge_limits']}",
                f"PLACEMENT_REASON: {purpose['placement_reason']}",
            ]
        )
        if table.get("caption") is not None:
            lines.append(f"CAPTION: {table['caption']}")
        placement = table["placement"]
        lines.append(f"PLACEMENT: {placement['kind']}")
        if placement.get("section_index") is not None:
            lines.append(f"SECTION_INDEX: {placement['section_index']}")
        if placement.get("anchor_block_id") is not None:
            lines.append(f"ANCHOR_BLOCK_ID: {placement['anchor_block_id']}")
        for column_index, column in enumerate(table["columns"], start=1):
            lines.extend(
                [
                    f"COLUMN C{index:03d}_{column_index:03d}",
                    f"KEY: {column['key']}",
                    f"LABEL: {column['label']}",
                    "END COLUMN",
                ]
            )
        for row_index, row in enumerate(table["rows"], start=1):
            lines.append(f"ROW R{index:03d}_{row_index:03d}")
            lines.extend(f"CELL: {cell}" for cell in row["cells"])
            lines.append(f"EVIDENCE: {', '.join(row['evidence_handles'])}")
            lines.append("END ROW")
        lines.append("END TABLE")
    for index, diagram in enumerate(payload["diagrams"], start=1):
        lines.extend(
            [
                f"DIAGRAM D{index:03d}",
                f"KEY: {diagram['key']}",
                f"KIND: {diagram['kind']}",
                f"PROFILE: {diagram['profile']}",
                f"TITLE: {diagram['title']}",
            ]
        )
        purpose = diagram["purpose"]
        lines.extend(
            [
                f"PURPOSE: {purpose['question']}",
                f"DATA: {purpose['available_data']}",
                f"GAIN: {purpose['comprehension_gain']}",
                f"SCOPE: {purpose['scope']}",
                f"PURPOSE_EVIDENCE: {', '.join(purpose['evidence_handles'])}",
                f"LIMITS: {purpose['knowledge_limits']}",
                f"PLACEMENT_REASON: {purpose['placement_reason']}",
            ]
        )
        if diagram.get("caption") is not None:
            lines.append(f"CAPTION: {diagram['caption']}")
        lines.append(f"DIRECTION: {diagram['direction']}")
        placement = diagram["placement"]
        lines.append(f"PLACEMENT: {placement['kind']}")
        if placement.get("section_index") is not None:
            lines.append(f"SECTION_INDEX: {placement['section_index']}")
        if placement.get("anchor_block_id") is not None:
            lines.append(f"ANCHOR_BLOCK_ID: {placement['anchor_block_id']}")
        for node_index, node in enumerate(diagram["nodes"], start=1):
            lines.extend(
                [
                    f"NODE N{index:03d}_{node_index:03d}",
                    f"ID: {node['node_id']}",
                    f"LABEL: {node['label']}",
                    f"ROLE: {node['role']}",
                    f"EVIDENCE: {', '.join(node['evidence_handles'])}",
                    "END NODE",
                ]
            )
        for edge_index, edge in enumerate(diagram["edges"], start=1):
            lines.extend(
                [
                    f"RELATION L{index:03d}_{edge_index:03d}",
                    f"FROM: {edge['source_node_id']}",
                    f"TO: {edge['target_node_id']}",
                    f"RELATION_TYPE: {edge['relation_type']}",
                    f"DIRECTION: {edge['direction']}",
                ]
            )
            if edge.get("label") is not None:
                lines.append(f"LABEL: {edge['label']}")
            lines.extend([f"EVIDENCE: {', '.join(edge['evidence_handles'])}", "END RELATION"])
        for group_index, group in enumerate(diagram["groups"], start=1):
            lines.extend(
                [
                    f"GROUP G{index:03d}_{group_index:03d}",
                    f"ID: {group['group_id']}",
                    f"LABEL: {group['label']}",
                    f"NODES: {', '.join(group['node_ids'])}",
                    "END GROUP",
                ]
            )
        lines.append("END DIAGRAM")
    if len(payload["tables"]) < 2:
        lines.extend(
            [
                "TABLE MINIMUM NOT MET",
                "REASON: Le cas de test ne documente pas deux questions tabulaires distinctes.",
                "END TABLE MINIMUM NOT MET",
            ]
        )
    if not payload["diagrams"]:
        lines.extend(
            [
                "DIAGRAM OMITTED",
                "REASON: Le cas de test ne documente pas trois étapes ou relations distinctes.",
                "END DIAGRAM OMITTED",
            ]
        )
    return "\n".join(lines)


def _empty_article_wire() -> str:
    return "\n".join(
        (
            "NO USEFUL ENRICHMENT",
            "TABLE MINIMUM NOT MET",
            "REASON: Le cas de test ne documente pas deux questions tabulaires distinctes.",
            "END TABLE MINIMUM NOT MET",
            "DIAGRAM OMITTED",
            "REASON: Le cas de test ne documente pas trois étapes ou relations distinctes.",
            "END DIAGRAM OMITTED",
        )
    )


def _ioc_table_wire(
    rows: tuple[tuple[str, str, str], ...],
    *,
    attribute_label: str = "Type",
    table_key: str = "projected_iocs",
) -> str:
    handles = tuple(sorted({handle for _value, _attribute, handle in rows}))
    lines = [
        "TABLE T900",
        f"KEY: {table_key}",
        "KIND: infrastructure",
        "TITLE: Projected IOC values",
        "PURPOSE: Which listed endpoints are documented?",
        "DATA: The projected indicators and their table attributes.",
        "GAIN: A row-by-row mapping makes the documented attribute visible.",
        "SCOPE: Only confirmed indicators admitted by the relevance projection.",
        f"PURPOSE_EVIDENCE: {', '.join(handles)}",
        "LIMITS: No additional infrastructure relationship is asserted.",
        "PLACEMENT: after_section",
        "SECTION_INDEX: 0",
        "PLACEMENT_REASON: Beside the paragraph that introduces the endpoints.",
        "COLUMN C900_001",
        "KEY: indicator",
        "LABEL: Indicator",
        "END COLUMN",
        "COLUMN C900_002",
        "KEY: attribute",
        f"LABEL: {attribute_label}",
        "END COLUMN",
    ]
    for index, (value, attribute, handle) in enumerate(rows, start=1):
        lines.extend(
            (
                f"ROW R900_{index:03d}",
                f"CELL: {value}",
                f"CELL: {attribute}",
                f"EVIDENCE: {handle}",
                "END ROW",
            )
        )
    lines.append("END TABLE")
    return "\n".join(lines)


def _diagram_wire_for_quality(
    nodes: tuple[tuple[str, str, str], ...],
    edges: tuple[tuple[str, str, str], ...],
    *,
    evidence_handle: str,
    key: str = "quality_graph",
) -> str:
    lines = [
        "DIAGRAM D900",
        f"KEY: {key}",
        "KIND: execution_sequence",
        "PROFILE: flow",
        "TITLE: Documented process",
        "CAPTION: Stages documented by the cited source.",
        "PURPOSE: How does the documented process proceed?",
        "DATA: The steps stated in the cited sentence.",
        "GAIN: The structure makes the process relationships visible.",
        "SCOPE: Only steps stated in the cited sentence.",
        f"PURPOSE_EVIDENCE: {evidence_handle}",
        "LIMITS: No later stages are inferred.",
        "DIRECTION: left_to_right",
        "PLACEMENT: after_section",
        "SECTION_INDEX: 0",
        "PLACEMENT_REASON: Beside the sentence describing the process.",
    ]
    for index, (node_id, label, role) in enumerate(nodes, start=1):
        lines.extend(
            (
                f"NODE N900_{index:03d}",
                f"ID: {node_id}",
                f"ROLE: {role}",
                f"LABEL: {label}",
                f"EVIDENCE: {evidence_handle}",
                "END NODE",
            )
        )
    for index, (source, target, label) in enumerate(edges, start=1):
        lines.extend(
            (
                f"RELATION L900_{index:03d}",
                f"FROM: {source}",
                f"TO: {target}",
                "RELATION_TYPE: factual",
                "DIRECTION: directed",
                f"LABEL: {label}",
                f"EVIDENCE: {evidence_handle}",
                "END RELATION",
            )
        )
    lines.append("END DIAGRAM")
    return "\n".join(lines)


def _document(*, do_not_submit: bool = False, external_llm_allowed: bool = True) -> SourceDocument:
    return SourceDocument(
        id=_DOCUMENT_ID,
        subject_id=_SUBJECT_ID,
        blob_id=uuid4(),
        original_name="source.pdf",
        origin="test",
        acquired_at=datetime.now(UTC),
        license_restriction=None,
        tlp=TLP.CLEAR,
        external_llm_allowed=external_llm_allowed,
        do_not_submit=do_not_submit,
    )


def _world(
    gateway: _RecordingGateway,
    *,
    documents: tuple[SourceDocument, ...] | None = None,
    reuse: _ReuseStub | None = None,
    collections: tuple[SourceCollection, ...] = (),
) -> SimpleNamespace:
    snapshot = _snapshot()
    run = ProductionRun(
        id=snapshot.production_run_id,
        subject_id=snapshot.subject_id,
        edition_id=snapshot.edition_id,
        pipeline_generation=2,
    )
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    store = _MemoryArtifactStore()
    writer = _RecordingWriter()
    source_documents = _MemorySourceDocuments(
        documents if documents is not None else (_document(),)
    )
    extraction_artifact = ProductionArtifact(
        production_run_id=run.id,
        subject_id=snapshot.subject_id,
        stage=ProductionArtifactStage.EXTRACTION,
        version=1,
        input_hash="e" * 64,
        canonical_blob_id=store.put(production_extraction_to_json(extraction)),
    )
    synthesis_artifact = ProductionArtifact(
        production_run_id=run.id,
        subject_id=snapshot.subject_id,
        stage=ProductionArtifactStage.SYNTHESIS,
        version=1,
        input_hash="e" * 64,
        canonical_blob_id=store.put(production_synthesis_to_json(synthesis)),
    )
    workspace = SimpleNamespace(
        subject_id=snapshot.subject_id,
        run=run,
        artifacts=(synthesis_artifact,),
        snapshots=_MemoryWorkspaceSnapshotRepository(),
    )
    service = ProductionEditorialEnrichmentService(
        uow_factory=lambda: _Uow(source_documents, collections, workspace=workspace),  # type: ignore[arg-type,return-value]
        artifact_store=store,  # type: ignore[arg-type]
        model_gateway=gateway,  # type: ignore[arg-type]
        editorial_enrichment_service=writer,  # type: ignore[arg-type]
        artifact_reuse=reuse,  # type: ignore[arg-type]
        media_asset_store=_MemoryMediaAssetStore(),  # type: ignore[arg-type]
        diagram_compiler=_MemoryDiagramCompiler(),  # type: ignore[arg-type]
    )

    return SimpleNamespace(
        service=service,
        store=store,
        writer=writer,
        gateway=gateway,
        run=run,
        snapshot=snapshot,
        workspace=workspace,
        extraction=extraction,
        synthesis=synthesis,
        extraction_artifact=extraction_artifact,
        synthesis_artifact=synthesis_artifact,
    )


async def _execute(world: SimpleNamespace) -> ProductionEditorialEnrichmentExecution:
    service: ProductionEditorialEnrichmentService = world.service
    return await service.execute(
        world.run, world.snapshot, world.extraction_artifact, world.synthesis_artifact
    )


@pytest.mark.asyncio
async def test_bluemoon_archived_chain_is_catalogued_selected_and_published_from_same_blob(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chain_caption = "Chaîne d'exploitation BlueMoon, du leurre aux charges post-exploitation."
    article_wire = "\n\n".join(
        (
            _figure_wire(caption=chain_caption),
            "TABLE MINIMUM NOT MET\n"
            "REASON: Les preuves de ce cas de test ne décrivent qu'une seule question tabulaire.\n"
            "END TABLE MINIMUM NOT MET",
            "DIAGRAM OMITTED\n"
            "REASON: Le cas de test ne fournit pas trois étapes ou relations documentées.\n"
            "END DIAGRAM OMITTED",
        )
    )
    world = _world(_RecordingGateway(lambda request: _succeeded_text(request, article_wire)))
    world.service._source_media_archive_enabled = False
    article_source = world.extraction.sources[0]
    image_url = "https://cdn.example.test/bluemoon-exploitation-chain.png"
    article_bytes = (
        "<article><h2>BlueMoon exploitation chain</h2>"
        "<p>The lure launches the loader.</p><figure>"
        f'<img src="{image_url}" alt="BlueMoon exploitation chain">'
        "<figcaption>From lure to post-exploitation payloads.</figcaption>"
        "</figure><p>The loader deploys the final payload.</p></article>"
    ).encode()
    archived_source = ArchivedFigureSource(
        source_document_id=article_source.source_document_id,
        source_url=article_source.canonical_url,
        mime_type="text/html",
        blob_id=UUID(int=602),
        sha256=hashlib.sha256(article_bytes).hexdigest(),
        byte_size=len(article_bytes),
        content=article_bytes,
    )
    archived_asset = ArchivedFigureAsset(
        source_document_id=article_source.source_document_id,
        source_url=image_url,
        blob_id=UUID(int=601),
        sha256="f" * 64,
        mime_type="image/png",
        byte_size=4096,
        width=640,
        height=400,
    )
    inventory = SourceFigureInventory().inventory((archived_source,), (archived_asset,))

    inventory_load_arguments: dict[str, object] = {}

    async def load_inventory(**kwargs: object) -> SourceFigureInventoryResult:
        inventory_load_arguments.update(kwargs)
        return inventory

    monkeypatch.setattr(
        enrichment_module,
        "load_archived_source_figure_inventory",
        load_inventory,
    )

    async def no_ingest(_inventory: SourceFigureInventoryResult) -> None:
        return None

    monkeypatch.setattr(world.service, "_ingest_source_figures", no_ingest)

    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
    request = world.gateway.calls[0][0]
    assert "F001" in request.text
    assert request.web_search is False
    assert "BlueMoon exploitation chain" in request.text
    assert image_url not in request.text
    assert str(world.extraction.sources[0].source_document_id) not in request.text
    assert inventory_load_arguments.get("source_media_repository") is not None
    assert inventory_load_arguments.get("media_archiver") is None
    assert result.source_figure_count == 1
    enrichment = world.writer.calls[0]["enrichment"]
    assert len(enrichment.source_figures) == 1  # type: ignore[attr-defined]
    assert enrichment.source_figures[0].inclusion_status.value == "included"  # type: ignore[attr-defined]
    assert enrichment.source_figures[0].resolved_figure.sha256 == "f" * 64  # type: ignore[attr-defined]
    assert enrichment.source_figures[0].resolved_figure.blob_id == UUID(int=601)  # type: ignore[attr-defined]
    metadata = world.writer.calls[0]["metadata_extra"]
    assert metadata["source_figure_provenance_version"] == (
        "source-figure-provenance-v3-inventory-summary"
    )  # type: ignore[index]
    inventory_diagnostics = metadata["source_figure_inventory_diagnostics"]  # type: ignore[index]
    assert inventory_diagnostics["counts"]["accepted"] == 1  # type: ignore[index]
    assert inventory_diagnostics["selected_source_figure_handles"] == ["F001"]  # type: ignore[index]
    diagnostics = metadata["source_figure_provenance_diagnostics"]  # type: ignore[index]
    stages = [item["stage"] for item in diagnostics]  # type: ignore[union-attr]
    assert stages == ["discovered", "archived", "catalogued", "selected"]
    selected = diagnostics[-1]  # type: ignore[index]
    assert selected["blob_id"] == str(UUID(int=601))
    assert selected["sha256"] == "f" * 64
    assert "image_bytes" not in json.dumps(diagnostics)


@pytest.mark.parametrize("collection_failure", [False, True])
@pytest.mark.asyncio
async def test_enabled_pipeline_archives_source_images_once_and_keeps_image_failures_local(
    collection_failure: bool,
) -> None:
    image_url = "https://cdn.example.test/bluemoon-exploitation-chain.png"
    figure_wire = "\n\n".join(
        (
            _figure_wire(caption="BlueMoon exploitation chain"),
            "TABLE MINIMUM NOT MET\n"
            "REASON: The fixture contains one source figure and no tabular evidence.\n"
            "END TABLE MINIMUM NOT MET",
            "DIAGRAM OMITTED\n"
            "REASON: The fixture contains no evidence for a production diagram.\n"
            "END DIAGRAM OMITTED",
        )
    )
    gateway = _RecordingGateway(
        lambda request: _succeeded_text(
            request,
            _empty_article_wire() if collection_failure else figure_wire,
        )
    )
    world = _world(gateway)
    article_source = world.extraction.sources[0]
    article_bytes = (
        "<article><h2>BlueMoon exploitation chain</h2>"
        "<p>The lure launches the loader.</p><figure>"
        f'<img src="{image_url}" alt="BlueMoon exploitation chain">'
        "<figcaption>From lure to post-exploitation payloads.</figcaption>"
        "</figure><p>The loader deploys the final payload.</p></article>"
    ).encode()
    source_blob_id = UUID(int=8801)
    image_blob_id = UUID(int=8802)
    image_bytes = b"synthetic archived figure bytes"
    image_sha256 = hashlib.sha256(image_bytes).hexdigest()
    source_document = replace(
        _document(),
        blob_id=source_blob_id,
        detected_mime_type="text/html",
        final_url=article_source.canonical_url,
    )
    source_documents = _MemorySourceDocuments((source_document,))
    world.store.payloads[source_blob_id] = article_bytes
    world.store.payloads[image_blob_id] = image_bytes

    class _SourceBlobRepository:
        async def get(self, blob_id: UUID) -> BlobRecord | None:
            if blob_id == image_blob_id:
                return BlobRecord(
                    id=image_blob_id,
                    descriptor=BlobDescriptor(
                        sha256=image_sha256,
                        size=len(image_bytes),
                        mime_type="image/png",
                        logical_bucket="test",
                    ),
                )
            if blob_id != source_blob_id:
                return None
            return BlobRecord(
                id=source_blob_id,
                descriptor=BlobDescriptor(
                    sha256=hashlib.sha256(article_bytes).hexdigest(),
                    size=len(article_bytes),
                    mime_type="text/html",
                    logical_bucket="test",
                ),
            )

    class _MediaUow(_Uow):
        def __init__(self) -> None:
            super().__init__(source_documents, workspace=world.workspace)
            self.blobs = _SourceBlobRepository()

    world.service._uow_factory = lambda: _MediaUow()  # type: ignore[assignment]
    world.service._source_media_archive_enabled = True

    class _IdempotentArchiver:
        policy_sha256 = "b" * 64

        def __init__(self) -> None:
            self.collect_calls = 0
            self.image_fetches = 0
            self.record: SourceMediaRecord | None = None

        async def collect(
            self,
            subject_id: UUID,
            sources: tuple[ArchivedFigureSource, ...],
            *,
            cancellation_check: Callable[[], Any] | None = None,
        ) -> tuple[SourceMediaRecord, ...]:
            self.collect_calls += 1
            if cancellation_check is not None:
                await cancellation_check()
            if self.record is None:
                self.image_fetches += 1
                (observation,) = extract_source_media_observations(sources)
                if collection_failure:
                    self.record = SourceMediaRecord(
                        subject_id=subject_id,
                        source_document_id=observation.source_document_id,
                        policy_version="source-media-collection-v4",
                        policy_sha256=self.policy_sha256,
                        status=SourceMediaStatus.COLLECTION_FAILED,
                        reason_code=SourceMediaReasonCode.COLLECTION_UNAVAILABLE,
                        dom_locator=observation.dom_locator,
                        requested_url=observation.requested_url,
                    )
                else:
                    self.record = SourceMediaRecord(
                        subject_id=subject_id,
                        source_document_id=observation.source_document_id,
                        policy_version="source-media-collection-v4",
                        policy_sha256=self.policy_sha256,
                        status=SourceMediaStatus.ACCEPTED_FOR_REVIEW,
                        reason_code=SourceMediaReasonCode.ELIGIBLE_FOR_REVIEW,
                        blob_id=image_blob_id,
                        sha256=image_sha256,
                        mime_type="image/png",
                        width=640,
                        height=400,
                        byte_size=len(image_bytes),
                        dom_locator=observation.dom_locator,
                        requested_url=observation.requested_url,
                        final_url=image_url,
                    )
            return (self.record,)

    archiver = _IdempotentArchiver()
    world.service._source_media_archiver = archiver  # type: ignore[assignment]

    async def no_ingest(_inventory: SourceFigureInventoryResult) -> None:
        return None

    world.service._ingest_source_figures = no_ingest  # type: ignore[method-assign]
    cancellation_checks = 0

    async def check_cancelled() -> None:
        nonlocal cancellation_checks
        cancellation_checks += 1

    first = await world.service.execute(
        world.run,
        world.snapshot,
        world.extraction_artifact,
        world.synthesis_artifact,
        cancellation_check=check_cancelled,
    )
    second = await world.service.execute(
        world.run,
        world.snapshot,
        world.extraction_artifact,
        world.synthesis_artifact,
        cancellation_check=check_cancelled,
    )

    assert first.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
    assert second.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
    assert archiver.collect_calls == 2
    assert archiver.image_fetches == 1
    assert cancellation_checks == 4
    if collection_failure:
        assert first.source_figure_count == 0
    else:
        assert first.source_figure_count == 1
        assert world.writer.calls[0]["enrichment"].source_figures[0].inclusion_status.value == (
            "included"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("tamper", ["none", "candidate_sha", "stored_bytes"])
async def test_source_figure_inventory_verifies_candidate_archive_bytes_without_collection(
    tamper: str,
) -> None:
    world = _world(
        _RecordingGateway(lambda request: _succeeded_text(request, _empty_article_wire()))
    )
    source_blob_id = UUID(int=8101)
    image_blob_id = UUID(int=8102)
    image_url = "https://cdn.example.test/archived-diagram.png"
    source_url = world.extraction.sources[0].canonical_url
    source_bytes = (
        f'<article><p>Payload execution sequence.</p><img src="{image_url}" '
        'alt="Payload sequence"></article>'
    ).encode()
    image_bytes = b"already archived image bytes"
    source_document = replace(
        _document(),
        blob_id=source_blob_id,
        detected_mime_type="text/html",
        final_url=source_url,
    )

    class _ReadOnlyBlobs:
        async def get(self, blob_id: UUID) -> BlobRecord | None:
            contents = source_bytes if blob_id == source_blob_id else image_bytes
            mime = "text/html" if blob_id == source_blob_id else "image/png"
            return BlobRecord(
                id=blob_id,
                descriptor=BlobDescriptor(
                    sha256=hashlib.sha256(contents).hexdigest(),
                    size=len(contents),
                    mime_type=mime,
                    logical_bucket="test",
                ),
            )

    archive_store = _MemoryArtifactStore()
    archive_store.payloads[source_blob_id] = source_bytes
    archive_store.payloads[image_blob_id] = image_bytes
    if tamper == "stored_bytes":
        archive_store.payloads[image_blob_id] = b"different bytes at the archived blob id"
    candidate_sha256 = (
        "b" * 64
        if tamper == "candidate_sha"
        else hashlib.sha256(image_bytes).hexdigest()
    )

    class _NoCollectionArchive:
        policy_sha256 = "a" * 64

        async def collect(self, *_args: object, **_kwargs: object) -> tuple[object, ...]:
            raise AssertionError("production enrichment must not collect or download media")

    media_candidates = _MemorySourceMediaCandidates(
        (
            SourceMediaRecord(
                subject_id=world.snapshot.subject_id,
                source_document_id=world.extraction.sources[0].source_document_id,
                policy_version="source-media-v1",
                policy_sha256="a" * 64,
                status=SourceMediaStatus.ACCEPTED_FOR_REVIEW,
                reason_code=SourceMediaReasonCode.ELIGIBLE_FOR_REVIEW,
                blob_id=image_blob_id,
                sha256=candidate_sha256,
                mime_type="image/png",
                width=640,
                height=400,
                byte_size=len(image_bytes),
                requested_url=image_url,
            ),
        )
    )
    inventory = await load_archived_source_figure_inventory(
        subject_id=world.snapshot.subject_id,
        extraction_sources=world.extraction.sources,
        source_document_repository=_MemorySourceDocuments((source_document,)),
        blob_repository=_ReadOnlyBlobs(),  # type: ignore[arg-type]
        artifact_store=archive_store,  # type: ignore[arg-type]
        source_media_repository=media_candidates,  # type: ignore[arg-type]
        media_policy_sha256="a" * 64,
        media_archiver=_NoCollectionArchive(),  # type: ignore[arg-type]
    )

    if tamper == "none":
        assert len(inventory.accepted) == 1
        assert inventory.accepted[0].blob_id == image_blob_id
    else:
        assert inventory.accepted == ()
        assert inventory.figures[0].decision is SourceFigureDecision.PENDING
        assert inventory.figures[0].decision_reason in {
            "image_bytes_not_in_blob_store",
            "image_not_in_local_archive",
        }
    assert media_candidates.calls == [(world.snapshot.subject_id, "a" * 64)]


@pytest.mark.asyncio
async def test_service_drafts_once_statelessly_and_stores_model_provenance() -> None:
    world = _world(_RecordingGateway(lambda request: _succeeded(request, _proposal("E001"))))

    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
    assert (result.model_calls, result.table_count, result.diagram_count) == (2, 1, 1)
    assert (
        sum(
            request.prompt_template_id == "production-editorial-enrichment"
            for request, _schema in world.gateway.calls
        )
        == 1
    )
    assert result.source_figure_count == 0
    request, schema = world.gateway.calls[0]
    assert schema is None
    assert request.routing_hint is ModelRoutingHint.EDITORIAL_ENRICHMENT
    assert (
        request.run_id
        == result.model_run_id
        == editorial_enrichment_model_run_id(
            world.run, request.metadata["editorial_enrichment_invocation_hash"]
        )
    )
    stored = world.writer.calls[0]
    assert stored["raw_result"] == _registered_anchor_model_response(
        request, _proposal_to_wire(_proposal("E001"))
    )
    assert stored["model_run_id"] == result.model_run_id
    assert stored["input_hash"] == result.input_hash
    enrichment = stored["enrichment"]
    assert enrichment.source_figures == ()  # type: ignore[attr-defined]
    assert enrichment.diagrams[0].compiled_asset_id is not None  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_failed_diagram_is_reviewed_while_valid_sibling_and_artifact_are_stored() -> None:
    proposal = _proposal("E001")
    sibling_purpose = proposal.diagrams[0].purpose.model_copy(
        update={"question": "Which second documented action follows the initial step?"}
    )
    sibling = proposal.diagrams[0].model_copy(
        update={"key": "sibling_chain", "purpose": sibling_purpose}
    )
    proposal = proposal.model_copy(update={"diagrams": (proposal.diagrams[0], sibling)})
    world = _world(_RecordingGateway(lambda request: _succeeded(request, proposal)))
    successful_compiler = _MemoryDiagramCompiler()

    class Compiler:
        async def compile(self, diagram: object) -> CompiledDiagram:
            if diagram.key == "infection_chain":  # type: ignore[attr-defined]
                raise DiagramCompilerProcessError("D2 rejected this diagram")
            return await successful_compiler.compile(diagram)

    world.service._diagram_compiler = Compiler()

    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
    assert result.diagram_count == 1
    assert len(world.writer.calls) == 1
    stored = world.writer.calls[0]["enrichment"]
    assert [item.key for item in stored.diagrams] == ["sibling_chain"]  # type: ignore[attr-defined]
    assert len(stored.tables) == 1  # type: ignore[attr-defined]
    assert (
        "editorial_enrichment_diagram_render_failed:infection_chain:"
        "diagram_compiler_process_failure"
    ) in stored.warnings  # type: ignore[attr-defined]
    assert result.details is not None
    assert result.details["diagram_rejections"] == [
        {
            "diagram_key": "infection_chain",
            "reason_code": "editorial_enrichment_diagram_render_failed",
            "compiler_error_code": "diagram_compiler_process_failure",
        }
    ]


@pytest.mark.asyncio
async def test_all_failed_diagrams_degrade_to_stored_tables_with_review_rejections() -> None:
    proposal = _proposal("E001")
    sibling_purpose = proposal.diagrams[0].purpose.model_copy(
        update={"question": "Which second documented action follows the initial step?"}
    )
    sibling = proposal.diagrams[0].model_copy(
        update={"key": "sibling_chain", "purpose": sibling_purpose}
    )
    proposal = proposal.model_copy(update={"diagrams": (proposal.diagrams[0], sibling)})
    world = _world(_RecordingGateway(lambda request: _succeeded(request, proposal)))

    class Compiler:
        async def compile(self, diagram: object) -> CompiledDiagram:
            raise DiagramCompilerProcessError(
                f"D2 rejected {diagram.key}"  # type: ignore[attr-defined]
            )

    world.service._diagram_compiler = Compiler()

    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
    assert result.diagram_count == 0
    assert len(world.writer.calls) == 1
    stored = world.writer.calls[0]["enrichment"]
    assert stored.diagrams == ()  # type: ignore[attr-defined]
    assert len(stored.tables) == 1  # type: ignore[attr-defined]
    assert len(result.details["diagram_rejections"]) == 2  # type: ignore[index]


@pytest.mark.asyncio
async def test_empty_model_decision_is_a_valid_stored_enrichment() -> None:
    world = _world(
        _RecordingGateway(lambda request: _succeeded_text(request, _empty_article_wire()))
    )

    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
    assert (result.table_count, result.diagram_count, result.model_calls) == (0, 0, 2)
    assert (
        sum(
            request.prompt_template_id == "production-editorial-enrichment"
            for request, _schema in world.gateway.calls
        )
        == 1
    )
    assert len(world.writer.calls) == 1


@pytest.mark.asyncio
async def test_article_minima_without_nonproduction_reason_require_review() -> None:
    world = _world(
        _RecordingGateway(lambda request: _succeeded_text(request, "NO USEFUL ENRICHMENT"))
    )

    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.NEEDS_REVIEW
    assert result.error_code == EditorialEnrichmentStageErrorCode.OUTPUT_INVALID.value
    assert len(world.writer.calls) == 0
    assert result.details is not None
    assert result.details["article_enrichment_minimum_diagnostics"][
        "missing_nonproduction_reasons"
    ] == ["tables", "diagrams"]


@pytest.mark.asyncio
async def test_rejecting_every_quality_block_can_store_an_empty_success() -> None:
    anchor = "ExampleRAT downloads the payload and starts execution."
    wire_payload = {"value": ""}

    def respond(request: ModelRequest) -> ModelExecution:
        if request.prompt_template_id == "production-editorial-enrichment-repair":
            return _succeeded_text(request, _empty_article_wire())
        return _succeeded_text(request, wire_payload["value"])

    world = _world(_RecordingGateway(respond))
    existing_fact = world.extraction.sources[0].facts[0]
    anchor_fact = ExtractionFactV1(
        category="infection_chain",
        value=anchor,
        attack_id=None,
        context=anchor,
        evidence_quote=anchor,
        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
        source_document_ids=(_DOCUMENT_ID,),
    )
    indicators = (
        _confirmed_ioc("203.0.113.5", "C2 endpoint 203.0.113.5"),
        _confirmed_ioc("198.51.100.7", "Update server 198.51.100.7"),
    )
    extraction = _extraction(
        subject_id=world.snapshot.subject_id,
        input_hash=world.snapshot.input_hash,
        sources=(_source(facts=(existing_fact, anchor_fact), indicators=indicators),),
    )
    synthesis = _synthesis_with_anchor(extraction, anchor)
    world.extraction = extraction
    world.synthesis = synthesis
    world.extraction_artifact = replace(
        world.extraction_artifact,
        canonical_blob_id=world.store.put(production_extraction_to_json(extraction)),
    )
    world.synthesis_artifact = replace(
        world.synthesis_artifact,
        canonical_blob_id=world.store.put(production_synthesis_to_json(synthesis)),
    )
    world.workspace.artifacts = (world.synthesis_artifact,)

    evidence_pack = build_editorial_enrichment_evidence_pack(world.snapshot, extraction, synthesis)
    ioc_handles = {
        str(record["value"]): str(record["handle"])
        for record in evidence_pack.technical_evidence
        if record.get("kind") == EvidenceKind.INDICATOR.value
    }
    ioc_wire = _ioc_table_wire(
        (
            ("203.0.113[.]5", "IP", ioc_handles["203.0.113.5"]),
            ("198.51.100[.]7", "IP", ioc_handles["198.51.100.7"]),
        )
    )
    anchor_handle = next(
        str(record["handle"])
        for record in evidence_pack.narrative_evidence
        if record.get("value") == anchor
    )
    trivial_diagram = _diagram_wire_for_quality(
        (
            ("malware", "ExampleRAT", "unknown"),
            ("payload", "Payload", "unknown"),
            ("execution", "Execution", "unknown"),
        ),
        (("malware", "payload", "downloads"), ("payload", "execution", "starts")),
        evidence_handle=anchor_handle,
    )

    wire_payload["value"] = f"{ioc_wire}\n\n{trivial_diagram}"
    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
    assert result.error_code is None
    assert (result.table_count, result.diagram_count, result.source_figure_count) == (0, 0, 0)
    assert len(world.writer.calls) == 1
    stored = world.writer.calls[0]["enrichment"]
    assert stored.tables == stored.diagrams == ()  # type: ignore[attr-defined]
    metadata = world.writer.calls[0]["metadata_extra"]
    wire_details = metadata["editorial_enrichment_wire_details"]  # type: ignore[index]
    rejection_codes = {item["reason_code"] for item in wire_details["final_rejections"]}
    assert rejection_codes == {
        "editorial_enrichment_table_ioc_republication",
        "editorial_enrichment_diagram_trivial",
    }
    request_ids = [request.prompt_template_id for request, _schema in world.gateway.calls]
    assert request_ids.count("production-editorial-enrichment-repair") == 1
    assert request_ids.count("production-editorial-enrichment") == 1
    assert set(request_ids) <= {
        "production-editorial-enrichment",
        "production-editorial-enrichment-repair",
        "production-semantic-annotation",
    }


@pytest.mark.asyncio
async def test_resource_need_is_persisted_and_search_stays_off_by_default() -> None:
    needs_wire = (
        "NEEDS N001\nKIND: MEDIA\n"
        "REASON: No relevant execution figure is archived.\n"
        "QUERY_HINT: Example incident ExampleRAT execution diagram\nEND NEEDS\n\n"
        "TABLE MINIMUM NOT MET\nREASON: No two distinct table questions are documented.\n"
        "END TABLE MINIMUM NOT MET\nDIAGRAM OMITTED\n"
        "REASON: No three-step sequence or relation is documented.\nEND DIAGRAM OMITTED"
    )
    world = _world(_RecordingGateway(lambda request: _succeeded_text(request, needs_wire)))
    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
    assert world.service._resource_search_enabled is False
    request_ids = [request.prompt_template_id for request, _schema in world.gateway.calls]
    assert request_ids.count("production-editorial-enrichment") == 1
    assert request_ids.count("production-semantic-annotation") == 1
    assert "production-editorial-resource-proposal" not in request_ids
    enrichment = world.writer.calls[0]["enrichment"]
    assert len(enrichment.resource_needs) == 1  # type: ignore[attr-defined]
    assert enrichment.resource_needs[0].kind.value == "MEDIA"  # type: ignore[attr-defined]
    assert enrichment.resource_proposals == ()  # type: ignore[attr-defined]
    assert result.details["resource_proposal_search"]["status"] == (  # type: ignore[index]
        "disabled_by_configuration"
    )


@pytest.mark.asyncio
async def test_resource_search_opt_in_uses_separate_call_and_persists_proposals_only() -> None:
    needs_wire = (
        "NEEDS N001\nKIND: TECHNICAL_ANALYSIS\n"
        "REASON: A protocol field explanation is missing.\n"
        "QUERY_HINT: Example incident protocol field analysis\nEND NEEDS\n\n"
        "TABLE MINIMUM NOT MET\nREASON: No two distinct table questions are documented.\n"
        "END TABLE MINIMUM NOT MET\nDIAGRAM OMITTED\n"
        "REASON: No three-step sequence or relation is documented.\nEND DIAGRAM OMITTED"
    )
    resource_wire = (
        "RESOURCE R001\nNEED: N001\nURL: https://vendor.example/report\n"
        "JUSTIFICATION: The page may explain the named protocol field.\nEND RESOURCE"
    )

    def respond(request: ModelRequest) -> ModelExecution:
        return _succeeded_text(request, resource_wire if request.web_search else needs_wire)

    world = _world(_RecordingGateway(respond))
    world.service._resource_search_enabled = True

    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
    assert result.model_calls == 3
    assert [request.web_search for request, _schema in world.gateway.calls] == [
        False,
        True,
        False,
    ]
    assert all(request.conversation is None for request, _schema in world.gateway.calls)
    enrichment = world.writer.calls[0]["enrichment"]
    assert len(enrichment.resource_needs) == 1  # type: ignore[attr-defined]
    assert len(enrichment.resource_proposals) == 1  # type: ignore[attr-defined]
    candidate = enrichment.resource_proposals[0]  # type: ignore[attr-defined]
    assert candidate.url == "https://vendor.example/report"
    assert candidate.source_model_run_id == world.gateway.calls[1][0].run_id
    assert enrichment.source_figures == ()  # type: ignore[attr-defined]
    assert result.details["resource_proposals"][0]["url"] == candidate.url  # type: ignore[index]
    assert world.gateway.diagnostics[-1]["parser_stage"] == "editorial_resource_proposals"


@pytest.mark.asyncio
async def test_brief_resource_search_stays_disabled_even_when_configuration_enables_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    needs_wire = (
        "NEEDS N001\nKIND: MEDIA\n"
        "REASON: No relevant execution figure is archived.\n"
        "QUERY_HINT: Example incident execution diagram\nEND NEEDS"
    )
    world = _world(_RecordingGateway(lambda request: _succeeded_text(request, needs_wire)))
    lineage_writer = _LineageCheckingWriter()
    world.writer = lineage_writer
    world.service._editorial_enrichment_service = lineage_writer

    async def brief_route(**_kwargs: object):
        return SimpleNamespace(publication_kind=PublicationKind.BRIEF)

    monkeypatch.setattr(enrichment_module, "get_adopted_production_routing_decision", brief_route)
    world.service._resource_search_enabled = True

    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
    assert result.model_calls == 2
    request_ids = [request.prompt_template_id for request, _schema in world.gateway.calls]
    assert request_ids.count("production-editorial-enrichment") == 1
    assert request_ids.count("production-semantic-annotation") == 1
    assert all(request.web_search is False for request, _schema in world.gateway.calls)
    assert result.details["resource_proposal_search"]["status"] == "disabled_for_brief"
    assert lineage_writer.calls[0]["resource_search_enabled"] is False
    enrichment = world.writer.calls[0]["enrichment"]
    assert enrichment.resource_needs  # type: ignore[attr-defined]
    assert enrichment.resource_proposals == ()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_brief_access_policy_denial_makes_no_model_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _world(
        _RecordingGateway(lambda request: _succeeded_text(request, "NO USEFUL ENRICHMENT")),
        documents=(replace(_document(), external_llm_allowed=False),),
    )

    async def brief_route(**_kwargs: object):
        return SimpleNamespace(publication_kind=PublicationKind.BRIEF)

    monkeypatch.setattr(enrichment_module, "get_adopted_production_routing_decision", brief_route)

    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.NEEDS_REVIEW
    assert result.error_code == EditorialEnrichmentStageErrorCode.POLICY_BLOCKED
    assert result.model_calls == 0
    assert world.gateway.calls == []


@pytest.mark.asyncio
async def test_document_access_policy_blocks_enrichment_before_gateway() -> None:
    needs_wire = (
        "NEEDS N001\nKIND: MEDIA\nREASON: Missing figure.\n"
        "QUERY_HINT: Example incident source media\nEND NEEDS"
    )
    world = _world(
        _RecordingGateway(lambda request: _succeeded_text(request, needs_wire)),
        documents=(replace(_document(), external_llm_allowed=False),),
    )
    world.service._resource_search_enabled = True

    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.NEEDS_REVIEW
    assert result.error_code == EditorialEnrichmentStageErrorCode.POLICY_BLOCKED
    assert result.model_calls == 0
    assert world.gateway.calls == []


@pytest.mark.asyncio
async def test_collection_access_policy_blocks_enrichment_before_gateway() -> None:
    collection = SourceCollection(
        subject_id=_SUBJECT_ID,
        edition_id=uuid4(),
        requested_url="https://restricted.example/report",
        proposed_role=SourceRole.PRIMARY,
        external_llm_allowed=False,
    )
    document = replace(_document(), source_collection_id=collection.id)
    gateway = _RecordingGateway(lambda request: _succeeded(request, None))
    world = _world(gateway, documents=(document,), collections=(collection,))

    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.NEEDS_REVIEW
    assert result.error_code == EditorialEnrichmentStageErrorCode.POLICY_BLOCKED
    assert result.model_calls == 0
    assert world.gateway.calls == []


@pytest.mark.asyncio
async def test_dirty_text_blocks_keep_valid_items_and_report_local_rejections() -> None:
    wire = _proposal_to_wire(_proposal("E001"))
    wire = wire.replace(
        "END TABLE",
        "ROW R_BAD\nCELL: malformed row\nEVIDENCE: E001\nEND ROW\nEND TABLE",
        1,
    )
    wire = wire.replace(
        "END DIAGRAM",
        "GROUP G_VALID\nID: stage\nLABEL: Execution stage\nNODES: malware, execution\n"
        "END GROUP\nRELATION L_UNKNOWN\nFROM: malware\nTO: missing\n"
        "RELATION_TYPE: factual\nLABEL: leads to\n"
        "EVIDENCE: E001\nEND RELATION\nEND DIAGRAM",
        1,
    )
    wire = wire.replace("CELL: ExampleRAT", 'CELL: "ExampleRAT"', 1)
    wire = wire.replace("EVIDENCE: E001", "EVIDENCE: E001【cite:turn2】", 1)
    polluted = (
        f"```text\n{wire}\nDIAGRAM OMITTED\n"
        "REASON: The malformed diagram relationships are not retained.\n"
        "END DIAGRAM OMITTED\n```"
    )
    world = _world(
        _RecordingGateway(
            lambda request: replace(
                _succeeded(request, _proposal("E001")),
                output_text=_registered_anchor_model_response(request, polluted),
            )
        )
    )

    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
    assert result.table_count == 1
    assert result.diagram_count == 0
    assert result.details is not None
    rejections = result.details["rejections"]
    assert {item["reason_code"] for item in rejections} == {
        "editorial_enrichment_table_row_column_count_mismatch",
        "editorial_enrichment_diagram_relation_unknown_node",
        "editorial_enrichment_diagram_rejected_after_invalid_relations",
    }
    enrichment = world.writer.calls[0]["enrichment"]
    assert len(enrichment.tables[0].rows) == 2  # type: ignore[attr-defined]
    assert enrichment.tables[0].rows[0].cells[0] == '"ExampleRAT"'  # type: ignore[attr-defined]
    assert enrichment.diagrams == ()  # type: ignore[attr-defined]
    assert enrichment.tables[0].placement.kind is EnrichmentPlacementKind.AFTER_PARAGRAPH  # type: ignore[attr-defined]
    assert enrichment.tables[0].placement.anchor_block_id is not None  # type: ignore[attr-defined]
    assert world.writer.calls[0]["raw_result"] == _registered_anchor_model_response(
        world.gateway.calls[0][0], polluted
    )
    run = world.gateway.runs[result.model_run_id]
    assert "bridge_ui_markers_removed" in run.transformations
    assert "markdown_fences_removed" in run.transformations
    assert {item["code"] for item in run.validation_errors} == {
        "editorial_enrichment_table_row_column_count_mismatch",
        "editorial_enrichment_diagram_relation_unknown_node",
        "editorial_enrichment_diagram_rejected_after_invalid_relations",
    }


@pytest.mark.asyncio
async def test_unintelligible_nonempty_response_needs_review() -> None:
    world = _world(_RecordingGateway(lambda request: _succeeded(request, None)))

    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.NEEDS_REVIEW
    assert result.error_code == EditorialEnrichmentStageErrorCode.OUTPUT_INVALID.value
    assert result.details is not None
    assert result.details["wire_error_code"] == "editorial_enrichment_unintelligible_response"
    assert any(
        warning.startswith("editorial_enrichment_output_invalid:")
        for warning in result.details["warnings"]
    )
    assert result.model_calls == 1
    assert world.writer.calls == []


@pytest.mark.asyncio
async def test_parser_version_bump_reparses_archived_output_without_new_enrichment_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _world(_RecordingGateway(lambda request: _succeeded(request, _proposal("E001"))))
    first = await _execute(world)
    first_enrichment = world.writer.calls[0]["enrichment"]
    original_identity = world.gateway.runs[first.model_run_id].normalization_version
    original_normalized_sha256 = world.gateway.runs[first.model_run_id].normalized_output_sha256
    enrichment_run_ids_after_first = tuple(
        request.run_id
        for request, _schema in world.gateway.calls
        if request.prompt_template_id == "production-editorial-enrichment"
    )

    monkeypatch.setattr(
        enrichment_module,
        "EDITORIAL_ENRICHMENT_WIRE_PARSER_VERSION",
        "editorial-enrichment-wire-v2",
    )
    second = await _execute(world)

    assert first.status is second.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
    assert second.model_calls == 0
    assert len(enrichment_run_ids_after_first) == 1
    assert (
        tuple(
            request.run_id
            for request, _schema in world.gateway.calls
            if request.prompt_template_id == "production-editorial-enrichment"
        )
        == enrichment_run_ids_after_first
    )
    assert second.model_run_id == first.model_run_id
    assert second.input_hash != first.input_hash
    reparsed = world.writer.calls[1]["enrichment"]
    assert reparsed.tables == first_enrichment.tables  # type: ignore[attr-defined]
    assert tuple(
        replace(item, compiled_asset_id=None)
        for item in reparsed.diagrams  # type: ignore[attr-defined]
    ) == tuple(
        replace(item, compiled_asset_id=None)
        for item in first_enrichment.diagrams  # type: ignore[attr-defined]
    )
    assert world.gateway.runs[second.model_run_id].normalization_version != original_identity
    assert (
        world.gateway.runs[second.model_run_id].normalized_output_sha256
        == original_normalized_sha256
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("version_name", "version_value"),
    (
        ("EDITORIAL_ENRICHMENT_PROMPT_VERSION", "editorial-enrichment-text-blocks-v9-test"),
        (
            "EDITORIAL_ENRICHMENT_PROPOSAL_CONTRACT_VERSION",
            "editorial-enrichment-block-contract-v6-test",
        ),
    ),
)
async def test_prompt_or_contract_version_bump_uses_a_new_model_invocation(
    monkeypatch: pytest.MonkeyPatch, version_name: str, version_value: str
) -> None:
    world = _world(_RecordingGateway(lambda request: _succeeded(request, _proposal("E001"))))
    first = await _execute(world)
    first_enrichment_run_ids = tuple(
        request.run_id
        for request, _schema in world.gateway.calls
        if request.prompt_template_id == "production-editorial-enrichment"
    )
    monkeypatch.setattr(enrichment_module, version_name, version_value)

    second = await _execute(world)

    assert second.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
    enrichment_run_ids = tuple(
        request.run_id
        for request, _schema in world.gateway.calls
        if request.prompt_template_id == "production-editorial-enrichment"
    )
    assert len(first_enrichment_run_ids) == 1
    assert len(enrichment_run_ids) == 2
    assert enrichment_run_ids[0] == first_enrichment_run_ids[0]
    assert second.model_calls == 1
    assert second.input_hash != first.input_hash
    assert second.model_run_id != first.model_run_id


def test_enrichment_policy_version_changes_artifact_input_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extraction = _extraction()
    synthesis = _synthesis(extraction)
    common = {
        "extraction": extraction,
        "synthesis": synthesis,
        "evidence_pack_hash": "1" * 64,
        "access_policy_hash": "2" * 64,
    }
    original = compute_editorial_enrichment_input_hash(**common)

    monkeypatch.setattr(
        enrichment_module,
        "EDITORIAL_ENRICHMENT_POLICY_VERSION",
        "editorial-enrichment-v12-test",
    )

    assert compute_editorial_enrichment_input_hash(**common) != original


@pytest.mark.asyncio
async def test_restart_resumes_from_verified_raw_output_with_identical_result() -> None:
    world = _world(_RecordingGateway(lambda request: _succeeded(request, _proposal("E001"))))
    first = await _execute(world)
    first_enrichment = world.writer.calls[0]["enrichment"]
    enrichment_run_ids_after_first = tuple(
        request.run_id
        for request, _schema in world.gateway.calls
        if request.prompt_template_id == "production-editorial-enrichment"
    )
    world.service = ProductionEditorialEnrichmentService(
        uow_factory=world.service._uow_factory,  # type: ignore[attr-defined,arg-type]
        artifact_store=world.store,  # type: ignore[arg-type]
        model_gateway=world.gateway,  # type: ignore[arg-type]
        editorial_enrichment_service=world.writer,  # type: ignore[arg-type]
        artifact_reuse=world.service._artifact_reuse,  # type: ignore[attr-defined,arg-type]
        media_asset_store=world.service._media_asset_store,  # type: ignore[attr-defined,arg-type]
        diagram_compiler=world.service._diagram_compiler,  # type: ignore[attr-defined,arg-type]
    )

    resumed = await _execute(world)

    assert resumed.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
    assert resumed.model_calls == 0
    assert (
        tuple(
            request.run_id
            for request, _schema in world.gateway.calls
            if request.prompt_template_id == "production-editorial-enrichment"
        )
        == enrichment_run_ids_after_first
    )
    assert resumed.model_run_id == first.model_run_id
    resumed_enrichment = world.writer.calls[1]["enrichment"]
    assert resumed_enrichment.tables == first_enrichment.tables  # type: ignore[attr-defined]
    assert tuple(
        replace(item, compiled_asset_id=None)
        for item in resumed_enrichment.diagrams  # type: ignore[attr-defined]
    ) == tuple(
        replace(item, compiled_asset_id=None)
        for item in first_enrichment.diagrams  # type: ignore[attr-defined]
    )
    assert world.writer.calls[1]["raw_result"] == world.writer.calls[0]["raw_result"]


@pytest.mark.asyncio
async def test_external_llm_disabled_needs_review_without_call_or_empty_artifact() -> None:
    world = _world(
        _RecordingGateway(lambda request: _succeeded(request, None)),
        documents=(_document(do_not_submit=True, external_llm_allowed=False),),
    )

    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.NEEDS_REVIEW
    assert result.error_code == EditorialEnrichmentStageErrorCode.POLICY_BLOCKED.value
    assert result.model_calls == 0
    assert world.gateway.calls == [] and world.writer.calls == []


@pytest.mark.asyncio
async def test_do_not_submit_does_not_block_editorial_model_call() -> None:
    world = _world(
        _RecordingGateway(lambda request: _succeeded(request, _proposal("E001"))),
        documents=(_document(do_not_submit=True),),
    )

    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
    assert result.model_calls > 0
    assert world.gateway.calls
    assert all(request.external_llm_allowed for request, _ in world.gateway.calls)


@pytest.mark.asyncio
async def test_missing_exact_source_metadata_blocks_before_drafting() -> None:
    world = _world(_RecordingGateway(lambda request: _succeeded(request, None)), documents=())

    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.BLOCKED
    assert result.error_code == EditorialEnrichmentStageErrorCode.ACCESS_POLICY_UNAVAILABLE.value
    assert world.gateway.calls == []


@pytest.mark.asyncio
async def test_mismatched_subject_inputs_block_without_model_call() -> None:
    world = _world(_RecordingGateway(lambda request: _succeeded(request, None)))
    other = _synthesis(_extraction(subject_id=uuid4(), input_hash=world.snapshot.input_hash))
    world.synthesis_artifact = replace(
        world.synthesis_artifact,
        canonical_blob_id=world.store.put(production_synthesis_to_json(other)),
    )

    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.BLOCKED
    assert result.error_code == EditorialEnrichmentStageErrorCode.INPUTS_MISMATCH.value
    assert result.model_calls == 0
    assert world.gateway.calls == []


@pytest.mark.asyncio
async def test_retryable_pre_submission_failure_propagates_without_artifact() -> None:
    world = _world(_RecordingGateway(_PreSubmissionFailure("bridge never reached")))

    with pytest.raises(_PreSubmissionFailure):
        await _execute(world)

    assert len(world.gateway.calls) == 1
    assert world.writer.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["raised", "returned"])
async def test_ambiguous_submission_uses_the_shared_reconciliation_state(outcome: str) -> None:
    reconciliation_run_id = uuid4()
    responder: Callable[[ModelRequest], ModelExecution] | Exception
    if outcome == "raised":
        responder = ModelSubmissionReconciliationRequiredError(
            details={"bridge_reason": "active_signal_stalled"},
            model_run_id=reconciliation_run_id,
        )
    else:

        def responder(request: ModelRequest) -> ModelExecution:
            run = replace(_model_run(request), id=reconciliation_run_id)
            run.require_review(
                PRODUCTION_RECONCILIATION_ERROR_CODE,
                "submission state is unknown",
                details={"bridge_reason": "active_signal_stalled"},
            )
            return ModelExecution(run=run)

    world = _world(_RecordingGateway(responder))

    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.NEEDS_REVIEW
    # The run state machine only records a reconciliation identity for this code.
    assert result.error_code == PRODUCTION_RECONCILIATION_ERROR_CODE
    assert result.model_run_id == reconciliation_run_id
    assert result.details is not None
    assert result.details["model_run_id"] == str(reconciliation_run_id)
    assert result.details["bridge_reason"] == "active_signal_stalled"
    assert len(world.gateway.calls) == 1
    assert world.writer.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["absent", "gateway_error", "unknown_handle"])
async def test_invalid_structured_output_needs_review_without_artifact(failure: str) -> None:
    responder: Callable[[ModelRequest], ModelExecution] | Exception
    if failure == "absent":
        responder = lambda request: _succeeded(request, None)  # noqa: E731
    elif failure == "gateway_error":
        responder = StructuredOutputError("schema mismatch")
    else:
        unknown_wire = (
            _proposal_to_wire(_proposal("E999")) + "\nDIAGRAM OMITTED\n"
            "REASON: The candidate diagram uses an unknown evidence handle.\n"
            "END DIAGRAM OMITTED"
        )
        responder = lambda request: _succeeded_text(request, unknown_wire)  # noqa: E731
    world = _world(_RecordingGateway(responder))

    result = await _execute(world)

    if failure == "unknown_handle":
        assert result.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
        assert result.error_code is None
        assert (result.table_count, result.diagram_count) == (0, 0)
        assert len(world.writer.calls) == 1
        metadata = world.writer.calls[0]["metadata_extra"]
        wire_details = metadata["editorial_enrichment_wire_details"]  # type: ignore[index]
        assert any(
            item["reason_code"] == "editorial_enrichment_unknown_evidence_handle"
            for item in wire_details["final_rejections"]  # type: ignore[index]
        )
        return

    assert result.status is EditorialEnrichmentExecutionStatus.NEEDS_REVIEW
    assert result.error_code in {
        EditorialEnrichmentStageErrorCode.OUTPUT_INVALID.value,
        EditorialEnrichmentStageErrorCode.UNKNOWN_EVIDENCE.value,
    }
    assert result.model_calls == 1
    assert world.writer.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("collision", ["duplicate_table_keys", "table_key_equals_diagram_key"])
async def test_key_collision_rejects_only_the_conflicting_wire_block(
    collision: str,
) -> None:
    proposal = EditorialEnrichmentProposalV1.model_validate(_colliding_proposal(collision))
    collision_wire = (
        _proposal_to_wire(proposal) + "\nTABLE MINIMUM NOT MET\n"
        "REASON: Les propositions en collision ne donnent qu'un tableau distinct conservable.\n"
        "END TABLE MINIMUM NOT MET\nDIAGRAM OMITTED\n"
        "REASON: Le diagramme du test entre en collision avec la clé du tableau.\n"
        "END DIAGRAM OMITTED"
    )
    world = _world(_RecordingGateway(lambda request: _succeeded_text(request, collision_wire)))

    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
    assert result.details is not None
    assert any(
        item["reason_code"] == "editorial_enrichment_duplicate_key"
        for item in result.details["rejections"]
    )
    # One conflicting table is rejected and receives the bounded repair attempt.
    assert result.model_calls == 3, (
        result.details.get("semantic_annotation") if result.details is not None else None,
        [request.prompt_template_id for request, _schema in world.gateway.calls],
    )
    assert len(world.writer.calls) == 1


@pytest.mark.asyncio
async def test_invalid_reuse_candidate_reports_no_model_call() -> None:
    gateway = _RecordingGateway(lambda request: _succeeded(request, None))
    reuse = _ReuseStub()
    world = _world(gateway, reuse=reuse)
    reuse.result = ProductionArtifactReuseResult(
        ProductionArtifact(
            production_run_id=world.run.id,
            subject_id=world.snapshot.subject_id,
            stage=ProductionArtifactStage.EDITORIAL_ENRICHMENT,
            version=1,
            input_hash="f" * 64,
            canonical_blob_id=uuid4(),
            model_run_id=uuid4(),
        ),
        reused=True,
    )

    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.NEEDS_REVIEW
    assert result.error_code == EditorialEnrichmentStageErrorCode.REUSE_INVALID.value
    assert result.model_calls == 0
    assert result.model_run_id is None
    assert gateway.calls == []


class _RevisionArtifactRepository:
    def __init__(self, artifacts: list[ProductionArtifact]) -> None:
        self.artifacts = artifacts

    async def get(self, artifact_id: UUID) -> ProductionArtifact | None:
        return next((item for item in self.artifacts if item.id == artifact_id), None)

    async def get_current(self, run_id: UUID, stage: str) -> ProductionArtifact | None:
        matches = [
            item
            for item in self.artifacts
            if item.production_run_id == run_id
            and item.stage.value == stage
            and item.status is not ProductionArtifactStatus.STALE
        ]
        return max(matches, key=lambda item: item.version, default=None)

    async def get_current_for_revision(self, run_id: UUID, stage: str) -> ProductionArtifact | None:
        return await self.get_current(run_id, stage)

    async def list_for_run(self, run_id: UUID) -> tuple[ProductionArtifact, ...]:
        return tuple(item for item in self.artifacts if item.production_run_id == run_id)

    async def append(self, artifact: ProductionArtifact) -> None:
        self.artifacts.append(artifact)

    async def mark_downstream_stale(self, run_id: UUID, stage: str) -> None:
        if stage != ProductionArtifactStage.EDITORIAL_ENRICHMENT.value:
            return
        for item in self.artifacts:
            if (
                item.production_run_id == run_id
                and item.stage is ProductionArtifactStage.PUBLICATION
            ):
                item.status = ProductionArtifactStatus.STALE

    async def find_reusable(self, **_kwargs: object) -> None:
        return None


class _RevisionUow:
    def __init__(
        self,
        *,
        run: ProductionRun,
        snapshot: ProductionInputSnapshot,
        source_documents: _MemorySourceDocuments,
        artifacts: _RevisionArtifactRepository,
        source_collections: _MemorySourceCollections,
        workspace_snapshots: _MemoryWorkspaceSnapshotRepository | None = None,
        repair_decisions: tuple[ProductionRepairDecision, ...] = (),
    ) -> None:
        self.subjects = SimpleNamespace(get=self._get_subject)
        self.production_runs = SimpleNamespace(get_current_for_subject=self._current_run)
        self.production_input_snapshots = SimpleNamespace(get_by_run=self._snapshot_for_run)
        self.source_documents = source_documents
        self.source_collections = source_collections
        self.blobs = _MemoryBlobs()
        self.production_artifacts = artifacts
        self.editorial_workspace_snapshots = (
            workspace_snapshots or _MemoryWorkspaceSnapshotRepository()
        )
        self.editorial_proposal_impacts = SimpleNamespace(
            latest_for_run=self._latest_editorial_impact
        )
        self.publication_renders = SimpleNamespace(
            get_latest_for_artifact=self._latest_publication_render
        )

        async def effective_decisions(edition_id: UUID, subject_id: UUID | None) -> tuple[Any, ...]:
            return tuple(
                decision
                for decision in repair_decisions
                if decision.edition_id == edition_id
                and (subject_id is None or decision.subject_id == subject_id)
            )

        self.production_repair_decisions = SimpleNamespace(effective_decisions=effective_decisions)
        self._run = run
        self._snapshot = snapshot

    async def _current_run(self, subject_id: UUID) -> ProductionRun | None:
        return self._run if self._run.subject_id == subject_id else None

    async def _get_subject(self, subject_id: UUID) -> object | None:
        return SimpleNamespace(id=subject_id) if subject_id == self._run.subject_id else None

    async def _latest_editorial_impact(self, _run_id: UUID) -> None:
        return None

    async def _latest_publication_render(self, _artifact_id: UUID) -> None:
        return None

    async def _snapshot_for_run(self, run_id: UUID) -> ProductionInputSnapshot | None:
        return self._snapshot if self._snapshot.production_run_id == run_id else None

    async def __aenter__(self) -> _RevisionUow:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def commit(self) -> None:
        return None


async def _revision_harness(
    monkeypatch: pytest.MonkeyPatch,
    gateway: _RecordingGateway,
    *,
    collection: SourceCollection | None = None,
    indicators: tuple[ExtractionIndicatorV1, ...] = (),
    anchor: str | None = None,
    include_figure: bool = False,
    include_second_figure: bool = False,
    include_target_annotations: bool = False,
    include_ioc_duplicate_table: bool = False,
    legacy_v8_identity: bool = False,
    revision_effects: Any | None = None,
) -> SimpleNamespace:
    from cti_app.application.publication_assembly import (
        PublicationAssemblyResult,
        PublicationAssemblyService,
    )

    world = _world(gateway)
    if indicators or anchor is not None:
        source = world.extraction.sources[0]
        facts = source.facts
        if anchor is not None:
            facts = (
                *facts,
                ExtractionFactV1(
                    category="infection_chain",
                    value=anchor,
                    attack_id=None,
                    context=anchor,
                    evidence_quote=anchor,
                    evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
                    source_document_ids=(_DOCUMENT_ID,),
                ),
            )
        source = replace(
            source,
            facts=facts,
            indicators=indicators if indicators else source.indicators,
        )
        world.extraction = replace(world.extraction, sources=(source,))
        world.synthesis = (
            _synthesis_with_anchor(world.extraction, anchor)
            if anchor is not None
            else replace(
                world.synthesis,
                extraction_hash=canonical_extraction_hash(world.extraction),
            )
        )
        world.extraction_artifact = replace(
            world.extraction_artifact,
            canonical_blob_id=world.store.put(production_extraction_to_json(world.extraction)),
        )
        world.synthesis_artifact = replace(
            world.synthesis_artifact,
            canonical_blob_id=world.store.put(production_synthesis_to_json(world.synthesis)),
        )
    inventory = _figure_inventory(world.extraction)
    if include_second_figure:
        inventory = _inventory_with_second_figure(inventory)
    inventory_state = SimpleNamespace(value=inventory)

    async def load_inventory(**_kwargs: object) -> SourceFigureInventoryResult:
        return cast(SourceFigureInventoryResult, inventory_state.value)

    monkeypatch.setattr(revision_module, "load_archived_source_figure_inventory", load_inventory)
    monkeypatch.setattr(
        revision_module,
        "production_reference_corpus_from_json",
        lambda _payload: SimpleNamespace(sources=()),
    )

    world.workspace.artifacts = (world.synthesis_artifact,)
    from cti_app.application.editorial_workspace.service import EditorialWorkspaceService

    async with world.service._uow_factory() as workspace_uow:
        workspace_record = await EditorialWorkspaceService(
            uow_factory=world.service._uow_factory,
            artifact_store=world.store,  # type: ignore[arg-type]
        ).snapshot_record_in_uow(workspace_uow, world.snapshot.subject_id)

    document = _document()
    if collection is not None:
        document = replace(document, source_collection_id=collection.id)
    source_documents = _MemorySourceDocuments((document,))
    source_collections = _MemorySourceCollections((collection,) if collection is not None else ())
    policy = await build_synthesis_access_policy(
        world.snapshot, world.extraction, source_documents, source_collections
    )
    evidence_pack = build_editorial_enrichment_evidence_pack(
        world.snapshot,
        world.extraction,
        world.synthesis,
        workspace_record=workspace_record,
    )
    evidence_pack_hash = editorial_enrichment_evidence_pack_hash(evidence_pack)
    access_hash = synthesis_access_policy_hash(policy)
    inventory_hash = inventory.functional_hash()
    input_hash = compute_editorial_enrichment_input_hash(
        extraction=world.extraction,
        synthesis=world.synthesis,
        evidence_pack_hash=evidence_pack_hash,
        access_policy_hash=access_hash,
        source_figure_inventory_hash=inventory_hash,
    )
    stored_input_hash = (
        "c783bc042c9e7b1f67a287ff1a32169b3fe67b43da4e5043128d87a36fbf82f4"
        if legacy_v8_identity
        else input_hash
    )
    fact_handle = next(
        str(record["handle"])
        for record in evidence_pack.narrative_evidence
        if record.get("value") == "ExampleRAT"
    )
    registered_anchor_id = next(
        entry.block_id
        for entry in workspace_record.block_registry
        if entry.kind.value in {"lead_paragraph", "paragraph"}
    )
    enrichment = validate_editorial_enrichment_proposal(
        _proposal(fact_handle, anchor_block_id=registered_anchor_id),
        evidence_pack,
        world.extraction,
        world.synthesis,
    )
    if include_ioc_duplicate_table:
        handles = {
            str(record["value"]): str(record["handle"])
            for record in evidence_pack.technical_evidence
            if record.get("kind") == EvidenceKind.INDICATOR.value
        }
        ioc_values = ("203.0.113.5", "198.51.100.7")
        base_table = enrichment.tables[0]
        ioc_table = TableSpecV1(
            key=base_table.key,
            kind=EnrichmentTableKind.INFRASTRUCTURE,
            title="Projected IOC values",
            caption=None,
            columns=(TableColumnV1("indicator", "Indicator"), TableColumnV1("type", "Type")),
            rows=tuple(
                TableRowV1((value, "IP"), (evidence_pack.resolve_handle(handles[value]),))
                for value in ioc_values
            ),
            placement=base_table.placement,
            purpose=base_table.purpose,
        )
        enrichment = replace(enrichment, tables=(ioc_table,))
    figure_catalog = build_editorial_figure_catalog(world.extraction, inventory)
    if include_figure:
        figure_wire = _figure_wire(
            handle=figure_catalog[0].handle,
            placement="after_paragraph",
            anchor_block_id=registered_anchor_id,
        )
        parsed_figure = parse_editorial_enrichment_proposal_wire(
            figure_wire, evidence_pack, figure_catalog=figure_catalog
        )
        assert parsed_figure.proposal is not None
        selected_figure = validate_editorial_enrichment_proposal(
            parsed_figure.proposal,
            evidence_pack,
            world.extraction,
            world.synthesis,
            figure_catalog=figure_catalog,
        )
        enrichment = replace(
            enrichment,
            source_figures=selected_figure.source_figures,
            figure_decisions=selected_figure.figure_decisions,
        )
    if include_target_annotations:
        diagram = enrichment.diagrams[0]
        enrichment = replace(
            enrichment,
            annotations=(
                SemanticAnnotationProposalV1(
                    role=SemanticRole.MALWARE,
                    paragraph_anchor=f"diagram:{diagram.key}:title",
                    text=diagram.title,
                ),
                SemanticAnnotationProposalV1(
                    role=SemanticRole.MALWARE,
                    paragraph_anchor="section:0:paragraph:0001",
                    text="ExampleRAT",
                ),
            ),
        )
    base_payload = editorial_enrichment_to_json(enrichment)
    base = ProductionArtifact(
        production_run_id=world.run.id,
        subject_id=world.snapshot.subject_id,
        stage=ProductionArtifactStage.EDITORIAL_ENRICHMENT,
        version=1,
        input_hash=stored_input_hash,
        canonical_blob_id=world.store.put(base_payload),
        metadata={
            "evidence_pack_hash": evidence_pack_hash,
            "access_policy_hash": access_hash,
            "source_figure_inventory_hash": inventory_hash,
            "source_figure_provenance_version": (
                enrichment_module.SOURCE_FIGURE_PROVENANCE_DIAGNOSTICS_VERSION
            ),
            "source_figure_provenance_diagnostics": (
                enrichment_module.build_source_figure_provenance_diagnostics(
                    inventory, figure_catalog, enrichment
                )
            ),
            "source_figure_inventory_diagnostics_version": (
                enrichment_module.SOURCE_FIGURE_INVENTORY_DIAGNOSTICS_VERSION
            ),
            "source_figure_inventory_diagnostics": build_source_figure_inventory_diagnostics(
                inventory, figure_catalog, enrichment
            ),
            "generator_version": (
                "model-text-blocks-v8-editorial-tables"
                if legacy_v8_identity
                else enrichment_module.EDITORIAL_ENRICHMENT_GENERATOR_VERSION
            ),
            "extraction_hash": canonical_extraction_hash(world.extraction),
            "synthesis_hash": canonical_synthesis_hash(world.synthesis),
            "relevance_projection_hash": None,
            "routing_policy_version": (
                "editorial-enrichment-routing-policy-v2-resource-search-off"
                if legacy_v8_identity
                else "routing-v1"
            ),
        },
    )
    reference_artifact = ProductionArtifact(
        production_run_id=world.run.id,
        subject_id=world.snapshot.subject_id,
        stage=ProductionArtifactStage.REFERENCES,
        version=1,
        input_hash="a" * 64,
        canonical_blob_id=world.store.put({"schema_version": 1}),
    )
    publication_artifact = ProductionArtifact(
        production_run_id=world.run.id,
        subject_id=world.snapshot.subject_id,
        stage=ProductionArtifactStage.PUBLICATION,
        version=1,
        input_hash="b" * 64,
        canonical_blob_id=world.store.put({"schema_version": 5}),
        metadata={
            "input_artifacts": {
                "editorial_enrichment_artifact_id": str(base.id),
            }
        },
    )
    artifacts = _RevisionArtifactRepository(
        [
            reference_artifact,
            world.extraction_artifact,
            world.synthesis_artifact,
            base,
            publication_artifact,
        ]
    )
    workspace_snapshots = _MemoryWorkspaceSnapshotRepository()
    effective_repair_decisions: list[ProductionRepairDecision] = []

    def uow_factory() -> _RevisionUow:
        return _RevisionUow(
            run=world.run,
            snapshot=world.snapshot,
            source_documents=source_documents,
            artifacts=artifacts,
            source_collections=source_collections,
            workspace_snapshots=workspace_snapshots,
            repair_decisions=tuple(effective_repair_decisions),
        )

    world.service._uow_factory = uow_factory  # type: ignore[assignment]
    assembled: list[dict[str, Any]] = []
    rendered: list[UUID] = []

    async def fake_assemble(
        assembly: Any,
        *,
        run: ProductionRun,
        metadata_extra: dict[str, Any],
        **kwargs: Any,
    ) -> PublicationAssemblyResult:
        del assembly
        assembled.append(metadata_extra)
        existing = await artifacts.list_for_run(run.id)
        publication = ProductionArtifact(
            production_run_id=run.id,
            subject_id=run.subject_id,
            stage=ProductionArtifactStage.PUBLICATION,
            version=max(
                (
                    item.version
                    for item in existing
                    if item.stage is ProductionArtifactStage.PUBLICATION
                ),
                default=0,
            )
            + 1,
            input_hash="c" * 64,
            canonical_blob_id=world.store.put({"schema_version": 5}),
            metadata=metadata_extra,
        )
        await artifacts.append(publication)
        return PublicationAssemblyResult(publication, kwargs["editorial_enrichment"])

    async def render_preview(artifact_id: UUID) -> None:
        rendered.append(artifact_id)

    monkeypatch.setattr(PublicationAssemblyService, "assemble_publication", fake_assemble)
    service = ProductionEditorialEnrichmentRevisionService(
        enrichment_service=world.service,
        persistence_service=EditorialEnrichmentService(uow_factory, world.store),
        publication_render_service=SimpleNamespace(render_preview=render_preview),  # type: ignore[arg-type]
        revision_effects=revision_effects,
    )
    return SimpleNamespace(
        world=world,
        service=service,
        inventory_state=inventory_state,
        artifacts=artifacts,
        effective_repair_decisions=effective_repair_decisions,
        reference_artifact=reference_artifact,
        base=base,
        base_payload=base_payload,
        evidence_pack=evidence_pack,
        base_sha256=hashlib.sha256(
            await world.store.read_bytes(base.canonical_blob_id)
        ).hexdigest(),
        input_hash=stored_input_hash,
        current_input_hash=input_hash,
        stored_input_hash=stored_input_hash,
        assembled=assembled,
        rendered=rendered,
    )


async def _install_stale_enrichment_restore_history(
    harness: SimpleNamespace,
    *,
    mode: str = "renamed",
    deleted_kind: str = "diagram",
) -> dict[str, ProductionArtifact]:
    from cti_app.application.production_editorial_enrichment import (
        build_editorial_figure_catalog,
    )
    from cti_app.domain.production_editorial_enrichment import (
        ChartKind,
        ChartPointV1,
        ChartSpecV1,
        EditorialAnalyticPurposeV1,
    )

    world = harness.world
    original = editorial_enrichment_from_json(harness.base_payload)
    section_placement = EnrichmentPlacementV1(
        kind=EnrichmentPlacementKind.AFTER_SECTION,
        section_index=0,
    )
    source_enrichment = replace(
        original,
        schema_version=8,
        enrichment_policy_version=EDITORIAL_ENRICHMENT_V8_CURRENT_POLICY_VERSION,
        tables=tuple(replace(item, placement=section_placement) for item in original.tables),
        diagrams=tuple(replace(item, placement=section_placement) for item in original.diagrams),
        charts=tuple(replace(item, placement=section_placement) for item in original.charts),
        source_figures=tuple(
            replace(item, placement=section_placement) for item in original.source_figures
        ),
    )
    if mode == "trivial":
        diagram = source_enrichment.diagrams[0]
        evidence_ref = diagram.nodes[0].evidence_refs[0]
        source_enrichment = replace(
            source_enrichment,
            diagrams=(
                replace(
                    diagram,
                    key="trivial_restore_candidate",
                    nodes=(
                        DiagramNodeV1("malware", "ExampleRAT", (evidence_ref,)),
                        DiagramNodeV1("observation", "observed", (evidence_ref,)),
                    ),
                    edges=(
                        DiagramEdgeV1(
                            "malware",
                            "observation",
                            "was observed",
                            (evidence_ref,),
                            DiagramRelationType.FACTUAL,
                            DiagramRelationDirection.DIRECTED,
                        ),
                    ),
                    groups=(),
                ),
            ),
        )
    if mode in {"renamed", "deleted"}:
        evidence_ref = next(
            ref
            for ref in extraction_evidence_refs_v1(world.extraction)
            if ref.kind is EvidenceKind.FACT
        )
        source_enrichment = replace(
            source_enrichment,
            charts=(
                *source_enrichment.charts,
                ChartSpecV1(
                    key="history_chart",
                    kind=ChartKind.TIMELINE,
                    title="ExampleRAT activity chronology",
                    caption="Reported activity dates",
                    placement=section_placement,
                    purpose=EditorialAnalyticPurposeV1(
                        question="How is the activity represented over time?",
                        available_data="The source documents ExampleRAT activity.",
                        comprehension_gain="A compact timeline organizes the report's dates.",
                        scope="Only the activity described by this source.",
                        evidence_refs=(evidence_ref,),
                        knowledge_limits="The evidence gives no dates between observations.",
                        placement_reason="Place alongside the section describing the activity.",
                    ),
                    points=(
                        ChartPointV1(
                            label="Reported activity",
                            date="2026-08-25",
                            series="ExampleRAT",
                            evidence_refs=(evidence_ref,),
                        ),
                    ),
                ),
            ),
        )

    original_base = harness.base
    source_payload = editorial_enrichment_to_json(source_enrichment)
    legacy_evidence_pack = build_editorial_enrichment_evidence_pack(
        world.snapshot, world.extraction, world.synthesis
    )
    legacy_evidence_hash = editorial_enrichment_evidence_pack_hash(legacy_evidence_pack)
    access_hash = str(original_base.metadata["access_policy_hash"])
    inventory_hash = str(original_base.metadata["source_figure_inventory_hash"])
    source_input_hash = compute_editorial_enrichment_input_hash(
        extraction=world.extraction,
        synthesis=world.synthesis,
        evidence_pack_hash=legacy_evidence_hash,
        access_policy_hash=access_hash,
        projection_hash=None,
        source_figure_inventory_hash=inventory_hash,
    )
    source_artifact = replace(
        original_base,
        input_hash=source_input_hash,
        canonical_blob_id=world.store.put(source_payload),
        metadata={
            **original_base.metadata,
            "evidence_pack_hash": legacy_evidence_hash,
            "generator_version": "model-text-blocks-v8-editorial-tables",
            "routing_policy_version": "editorial-enrichment-routing-policy-v2-resource-search-off",
            "synthesis_hash": canonical_synthesis_hash(world.synthesis),
            "extraction_hash": canonical_extraction_hash(world.extraction),
        },
    )
    harness.artifacts.artifacts = [
        source_artifact if item.id == original_base.id else item
        for item in harness.artifacts.artifacts
    ]

    synthesis_chain = [world.synthesis]
    if mode != "ioc":
        title_revision = replace(world.synthesis, title=f"{world.synthesis.title} revised")
        first_rename = replace(
            title_revision,
            sections=(replace(title_revision.sections[0], heading="Execution flow"),),
        )
        synthesis_chain.extend((title_revision, first_rename))
        if mode in {"renamed", "trivial"}:
            second_rename = replace(
                first_rename,
                sections=(replace(first_rename.sections[0], heading="Execution flow updated"),),
            )
            synthesis_chain.append(second_rename)

    current_artifacts: dict[str, ProductionArtifact] = {"source": source_artifact}

    def store_enrichment_version(
        *,
        version: int,
        enrichment: Any,
        synthesis: ProductionSynthesisV1,
        parent: ProductionArtifact,
        stale_blocks: list[dict[str, str]] | None = None,
        revision: dict[str, Any] | None = None,
    ) -> ProductionArtifact:
        evidence_pack = build_editorial_enrichment_evidence_pack(
            world.snapshot, world.extraction, synthesis
        )
        evidence_hash = editorial_enrichment_evidence_pack_hash(evidence_pack)
        access_hash = str(original_base.metadata["access_policy_hash"])
        inventory_hash = str(original_base.metadata["source_figure_inventory_hash"])
        input_hash = compute_editorial_enrichment_input_hash(
            extraction=world.extraction,
            synthesis=synthesis,
            evidence_pack_hash=evidence_hash,
            access_policy_hash=access_hash,
            projection_hash=None,
            source_figure_inventory_hash=inventory_hash,
        )
        figure_catalog = build_editorial_figure_catalog(
            world.extraction, harness.inventory_state.value
        )
        metadata: dict[str, Any] = {
            **source_artifact.metadata,
            "evidence_pack_hash": evidence_hash,
            "extraction_hash": canonical_extraction_hash(world.extraction),
            "synthesis_hash": canonical_synthesis_hash(synthesis),
            "source_figure_provenance_diagnostics": (
                enrichment_module.build_source_figure_provenance_diagnostics(
                    harness.inventory_state.value, figure_catalog, enrichment
                )
            ),
        }
        if revision is not None:
            metadata["revision"] = revision
        else:
            metadata["revision_rebase"] = {
                "from_artifact_id": str(parent.id),
                "stale_blocks": stale_blocks or [],
                "adopted_blocks": {},
                "model_call_count": 0,
            }
        return ProductionArtifact(
            production_run_id=world.run.id,
            subject_id=world.snapshot.subject_id,
            stage=ProductionArtifactStage.EDITORIAL_ENRICHMENT,
            version=version,
            input_hash=input_hash,
            status=ProductionArtifactStatus.VERIFIED,
            canonical_blob_id=world.store.put(editorial_enrichment_to_json(enrichment)),
            metadata=metadata,
        )

    def empty_for(synthesis: ProductionSynthesisV1, *, retain_non_diagram_annotations: bool) -> Any:
        return replace(
            source_enrichment,
            extraction_hash=canonical_extraction_hash(world.extraction),
            synthesis_hash=canonical_synthesis_hash(synthesis),
            tables=(),
            diagrams=(),
            charts=(),
            source_figures=(),
            figure_decisions=(),
            annotations=(
                tuple(
                    item
                    for item in source_enrichment.annotations
                    if item.paragraph_anchor.startswith("section:")
                )
                if retain_non_diagram_annotations
                else ()
            ),
        )

    if mode == "ioc":
        current = store_enrichment_version(
            version=2,
            enrichment=empty_for(synthesis_chain[0], retain_non_diagram_annotations=False),
            synthesis=synthesis_chain[0],
            parent=source_artifact,
            stale_blocks=[
                {
                    "kind": "table",
                    "key": item.key,
                    "reason": "section_anchor_changed",
                    "source_artifact_id": str(source_artifact.id),
                }
                for item in source_enrichment.tables
            ],
        )
        current_artifacts["current"] = current
        current_synthesis = synthesis_chain[0]
    elif mode == "deleted":
        family_fields = {
            "table": "tables",
            "diagram": "diagrams",
            "chart": "charts",
            "source_figure": "source_figures",
        }
        family_operations = {
            "table": "delete_table",
            "diagram": "delete_diagram",
            "chart": "delete_chart",
            "source_figure": "delete_source_figure",
        }
        family_element_kinds = {
            "table": "table",
            "diagram": "diagram",
            "chart": "chart",
            "source_figure": "figure",
        }
        if deleted_kind not in family_fields:
            raise ValueError("unsupported deleted enrichment family")
        field_name = family_fields[deleted_kind]
        source_items = getattr(source_enrichment, field_name)
        deleted_item = source_items[0]
        updated_fields: dict[str, Any] = {
            field_name: tuple(item for item in source_items if item.key != deleted_item.key),
            "synthesis_hash": canonical_synthesis_hash(synthesis_chain[1]),
        }
        if deleted_kind == "diagram":
            updated_fields["annotations"] = tuple(
                item
                for item in source_enrichment.annotations
                if not item.paragraph_anchor.startswith(f"diagram:{deleted_item.key}:")
            )
        if deleted_kind == "source_figure":
            deleted_figure_id = (
                deleted_item.resolved_figure.figure_id
                if deleted_item.resolved_figure is not None
                else None
            )
            updated_fields["figure_decisions"] = tuple(
                item
                for item in source_enrichment.figure_decisions
                if item.figure_id != deleted_figure_id
            )
        deleted_enrichment = replace(source_enrichment, **updated_fields)
        deleted = store_enrichment_version(
            version=2,
            enrichment=deleted_enrichment,
            synthesis=synthesis_chain[1],
            parent=source_artifact,
            revision={
                "operation": family_operations[deleted_kind],
                "base_artifact_id": str(source_artifact.id),
                "target": {
                    "kind": "enrichment_element",
                    "element_kind": family_element_kinds[deleted_kind],
                    "element_key": deleted_item.key,
                },
            },
        )
        current_synthesis = synthesis_chain[2]
        current = store_enrichment_version(
            version=3,
            enrichment=empty_for(current_synthesis, retain_non_diagram_annotations=True),
            synthesis=current_synthesis,
            parent=deleted,
            stale_blocks=[
                {
                    "kind": kind,
                    "key": item.key,
                    "reason": "section_anchor_changed",
                    "source_artifact_id": str(deleted.id),
                }
                for kind, items in (
                    ("table", source_enrichment.tables),
                    ("diagram", source_enrichment.diagrams),
                    ("chart", source_enrichment.charts),
                    ("source_figure", source_enrichment.source_figures),
                )
                for item in items
                if not (kind == deleted_kind and item.key == deleted_item.key)
            ],
        )
        current_artifacts["deleted"] = deleted
        current_artifacts["current"] = current
    else:
        title_rebased = replace(
            source_enrichment,
            extraction_hash=canonical_extraction_hash(world.extraction),
            synthesis_hash=canonical_synthesis_hash(synthesis_chain[1]),
        )
        after_title = store_enrichment_version(
            version=2,
            enrichment=title_rebased,
            synthesis=synthesis_chain[1],
            parent=source_artifact,
        )
        first_rename = synthesis_chain[2]
        stale = [
            {
                "kind": kind,
                "key": item.key,
                "reason": "section_anchor_changed",
                "source_artifact_id": str(after_title.id),
            }
            for kind, items in (
                ("table", source_enrichment.tables),
                ("diagram", source_enrichment.diagrams),
                ("chart", source_enrichment.charts),
                ("source_figure", source_enrichment.source_figures),
            )
            for item in items
        ]
        stale.extend(
            {
                "kind": "annotation",
                "key": annotation.paragraph_anchor,
                "reason": "paragraph_anchor_changed",
                "source_artifact_id": str(after_title.id),
            }
            for annotation in source_enrichment.annotations
            if annotation.paragraph_anchor.startswith("diagram:")
        )
        after_rename = store_enrichment_version(
            version=3,
            enrichment=empty_for(first_rename, retain_non_diagram_annotations=True),
            synthesis=first_rename,
            parent=after_title,
            stale_blocks=stale,
        )
        current_synthesis = synthesis_chain[3]
        current = store_enrichment_version(
            version=4,
            enrichment=empty_for(current_synthesis, retain_non_diagram_annotations=True),
            synthesis=current_synthesis,
            parent=after_rename,
        )
        current_artifacts["after_title"] = after_title
        current_artifacts["after_rename"] = after_rename
        current_artifacts["current"] = current

    synthesis_artifacts = []
    for version, synthesis in enumerate(synthesis_chain[1:], start=2):
        artifact = ProductionArtifact(
            production_run_id=world.run.id,
            subject_id=world.snapshot.subject_id,
            stage=ProductionArtifactStage.SYNTHESIS,
            version=version,
            input_hash=world.synthesis_artifact.input_hash,
            status=ProductionArtifactStatus.VERIFIED,
            canonical_blob_id=world.store.put(production_synthesis_to_json(synthesis)),
        )
        synthesis_artifacts.append(artifact)
    harness.artifacts.artifacts.extend(
        [
            *synthesis_artifacts,
            *(artifact for key, artifact in current_artifacts.items() if key != "source"),
        ]
    )
    harness.base = current_artifacts["current"]
    harness.base_payload = await world.store.read_json(harness.base.canonical_blob_id)
    harness.input_hash = harness.base.input_hash
    harness.current_input_hash = harness.base.input_hash
    harness.stored_input_hash = harness.base.input_hash
    harness.base_sha256 = hashlib.sha256(
        await world.store.read_bytes(harness.base.canonical_blob_id)
    ).hexdigest()
    harness.world.synthesis = current_synthesis
    if synthesis_artifacts:
        harness.world.synthesis_artifact = synthesis_artifacts[-1]
    return current_artifacts


def _stale_enrichment_restore_args(harness: SimpleNamespace) -> dict[str, Any]:
    return {
        "subject_id": harness.world.snapshot.subject_id,
        "base_artifact_id": harness.base.id,
        "base_version": harness.base.version,
        "base_input_hash": harness.base.input_hash,
        "base_canonical_sha256": harness.base_sha256,
    }


@pytest.mark.asyncio
async def test_stale_enrichment_restore_recovers_verified_blocks_after_title_and_renames(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, "unexpected")),
        include_figure=True,
        include_target_annotations=True,
    )
    history = await _install_stale_enrichment_restore_history(harness)
    original_count = len(harness.artifacts.artifacts)
    assert harness.base.metadata["evidence_pack_hash"] == editorial_enrichment_evidence_pack_hash(
        build_editorial_enrichment_evidence_pack(
            harness.world.snapshot, harness.world.extraction, harness.world.synthesis
        )
    )

    preview = await harness.service.preview_restore_stale_enrichment_blocks(
        **_stale_enrichment_restore_args(harness)
    )

    assert len(harness.artifacts.artifacts) == original_count
    assert harness.world.gateway.calls == []
    assert preview.non_restorable_blocks == ()
    restored_keys = {(item["kind"], item["key"]) for item in preview.restorable_blocks}
    source_payload = await harness.world.store.read_json(history["source"].canonical_blob_id)
    assert {
        ("table", "tools_table"),
        ("diagram", "infection_chain"),
        ("chart", "history_chart"),
        ("source_figure", source_payload["source_figures"][0]["key"]),
        ("annotation", "diagram:infection_chain:title"),
    } <= restored_keys
    assert history["after_rename"].metadata["revision_rebase"]["stale_blocks"]

    result = await harness.service.restore_stale_enrichment_blocks(
        **_stale_enrichment_restore_args(harness), actor="analyst@example.test"
    )
    restored = editorial_enrichment_from_json(
        await harness.world.store.read_json(result.artifact.canonical_blob_id)
    )
    quality_rejections = revalidate_editorial_enrichment_quality(
        restored,
        extraction=harness.world.extraction,
        synthesis=harness.world.synthesis,
    )

    assert result.artifact.version == harness.base.version + 1
    assert result.revision["operation"] == "restore_enrichment_blocks"
    assert result.revision["base_version"] == harness.base.version
    assert result.revision["outcome"] == "restored"
    assert result.revision["actor"] == "analyst@example.test"
    assert result.revision["model_call_count"] == 0
    assert len(restored.tables) == len(restored.diagrams) == len(restored.charts) == 1
    assert len(restored.source_figures) == 1
    assert {item.paragraph_anchor for item in restored.annotations} == {
        "diagram:infection_chain:title",
        "section:0:paragraph:0001",
    }
    assert quality_rejections == ()
    legacy_evidence_pack = build_editorial_enrichment_evidence_pack(
        harness.world.snapshot,
        harness.world.extraction,
        harness.world.synthesis,
    )
    assert restored.schema_version == 8
    assert result.artifact.metadata[
        "evidence_pack_hash"
    ] == editorial_enrichment_evidence_pack_hash(legacy_evidence_pack)
    assert (
        result.artifact.metadata["evidence_pack_hash"]
        == harness.base.metadata["evidence_pack_hash"]
    )
    assert result.publication_artifact.status is ProductionArtifactStatus.VERIFIED
    assert result.publication_artifact.metadata["input_artifacts"][
        "editorial_enrichment_artifact_id"
    ] == str(result.artifact.id)
    assert harness.rendered[-1] == result.publication_artifact.id
    assert harness.world.gateway.calls == []

    harness.base = result.artifact
    harness.base_sha256 = hashlib.sha256(
        await harness.world.store.read_bytes(result.artifact.canonical_blob_id)
    ).hexdigest()
    count_after_restore = len(harness.artifacts.artifacts)
    second_preview = await harness.service.preview_restore_stale_enrichment_blocks(
        **_stale_enrichment_restore_args(harness)
    )
    assert second_preview.restorable_blocks == ()
    with pytest.raises(EditorialEnrichmentRevisionValidationError) as no_change:
        await harness.service.restore_stale_enrichment_blocks(
            **_stale_enrichment_restore_args(harness), actor="analyst@example.test"
        )
    assert no_change.value.rejections[0]["reason_code"] == ("no_stale_enrichment_blocks_to_restore")
    assert len(harness.artifacts.artifacts) == count_after_restore


@pytest.mark.asyncio
async def test_stale_enrichment_restore_respects_delete_lineage_and_rejects_c_quality_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deleted_harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, "unexpected")),
        include_target_annotations=True,
    )
    history = await _install_stale_enrichment_restore_history(deleted_harness, mode="deleted")
    deleted_preview = await deleted_harness.service.preview_restore_stale_enrichment_blocks(
        **_stale_enrichment_restore_args(deleted_harness)
    )
    deleted_diagram = next(
        item
        for item in deleted_preview.non_restorable_blocks
        if item["kind"] == "diagram" and item["key"] == "infection_chain"
    )
    assert deleted_diagram["reason"] == "deleted_by_targeted_revision"
    assert history["deleted"].metadata["revision"]["operation"] == "delete_diagram"
    deleted_result = await deleted_harness.service.restore_stale_enrichment_blocks(
        **_stale_enrichment_restore_args(deleted_harness), actor="analyst@example.test"
    )
    deleted_payload = await deleted_harness.world.store.read_json(
        deleted_result.artifact.canonical_blob_id
    )
    assert deleted_payload["diagrams"] == []
    assert all(
        not item["paragraph_anchor"].startswith("diagram:")
        for item in deleted_payload["annotations"]
    )

    quality_harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, "unexpected")),
        indicators=(
            _confirmed_ioc("203.0.113.5", "C2 endpoint 203.0.113.5"),
            _confirmed_ioc("198.51.100.7", "Update server 198.51.100.7"),
        ),
        include_ioc_duplicate_table=True,
    )
    await _install_stale_enrichment_restore_history(quality_harness, mode="trivial")
    quality_preview = await quality_harness.service.preview_restore_stale_enrichment_blocks(
        **_stale_enrichment_restore_args(quality_harness)
    )
    reasons = {
        (item["kind"], item["key"]): item["reason"]
        for item in quality_preview.non_restorable_blocks
    }
    assert reasons[("table", "tools_table")] == ("editorial_enrichment_table_ioc_republication")
    assert reasons[("diagram", "trivial_restore_candidate")] == (
        "editorial_enrichment_diagram_trivial"
    )
    assert quality_harness.world.gateway.calls == []


@pytest.mark.asyncio
async def test_stale_enrichment_restore_uses_compare_and_append_fence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, "unexpected")),
    )
    await _install_stale_enrichment_restore_history(harness)
    request = _stale_enrichment_restore_args(harness)
    original_store = harness.service._persistence.store_editorial_enrichment_result

    async def advance_current_artifact(**kwargs: Any) -> ProductionArtifact:
        concurrent = replace(
            harness.base,
            id=uuid4(),
            version=harness.base.version + 1,
        )
        harness.artifacts.artifacts.append(concurrent)
        return cast(ProductionArtifact, await original_store(**kwargs))

    monkeypatch.setattr(
        harness.service._persistence,
        "store_editorial_enrichment_result",
        advance_current_artifact,
    )
    with pytest.raises(enrichment_module.EditorialEnrichmentRevisionConflictError):
        await harness.service.restore_stale_enrichment_blocks(
            **request, actor="analyst@example.test"
        )
    assert harness.assembled == []
    assert harness.rendered == []
    assert harness.world.gateway.calls == []


def _inventory_with_second_figure(
    inventory: SourceFigureInventoryResult,
    *,
    page: int = 3,
) -> SourceFigureInventoryResult:
    original = inventory.figures[0]
    alternative_locator = SourceFigureLocatorV1(
        page=page,
        section="Network overview",
        figure_label="Alternative ExampleRAT process map",
        original_asset_url="https://cdn.example.test/example-rat-alternative.png",
    )
    alternative = original.model_copy(
        update={
            "figure_id": source_figure_id(
                source_document_id=original.source_document_id,
                sha256="e" * 64,
                source=original.source,
                locator=alternative_locator,
            ),
            "blob_id": UUID(int=602),
            "sha256": "e" * 64,
            "locator": alternative_locator,
            "provenance": "archived alternative source figure",
        },
    )
    metadata = dict(inventory.catalog_metadata)
    metadata[alternative.figure_id] = next(iter(metadata.values()))
    return replace(
        inventory,
        figures=(*inventory.figures, alternative),
        catalog_metadata=metadata,
        provenance_diagnostics=(
            *inventory.provenance_diagnostics,
            SourceFigureProvenanceDiagnostic(
                stage=SourceFigureProvenanceStage.DISCOVERED,
                source_document_id=alternative.source_document_id,
                figure_id=alternative.figure_id,
            ),
            SourceFigureProvenanceDiagnostic(
                stage=SourceFigureProvenanceStage.ARCHIVED,
                source_document_id=alternative.source_document_id,
                figure_id=alternative.figure_id,
                blob_id=alternative.blob_id,
                sha256=alternative.sha256,
            ),
        ),
    )


def _install_pending_archive_upgrade_base(
    harness: SimpleNamespace,
    *,
    pending_reason: str = "image_bytes_not_in_blob_store",
    pending_sha256: str | None = None,
) -> SourceFigureInventoryResult:
    """Rewrite a fixture base as if its source image was not archived yet."""
    accepted_inventory = harness.inventory_state.value
    accepted = accepted_inventory.figures[0]
    pending_id = source_figure_id(
        source_document_id=accepted.source_document_id,
        sha256=pending_sha256,
        source=accepted.source,
        locator=accepted.locator,
    )
    pending = accepted.model_copy(
        update={
            "figure_id": pending_id,
            "blob_id": None,
            "sha256": pending_sha256,
            "mime_type": None,
            "byte_size": None,
            "decision": SourceFigureDecision.PENDING,
            "decision_reason": pending_reason,
        }
    )
    pending_inventory = replace(
        accepted_inventory,
        figures=(pending,),
        catalog_metadata={
            pending_id: accepted_inventory.catalog_metadata[accepted.figure_id]
        },
        provenance_diagnostics=(
            SourceFigureProvenanceDiagnostic(
                stage=SourceFigureProvenanceStage.DISCOVERED,
                source_document_id=pending.source_document_id,
                figure_id=pending_id,
            ),
        ),
    )
    catalog = build_editorial_figure_catalog(harness.world.extraction, pending_inventory)
    enrichment = editorial_enrichment_from_json(harness.base_payload)
    inventory_hash = pending_inventory.functional_hash()
    metadata = {
        **harness.base.metadata,
        "source_figure_inventory_hash": inventory_hash,
        "source_figure_provenance_version": (
            enrichment_module.SOURCE_FIGURE_PROVENANCE_DIAGNOSTICS_VERSION
        ),
        "source_figure_provenance_diagnostics": (
            enrichment_module.build_source_figure_provenance_diagnostics(
                pending_inventory, catalog, enrichment
            )
        ),
        "source_figure_inventory_diagnostics_version": (
            enrichment_module.SOURCE_FIGURE_INVENTORY_DIAGNOSTICS_VERSION
        ),
        "source_figure_inventory_diagnostics": build_source_figure_inventory_diagnostics(
            pending_inventory, catalog, enrichment
        ),
    }
    input_hash = compute_editorial_enrichment_input_hash(
        extraction=harness.world.extraction,
        synthesis=harness.world.synthesis,
        evidence_pack_hash=str(metadata["evidence_pack_hash"]),
        access_policy_hash=str(metadata["access_policy_hash"]),
        projection_hash=metadata.get("relevance_projection_hash"),
        source_figure_inventory_hash=inventory_hash,
        resource_search_enabled=False,
    )
    base = replace(harness.base, input_hash=input_hash, metadata=metadata)
    harness.artifacts.artifacts = [
        base if item.id == harness.base.id else item for item in harness.artifacts.artifacts
    ]
    harness.base = base
    harness.input_hash = input_hash
    harness.stored_input_hash = input_hash
    harness.current_input_hash = input_hash
    harness.inventory_state.value = pending_inventory
    return cast(SourceFigureInventoryResult, accepted_inventory)


def _revision_args(harness: SimpleNamespace) -> dict[str, Any]:
    return {
        "subject_id": harness.world.snapshot.subject_id,
        "base_artifact_id": harness.base.id,
        "base_version": harness.base.version,
        "base_input_hash": harness.input_hash,
        "base_canonical_sha256": harness.base_sha256,
        "element_kind": EditorialEnrichmentElementKind.TABLE,
        "element_key": "tools_table",
        "action": EditorialEnrichmentRevisionAction.IMPROVE_TABLE,
        "instruction": "Improve readability without adding facts.",
    }


def _table_revision_wire(*, anchor_block_id: UUID | None = None) -> str:
    proposal = _proposal("E001")
    table = proposal.tables[0].model_copy(update={"title": "Documented tools"})
    if anchor_block_id is not None:
        table = table.model_copy(
            update={
                "placement": EnrichmentPlacementProposalV1(
                    kind=EnrichmentPlacementKind.AFTER_PARAGRAPH,
                    anchor_block_id=anchor_block_id,
                )
            }
        )
    targeted = proposal.model_copy(update={"tables": (table,), "diagrams": ()})
    return _proposal_to_wire(targeted)


@pytest.mark.asyncio
async def test_element_revision_appends_one_version_carries_other_elements_and_is_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, _table_revision_wire())),
    )

    result = await world.service.revise(**_revision_args(world))
    repeated = await world.service.revise(**_revision_args(world))

    assert result.outcome is EditorialEnrichmentRevisionOutcome.REVISED
    assert result.artifact.version == 2
    assert result.artifact.id == repeated.artifact.id
    assert len(world.world.gateway.calls) == 1
    request = world.world.gateway.calls[0][0]
    assert request.prompt_template_id == "production-editorial-enrichment"
    assert request.prompt_template_version == EDITORIAL_ENRICHMENT_REVISION_PROMPT_VERSION
    assert (
        "Qu'est-ce que le lecteur comprend mieux grâce à cet élément ?"
        in json.loads(request.text)["instructions"]
    )
    assert request.parameters["contract_version"].startswith(
        "editorial-enrichment-revision-contract-"
    )
    revision_identity_payload = request.metadata["revision_request"]
    assert revision_identity_payload["revision_prompt_version"] == (
        EDITORIAL_ENRICHMENT_REVISION_PROMPT_VERSION
    )
    assert (
        revision_identity_payload["revision_contract_version"]
        == (request.parameters["contract_version"])
    )
    assert (
        request.metadata["editorial_revision_request_identity"]
        == hashlib.sha256(
            ProductionArtifactStore.canonical_json_bytes(revision_identity_payload)
        ).hexdigest()
    )
    assert request.web_search is False
    assert len(world.assembled) == len(world.rendered) == 1
    assert result.revision["element_before"] != result.revision["element_after"]
    old_content = await world.world.store.read_bytes(world.base.canonical_blob_id)
    assert hashlib.sha256(old_content).hexdigest() == world.base_sha256
    new_content = await world.world.store.read_json(result.artifact.canonical_blob_id)
    assert new_content["diagrams"] == world.base_payload["diagrams"]  # type: ignore[index]
    assert (
        result.artifact.metadata["evidence_pack_hash"] == world.base.metadata["evidence_pack_hash"]
    )
    assert result.previous_publication_artifact_id is not None


@pytest.mark.asyncio
async def test_e2b_targeted_revision_currently_stores_identical_canonical_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Characterize the missing no-change guard without changing the E2b service."""
    proposal = _proposal("E001")
    targeted = proposal.model_copy(update={"tables": (proposal.tables[0],), "diagrams": ()})
    wire = _proposal_to_wire(targeted)
    world = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, wire)),
    )

    result = await world.service.revise(**_revision_args(world))
    revised_payload = await world.world.store.read_json(result.artifact.canonical_blob_id)

    assert result.artifact.id != world.base.id
    assert ProductionArtifactStore.canonical_json_bytes(revised_payload) == (
        ProductionArtifactStore.canonical_json_bytes(world.base_payload)
    )


@pytest.mark.asyncio
async def test_targeted_revision_can_remove_one_table_and_keep_its_siblings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, "NO USEFUL ENRICHMENT")),
    )
    args = _revision_args(world)
    args["action"] = EditorialEnrichmentRevisionAction.REMOVE_ELEMENT
    args["instruction"] = "Remove this table because it adds no analytic value."

    result = await world.service.revise(**args)
    assert result.artifact.canonical_blob_id is not None
    revised_payload = await world.world.store.read_json(result.artifact.canonical_blob_id)

    assert result.outcome is EditorialEnrichmentRevisionOutcome.REVISED
    assert result.revision["element_after"] is None
    assert revised_payload["tables"] == []
    assert len(revised_payload["diagrams"]) == 1
    assert len(world.world.gateway.calls) == 1
    request = world.world.gateway.calls[0][0]
    assert request.prompt_template_version == EDITORIAL_ENRICHMENT_REVISION_PROMPT_VERSION
    assert "remove_element" in json.loads(request.text)["instructions"]


@pytest.mark.asyncio
async def test_targeted_revision_can_remove_one_diagram_and_keep_its_siblings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, "NO USEFUL ENRICHMENT")),
    )
    args = _revision_args(world)
    args.update(
        {
            "element_kind": EditorialEnrichmentElementKind.DIAGRAM,
            "element_key": "infection_chain",
            "action": EditorialEnrichmentRevisionAction.REMOVE_ELEMENT,
        }
    )

    result = await world.service.revise(**args)
    revised_payload = await world.world.store.read_json(result.artifact.canonical_blob_id)

    assert result.outcome is EditorialEnrichmentRevisionOutcome.REVISED
    assert result.revision["element_after"] is None
    assert len(revised_payload["tables"]) == 1
    assert revised_payload["diagrams"] == []


@pytest.mark.asyncio
async def test_revision_rejects_trivial_diagram_through_shared_block_validator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    anchor = "ExampleRAT downloads the payload and starts execution."

    def propose_trivial_diagram(request: ModelRequest) -> ModelExecution:
        prompt = json.loads(request.text)
        fact = next(
            record
            for record in prompt["admitted_evidence_pack"]["narrative_evidence"]
            if record.get("value") == anchor
        )
        wire = _diagram_wire_for_quality(
            (
                ("rat", "ExampleRAT", "unknown"),
                ("payload", "Payload", "unknown"),
                ("execution", "Execution", "unknown"),
            ),
            (("rat", "payload", "downloads"), ("payload", "execution", "starts")),
            evidence_handle=str(fact["handle"]),
            key="infection_chain",
        )
        return _succeeded_text(request, wire)

    world = await _revision_harness(
        monkeypatch,
        _RecordingGateway(propose_trivial_diagram),
        anchor=anchor,
    )
    args = _revision_args(world)
    args.update(
        {
            "element_kind": EditorialEnrichmentElementKind.DIAGRAM,
            "element_key": "infection_chain",
            "action": EditorialEnrichmentRevisionAction.DETAIL_DIAGRAM,
        }
    )

    with pytest.raises(EditorialEnrichmentRevisionValidationError) as rejected:
        await world.service.revise(**args)

    assert any(
        item["reason_code"] == "editorial_enrichment_diagram_trivial"
        for item in rejected.value.rejections
    )


@pytest.mark.asyncio
async def test_collection_access_policy_blocks_revision_before_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collection = SourceCollection(
        subject_id=_SUBJECT_ID,
        edition_id=uuid4(),
        requested_url="https://restricted.example/report",
        proposed_role=SourceRole.PRIMARY,
        external_llm_allowed=False,
    )
    world = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, _table_revision_wire())),
        collection=collection,
    )

    with pytest.raises(ValueError, match="editorial_enrichment_revision_policy_blocked"):
        await world.service.revise(**_revision_args(world))

    assert world.world.gateway.calls == []


@pytest.mark.asyncio
async def test_stale_base_and_changed_hash_are_typed_conflicts_without_model_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stale = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, _table_revision_wire())),
    )
    newer = ProductionArtifact(
        production_run_id=stale.world.run.id,
        subject_id=stale.world.snapshot.subject_id,
        stage=ProductionArtifactStage.EDITORIAL_ENRICHMENT,
        version=2,
        input_hash=stale.input_hash,
        canonical_blob_id=stale.base.canonical_blob_id,
    )
    stale.artifacts.artifacts.append(newer)
    with pytest.raises(revision_module.EditorialEnrichmentRevisionConflictError) as stale_error:
        await stale.service.revise(**_revision_args(stale))
    assert stale_error.value.code == "editorial_enrichment_stale_base"
    assert stale.world.gateway.calls == []

    changed_hash = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, _table_revision_wire())),
    )
    changed_args = _revision_args(changed_hash)
    changed_args["base_canonical_sha256"] = "0" * 64
    with pytest.raises(revision_module.EditorialEnrichmentRevisionConflictError):
        await changed_hash.service.revise(**changed_args)
    assert changed_hash.world.gateway.calls == []


@pytest.mark.asyncio
async def test_revision_api_maps_stale_base_to_http_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _ConflictingRevisionService:
        async def revise(self, **_kwargs: object) -> None:
            from cti_app.application.production_editorial_enrichment import (
                EditorialEnrichmentRevisionConflictError,
            )

            raise EditorialEnrichmentRevisionConflictError("base changed")

    monkeypatch.setattr(
        production_api,
        "_production_enrichment_revision_service",
        lambda _request: _ConflictingRevisionService(),
    )
    request = production_api.EditorialEnrichmentRevisionRequest(
        base_artifact_id=uuid4(),
        base_version=1,
        base_input_hash="a" * 64,
        base_canonical_sha256="b" * 64,
        element_kind=EditorialEnrichmentElementKind.TABLE,
        element_key="tools_table",
        action=EditorialEnrichmentRevisionAction.IMPROVE_TABLE,
        instruction="Improve readability.",
    )

    with pytest.raises(HTTPException) as conflict:
        await production_api.revise_editorial_enrichment_artifact(
            _SUBJECT_ID, request, SimpleNamespace()
        )

    assert conflict.value.status_code == 409
    assert conflict.value.detail["code"] == "editorial_enrichment_stale_base"  # type: ignore[index]


def test_revision_service_factory_reuses_collection_media_archiver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import cti_app.config as config_module

    media_archiver = object()
    state = SimpleNamespace(
        production_artifact_store=object(),
        publication_render_service=object(),
        uow_factory=object(),
        model_gateway=object(),
        collection_service=SimpleNamespace(source_media_archiver=media_archiver),
    )

    class _CapturingEnrichmentService:
        def __init__(self, **kwargs: Any) -> None:
            self.source_media_archiver = kwargs["source_media_archiver"]

    monkeypatch.setattr(
        config_module,
        "get_settings",
        lambda: SimpleNamespace(production_editorial_resource_search_enabled=False),
    )
    monkeypatch.setattr(
        production_api, "ProductionEditorialEnrichmentService", _CapturingEnrichmentService
    )
    monkeypatch.setattr(production_api, "EditorialEnrichmentService", lambda *_args: object())
    monkeypatch.setattr(production_api, "D2DiagramCompiler", lambda: object())
    monkeypatch.setattr(production_api, "AnalyticChartRenderer", lambda: object())
    monkeypatch.setattr(
        production_api,
        "ProductionEditorialEnrichmentRevisionService",
        lambda **kwargs: SimpleNamespace(enrichment_service=kwargs["enrichment_service"]),
    )

    request = cast(Any, SimpleNamespace(app=SimpleNamespace(state=state)))
    revision_service = production_api._production_enrichment_revision_service(request)

    assert revision_service.enrichment_service.source_media_archiver is media_archiver


@pytest.mark.asyncio
async def test_revision_needs_new_evidence_persists_l7b_resource_need(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    needs_wire = (
        "NEEDS N009\nKIND: TECHNICAL_ANALYSIS\n"
        "REASON: A protocol detail is absent from the admitted evidence.\n"
        "QUERY_HINT: ExampleRAT protocol detail\nEND NEEDS"
    )
    world = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, needs_wire)),
    )

    result = await world.service.revise(**_revision_args(world))

    assert result.outcome is EditorialEnrichmentRevisionOutcome.NEEDS_NEW_EVIDENCE
    assert result.revision["resource_need"]["kind"] == "TECHNICAL_ANALYSIS"  # type: ignore[index]
    stored = await world.world.store.read_json(result.artifact.canonical_blob_id)
    assert len(stored["resource_needs"]) == 1  # type: ignore[arg-type]
    assert stored["diagrams"] == world.base_payload["diagrams"]  # type: ignore[index]
    assert len(world.world.gateway.calls) == 1
    assert world.world.gateway.calls[0][0].web_search is False


@pytest.mark.asyncio
async def test_revision_surfaces_validator_rejections_and_rejects_oversized_instruction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invalid = _proposal("E999").model_copy(update={"diagrams": ()})
    world = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, _proposal_to_wire(invalid))),
    )
    with pytest.raises(EditorialEnrichmentRevisionValidationError) as rejected:
        await world.service.revise(**_revision_args(world))
    assert rejected.value.rejections
    assert any("evidence" in item["reason_code"] for item in rejected.value.rejections)

    oversized = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, _table_revision_wire())),
    )
    args = _revision_args(oversized)
    args["instruction"] = "x" * 2001
    with pytest.raises(ValueError, match="editorial_enrichment_revision_instruction_invalid"):
        await oversized.service.revise(**args)
    assert oversized.world.gateway.calls == []


@pytest.mark.asyncio
async def test_revision_rejects_ioc_republication_through_shared_block_validator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def propose_ioc_list(request: ModelRequest) -> ModelExecution:
        prompt = json.loads(request.text)
        technical = prompt["admitted_evidence_pack"]["technical_evidence"]
        handles = {
            str(record["value"]): str(record["handle"])
            for record in technical
            if record.get("kind") == EvidenceKind.INDICATOR.value
        }
        wire = _ioc_table_wire(
            (
                ("203.0.113.5", "IP", handles["203.0.113.5"]),
                ("198.51.100.7", "IP", handles["198.51.100.7"]),
            ),
            table_key="tools_table",
        )
        return _succeeded_text(request, wire)

    world = await _revision_harness(
        monkeypatch,
        _RecordingGateway(propose_ioc_list),
        indicators=(
            _confirmed_ioc("203.0.113.5", "C2 endpoint 203.0.113.5"),
            _confirmed_ioc("198.51.100.7", "Update server 198.51.100.7"),
        ),
    )

    with pytest.raises(EditorialEnrichmentRevisionValidationError) as rejected:
        await world.service.revise(**_revision_args(world))

    assert any(
        item["reason_code"] == "editorial_enrichment_table_ioc_republication"
        for item in rejected.value.rejections
    )
    assert len(world.world.gateway.calls) == 1


def _real_run_evidence_pack() -> EditorialEnrichmentEvidencePackV1:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    base = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    source_ref = base.resolve_handle("E001")
    # These handle texts are synthetic; the fixture's real handle IDs are E011, E013, E014,
    # E018, E023, E026, and E029.
    labels = {
        "E029": (
            "Appareil compromis interrogeant l'emplacement blockchain récupère les données "
            "de routage C2 Transaction Bitcoin contenant des données de routage C2 encodées"
        ),
        "E011": (
            "Transaction Bitcoin contenant des données de routage C2 encodées données "
            "récupérées puis décodées Données C2 décodées permet la connexion à "
            "l'infrastructure récupérée Infrastructure hors chaîne"
        ),
        "E023": "La documentation décrit le fonctionnement général des BDD.",
        "E013": "Les wallets opérateurs et les resolver contracts sont suivis on-chain.",
        "E014": "Des appels JSON-RPC sortants sont observables côté endpoint.",
        "E018": "Une limite analytique qui ne figure dans aucune ligne du tableau.",
        "E026": "Les chaînes de financement et les historiques de mise à jour sont rapprochés.",
    }
    annotation_sections = (
        {"section_index": 0, "paragraphs": []},
        {"section_index": 1, "paragraphs": []},
        {
            "section_index": 2,
            "paragraphs": [
                {
                    "anchor": "section:2:paragraph:0001",
                    "text": (
                        "Le blockchain dead drop s'appuie sur MITRE ATT&CK T1102.002 et "
                        "Web Service: Dead Drop Resolver."
                    ),
                }
            ],
        },
        {"section_index": 3, "paragraphs": []},
        {
            "section_index": 4,
            "paragraphs": [
                {
                    "anchor": "section:4:paragraph:0001",
                    "text": "Les appels JSON-RPC sortants sont observables côté endpoint.",
                }
            ],
        },
    )
    handles = tuple(labels)
    assert set(handles) == {"E011", "E013", "E014", "E018", "E023", "E026", "E029"}
    return EditorialEnrichmentEvidencePackV1(
        publication_language="fr",
        # Synthetic paragraph text satisfies the fixture's exact anchor and text checks.
        current_synthesis={
            "lead": [
                {
                    "anchor": "lead:0001",
                    "text": (
                        "Le Ministry of Intelligence iranien utilise une couche de résolution "
                        "C2 via Bitcoin OP_RETURN."
                    ),
                }
            ],
            "sections": annotation_sections,
        },
        narrative_evidence=tuple(
            {"handle": handle, "context": labels[handle]} for handle in handles
        ),
        technical_evidence=(),
        reserve_evidence=(),
        source_pair_relations=(),
        _handle_to_ref={handle: source_ref for handle in handles},
    )


def _chainalysis_enrichment_inputs() -> tuple[
    ProductionExtractionV1,
    ProductionSynthesisV1,
    EditorialEnrichmentEvidencePackV1,
    tuple[EditorialFigureCatalogEntry, ...],
]:
    snapshot = _snapshot()
    contexts = {
        "E004": "La part des activités blockchain dead drop attribuées selon le type d'acteur.",
        "E008": "Les cybercriminels représentent l'essentiel de l'activité jusqu'au début de 2024.",
        "E013": (
            "Les acteurs liés à des États représentent deux tiers des nouvelles activités "
            "au T2 2026."
        ),
        "E020": (
            "Acteurs soupçonnés liés au MOI. The origin of an event is not in this excerpt, "
            "and it has not been independently established for this report."
        ),
        "E022": (
            "Transaction Bitcoin stocke des données de routage C2 encodées; le malware récupère "
            "ces données. The report describes this event as part of an observed sequence."
        ),
        "E025": ("Récupération par le malware puis bascule vers la compromission hors chaîne."),
        "E034": (
            "Malware poursuit l'opération hors chaîne après récupération. The operator "
            "describes this as the following stage."
        ),
    }
    facts = tuple(
        ExtractionFactV1(
            category="infrastructure",
            value=context,
            attack_id=None,
            context=context,
            evidence_quote=context,
            evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
            source_document_ids=(_DOCUMENT_ID,),
        )
        for context in contexts.values()
    )
    extraction = _extraction(facts=facts, input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    base = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    refs = extraction_evidence_refs_v1(extraction)
    pack = replace(
        base,
        publication_language="fr",
        narrative_evidence=tuple(
            {"handle": handle, "context": context} for handle, context in contexts.items()
        ),
        technical_evidence=(),
        _handle_to_ref=dict(zip(contexts, refs, strict=True)),
    )
    inventory = _figure_inventory(
        extraction,
        figure_label="Blockchain dead drop activity by actor type",
        source_caption="Attributed blockchain dead drop activity by actor type",
        alt_text="Quarterly activity by actor type",
    )
    catalog = tuple(
        replace(entry, handle="F031")
        for entry in build_editorial_figure_catalog(extraction, inventory)
    )
    return extraction, synthesis, pack, catalog


def _top_wire_block(wire: str, header: str) -> str:
    kind = header.split()[0]
    lines = wire.splitlines()
    start = lines.index(header)
    end = next(index for index in range(start, len(lines)) if lines[index] == f"END {kind}")
    return "\n".join(lines[start : end + 1])


def test_real_run_wire_fixture_keeps_evidence_backed_enrichments_and_needs() -> None:
    wire = (Path(__file__).parent / "fixtures" / "real_run_enrichment_2026-10-03.txt").read_text(
        encoding="utf-8"
    )

    parsed = parse_editorial_enrichment_proposal_wire(wire, _real_run_evidence_pack())

    assert parsed.proposal is not None
    assert [item.key for item in parsed.proposal.tables] == ["detection_pivots"]
    table = parsed.proposal.tables[0]
    assert table.purpose.evidence_handles == ("E013", "E014", "E026")
    assert any(
        warning.startswith("editorial_enrichment_purpose_evidence_trimmed:TABLE:T001:E018")
        for warning in parsed.warnings
    )
    assert [item.key for item in parsed.proposal.diagrams] == ["iran_bitcoin_bdd_flow"]
    diagram = parsed.proposal.diagrams[0]
    assert diagram.kind.value == "network_flow"
    assert [node.role.value for node in diagram.nodes] == [
        "data_artifact",
        "victim",
        "data_artifact",
        "infrastructure",
    ]
    assert [edge.relation_type for edge in diagram.edges] == [
        DiagramRelationType.FACTUAL,
        DiagramRelationType.FACTUAL,
        DiagramRelationType.FACTUAL,
    ]
    assert not any(
        item.reason_code.startswith("editorial_enrichment_diagram_relation_")
        for item in parsed.rejections
    )
    assert not any(
        "editorial_enrichment_relation_type_normalized:" in item for item in parsed.warnings
    )
    assert [item.key for item in parsed.proposal.resource_needs] == ["N001"]
    assert len(parsed.proposal.annotations) == 7
    assert {item.paragraph_anchor for item in parsed.proposal.annotations} == {
        "lead:0001",
        "section:2:paragraph:0001",
        "section:4:paragraph:0001",
    }
    assert "editorial_enrichment_duplicate_local_block_id" not in {
        item.reason_code for item in parsed.rejections
    }


def test_real_attempt1_rejects_unknown_question_and_publication_blocks_individually() -> None:
    _extraction_value, _synthesis_value, pack, _catalog = _chainalysis_enrichment_inputs()
    wire = (
        Path(__file__).parent / "fixtures" / "editorial_enrichment_attempt1_first_call.txt"
    ).read_text(encoding="utf-8")

    parsed = parse_editorial_enrichment_proposal_wire(wire, pack)

    assert parsed.proposal is not None
    assert [item.key for item in parsed.proposal.diagrams] == ["bitcoin_c2_offchain_flow"]
    assert "editorial_enrichment_inline_source_handles_removed" in parsed.transformations
    assert "E022" not in parsed.proposal.diagrams[0].purpose.scope
    assert "E025" not in parsed.proposal.diagrams[0].purpose.scope
    assert len(parsed.rejections) == 3
    assert {item.reason_code for item in parsed.rejections} == {
        "editorial_enrichment_unexpected_block_kind"
    }
    assert {
        "editorial_enrichment_unexpected_block_kind:QUESTION:Q001",
        "editorial_enrichment_unexpected_block_kind:PUBLICATION:U001",
        "editorial_enrichment_unexpected_block_kind:PUBLICATION:U002",
    } <= set(parsed.warnings)


def test_real_attempt2_normalizes_direction_and_keeps_distinct_source_figure() -> None:
    extraction, synthesis, pack, catalog = _chainalysis_enrichment_inputs()
    wire = (
        Path(__file__).parent / "fixtures" / "editorial_enrichment_attempt2_first_call.txt"
    ).read_text(encoding="utf-8")

    parsed = parse_editorial_enrichment_proposal_wire(wire, pack, figure_catalog=catalog)

    assert parsed.proposal is not None
    assert parsed.proposal.diagrams == ()
    assert "editorial_enrichment_inline_source_handles_removed" in parsed.transformations
    assert [item.figure_handle for item in parsed.proposal.figures] == ["F031"]
    assert "editorial_enrichment_diagram_direction_normalized" in parsed.transformations
    assert any(
        item.reason_code == "editorial_enrichment_diagram_relation_without_endpoint_support"
        for item in parsed.rejections
    )
    assert any(
        item.reason_code == "editorial_enrichment_diagram_rejected_after_relation_filter"
        for item in parsed.rejections
    )
    assert any(
        warning.startswith("editorial_enrichment_diagram_rejected_after_relation_filter:D001:")
        for warning in parsed.warnings
    )
    assert "editorial_enrichment_diagram_direction_requires_top_to_bottom" not in {
        item.reason_code for item in parsed.rejections
    }
    assert not any(
        item.reason_code == "editorial_enrichment_source_figure_preferred_over_reconstruction"
        for item in parsed.rejections
    )
    validated = validate_editorial_enrichment_proposal(
        parsed.proposal,
        pack,
        extraction,
        synthesis,
        figure_catalog=catalog,
        warnings=parsed.warnings,
    )
    assert validated.diagrams == ()
    assert len(validated.source_figures) == 1


def test_diagram_with_two_rejected_relations_is_dropped_as_one_block(monkeypatch) -> None:
    _extraction, _synthesis, pack, catalog = _chainalysis_enrichment_inputs()
    wire = (
        Path(__file__).parent / "fixtures" / "editorial_enrichment_attempt2_first_call.txt"
    ).read_text(encoding="utf-8")

    def without_child(text: str, header: str, terminator: str) -> str:
        lines = text.splitlines()
        start = lines.index(header)
        end = lines.index(terminator, start)
        return "\n".join((*lines[:start], *lines[end + 1 :]))

    wire = without_child(wire, "NODE N001", "END NODE")
    wire = without_child(wire, "RELATION L001", "END RELATION")
    assert sum(line.startswith("NODE N") for line in wire.splitlines()) == 4
    assert sum(line.startswith("RELATION L") for line in wire.splitlines()) == 3

    strict_rejection = enrichment_module._edge_projection_rejection

    def reject_two_relations(diagram, edge, evidence_pack):
        if edge.source_node_id == "bitcoin_transaction" or edge.target_node_id == "c2_data":
            return "editorial_enrichment_diagram_relation_text_not_supported"
        return strict_rejection(diagram, edge, evidence_pack)

    monkeypatch.setattr(enrichment_module, "_edge_projection_rejection", reject_two_relations)
    parsed = parse_editorial_enrichment_proposal_wire(wire, pack, figure_catalog=catalog)

    assert parsed.proposal is not None
    assert parsed.proposal.diagrams == ()
    assert [item.figure_handle for item in parsed.proposal.figures] == ["F031"]
    reasons = [item.reason_code for item in parsed.rejections]
    assert reasons.count("editorial_enrichment_diagram_relation_text_not_supported") == 2
    assert "editorial_enrichment_diagram_rejected_after_relation_filter" in reasons
    assert len(parsed.rejected_blocks) == 1
    assert parsed.rejected_blocks[0].kind == "DIAGRAM"
    assert parsed.rejected_blocks[0].block_id == "D001"
    assert "editorial_enrichment_diagram_relation_text_not_supported" in (
        parsed.rejected_blocks[0].reason_codes
    )
    assert any(
        warning.startswith("editorial_enrichment_diagram_rejected_after_relation_filter:D001:")
        for warning in parsed.warnings
    )


def test_redirected_source_figure_uses_canonical_source_and_drops_rejected_diagram() -> None:
    extraction, synthesis, pack, catalog = _chainalysis_enrichment_inputs()
    source = extraction.sources[0]
    entry = catalog[0]
    redirected_figure = entry.figure.model_copy(update={"source": f"{source.canonical_url}/"})
    redirected_catalog = (replace(entry, figure=redirected_figure),)
    wire = (
        Path(__file__).parent / "fixtures" / "editorial_enrichment_attempt2_first_call.txt"
    ).read_text(encoding="utf-8")

    parsed = parse_editorial_enrichment_proposal_wire(wire, pack, figure_catalog=redirected_catalog)

    assert parsed.proposal is not None
    assert parsed.proposal.diagrams == ()
    assert [item.figure_handle for item in parsed.proposal.figures] == ["F031"]
    assert any(
        item.reason_code == "editorial_enrichment_diagram_relation_without_endpoint_support"
        for item in parsed.rejections
    )

    validated = validate_editorial_enrichment_proposal(
        parsed.proposal,
        pack,
        extraction,
        synthesis,
        figure_catalog=redirected_catalog,
        warnings=parsed.warnings,
    )

    assert validated.diagrams == ()
    assert len(validated.source_figures) == 1
    assert validated.source_figures[0].source_url == source.canonical_url
    assert validated.source_figures[0].resolved_figure is not None
    assert validated.source_figures[0].resolved_figure.source == source.canonical_url


def test_final_validation_drops_only_the_invalid_repaired_sibling_block() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    catalog = build_editorial_figure_catalog(extraction, _figure_inventory(extraction))
    proposal_wire = _proposal_to_wire(_proposal("E001"))
    table_wire = _top_wire_block(proposal_wire, "TABLE T001").replace(
        "LIMITS: No additional tool behavior is documented.",
        "LIMITS: The table excludes operations under prefixes @@ and **.",
        1,
    )
    diagram_wire = _top_wire_block(proposal_wire, "DIAGRAM D001")
    invalid_figure = _figure_wire(extra="SOURCE_PAGE_URL: https://invented.example/source")
    first_pass = parse_editorial_enrichment_proposal_wire(
        "\n\n".join((table_wire, diagram_wire, invalid_figure)),
        pack,
        figure_catalog=catalog,
    )
    repair_pass = parse_editorial_enrichment_proposal_wire(
        _figure_wire(), pack, figure_catalog=catalog
    )

    assert first_pass.proposal is not None
    assert len(first_pass.proposal.tables) == 1
    assert len(first_pass.proposal.diagrams) == 1
    assert [(item.kind, item.block_id) for item in first_pass.rejected_blocks] == [
        ("FIGURE", "P001")
    ]
    merged, repaired, unexpected = enrichment_module._merge_repaired_editorial_enrichment_proposal(
        first_pass, repair_pass, first_pass.rejected_blocks
    )
    assert unexpected == ()
    assert repaired == (("FIGURE", "P001"),)
    assert merged.proposal is not None

    validation_rejections = []
    enrichment = validate_editorial_enrichment_proposal(
        merged.proposal,
        pack,
        extraction,
        synthesis,
        figure_catalog=catalog,
        accepted_blocks=merged.accepted_blocks,
        validation_rejections=validation_rejections,
    )

    assert enrichment.tables == ()
    assert len(enrichment.diagrams) == 1
    assert len(enrichment.source_figures) == 1
    assert len(validation_rejections) == 1
    rejection = validation_rejections[0]
    assert rejection.kind == "TABLE"
    assert rejection.block_id == "T001"
    assert rejection.proposal_key == "tools_table"
    assert "table:tools_table:purpose.knowledge_limits" in rejection.reason
    assert "plain_text_violation" in rejection.reason
    assert len(rejection.raw_sha256) == 64

    table_only = parse_editorial_enrichment_proposal_wire(table_wire, pack)
    assert table_only.proposal is not None
    empty_rejections = []
    empty = validate_editorial_enrichment_proposal(
        table_only.proposal,
        pack,
        extraction,
        synthesis,
        validation_rejections=empty_rejections,
    )
    assert empty.tables == empty.diagrams == empty.charts == empty.source_figures == ()
    assert len(empty_rejections) == 1


@pytest.mark.asyncio
async def test_final_validation_rejection_is_persisted_even_for_empty_enrichment() -> None:
    wire = (
        _top_wire_block(_proposal_to_wire(_proposal("E001")), "TABLE T001").replace(
            "LIMITS: No additional tool behavior is documented.",
            "LIMITS: The table excludes operations under prefixes @@ and **.",
            1,
        )
        + "\nTABLE MINIMUM NOT MET\n"
        "REASON: This test's only table is rejected for malformed limits.\n"
        "END TABLE MINIMUM NOT MET\nDIAGRAM OMITTED\n"
        "REASON: This test does not provide three distinct steps or relations.\n"
        "END DIAGRAM OMITTED"
    )
    world = _world(_RecordingGateway(lambda request: _succeeded_text(request, wire)))

    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
    assert result.table_count == result.diagram_count == result.source_figure_count == 0
    enrichment = world.writer.calls[0]["enrichment"]
    assert enrichment.tables == ()  # type: ignore[attr-defined]
    metadata = world.writer.calls[0]["metadata_extra"]
    wire_details = metadata["editorial_enrichment_wire_details"]  # type: ignore[index]
    rejection = wire_details["validation_rejections"][0]  # type: ignore[index]
    assert rejection["kind"] == "TABLE"
    assert rejection["block_id"] == "T001"
    assert "purpose.knowledge_limits" in rejection["reason"]
    assert "plain_text_violation" in rejection["reason"]
    assert wire_details["final_rejections"][-1] == rejection  # type: ignore[index]


def test_invalid_repair_output_is_dropped_without_losing_figure() -> None:
    _extraction_value, _synthesis_value, pack, catalog = _chainalysis_enrichment_inputs()
    first_wire = (
        Path(__file__).parent / "fixtures" / "editorial_enrichment_attempt2_first_call.txt"
    ).read_text(encoding="utf-8")
    repair_wire = (
        Path(__file__).parent / "fixtures" / "editorial_enrichment_attempt2_repair_call.txt"
    ).read_text(encoding="utf-8")
    # Keep the original accepted figure while making the diagram a real repair target.
    rejected_first_pass = first_wire.replace("PROFILE: FLOW", "PROFILE: INVALID", 1)
    first_pass = parse_editorial_enrichment_proposal_wire(
        rejected_first_pass, pack, figure_catalog=catalog
    )
    repair_pass = parse_editorial_enrichment_proposal_wire(
        repair_wire, pack, figure_catalog=catalog
    )

    assert repair_pass.proposal is None
    assert repair_pass.error_code == "editorial_enrichment_no_valid_blocks"
    assert "editorial_enrichment_missing_block_terminator_recovered" in (
        repair_pass.transformations
    )
    assert any(
        item.reason_code == "editorial_enrichment_diagram_relation_without_endpoint_support"
        for item in repair_pass.rejections
    )
    assert any(
        warning.startswith("editorial_enrichment_diagram_rejected_after_relation_filter:D001:")
        for warning in repair_pass.warnings
    )
    merged, repaired, unexpected = enrichment_module._merge_repaired_editorial_enrichment_proposal(
        first_pass, repair_pass, first_pass.rejected_blocks
    )

    assert unexpected == ()
    assert repaired == ()
    assert merged.proposal is not None
    assert merged.proposal.diagrams == ()
    assert len(merged.proposal.figures) == 1
    assert merged.proposal.figures[0].figure_handle == "F031"
    assert "editorial_enrichment_missing_block_terminator_recovered" in (merged.transformations)


def test_relation_type_synonyms_normalize_only_for_infection_chain() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    pack = build_editorial_enrichment_evidence_pack(
        snapshot,
        extraction,
        _synthesis(extraction),
    )
    wire = _proposal_to_wire(_proposal("E001"))
    infection_chain = wire.replace("RELATION_TYPE: factual", "RELATION_TYPE: sequence", 1)
    normalized = parse_editorial_enrichment_proposal_wire(infection_chain, pack)
    assert normalized.proposal is not None
    assert normalized.proposal.diagrams[0].edges[0].relation_type is DiagramRelationType.FACTUAL
    assert any("sequence->factual" in warning for warning in normalized.warnings)

    unknown = wire.replace("RELATION_TYPE: factual", "RELATION_TYPE: causal", 1)
    rejected = parse_editorial_enrichment_proposal_wire(unknown, pack)
    assert rejected.proposal is not None
    assert rejected.proposal.diagrams == ()
    assert "editorial_enrichment_diagram_relation_type_invalid" in {
        item.reason_code for item in rejected.rejections
    }


def test_diagram_node_role_defaults_with_warning_for_legacy_wire() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, _synthesis(extraction))
    wire = _proposal_to_wire(_proposal("E001")).replace("ROLE: unknown\n", "", 1)

    parsed = parse_editorial_enrichment_proposal_wire(wire, pack)

    assert parsed.proposal is not None
    assert parsed.proposal.diagrams[0].nodes[0].role is DiagramNodeRole.UNKNOWN
    assert any(
        warning.startswith("editorial_enrichment_diagram_node_role_missing:")
        for warning in parsed.warnings
    )


def test_diagram_node_rejects_role_outside_closed_vocabulary() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, _synthesis(extraction))
    wire = _proposal_to_wire(_proposal("E001")).replace("ROLE: unknown", "ROLE: analyst", 1)

    parsed = parse_editorial_enrichment_proposal_wire(wire, pack)

    assert parsed.proposal is not None
    assert parsed.proposal.diagrams == ()
    assert "editorial_enrichment_diagram_node_role_invalid" in {
        item.reason_code for item in parsed.rejections
    }


def test_purpose_evidence_trimming_preserves_unknown_handle_rejection() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    base = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    pack = replace(
        base,
        _handle_to_ref={**base._handle_to_ref, "E002": base.resolve_handle("E001")},
    )
    wire = _proposal_to_wire(_proposal("E001"))
    wire = wire.replace("PURPOSE_EVIDENCE: E001", "PURPOSE_EVIDENCE: E001, E002")

    parsed = parse_editorial_enrichment_proposal_wire(wire, pack)

    assert parsed.proposal is not None
    assert parsed.proposal.tables[0].purpose.evidence_handles == ("E001",)
    assert parsed.proposal.diagrams[0].purpose.evidence_handles == ("E001",)
    assert any("TABLE:T001:E002" in warning for warning in parsed.warnings)
    assert any("DIAGRAM:D001:E002" in warning for warning in parsed.warnings)
    unknown = parse_editorial_enrichment_proposal_wire(
        wire.replace("PURPOSE_EVIDENCE: E001, E002", "PURPOSE_EVIDENCE: E999", 1), pack
    )
    assert "editorial_enrichment_unknown_evidence_handle" in {
        item.reason_code for item in unknown.rejections
    }


def test_child_ids_are_parent_scoped_and_same_parent_duplicates_still_reject() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, _synthesis(extraction))
    wire = _proposal_to_wire(_proposal("E001"))
    wire = wire.replace("COLUMN C001_001", "COLUMN C001", 1)
    wire = wire.replace("COLUMN C001_002", "COLUMN", 1)
    generated = parse_editorial_enrichment_proposal_wire(wire, pack)
    assert generated.proposal is not None
    assert len(generated.proposal.tables[0].columns) == 2
    assert "editorial_enrichment_duplicate_local_block_id" not in {
        item.reason_code for item in generated.rejections
    }

    duplicated = (
        _proposal_to_wire(_proposal("E001"))
        .replace("COLUMN C001_001", "COLUMN C001", 1)
        .replace("COLUMN C001_002", "COLUMN C001", 1)
    )
    duplicate_result = parse_editorial_enrichment_proposal_wire(duplicated, pack)
    assert "editorial_enrichment_duplicate_local_block_id" in {
        item.reason_code for item in duplicate_result.rejections
    }


def test_repair_merge_cannot_reuse_an_accepted_top_level_id() -> None:
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, _synthesis(extraction))
    original_wire = _proposal_to_wire(_proposal("E001"))
    original_table = _top_wire_block(original_wire, "TABLE T001")
    duplicate_table = original_table.replace("KEY: tools_table", "KEY: repaired_tools_table", 1)
    first_pass = parse_editorial_enrichment_proposal_wire(
        f"{original_table}\n\n{duplicate_table}", pack
    )
    repair_pass = parse_editorial_enrichment_proposal_wire(duplicate_table, pack)

    assert first_pass.proposal is not None
    assert len(first_pass.rejected_blocks) == 1
    merged, repaired, _unexpected = enrichment_module._merge_repaired_editorial_enrichment_proposal(
        first_pass, repair_pass, first_pass.rejected_blocks
    )

    assert merged.proposal is not None
    assert [item.key for item in merged.proposal.tables] == ["tools_table"]
    assert repaired == ()
    assert "editorial_enrichment_duplicate_local_block_id" in {
        item.reason_code for item in merged.rejections
    }


@pytest.mark.asyncio
async def test_targeted_repair_is_single_call_versioned_and_reused_on_replay() -> None:
    valid_wire = _proposal_to_wire(_proposal("E001"))
    table = _top_wire_block(valid_wire, "TABLE T001")
    invalid_table = table.replace("PURPOSE_EVIDENCE: E001", "PURPOSE_EVIDENCE: E999", 1)
    first_pass = "\n\n".join(
        (
            invalid_table,
            _top_wire_block(valid_wire, "DIAGRAM D001"),
            "TABLE MINIMUM NOT MET\n"
            "REASON: Le cas de test ne documente pas deux questions tabulaires distinctes.\n"
            "END TABLE MINIMUM NOT MET",
        )
    )

    def respond(request: ModelRequest) -> ModelExecution:
        if request.prompt_template_id == "production-editorial-enrichment-repair":
            repair_payload = json.loads(request.text)
            assert [item["kind"] for item in repair_payload["rejected_blocks"]] == ["TABLE"]
            assert repair_payload["rejected_blocks"][0]["reason_codes"] == [
                "editorial_enrichment_unknown_evidence_handle"
            ]
            return _succeeded_text(request, table)
        return _succeeded_text(request, first_pass)

    world = _world(_RecordingGateway(respond))

    first = await _execute(world)
    second = await _execute(world)

    assert first.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
    assert first.table_count == first.diagram_count == 1
    assert first.model_calls == 3
    assert second.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
    assert second.model_calls == 0
    assert len(world.gateway.calls) == 3
    stored_call = world.writer.calls[0]
    assert stored_call["metadata_extra"]["repaired_block_count"] == 1  # type: ignore[index]
    assert stored_call["metadata_extra"]["editorial_enrichment_wire_details"]["rejections"]  # type: ignore[index]
    enrichment = stored_call["enrichment"]
    assert "editorial_enrichment_repair_blocks_repaired:1" in enrichment.warnings  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_resource_search_setting_is_preserved_through_enrichment_storage() -> None:
    valid_wire = _proposal_to_wire(_proposal("E001"))
    table = _top_wire_block(valid_wire, "TABLE T001")
    invalid_table = table.replace("PURPOSE_EVIDENCE: E001", "PURPOSE_EVIDENCE: E999", 1)
    first_pass = "\n\n".join(
        (
            invalid_table,
            _top_wire_block(valid_wire, "DIAGRAM D001"),
            "TABLE MINIMUM NOT MET\n"
            "REASON: Le cas de test ne documente pas deux questions tabulaires distinctes.\n"
            "END TABLE MINIMUM NOT MET",
        )
    )

    def respond(request: ModelRequest) -> ModelExecution:
        if request.prompt_template_id == "production-editorial-enrichment-repair":
            return _succeeded_text(request, table)
        return _succeeded_text(request, first_pass)

    world = _world(_RecordingGateway(respond))
    writer = _LineageCheckingWriter(fail_first_store=True)
    world.writer = writer
    world.service._editorial_enrichment_service = writer
    world.service._resource_search_enabled = True

    with pytest.raises(RuntimeError, match="simulated_storage_failure"):
        await _execute(world)
    assert len(world.gateway.calls) == 3

    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
    assert result.model_calls == 0
    assert [request.prompt_template_id for request, _schema in world.gateway.calls] == [
        "production-editorial-enrichment",
        "production-editorial-enrichment-repair",
        "production-semantic-annotation",
    ]
    assert len(world.gateway.calls) == 3
    assert len(writer.calls) == 1


@pytest.mark.asyncio
async def test_rejected_diagram_does_not_discard_a_valid_source_figure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    valid_wire = _proposal_to_wire(_proposal("E001"))
    invalid_diagram = _top_wire_block(valid_wire, "DIAGRAM D001").replace(
        "RELATION_TYPE: factual", "RELATION_TYPE: causal", 1
    )
    first_wire = (
        f"{_figure_wire()}\n\n{invalid_diagram}\n\n"
        "TABLE MINIMUM NOT MET\n"
        "REASON: Le cas de test ne documente pas deux questions tabulaires distinctes.\n"
        "END TABLE MINIMUM NOT MET\nDIAGRAM OMITTED\n"
        "REASON: Le diagramme du cas de test échoue au contrôle de relation.\n"
        "END DIAGRAM OMITTED"
    )

    def respond(request: ModelRequest) -> ModelExecution:
        return _succeeded_text(
            request,
            invalid_diagram
            if request.prompt_template_id == "production-editorial-enrichment-repair"
            else first_wire,
        )

    world = _world(_RecordingGateway(respond))
    inventory = _figure_inventory(world.extraction)

    async def load_inventory(**_kwargs: object) -> SourceFigureInventoryResult:
        return inventory

    async def no_ingest(_inventory: SourceFigureInventoryResult) -> None:
        return None

    monkeypatch.setattr(enrichment_module, "load_archived_source_figure_inventory", load_inventory)
    monkeypatch.setattr(world.service, "_ingest_source_figures", no_ingest)

    result = await _execute(world)

    assert result.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
    assert result.diagram_count == 0
    assert result.source_figure_count == 1
    assert len(world.writer.calls) == 1
    enrichment = world.writer.calls[0]["enrichment"]
    assert len(enrichment.source_figures) == 1  # type: ignore[attr-defined]
    metadata = world.writer.calls[0]["metadata_extra"]
    wire_details = metadata["editorial_enrichment_wire_details"]  # type: ignore[index]
    assert wire_details["repair"]["blocks_repaired"] == 0  # type: ignore[index]
    assert any(
        item["reason_code"] == "editorial_enrichment_diagram_relation_type_invalid"
        for item in wire_details["final_rejections"]  # type: ignore[index]
    )


@pytest.mark.asyncio
async def test_enrichment_and_repair_prompts_keep_the_text_block_contract() -> None:
    world = _world(
        _RecordingGateway(lambda request: _succeeded_text(request, _empty_article_wire()))
    )
    result = await _execute(world)
    assert result.status is EditorialEnrichmentExecutionStatus.SUCCEEDED

    request = world.gateway.calls[0][0]
    prompt = json.loads(request.text)
    assert "ne produis pas de bloc QUESTION" in prompt["instructions"]
    assert "Do not return JSON" in prompt["instructions"]
    assert (
        "Qu'est-ce que le lecteur comprend mieux grâce à cet élément ?" in prompt["output_contract"]
    )
    assert "projected IOC values" in prompt["output_contract"]
    rejected_block = enrichment_module.EditorialEnrichmentRejectedBlock(
        kind="DIAGRAM",
        block_id="D001",
        scope_id="B000001",
        raw_text="DIAGRAM D001",
        raw_sha256="c" * 64,
        reason_codes=("editorial_enrichment_diagram_invalid",),
    )
    repair_request, _identity = enrichment_module.build_editorial_enrichment_repair_request(
        request,
        raw_output_sha256="a" * 64,
        rejected_blocks=(rejected_block,),
    )
    repair_prompt = json.loads(repair_request.text)
    assert "Do not return JSON" in repair_prompt["instructions"]
    assert "END NODE" in repair_prompt["instructions"]
    assert "END RELATION" in repair_prompt["instructions"]
    assert "END DIAGRAM" in repair_prompt["instructions"]
    assert (
        "Qu'est-ce que le lecteur comprend mieux grâce à cet élément ?"
        in repair_prompt["instructions"]
    )

    for prompt_text in (
        prompt["instructions"] + prompt["output_contract"],
        repair_prompt["instructions"] + repair_prompt["output_contract"],
    ):
        assert "JSON" not in prompt_text.replace("Do not return JSON", "")


@pytest.mark.asyncio
async def test_repair_failure_keeps_valid_siblings_and_all_rejected_blocks_can_be_empty() -> None:
    valid_wire = _proposal_to_wire(_proposal("E001"))
    table = _top_wire_block(valid_wire, "TABLE T001")
    invalid_sibling = table.replace("TABLE T001", "TABLE T002", 1).replace(
        "PURPOSE_EVIDENCE: E001", "PURPOSE_EVIDENCE: E999", 1
    )
    first_pass = "\n\n".join((valid_wire, invalid_sibling))

    def fail_repair(request: ModelRequest) -> ModelExecution:
        if request.prompt_template_id == "production-editorial-enrichment-repair":
            raise ModelGatewayError("repair unavailable")
        return _succeeded_text(request, first_pass)

    world = _world(_RecordingGateway(fail_repair))
    fallback = await _execute(world)
    assert fallback.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
    assert fallback.table_count == fallback.diagram_count == 1
    assert fallback.model_calls == 3
    assert fallback.details is not None
    assert fallback.details["repair"]["status"] == "failed"  # type: ignore[index]

    invalid_table = table.replace("PURPOSE_EVIDENCE: E001", "PURPOSE_EVIDENCE: E999", 1)
    invalid_diagram = _top_wire_block(valid_wire, "DIAGRAM D001").replace(
        "RELATION_TYPE: factual", "RELATION_TYPE: causal", 1
    )

    def unrepaired(request: ModelRequest) -> ModelExecution:
        if request.prompt_template_id == "production-editorial-enrichment-repair":
            return _succeeded_text(request, _empty_article_wire())
        return _succeeded_text(request, "\n\n".join((invalid_table, invalid_diagram)))

    rejected_world = _world(_RecordingGateway(unrepaired))
    rejected = await _execute(rejected_world)
    assert rejected.status is EditorialEnrichmentExecutionStatus.SUCCEEDED
    assert rejected.error_code is None
    assert rejected.model_calls == 3
    assert (rejected.table_count, rejected.diagram_count, rejected.source_figure_count) == (0, 0, 0)
    assert len(rejected_world.writer.calls) == 1
    metadata = rejected_world.writer.calls[0]["metadata_extra"]
    wire_details = metadata["editorial_enrichment_wire_details"]  # type: ignore[index]
    rejection_codes = {item["reason_code"] for item in wire_details["final_rejections"]}
    assert "editorial_enrichment_unknown_evidence_handle" in rejection_codes
    assert "editorial_enrichment_diagram_relation_type_invalid" in rejection_codes


def test_source_figure_inventory_warning_only_reports_pending_items() -> None:
    locator = SourceFigureLocatorV1(page=1)
    source = "https://example.test/figure.png"

    def figure(decision: SourceFigureDecision) -> ResolvedSourceFigureV1:
        digest = "a" * 64 if decision is SourceFigureDecision.ACCEPTED else None
        return ResolvedSourceFigureV1(
            figure_id=source_figure_id(
                source_document_id=_DOCUMENT_ID,
                sha256=digest,
                source=source,
                locator=locator,
            ),
            blob_id=uuid4() if digest is not None else None,
            sha256=digest,
            mime_type="image/png" if digest is not None else None,
            byte_size=128 if digest is not None else None,
            source_document_id=_DOCUMENT_ID,
            source=source,
            provenance="fixture",
            locator=locator,
            decision=decision,
            decision_reason="fixture decision",
        )

    excluded = SourceFigureInventoryResult(figures=(figure(SourceFigureDecision.REJECTED),))
    accepted = SourceFigureInventoryResult(figures=(figure(SourceFigureDecision.ACCEPTED),))
    pending = SourceFigureInventoryResult(figures=(figure(SourceFigureDecision.PENDING),))
    page_excerpt = SourceFigureInventoryResult(
        figures=(), warnings=("source_figure_pdf_page_excerpt_needed",)
    )
    oversized_source = SourceFigureInventoryResult(
        figures=(), warnings=("source_figure_source_exceeds_byte_limit",)
    )

    warning = "source_figure_inventory_contains_unresolved_items"
    assert warning not in enrichment_module._source_figure_inventory_warnings(excluded)
    assert warning not in enrichment_module._source_figure_inventory_warnings(accepted)
    assert warning in enrichment_module._source_figure_inventory_warnings(pending)
    assert warning in enrichment_module._source_figure_inventory_warnings(page_excerpt)
    assert warning in enrichment_module._source_figure_inventory_warnings(oversized_source)


def test_source_figure_inventory_diagnostics_report_decisions_and_bounded_truncation() -> None:
    source_url = "https://example.test/figure.png"
    locator = SourceFigureLocatorV1(
        page=2, original_asset_url=f"{source_url}?token=must-not-persist"
    )

    def figure(decision: SourceFigureDecision, reason: str, index: int) -> ResolvedSourceFigureV1:
        accepted = decision is SourceFigureDecision.ACCEPTED
        digest = f"{index:x}" * 64 if accepted else None
        selected_locator = replace(locator, figure_label=f"Candidate {index}")
        return ResolvedSourceFigureV1(
            figure_id=source_figure_id(
                source_document_id=_DOCUMENT_ID,
                sha256=digest,
                source=source_url,
                locator=selected_locator,
            ),
            blob_id=UUID(int=index) if accepted else None,
            sha256=digest,
            mime_type="image/png" if accepted else None,
            byte_size=256 if accepted else None,
            source_document_id=_DOCUMENT_ID,
            source=source_url,
            provenance="fixture",
            locator=selected_locator,
            decision=decision,
            decision_reason=reason,
        )

    figures = (
        figure(SourceFigureDecision.ACCEPTED, "matched_archived_blob", 1),
        figure(SourceFigureDecision.REJECTED, "decorative_asset", 2),
        figure(SourceFigureDecision.PENDING, "image_not_in_local_archive", 3),
    )
    inventory = SourceFigureInventoryResult(
        figures=figures,
        truncated=True,
        truncated_count=2,
        max_figures=1,
        truncated_decision_counts={"accepted": 1, "pending": 1},
        truncated_reason_counts={
            "accepted": {"inventory_max_figure_limit": 1},
            "pending": {"image_bytes_not_in_blob_store": 1},
        },
        truncated_candidates=(
            SourceFigureTruncationDiagnostic(
                source_document_id=_DOCUMENT_ID,
                page=3,
                section="body",
                figure_label="Candidate 4",
                candidate_decision="accepted",
                candidate_reason="inventory_max_figure_limit",
            ),
        ),
    )
    catalog = tuple(
        EditorialFigureCatalogEntry(
            handle=f"F{index:03d}",
            source_role="primary",
            editorial_role="technical",
            figure=item,
            metadata=SourceFigureCatalogMetadata(),
        )
        for index, item in enumerate(figures, start=1)
    )

    diagnostic = build_source_figure_inventory_diagnostics(inventory, catalog)

    assert diagnostic["version"] == "source-figure-inventory-diagnostics-v3-prelimit-rejections"
    assert diagnostic["counts"] == {
        "accepted": 2,
        "rejected": 1,
        "pending": 2,
        "truncated": 2,
        "rejected_before_limit": 1,
        "max_figures": 1,
    }
    assert diagnostic["reasons"] == {
        "accepted": {
            "matched_archived_blob": 1,
            "inventory_max_figure_limit": 1,
        },
        "rejected": {"decorative_asset": 1},
        "pending": {
            "image_not_in_local_archive": 1,
            "image_bytes_not_in_blob_store": 1,
        },
    }
    assert diagnostic["pending"][0]["handle"] == "F003"
    assert diagnostic["pending"][0]["archived_location"] == source_url
    assert diagnostic["truncation"]["candidates"][0]["candidate_reason"] == (
        "inventory_max_figure_limit"
    )
    assert diagnostic["rejected_before_limit"]["by_reason"] == {"decorative_asset": 1}
    assert diagnostic["accepted_not_selected"][0]["handle"] == "F001"


def test_translated_diagram_labels_are_grounded_by_their_cited_english_evidence() -> None:
    # Real 2026-10-05 output: French labels over English evidence were all rejected
    # as endpoint_unsupported because no label token appeared in the record.
    snapshot = _snapshot()
    extraction = _extraction(input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    english = {
        "handle": "E001",
        "context": "The device sends an RPC request to the contract and then it is from "
        "the contract that the malware reads the address of the C2 server.",
    }
    translated_pack = replace(pack, narrative_evidence=(english,), technical_evidence=())
    wire = _proposal_to_wire(_proposal("E001"))
    wire = wire.replace("LABEL: ExampleRAT", "LABEL: Machine compromise", 1)
    wire = wire.replace("LABEL: Execution", "LABEL: Serveur hors chaîne", 1)
    wire = wire.replace("LABEL: launches", "LABEL: interroge puis contacte", 1)

    result = parse_editorial_enrichment_proposal_wire(wire, translated_pack)

    assert result.proposal is not None
    assert len(result.proposal.diagrams) == 1


def _common_revision_service(harness: SimpleNamespace) -> ProductionSynthesisRevisionService:
    return ProductionSynthesisRevisionService(
        synthesis_service=SimpleNamespace(_uow_factory=harness.service._enrichment._uow_factory),
        synthesis_persistence=cast(Any, None),
        enrichment_persistence=cast(Any, None),
        publication_render_service=cast(Any, None),
        enrichment_revision_service=harness.service,
    )


def _common_enrichment_request(
    harness: SimpleNamespace,
    *,
    element_kind: EditorialEnrichmentElementKind,
    operation: TargetedEditorialRevisionOperation,
    element_key: str | None,
    placement: TargetedEditorialRevisionPlacement | None = None,
    instruction: str = "Make only this enrichment element more useful.",
) -> TargetedEditorialRevisionRequest:
    return TargetedEditorialRevisionRequest(
        subject_id=harness.world.snapshot.subject_id,
        base_artifact_id=harness.base.id,
        base_version=harness.base.version,
        base_input_hash=harness.input_hash,
        base_canonical_sha256=harness.base_sha256,
        target=TargetedEditorialRevisionTarget(
            kind=TargetedEditorialRevisionTargetKind.ENRICHMENT_ELEMENT,
            element_kind=element_kind,
            element_key=element_key,
            placement=placement,
        ),
        operation=operation,
        instruction=instruction,
        mode=TargetedEditorialRevisionMode.EXISTING_EVIDENCE_ONLY,
        requester="test-analyst",
    )


def _registered_section_placement(harness: SimpleNamespace) -> TargetedEditorialRevisionPlacement:
    from cti_app.application.production_synthesis_revision import _section_id

    section = production_synthesis_to_json(harness.world.synthesis)["sections"][0]
    return TargetedEditorialRevisionPlacement(
        TargetedEditorialRevisionPlacementKind.AFTER_SECTION,
        section_id=_section_id(section),
    )


def _canonical_enrichment_with_family_sibling(
    harness: SimpleNamespace,
    kind: EditorialEnrichmentElementKind,
) -> Any:
    from cti_app.domain.production_editorial_enrichment import (
        ChartKind,
        ChartPointV1,
        ChartSpecV1,
        EditorialAnalyticPurposeV1,
    )

    enrichment = editorial_enrichment_from_json(harness.base_payload)
    if kind is EditorialEnrichmentElementKind.TABLE:
        original = enrichment.tables[0]
        assert original.purpose is not None
        sibling = replace(
            original,
            key="sibling_tools_table",
            title="Additional documented observations",
            purpose=replace(
                original.purpose,
                question="Which additional observation is recorded?",
                comprehension_gain="A separate table block groups the additional observation.",
            ),
        )
        enrichment = replace(enrichment, tables=(*enrichment.tables, sibling))
    elif kind is EditorialEnrichmentElementKind.DIAGRAM:
        original = enrichment.diagrams[0]
        assert original.purpose is not None
        sibling = replace(
            original,
            key="sibling_infection_chain",
            title="Additional observed sequence",
            caption="A second view of the documented execution step.",
            purpose=replace(
                original.purpose,
                question="What additional sequence is established?",
                comprehension_gain="A separate diagram groups the additional sequence.",
            ),
        )
        enrichment = replace(enrichment, diagrams=(*enrichment.diagrams, sibling))
    elif kind is EditorialEnrichmentElementKind.CHART:
        evidence_refs = enrichment.tables[0].rows[0].evidence_refs
        first_chart = ChartSpecV1(
            key="revision_timeline",
            kind=ChartKind.TIMELINE,
            title="Reported activity timeline",
            caption="One source observation.",
            placement=EnrichmentPlacementV1(kind=EnrichmentPlacementKind.AFTER_LEAD),
            purpose=EditorialAnalyticPurposeV1(
                question="When was the reported activity observed?",
                available_data="The source records one dated observation.",
                comprehension_gain="A timeline places the observation on a date axis.",
                scope="Only the observation in the admitted source.",
                evidence_refs=evidence_refs,
                knowledge_limits="No events between observations are inferred.",
                placement_reason="Place after the lead that introduces the activity.",
            ),
            points=(
                ChartPointV1(
                    label="ExampleRAT activity",
                    date="2026-08-25",
                    series="Reported activity",
                    evidence_refs=evidence_refs,
                ),
            ),
        )
        sibling = replace(
            first_chart,
            key="sibling_revision_timeline",
            title="Additional reported activity timeline",
            purpose=replace(
                first_chart.purpose,
                question="What additional date is documented?",
                comprehension_gain="A separate timeline presents the additional date.",
            ),
        )
        enrichment = replace(enrichment, charts=(first_chart, sibling))
    else:
        catalog = build_editorial_figure_catalog(
            harness.world.extraction, harness.inventory_state.value
        )
        assert len(catalog) >= 2
        assert harness.evidence_pack.registered_anchor_ids is not None
        anchor_block_id = min(harness.evidence_pack.registered_anchor_ids, key=str)
        first_wire = _figure_wire(
            handle=catalog[0].handle,
            purpose_question="What does the first source visual establish?",
            placement="after_paragraph",
            anchor_block_id=anchor_block_id,
        )
        second_wire = _figure_wire(
            handle=catalog[1].handle,
            caption="Alternative documented source visual",
            purpose_question="What additional visual evidence is present?",
            placement="after_paragraph",
            anchor_block_id=anchor_block_id,
        ).replace("FIGURE P001", "FIGURE P002", 1)
        parsed = parse_editorial_enrichment_proposal_wire(
            f"{first_wire}\n\n{second_wire}",
            harness.evidence_pack,
            figure_catalog=catalog,
        )
        assert parsed.proposal is not None
        selected = validate_editorial_enrichment_proposal(
            parsed.proposal,
            harness.evidence_pack,
            harness.world.extraction,
            harness.world.synthesis,
            figure_catalog=catalog,
        )
        enrichment = replace(
            enrichment,
            source_figures=selected.source_figures,
            figure_decisions=selected.figure_decisions,
        )

    canonical_payload = editorial_enrichment_to_json(enrichment)
    canonical_enrichment = editorial_enrichment_from_json(canonical_payload)
    canonical_payload = editorial_enrichment_to_json(canonical_enrichment)
    artifact = replace(
        harness.base,
        canonical_blob_id=harness.world.store.put(canonical_payload),
    )
    harness.artifacts.artifacts = [
        artifact if item.id == harness.base.id else item for item in harness.artifacts.artifacts
    ]
    harness.base = artifact
    harness.base_payload = canonical_payload
    harness.base_sha256 = hashlib.sha256(
        ProductionArtifactStore.canonical_json_bytes(canonical_payload)
    ).hexdigest()
    return canonical_enrichment


@pytest.mark.parametrize(
    "kind",
    [
        EditorialEnrichmentElementKind.TABLE,
        EditorialEnrichmentElementKind.DIAGRAM,
        EditorialEnrichmentElementKind.CHART,
        EditorialEnrichmentElementKind.FIGURE,
    ],
)
@pytest.mark.asyncio
async def test_targeted_rewrite_preserves_same_family_siblings(
    monkeypatch: pytest.MonkeyPatch,
    kind: EditorialEnrichmentElementKind,
) -> None:
    harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, "unused")),
        include_figure=kind is EditorialEnrichmentElementKind.FIGURE,
        include_second_figure=kind is EditorialEnrichmentElementKind.FIGURE,
    )
    base = _canonical_enrichment_with_family_sibling(harness, kind)
    field_name = {
        EditorialEnrichmentElementKind.TABLE: "tables",
        EditorialEnrichmentElementKind.DIAGRAM: "diagrams",
        EditorialEnrichmentElementKind.CHART: "charts",
        EditorialEnrichmentElementKind.FIGURE: "source_figures",
    }[kind]
    original_items = getattr(base, field_name)
    target, sibling = original_items
    replacement = (
        replace(target, title="Revised targeted block")
        if kind
        in {
            EditorialEnrichmentElementKind.TABLE,
            EditorialEnrichmentElementKind.DIAGRAM,
            EditorialEnrichmentElementKind.CHART,
        }
        else replace(target, caption="Revised targeted figure caption")
    )
    candidate = replace(base, **{field_name: (replacement,)})

    revised = replace_target(
        base,
        candidate,
        element_kind=kind,
        element_key=target.key,
    )
    revised_payload = editorial_enrichment_to_json(revised)
    original_payload = editorial_enrichment_to_json(base)
    revised_by_key = {item["key"]: item for item in revised_payload[field_name]}

    assert set(revised_by_key) == {target.key, sibling.key}
    assert revised_by_key[sibling.key] == next(
        item for item in original_payload[field_name] if item["key"] == sibling.key
    )
    assert revised_by_key[target.key] != next(
        item for item in original_payload[field_name] if item["key"] == target.key
    )


@pytest.mark.parametrize(
    "kind",
    [
        EditorialEnrichmentElementKind.TABLE,
        EditorialEnrichmentElementKind.DIAGRAM,
        EditorialEnrichmentElementKind.CHART,
        EditorialEnrichmentElementKind.FIGURE,
    ],
)
@pytest.mark.asyncio
async def test_targeted_delete_removes_only_the_requested_family_key(
    monkeypatch: pytest.MonkeyPatch,
    kind: EditorialEnrichmentElementKind,
) -> None:
    harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, "unused")),
        include_figure=kind is EditorialEnrichmentElementKind.FIGURE,
        include_second_figure=kind is EditorialEnrichmentElementKind.FIGURE,
    )
    base = _canonical_enrichment_with_family_sibling(harness, kind)
    field_name = {
        EditorialEnrichmentElementKind.TABLE: "tables",
        EditorialEnrichmentElementKind.DIAGRAM: "diagrams",
        EditorialEnrichmentElementKind.CHART: "charts",
        EditorialEnrichmentElementKind.FIGURE: "source_figures",
    }[kind]
    target, sibling = getattr(base, field_name)

    deleted = remove_target(
        base,
        element_kind=kind,
        element_key=target.key,
    )
    deleted_payload = editorial_enrichment_to_json(deleted)
    original_payload = editorial_enrichment_to_json(base)

    assert [item["key"] for item in deleted_payload[field_name]] == [sibling.key]
    assert deleted_payload[field_name][0] == next(
        item for item in original_payload[field_name] if item["key"] == sibling.key
    )


@pytest.mark.parametrize("deleted_kind", ("table", "diagram", "chart", "source_figure"))
@pytest.mark.asyncio
async def test_restore_does_not_resurrect_any_explicit_delete_family(
    monkeypatch: pytest.MonkeyPatch,
    deleted_kind: str,
) -> None:
    harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, "unexpected")),
        include_figure=True,
    )
    history = await _install_stale_enrichment_restore_history(
        harness,
        mode="deleted",
        deleted_kind=deleted_kind,
    )
    source_payload = await harness.world.store.read_json(history["source"].canonical_blob_id)
    deleted_entry = next(
        item for item in history["deleted"].metadata["revision"].items() if item[0] == "operation"
    )
    assert (
        deleted_entry[1]
        == {
            "table": "delete_table",
            "diagram": "delete_diagram",
            "chart": "delete_chart",
            "source_figure": "delete_source_figure",
        }[deleted_kind]
    )

    result = await harness.service.restore_stale_enrichment_blocks(
        **_stale_enrichment_restore_args(harness), actor="analyst@example.test"
    )
    restored_payload = await harness.world.store.read_json(result.artifact.canonical_blob_id)
    field_name = {
        "table": "tables",
        "diagram": "diagrams",
        "chart": "charts",
        "source_figure": "source_figures",
    }[deleted_kind]
    deleted_key = source_payload[field_name][0]["key"]

    assert deleted_key not in {item["key"] for item in restored_payload[field_name]}


async def _simulate_repair_rebase_with_uncontextualized_fact(
    harness: SimpleNamespace,
) -> None:
    """Model the verified artifacts emitted by an IOC repair that grows extraction."""
    world = harness.world
    previous_base = harness.base
    previous_extraction_artifact = world.extraction_artifact
    previous_synthesis_artifact = world.synthesis_artifact

    source = world.extraction.sources[0]
    added_fact = ExtractionFactV1(
        category="infection_chain",
        value="Additional repaired extraction item",
        attack_id=None,
        context="",
        evidence_quote="Additional source-backed extraction quote.",
        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
        source_document_ids=(source.source_document_id,),
    )
    world.extraction = replace(
        world.extraction,
        sources=(replace(source, facts=(*source.facts, added_fact)), *world.extraction.sources[1:]),
    )
    extraction_hash = canonical_extraction_hash(world.extraction)
    world.synthesis = replace(world.synthesis, extraction_hash=extraction_hash)
    world.extraction_artifact = replace(
        previous_extraction_artifact,
        id=uuid4(),
        version=previous_extraction_artifact.version + 1,
        input_hash=extraction_hash,
        canonical_blob_id=world.store.put(production_extraction_to_json(world.extraction)),
    )
    world.synthesis_artifact = replace(
        previous_synthesis_artifact,
        id=uuid4(),
        version=previous_synthesis_artifact.version + 1,
        input_hash=extraction_hash,
        canonical_blob_id=world.store.put(production_synthesis_to_json(world.synthesis)),
    )

    rebased_enrichment = replace(
        editorial_enrichment_from_json(harness.base_payload),
        production_input_hash=world.synthesis.production_input_hash,
        extraction_hash=extraction_hash,
        synthesis_hash=canonical_synthesis_hash(world.synthesis),
    )
    rebased_payload = editorial_enrichment_to_json(rebased_enrichment)
    rebased_input_hash = compute_input_hash(
        {
            "policy": "editorial-enrichment-lineage-rebase-v1",
            "source_input_hash": previous_base.input_hash,
            "extraction_hash": extraction_hash,
            "synthesis_hash": canonical_synthesis_hash(world.synthesis),
            "relevance_projection_hash": None,
        }
    )
    rebased_base = replace(
        previous_base,
        id=uuid4(),
        version=previous_base.version + 1,
        input_hash=rebased_input_hash,
        canonical_blob_id=world.store.put(rebased_payload),
        metadata={
            **previous_base.metadata,
            "extraction_hash": extraction_hash,
            "synthesis_hash": canonical_synthesis_hash(world.synthesis),
            "relevance_projection_hash": None,
            "lineage_rebased": True,
            "input_artifacts": {
                "extraction_artifact_id": str(world.extraction_artifact.id),
                "relevance_projection_artifact_id": None,
                "synthesis_artifact_id": str(world.synthesis_artifact.id),
            },
        },
    )
    replaced_ids = {
        previous_extraction_artifact.id: world.extraction_artifact,
        previous_synthesis_artifact.id: world.synthesis_artifact,
        previous_base.id: rebased_base,
    }
    harness.artifacts.artifacts = [
        replaced_ids.get(artifact.id, artifact) for artifact in harness.artifacts.artifacts
    ]
    harness.base = rebased_base
    harness.base_payload = rebased_payload
    harness.input_hash = rebased_base.input_hash
    harness.stored_input_hash = rebased_base.input_hash
    harness.base_sha256 = hashlib.sha256(
        ProductionArtifactStore.canonical_json_bytes(rebased_payload)
    ).hexdigest()

    from cti_app.application.editorial_workspace.service import EditorialWorkspaceService

    async with harness.service._enrichment._uow_factory() as uow:  # type: ignore[attr-defined]
        workspace_record = await EditorialWorkspaceService(
            uow_factory=harness.service._enrichment._uow_factory,  # type: ignore[attr-defined,arg-type]
            artifact_store=world.store,  # type: ignore[arg-type]
        ).snapshot_record_in_uow(uow, world.snapshot.subject_id)
    current_pack = build_editorial_enrichment_evidence_pack(
        world.snapshot,
        world.extraction,
        world.synthesis,
        workspace_record=workspace_record,
    )
    harness.current_evidence_pack_hash = editorial_enrichment_evidence_pack_hash(current_pack)
    harness.current_input_hash = compute_editorial_enrichment_input_hash(
        extraction=world.extraction,
        synthesis=world.synthesis,
        evidence_pack_hash=harness.current_evidence_pack_hash,
        access_policy_hash=str(rebased_base.metadata["access_policy_hash"]),
        projection_hash=None,
        source_figure_inventory_hash=str(rebased_base.metadata["source_figure_inventory_hash"]),
    )


def _replace_rebased_base_metadata(harness: SimpleNamespace, **updates: Any) -> None:
    base = harness.base
    updated = replace(base, metadata={**base.metadata, **updates})
    harness.artifacts.artifacts = [
        updated if item.id == base.id else item for item in harness.artifacts.artifacts
    ]
    harness.base = updated


@pytest.mark.asyncio
async def test_enrichment_revision_uses_only_current_reasoned_source_waivers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, _table_revision_wire())),
    )
    world = harness.world
    source_url = "https://example.test/failed-counter-analysis"
    failure_code = "extraction_source_output_invalid"
    extraction = replace(
        world.extraction,
        omitted_sources=(
            ProductionExtractionOmissionV1(
                canonical_url=source_url,
                tier=ProductionReferenceTier.SUPPORTING,
                collection_state=CollectionState.ARCHIVED,
                reason=ProductionExtractionOmissionReason.SOURCE_EXTRACTION_FAILED,
                error_code=failure_code,
            ),
        ),
    )
    reference_source = ProductionReferenceSourceV1(
        canonical_url=source_url,
        tier=ProductionReferenceTier.SUPPORTING,
        kind=ProductionReferenceKind.PUBLICATION,
        role=SourceRole.PRIMARY,
        title="Failed counter analysis",
        publisher="Test publisher",
        published_at=None,
        source_collection_id=None,
        source_document_id=uuid4(),
        discovery_candidate_ids=(),
        collection_state=CollectionState.ARCHIVED,
        content_sha256="f" * 64,
        relevance_reason=None,
        proposed_by_model=False,
        eligible_for_extraction=True,
        editorial_role=ProductionEditorialRole.COUNTER_ANALYSIS,
    )
    references = ProductionReferenceCorpusV1(
        schema_version=1,
        subject_id=world.snapshot.subject_id,
        research_date=world.snapshot.research_date,
        production_input_hash=world.snapshot.input_hash,
        research_status=ProductionReferenceResearchStatus.COMPLETED,
        sources=(reference_source,),
        warnings=(),
    )
    context = (
        world.run,
        world.snapshot,
        harness.base,
        harness.base_payload,
        None,
        harness.reference_artifact,
        world.extraction_artifact,
        None,
        world.synthesis_artifact,
        None,
    )
    failures, waivers = await harness.service._critical_source_assessment(
        context, extraction, references
    )
    assert failures == (extraction.omitted_sources[0],)
    assert waivers == ()

    repair_key = repair_key_for_source_extraction_failure(
        edition_id=world.run.edition_id,
        subject_id=world.run.subject_id,
        source_url=source_url,
        observed_artifact_id=world.extraction_artifact.id,
        observed_references_artifact_id=harness.reference_artifact.id,
        failure_code=failure_code,
    )
    current_waiver = ProductionRepairDecision(
        edition_id=world.run.edition_id,
        subject_id=world.run.subject_id,
        production_run_id=world.run.id,
        observed_artifact_id=world.extraction_artifact.id,
        observed_pipeline_generation=world.run.pipeline_generation,
        repair_key=repair_key,
        issue_kind=ProductionRepairIssueKind.SOURCE_EXTRACTION_FAILED,
        action=ProductionRepairAction.CONTINUE_WITHOUT_SOURCE,
        actor_id="test-analyst",
        reason="The failed counter analysis is acknowledged for this revision.",
        source_criticality=ProductionSourceCriticality.CRITICAL,
        criticality_reason=ProductionSourceCriticalityReason.COUNTER_ANALYSIS,
        failure_code=failure_code,
        criticality_policy_version=PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
    )
    harness.effective_repair_decisions[:] = [current_waiver]
    failures, waivers = await harness.service._critical_source_assessment(
        context, extraction, references
    )
    assert failures == ()
    assert waivers[0]["decision_id"] == str(current_waiver.id)
    assert waivers[0]["reason"] == current_waiver.reason

    harness.effective_repair_decisions[:] = [
        replace(current_waiver, observed_pipeline_generation=world.run.pipeline_generation + 1)
    ]
    failures, waivers = await harness.service._critical_source_assessment(
        context, extraction, references
    )
    assert failures == (extraction.omitted_sources[0],)
    assert waivers == ()


@pytest.mark.asyncio
async def test_rebased_enrichment_revision_reseals_current_hashes_for_followup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, _table_revision_wire())),
    )
    await _simulate_repair_rebase_with_uncontextualized_fact(harness)
    assert harness.current_evidence_pack_hash != harness.base.metadata["evidence_pack_hash"]

    request = _common_enrichment_request(
        harness,
        element_kind=EditorialEnrichmentElementKind.TABLE,
        operation=TargetedEditorialRevisionOperation.DELETE_TABLE,
        element_key="tools_table",
    )
    service = _common_revision_service(harness)
    result = await service.revise(request)

    assert result.refusal is None and result.artifact is not None
    assert result.artifact.input_hash == harness.current_input_hash
    assert result.artifact.metadata["evidence_pack_hash"] == harness.current_evidence_pack_hash
    assert result.artifact.metadata.get("lineage_rebased") is not True
    assert harness.world.gateway.calls == []

    harness.base = result.artifact
    harness.base_payload = editorial_enrichment_to_json(
        editorial_enrichment_from_json(
            await harness.world.store.read_json(result.artifact.canonical_blob_id)
        )
    )
    harness.base_sha256 = hashlib.sha256(
        await harness.world.store.read_bytes(result.artifact.canonical_blob_id)
    ).hexdigest()
    harness.input_hash = result.artifact.input_hash
    next_diagram_key = editorial_enrichment_from_json(harness.base_payload).diagrams[0].key
    next_request = _common_enrichment_request(
        harness,
        element_kind=EditorialEnrichmentElementKind.DIAGRAM,
        operation=TargetedEditorialRevisionOperation.DELETE_DIAGRAM,
        element_key=next_diagram_key,
    )
    preview = await harness.service.preview_targeted(next_request)
    assert preview.base_input_hash == result.artifact.input_hash


@pytest.mark.parametrize(
    "divergence",
    [
        "extraction_artifact_id",
        "projection_artifact_id",
        "extraction_hash",
        "synthesis_hash",
        "projection_hash",
        "access_policy_hash",
    ],
)
@pytest.mark.asyncio
async def test_rebased_enrichment_revision_conflicts_on_real_lineage_divergence(
    monkeypatch: pytest.MonkeyPatch,
    divergence: str,
) -> None:
    harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, _table_revision_wire())),
    )
    await _simulate_repair_rebase_with_uncontextualized_fact(harness)
    if divergence == "extraction_artifact_id":
        _replace_rebased_base_metadata(
            harness,
            input_artifacts={
                **harness.base.metadata["input_artifacts"],
                "extraction_artifact_id": str(uuid4()),
            },
        )
    elif divergence == "projection_artifact_id":
        _replace_rebased_base_metadata(
            harness,
            input_artifacts={
                **harness.base.metadata["input_artifacts"],
                "relevance_projection_artifact_id": str(uuid4()),
            },
        )
    elif divergence == "extraction_hash":
        _replace_rebased_base_metadata(harness, extraction_hash="0" * 64)
    elif divergence == "synthesis_hash":
        _replace_rebased_base_metadata(harness, synthesis_hash="0" * 64)
    elif divergence == "projection_hash":
        _replace_rebased_base_metadata(harness, relevance_projection_hash="0" * 64)
    elif divergence == "access_policy_hash":
        _replace_rebased_base_metadata(harness, access_policy_hash="0" * 64)
    request = _common_enrichment_request(
        harness,
        element_kind=EditorialEnrichmentElementKind.TABLE,
        operation=TargetedEditorialRevisionOperation.DELETE_TABLE,
        element_key="tools_table",
    )
    with pytest.raises(TargetedEditorialRevisionConflictError):
        await harness.service.preview_targeted(request)
    assert harness.world.gateway.calls == []


@pytest.mark.asyncio
async def test_rebased_enrichment_revision_accepts_additive_inventory_and_reseals_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, _table_revision_wire())),
        include_figure=True,
    )
    await _simulate_repair_rebase_with_uncontextualized_fact(harness)
    expanded_inventory = _inventory_with_second_figure(harness.inventory_state.value)
    harness.inventory_state.value = expanded_inventory
    request = _common_enrichment_request(
        harness,
        element_kind=EditorialEnrichmentElementKind.TABLE,
        operation=TargetedEditorialRevisionOperation.REWRITE_TABLE,
        element_key="tools_table",
    )

    result = await _common_revision_service(harness).revise(request)

    assert result.refusal is None and result.artifact is not None
    assert result.artifact.metadata["source_figure_inventory_hash"] == (
        expanded_inventory.functional_hash()
    )
    expected_input_hash = compute_editorial_enrichment_input_hash(
        extraction=harness.world.extraction,
        synthesis=harness.world.synthesis,
        evidence_pack_hash=str(result.artifact.metadata["evidence_pack_hash"]),
        access_policy_hash=str(result.artifact.metadata["access_policy_hash"]),
        projection_hash=None,
        source_figure_inventory_hash=expanded_inventory.functional_hash(),
        resource_search_enabled=False,
    )
    assert result.artifact.input_hash == expected_input_hash
    assert len(harness.world.gateway.calls) == 1


@pytest.mark.asyncio
async def test_non_rebased_enrichment_keeps_strict_evidence_pack_fence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, _table_revision_wire())),
    )
    await _simulate_repair_rebase_with_uncontextualized_fact(harness)
    assert harness.current_input_hash != harness.base.input_hash
    _replace_rebased_base_metadata(
        harness,
        lineage_rebased=False,
        evidence_pack_hash=harness.current_evidence_pack_hash,
    )
    request = _common_enrichment_request(
        harness,
        element_kind=EditorialEnrichmentElementKind.TABLE,
        operation=TargetedEditorialRevisionOperation.DELETE_TABLE,
        element_key="tools_table",
    )

    with pytest.raises(TargetedEditorialRevisionConflictError):
        await harness.service.preview_targeted(request)
    assert harness.world.gateway.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pending_reason", "pending_sha256"),
    [
        ("image_bytes_not_in_blob_store", None),
        ("image_not_in_local_archive", "f" * 64),
    ],
)
async def test_common_revision_accepts_archived_upgrade_and_additive_inventory(
    monkeypatch: pytest.MonkeyPatch,
    pending_reason: str,
    pending_sha256: str | None,
) -> None:
    harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, _table_revision_wire())),
    )
    original_inventory = _install_pending_archive_upgrade_base(
        harness, pending_reason=pending_reason, pending_sha256=pending_sha256
    )
    stored_inventory_hash = harness.base.metadata["source_figure_inventory_hash"]
    expanded_inventory = _inventory_with_second_figure(original_inventory, page=1)
    harness.inventory_state.value = expanded_inventory

    assert stored_inventory_hash != original_inventory.functional_hash()
    assert stored_inventory_hash != expanded_inventory.functional_hash()
    assert expanded_inventory.functional_hash() != stored_inventory_hash

    request = _common_enrichment_request(
        harness,
        element_kind=EditorialEnrichmentElementKind.TABLE,
        operation=TargetedEditorialRevisionOperation.REWRITE_TABLE,
        element_key="tools_table",
    )
    service = _common_revision_service(harness)
    preview = await harness.service.preview_targeted(request)
    result = await service.revise(request)
    replay = await service.revise(request)

    assert preview.base_input_hash == harness.base.input_hash
    assert result.refusal is None and result.artifact is not None
    assert replay.artifact is not None and replay.artifact.id == result.artifact.id
    expected_current_input_hash = compute_editorial_enrichment_input_hash(
        extraction=harness.world.extraction,
        synthesis=harness.world.synthesis,
        evidence_pack_hash=str(result.artifact.metadata["evidence_pack_hash"]),
        access_policy_hash=str(result.artifact.metadata["access_policy_hash"]),
        projection_hash=None,
        source_figure_inventory_hash=expanded_inventory.functional_hash(),
        resource_search_enabled=False,
    )
    assert result.artifact.input_hash == expected_current_input_hash
    assert harness.base.input_hash == harness.stored_input_hash
    assert result.artifact.metadata["revision"]["base_input_hash"] == harness.stored_input_hash
    assert len(harness.world.gateway.calls) == 1
    assert result.artifact.metadata["source_figure_inventory_hash"] == (
        expanded_inventory.functional_hash()
    )
    catalogued = {
        record["figure_id"]: record["figure_handle"]
        for record in result.artifact.metadata["source_figure_provenance_diagnostics"]
        if record["stage"] == "catalogued"
    }
    assert catalogued == {
        str(original_inventory.figures[0].figure_id): "F001",
        str(expanded_inventory.figures[1].figure_id): "F002",
    }
    assert stored_inventory_hash != result.artifact.metadata["source_figure_inventory_hash"]


@pytest.mark.asyncio
async def test_catalog_reconciles_pending_figure_to_unique_archived_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, _table_revision_wire())),
    )
    archived_inventory = _install_pending_archive_upgrade_base(harness)
    accepted = archived_inventory.figures[0]
    rejected_id = source_figure_id(
        source_document_id=accepted.source_document_id,
        sha256="c" * 64,
        source=accepted.source,
        locator=accepted.locator,
    )
    rejected = accepted.model_copy(
        update={
            "figure_id": rejected_id,
            "blob_id": None,
            "sha256": "c" * 64,
            "decision": SourceFigureDecision.REJECTED,
            "decision_reason": "duplicate_perceptual_hash",
        }
    )
    current_inventory = replace(
        archived_inventory,
        figures=(rejected,),
        catalog_metadata={
            rejected_id: archived_inventory.catalog_metadata[accepted.figure_id]
        },
        provenance_diagnostics=(
            SourceFigureProvenanceDiagnostic(
                stage=SourceFigureProvenanceStage.DISCOVERED,
                source_document_id=rejected.source_document_id,
                figure_id=rejected_id,
            ),
            SourceFigureProvenanceDiagnostic(
                stage=SourceFigureProvenanceStage.REJECTED_EDITORIAL,
                source_document_id=rejected.source_document_id,
                figure_id=rejected_id,
                reason_code="duplicate_perceptual_hash",
            ),
        ),
    )

    catalog, current_hash = ProductionEditorialEnrichmentRevisionService._catalog_for_base_artifact(
        base_artifact=harness.base,
        extraction=harness.world.extraction,
        inventory=current_inventory,
    )

    assert current_hash == current_inventory.functional_hash()
    assert len(catalog) == 1
    assert catalog[0].figure.figure_id == rejected_id
    assert catalog[0].figure.decision is SourceFigureDecision.REJECTED
    assert catalog[0].handle == "F001"


@pytest.mark.asyncio
async def test_catalog_preserves_same_id_pending_figure_rejected_for_same_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, _table_revision_wire())),
    )
    _install_pending_archive_upgrade_base(harness, pending_reason="navigation_landmark")
    pending_inventory = harness.inventory_state.value
    pending = pending_inventory.figures[0]
    rejected = pending.model_copy(
        update={
            "decision": SourceFigureDecision.REJECTED,
            "decision_reason": "navigation_landmark",
        }
    )
    current_inventory = replace(
        pending_inventory,
        figures=(rejected,),
        provenance_diagnostics=(
            SourceFigureProvenanceDiagnostic(
                stage=SourceFigureProvenanceStage.DISCOVERED,
                source_document_id=rejected.source_document_id,
                figure_id=rejected.figure_id,
            ),
            SourceFigureProvenanceDiagnostic(
                stage=SourceFigureProvenanceStage.REJECTED_EDITORIAL,
                source_document_id=rejected.source_document_id,
                figure_id=rejected.figure_id,
                reason_code="navigation_landmark",
            ),
        ),
    )

    catalog, current_hash = ProductionEditorialEnrichmentRevisionService._catalog_for_base_artifact(
        base_artifact=harness.base,
        extraction=harness.world.extraction,
        inventory=current_inventory,
    )

    assert current_hash == current_inventory.functional_hash()
    assert len(catalog) == 1
    assert catalog[0].figure.figure_id == pending.figure_id
    assert catalog[0].figure.decision is SourceFigureDecision.REJECTED
    assert catalog[0].handle == "F001"


@pytest.mark.asyncio
async def test_catalog_ignores_unarchived_pending_figure_when_pending_reason_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, _table_revision_wire())),
    )
    _install_pending_archive_upgrade_base(
        harness, pending_reason="image_not_in_local_archive"
    )
    pending_inventory = harness.inventory_state.value
    pending = pending_inventory.figures[0]
    current = pending.model_copy(
        update={
            "decision_reason": "collection_failed",
        }
    )
    current_inventory = replace(pending_inventory, figures=(current,))

    catalog, current_hash = ProductionEditorialEnrichmentRevisionService._catalog_for_base_artifact(
        base_artifact=harness.base,
        extraction=harness.world.extraction,
        inventory=current_inventory,
    )

    assert current_hash == current_inventory.functional_hash()
    assert len(catalog) == 1
    assert catalog[0].figure.figure_id == pending.figure_id
    assert catalog[0].figure.decision is SourceFigureDecision.PENDING
    assert catalog[0].figure.decision_reason == "collection_failed"


@pytest.mark.asyncio
async def test_catalog_ignores_unarchived_figure_without_locator_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, _table_revision_wire())),
    )
    _install_pending_archive_upgrade_base(
        harness, pending_reason="image_not_in_local_archive"
    )
    pending_inventory = harness.inventory_state.value
    pending = pending_inventory.figures[0]
    changed_locator = SourceFigureLocatorV1(
        page=pending.locator.page,
        section="Changed source section",
        figure_label=pending.locator.figure_label,
        original_asset_url=pending.locator.original_asset_url,
    )
    rejected = pending.model_copy(
        update={
            "figure_id": source_figure_id(
                source_document_id=pending.source_document_id,
                sha256=pending.sha256,
                source=pending.source,
                locator=changed_locator,
            ),
            "locator": changed_locator,
            "decision": SourceFigureDecision.REJECTED,
            "decision_reason": "related_content_card",
        }
    )
    metadata = dict(pending_inventory.catalog_metadata)
    metadata[rejected.figure_id] = metadata.pop(pending.figure_id)
    current_inventory = replace(
        pending_inventory,
        figures=(rejected,),
        catalog_metadata=metadata,
        provenance_diagnostics=(
            SourceFigureProvenanceDiagnostic(
                stage=SourceFigureProvenanceStage.DISCOVERED,
                source_document_id=rejected.source_document_id,
                figure_id=rejected.figure_id,
            ),
            SourceFigureProvenanceDiagnostic(
                stage=SourceFigureProvenanceStage.REJECTED_EDITORIAL,
                source_document_id=rejected.source_document_id,
                figure_id=rejected.figure_id,
                reason_code="related_content_card",
            ),
        ),
    )

    catalog, current_hash = ProductionEditorialEnrichmentRevisionService._catalog_for_base_artifact(
        base_artifact=harness.base,
        extraction=harness.world.extraction,
        inventory=current_inventory,
    )

    assert current_hash == current_inventory.functional_hash()
    assert len(catalog) == 1
    assert catalog[0].figure.figure_id == rejected.figure_id
    assert catalog[0].figure.decision is SourceFigureDecision.REJECTED
    assert catalog[0].figure.decision_reason == "related_content_card"


@pytest.mark.asyncio
async def test_catalog_ignores_unarchived_figure_rejected_for_new_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, _table_revision_wire())),
    )
    _install_pending_archive_upgrade_base(
        harness, pending_reason="image_not_in_local_archive"
    )
    pending_inventory = harness.inventory_state.value
    pending = pending_inventory.figures[0]
    rejected = pending.model_copy(
        update={
            "decision": SourceFigureDecision.REJECTED,
            "decision_reason": "navigation_landmark",
        }
    )
    current_inventory = replace(
        pending_inventory,
        figures=(rejected,),
        provenance_diagnostics=(
            SourceFigureProvenanceDiagnostic(
                stage=SourceFigureProvenanceStage.DISCOVERED,
                source_document_id=rejected.source_document_id,
                figure_id=rejected.figure_id,
            ),
            SourceFigureProvenanceDiagnostic(
                stage=SourceFigureProvenanceStage.REJECTED_EDITORIAL,
                source_document_id=rejected.source_document_id,
                figure_id=rejected.figure_id,
                reason_code="navigation_landmark",
            ),
        ),
    )

    catalog, current_hash = ProductionEditorialEnrichmentRevisionService._catalog_for_base_artifact(
        base_artifact=harness.base,
        extraction=harness.world.extraction,
        inventory=current_inventory,
    )

    assert current_hash == current_inventory.functional_hash()
    assert len(catalog) == 1
    assert catalog[0].figure.figure_id == pending.figure_id
    assert catalog[0].figure.decision is SourceFigureDecision.REJECTED
    assert catalog[0].figure.decision_reason == "navigation_landmark"


@pytest.mark.parametrize("changed_field", ["blob_id", "sha256"])
@pytest.mark.asyncio
async def test_catalog_conflicts_when_an_admitted_figure_blob_changes(
    monkeypatch: pytest.MonkeyPatch,
    changed_field: str,
) -> None:
    harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, _table_revision_wire())),
        include_figure=True,
    )
    inventory = harness.inventory_state.value
    admitted = inventory.figures[0]
    if changed_field == "blob_id":
        changed = admitted.model_copy(update={"blob_id": uuid4()})
    else:
        changed_sha256 = "e" * 64
        changed_id = source_figure_id(
            source_document_id=admitted.source_document_id,
            sha256=changed_sha256,
            source=admitted.source,
            locator=admitted.locator,
        )
        changed = admitted.model_copy(
            update={"figure_id": changed_id, "sha256": changed_sha256}
        )
    current_inventory = replace(
        inventory,
        figures=(changed,),
        catalog_metadata={changed.figure_id: inventory.catalog_metadata[admitted.figure_id]},
    )

    with pytest.raises(revision_module.EditorialEnrichmentRevisionConflictError):
        ProductionEditorialEnrichmentRevisionService._catalog_for_base_artifact(
            base_artifact=harness.base,
            extraction=harness.world.extraction,
            inventory=current_inventory,
        )


@pytest.mark.asyncio
async def test_catalog_falls_back_through_verified_enrichment_rebases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cti_app.application.editorial_enrichment_diagnostics import (
        SOURCE_FIGURE_DIAGNOSTIC_METADATA_KEYS,
    )

    harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, _table_revision_wire())),
    )
    source_inventory = harness.inventory_state.value
    root_artifact = harness.base
    missing_diagnostics = {
        key: value
        for key, value in root_artifact.metadata.items()
        if key not in SOURCE_FIGURE_DIAGNOSTIC_METADATA_KEYS
    }
    intermediate = replace(
        root_artifact,
        id=uuid4(),
        version=root_artifact.version + 1,
        metadata={
            **missing_diagnostics,
            "revision_rebase": {"from_artifact_id": str(root_artifact.id)},
        },
    )
    rebased = replace(
        intermediate,
        id=uuid4(),
        version=intermediate.version + 1,
        metadata={
            **intermediate.metadata,
            "revision_rebase": {"from_artifact_id": str(intermediate.id)},
        },
    )
    expanded_inventory = _inventory_with_second_figure(source_inventory)

    catalog, current_hash = ProductionEditorialEnrichmentRevisionService._catalog_for_base_artifact(
        base_artifact=rebased,
        extraction=harness.world.extraction,
        inventory=expanded_inventory,
        provenance_source_artifacts=(intermediate, root_artifact),
    )

    assert current_hash == expanded_inventory.functional_hash()
    assert catalog[0].figure.figure_id == source_inventory.figures[0].figure_id
    assert catalog[0].handle == "F001"
    assert catalog[1].figure.figure_id == expanded_inventory.figures[1].figure_id
    assert catalog[1].handle == "F002"


@pytest.mark.parametrize("change", ["modified", "disappeared"])
@pytest.mark.asyncio
async def test_common_revision_conflicts_when_an_admitted_figure_changes_or_disappears(
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, _table_revision_wire())),
        include_figure=True,
        legacy_v8_identity=True,
    )
    original_inventory = harness.inventory_state.value
    if change == "modified":
        changed_figure = original_inventory.figures[0].model_copy(update={"sha256": "a" * 64})
        harness.inventory_state.value = replace(original_inventory, figures=(changed_figure,))
    else:
        harness.inventory_state.value = replace(original_inventory, figures=())

    request = _common_enrichment_request(
        harness,
        element_kind=EditorialEnrichmentElementKind.TABLE,
        operation=TargetedEditorialRevisionOperation.REWRITE_TABLE,
        element_key="tools_table",
    )
    service = _common_revision_service(harness)
    with pytest.raises(TargetedEditorialRevisionConflictError):
        await harness.service.preview_targeted(request)
    with pytest.raises(TargetedEditorialRevisionConflictError):
        await service.revise(request)

    assert harness.world.gateway.calls == []


@pytest.mark.asyncio
async def test_common_revision_can_choose_a_figure_added_after_its_base_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def choose_late_figure(request: ModelRequest) -> ModelExecution:
        prompt = json.loads(request.text)
        assert len(prompt["figure_catalog"]) == 2
        assert prompt["figure_catalog"][0]["handle"] == "F001"
        assert prompt["figure_catalog"][0]["figure_label"] != ("Alternative ExampleRAT process map")
        assert prompt["figure_catalog"][1]["handle"] == "F002"
        assert prompt["figure_catalog"][1]["figure_label"] == (
            "Alternative ExampleRAT process map"
        )
        return _succeeded_text(
            request,
            _figure_wire(handle="F002", caption="Unadmitted late figure"),
        )

    harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(choose_late_figure),
        include_figure=True,
        legacy_v8_identity=True,
    )
    harness.inventory_state.value = _inventory_with_second_figure(harness.inventory_state.value)
    original = harness.base_payload["source_figures"][0]
    request = _common_enrichment_request(
        harness,
        element_kind=EditorialEnrichmentElementKind.FIGURE,
        operation=TargetedEditorialRevisionOperation.REPLACE_SOURCE_FIGURE,
        element_key=original["key"],
    )

    result = await _common_revision_service(harness).revise(request)

    assert result.artifact is not None
    assert result.refusal is None
    assert result.artifact.metadata["source_figure_inventory_hash"] == (
        harness.inventory_state.value.functional_hash()
    )
    selected = result.artifact.metadata["source_figure_provenance_diagnostics"]
    assert any(
        record["stage"] == "selected"
        and record["figure_id"] == str(harness.inventory_state.value.figures[1].figure_id)
        and record["blob_id"] == str(harness.inventory_state.value.figures[1].blob_id)
        and record["sha256"] == harness.inventory_state.value.figures[1].sha256
        for record in selected
    )
    assert len(harness.world.gateway.calls) == 1


@pytest.mark.parametrize("changed_input", ["extraction", "synthesis", "evidence"])
@pytest.mark.asyncio
async def test_common_revision_keeps_existing_extraction_synthesis_and_evidence_fences(
    monkeypatch: pytest.MonkeyPatch,
    changed_input: str,
) -> None:
    harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, _table_revision_wire())),
        legacy_v8_identity=True,
    )
    if changed_input == "extraction":
        changed_source = cast(
            ProductionSourceExtractionV1,
            replace(harness.world.extraction.sources[0], content_sha256="c" * 64),
        )
        changed_extraction = cast(
            ProductionExtractionV1,
            replace(harness.world.extraction, sources=(changed_source,)),
        )
        changed_synthesis = cast(
            ProductionSynthesisV1,
            replace(
                harness.world.synthesis,
                extraction_hash=canonical_extraction_hash(changed_extraction),
            ),
        )

        async def load_changed_extraction(*_args: object) -> ProductionExtractionV1:
            return changed_extraction

        async def load_changed_synthesis(*_args: object) -> ProductionSynthesisV1:
            return changed_synthesis

        monkeypatch.setattr(harness.world.service, "_load_extraction", load_changed_extraction)
        monkeypatch.setattr(harness.world.service, "_load_synthesis", load_changed_synthesis)
    elif changed_input == "synthesis":
        changed_synthesis = cast(
            ProductionSynthesisV1,
            replace(harness.world.synthesis, title="A changed synthesis title"),
        )

        async def load_changed_synthesis(*_args: object) -> ProductionSynthesisV1:
            return changed_synthesis

        monkeypatch.setattr(harness.world.service, "_load_synthesis", load_changed_synthesis)
    else:
        original_builder = revision_module.build_editorial_enrichment_evidence_pack

        def build_changed_evidence_pack(
            *args: Any, **kwargs: Any
        ) -> EditorialEnrichmentEvidencePackV1:
            pack = original_builder(*args, **kwargs)
            changed_synthesis_payload = dict(pack.current_synthesis)
            changed_synthesis_payload["title"] = "Changed admitted evidence"
            return replace(pack, current_synthesis=changed_synthesis_payload)

        monkeypatch.setattr(
            revision_module,
            "build_editorial_enrichment_evidence_pack",
            build_changed_evidence_pack,
        )

    request = _common_enrichment_request(
        harness,
        element_kind=EditorialEnrichmentElementKind.TABLE,
        operation=TargetedEditorialRevisionOperation.REWRITE_TABLE,
        element_key="tools_table",
    )
    service = _common_revision_service(harness)
    with pytest.raises(TargetedEditorialRevisionConflictError):
        await harness.service.preview_targeted(request)
    with pytest.raises(TargetedEditorialRevisionConflictError):
        await service.revise(request)
    assert harness.world.gateway.calls == []


def test_synthesis_revision_target_json_keeps_e1_identity_shape() -> None:
    target = TargetedEditorialRevisionTarget(kind=TargetedEditorialRevisionTargetKind.TITLE)

    assert target.to_json() == {
        "kind": "title",
        "stable_ids": [],
        "parent_id": None,
        "anchor_id": None,
        "insert_after": False,
    }


@pytest.mark.parametrize(
    ("kind", "key", "operation", "list_name"),
    [
        (
            EditorialEnrichmentElementKind.TABLE,
            "tools_table",
            TargetedEditorialRevisionOperation.DELETE_TABLE,
            "tables",
        ),
        (
            EditorialEnrichmentElementKind.DIAGRAM,
            "infection_chain",
            TargetedEditorialRevisionOperation.DELETE_DIAGRAM,
            "diagrams",
        ),
    ],
)
@pytest.mark.asyncio
async def test_common_delete_is_model_free_byte_local_and_rebuilds_publication(
    monkeypatch: pytest.MonkeyPatch,
    kind: EditorialEnrichmentElementKind,
    key: str,
    operation: TargetedEditorialRevisionOperation,
    list_name: str,
) -> None:
    harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, "unexpected")),
        include_target_annotations=kind is EditorialEnrichmentElementKind.DIAGRAM,
        indicators=(
            (
                _confirmed_ioc("203.0.113.5", "C2 endpoint 203.0.113.5"),
                _confirmed_ioc("198.51.100.7", "Update server 198.51.100.7"),
            )
            if kind is EditorialEnrichmentElementKind.TABLE
            else ()
        ),
        include_ioc_duplicate_table=kind is EditorialEnrichmentElementKind.TABLE,
    )
    service = _common_revision_service(harness)
    request = _common_enrichment_request(
        harness, element_kind=kind, operation=operation, element_key=key
    )
    synthesis_before_id = harness.world.synthesis_artifact.id
    synthesis_blob_id = harness.world.synthesis_artifact.canonical_blob_id
    assert synthesis_blob_id is not None
    synthesis_before = await harness.world.store.read_bytes(synthesis_blob_id)
    synthesis_before_sha256 = hashlib.sha256(synthesis_before).hexdigest()
    preview = await service.preview(request)
    result = await service.revise(request)

    assert preview.expected_model_calls == 0
    assert preview.stages_preserved == (
        "references",
        "extraction",
        "relevance_projection",
        "synthesis",
    )
    assert preview.stages_invalidated == ("publication",)
    assert result.refusal is None and result.artifact is not None
    assert harness.world.gateway.calls == []
    assert result.publication_artifact is not None
    assert len(harness.assembled) == len(harness.rendered) == 1
    synthesis_after = next(
        item
        for item in harness.artifacts.artifacts
        if item.stage is ProductionArtifactStage.SYNTHESIS
    )
    assert synthesis_after.id == synthesis_before_id
    assert synthesis_after.canonical_blob_id == synthesis_blob_id
    synthesis_after_bytes = await harness.world.store.read_bytes(synthesis_after.canonical_blob_id)
    assert hashlib.sha256(synthesis_after_bytes).hexdigest() == synthesis_before_sha256
    if kind is EditorialEnrichmentElementKind.TABLE:
        assert harness.base_payload["tables"][0]["title"] == "Projected IOC values"
        assert {row["cells"][0] for row in harness.base_payload["tables"][0]["rows"]} == {
            "203.0.113.5",
            "198.51.100.7",
        }
    expected = dict(harness.base_payload)
    expected[list_name] = [item for item in expected[list_name] if item.get("key") != key]
    if kind is EditorialEnrichmentElementKind.DIAGRAM:
        expected["annotations"] = [
            item
            for item in expected["annotations"]
            if not item["paragraph_anchor"].startswith(f"diagram:{key}:")
        ]
    result_bytes = await harness.world.store.read_bytes(result.artifact.canonical_blob_id)
    assert result_bytes == ProductionArtifactStore.canonical_json_bytes(expected)
    for untouched in set(expected) - {list_name}:
        if kind is EditorialEnrichmentElementKind.DIAGRAM and untouched == "annotations":
            continue
        assert expected[untouched] == harness.base_payload[untouched]
    if kind is EditorialEnrichmentElementKind.DIAGRAM:
        assert expected["annotations"] == [harness.base_payload["annotations"][1]]
    revision = result.artifact.metadata["revision"]
    assert revision["operation"] == operation.value
    assert revision["model_run_id"] is None
    assert revision["source_additions"] == []


@pytest.mark.asyncio
async def test_common_create_table_uses_deterministic_key_and_adds_only_one_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def draft_table(request: ModelRequest) -> ModelExecution:
        prompt = json.loads(request.text)
        assert prompt["current_editorial_enrichment"]["tables"][0]["key"] == "tools_table"
        assert "[" in prompt["stable_current_synthesis"]
        registered_section_ids = [
            paragraph["block_id"]
            for section in prompt["admitted_evidence_pack"]["current_synthesis"]["sections"]
            for paragraph in section["paragraphs"]
            if paragraph.get("block_id") is not None
        ]
        assert prompt["target"]["placement"] == {
            "kind": "after_paragraph",
            "anchor_block_id": registered_section_ids[-1],
        }
        assert prompt["editorial_contract"]["contract_version"]
        contract_example = prompt["editorial_contract"]["output_contract"]
        assert "column of projected IOC values" in contract_example
        assert "at least 80%" in contract_example
        assert prompt["editorial_contract"]["editorial_guidance"]["diagram_layout_budgets"]
        handle = next(
            item["handle"]
            for item in prompt["admitted_evidence_pack"]["narrative_evidence"]
            if item.get("value") == "ExampleRAT"
        )
        proposal = _proposal(handle)
        purpose = proposal.tables[0].purpose.model_copy(
            update={"question": "What role does the source attribute to ExampleRAT?"}
        )
        table = proposal.tables[0].model_copy(
            update={"key": prompt["target"]["key"], "purpose": purpose}
        )
        proposal = proposal.model_copy(update={"tables": (table,), "diagrams": ()})
        return _succeeded_text(request, _proposal_to_wire(proposal))

    harness = await _revision_harness(monkeypatch, _RecordingGateway(draft_table))
    service = _common_revision_service(harness)
    request = _common_enrichment_request(
        harness,
        element_kind=EditorialEnrichmentElementKind.TABLE,
        operation=TargetedEditorialRevisionOperation.CREATE_TABLE,
        element_key=None,
        placement=_registered_section_placement(harness),
    )
    result = await service.revise(request)
    replay = await service.revise(request)

    assert result.refusal is None and result.artifact is not None
    assert replay.artifact is not None and replay.artifact.id == result.artifact.id
    payload = await harness.world.store.read_json(result.artifact.canonical_blob_id)
    assert len(payload["tables"]) == 2
    assert payload["tables"][0] == harness.base_payload["tables"][0]
    created = payload["tables"][1]
    assert created["key"].startswith("table_")
    assert len(created["key"]) == 64
    assert payload["diagrams"] == harness.base_payload["diagrams"]
    assert len(harness.world.gateway.calls) == 1
    assert result.artifact.metadata["revision"]["target"]["element_key"] == created["key"]


@pytest.mark.asyncio
async def test_common_rewrite_diagram_accepts_nontrivial_and_refuses_trivial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    anchor = (
        "ExampleRAT downloads a payload; the payload installs a service, the service connects "
        "to the command server, and the payload also reports to that server."
    )

    def draft_nontrivial(request: ModelRequest) -> ModelExecution:
        prompt = json.loads(request.text)
        handle = next(
            item["handle"]
            for item in prompt["admitted_evidence_pack"]["narrative_evidence"]
            if item.get("value") == anchor
        )
        wire = _diagram_wire_for_quality(
            (
                ("rat", "ExampleRAT", "unknown"),
                ("payload", "payload", "unknown"),
                ("service", "service", "unknown"),
                ("c2", "command server", "unknown"),
            ),
            (
                ("rat", "payload", "downloads"),
                ("payload", "service", "installs"),
                ("service", "c2", "connects"),
                ("payload", "c2", "reports"),
            ),
            evidence_handle=str(handle),
            key="infection_chain",
        )
        return _succeeded_text(request, wire)

    accepted = await _revision_harness(
        monkeypatch, _RecordingGateway(draft_nontrivial), anchor=anchor
    )
    accepted_request = _common_enrichment_request(
        accepted,
        element_kind=EditorialEnrichmentElementKind.DIAGRAM,
        operation=TargetedEditorialRevisionOperation.REWRITE_DIAGRAM,
        element_key="infection_chain",
    )
    accepted_result = await _common_revision_service(accepted).revise(accepted_request)
    assert accepted_result.refusal is None and accepted_result.artifact is not None
    accepted_payload = await accepted.world.store.read_json(
        accepted_result.artifact.canonical_blob_id
    )
    assert len(accepted_payload["diagrams"]) == 1
    assert accepted_payload["diagrams"][0]["edges"] != accepted.base_payload["diagrams"][0]["edges"]

    trivial_anchor = "ExampleRAT downloads the payload and starts execution."

    def draft_trivial(request: ModelRequest) -> ModelExecution:
        prompt = json.loads(request.text)
        handle = next(
            item["handle"]
            for item in prompt["admitted_evidence_pack"]["narrative_evidence"]
            if item.get("value") == trivial_anchor
        )
        wire = _diagram_wire_for_quality(
            (
                ("rat", "ExampleRAT", "unknown"),
                ("payload", "Payload", "unknown"),
                ("execution", "Execution", "unknown"),
            ),
            (("rat", "payload", "downloads"), ("payload", "execution", "starts")),
            evidence_handle=str(handle),
            key="infection_chain",
        )
        return _succeeded_text(request, wire)

    trivial = await _revision_harness(
        monkeypatch, _RecordingGateway(draft_trivial), anchor=trivial_anchor
    )
    trivial_request = _common_enrichment_request(
        trivial,
        element_kind=EditorialEnrichmentElementKind.DIAGRAM,
        operation=TargetedEditorialRevisionOperation.REWRITE_DIAGRAM,
        element_key="infection_chain",
    )
    refusal = await _common_revision_service(trivial).revise(trivial_request)
    assert refusal.artifact is None
    assert refusal.refusal is not None
    assert refusal.refusal.code.value == "revision_not_applicable"
    assert "trivial" in refusal.refusal.reason or "delete the element" in refusal.refusal.reason


@pytest.mark.asyncio
async def test_common_revision_chains_three_versions_and_preserves_lineage_and_idempotence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    anchor = (
        "ExampleRAT downloads a payload; the payload installs a service, the service connects "
        "to the command server, and the payload also reports to that server."
    )

    def draft(request: ModelRequest) -> ModelExecution:
        operation = request.metadata["revision_request"]["operation"]
        if operation == TargetedEditorialRevisionOperation.REWRITE_TABLE.value:
            return _succeeded_text(request, _table_revision_wire())
        prompt = json.loads(request.text)
        handle = next(
            item["handle"]
            for item in prompt["admitted_evidence_pack"]["narrative_evidence"]
            if item.get("value") == anchor
        )
        wire = _diagram_wire_for_quality(
            (
                ("rat", "ExampleRAT", "unknown"),
                ("payload", "payload", "unknown"),
                ("service", "service", "unknown"),
                ("c2", "command server", "unknown"),
            ),
            (
                ("rat", "payload", "downloads"),
                ("payload", "service", "installs"),
                ("service", "c2", "connects"),
                ("payload", "c2", "reports"),
            ),
            evidence_handle=str(handle),
            key="infection_chain",
        )
        return _succeeded_text(request, wire)

    harness = await _revision_harness(monkeypatch, _RecordingGateway(draft), anchor=anchor)
    service = _common_revision_service(harness)
    first_request = _common_enrichment_request(
        harness,
        element_kind=EditorialEnrichmentElementKind.TABLE,
        operation=TargetedEditorialRevisionOperation.REWRITE_TABLE,
        element_key="tools_table",
    )
    first = await service.revise(first_request)
    assert first.artifact is not None
    second_base = await harness.world.store.read_bytes(first.artifact.canonical_blob_id)
    second_request = replace(
        first_request,
        base_artifact_id=first.artifact.id,
        base_version=first.artifact.version,
        base_input_hash=first.artifact.input_hash,
        base_canonical_sha256=hashlib.sha256(second_base).hexdigest(),
        target=TargetedEditorialRevisionTarget(
            kind=TargetedEditorialRevisionTargetKind.ENRICHMENT_ELEMENT,
            element_kind=EditorialEnrichmentElementKind.DIAGRAM,
            element_key="infection_chain",
        ),
        operation=TargetedEditorialRevisionOperation.REWRITE_DIAGRAM,
    )
    second = await service.revise(second_request)
    assert second.artifact is not None
    third_base = await harness.world.store.read_bytes(second.artifact.canonical_blob_id)
    third_request = replace(
        first_request,
        base_artifact_id=second.artifact.id,
        base_version=second.artifact.version,
        base_input_hash=second.artifact.input_hash,
        base_canonical_sha256=hashlib.sha256(third_base).hexdigest(),
        operation=TargetedEditorialRevisionOperation.DELETE_TABLE,
        instruction="Remove the duplicated table.",
    )
    third = await service.revise(third_request)
    assert third.artifact is not None
    replay = await service.revise(third_request)
    assert replay.artifact is not None and replay.artifact.id == third.artifact.id
    assert len(harness.world.gateway.calls) == 2

    lineage = await service.lineage(third.artifact.id)
    assert len(lineage["revisions"]) == 3
    assert lineage["revisions"][0]["operation"] == "delete_table"
    assert lineage["revisions"][1]["operation"] == "rewrite_diagram"
    assert lineage["revisions"][2]["operation"] == "rewrite_table"
    assert "table:tools_table" not in lineage["element_provenance"]
    assert lineage["element_provenance"]["diagram:infection_chain"]["artifact_id"] == str(
        second.artifact.id
    )
    assert harness.world.synthesis_artifact.id in [item.id for item in harness.artifacts.artifacts]
    assert harness.world.synthesis_artifact.canonical_blob_id is not None

    conflict = replace(second_request, instruction="A different rewrite from the stale base.")
    with pytest.raises(TargetedEditorialRevisionConflictError):
        await service.revise(conflict)


@pytest.mark.asyncio
async def test_common_lineage_keeps_historical_enrichment_revision_format_readable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, "unexpected")),
    )
    harness.base.metadata["revision"] = {
        "request_identity": "legacy-request",
        "outcome": "revised",
        "element_kind": "table",
        "element_key": "tools_table",
        "action": "improve_table",
        "base_artifact_id": "legacy-base-id",
    }
    request = _common_enrichment_request(
        harness,
        element_kind=EditorialEnrichmentElementKind.DIAGRAM,
        operation=TargetedEditorialRevisionOperation.DELETE_DIAGRAM,
        element_key="infection_chain",
    )
    result = await _common_revision_service(harness).revise(request)
    assert result.artifact is not None
    lineage = await _common_revision_service(harness).lineage(result.artifact.id)

    assert len(lineage["revisions"]) == 2
    assert lineage["revisions"][1]["request_identity"] == "legacy-request"
    assert lineage["element_provenance"]["table:tools_table"]["revision_id"] == ("legacy-request")


@pytest.mark.asyncio
async def test_common_create_diagram_accepts_evidenced_pipeline_and_returns_typed_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    anchor = (
        "ExampleRAT downloads a payload; the payload installs a service, the service connects "
        "to the command server, and the payload also reports to that server."
    )

    def draft_pipeline(request: ModelRequest) -> ModelExecution:
        prompt = json.loads(request.text)
        handle = next(
            item["handle"]
            for item in prompt["admitted_evidence_pack"]["narrative_evidence"]
            if item.get("value") == anchor
        )
        wire = _diagram_wire_for_quality(
            (
                ("rat", "ExampleRAT", "unknown"),
                ("payload", "payload", "unknown"),
                ("service", "service", "unknown"),
                ("c2", "command server", "unknown"),
            ),
            (
                ("rat", "payload", "downloads"),
                ("payload", "service", "installs"),
                ("service", "c2", "connects"),
                ("payload", "c2", "reports"),
            ),
            evidence_handle=str(handle),
            key=str(prompt["target"]["key"]),
        ).replace("PLACEMENT: after_section\nSECTION_INDEX: 0", "PLACEMENT: after_lead")
        return _succeeded_text(request, wire)

    harness = await _revision_harness(monkeypatch, _RecordingGateway(draft_pipeline), anchor=anchor)
    service = _common_revision_service(harness)
    request = _common_enrichment_request(
        harness,
        element_kind=EditorialEnrichmentElementKind.DIAGRAM,
        operation=TargetedEditorialRevisionOperation.CREATE_DIAGRAM,
        element_key=None,
        placement=_registered_section_placement(harness),
    )
    preview = await service.preview(request)
    result = await service.revise(request)

    assert preview.expected_model_calls == 1
    assert result.refusal is None and result.artifact is not None
    payload = await harness.world.store.read_json(result.artifact.canonical_blob_id)
    assert len(payload["diagrams"]) == 2
    assert payload["diagrams"][0] == harness.base_payload["diagrams"][0]
    assert payload["diagrams"][1]["key"].startswith("diagram_")
    assert payload["tables"] == harness.base_payload["tables"]

    refused_harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(
            lambda model_request: _succeeded_text(model_request, "NO USEFUL ENRICHMENT")
        ),
        anchor=anchor,
    )
    refused_request = _common_enrichment_request(
        refused_harness,
        element_kind=EditorialEnrichmentElementKind.DIAGRAM,
        operation=TargetedEditorialRevisionOperation.CREATE_DIAGRAM,
        element_key=None,
        placement=_registered_section_placement(refused_harness),
    )
    refused = await _common_revision_service(refused_harness).revise(refused_request)
    assert refused.artifact is None
    assert refused.refusal is not None
    assert refused.refusal.code.value == "revision_not_applicable"


@pytest.mark.asyncio
async def test_common_create_diagram_rejects_unknown_handles_and_unsupported_relations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    anchor = "ExampleRAT downloads the payload and starts execution."

    def draft_invalid(request: ModelRequest) -> ModelExecution:
        prompt = json.loads(request.text)
        handle = (
            "E999"
            if prompt["instruction"].endswith("unknown handle")
            else next(
                item["handle"]
                for item in prompt["admitted_evidence_pack"]["narrative_evidence"]
                if item.get("value") == anchor
            )
        )
        wire = _diagram_wire_for_quality(
            (
                ("rat", "ExampleRAT", "unknown"),
                ("payload", "payload", "unknown"),
                ("c2", "command server", "unknown"),
            ),
            (("rat", "payload", "downloads"), ("payload", "c2", "controls")),
            evidence_handle=str(handle),
            key=str(prompt["target"]["key"]),
        ).replace("PLACEMENT: after_section\nSECTION_INDEX: 0", "PLACEMENT: after_lead")
        return _succeeded_text(request, wire)

    for instruction in ("create with unknown handle", "create unsupported relation"):
        harness = await _revision_harness(
            monkeypatch, _RecordingGateway(draft_invalid), anchor=anchor
        )
        request = _common_enrichment_request(
            harness,
            element_kind=EditorialEnrichmentElementKind.DIAGRAM,
            operation=TargetedEditorialRevisionOperation.CREATE_DIAGRAM,
            element_key=None,
            placement=_registered_section_placement(harness),
            instruction=instruction,
        )
        result = await _common_revision_service(harness).revise(request)
        assert result.artifact is None
        assert result.refusal is not None
        assert result.refusal.code.value == "revision_not_applicable"


@pytest.mark.asyncio
async def test_common_allow_source_extension_returns_typed_e2a_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, "unexpected")),
    )
    request = _common_enrichment_request(
        harness,
        element_kind=EditorialEnrichmentElementKind.DIAGRAM,
        operation=TargetedEditorialRevisionOperation.DELETE_DIAGRAM,
        element_key="infection_chain",
    )
    request = replace(request, mode=TargetedEditorialRevisionMode.ALLOW_SOURCE_EXTENSION)

    result = await _common_revision_service(harness).revise(request)

    assert result.artifact is None
    assert result.refusal is not None
    assert result.refusal.code.value == "source_extension_not_available_yet"
    assert harness.world.gateway.calls == []


@pytest.mark.asyncio
async def test_common_create_chart_adds_only_the_requested_chart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    anchor = (
        "Registered domains alpha.example and beta.example were first registered on "
        "2026-08-25 and 2026-08-27, respectively."
    )

    def draft_chart(request: ModelRequest) -> ModelExecution:
        prompt = json.loads(request.text)
        handle = next(
            item["handle"]
            for item in prompt["admitted_evidence_pack"]["narrative_evidence"]
            if item.get("value") == anchor
        )
        wire = f"""CHART C001
KEY: {prompt["target"]["key"]}
KIND: timeline
TITLE: Domain registrations over time
CAPTION: Registration dates reported for two domains.
PURPOSE: When were these domains first registered?
DATA: The report gives two domain registration dates.
GAIN: A time axis places the reported registrations in sequence.
SCOPE: Only the two domain registration dates in the supplied evidence.
PURPOSE_EVIDENCE: {handle}
LIMITS: No activity between these dates is inferred.
PLACEMENT: after_lead
PLACEMENT_REASON: Place beside the infrastructure analysis.
POINT P001
DATE: 2026-08-25
LABEL: alpha.example
SERIES: Registered domains
EVIDENCE: {handle}
END POINT
POINT P002
DATE: 2026-08-27
LABEL: beta.example
SERIES: Registered domains
EVIDENCE: {handle}
END POINT
END CHART"""
        return _succeeded_text(request, wire)

    harness = await _revision_harness(monkeypatch, _RecordingGateway(draft_chart), anchor=anchor)
    request = _common_enrichment_request(
        harness,
        element_kind=EditorialEnrichmentElementKind.CHART,
        operation=TargetedEditorialRevisionOperation.CREATE_CHART,
        element_key=None,
        placement=_registered_section_placement(harness),
    )
    result = await _common_revision_service(harness).revise(request)

    assert result.refusal is None and result.artifact is not None
    payload = await harness.world.store.read_json(result.artifact.canonical_blob_id)
    assert len(payload["charts"]) == 1
    assert payload["charts"][0]["key"].startswith("chart_")
    assert payload["tables"] == harness.base_payload["tables"]
    assert payload["diagrams"] == harness.base_payload["diagrams"]


@pytest.mark.asyncio
async def test_common_delete_and_replace_source_figure_are_targeted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delete_harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(lambda request: _succeeded_text(request, "unexpected")),
        include_figure=True,
    )
    figure = delete_harness.base_payload["source_figures"][0]
    figure_key = figure["key"]
    figure_id = figure["resolved_figure"]["figure_id"]
    delete_request = _common_enrichment_request(
        delete_harness,
        element_kind=EditorialEnrichmentElementKind.FIGURE,
        operation=TargetedEditorialRevisionOperation.DELETE_SOURCE_FIGURE,
        element_key=figure_key,
    )
    delete_result = await _common_revision_service(delete_harness).revise(delete_request)

    assert delete_result.refusal is None and delete_result.artifact is not None
    assert delete_harness.world.gateway.calls == []
    deleted_payload = await delete_harness.world.store.read_json(
        delete_result.artifact.canonical_blob_id
    )
    assert deleted_payload["source_figures"] == []
    assert all(item["figure_id"] != figure_id for item in deleted_payload["figure_decisions"])
    for key in set(delete_harness.base_payload) - {"source_figures", "figure_decisions"}:
        assert deleted_payload[key] == delete_harness.base_payload[key]

    def choose_alternative(request: ModelRequest) -> ModelExecution:
        prompt = json.loads(request.text)
        alternative = next(
            item
            for item in prompt["figure_catalog"]
            if item["figure_label"] == "Alternative ExampleRAT process map"
        )
        return _succeeded_text(
            request,
            _figure_wire(
                handle=str(alternative["handle"]),
                caption="Alternative documented ExampleRAT architecture",
            ),
        )

    replace_harness = await _revision_harness(
        monkeypatch,
        _RecordingGateway(choose_alternative),
        include_figure=True,
        include_second_figure=True,
    )
    original = replace_harness.base_payload["source_figures"][0]
    replace_request = _common_enrichment_request(
        replace_harness,
        element_kind=EditorialEnrichmentElementKind.FIGURE,
        operation=TargetedEditorialRevisionOperation.REPLACE_SOURCE_FIGURE,
        element_key=original["key"],
    )
    replace_result = await _common_revision_service(replace_harness).revise(replace_request)

    assert replace_result.refusal is None and replace_result.artifact is not None
    replacement_payload = await replace_harness.world.store.read_json(
        replace_result.artifact.canonical_blob_id
    )
    replacement = replacement_payload["source_figures"][0]
    assert replacement["key"] == original["key"]
    assert replacement["resolved_figure"]["figure_id"] != original["resolved_figure"]["figure_id"]
    assert replacement["caption"] == "Alternative documented ExampleRAT architecture"
    assert replacement_payload["tables"] == replace_harness.base_payload["tables"]
    assert replacement_payload["diagrams"] == replace_harness.base_payload["diagrams"]
    assert len(replace_harness.world.gateway.calls) == 1


def test_archived_vultr_s3_diagram_passes_plain_text_validation() -> None:
    snapshot = _snapshot()
    facts = (
        ExtractionFactV1(
            category="infrastructure",
            value="winappx.exe téléverse des fichiers vers Vultr.",
            attack_id=None,
            context="",
            evidence_quote="winappx.exe uploads unique files to Vultr.",
            evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
            source_document_ids=(_DOCUMENT_ID,),
        ),
        ExtractionFactV1(
            category="infrastructure",
            value=(
                "S3Vultr.py implémente un client S3 personnalisé configuré pour "
                "ams1.vultrobjects.com."
            ),
            attack_id=None,
            context="",
            evidence_quote=(
                "S3Vultr.py contained a custom S3Client using the AWS S3 API, "
                "configured for ams1.vultrobjects.com."
            ),
            evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
            source_document_ids=(_DOCUMENT_ID,),
        ),
    )
    extraction = _extraction(facts=facts, input_hash=snapshot.input_hash)
    synthesis = _synthesis(extraction)
    pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    handles_by_value = {str(item["value"]): str(item["handle"]) for item in pack.narrative_evidence}
    upload_handle = handles_by_value["winappx.exe téléverse des fichiers vers Vultr."]
    storage_handle = handles_by_value[
        "S3Vultr.py implémente un client S3 personnalisé configuré pour ams1.vultrobjects.com."
    ]
    handles = f"{upload_handle}, {storage_handle}"
    wire = f"""DIAGRAM D001
KEY: vultr_upload
KIND: infrastructure
PROFILE: architecture
TITLE: Téléversement vers Vultr
CAPTION: winappx.exe transmet des fichiers à Vultr.
PURPOSE: Quel composant téléverse les fichiers vers Vultr ?
DATA: Les preuves décrivent winappx.exe et le stockage Vultr.
GAIN: Le schéma relie le programme à sa destination.
SCOPE: Flux documenté entre winappx.exe et Vultr.
PURPOSE_EVIDENCE: {handles}
LIMITS: Aucun autre service de stockage n'est établi.
PLACEMENT_REASON: À placer auprès du passage sur le téléversement.
DIRECTION: top_to_bottom
PLACEMENT: after_section
SECTION_INDEX: 0
NODE N001
ID: winappx
LABEL: winappx.exe
ROLE: malware_tool
EVIDENCE: {handles}
END NODE
NODE N002
ID: vultr_s3
LABEL: Vultr Object Storage (S3)
ROLE: infrastructure
EVIDENCE: {handles}
END NODE
RELATION L001
FROM: winappx
TO: vultr_s3
RELATION_TYPE: factual
DIRECTION: directed
LABEL: téléverse des fichiers vers Vultr
EVIDENCE: {handles}
END RELATION
END DIAGRAM"""

    parsed = parse_editorial_enrichment_proposal_wire(wire, pack)

    assert parsed.proposal is not None, parsed.rejections
    assert parsed.rejections == ()
    enrichment = validate_editorial_enrichment_proposal(
        parsed.proposal,
        pack,
        extraction,
        synthesis,
        accepted_blocks=parsed.accepted_blocks,
        _drop_invalid_blocks=False,
    )

    assert len(enrichment.diagrams) == 1
    assert enrichment.diagrams[0].nodes[1].label == "Vultr Object Storage (S3)"

    unsupported = parse_editorial_enrichment_proposal_wire(
        wire.replace("Vultr Object Storage (S3)", "Unlisted Cloud Service", 1), pack
    )
    assert unsupported.proposal is None
    assert any(
        item.reason_code == "editorial_enrichment_diagram_relation_endpoint_unsupported"
        for item in unsupported.rejections
    )


@pytest.mark.asyncio
async def test_targeted_output_invalid_includes_validation_diagnostic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    anchor = (
        "ExampleRAT downloads a payload; the payload installs a service, the service connects "
        "to the command server, and the payload also reports to that server."
    )

    def draft_with_markdown_title(request: ModelRequest) -> ModelExecution:
        prompt = json.loads(request.text)
        handle = next(
            item["handle"]
            for item in prompt["admitted_evidence_pack"]["narrative_evidence"]
            if item.get("value") == anchor
        )
        wire = _diagram_wire_for_quality(
            (
                ("rat", "ExampleRAT", "unknown"),
                ("payload", "payload", "unknown"),
                ("service", "service", "unknown"),
                ("c2", "command server", "unknown"),
            ),
            (
                ("rat", "payload", "downloads"),
                ("payload", "service", "installs"),
                ("service", "c2", "connects"),
                ("payload", "c2", "reports"),
            ),
            evidence_handle=str(handle),
            key=str(prompt["target"]["key"]),
        ).replace("PLACEMENT: after_section\nSECTION_INDEX: 0", "PLACEMENT: after_lead")
        lines = wire.splitlines()
        title_index = next(index for index, line in enumerate(lines) if line.startswith("TITLE:"))
        lines[title_index] = "TITLE: **Observed sequence**"
        return _succeeded_text(request, "\n".join(lines))

    harness = await _revision_harness(
        monkeypatch, _RecordingGateway(draft_with_markdown_title), anchor=anchor
    )
    request = _common_enrichment_request(
        harness,
        element_kind=EditorialEnrichmentElementKind.DIAGRAM,
        operation=TargetedEditorialRevisionOperation.CREATE_DIAGRAM,
        element_key=None,
        placement=_registered_section_placement(harness),
    )

    result = await _common_revision_service(harness).revise(request)

    assert result.refusal is not None
    raw_output = next(iter(harness.world.gateway.outputs.values())).decode()
    reparsed_output = parse_editorial_enrichment_proposal_wire(raw_output, harness.evidence_pack)
    assert reparsed_output.proposal is not None, reparsed_output
    assert result.refusal.recommended_restart_stage is None
    assert result.refusal.refusal_reason.value == "model_output_invalid"
    assert result.refusal.next_safe_action
    assert result.refusal.details["validator_rejections"][0]["diagnostic_code"] == (
        "plain_text_violation"
    )
    assert (
        "plain_text_validation_failed"
        in result.refusal.details["validator_rejections"][0]["diagnostic"]
    )


def test_output_invalid_warning_uses_validation_diagnostic_subcode() -> None:
    result = ProductionEditorialEnrichmentService._needs_review(
        input_hash=_INPUT_HASH,
        model_run_id=None,
        error_code=EditorialEnrichmentStageErrorCode.OUTPUT_INVALID,
        error_message="The proposal failed plain text validation.",
        details={"validation_diagnostic_code": "plain_text_violation"},
    )

    assert result.details is not None
    assert "editorial_enrichment_output_invalid:plain_text_violation" in result.details["warnings"]
