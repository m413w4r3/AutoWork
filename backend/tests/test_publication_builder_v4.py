from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import date
from inspect import Parameter, signature
from typing import Any
from uuid import UUID

import pytest

import cti_app.application.publication_builder as publication_builder
from cti_app.application.production_artifact_store import ProductionArtifactStore
from cti_app.application.production_editorial_enrichment import (
    build_editorial_enrichment_evidence_pack,
    canonical_editorial_enrichment_hash,
    canonical_synthesis_hash,
    compute_editorial_enrichment_invocation_hash,
    editorial_enrichment_evidence_pack_hash,
)
from cti_app.application.production_extraction import references_corpus_hash
from cti_app.application.production_relevance import build_relevance_projection
from cti_app.application.production_synthesis import (
    build_synthesis_evidence_pack,
    canonical_extraction_hash,
    synthesis_invocation_hash,
)
from cti_app.application.publication_builder import (
    PublicationAssemblyValidationError,
    _project_publication_iocs,
    _project_synthesis_publication,
    _validate_publication_lineage,
    _validate_synthesis_evidence_refs,
    build_publication_document_v4,
    build_publication_document_v5,
    compute_assembly_input_hash,
)
from cti_app.application.typst_rendering import project_publication_to_typst_model
from cti_app.domain.classification import TLP
from cti_app.domain.collection import CollectionState
from cti_app.domain.discovery import SourceRole
from cti_app.domain.media_assets import media_asset_id
from cti_app.domain.production import (
    DetectionRuleType,
    ExtractionProfile,
    ProductionEvidenceBasis,
    ProductionInputSnapshot,
)
from cti_app.domain.production_editorial_enrichment import (
    EDITORIAL_ENRICHMENT_V12_POLICY_VERSION,
    ChartKind,
    ChartPointV1,
    ChartSpecV1,
    DiagramEdgeV1,
    DiagramGroupV1,
    DiagramNodeV1,
    DiagramProfile,
    DiagramSpecV1,
    EditorialAnalyticPurposeV1,
    EnrichmentDiagramDirection,
    EnrichmentDiagramKind,
    EnrichmentPlacementKind,
    EnrichmentPlacementV1,
    EnrichmentTableKind,
    ResolvedSourceFigureV1,
    SourceFigureCandidateV1,
    SourceFigureDecision,
    SourceFigureInclusionStatus,
    SourceFigureLocatorV1,
    TableColumnV1,
    TableRowV1,
    TableSpecV1,
    source_figure_id,
)
from cti_app.domain.production_extraction import (
    EXTRACTION_PROFILE_POLICY_VERSION,
    ExtractionFactV1,
    ExtractionIndicatorStatus,
    ExtractionIndicatorV1,
    ExtractionProfileReasonCode,
    ExtractionReuseState,
    ExtractionRuleV1,
    ProductionExtractionV1,
    ProductionSourceExtractionV1,
    encode_indicator_section_paths,
)
from cti_app.domain.production_references import (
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
    RelevanceReasonCode,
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
    SynthesisSourceNoteV1,
    SynthesisTimelineEntryV1,
    SynthesisUncertaintyV1,
    extraction_evidence_elements,
    extraction_evidence_refs_v1,
    production_synthesis_to_json,
)
from cti_app.domain.publication import (
    ArtifactType,
    PublicationAssemblyErrorCode,
    PublicationEvidenceKind,
    PublicationEvidenceRefV1,
    PublicationIndicatorGroupV1,
    PublicationIndicatorV1,
    PublicationParagraphV1,
    PublicationSectionKind,
    PublicationSectionV1,
    PublicationSourceV1,
    PublicationTimelineEntryV1,
)
from cti_app.domain.publication_document import (
    PUBLICATION_DOCUMENT_V8_SCHEMA_VERSION,
    PublicationDiagramV1,
    PublicationDocumentV4,
    PublicationDocumentV5,
    parse_publication_document,
    publication_document_v4_to_json,
    publication_document_v5_from_json,
    publication_document_v5_to_json,
)
from cti_app.domain.publication_render import compute_publication_render_input_hash
from cti_app.domain.semantic_annotation import (
    SEMANTIC_ANNOTATION_POLICY_VERSION,
    SemanticRole,
    TextStyleOverrideV1,
)
from tests.editorial_enrichment_support import build_empty_editorial_enrichment

_EXTRA_SOURCE_ID = UUID(int=20)
_DEFAULT_DIAGRAM_ASSET_ID = UUID(int=30)


def _enrichment_with(
    *,
    extraction,
    synthesis,
    tables=(),
    charts=(),
    diagrams=(),
    source_figures=(),
):
    return replace(
        build_empty_editorial_enrichment(extraction=extraction, synthesis=synthesis),
        tables=tables,
        charts=charts,
        diagrams=diagrams,
        source_figures=source_figures,
    )


def _table(ref: ExtractionEvidenceRefV1, *, key: str = "commands") -> TableSpecV1:
    return TableSpecV1(
        key=key,
        kind=EnrichmentTableKind.COMMANDS,
        title="Observed commands",
        caption="Commands observed in the report",
        columns=(
            TableColumnV1("command", "Command"),
            TableColumnV1("purpose", "Purpose"),
        ),
        rows=(TableRowV1(("-enc", "Execution"), (ref,)),),
        placement=EnrichmentPlacementV1(EnrichmentPlacementKind.AFTER_LEAD),
        purpose=EditorialAnalyticPurposeV1(
            question="Which command is reported?",
            available_data="The source records -enc.",
            comprehension_gain="The cells pair the command and its role.",
            scope="The command supported by this evidence.",
            evidence_refs=(ref,),
            knowledge_limits="No other command behavior is stated.",
            placement_reason="Place beside the command explanation.",
        ),
    )


def _chart(ref: ExtractionEvidenceRefV1) -> ChartSpecV1:
    return ChartSpecV1(
        key="domain_registrations",
        kind=ChartKind.TIMELINE,
        title="Domain registrations over time",
        caption="Exact dates from the report.",
        placement=EnrichmentPlacementV1(EnrichmentPlacementKind.AFTER_LEAD),
        purpose=EditorialAnalyticPurposeV1(
            question="When were the domains registered?",
            available_data="Two exact registration dates.",
            comprehension_gain="A time axis makes the order visible.",
            scope="Only the two reported domains.",
            evidence_refs=(ref,),
            knowledge_limits="No unreported events are inferred.",
            placement_reason="Place by the infrastructure analysis.",
        ),
        points=(ChartPointV1("alpha.example", "2026-08-25", "Registered domains", (ref,)),),
        compiled_asset_id=UUID(int=32),
    )


def _diagram(
    ref: ExtractionEvidenceRefV1,
    *,
    asset_id: UUID | None = _DEFAULT_DIAGRAM_ASSET_ID,
    key: str = "infection_chain",
) -> DiagramSpecV1:
    return DiagramSpecV1(
        key=key,
        kind=EnrichmentDiagramKind.INFECTION_CHAIN,
        profile=DiagramProfile.FLOW,
        title="Infection chain",
        caption="Observed execution flow",
        direction=EnrichmentDiagramDirection.LEFT_TO_RIGHT,
        nodes=(
            DiagramNodeV1("loader", "Loader", (ref,)),
            DiagramNodeV1("payload", "Payload", (ref,)),
        ),
        edges=(DiagramEdgeV1("loader", "payload", "loads", (ref,)),),
        groups=(DiagramGroupV1("host", "Victim host", ("loader", "payload")),),
        placement=EnrichmentPlacementV1(EnrichmentPlacementKind.END),
        compiled_asset_id=asset_id,
        purpose=EditorialAnalyticPurposeV1(
            question="What documented action links the loader and payload?",
            available_data="The report states that the loader loads the payload.",
            comprehension_gain="The edge shows the documented action directly.",
            scope="Only the two named components.",
            evidence_refs=(ref,),
            knowledge_limits="No later execution stages are covered.",
            placement_reason="Place beside the execution explanation.",
        ),
    )


def _resolved_figure(source_document_id: UUID, source_url: str) -> ResolvedSourceFigureV1:
    locator = SourceFigureLocatorV1(page=1, figure_label="Network map")
    sha256 = "d" * 64
    return ResolvedSourceFigureV1(
        figure_id=source_figure_id(
            source_document_id=source_document_id,
            sha256=sha256,
            source=source_url,
            locator=locator,
        ),
        blob_id=UUID(int=40),
        sha256=sha256,
        mime_type="image/png",
        byte_size=128,
        source_document_id=source_document_id,
        source=source_url,
        provenance="Archived image asset",
        locator=locator,
        decision=SourceFigureDecision.ACCEPTED,
        decision_reason="matched_archived_blob",
    )


def _figure(
    source_document_id: UUID,
    source_url: str,
    *,
    key: str = "source_figure_01",
    status: SourceFigureInclusionStatus = SourceFigureInclusionStatus.INCLUDED,
    resolved: ResolvedSourceFigureV1 | None = None,
) -> SourceFigureCandidateV1:
    locator = resolved.locator if resolved is not None else SourceFigureLocatorV1(page=1)
    return SourceFigureCandidateV1(
        key=key,
        source_document_id=source_document_id,
        source_url=source_url,
        caption="Source architecture",
        provenance="Figure 1 from the source publication",
        locator=locator,
        inclusion_status=status,
        placement=EnrichmentPlacementV1(EnrichmentPlacementKind.AFTER_LEAD),
        resolved_figure=resolved,
    )


def _with_extra_source(snapshot, references, extraction, synthesis):
    source = extraction.sources[0]
    source_url = "https://example.com/extra-report"
    extra_source = replace(
        source,
        source_document_id=_EXTRA_SOURCE_ID,
        canonical_url=source_url,
        content_sha256="e" * 64,
        facts=tuple(
            replace(fact, source_document_ids=(_EXTRA_SOURCE_ID,)) for fact in source.facts
        ),
    )
    extra_reference = replace(
        references.sources[0],
        canonical_url=source_url,
        source_collection_id=UUID(int=21),
        source_document_id=_EXTRA_SOURCE_ID,
        content_sha256="e" * 64,
        role=SourceRole.INDEPENDENT,
    )
    references = replace(references, sources=(references.sources[0], extra_reference))
    extraction = replace(
        extraction,
        references_corpus_hash=references_corpus_hash(references),
        sources=(source, extra_source),
    )
    synthesis = replace(synthesis, extraction_hash=canonical_extraction_hash(extraction))
    return snapshot, references, extraction, synthesis, source_url


def _cited_technical_context_case():
    snapshot, references, extraction, synthesis = _canonical_inputs()
    context_id = UUID(int=23)
    context_url = "https://github.com/fortra/nanodump"
    context_hash = "f" * 64
    base_extraction_source = extraction.sources[0]
    context_fact = replace(
        base_extraction_source.facts[0],
        category="tools",
        value="NanoDump",
        evidence_quote="NanoDump is a memory dumper.",
        source_document_ids=(context_id,),
    )
    context_extraction_source = replace(
        base_extraction_source,
        source_document_id=context_id,
        canonical_url=context_url,
        content_sha256=context_hash,
        tier=ProductionReferenceTier.TECHNICAL,
        kind=ProductionReferenceKind.TECHNICAL_RESOURCE,
        role=SourceRole.UNKNOWN,
        profile=ExtractionProfile.FULL,
        facts=(context_fact,),
        events=(),
        indicators=(),
        rules=(),
        uncertainties=(),
        editorial_role=ProductionEditorialRole.CONTEXT,
        profile_reason_code=ExtractionProfileReasonCode.OPERATOR_DESCRIPTIVE_CONTEXT,
    )
    core_reference = replace(references.sources[0], published_at=date(2025, 1, 10))
    context_reference = replace(
        references.sources[0],
        canonical_url=context_url,
        title="NanoDump tool reference",
        publisher="Fortra",
        published_at=None,
        tier=ProductionReferenceTier.TECHNICAL,
        kind=ProductionReferenceKind.TECHNICAL_RESOURCE,
        role=SourceRole.UNKNOWN,
        editorial_role=ProductionEditorialRole.CONTEXT,
        source_collection_id=UUID(int=123),
        source_document_id=context_id,
        content_sha256=context_hash,
    )
    references = replace(references, sources=(core_reference, context_reference))
    extraction = replace(
        extraction,
        references_corpus_hash=references_corpus_hash(references),
        sources=(*extraction.sources, context_extraction_source),
    )
    context_evidence = next(
        ref
        for ref in extraction_evidence_refs_v1(extraction)
        if ref.source_document_id == context_id and ref.kind is EvidenceKind.FACT
    )
    synthesis = replace(
        synthesis,
        extraction_hash=canonical_extraction_hash(extraction),
        sections=(
            SynthesisSectionV1(
                kind=SynthesisSectionKind.TECHNICAL,
                heading="NanoDump",
                paragraphs=(
                    SynthesisParagraphV1("NanoDump is a memory dumper.", (context_evidence,)),
                ),
            ),
        ),
        source_notes=(),
    )
    projection = build_relevance_projection(snapshot, extraction)
    enrichment = _enrichment_with(extraction=extraction, synthesis=synthesis)
    publication = build_publication_document_v5(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        relevance_projection=projection,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )
    return (
        snapshot,
        references,
        extraction,
        projection,
        synthesis,
        enrichment,
        publication,
        context_id,
        context_evidence,
    )


def test_cited_technical_context_is_a_dated_ordered_reader_reference() -> None:
    (
        snapshot,
        references,
        extraction,
        projection,
        synthesis,
        enrichment,
        publication,
        context_id,
        context_evidence,
    ) = _cited_technical_context_case()

    assert isinstance(publication, PublicationDocumentV5)
    assert [item.source_document_id for item in publication.references] == [
        references.sources[0].source_document_id,
        context_id,
    ]
    context_reference = publication.references[1]
    assert context_reference.text == (
        "Fortra : NanoDump tool reference — ressource technique de contexte."
    )
    context_source = next(
        item for item in publication.sources if item.source_document_id == context_id
    )
    assert context_source.editorial_role is ProductionEditorialRole.CONTEXT
    assert context_source.source_collection_id == UUID(int=123)
    assert context_source.content_sha256 == "f" * 64
    assert context_source.source_criticality is not None
    assert any(
        ref.source_document_id == context_id
        for ref in synthesis.sections[0].paragraphs[0].evidence_refs
    )
    assert context_evidence.source_document_id == context_id

    from cti_app.application.publication_qa import qa_publication_v5

    qa = qa_publication_v5(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        relevance_projection=projection,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
        publication=publication,
    )
    assert qa["passed"] is True
    assert qa["checks"]["source_provenance"] is True

    restored = publication_document_v5_from_json(publication_document_v5_to_json(publication))
    assert restored == publication
    from cti_app.application.typst_rendering import project_publication_to_typst_model

    render_model = project_publication_to_typst_model(publication)
    rendered_reference = next(
        item
        for item in render_model.content_sections[0]["timeline"]
        if item["source_urls"] == ["https://github.com/fortra/nanodump"]
    )
    assert "display_date" not in rendered_reference
    assert rendered_reference["role_label"] == "Contexte technique"
    assert rendered_reference["text"] == (
        "Fortra: NanoDump tool reference — ressource technique de contexte."
    )

    # A source note, when supplied by Synthesis, remains authoritative.
    noted_synthesis = replace(
        synthesis,
        source_notes=(
            SynthesisSourceNoteV1(
                source_document_id=context_id,
                text="Note de synthèse conservée pour le contexte technique.",
                evidence_refs=(context_evidence,),
            ),
        ),
    )
    noted_enrichment = _enrichment_with(extraction=extraction, synthesis=noted_synthesis)
    noted_publication = build_publication_document_v5(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        relevance_projection=projection,
        synthesis=noted_synthesis,
        editorial_enrichment=noted_enrichment,
    )
    assert (
        next(
            item.text
            for item in noted_publication.references
            if item.source_document_id == context_id
        )
        == "Note de synthèse conservée pour le contexte technique."
    )


def test_uncited_full_technical_resource_stays_out_of_reader_references() -> None:
    (
        snapshot,
        references,
        extraction,
        projection,
        synthesis,
        _enrichment,
        _publication,
        context_id,
        _context_evidence,
    ) = _cited_technical_context_case()
    uncited_synthesis = replace(synthesis, sections=(), source_notes=())
    enrichment = _enrichment_with(extraction=extraction, synthesis=uncited_synthesis)
    publication = build_publication_document_v5(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        relevance_projection=projection,
        synthesis=uncited_synthesis,
        editorial_enrichment=enrichment,
    )

    assert extraction.sources[-1].profile is ExtractionProfile.FULL
    assert context_id not in {item.source_document_id for item in publication.references}
    assert context_id not in {item.source_document_id for item in publication.sources}
    from cti_app.application.publication_qa import qa_publication_v5

    qa = qa_publication_v5(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        relevance_projection=projection,
        synthesis=uncited_synthesis,
        editorial_enrichment=enrichment,
        publication=publication,
    )
    assert qa["passed"] is True


def test_legacy_v5_publication_remains_readable_and_rebuildable() -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    enrichment = build_empty_editorial_enrichment(extraction=extraction, synthesis=synthesis)
    legacy_publication = build_publication_document_v5(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )

    restored = publication_document_v5_from_json(
        publication_document_v5_to_json(legacy_publication)
    )
    rebuilt = build_publication_document_v5(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )
    assert restored == legacy_publication
    assert rebuilt == legacy_publication

    legacy_v4 = build_publication_document_v4(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )
    restored_v4 = parse_publication_document(publication_document_v4_to_json(legacy_v4))
    rebuilt_v4 = build_publication_document_v4(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )
    assert restored_v4 == legacy_v4
    assert rebuilt_v4 == legacy_v4


def _build_v4(enrichment=None):
    snapshot, references, extraction, synthesis = _canonical_inputs()
    if enrichment is None:
        enrichment = build_empty_editorial_enrichment(
            extraction=extraction,
            synthesis=synthesis,
        )
    return build_publication_document_v4(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )


def test_empty_enrichment_has_no_rich_content() -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    enrichment = build_empty_editorial_enrichment(extraction=extraction, synthesis=synthesis)
    v4 = build_publication_document_v4(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )
    assert v4.tables == v4.diagrams == v4.figures == ()


def test_table_is_projected_without_reformulation_and_keeps_evidence() -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    evidence = extraction_evidence_refs_v1(extraction)[0]
    table = _table(evidence)
    enrichment = _enrichment_with(
        extraction=extraction,
        synthesis=synthesis,
        tables=(table,),
    )

    document = build_publication_document_v4(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )

    assert document.tables[0].key == table.key
    assert document.tables[0].caption == table.caption
    assert document.tables[0].columns[0].label == table.columns[0].label
    assert document.tables[0].rows[0].cells == table.rows[0].cells
    assert document.tables[0].rows[0].evidence_refs == table.rows[0].evidence_refs
    assert document.tables[0].placement == table.placement


def test_diagram_is_projected_and_compiled_asset_id_is_preserved() -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    diagram = _diagram(extraction_evidence_refs_v1(extraction)[0])
    enrichment = _enrichment_with(extraction=extraction, synthesis=synthesis, diagrams=(diagram,))

    document = build_publication_document_v4(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )

    assert document.diagrams == (
        PublicationDiagramV1(
            key=diagram.key,
            kind=diagram.kind,
            title=diagram.title,
            caption=diagram.caption,
            direction=diagram.direction,
            nodes=diagram.nodes,
            edges=diagram.edges,
            groups=diagram.groups,
            placement=diagram.placement,
            asset_id=diagram.compiled_asset_id,
        ),
    )


def test_compiled_chart_is_projected_with_its_asset_and_evidence() -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    evidence = extraction_evidence_refs_v1(extraction)[0]
    chart = _chart(evidence)
    enrichment = _enrichment_with(extraction=extraction, synthesis=synthesis, charts=(chart,))

    document = build_publication_document_v4(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )

    assert len(document.charts) == 1
    assert document.charts[0].key == chart.key
    assert document.charts[0].kind is chart.kind
    assert document.charts[0].title == chart.title
    assert document.charts[0].caption == chart.caption
    assert document.charts[0].placement == chart.placement
    assert document.charts[0].asset_id == chart.compiled_asset_id
    assert document.charts[0].evidence_refs == (evidence,)


def test_diagram_without_compiled_asset_is_rejected() -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    enrichment = _enrichment_with(
        extraction=extraction,
        synthesis=synthesis,
        diagrams=(_diagram(extraction_evidence_refs_v1(extraction)[0], asset_id=None),),
    )

    with pytest.raises(PublicationAssemblyValidationError) as failure:
        build_publication_document_v4(
            snapshot=snapshot,
            references=references,
            extraction=extraction,
            synthesis=synthesis,
            editorial_enrichment=enrichment,
        )
    assert failure.value.code is PublicationAssemblyErrorCode.DIAGRAM_ASSET_MISSING


@pytest.mark.parametrize(
    "status", (SourceFigureInclusionStatus.PROPOSED, SourceFigureInclusionStatus.EXCLUDED)
)
def test_non_included_figures_are_silently_absent(status: SourceFigureInclusionStatus) -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    snapshot, references, extraction, synthesis, source_url = _with_extra_source(
        snapshot, references, extraction, synthesis
    )
    figure = _figure(_EXTRA_SOURCE_ID, source_url, status=status)
    enrichment = _enrichment_with(
        extraction=extraction,
        synthesis=synthesis,
        source_figures=(figure,),
    )

    document = build_publication_document_v4(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )

    assert document.figures == ()
    assert _EXTRA_SOURCE_ID not in {source.source_document_id for source in document.sources}


def test_included_figure_uses_content_addressed_asset_and_adds_its_source() -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    snapshot, references, extraction, synthesis, source_url = _with_extra_source(
        snapshot, references, extraction, synthesis
    )
    resolved = _resolved_figure(_EXTRA_SOURCE_ID, source_url)
    figure = _figure(_EXTRA_SOURCE_ID, source_url, resolved=resolved)
    enrichment = _enrichment_with(
        extraction=extraction,
        synthesis=synthesis,
        source_figures=(figure,),
    )

    document = build_publication_document_v4(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )

    assert document.figures[0].asset_id == media_asset_id("d" * 64, "image/png")
    assert document.figures[0].source_document_id == _EXTRA_SOURCE_ID
    assert _EXTRA_SOURCE_ID in {source.source_document_id for source in document.sources}


def test_included_figure_without_resolution_is_rejected() -> None:
    _snapshot, _references, extraction, synthesis = _canonical_inputs()
    source = extraction.sources[0]
    enrichment = _enrichment_with(
        extraction=extraction,
        synthesis=synthesis,
        source_figures=(_figure(source.source_document_id, source.canonical_url, resolved=None),),
    )

    with pytest.raises(PublicationAssemblyValidationError) as failure:
        _build_v4(enrichment)
    assert failure.value.code is PublicationAssemblyErrorCode.SOURCE_FIGURE_UNRESOLVED


@pytest.mark.parametrize(
    ("field", "expected_code"),
    (
        ("decision", PublicationAssemblyErrorCode.SOURCE_FIGURE_INVALID),
        ("sha256", PublicationAssemblyErrorCode.SOURCE_FIGURE_METADATA_MISSING),
        ("mime_type", PublicationAssemblyErrorCode.SOURCE_FIGURE_METADATA_MISSING),
        ("byte_size", PublicationAssemblyErrorCode.SOURCE_FIGURE_METADATA_MISSING),
    ),
)
def test_included_figure_with_invalid_resolution_is_rejected(field, expected_code) -> None:
    _snapshot, _references, extraction, synthesis = _canonical_inputs()
    source = extraction.sources[0]
    resolved = _resolved_figure(source.source_document_id, source.canonical_url)
    update = {field: SourceFigureDecision.PENDING} if field == "decision" else {field: None}
    invalid_resolved = resolved.model_copy(update=update)
    figure = _figure(source.source_document_id, source.canonical_url, resolved=resolved)
    object.__setattr__(figure, "resolved_figure", invalid_resolved)
    enrichment = _enrichment_with(
        extraction=extraction,
        synthesis=synthesis,
        source_figures=(figure,),
    )

    with pytest.raises(PublicationAssemblyValidationError) as failure:
        _build_v4(enrichment)
    assert failure.value.code is expected_code


def test_enrichment_evidence_absent_from_extraction_is_rejected() -> None:
    _snapshot, _references, extraction, synthesis = _canonical_inputs()
    invalid_ref = ExtractionEvidenceRefV1(
        extraction.sources[0].source_document_id, EvidenceKind.FACT, "0" * 64
    )
    enrichment = _enrichment_with(
        extraction=extraction,
        synthesis=synthesis,
        tables=(_table(invalid_ref),),
    )

    with pytest.raises(PublicationAssemblyValidationError) as failure:
        _build_v4(enrichment)
    assert failure.value.code is PublicationAssemblyErrorCode.EVIDENCE_MISSING


def test_table_and_diagram_sources_are_added_to_exact_source_union() -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    snapshot, references, extraction, synthesis, _source_url = _with_extra_source(
        snapshot, references, extraction, synthesis
    )
    extra_ref = next(
        ref
        for ref in extraction_evidence_refs_v1(extraction)
        if ref.source_document_id == _EXTRA_SOURCE_ID
    )
    enrichment = _enrichment_with(
        extraction=extraction,
        synthesis=synthesis,
        tables=(_table(extra_ref),),
        diagrams=(_diagram(extra_ref, key="extra_flow", asset_id=UUID(int=31)),),
    )

    document = build_publication_document_v4(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )

    assert {source.source_document_id for source in document.sources} == {
        *(source.source_document_id for source in extraction.sources),
        _EXTRA_SOURCE_ID,
    }


@pytest.mark.parametrize("field", ("extraction_hash", "synthesis_hash"))
def test_enrichment_lineage_mismatch_is_rejected(field: str) -> None:
    _snapshot, _references, extraction, synthesis = _canonical_inputs()
    enrichment = replace(
        build_empty_editorial_enrichment(extraction=extraction, synthesis=synthesis),
        **{field: "0" * 64},
    )

    with pytest.raises(PublicationAssemblyValidationError) as failure:
        _build_v4(enrichment)
    assert failure.value.code is PublicationAssemblyErrorCode.INPUTS_MISMATCH


def test_enrichment_subject_mismatch_is_rejected() -> None:
    _snapshot, _references, extraction, synthesis = _canonical_inputs()
    enrichment = replace(
        build_empty_editorial_enrichment(extraction=extraction, synthesis=synthesis),
        subject_id=UUID(int=99),
    )

    with pytest.raises(PublicationAssemblyValidationError) as failure:
        _build_v4(enrichment)
    assert failure.value.code is PublicationAssemblyErrorCode.INPUTS_MISMATCH


def test_builder_is_deterministic_in_value_and_serialization() -> None:
    first = _build_v4()
    second = _build_v4()

    assert first == second
    assert json.dumps(
        publication_document_v4_to_json(first), sort_keys=True, separators=(",", ":")
    ) == json.dumps(publication_document_v4_to_json(second), sort_keys=True, separators=(",", ":"))


# Canonical builder validation migrated from the former version-specific suite.


def _canonical_inputs() -> tuple[
    ProductionInputSnapshot,
    ProductionReferenceCorpusV1,
    ProductionExtractionV1,
    ProductionSynthesisV1,
]:
    subject_id = UUID(int=1)
    source_document_id = UUID(int=2)
    content_hash = "c" * 64
    snapshot = ProductionInputSnapshot(
        production_run_id=UUID(int=3),
        edition_id=UUID(int=4),
        subject_id=subject_id,
        subject_version=1,
        subject_title="Example subject",
        subject_tlp=TLP.CLEAR,
        selection_decision_id=UUID(int=5),
        origin_discovery_subject_id=UUID(int=6),
        canonical_discovery_subject_id=UUID(int=7),
        discovery_snapshot_id=UUID(int=8),
        discovery_snapshot_version=1,
        member_candidate_ids=(),
        discovery_summary="Example discovery summary",
        actor_or_campaign="Example actor",
        period_start=date(2025, 1, 1),
        period_end=date(2025, 1, 31),
        publication_language="en",
        research_date=date(2025, 2, 1),
    )
    references = ProductionReferenceCorpusV1(
        schema_version=1,
        subject_id=subject_id,
        research_date=snapshot.research_date,
        production_input_hash=snapshot.input_hash,
        research_status=ProductionReferenceResearchStatus.COMPLETED,
        sources=(
            ProductionReferenceSourceV1(
                canonical_url="https://example.com/report",
                tier=ProductionReferenceTier.CORE,
                kind=ProductionReferenceKind.PUBLICATION,
                role=SourceRole.PRIMARY,
                title="Example report",
                publisher="Example publisher",
                published_at=None,
                source_collection_id=UUID(int=9),
                source_document_id=source_document_id,
                discovery_candidate_ids=(),
                collection_state=CollectionState.ARCHIVED,
                content_sha256=content_hash,
                relevance_reason="Relevant report",
                proposed_by_model=False,
                eligible_for_extraction=True,
            ),
        ),
        warnings=(),
    )
    fact = ExtractionFactV1(
        category="actors",
        value="Example actor",
        attack_id=None,
        context="",
        evidence_quote="The source identifies the actor.",
        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
        source_document_ids=(source_document_id,),
    )
    source = ProductionSourceExtractionV1(
        source_document_id=source_document_id,
        canonical_url="https://example.com/report",
        content_sha256=content_hash,
        tier=ProductionReferenceTier.CORE,
        kind=ProductionReferenceKind.PUBLICATION,
        role=SourceRole.PRIMARY,
        profile=ExtractionProfile.FULL,
        checkpoint_id=None,
        reuse_state=ExtractionReuseState.FRESH,
        facts=(
            fact,
            replace(
                fact,
                category="infrastructure",
                value="example.net",
                evidence_quote="The source identifies example.net.",
            ),
        ),
        events=(),
        indicators=(),
        rules=(),
        uncertainties=(),
    )
    extraction = ProductionExtractionV1(
        schema_version=1,
        subject_id=subject_id,
        production_input_hash=snapshot.input_hash,
        references_corpus_hash=references_corpus_hash(references),
        profile_policy_version=EXTRACTION_PROFILE_POLICY_VERSION,
        sources=(source,),
        omitted_sources=(),
        warnings=(),
    )
    evidence = extraction_evidence_refs_v1(extraction)[0]
    synthesis = ProductionSynthesisV1(
        schema_version=PRODUCTION_SYNTHESIS_SCHEMA_VERSION,
        subject_id=subject_id,
        production_input_hash=snapshot.input_hash,
        extraction_hash=canonical_extraction_hash(extraction),
        publication_language="en",
        synthesis_policy_version=SYNTHESIS_POLICY_VERSION,
        title="[Example actor] Example synthesis",
        lead=(SynthesisParagraphV1("Example finding.", (evidence,)),),
        sections=(),
        timeline=(),
        uncertainties=(),
        warnings=(),
    )
    return snapshot, references, extraction, synthesis


def _publication_case_with_content_variants(
    content_hashes: tuple[str, ...],
    *,
    reverse_sources: bool = False,
    shared_duplicate_checkpoint: bool = False,
) -> tuple[
    ProductionInputSnapshot,
    ProductionReferenceCorpusV1,
    ProductionExtractionV1,
    ProductionSynthesisV1,
]:
    snapshot, base_references, base_extraction, base_synthesis = _canonical_inputs()
    core_reference = replace(base_references.sources[0], published_at=date(2025, 1, 10))
    checkpoint_id = UUID(int=900) if shared_duplicate_checkpoint else None
    core_extraction = replace(base_extraction.sources[0], checkpoint_id=checkpoint_id)
    reference_sources = [core_reference]
    extraction_sources = [core_extraction]
    alias_ids: list[UUID] = []

    for index, content_hash in enumerate(content_hashes, start=1):
        source_id = UUID(int=200 + index)
        source_url = f"https://example.com/report?page={index}"
        alias_ids.append(source_id)
        reference_sources.append(
            replace(
                core_reference,
                canonical_url=source_url,
                tier=ProductionReferenceTier.SUPPORTING,
                role=SourceRole.UNKNOWN,
                editorial_role=ProductionEditorialRole.CONTEXT,
                title=f"Report page {index}",
                published_at=date(2025, 1, 5 + index),
                source_collection_id=UUID(int=300 + index),
                source_document_id=source_id,
                content_sha256=content_hash,
                relevance_reason="Same reporting page collected with another URL",
            )
        )
        extraction_sources.append(
            replace(
                core_extraction,
                source_document_id=source_id,
                canonical_url=source_url,
                content_sha256=content_hash,
                tier=ProductionReferenceTier.SUPPORTING,
                role=SourceRole.UNKNOWN,
                profile=ExtractionProfile.IOC_RULES,
                checkpoint_id=checkpoint_id,
                reuse_state=(
                    ExtractionReuseState.CONTENT_DUPLICATE
                    if content_hash == core_reference.content_sha256 or shared_duplicate_checkpoint
                    else ExtractionReuseState.FRESH
                ),
                facts=tuple(
                    replace(fact, source_document_ids=(source_id,))
                    for fact in core_extraction.facts
                ),
                editorial_role=ProductionEditorialRole.CONTEXT,
                profile_reason_code=ExtractionProfileReasonCode.SUPPORTING_CONTEXT,
            )
        )

    if reverse_sources:
        reference_sources.reverse()
        extraction_sources.reverse()
    references = replace(base_references, sources=tuple(reference_sources))
    extraction = replace(
        base_extraction,
        references_corpus_hash=references_corpus_hash(references),
        sources=tuple(extraction_sources),
    )
    evidence_refs = extraction_evidence_refs_v1(extraction)
    note_source_id = alias_ids[-1]
    note_evidence_ref = next(
        ref for ref in evidence_refs if ref.source_document_id == note_source_id
    )
    lead_evidence_ref = next(
        ref for ref in evidence_refs if ref.source_document_id == core_reference.source_document_id
    )
    synthesis = replace(
        base_synthesis,
        extraction_hash=canonical_extraction_hash(extraction),
        lead=(SynthesisParagraphV1("Example finding.", (lead_evidence_ref,)),),
        source_notes=(
            SynthesisSourceNoteV1(
                source_document_id=note_source_id,
                text="The query variant confirms the reported finding.",
                evidence_refs=(note_evidence_ref,),
            ),
        ),
    )
    return snapshot, references, extraction, synthesis


def _build_publication_for_content_variants(
    content_hashes: tuple[str, ...],
    *,
    reverse_sources: bool = False,
    shared_duplicate_checkpoint: bool = False,
) -> tuple[
    PublicationDocumentV5,
    ProductionReferenceCorpusV1,
    ProductionExtractionV1,
    ProductionSynthesisV1,
]:
    snapshot, references, extraction, synthesis = _publication_case_with_content_variants(
        content_hashes,
        reverse_sources=reverse_sources,
        shared_duplicate_checkpoint=shared_duplicate_checkpoint,
    )
    enrichment = build_empty_editorial_enrichment(extraction=extraction, synthesis=synthesis)
    publication = build_publication_document_v5(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )
    return publication, references, extraction, synthesis


def test_publication_v5_deduplicates_same_archive_but_keeps_source_lineage() -> None:
    from cti_app.application.typst_rendering import project_publication_to_typst_model

    publication, references, extraction, synthesis = _build_publication_for_content_variants(
        ("c" * 64,)
    )
    representative_id = UUID(int=2)
    duplicate_id = UUID(int=201)

    assert len(references.sources) == 2
    assert [item.source_document_id for item in publication.references] == [representative_id]
    assert publication.references[0].text == ("The query variant confirms the reported finding.")
    assert any(
        ref.source_document_id == duplicate_id for ref in publication.references[0].evidence_refs
    )
    document_sources = {source.source_document_id: source for source in publication.sources}
    assert set(document_sources) == {representative_id, duplicate_id}
    assert document_sources[duplicate_id].canonical_url == "https://example.com/report?page=1"
    assert all(
        any(
            evidence_ref.source_document_id == reference.source_document_id
            and evidence_ref.kind.value == reference.kind.value
            and evidence_ref.evidence_key == reference.evidence_key
            for evidence_ref in extraction_evidence_refs_v1(extraction)
        )
        for paragraph in publication.lead
        for reference in paragraph.evidence_refs
    )
    assert any(
        ref.source_document_id == duplicate_id
        for ref in extraction_evidence_refs_v1(extraction)
        if ref in synthesis.source_notes[0].evidence_refs
    )
    restored = publication_document_v5_from_json(publication_document_v5_to_json(publication))
    assert restored.references == publication.references
    assert {source.source_document_id for source in restored.sources} == {
        representative_id,
        duplicate_id,
    }

    reference_anchors = {
        item.anchor
        for item in publication.semantic_text.paragraphs
        if item.anchor.startswith("reference:")
    }
    assert reference_anchors == {"reference:0001"}
    render_model = project_publication_to_typst_model(publication)
    published_rows = render_model.content_sections[0]["timeline"]
    assert len(published_rows) == 1
    assert published_rows[0]["source_urls"] == ["https://example.com/report"]
    assert published_rows[0]["display_date"] == "10 janvier 2025"


def test_publication_v5_keeps_query_variants_without_shared_content_identity() -> None:
    publication, _, _, _ = _build_publication_for_content_variants(("d" * 64,))

    assert len(publication.references) == 2
    assert {item.source_document_id for item in publication.references} == {
        UUID(int=2),
        UUID(int=201),
    }


def test_publication_v5_deduplicates_repeated_source_document_identity() -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    canonical_source = references.sources[0]
    second_url = replace(
        canonical_source,
        canonical_url="https://example.com/report?page=1",
        source_collection_id=UUID(int=100),
        tier=ProductionReferenceTier.SUPPORTING,
        role=SourceRole.UNKNOWN,
        editorial_role=ProductionEditorialRole.CONTEXT,
        title="Alternate report URL",
    )
    references = replace(references, sources=(second_url, canonical_source))
    extraction = replace(
        extraction,
        references_corpus_hash=references_corpus_hash(references),
    )
    synthesis = replace(synthesis, extraction_hash=canonical_extraction_hash(extraction))
    enrichment = build_empty_editorial_enrichment(extraction=extraction, synthesis=synthesis)

    publication = build_publication_document_v5(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )

    assert len(references.sources) == 2
    assert [item.source_document_id for item in publication.references] == [UUID(int=2)]
    assert [source.canonical_url for source in publication.sources] == [
        "https://example.com/report"
    ]


def test_publication_v5_uses_duplicate_extraction_checkpoint_as_content_proof() -> None:
    publication, _, _, _ = _build_publication_for_content_variants(
        ("d" * 64,), shared_duplicate_checkpoint=True
    )

    assert [item.source_document_id for item in publication.references] == [UUID(int=2)]


def test_publication_v5_deduplication_is_stable_for_three_duplicates_and_input_order() -> None:
    hashes = ("c" * 64, "c" * 64, "c" * 64)
    first, _, _, _ = _build_publication_for_content_variants(hashes)
    reversed_input, _, _, _ = _build_publication_for_content_variants(hashes, reverse_sources=True)

    assert len(first.references) == 1
    assert len(reversed_input.references) == 1
    assert first.references == reversed_input.references
    assert first.sources == reversed_input.sources
    assert first.references[0].source_document_id == UUID(int=2)


def test_assembly_input_hash_uses_exact_canonical_functional_payload() -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    assert publication_builder.ASSEMBLY_POLICY_VERSION == "17-publication-v8-m19-format"
    enrichment = build_empty_editorial_enrichment(extraction=extraction, synthesis=synthesis)
    payload = {
        "snapshot_input_hash": snapshot.input_hash,
        "references_hash": references_corpus_hash(references),
        "extraction_hash": canonical_extraction_hash(extraction),
        "synthesis_hash": hashlib.sha256(
            ProductionArtifactStore.canonical_json_bytes(production_synthesis_to_json(synthesis))
        ).hexdigest(),
        "editorial_enrichment_hash": canonical_editorial_enrichment_hash(enrichment),
        "relevance_projection_hash": None,
        "publication_document_schema_version": PUBLICATION_DOCUMENT_V8_SCHEMA_VERSION,
        "article_format_policy_version": publication_builder.ARTICLE_FORMAT_POLICY_VERSION,
        "assembly_policy_version": publication_builder.ASSEMBLY_POLICY_VERSION,
        "legitimate_services_policy_version": "legitimate-services-v1",
        "semantic_annotation_policy_version": SEMANTIC_ANNOTATION_POLICY_VERSION,
    }

    expected_hash = hashlib.sha256(
        ProductionArtifactStore.canonical_json_bytes(payload)
    ).hexdigest()
    legacy_hash = hashlib.sha256(
        ProductionArtifactStore.canonical_json_bytes(
            {**payload, "assembly_policy_version": "8-adaptive-synthesis-section-headings"}
        )
    ).hexdigest()
    assert expected_hash != legacy_hash
    assert (
        compute_assembly_input_hash(
            snapshot=snapshot,
            references=references,
            extraction=extraction,
            synthesis=synthesis,
            editorial_enrichment=enrichment,
        )
        == expected_hash
    )
    assert (
        compute_assembly_input_hash(
            snapshot=snapshot,
            references=references,
            extraction=extraction,
            synthesis=synthesis,
            editorial_enrichment=enrichment,
        )
        == expected_hash
    )

    reconstructed_snapshot = replace(snapshot)
    reconstructed_references = replace(references)
    reconstructed_extraction = replace(extraction)
    reconstructed_synthesis = replace(synthesis)
    assert (
        compute_assembly_input_hash(
            snapshot=reconstructed_snapshot,
            references=reconstructed_references,
            extraction=reconstructed_extraction,
            synthesis=reconstructed_synthesis,
            editorial_enrichment=enrichment,
        )
        == expected_hash
    )


def test_assembly_input_hash_changes_with_each_functional_component(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    enrichment = build_empty_editorial_enrichment(extraction=extraction, synthesis=synthesis)
    original = compute_assembly_input_hash(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )

    changed_snapshot = replace(
        snapshot,
        subject_title="Changed subject",
        input_hash="",
        reuse_basis_hash="",
    )
    assert changed_snapshot.input_hash != snapshot.input_hash
    assert (
        compute_assembly_input_hash(
            snapshot=changed_snapshot,
            references=references,
            extraction=extraction,
            synthesis=synthesis,
            editorial_enrichment=enrichment,
        )
        != original
    )

    changed_reference = replace(references.sources[0], title="Changed report")
    changed_references = replace(references, sources=(changed_reference,))
    assert (
        compute_assembly_input_hash(
            snapshot=snapshot,
            references=changed_references,
            extraction=extraction,
            synthesis=synthesis,
            editorial_enrichment=enrichment,
        )
        != original
    )

    changed_extraction = replace(extraction, warnings=("Changed extraction",))
    assert (
        compute_assembly_input_hash(
            snapshot=snapshot,
            references=references,
            extraction=changed_extraction,
            synthesis=synthesis,
            editorial_enrichment=enrichment,
        )
        != original
    )

    changed_synthesis = replace(synthesis, title="[Example actor] Changed synthesis")
    assert (
        compute_assembly_input_hash(
            snapshot=snapshot,
            references=references,
            extraction=extraction,
            synthesis=changed_synthesis,
            editorial_enrichment=enrichment,
        )
        != original
    )

    changed_enrichment = replace(enrichment, warnings=("Editorial note",))
    assert (
        compute_assembly_input_hash(
            snapshot=snapshot,
            references=references,
            extraction=extraction,
            synthesis=synthesis,
            editorial_enrichment=changed_enrichment,
        )
        != original
    )

    monkeypatch.setattr(
        publication_builder,
        "PUBLICATION_DOCUMENT_V8_SCHEMA_VERSION",
        "changed-schema",
    )
    assert (
        compute_assembly_input_hash(
            snapshot=snapshot,
            references=references,
            extraction=extraction,
            synthesis=synthesis,
            editorial_enrichment=enrichment,
        )
        != original
    )

    monkeypatch.setattr(
        publication_builder,
        "ASSEMBLY_POLICY_VERSION",
        "3-subject-relevance-projection",
    )
    assert (
        compute_assembly_input_hash(
            snapshot=snapshot,
            references=references,
            extraction=extraction,
            synthesis=synthesis,
            editorial_enrichment=enrichment,
        )
        != original
    )


def test_assembly_input_hash_api_excludes_runtime_and_renderer_inputs() -> None:
    parameters = signature(compute_assembly_input_hash).parameters
    assert tuple(parameters) == (
        "snapshot",
        "references",
        "extraction",
        "synthesis",
        "editorial_enrichment",
        "relevance_projection",
    )
    assert all(parameter.kind is Parameter.KEYWORD_ONLY for parameter in parameters.values())


def test_semantic_policy_invalidates_assembly_but_not_model_call_identities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    enrichment = build_empty_editorial_enrichment(extraction=extraction, synthesis=synthesis)
    assembly_before = compute_assembly_input_hash(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )
    synthesis_call_before = synthesis_invocation_hash(
        snapshot,
        extraction,
        build_synthesis_evidence_pack(snapshot, extraction),
        "4" * 64,
    )
    enrichment_pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis)
    enrichment_call_before = compute_editorial_enrichment_invocation_hash(
        extraction=extraction,
        synthesis=synthesis,
        evidence_pack_hash=editorial_enrichment_evidence_pack_hash(enrichment_pack),
        access_policy_hash="5" * 64,
    )

    monkeypatch.setattr(
        publication_builder,
        "SEMANTIC_ANNOTATION_POLICY_VERSION",
        "semantic-annotation-policy-v2",
    )
    assembly_after = compute_assembly_input_hash(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )
    synthesis_call_after = synthesis_invocation_hash(
        snapshot,
        extraction,
        build_synthesis_evidence_pack(snapshot, extraction),
        "4" * 64,
    )
    enrichment_call_after = compute_editorial_enrichment_invocation_hash(
        extraction=extraction,
        synthesis=synthesis,
        evidence_pack_hash=editorial_enrichment_evidence_pack_hash(enrichment_pack),
        access_policy_hash="5" * 64,
    )

    assert assembly_after != assembly_before
    assert synthesis_call_after == synthesis_call_before
    assert enrichment_call_after == enrichment_call_before

    render_identity = {
        "publication_artifact_id": UUID(int=77),
        "publication_content_sha256": "1" * 64,
        "renderer": "typst",
        "renderer_version": "publication-v5-typst-v1",
        "template_version": "chp-article-v2-analytic-layout",
        "template_sha256": "2" * 64,
        "compiler": "typst",
        "compiler_version": "0.15.1",
        "format": "pdf",
        "font_bundle_version": "chp-fonts-v1",
        "render_policy_version": "typst-publication-v1",
    }
    palette_before = compute_publication_render_input_hash(**render_identity)
    palette_after = compute_publication_render_input_hash(
        **{**render_identity, "template_sha256": "3" * 64}
    )
    assert palette_after != palette_before
    assert (
        compute_assembly_input_hash(
            snapshot=snapshot,
            references=references,
            extraction=extraction,
            synthesis=synthesis,
            editorial_enrichment=enrichment,
        )
        == assembly_after
    )


def test_publication_v4_validators_accept_matching_canonical_inputs() -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()

    _validate_publication_lineage(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
    )
    _validate_synthesis_evidence_refs(extraction=extraction, synthesis=synthesis)


def test_publication_v5_applies_deterministic_extraction_roles_without_proposals() -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    lead = SynthesisParagraphV1(
        "Example actor used example.net.",
        extraction_evidence_refs_v1(extraction),
    )
    synthesis = replace(synthesis, lead=(lead,))
    enrichment = build_empty_editorial_enrichment(extraction=extraction, synthesis=synthesis)

    document = build_publication_document_v5(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )
    lead_spans = next(
        paragraph.spans
        for paragraph in document.semantic_text.paragraphs
        if paragraph.anchor == "lead:0001"
    )

    assert not enrichment.annotations
    assert "".join(span.text for span in lead_spans) == document.lead[0].text
    assert any(span.text == "Example actor" and span.role.value == "actor" for span in lead_spans)
    assert any(span.text == "example.net" and span.role.value == "technical" for span in lead_spans)


def test_publication_v5_projects_editorial_text_style_overrides() -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    lead = SynthesisParagraphV1(
        "Example actor used example.net.",
        extraction_evidence_refs_v1(extraction),
    )
    synthesis = replace(synthesis, lead=(lead,))
    enrichment = replace(
        build_empty_editorial_enrichment(extraction=extraction, synthesis=synthesis),
        schema_version=12,
        enrichment_policy_version=EDITORIAL_ENRICHMENT_V12_POLICY_VERSION,
        text_style_overrides=(
            TextStyleOverrideV1("lead:0001", "Example actor", 0, SemanticRole.MALWARE),
        ),
    )

    document = build_publication_document_v5(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )
    lead_spans = next(
        paragraph.spans
        for paragraph in document.semantic_text.paragraphs
        if paragraph.anchor == "lead:0001"
    )

    assert any(
        span.text == "Example actor" and span.role is SemanticRole.MALWARE and span.forced
        for span in lead_spans
    )
    assert "".join(span.text for span in lead_spans) == lead.text
    serialized_spans = publication_document_v5_to_json(document)["rich_text"]["paragraphs"]
    assert all(
        "forced" not in span for paragraph in serialized_spans for span in paragraph["spans"]
    )


def test_publication_v5_propagates_a_port_literal_to_every_exact_occurrence() -> None:
    from cti_app.application.publication_qa import qa_publication_v5

    snapshot, references, extraction, synthesis = _canonical_inputs()
    evidence_refs = extraction_evidence_refs_v1(extraction)
    synthesis = replace(
        synthesis,
        lead=(
            SynthesisParagraphV1(
                "Les données reçues sont renvoyées vers back.js sur le port 10020.",
                evidence_refs,
            ),
            SynthesisParagraphV1(
                "La télémétrie recherche les ports 10020\u201310022 et écarte sub10020.",
                evidence_refs,
            ),
        ),
    )
    enrichment = build_empty_editorial_enrichment(extraction=extraction, synthesis=synthesis)

    publication = build_publication_document_v5(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )
    spans_by_anchor = {
        paragraph.anchor: paragraph.spans for paragraph in publication.semantic_text.paragraphs
    }
    qa = qa_publication_v5(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
        publication=publication,
    )

    assert any(
        span.text == "10020" and span.role.value == "technical_literal"
        for span in spans_by_anchor["lead:0001"]
    )
    assert any(
        span.text == "10020" and span.role.value == "technical_literal"
        for span in spans_by_anchor["lead:0002"]
    )
    assert any(
        span.role.value == "text" and "sub10020" in span.text
        for span in spans_by_anchor["lead:0002"]
    )
    assert qa["checks"]["semantic_annotation_coverage"] is True
    assert qa["passed"] is True


@pytest.mark.parametrize("artifact", ("snapshot", "references", "extraction", "synthesis"))
def test_publication_v4_lineage_rejects_each_subject_mismatch(artifact: str) -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    mismatched_subject_id = UUID(int=99)
    if artifact == "snapshot":
        snapshot = replace(
            snapshot,
            subject_id=mismatched_subject_id,
            input_hash="",
            reuse_basis_hash="",
        )
    elif artifact == "references":
        references = replace(references, subject_id=mismatched_subject_id)
    elif artifact == "extraction":
        extraction = replace(extraction, subject_id=mismatched_subject_id)
    else:
        synthesis = replace(synthesis, subject_id=mismatched_subject_id)

    with pytest.raises(ValueError, match="same subject identity"):
        _validate_publication_lineage(
            snapshot=snapshot,
            references=references,
            extraction=extraction,
            synthesis=synthesis,
        )


def test_publication_v4_lineage_rejects_extraction_snapshot_hash_mismatch() -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    extraction = replace(extraction, production_input_hash="0" * 64)

    with pytest.raises(ValueError, match="production input snapshot"):
        _validate_publication_lineage(
            snapshot=snapshot,
            references=references,
            extraction=extraction,
            synthesis=synthesis,
        )


def test_publication_v4_lineage_rejects_synthesis_snapshot_hash_mismatch() -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    synthesis = replace(synthesis, production_input_hash="0" * 64)

    with pytest.raises(ValueError, match="production input snapshot"):
        _validate_publication_lineage(
            snapshot=snapshot,
            references=references,
            extraction=extraction,
            synthesis=synthesis,
        )


def test_publication_v4_lineage_rejects_references_hash_mismatch() -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    extraction = replace(extraction, references_corpus_hash="0" * 64)

    with pytest.raises(ValueError, match="canonical references corpus"):
        _validate_publication_lineage(
            snapshot=snapshot,
            references=references,
            extraction=extraction,
            synthesis=synthesis,
        )


def test_publication_v4_lineage_rejects_extraction_hash_mismatch() -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    synthesis = replace(synthesis, extraction_hash="0" * 64)

    with pytest.raises(ValueError, match="canonical extraction"):
        _validate_publication_lineage(
            snapshot=snapshot,
            references=references,
            extraction=extraction,
            synthesis=synthesis,
        )


@pytest.mark.parametrize("invalid_part", ("source", "key", "kind"))
def test_synthesis_evidence_validation_rejects_noncurrent_identity(
    invalid_part: str,
) -> None:
    _snapshot, _references, extraction, synthesis = _canonical_inputs()
    current_ref = extraction_evidence_refs_v1(extraction)[0]
    if invalid_part == "source":
        invalid_ref = replace(current_ref, source_document_id=UUID(int=99))
    elif invalid_part == "key":
        invalid_ref = replace(current_ref, evidence_key="0" * 64)
    else:
        invalid_ref = replace(current_ref, kind=EvidenceKind.EVENT)
    synthesis = replace(
        synthesis,
        lead=(SynthesisParagraphV1("Invalid citation.", (invalid_ref,)),),
    )

    with pytest.raises(ValueError, match="absent from the current extraction"):
        _validate_synthesis_evidence_refs(extraction=extraction, synthesis=synthesis)


def _technical_evidence_publication_case() -> tuple[dict[str, Any], PublicationDocumentV4]:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    source = extraction.sources[0]
    indicator = ExtractionIndicatorV1(
        value="c2.example.com",
        artifact_type=ArtifactType.DOMAIN,
        indicator_status=ExtractionIndicatorStatus.CONFIRMED_IOC,
        context="Published command infrastructure.",
        evidence_quote="The report identifies c2.example.com as command infrastructure.",
        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
        source_document_ids=(source.source_document_id,),
    )
    rule_body = 'rule DinDoor { strings: $domain = "c2.example.com" condition: $domain }'
    rule = ExtractionRuleV1(
        rule_type=DetectionRuleType.YARA,
        name="DinDoor domain rule",
        body=rule_body,
        sha256=hashlib.sha256(rule_body.encode()).hexdigest(),
        context="Detects the published command domain.",
        evidence_quote=f"The report publishes this rule: {rule_body}",
        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
        source_document_ids=(source.source_document_id,),
    )
    extraction = replace(
        extraction,
        sources=(replace(source, indicators=(indicator,), rules=(rule,)),),
    )
    refs_by_kind = {ref.kind: ref for ref, _payload in extraction_evidence_elements(extraction)}
    synthesis = replace(
        synthesis,
        extraction_hash=canonical_extraction_hash(extraction),
        sections=(
            SynthesisSectionV1(
                kind=SynthesisSectionKind.INFECTION_CHAIN,
                heading="Infrastructure C2",
                paragraphs=(
                    SynthesisParagraphV1(
                        "Le domaine c2.example.com figure dans une règle YARA de détection.",
                        (refs_by_kind[EvidenceKind.INDICATOR], refs_by_kind[EvidenceKind.RULE]),
                    ),
                ),
            ),
        ),
    )
    enrichment = build_empty_editorial_enrichment(extraction=extraction, synthesis=synthesis)
    inputs: dict[str, Any] = {
        "snapshot": snapshot,
        "references": references,
        "extraction": extraction,
        "synthesis": synthesis,
        "editorial_enrichment": enrichment,
    }
    publication = build_publication_document_v4(**inputs)
    return inputs, publication


def test_synthesis_publication_preserves_technical_evidence_in_infection_chain() -> None:
    _inputs, publication = _technical_evidence_publication_case()

    section = publication.sections[0]
    assert section.kind is PublicationSectionKind.INFECTION_CHAIN
    assert section.heading == "Infrastructure C2"
    assert {ref.kind for ref in section.paragraphs[0].evidence_refs} == {
        PublicationEvidenceKind.INDICATOR,
        PublicationEvidenceKind.RULE,
    }


def test_synthesis_publication_projection_preserves_narrative_and_order() -> None:
    _snapshot, _references, extraction, synthesis = _canonical_inputs()
    evidence = extraction_evidence_refs_v1(extraction)
    assert len(evidence) == 2
    source_document_id = evidence[0].source_document_id
    synthesis = replace(
        synthesis,
        lead=(
            SynthesisParagraphV1("Lead first.", (evidence[1],)),
            SynthesisParagraphV1("Lead second.", (evidence[0],)),
        ),
        sections=(
            SynthesisSectionV1(
                kind=SynthesisSectionKind.OVERVIEW,
                heading="",
                paragraphs=(SynthesisParagraphV1("Overview text.", (evidence[0],)),),
            ),
            SynthesisSectionV1(
                kind=SynthesisSectionKind.TECHNICAL,
                heading="",
                paragraphs=(
                    SynthesisParagraphV1("Technical first.", (evidence[1],)),
                    SynthesisParagraphV1("Technical second.", (evidence[0],)),
                ),
            ),
        ),
        timeline=(
            SynthesisTimelineEntryV1(
                event_date=date(2025, 1, 8),
                date_text="8 January",
                text="Dated event text.",
                evidence_refs=(evidence[1],),
            ),
            SynthesisTimelineEntryV1(
                event_date=None,
                date_text=None,
                text="Undated event text.",
                evidence_refs=(evidence[0],),
            ),
        ),
        uncertainties=(
            SynthesisUncertaintyV1("Uncertainty one.", (source_document_id,)),
            SynthesisUncertaintyV1("Uncertainty two.", (source_document_id,)),
        ),
    )

    projection = _project_synthesis_publication(extraction=extraction, synthesis=synthesis)

    def publication_ref(ref: ExtractionEvidenceRefV1) -> PublicationEvidenceRefV1:
        return PublicationEvidenceRefV1(
            source_document_id=ref.source_document_id,
            kind=PublicationEvidenceKind(ref.kind.value),
            evidence_key=ref.evidence_key,
        )

    assert projection.lead == (
        PublicationParagraphV1("Lead first.", (publication_ref(evidence[1]),)),
        PublicationParagraphV1("Lead second.", (publication_ref(evidence[0]),)),
    )
    assert projection.sections == (
        PublicationSectionV1(
            PublicationSectionKind.OVERVIEW,
            "",
            (PublicationParagraphV1("Overview text.", (publication_ref(evidence[0]),)),),
        ),
        PublicationSectionV1(
            PublicationSectionKind.TECHNICAL,
            "",
            (
                PublicationParagraphV1("Technical first.", (publication_ref(evidence[1]),)),
                PublicationParagraphV1("Technical second.", (publication_ref(evidence[0]),)),
            ),
        ),
    )
    assert projection.timeline == (
        PublicationTimelineEntryV1(
            date(2025, 1, 8),
            "8 January",
            "Dated event text.",
            (publication_ref(evidence[1]),),
        ),
        PublicationTimelineEntryV1(
            None,
            None,
            "Undated event text.",
            (publication_ref(evidence[0]),),
        ),
    )
    assert projection.uncertainties == ()
    assert projection.used_source_document_ids == frozenset({source_document_id})

    reversed_synthesis = replace(
        synthesis,
        lead=tuple(reversed(synthesis.lead)),
        sections=tuple(reversed(synthesis.sections)),
    )
    reversed_projection = _project_synthesis_publication(
        extraction=extraction,
        synthesis=reversed_synthesis,
    )
    assert reversed_projection.lead == tuple(reversed(projection.lead))
    assert reversed_projection.sections == tuple(reversed(projection.sections))


def test_synthesis_publication_projection_validates_evidence_before_conversion() -> None:
    _snapshot, _references, extraction, synthesis = _canonical_inputs()
    current_ref = extraction_evidence_refs_v1(extraction)[0]
    invalid_ref = replace(current_ref, evidence_key="0" * 64)
    synthesis = replace(
        synthesis,
        lead=(SynthesisParagraphV1("Invalid citation.", (invalid_ref,)),),
    )

    with pytest.raises(ValueError, match="absent from the current extraction"):
        _project_synthesis_publication(extraction=extraction, synthesis=synthesis)


def test_publication_ioc_projection_normalizes_deduplicates_and_merges_provenance() -> None:
    _snapshot, _references, extraction, synthesis = _canonical_inputs()
    source_a = extraction.sources[0]
    source_b_id = UUID(int=5)

    def indicator(
        value: str,
        artifact_type: ArtifactType,
        status: ExtractionIndicatorStatus,
        source_document_id: UUID,
    ) -> ExtractionIndicatorV1:
        return ExtractionIndicatorV1(
            value=value,
            artifact_type=artifact_type,
            indicator_status=status,
            context="",
            evidence_quote=f"The source identifies {value}.",
            evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
            source_document_ids=(source_document_id,),
        )

    source_a = replace(
        source_a,
        indicators=(
            indicator(
                "Example[.]COM.",
                ArtifactType.DOMAIN,
                ExtractionIndicatorStatus.CONFIRMED_IOC,
                source_a.source_document_id,
            ),
            indicator(
                "Analyst[at]Example[.]COM",
                ArtifactType.EMAIL,
                ExtractionIndicatorStatus.CONFIRMED_IOC,
                source_a.source_document_id,
            ),
            indicator(
                "A" * 64,
                ArtifactType.HASH,
                ExtractionIndicatorStatus.CONFIRMED_IOC,
                source_a.source_document_id,
            ),
            indicator(
                "2001:DB8::1",
                ArtifactType.IP,
                ExtractionIndicatorStatus.CONFIRMED_IOC,
                source_a.source_document_id,
            ),
            indicator(
                "HXXPS://Example[.]COM/Path",
                ArtifactType.URL,
                ExtractionIndicatorStatus.CONFIRMED_IOC,
                source_a.source_document_id,
            ),
            indicator(
                "contextual.example",
                ArtifactType.DOMAIN,
                ExtractionIndicatorStatus.CONTEXTUAL,
                source_a.source_document_id,
            ),
            *(
                indicator(
                    "rule artifact",
                    artifact_type,
                    ExtractionIndicatorStatus.CONFIRMED_IOC,
                    source_a.source_document_id,
                )
                for artifact_type in (
                    ArtifactType.YARA_RULE,
                    ArtifactType.SIGMA_RULE,
                    ArtifactType.SURICATA_RULE,
                )
            ),
        ),
    )
    source_b = replace(
        source_a,
        source_document_id=source_b_id,
        canonical_url="https://example.com/second",
        facts=(),
        events=(),
        indicators=(
            indicator(
                "example.com",
                ArtifactType.DOMAIN,
                ExtractionIndicatorStatus.CONFIRMED_IOC,
                source_b_id,
            ),
        ),
        uncertainties=(),
    )
    extraction = replace(extraction, sources=(source_a, source_b))
    synthesis = replace(
        synthesis,
        uncertainties=(
            SynthesisUncertaintyV1("Uncertain finding.", (source_a.source_document_id,)),
        ),
    )
    narrative = _project_synthesis_publication(extraction=extraction, synthesis=synthesis)

    projection = _project_publication_iocs(extraction=extraction, narrative=narrative)

    assert projection.indicators == (
        PublicationIndicatorGroupV1(
            ArtifactType.DOMAIN,
            (
                PublicationIndicatorV1(
                    "example.com",
                    "example.com",
                    ArtifactType.DOMAIN,
                    (source_a.source_document_id, source_b_id),
                ),
            ),
        ),
        PublicationIndicatorGroupV1(
            ArtifactType.EMAIL,
            (
                PublicationIndicatorV1(
                    "Analyst@example.com",
                    "Analyst@example.com",
                    ArtifactType.EMAIL,
                    (source_a.source_document_id,),
                ),
            ),
        ),
        PublicationIndicatorGroupV1(
            ArtifactType.HASH,
            (
                PublicationIndicatorV1(
                    "a" * 64,
                    "a" * 64,
                    ArtifactType.HASH,
                    (source_a.source_document_id,),
                ),
            ),
        ),
        PublicationIndicatorGroupV1(
            ArtifactType.IP,
            (
                PublicationIndicatorV1(
                    "2001:db8::1",
                    "2001:db8::1",
                    ArtifactType.IP,
                    (source_a.source_document_id,),
                ),
            ),
        ),
        PublicationIndicatorGroupV1(
            ArtifactType.URL,
            (
                PublicationIndicatorV1(
                    "https://example.com/Path",
                    "https://example.com/Path",
                    ArtifactType.URL,
                    (source_a.source_document_id,),
                ),
            ),
        ),
    )
    assert projection.used_source_document_ids == frozenset(
        {source_a.source_document_id, source_b_id}
    )

    reordered_extraction = replace(
        extraction,
        sources=(
            replace(source_a, indicators=tuple(reversed(source_a.indicators))),
            replace(source_b, indicators=tuple(reversed(source_b.indicators))),
        ),
    )
    assert (
        _project_publication_iocs(
            extraction=reordered_extraction,
            narrative=narrative,
        )
        == projection
    )


def test_assembly_normalizes_ip_endpoint_deduplicates_and_keeps_evidence_hashes_stable() -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    source = extraction.sources[0]
    endpoint = ExtractionIndicatorV1(
        value="153.75.247[.]94:80",
        artifact_type=ArtifactType.IP,
        indicator_status=ExtractionIndicatorStatus.CONFIRMED_IOC,
        context="C2 infrastructure",
        evidence_quote="The annex lists 153.75.247.94:80.",
        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
        source_document_ids=(source.source_document_id,),
    )

    bare_ip = ExtractionIndicatorV1(
        value="153.75.247.94",
        artifact_type=ArtifactType.IP,
        indicator_status=ExtractionIndicatorStatus.CONFIRMED_IOC,
        context="C2 infrastructure",
        evidence_quote="The source writes 153.75.247.94.",
        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
        source_document_ids=(source.source_document_id,),
    )
    extraction = replace(
        extraction,
        sources=(replace(source, indicators=(endpoint, bare_ip)),),
    )
    synthesis = replace(synthesis, extraction_hash=canonical_extraction_hash(extraction))
    enrichment = build_empty_editorial_enrichment(extraction=extraction, synthesis=synthesis)
    extraction_hash = canonical_extraction_hash(extraction)
    assembly_hash = compute_assembly_input_hash(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )

    def build():
        return build_publication_document_v5(
            snapshot=snapshot,
            references=references,
            extraction=extraction,
            synthesis=synthesis,
            editorial_enrichment=enrichment,
        )

    publication = build()
    repeated_publication = build()
    ip_group = next(
        group for group in publication.indicators if group.artifact_type is ArtifactType.IP
    )

    assert len(ip_group.indicators) == 1
    assert ip_group.indicators[0].value == "153.75.247.94"
    assert ip_group.indicators[0].normalized_value == "153.75.247.94"
    assert ip_group.indicators[0].source_document_ids == (source.source_document_id,)
    ip_details = [item for item in publication.ioc_details if item.artifact_type is ArtifactType.IP]
    assert {(item.value, item.evidence_quote, item.context) for item in ip_details} == {
        (endpoint.value, endpoint.evidence_quote, endpoint.context),
        (bare_ip.value, bare_ip.evidence_quote, bare_ip.context),
    }
    assert all(item.normalized_value == "153.75.247.94" for item in ip_details)
    assert all(item.source_document_ids == (source.source_document_id,) for item in ip_details)
    assert publication == repeated_publication
    assert publication_document_v5_to_json(publication) == publication_document_v5_to_json(
        repeated_publication
    )
    assert canonical_extraction_hash(extraction) == extraction_hash
    assert (
        compute_assembly_input_hash(
            snapshot=snapshot,
            references=references,
            extraction=extraction,
            synthesis=synthesis,
            editorial_enrichment=enrichment,
        )
        == assembly_hash
    )


def test_assembly_preserves_ssdeep_identity_and_canonicalizes_tlsh_case() -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    source = extraction.sources[0]
    ssdeep = "6144:g0Z+78Ca04xjScVc//JYox7d/CfmvXecgn90RRf19F7731Pn:xcgS2G/jreFmMTk/P731P"
    ssdeep_case_variant = ssdeep.swapcase()
    tlsh = "T1" + "aB" * 35

    indicators = tuple(
        ExtractionIndicatorV1(
            value=value,
            artifact_type=ArtifactType.HASH,
            indicator_status=ExtractionIndicatorStatus.CONFIRMED_IOC,
            context="C2 infrastructure",
            evidence_quote=f"The source identifies {value}.",
            evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
            source_document_ids=(source.source_document_id,),
        )
        for value in (ssdeep, ssdeep_case_variant, tlsh.lower())
    )
    extraction = replace(extraction, sources=(replace(source, indicators=indicators),))
    extraction_hash = canonical_extraction_hash(extraction)
    synthesis = replace(synthesis, extraction_hash=extraction_hash)
    publication = build_publication_document_v5(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=_enrichment_with(extraction=extraction, synthesis=synthesis),
    )

    hash_group = next(
        group for group in publication.indicators if group.artifact_type is ArtifactType.HASH
    )
    assert {item.normalized_value for item in hash_group.indicators} == {
        ssdeep,
        ssdeep_case_variant,
        tlsh.upper(),
    }
    model = project_publication_to_typst_model(publication)
    ioc_section = next(section for section in model.content_sections if section["type"] == "ioc")
    rendered_hashes = {
        item["value"]["text"]
        for group in ioc_section["source_indicators"]
        if group["heading"] == "Fichiers"
        for item in group["items"]
    }
    assert rendered_hashes == {ssdeep, ssdeep_case_variant, tlsh.upper()}
    assert canonical_extraction_hash(extraction) == extraction_hash


def test_publication_ioc_projection_removes_generic_services_only() -> None:
    _, _, extraction, synthesis = _canonical_inputs()
    source = extraction.sources[0]

    def indicator(value: str, artifact_type: ArtifactType) -> ExtractionIndicatorV1:
        return ExtractionIndicatorV1(
            value=value,
            artifact_type=artifact_type,
            indicator_status=ExtractionIndicatorStatus.CONFIRMED_IOC,
            context="",
            evidence_quote=f"The source identifies {value}.",
            evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
            source_document_ids=(source.source_document_id,),
        )

    cases = (
        ("api.telegram.org", ArtifactType.DOMAIN),
        ("gofile.io", ArtifactType.DOMAIN),
        ("outlook.office.com", ArtifactType.DOMAIN),
        ("ams1.vultrobjects.com", ArtifactType.DOMAIN),
        ("https://API.TELEGRAM.ORG:443/", ArtifactType.URL),
        ("https://ams1.vultrobjects.com", ArtifactType.URL),
        ("https://api.telegram.org/bot123:secret/sendMessage", ArtifactType.URL),
        ("https://github.com/org/repo/tree/main", ArtifactType.URL),
        ("https://micbucket.ams1.vultrobjects.com/MSCache.exe", ArtifactType.URL),
        ("micbucket.ams1.vultrobjects.com", ArtifactType.DOMAIN),
        ("oracle-challenge.s3.amazonaws.com", ArtifactType.DOMAIN),
        ("sample.azurewebsites.net", ArtifactType.DOMAIN),
        ("attacker.api.telegram.org", ArtifactType.DOMAIN),
    )
    changed_source = replace(source, indicators=tuple(indicator(*case) for case in cases))
    changed_extraction = replace(extraction, sources=(changed_source, *extraction.sources[1:]))
    narrative = _project_synthesis_publication(
        extraction=changed_extraction,
        synthesis=synthesis,
    )

    projection = _project_publication_iocs(
        extraction=changed_extraction,
        narrative=narrative,
    )

    published = {
        (group.artifact_type, indicator.value)
        for group in projection.indicators
        for indicator in group.indicators
    }
    assert published == {
        (ArtifactType.URL, "https://api.telegram.org/bot123:secret/sendMessage"),
        (ArtifactType.URL, "https://github.com/org/repo/tree/main"),
        (ArtifactType.URL, "https://micbucket.ams1.vultrobjects.com/MSCache.exe"),
        (ArtifactType.DOMAIN, "micbucket.ams1.vultrobjects.com"),
        (ArtifactType.DOMAIN, "oracle-challenge.s3.amazonaws.com"),
        (ArtifactType.DOMAIN, "sample.azurewebsites.net"),
        (ArtifactType.DOMAIN, "attacker.api.telegram.org"),
    }
    assert any(item.value == "api.telegram.org" for item in changed_source.indicators)
    assert projection.sections == narrative.sections


def test_publication_v4_builder_is_exact_deterministic_and_resolves_used_sources() -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    source_a = extraction.sources[0]
    source_a_id = source_a.source_document_id
    source_b_id = UUID(int=20)
    unused_source_id = UUID(int=30)

    def indicator(source_document_id: UUID) -> ExtractionIndicatorV1:
        return ExtractionIndicatorV1(
            value="shared.example",
            artifact_type=ArtifactType.DOMAIN,
            indicator_status=ExtractionIndicatorStatus.CONFIRMED_IOC,
            context="",
            evidence_quote="The report identifies shared.example.",
            evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
            source_document_ids=(source_document_id,),
        )

    source_a = replace(source_a, indicators=(indicator(source_a_id),))
    source_b = replace(
        source_a,
        source_document_id=source_b_id,
        canonical_url="https://example.com/second-report",
        content_sha256="d" * 64,
        role=SourceRole.INDEPENDENT,
        facts=(
            replace(
                source_a.facts[0],
                value="Another actor",
                source_document_ids=(source_b_id,),
            ),
        ),
        indicators=(indicator(source_b_id),),
    )
    reference_a = references.sources[0]
    reference_b = replace(
        reference_a,
        canonical_url=source_b.canonical_url,
        role=SourceRole.INDEPENDENT,
        title=None,
        publisher=None,
        published_at=date(2025, 1, 12),
        source_collection_id=UUID(int=10),
        source_document_id=source_b_id,
        content_sha256="d" * 64,
    )
    unused_reference = replace(
        reference_a,
        canonical_url="https://example.com/unused-report",
        source_collection_id=UUID(int=11),
        source_document_id=unused_source_id,
        content_sha256="e" * 64,
    )
    references = replace(
        references,
        sources=(reference_a, reference_b, unused_reference),
    )
    extraction = replace(
        extraction,
        references_corpus_hash=references_corpus_hash(references),
        sources=(source_a, source_b),
    )
    evidence = extraction_evidence_refs_v1(extraction)
    fact_a = next(
        ref
        for ref in evidence
        if ref.source_document_id == source_a_id and ref.kind is EvidenceKind.FACT
    )
    fact_b = next(
        ref
        for ref in evidence
        if ref.source_document_id == source_b_id and ref.kind is EvidenceKind.FACT
    )
    synthesis = replace(
        synthesis,
        extraction_hash=canonical_extraction_hash(extraction),
        publication_language="fr",
        title="Exact canonical title",
        lead=(
            SynthesisParagraphV1("First lead.", (fact_a,)),
            SynthesisParagraphV1("Second lead.", (fact_b,)),
        ),
        sections=(
            SynthesisSectionV1(
                SynthesisSectionKind.OVERVIEW,
                "",
                (SynthesisParagraphV1("Overview text.", (fact_a, fact_b)),),
            ),
            SynthesisSectionV1(
                SynthesisSectionKind.TECHNICAL,
                "",
                (SynthesisParagraphV1("Technical text.", (fact_b,)),),
            ),
        ),
        timeline=(
            SynthesisTimelineEntryV1(date(2025, 1, 8), "8 January", "Dated event.", (fact_a,)),
            SynthesisTimelineEntryV1(None, None, "Undated event.", (fact_b,)),
        ),
        uncertainties=(
            SynthesisUncertaintyV1("Attribution remains uncertain.", (source_b_id, source_a_id)),
        ),
    )

    enrichment = build_empty_editorial_enrichment(extraction=extraction, synthesis=synthesis)
    document = build_publication_document_v4(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )
    ref_a = PublicationEvidenceRefV1(
        fact_a.source_document_id,
        PublicationEvidenceKind(fact_a.kind.value),
        fact_a.evidence_key,
    )
    ref_b = PublicationEvidenceRefV1(
        fact_b.source_document_id,
        PublicationEvidenceKind(fact_b.kind.value),
        fact_b.evidence_key,
    )
    expected = PublicationDocumentV4(
        schema_version="4",
        subject_id=snapshot.subject_id,
        publication_language="fr",
        title="Exact canonical title",
        lead=(
            PublicationParagraphV1("First lead.", (ref_a,)),
            PublicationParagraphV1("Second lead.", (ref_b,)),
        ),
        sections=(
            PublicationSectionV1(
                PublicationSectionKind.OVERVIEW,
                "",
                (PublicationParagraphV1("Overview text.", (ref_a, ref_b)),),
            ),
            PublicationSectionV1(
                PublicationSectionKind.TECHNICAL,
                "",
                (PublicationParagraphV1("Technical text.", (ref_b,)),),
            ),
        ),
        timeline=(
            PublicationTimelineEntryV1(date(2025, 1, 8), "8 January", "Dated event.", (ref_a,)),
            PublicationTimelineEntryV1(None, None, "Undated event.", (ref_b,)),
        ),
        indicators=(
            PublicationIndicatorGroupV1(
                ArtifactType.DOMAIN,
                (
                    PublicationIndicatorV1(
                        "shared.example",
                        "shared.example",
                        ArtifactType.DOMAIN,
                        (source_a_id, source_b_id),
                    ),
                ),
            ),
        ),
        sources=(
            PublicationSourceV1(
                source_document_id=source_a_id,
                canonical_url=reference_a.canonical_url,
                title=reference_a.title,
                publisher=reference_a.publisher,
                published_at=reference_a.published_at,
                tier=reference_a.tier,
                kind=reference_a.kind,
                role=reference_a.role,
                editorial_role=ProductionEditorialRole.PRIMARY,
                source_criticality=ProductionSourceCriticality.CRITICAL,
                criticality_reason=ProductionSourceCriticalityReason.CORE_TIER,
                source_collection_id=reference_a.source_collection_id,
                content_sha256=reference_a.content_sha256,
            ),
            PublicationSourceV1(
                source_document_id=source_b_id,
                canonical_url=reference_b.canonical_url,
                title=reference_b.title,
                publisher=reference_b.publisher,
                published_at=reference_b.published_at,
                tier=reference_b.tier,
                kind=reference_b.kind,
                role=reference_b.role,
                editorial_role=ProductionEditorialRole.PRIMARY,
                source_criticality=ProductionSourceCriticality.CRITICAL,
                criticality_reason=ProductionSourceCriticalityReason.CORE_TIER,
                source_collection_id=reference_b.source_collection_id,
                content_sha256=reference_b.content_sha256,
            ),
        ),
        uncertainties=(),
        tables=(),
        diagrams=(),
        figures=(),
    )
    assert document == expected

    canonical_json = json.dumps(
        publication_document_v4_to_json(document),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    repeated = build_publication_document_v4(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )
    assert (
        json.dumps(
            publication_document_v4_to_json(repeated),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        == canonical_json
    )
    missing_references = replace(
        references,
        sources=tuple(
            source for source in references.sources if source.source_document_id != source_b_id
        ),
    )
    missing_extraction = replace(
        extraction,
        references_corpus_hash=references_corpus_hash(missing_references),
    )
    missing_synthesis = replace(
        synthesis,
        extraction_hash=canonical_extraction_hash(missing_extraction),
    )
    missing_enrichment = replace(
        enrichment,
        extraction_hash=canonical_extraction_hash(missing_extraction),
        synthesis_hash=canonical_synthesis_hash(missing_synthesis),
    )
    with pytest.raises(ValueError, match="absent from the canonical reference corpus"):
        build_publication_document_v4(
            snapshot=snapshot,
            references=missing_references,
            extraction=missing_extraction,
            synthesis=missing_synthesis,
            editorial_enrichment=missing_enrichment,
        )


def test_publication_builder_preserves_optional_headings_and_section_anchors() -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    evidence = extraction_evidence_refs_v1(extraction)[0]
    synthesis = replace(
        synthesis,
        lead=(SynthesisParagraphV1("Lead first paragraph.", (evidence,)),),
        sections=(
            SynthesisSectionV1(
                SynthesisSectionKind.TECHNICAL,
                "Accès initial",
                (SynthesisParagraphV1("Technical continuation.", (evidence,)),),
            ),
        ),
    )
    enrichment = build_empty_editorial_enrichment(extraction=extraction, synthesis=synthesis)

    document = build_publication_document_v4(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )

    assert len(document.sections) == 1
    assert document.sections[0].kind is PublicationSectionKind.TECHNICAL
    assert document.sections[0].heading == "Accès initial"
    assert document.lead[0].text == "Lead first paragraph."
    assert document.sections[0].paragraphs[0].text == "Technical continuation."

    legacy_synthesis = replace(
        synthesis,
        sections=(replace(synthesis.sections[0], heading=""),),
    )
    legacy_enrichment = build_empty_editorial_enrichment(
        extraction=extraction,
        synthesis=legacy_synthesis,
    )
    headed_assembly_hash = compute_assembly_input_hash(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )
    legacy_assembly_hash = compute_assembly_input_hash(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=legacy_synthesis,
        editorial_enrichment=legacy_enrichment,
    )
    assert headed_assembly_hash != legacy_assembly_hash
    legacy_document = build_publication_document_v4(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=legacy_synthesis,
        editorial_enrichment=legacy_enrichment,
    )
    assert legacy_document.sections[0].heading == ""


def _frontmatter_v6_case():
    snapshot, references, extraction, synthesis = _canonical_inputs()
    core = extraction.sources[0]
    core_id = core.source_document_id

    def indicator(
        value: str,
        artifact_type: ArtifactType,
        source_document_id: UUID,
        status: ExtractionIndicatorStatus = ExtractionIndicatorStatus.CONFIRMED_IOC,
    ) -> ExtractionIndicatorV1:
        return ExtractionIndicatorV1(
            value=value,
            artifact_type=artifact_type,
            indicator_status=status,
            context="Observed in the source.",
            evidence_quote=f"The source records {value}.",
            evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
            source_document_ids=(source_document_id,),
        )

    core_indicators = (
        indicator("core.example", ArtifactType.DOMAIN, core_id),
        indicator("shared.example", ArtifactType.DOMAIN, core_id),
        indicator("A" * 64, ArtifactType.HASH, core_id),
        indicator("sample.exe", ArtifactType.FILENAME, core_id),
    )
    core = replace(core, indicators=core_indicators)

    def publication_source(
        source_id: UUID,
        url: str,
        *,
        title: str | None,
        publisher: str | None,
        published_at: date | None,
        profile: ExtractionProfile = ExtractionProfile.FULL,
        indicators: tuple[ExtractionIndicatorV1, ...] = (),
    ) -> tuple[ProductionSourceExtractionV1, ProductionReferenceSourceV1]:
        facts = (
            tuple(replace(fact, source_document_ids=(source_id,)) for fact in core.facts)
            if profile is ExtractionProfile.FULL
            else ()
        )
        source = replace(
            core,
            source_document_id=source_id,
            canonical_url=url,
            content_sha256=hashlib.sha256(str(source_id).encode()).hexdigest(),
            tier=ProductionReferenceTier.SUPPORTING,
            role=SourceRole.INDEPENDENT,
            profile=profile,
            editorial_role=ProductionEditorialRole.CORROBORATION,
            profile_reason_code=(
                ExtractionProfileReasonCode.COMPLEMENTARY_FULL_SOURCE
                if profile is ExtractionProfile.FULL
                else None
            ),
            facts=facts,
            events=(),
            indicators=indicators,
            rules=(),
            uncertainties=(),
        )
        reference = replace(
            references.sources[0],
            canonical_url=url,
            tier=ProductionReferenceTier.SUPPORTING,
            kind=ProductionReferenceKind.PUBLICATION,
            role=SourceRole.INDEPENDENT,
            title=title,
            publisher=publisher,
            published_at=published_at,
            source_collection_id=UUID(int=100 + source_id.int),
            source_document_id=source_id,
            collection_state=CollectionState.ARCHIVED,
            content_sha256=source.content_sha256,
            relevance_reason="Supporting source",
            proposed_by_model=False,
            eligible_for_extraction=True,
            editorial_role=ProductionEditorialRole.CORROBORATION,
        )
        return source, reference

    support_a_id, support_b_id, missing_date_id = UUID(int=20), UUID(int=21), UUID(int=22)
    core_reference = replace(
        references.sources[0],
        publisher="Core Press",
        published_at=date(2026, 1, 10),
    )
    support_a_indicators = (
        indicator("relay.example", ArtifactType.DOMAIN, support_a_id),
        indicator("shared.example", ArtifactType.DOMAIN, support_a_id),
        indicator("original.example", ArtifactType.DOMAIN, support_a_id),
        indicator("context.example", ArtifactType.DOMAIN, support_a_id),
        indicator("out.example", ArtifactType.DOMAIN, support_a_id),
        indicator(
            "contextual.example",
            ArtifactType.DOMAIN,
            support_a_id,
            ExtractionIndicatorStatus.CONTEXTUAL,
        ),
        indicator("a" * 63, ArtifactType.HASH, support_a_id),
        indicator("source.exe", ArtifactType.FILENAME, support_a_id),
    )
    supporting_a, supporting_a_reference = publication_source(
        support_a_id,
        "https://a.example/report",
        title="Alpha report",
        publisher="Support A",
        published_at=date(2026, 1, 10),
        indicators=support_a_indicators,
    )
    supporting_b_indicators = (
        indicator("corroborated.example", ArtifactType.DOMAIN, support_b_id),
    )
    supporting_b, supporting_b_reference = publication_source(
        support_b_id,
        "https://z.example/report",
        title="Zulu report",
        publisher="Support B",
        published_at=date(2026, 1, 10),
        profile=ExtractionProfile.IOC_RULES,
        indicators=supporting_b_indicators,
    )
    missing_date, missing_date_reference = publication_source(
        missing_date_id,
        "https://missing.example/article",
        title=None,
        publisher=None,
        published_at=None,
        profile=ExtractionProfile.IOC_RULES,
        indicators=(indicator("undated.example", ArtifactType.DOMAIN, missing_date_id),),
    )

    technical_id = UUID(int=23)
    technical_indicator = indicator("technical.example", ArtifactType.DOMAIN, technical_id)
    technical_source = replace(
        core,
        source_document_id=technical_id,
        canonical_url="https://technical.example/iocs",
        content_sha256="d" * 64,
        tier=ProductionReferenceTier.TECHNICAL,
        kind=ProductionReferenceKind.TECHNICAL_RESOURCE,
        profile=ExtractionProfile.IOC_RULES,
        editorial_role=ProductionEditorialRole.CONTEXT,
        profile_reason_code=None,
        facts=(),
        events=(),
        indicators=(technical_indicator,),
        rules=(),
        uncertainties=(),
    )
    technical_reference = replace(
        references.sources[0],
        canonical_url=technical_source.canonical_url,
        tier=ProductionReferenceTier.TECHNICAL,
        kind=ProductionReferenceKind.TECHNICAL_RESOURCE,
        role=SourceRole.PRIMARY,
        title="Technical IOC feed",
        publisher="Technical Feed",
        published_at=date(2025, 1, 1),
        source_collection_id=UUID(int=123),
        source_document_id=technical_id,
        content_sha256=technical_source.content_sha256,
        relevance_reason="Technical source",
        eligible_for_extraction=True,
        editorial_role=ProductionEditorialRole.CONTEXT,
    )
    blocked_reference = replace(
        references.sources[0],
        canonical_url="https://blocked.example/report",
        tier=ProductionReferenceTier.SUPPORTING,
        kind=ProductionReferenceKind.PUBLICATION,
        role=SourceRole.INDEPENDENT,
        title="Blocked report",
        publisher="Blocked Press",
        published_at=date(2024, 1, 1),
        source_collection_id=UUID(int=124),
        source_document_id=None,
        collection_state=CollectionState.BLOCKED,
        content_sha256=None,
        relevance_reason="The source is blocked.",
        eligible_for_extraction=False,
        editorial_role=ProductionEditorialRole.CORROBORATION,
    )

    references = replace(
        references,
        sources=(
            core_reference,
            supporting_a_reference,
            supporting_b_reference,
            missing_date_reference,
            technical_reference,
            blocked_reference,
        ),
    )
    extraction = replace(
        extraction,
        references_corpus_hash=references_corpus_hash(references),
        sources=(core, supporting_a, supporting_b, missing_date, technical_source),
    )
    support_b_note_ref = next(
        ref
        for ref in extraction_evidence_refs_v1(extraction)
        if ref.source_document_id == support_b_id and ref.kind is EvidenceKind.INDICATOR
    )
    missing_date_note_ref = next(
        ref
        for ref in extraction_evidence_refs_v1(extraction)
        if ref.source_document_id == missing_date_id and ref.kind is EvidenceKind.INDICATOR
    )
    synthesis = replace(
        synthesis,
        extraction_hash=canonical_extraction_hash(extraction),
        title="[Example actor] Décrit une activité documentée",
        source_notes=(
            SynthesisSourceNoteV1(
                source_document_id=support_b_id,
                text="Research Unit confirme la chronologie de l\u2019activité.",
                evidence_refs=(support_b_note_ref,),
            ),
            SynthesisSourceNoteV1(
                source_document_id=missing_date_id,
                text="Missing Date Lab signale un échantillon associé à l\u2019activité.",
                evidence_refs=(missing_date_note_ref,),
            ),
        ),
    )
    projection = build_relevance_projection(snapshot, extraction)
    evidence_by_value = {
        (ref.source_document_id, str(payload["value"])): ref
        for ref, payload in extraction_evidence_elements(extraction)
        if ref.kind is EvidenceKind.INDICATOR
    }
    desired_decisions = {
        (support_a_id, "relay.example"): (
            RelevanceClassification.DIRECT,
            RelevanceReasonCode.MALICIOUS_SUBJECT_RELATION,
        ),
        (support_a_id, "shared.example"): (
            RelevanceClassification.INDETERMINATE,
            RelevanceReasonCode.SUBJECT_LINK_NOT_DEMONSTRATED,
        ),
        (support_a_id, "original.example"): (
            RelevanceClassification.INDETERMINATE,
            RelevanceReasonCode.SUBJECT_LINK_NOT_DEMONSTRATED,
        ),
        (support_a_id, "context.example"): (
            RelevanceClassification.CONTEXT,
            RelevanceReasonCode.MALICIOUS_ROLE_NOT_DEMONSTRATED,
        ),
        (support_a_id, "out.example"): (
            RelevanceClassification.OUT_OF_SCOPE,
            RelevanceReasonCode.EXPLICIT_OTHER_ACTOR,
        ),
        (support_a_id, "a" * 63): (
            RelevanceClassification.INDETERMINATE,
            RelevanceReasonCode.SUBJECT_LINK_NOT_DEMONSTRATED,
        ),
        (technical_id, "technical.example"): (
            RelevanceClassification.INDETERMINATE,
            RelevanceReasonCode.SUBJECT_LINK_NOT_DEMONSTRATED,
        ),
        (support_b_id, "corroborated.example"): (
            RelevanceClassification.CORROBORATION,
            RelevanceReasonCode.MALICIOUS_SUBJECT_CORROBORATION,
        ),
        (missing_date_id, "undated.example"): (
            RelevanceClassification.INDETERMINATE,
            RelevanceReasonCode.SUBJECT_LINK_NOT_DEMONSTRATED,
        ),
    }
    classes = []
    for item in projection.classifications:
        match = next(
            (
                decision
                for (source_id, value), decision in desired_decisions.items()
                if evidence_by_value.get((source_id, value)) == item.evidence_ref
            ),
            None,
        )
        classes.append(
            replace(item, classification=match[0], reason_code=match[1])
            if match is not None
            else item
        )
    projection = replace(projection, classifications=tuple(classes))
    enrichment = build_empty_editorial_enrichment(extraction=extraction, synthesis=synthesis)
    publication = build_publication_document_v5(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        relevance_projection=projection,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )
    return (
        publication,
        {
            "snapshot": snapshot,
            "references": references,
            "extraction": extraction,
            "relevance_projection": projection,
            "synthesis": synthesis,
            "editorial_enrichment": enrichment,
        },
        core_id,
        support_a_id,
        support_b_id,
        missing_date_id,
        technical_id,
    )


def test_v6_references_use_release_dates_model_notes_fallback_and_source_scope() -> None:
    publication, _, core_id, support_a_id, support_b_id, missing_date_id, technical_id = (
        _frontmatter_v6_case()
    )

    assert [item.source_document_id for item in publication.references] == [
        support_a_id,
        support_b_id,
        core_id,
        missing_date_id,
    ]
    assert publication.references[0].text == "Support A publie « Alpha report »."
    assert (
        publication.references[1].text
        == "Research Unit confirme la chronologie de l\u2019activité."
    )
    assert publication.references[2].text == "Core Press publie « Example report »."
    assert publication.references[3].text == (
        "Missing Date Lab signale un échantillon associé à l\u2019activité."
    )
    assert all(item.source_document_id != technical_id for item in publication.references)


def test_v6_ioc_projection_separates_core_supported_and_original_values() -> None:
    publication, _, core_id, support_a_id, _support_b_id, _missing_date_id, technical_id = (
        _frontmatter_v6_case()
    )
    main = {group.artifact_type: group.indicators for group in publication.indicators}
    originals = {group.artifact_type: group.indicators for group in publication.original_indicators}
    main_domains = {item.normalized_value: item for item in main[ArtifactType.DOMAIN]}
    original_domains = {item.normalized_value: item for item in originals[ArtifactType.DOMAIN]}

    assert set(main_domains) == {
        "core.example",
        "shared.example",
        "relay.example",
        "corroborated.example",
    }
    assert main[ArtifactType.HASH][0].normalized_value == "a" * 64
    assert set(original_domains) == {"original.example", "context.example"}
    assert main_domains["shared.example"].source_document_ids == (core_id,)
    assert set(original_domains["original.example"].source_document_ids) == {support_a_id}
    assert all(technical_id not in item.source_document_ids for item in main_domains.values())
    assert "sample.exe" not in str(publication.indicators)
    assert "source.exe" not in str(publication.original_indicators)
    assert "contextual.example" not in str(publication.original_indicators)
    assert "out.example" not in str(publication.original_indicators)
    assert "technical.example" not in str(publication.original_indicators)
    assert "a" * 63 not in str(publication.original_indicators)


def test_multi_case_primary_iocs_without_subject_section_are_excluded() -> None:
    snapshot, _references, extraction, synthesis = _canonical_inputs()
    core = extraction.sources[0]
    indicator = ExtractionIndicatorV1(
        value="other-case.example",
        artifact_type=ArtifactType.DOMAIN,
        indicator_status=ExtractionIndicatorStatus.CONFIRMED_IOC,
        context=encode_indicator_section_paths(
            (((2, "GTG-84006: MEK-aligned activity"), (4, "Indicators of compromise")),)
        ),
        evidence_quote="other-case.example",
        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
        source_document_ids=(core.source_document_id,),
    )
    extraction = replace(extraction, sources=(replace(core, indicators=(indicator,)),))
    synthesis = replace(synthesis, extraction_hash=canonical_extraction_hash(extraction))
    relevance = build_relevance_projection(snapshot, extraction)
    indicator_ref = next(
        ref
        for ref, _payload in extraction_evidence_elements(extraction)
        if ref.kind is EvidenceKind.INDICATOR
    )
    narrative = _project_synthesis_publication(extraction=extraction, synthesis=synthesis)

    projected = _project_publication_iocs(
        extraction=extraction,
        narrative=narrative,
        relevance_projection=relevance,
    )

    decision = relevance.classification_for(indicator_ref)
    assert decision.classification is RelevanceClassification.OUT_OF_SCOPE
    assert decision.reason_code is RelevanceReasonCode.INDICATOR_SECTION_OTHER_CASE
    assert projected.indicators == ()
    assert projected.original_indicators == ()
