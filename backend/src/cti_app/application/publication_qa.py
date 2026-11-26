"""Canonical QA of a publication against the exact inputs it projects."""

from __future__ import annotations

import re
import unicodedata
from enum import StrEnum
from typing import Any

from cti_app.application.brief_publication_builder import build_brief_publication_document_v5
from cti_app.application.edition_classification import is_brief
from cti_app.application.production_brief_synthesis import brief_month_precision_date
from cti_app.application.publication_builder import (
    build_publication_document_v4,
    build_publication_document_v5,
)
from cti_app.application.typst_rendering import (
    NoteBlockRenderContext,
    project_publication_to_typst_model,
    publication_content_section_types,
)
from cti_app.domain.production import ProductionInputSnapshot
from cti_app.domain.production_editorial_enrichment import EditorialEnrichmentV1
from cti_app.domain.production_extraction import ProductionExtractionV1
from cti_app.domain.production_references import (
    ProductionReferenceCorpusV1,
    production_source_criticality,
)
from cti_app.domain.production_relevance import RelevanceClassification, RelevanceProjectionV1
from cti_app.domain.production_synthesis import (
    ProductionSynthesisV1,
    is_valid_editorial_title,
    validate_synthesis_section_headings,
)
from cti_app.domain.publication_document import (
    ArticleFormatV1,
    CanonicalPublicationDocument,
    PublicationDocumentV5,
    PublicationDocumentV6,
    PublicationDocumentV6ValidationError,
    PublicationDocumentV7,
    PublicationDocumentV8,
    PublicationDocumentV9,
    serialize_publication_document,
)
from cti_app.domain.publication_kind import PublicationKind
from cti_app.domain.semantic_annotation import (
    exact_word_occurrences,
    semantic_policy_requires_full_occurrence_coverage,
    semantic_ranges_cover_occurrence,
)

_LEGACY_CITATION = re.compile(r"\[S\d+\]", re.IGNORECASE)
_INTERNAL_DIAGNOSTIC = re.compile(
    r"\b(?:extraction_source_skipped|synthesis_[a-z0-9]+(?:_[a-z0-9]+)+)\b"
    r"|\bdiagnostics?\s*[:=]",
    re.IGNORECASE,
)
_PIPELINE_VOCABULARY_TERMS = (
    "pack fourni",
    "packs fournis",
    "éléments fournis",
    "base du pack",
    "base des packs",
    "pack de preuves",
    "packs de preuves",
    "evidence pack",
    "evidence packs",
    "éléments fournis par le pack",
    "éléments fournis par les packs",
    "evidence handle",
    "evidence handles",
)


class PublicationQaErrorCode(StrEnum):
    DOCUMENT_NOT_V7 = "publication_qa_document_not_v7"
    KIND_INPUTS_INVALID = "publication_qa_kind_inputs_invalid"
    EDITORIAL_ENRICHMENT_FORBIDDEN = "publication_qa_editorial_enrichment_forbidden"
    BRIEF_PROJECTION_MISMATCH = "publication_qa_brief_projection_mismatch"
    BRIEF_CONTENT_INVALID = "publication_qa_brief_content_invalid"
    DOCUMENT_NOT_V6 = "publication_qa_document_not_v6"
    V6_INVARIANT_INVALID = "publication_qa_v6_invariant_invalid"
    BASE_PROJECTION_MISMATCH = "publication_qa_v6_base_projection_mismatch"
    SECTION_ORDER_INVALID = "publication_qa_section_order_invalid"
    DETECTION_STATUS_INCONSISTENT = "publication_qa_detection_status_inconsistent"
    PUBLICATION_QA_FAILED = "publication_qa_failed"


class PublicationQaValidationError(ValueError):
    """Typed error for callers that invoke the V6-specific QA boundary incorrectly."""

    def __init__(self, code: PublicationQaErrorCode) -> None:
        self.code = code
        super().__init__(code.value)


def _fold_accents(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    return "".join(character for character in decomposed if not unicodedata.combining(character))


def _semantic_annotation_has_full_occurrence_coverage(
    publication: PublicationDocumentV5,
) -> bool:
    """Every exact term styled once must remain styled at all exact occurrences."""
    paragraphs = publication.semantic_text.paragraphs
    terms = {
        span.text
        for paragraph in paragraphs
        for span in paragraph.spans
        if span.role.value != "text" and span.text
    }
    for term in terms:
        for paragraph in paragraphs:
            text = paragraph.text
            ranges: list[tuple[int, int]] = []
            cursor = 0
            for span in paragraph.spans:
                end = cursor + len(span.text)
                if span.role.value != "text":
                    ranges.append((cursor, end))
                cursor = end
            semantic_ranges = tuple(ranges)
            for start, end in exact_word_occurrences(text, term):
                if not semantic_ranges_cover_occurrence(start, end, semantic_ranges):
                    return False
    return True


_NOTE_CONTENT_BLOCK_TYPES = frozenset(
    {"article_element", "canonical_code", "ioc_table", "protocol_figure"}
)
# A note content block is a typed reader projection: the template prints its
# excerpt, table rows and provenance line. Its canonical digests and provenance
# parts are rendered references, not the legacy hidden IOC metadata this scan
# refuses elsewhere.
_NOTE_CONTENT_BLOCK_RENDER_KEYS = frozenset(
    {"provenance", "element_sha256", "blob_sha256", "excerpt_sha256", "asset_sha256"}
)


def _contains_reader_hidden_metadata(value: Any) -> bool:
    """Reject legacy IOC status and provenance fields in reader projections."""
    hidden_keys = {
        "indicator_status",
        "status_label",
        "type_label",
        "relationship_status_label",
        "original_indicator_note",
        "provenance",
        "technical_annex",
        "chronology",
    }
    if isinstance(value, dict):
        if value.get("block_type") in _NOTE_CONTENT_BLOCK_TYPES:
            return any(
                _contains_reader_hidden_metadata(item)
                for key, item in value.items()
                if key not in _NOTE_CONTENT_BLOCK_RENDER_KEYS
            )
        # Figure blocks carry the archived media digest for renderer-side media
        # resolution; the template never prints it, so it is not reader metadata.
        media_keys = {"sha256", "sha256_spans"} if value.get("type") == "figure" else set()
        return any(
            key.casefold() in hidden_keys
            or (key not in media_keys and ("sha256" in key.casefold() or "_hash" in key.casefold()))
            or _contains_reader_hidden_metadata(item)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(_contains_reader_hidden_metadata(item) for item in value)
    return False


_PIPELINE_VOCABULARY = re.compile(
    r"(?<!\w)(?:"
    + "|".join(re.escape(_fold_accents(term)) for term in _PIPELINE_VOCABULARY_TERMS)
    + r"|e[0-9]{3})(?!\w)",
    re.IGNORECASE,
)


def qa_publication_v5(
    *,
    snapshot: ProductionInputSnapshot,
    references: ProductionReferenceCorpusV1,
    extraction: ProductionExtractionV1,
    relevance_projection: RelevanceProjectionV1 | None = None,
    synthesis: ProductionSynthesisV1,
    editorial_enrichment: EditorialEnrichmentV1,
    publication: CanonicalPublicationDocument,
    render_document: CanonicalPublicationDocument | None = None,
    note_block_context: NoteBlockRenderContext | None = None,
) -> dict[str, Any]:
    """Rebuild the pure projection and require byte-for-byte semantic equality."""
    v6 = publication if isinstance(publication, PublicationDocumentV6) else None
    base_publication = v6.base_publication if v6 is not None else publication
    checks: dict[str, bool] = {}
    errors: list[str] = []
    warnings: list[str] = []
    checks["subject_lineage"] = publication.subject_id == snapshot.subject_id
    if not checks["subject_lineage"]:
        errors.append("Publication subject differs from the frozen snapshot")
    checks["publication_language"] = (
        publication.publication_language == snapshot.publication_language
    )
    if not checks["publication_language"]:
        errors.append("Publication language differs from the frozen snapshot")
    checks["title_format"] = not isinstance(
        base_publication, PublicationDocumentV5
    ) or is_valid_editorial_title(base_publication.title)
    if not checks["title_format"]:
        errors.append("Publication title does not match the [Groupe] Titre format")
    if isinstance(base_publication, PublicationDocumentV5):
        if semantic_policy_requires_full_occurrence_coverage(
            base_publication.semantic_text.policy_version
        ):
            checks["semantic_annotation_coverage"] = (
                _semantic_annotation_has_full_occurrence_coverage(base_publication)
            )
            if not checks["semantic_annotation_coverage"]:
                errors.append("A semantic annotation is missing from another exact occurrence")
        else:
            checks["semantic_annotation_coverage"] = True
        semantic_paragraphs = base_publication.semantic_text.paragraphs
        annotated_spans = sum(
            span.role.value != "text"
            for paragraph in semantic_paragraphs
            for span in paragraph.spans
        )
        document_characters = sum(len(paragraph.text) for paragraph in semantic_paragraphs)
        empty_long_paragraph = any(
            len(paragraph.text) >= 300
            and not any(span.role.value != "text" for span in paragraph.spans)
            for paragraph in semantic_paragraphs
        )
        if empty_long_paragraph or (
            document_characters > 0 and annotated_spans * 600 < document_characters
        ):
            warnings.append("semantic_annotation_sparse")
    else:
        checks["semantic_annotation_coverage"] = True
    try:
        expected_builder = (
            build_publication_document_v5
            if isinstance(base_publication, PublicationDocumentV5)
            else build_publication_document_v4
        )
        expected = expected_builder(
            snapshot=snapshot,
            references=references,
            extraction=extraction,
            relevance_projection=relevance_projection,
            synthesis=synthesis,
            editorial_enrichment=editorial_enrichment,
        )
    except ValueError as exc:
        checks["canonical_inputs_valid"] = False
        errors.append(str(exc))
    else:
        checks["canonical_inputs_valid"] = True
        checks["exact_projection"] = serialize_publication_document(
            base_publication
        ) == serialize_publication_document(expected)
        if not checks["exact_projection"]:
            errors.append("Publication differs from canonical Assembly projection")

    checks["source_provenance"] = True
    reference_sources_by_id: dict[Any, list[Any]] = {}
    for source in references.sources:
        if source.source_document_id is not None:
            reference_sources_by_id.setdefault(source.source_document_id, []).append(source)
    for publication_source in publication.sources:
        if publication_source.editorial_role is None:
            continue
        matches = reference_sources_by_id.get(publication_source.source_document_id, [])
        if not any(
            publication_source.editorial_role is source.editorial_role
            and publication_source.source_collection_id == source.source_collection_id
            and publication_source.content_sha256 == source.content_sha256
            and (
                publication_source.source_criticality,
                publication_source.criticality_reason,
            )
            == production_source_criticality(source, sources=references.sources)
            for source in matches
        ):
            checks["source_provenance"] = False
            errors.append(
                "Publication source role, criticality, or archive provenance differs "
                "from the canonical reference corpus"
            )

    v5 = base_publication if isinstance(base_publication, PublicationDocumentV5) else None
    reference_texts = tuple(item.text for item in v5.references) if v5 else ()
    original_ioc_texts = (
        tuple(
            text
            for group in v5.original_indicators
            for indicator in group.indicators
            for text in (indicator.value, indicator.normalized_value)
        )
        if v5
        else ()
    )
    editorial_text = (
        publication.title,
        *(item.text for item in publication.lead),
        *(section.heading for section in publication.sections),
        *(item.text for section in publication.sections for item in section.paragraphs),
        *(item.text for item in publication.timeline),
        *reference_texts,
        *(item.text for item in publication.uncertainties),
        *(
            text
            for source in publication.sources
            for text in (
                source.canonical_url,
                source.title,
                source.publisher,
                source.published_at.isoformat() if source.published_at is not None else None,
            )
            if text is not None
        ),
        *(
            text
            for group in publication.indicators
            for indicator in group.indicators
            for text in (indicator.value, indicator.normalized_value)
        ),
        *original_ioc_texts,
        *(
            block.text
            for block in (v6.rendered_opinion.blocks if v6 and v6.rendered_opinion else ())
        ),
        *(v6.rendered_opinion.unresolved_points if v6 and v6.rendered_opinion else ()),
        *(
            text
            for table in publication.tables
            for text in (
                table.title,
                table.caption,
                *(column.label for column in table.columns),
                *(cell for row in table.rows for cell in row.cells),
            )
            if text is not None
        ),
        *(
            text
            for diagram in publication.diagrams
            for text in (
                diagram.title,
                diagram.caption,
                *(node.label for node in diagram.nodes),
                *(edge.label for edge in diagram.edges),
                *(group.label for group in diagram.groups),
            )
            if text is not None
        ),
        *(
            figure_text
            for figure in publication.figures
            for figure_text in (
                figure.caption,
                figure.provenance,
                figure.locator.section,
                figure.locator.figure_label,
                str(figure.locator.page) if figure.locator.page is not None else None,
            )
            if figure_text is not None
        ),
    )
    checks["no_legacy_citation"] = not any(_LEGACY_CITATION.search(text) for text in editorial_text)
    if not checks["no_legacy_citation"]:
        errors.append("Publication contains a legacy source marker")

    try:
        validate_synthesis_section_headings(
            (
                section.heading,
                (paragraph.text for paragraph in section.paragraphs),
            )
            for section in publication.sections
        )
    except ValueError:
        checks["valid_synthesis_section_headings"] = False
    else:
        checks["valid_synthesis_section_headings"] = True
    if not checks["valid_synthesis_section_headings"]:
        errors.append("Publication synthesis contains an invalid section heading")

    checks["no_uncertainty_list"] = not publication.uncertainties
    if not checks["no_uncertainty_list"]:
        errors.append("Publication contains a separate uncertainty list")

    projection_source = publication
    if render_document is not None:
        render_document_matches = (
            isinstance(render_document, PublicationDocumentV9)
            and isinstance(publication, PublicationDocumentV6)
            and render_document.base_publication.base_publication == publication
        )
        checks["resolved_projection_matches_v6"] = render_document_matches
        if render_document_matches:
            projection_source = render_document
        else:
            errors.append("Resolved publication projection does not match its canonical V6 body")
    try:
        projection_kwargs: dict[str, Any] = {}
        if note_block_context is not None:
            projection_kwargs["note_block_context"] = note_block_context
        render_model = project_publication_to_typst_model(
            projection_source,
            **projection_kwargs,
        )
    except ValueError:
        checks["references_then_synthesis"] = False
    else:
        section_types = [section["type"] for section in render_model.content_sections]
        expected_types = list(publication_content_section_types(projection_source))
        checks["references_then_synthesis"] = section_types == expected_types
        categories = (
            render_model.article_format.get("ioc_categories")
            if isinstance(render_model.article_format, dict)
            else None
        )
        expected_category_names = {"ips", "urls", "domains", "files"}
        valid_article_format = (
            isinstance(render_model.article_format, dict)
            and set(render_model.article_format)
            == {"overview", "timeline_key_events", "ioc_categories"}
            and isinstance(categories, dict)
            and set(categories) == expected_category_names
            and all(
                isinstance(values, list)
                and all(
                    isinstance(item, dict)
                    and set(item) == {"value"}
                    and isinstance(item["value"], dict)
                    and isinstance(item["value"].get("text"), str)
                    for item in values
                )
                for values in categories.values()
            )
        )
        has_explicit_kind = getattr(projection_source, "publication_kind", None) is not None
        article_format_valid = (
            render_model.article_format is None
            if is_brief(projection_source)
            else valid_article_format
            if has_explicit_kind
            else render_model.article_format is None or valid_article_format
        )
        forbidden_sections = {
            "chronology",
            "technical_annex",
            "provenance",
            "publication_provenance",
        }
        checks["reader_ioc_projection"] = (
            article_format_valid
            and not forbidden_sections.intersection(section_types)
            and not _contains_reader_hidden_metadata(
                {
                    "article_format": render_model.article_format,
                    "content_sections": render_model.content_sections,
                }
            )
        )
        if not checks["reader_ioc_projection"]:
            errors.append("Reader projection contains invalid IOC fields or legacy provenance")
        checks["ioc_details_scope"] = not v5 or all(
            item.relevance_classification is not RelevanceClassification.OUT_OF_SCOPE
            for item in v5.ioc_details
        )
        if not checks["ioc_details_scope"]:
            errors.append("An out-of-scope IOC detail is included in the publication")
        synthesis_section = next(
            (
                section
                for section in render_model.content_sections
                if section["type"] == "synthesis"
            ),
            None,
        )
        synthesis_paragraphs = (
            [block["text"] for block in synthesis_section["blocks"] if block["type"] == "paragraph"]
            if synthesis_section is not None
            else []
        )
        lead_texts = [item.text for item in publication.lead]
        lead_fingerprints = [" ".join(text.casefold().split()) for text in lead_texts]
        paragraph_fingerprints = [
            " ".join(text.casefold().split()) for text in synthesis_paragraphs
        ]
        checks["lead_is_first_and_not_duplicated"] = paragraph_fingerprints[
            : len(lead_fingerprints)
        ] == lead_fingerprints and all(
            paragraph_fingerprints.count(text) == 1 for text in lead_fingerprints
        )
    if not checks["references_then_synthesis"]:
        errors.append(
            "Publication sections are not ordered references, synthesis, analyst opinion, "
            "then technical annex"
            if v6 is not None
            else "Publication sections are not ordered references then synthesis"
        )
    if not checks.get("lead_is_first_and_not_duplicated", False):
        errors.append("Publication lead is not the first unique synthesis paragraph")

    checks["no_diagnostic_code_leaks"] = not any(
        _INTERNAL_DIAGNOSTIC.search(text) for text in editorial_text
    )
    if not checks["no_diagnostic_code_leaks"]:
        errors.append("Publication contains an internal diagnostic code")

    checks["no_pipeline_vocabulary_leaks"] = not any(
        _PIPELINE_VOCABULARY.search(_fold_accents(text)) for text in editorial_text
    )
    if not checks["no_pipeline_vocabulary_leaks"]:
        errors.append(
            "Publication failed no_pipeline_vocabulary_leaks: internal production "
            "vocabulary is present"
        )
    result: dict[str, Any] = {
        "passed": not errors,
        "checks": checks,
        "errors": errors,
        "warnings": warnings,
    }
    if v6 is not None:
        try:
            serialize_publication_document(v6)
        except PublicationDocumentV6ValidationError:
            checks["analyst_opinion_invariants"] = False
            errors.append("PublicationDocumentV6 opinion or provenance invariants are invalid")
        else:
            checks["analyst_opinion_invariants"] = True
        error_codes: list[str] = []
        if not checks["analyst_opinion_invariants"]:
            error_codes.append(PublicationQaErrorCode.V6_INVARIANT_INVALID.value)
        if not checks["exact_projection"]:
            error_codes.append(PublicationQaErrorCode.BASE_PROJECTION_MISMATCH.value)
        if not checks["references_then_synthesis"]:
            error_codes.append(PublicationQaErrorCode.SECTION_ORDER_INVALID.value)
        if errors and not error_codes:
            error_codes.append(PublicationQaErrorCode.PUBLICATION_QA_FAILED.value)
        result["passed"] = not errors
        result["error_codes"] = error_codes
    return result


def qa_publication_v6(**kwargs: Any) -> dict[str, Any]:
    publication = kwargs.get("publication")
    if not isinstance(publication, PublicationDocumentV6):
        raise PublicationQaValidationError(PublicationQaErrorCode.DOCUMENT_NOT_V6)
    result = qa_publication_v5(**kwargs)
    detection_is_coherent = (
        publication.detection is None or publication.detection.validation_status_is_coherent
    )
    result["checks"]["detection_validation_status"] = detection_is_coherent
    if not detection_is_coherent:
        result["errors"].append(
            "Published detection status differs from its canonical rule validation status"
        )
        result["error_codes"].append(PublicationQaErrorCode.DETECTION_STATUS_INCONSISTENT.value)
        result["passed"] = False
    return result


_BRIEF_PLACEHOLDER_MARKER = re.compile(
    r"\b(?:TODO|TBD|PLACEHOLDER|Lorem\s+ipsum|insert\s+(?:text|here))\b",
    re.IGNORECASE,
)


def qa_publication_v7(
    *,
    snapshot: ProductionInputSnapshot,
    references: ProductionReferenceCorpusV1,
    extraction: ProductionExtractionV1,
    relevance_projection: RelevanceProjectionV1 | None,
    synthesis: ProductionSynthesisV1,
    editorial_enrichment: EditorialEnrichmentV1 | None,
    publication: CanonicalPublicationDocument,
    note_block_context: NoteBlockRenderContext | None = None,
) -> dict[str, Any]:
    """Apply input requirements selected by the explicit V7 publication kind."""
    publication_v8 = publication if isinstance(publication, PublicationDocumentV8) else None
    render_document = publication if isinstance(publication, PublicationDocumentV9) else None
    if isinstance(publication, PublicationDocumentV8):
        publication = publication.base_publication
    if not isinstance(publication, PublicationDocumentV7):
        raise PublicationQaValidationError(PublicationQaErrorCode.DOCUMENT_NOT_V7)

    if publication.publication_kind is PublicationKind.ARTICLE:
        if editorial_enrichment is None:
            return {
                "passed": False,
                "checks": {"required_editorial_enrichment": False},
                "errors": ["Article publication requires editorial enrichment"],
                "warnings": [],
                "error_codes": [PublicationQaErrorCode.KIND_INPUTS_INVALID.value],
            }
        result = qa_publication_v6(
            snapshot=snapshot,
            references=references,
            extraction=extraction,
            relevance_projection=relevance_projection,
            synthesis=synthesis,
            editorial_enrichment=editorial_enrichment,
            publication=publication.base_publication,
            render_document=render_document,
            note_block_context=note_block_context,
        )
        result["checks"]["publication_kind_explicit"] = True
        result["checks"]["routing_metadata_valid"] = bool(
            publication.routing_decision_hash and publication.routing_policy_version
        )
        result["checks"]["article_format_present"] = publication_v8 is None or isinstance(
            publication_v8.article_format, ArticleFormatV1
        )
        if not result["checks"]["article_format_present"]:
            result["errors"].append("Article publication requires ArticleFormatV1")
            result["error_codes"].append(PublicationQaErrorCode.KIND_INPUTS_INVALID.value)
            result["passed"] = False
        return result

    if relevance_projection is None:
        return {
            "passed": False,
            "checks": {
                "required_relevance_projection": False,
                "article_format_null": publication_v8 is None
                or publication_v8.article_format is None,
            },
            "errors": ["Brief publication requires a relevance projection"],
            "warnings": [],
            "error_codes": [PublicationQaErrorCode.KIND_INPUTS_INVALID.value],
        }

    base = publication.base_publication.base_publication
    checks: dict[str, bool] = {
        "publication_kind_explicit": publication.publication_kind is PublicationKind.BRIEF,
        "article_format_null": publication_v8 is None or publication_v8.article_format is None,
        "editorial_enrichment_accepted": True,
        "routing_metadata_valid": bool(
            publication.routing_decision_hash and publication.routing_policy_version
        ),
        "subject_lineage": publication.subject_id == snapshot.subject_id,
        "publication_language": publication.publication_language == snapshot.publication_language,
        "title_format": is_valid_editorial_title(base.title),
    }
    errors: list[str] = []
    warnings: list[str] = []
    if not checks["subject_lineage"]:
        errors.append("Publication subject differs from the frozen snapshot")
    if not checks["article_format_null"]:
        errors.append("Brief publication requires article_format=null")
    if not checks["publication_language"]:
        errors.append("Publication language differs from the frozen snapshot")
    if not checks["title_format"]:
        errors.append("Publication title does not match the [Groupe] Titre format")

    try:
        expected = build_brief_publication_document_v5(
            snapshot=snapshot,
            references=references,
            extraction=extraction,
            relevance_projection=relevance_projection,
            synthesis=synthesis,
            editorial_enrichment=editorial_enrichment,
        )
    except ValueError as exc:
        checks["canonical_inputs_valid"] = False
        if editorial_enrichment is not None:
            checks["editorial_enrichment_accepted"] = False
        errors.append(str(exc))
    else:
        checks["canonical_inputs_valid"] = True
        checks["exact_projection"] = serialize_publication_document(base) == (
            serialize_publication_document(expected)
        )
        if not checks["exact_projection"]:
            errors.append("Brief differs from its canonical references, relevance, and synthesis")

    document = base.document
    normalized_headings = {
        " ".join(section.heading.casefold().replace("\u2019", "'").split())
        for section in document.sections
    }
    checks["no_overview_section"] = not normalized_headings.intersection(
        {"vue d'ensemble", "overview"}
    )
    checks["no_empty_sections"] = all(
        section.paragraphs and all(paragraph.text.strip() for paragraph in section.paragraphs)
        for section in document.sections
    )
    checks["empty_indicators_valid"] = (
        not document.indicators and not base.original_indicators and not base.ioc_details
    )
    checks["no_article_augmentation"] = (
        publication.base_publication.analyst_opinion is None
        and publication.base_publication.detection is None
        and publication.base_publication.infrastructure_graph is None
    )
    checks["dated_sourced_timeline"] = all(
        (entry.event_date is not None or brief_month_precision_date(entry.date_text) is not None)
        and entry.evidence_refs
        and all(
            ref.source_document_id in {source.source_document_id for source in document.sources}
            for ref in entry.evidence_refs
        )
        for entry in document.timeline
    )
    if not checks["no_overview_section"]:
        errors.append("Brief must not contain a Vue d'ensemble section")
    if not checks["no_empty_sections"]:
        errors.append("Brief must not contain empty synthesis sections")
    if not checks["empty_indicators_valid"]:
        errors.append("Brief must not contain an IOC annex")
    if not checks["no_article_augmentation"]:
        errors.append("Brief must not contain article-only analyst augmentation")
    if not checks["dated_sourced_timeline"]:
        errors.append("Brief timeline entries must have a sourced explicit date")

    editorial_text = (
        document.title,
        *(paragraph.text for paragraph in document.lead),
        *(section.heading for section in document.sections),
        *(paragraph.text for section in document.sections for paragraph in section.paragraphs),
        *(entry.text for entry in document.timeline),
        *(item.text for item in base.references),
        *(
            text
            for table in document.tables
            for text in (
                table.title,
                table.caption,
                *(column.label for column in table.columns),
                *(cell for row in table.rows for cell in row.cells),
            )
            if text is not None
        ),
        *(
            text
            for diagram in document.diagrams
            for text in (
                diagram.title,
                diagram.caption,
                *(node.label for node in diagram.nodes),
                *(edge.label for edge in diagram.edges),
                *(group.label for group in diagram.groups),
            )
            if text is not None
        ),
        *(
            text
            for chart in document.charts
            for text in (chart.title, chart.caption)
            if text is not None
        ),
        *(figure.caption for figure in document.figures),
    )
    checks["no_placeholder_markers"] = not any(
        _BRIEF_PLACEHOLDER_MARKER.search(text) for text in editorial_text
    )
    if not checks["no_placeholder_markers"]:
        errors.append("Brief contains a placeholder marker")

    checks["no_legacy_citation"] = not any(_LEGACY_CITATION.search(text) for text in editorial_text)
    checks["no_diagnostic_code_leaks"] = not any(
        _INTERNAL_DIAGNOSTIC.search(text) for text in editorial_text
    )
    checks["no_pipeline_vocabulary_leaks"] = not any(
        _PIPELINE_VOCABULARY.search(_fold_accents(text)) for text in editorial_text
    )
    checks["no_uncertainty_list"] = not document.uncertainties
    for key, error_text in (
        ("no_legacy_citation", "Brief contains a legacy source marker"),
        ("no_diagnostic_code_leaks", "Brief contains an internal diagnostic code"),
        ("no_pipeline_vocabulary_leaks", "Brief contains internal production vocabulary"),
        ("no_uncertainty_list", "Brief contains a separate uncertainty list"),
    ):
        if not checks[key]:
            errors.append(error_text)

    try:
        projection_kwargs: dict[str, Any] = {}
        if note_block_context is not None:
            projection_kwargs["note_block_context"] = note_block_context
        render_model = project_publication_to_typst_model(
            render_document or publication,
            **projection_kwargs,
        )
    except ValueError:
        checks["brief_render_sections"] = False
        errors.append("Brief cannot be projected into the publication renderer")
    else:
        content_types = tuple(section["type"] for section in render_model.content_sections)
        expected_types = ("references", "synthesis")
        checks["brief_render_sections"] = content_types == expected_types
        checks["no_ioc_annex"] = not any(
            section_type in {"technical_annex", "provenance", "publication_provenance"}
            for section_type in content_types
        )
        if not checks["brief_render_sections"]:
            errors.append("Brief renderer sections are not references and synthesis")
        if not checks["no_ioc_annex"]:
            errors.append("Brief renderer contains an IOC annex")
        synthesis_section = next(
            (item for item in render_model.content_sections if item["type"] == "synthesis"),
            None,
        )
        lead_fingerprints = [" ".join(item.text.casefold().split()) for item in document.lead]
        synthesis_paragraphs = (
            [
                " ".join(str(block["text"]).casefold().split())
                for block in synthesis_section["blocks"]
                if block["type"] == "paragraph"
            ]
            if synthesis_section is not None
            else []
        )
        checks["lead_is_first_and_not_duplicated"] = synthesis_paragraphs[
            : len(lead_fingerprints)
        ] == lead_fingerprints and all(
            synthesis_paragraphs.count(text) == 1 for text in lead_fingerprints
        )
        if not checks["lead_is_first_and_not_duplicated"]:
            errors.append("Brief lead is not first in the synthesis")

    try:
        serialize_publication_document(publication)
    except PublicationDocumentV6ValidationError:
        checks["v6_invariants"] = False
        errors.append("PublicationDocumentV7 V6 base invariants are invalid")
    else:
        checks["v6_invariants"] = True

    errors_by_check = {key for key, passed in checks.items() if not passed}
    result = {
        "passed": not errors,
        "checks": checks,
        "errors": errors,
        "warnings": warnings,
        "error_codes": (
            [PublicationQaErrorCode.BRIEF_PROJECTION_MISMATCH.value]
            if "exact_projection" in errors_by_check
            else [PublicationQaErrorCode.BRIEF_CONTENT_INVALID.value]
            if errors
            else []
        ),
    }
    return result


# Keep the old consumer name for frozen V4 documents. The validation function
# selects the matching strict contract from the supplied canonical document.
qa_publication_v4 = qa_publication_v5


class ProductionQAService:
    """QA boundary for the current canonical Production publication."""

    async def run_qa(
        self,
        *,
        snapshot: ProductionInputSnapshot,
        references: ProductionReferenceCorpusV1,
        extraction: ProductionExtractionV1,
        relevance_projection: RelevanceProjectionV1 | None = None,
        synthesis: ProductionSynthesisV1,
        editorial_enrichment: EditorialEnrichmentV1 | None,
        publication: CanonicalPublicationDocument,
    ) -> dict[str, Any]:
        return qa_publication_v7(
            snapshot=snapshot,
            references=references,
            extraction=extraction,
            relevance_projection=relevance_projection,
            synthesis=synthesis,
            editorial_enrichment=editorial_enrichment,
            publication=publication,
        )
