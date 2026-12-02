"""Pure projection of canonical publication documents into Typst input data."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher
from pathlib import Path, PurePosixPath
from typing import Any, cast
from urllib.parse import urlsplit
from uuid import UUID

from cti_app.application.edition_classification import is_brief
from cti_app.application.investigation_figures import (
    build_investigation_chain_figure,
    build_investigation_graph_figure,
    build_publication_timeline_figure,
)
from cti_app.application.opinion_note_proposals import (
    NoteArticleElementFactV1,
    NoteContentBlockContextV1,
    NoteObservationFactV1,
    NoteProposalError,
    ResolvedArticleElementBlockV1,
    ResolvedCanonicalCodeBlockV1,
    ResolvedIocTableBlockV1,
    ResolvedProtocolFigureBlockV1,
    note_article_element_facts,
    validate_note_content_blocks,
)
from cti_app.application.pdf_mapping import MAPPING_RENDERER_VERSION, target_descriptor
from cti_app.application.production_brief_synthesis import brief_month_precision_date
from cti_app.application.production_normalization import (
    display_indicator_value,
    display_publication_indicator_value,
    normalize_indicator_value,
    normalize_publication_indicator_value,
    publication_indicator_identity_key,
    refang,
)
from cti_app.application.protocol_diagram_projection import (
    PROTOCOL_DIAGRAM_FIGURE_POLICY_VERSION,
)
from cti_app.application.publication_builder import (
    publication_reference_fallback_text,
    select_article_timeline_key_events,
)
from cti_app.application.publication_secret_guard import guard_publication_render_data
from cti_app.application.publication_title import (
    TitleCorrectionProof,
    publication_title_matches_synthesis,
)
from cti_app.application.typst_bundle import hash_bundle_contents, resolve_bundle_files
from cti_app.domain.analyst_opinion import (
    AnalystObservationRelation,
    AnalystObservationState,
    AnalystObservationV1,
    AnalystOpinionStatus,
    AnalystOpinionV1,
    NoteCitationReferenceKind,
    OpinionBlockType,
    OpinionOperatorFigureV1,
    OpinionProtocolFigureV1,
    normalize_opinion_text,
)
from cti_app.domain.editorial_figure_keys import ADOPTED_SOURCE_FIGURE_KEY_PREFIX
from cti_app.domain.investigation import (
    EvidenceKind,
    EvidenceObservation,
    FindingAssessment,
    FindingKind,
    InvestigationFinding,
    NoveltyClass,
    is_advisory_observation,
    logical_finding_id_by_version,
)
from cti_app.domain.investigation_graph import InvestigationGraph, InvestigationGraphNodeKind
from cti_app.domain.media_assets import MediaAssetKind
from cti_app.domain.production import ProductionArtifact
from cti_app.domain.production_editorial_enrichment import (
    EditorialEnrichmentElementKind,
    EnrichmentElementRef,
    EnrichmentOrderEntry,
    EnrichmentPlacementKind,
    EnrichmentPlacementV1,
    enrichment_order_rank_from_entries,
)
from cti_app.domain.production_synthesis import ProductionSynthesisV1
from cti_app.domain.publication import (
    ArtifactType,
    PublicationEvidenceKind,
    PublicationEvidenceRefV1,
    PublicationSourceV1,
    PublicationTimelineEntryV1,
)
from cti_app.domain.publication_document import (
    CanonicalPublicationDocument,
    PublicationChartV1,
    PublicationDetectionReason,
    PublicationDetectionStatus,
    PublicationDetectionV1,
    PublicationDiagramV1,
    PublicationDocumentV4,
    PublicationDocumentV5,
    PublicationDocumentV6,
    PublicationDocumentV7,
    PublicationDocumentV8,
    PublicationDocumentV9,
    PublicationDocumentV10,
    PublicationIOCDisposition,
    PublicationSourceFigureV1,
    PublicationTableV1,
    extract_article_overview,
    is_article_overview_heading,
    publication_document_article_v5_body,
    publication_document_text_anchors,
    publication_document_v5_sha256,
    publication_note_body_anchors,
    publication_renderable_body_anchors,
    select_publication_timeline_key_events_v2,
    select_publication_timeline_key_events_v3,
)
from cti_app.domain.semantic_annotation import (
    SEMANTIC_ROLE_TYPST_FUNCTION_V1,
    SemanticRole,
    lead_paragraph_anchor,
    section_paragraph_anchor,
    timeline_anchor,
)
from cti_app.domain.subject_ioc_eligibility import is_supported_publication_ioc_hash

# v40 localizes opinion IOC labels and keeps protocol figure proof captions visible.
_RENDER_DATA_SCHEMA_VERSION = "typst-publication-model-v40-m21-opinion-render"
_RENDER_DATA_SCHEMA_VERSION_V9 = "typst-publication-model-v41-after-paragraph-anchors"
_RENDER_DATA_SCHEMA_VERSION_ADOPTED_FIGURE = (
    "typst-publication-model-v43-adopted-source-figure-notes"
)
_RENDER_DATA_SCHEMA_VERSION_V10 = "typst-publication-model-v44-source-figure-provenance"
_RENDER_DATA_SCHEMA_VERSION_OPERATOR_FIGURE = (
    "typst-publication-model-v45-operator-supplied-figures"
)
_BRIEF_PUBLICATION_EVENTS_POLICY_VERSION = "brief-assembly-v4-m19-publication-events"
_BRIEF_MONTH_PRECISION_POLICY_VERSION = "brief-assembly-v5-month-precision-timeline"
_BRIEF_PUBLICATION_EVENT_POLICIES = frozenset(
    {_BRIEF_PUBLICATION_EVENTS_POLICY_VERSION, _BRIEF_MONTH_PRECISION_POLICY_VERSION}
)
_PUBLICATION_RENDERER_MANIFEST = "renderer-manifest.json"
_FRENCH_MONTH_NAMES = (
    "janvier",
    "février",
    "mars",
    "avril",
    "mai",
    "juin",
    "juillet",
    "août",
    "septembre",
    "octobre",
    "novembre",
    "décembre",
)
_MEDIA_EXTENSIONS = {
    "image/svg+xml": ".svg",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
_INDICATOR_KEYS = {
    ArtifactType.IP: "ips",
    ArtifactType.DOMAIN: "domains",
    ArtifactType.URL: "urls",
    ArtifactType.EMAIL: "emails",
    ArtifactType.HASH: "hashes",
}
_PUBLICATION_HOST_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?")
_SHORT_PUBLICATION_HOST = re.compile(
    r"^(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}\.?"
    r"(?::\d{1,5})?$"
)
_IOC_DISPOSITION_LABELS = {
    PublicationIOCDisposition.RETAINED: "Retenu",
    PublicationIOCDisposition.UNCERTAIN: "Incertain",
    PublicationIOCDisposition.EXCLUDED: "Écarté",
}
_IOC_DISPOSITION_REASON_LABELS = {
    "contextual_indicator": "indicateur contextuel",
    "legitimate_service": "service légitime",
    "subject_link_not_demonstrated": "lien au sujet non démontré",
    "subject_relation_demonstrated": "lien établi",
    "unsupported_artifact_type": "type non publié",
    "unsupported_hash_format": "format de hash invalide",
}
_IOC_SOURCE_ROLE_LABELS = {
    "primary": "source primaire",
    "independent": "source indépendante",
    "relay": "relais",
    "aggregator": "agrégateur",
    "social": "réseau social",
    "unknown": "source non précisée",
}
_IOC_EVIDENCE_BASIS_LABELS = {
    "source_verified": "vérifiée par la source",
    "unverified_model_output": "sortie de modèle non vérifiée",
    "analyst_override": "décision de l'analyste",
}
_IOC_RELEVANCE_CLASSIFICATION_LABELS = {
    "direct": "direct",
    "corroboration": "corroboration",
    "context": "contexte",
    "counter_indication": "contre-indication",
    "out_of_scope": "hors périmètre",
    "indeterminate": "indéterminée",
}
_IOC_RELEVANCE_REASON_LABELS = {
    "primary_core_default": "élément central de la source primaire",
    "subject_matched_primary": "correspondance avec le sujet dans la source primaire",
    "subject_matched_corroboration": "sujet corroboré par une autre source",
    "explicit_counter_analysis": "analyse contradictoire explicite",
    "explicit_other_actor": "autre acteur explicitement mentionné",
    "relation_not_established": "lien non établi",
    "context_source_without_relation": "source contextuelle sans lien démontré",
    "generic_filename": "nom de fichier générique",
    "footer_contact": "coordonnée de contact",
    "malicious_role_not_demonstrated": "rôle malveillant non démontré",
    "subject_link_not_demonstrated": "lien au sujet non démontré",
    "indicator_section_other_case": "indicateur cité dans le contexte d'un autre cas",
    "malicious_subject_relation": "relation malveillante au sujet",
    "malicious_subject_corroboration": "relation au sujet corroborée",
    "explicit_subject_denial": "démenti explicite du lien au sujet",
}
_IOC_GROUP_STATUS_LABELS = {
    "retained": "Documenté dans l'article",
    "originals": "Indicateur découvert dans cette analyse",
    "candidates": "Piste non confirmée",
}
_FINDING_ASSESSMENT_LABELS = {
    FindingAssessment.SUPPORTED: "étayé",
    FindingAssessment.REFUTED: "réfuté",
    FindingAssessment.QUALIFIED: "nuancé",
    FindingAssessment.INCONCLUSIVE: "non tranché",
}
_FINDING_KIND_LABELS = {
    FindingKind.NEW_SAMPLE: "nouvel échantillon",
    FindingKind.INFECTION_CHAIN: "chaîne d'infection",
    FindingKind.CAPABILITY: "capacité",
    FindingKind.NETWORK_BEHAVIOUR: "comportement réseau",
    FindingKind.CLAIM_VERIFICATION: "vérification d'affirmation",
    FindingKind.DETECTION: "détection",
}
_EVIDENCE_KIND_READER_LABELS = {
    EvidenceKind.VT_FILE_REPORT: "rapport de réputation d'un fichier",
    EvidenceKind.VT_RELATIONSHIP: "relation de réputation",
    EvidenceKind.VT_BEHAVIOUR: "analyse comportementale",
    EvidenceKind.SHODAN_OBSERVATION: "observation d'un service réseau",
    EvidenceKind.BINARY_ANALYSIS: "analyse statique d'un échantillon",
    EvidenceKind.BINARY_STRING: "chaîne extraite d'un échantillon",
    EvidenceKind.YARA_MATCH: "correspondance avec une règle de détection",
    EvidenceKind.NEGATIVE_RESULT: "résultat négatif",
    EvidenceKind.CLAIM_SOURCE: "source d'affirmation",
    EvidenceKind.OTHER: "observation technique",
}
_EVIDENCE_OBJECT_TYPE_READER_LABELS = {
    "sample": "échantillon",
    "sample_sha256": "empreinte d'échantillon",
    "file": "fichier",
    "apk_analysis": "analyse d'application Android",
    "dotnet_analysis": "analyse d'application .NET",
    "native_analysis": "analyse de code natif",
    "network_capture": "capture réseau",
    "network_capture_report": "compte rendu de capture réseau",
    "network_stream": "flux réseau",
    "protocol_evidence_pack": "dossier de preuves protocolaire",
    "protocol_model": "modèle protocolaire",
    "protocol_diagram_specs": "schémas protocolaires documentés",
    "suricata_observation": "résultat de détection réseau",
    "family_feature_comparison": "comparaison de caractéristiques",
    "tool_result": "résultat technique",
    "advisor_call": "consultation d'analyse",
    "advisor_response_received": "réponse d'analyse",
    "article_claim_citation": "affirmation d'article",
    "detection_candidate_version": "version de règle de détection",
    "detection_candidate_comparison": "comparaison de règles de détection",
    "domain": "domaine",
    "ip": "adresse IP",
    "url": "URL",
    "query": "requête",
    "claim": "affirmation",
}
_NOVELTY_CLASS_LABELS = {
    NoveltyClass.NEW_TO_ARTICLE: "nouveau pour l'article",
    NoveltyClass.ALREADY_DOCUMENTED_BUT_NEW_DETAIL: "déjà documenté, avec un détail nouveau",
    NoveltyClass.CLAIM_CORRECTION: "correction d'une affirmation",
    NoveltyClass.NOT_CONFIRMED: "non confirmé",
}
_BREAKABLE_SEMANTIC_ROLES = frozenset({"ioc", "path", "command", "technical_literal"})
_TYPOGRAPHIC_BREAK_INTERVAL = 8
_TYPOGRAPHIC_BREAK_THRESHOLD = 32
_TABLE_TYPOGRAPHIC_BREAK_INTERVAL = 6
_TECHNICAL_BREAK_SEPARATORS = frozenset(".\\/-_")
_TABLE_SEMANTIC_STYLE_BY_STYLE = {
    "semantic-command": "semantic-table-command",
    "semantic-ioc": "semantic-table-ioc",
    "semantic-path": "semantic-table-path",
    "semantic-technical-literal": "semantic-table-technical",
}
_TABLE_SHA256 = re.compile(r"^(?:sha-?256(?:\s*:\s*|\s+))?[0-9a-f]{64}$", re.IGNORECASE)
_TABLE_DOMAIN = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}\.?$",
    re.IGNORECASE,
)
_TABLE_WINDOWS_PATH = re.compile(r"^[a-z]:[\\/].+", re.IGNORECASE)
_TABLE_WINDOWS_REGISTRY_PATH = re.compile(
    r"^(?:HK(?:CU|LM|CR|U|CC)|HKEY_(?:CLASSES_ROOT|CURRENT_USER|LOCAL_MACHINE|USERS|CURRENT_CONFIG))\\",
    re.IGNORECASE,
)
_OPINION_BLOCK_HEADINGS = {
    OpinionBlockType.KEY_FINDINGS: "Apports de l'analyse",
    OpinionBlockType.ADDITIONAL_SAMPLES: "Échantillons complémentaires",
    OpinionBlockType.INFECTION_CHAIN_AND_CAPABILITIES: "Chaîne d'infection et capacités",
    OpinionBlockType.NETWORK_AND_INFRASTRUCTURE: "Activité réseau et infrastructure",
    OpinionBlockType.CLAIM_VERIFICATION: "Vérification des affirmations",
    OpinionBlockType.PROPOSED_DETECTIONS: "Détections proposées",
    OpinionBlockType.UNCERTAINTIES_AND_NEXT_LEADS: "Incertitudes et prochaines pistes",
}


def _reader_code_key(value: object) -> str:
    raw = getattr(value, "value", value)
    if not isinstance(raw, str):
        return ""
    return re.sub(r"[^a-z0-9]+", "_", raw.casefold()).strip("_")


def _reader_enum_label(value: object, labels: Mapping[str, str], fallback: str) -> str:
    return labels.get(_reader_code_key(value), fallback)


def _opinion_finding_reader_label(finding: InvestigationFinding | None) -> str:
    if finding is None:
        return "Constat technique"
    kind_label = _FINDING_KIND_LABELS.get(finding.kind, "Constat technique")
    assessment_label = _FINDING_ASSESSMENT_LABELS.get(
        finding.assessment,
        "évaluation non précisée",
    )
    return f"{kind_label} — {assessment_label}"


def _opinion_observation_reader_label(observation: EvidenceObservation | None) -> str:
    if observation is None:
        return "Observation technique"
    kind_label = _EVIDENCE_KIND_READER_LABELS.get(observation.kind, "Observation technique")
    object_label = _EVIDENCE_OBJECT_TYPE_READER_LABELS.get(observation.object_type)
    if kind_label == "observation technique" and object_label is None:
        return "Observation technique"
    if object_label is None:
        return kind_label
    return f"{kind_label} — {object_label}"


def _analyst_observation_heading(state: AnalystObservationState) -> str:
    return {
        AnalystObservationState.OBSERVED: "Observation de l'analyste",
        AnalystObservationState.INFERRED: "Inférence de l'analyste",
        AnalystObservationState.UNRESOLVED: "Piste de l'analyste",
    }[state]


def _normalize_analyst_note_heading(value: str) -> str:
    cleaned = re.sub(r"^\s{0,3}#{1,6}\s*", "", value.strip())
    cleaned = cleaned.strip(" *_`#")
    cleaned = unicodedata.normalize("NFKD", cleaned)
    cleaned = "".join(char for char in cleaned if not unicodedata.combining(char))
    cleaned = cleaned.replace("\u2019", "'").replace("\u2018", "'").casefold()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", cleaned).split())


_REDUNDANT_ANALYST_NOTE_HEADINGS = frozenset(
    {
        "note de l analyste",
        "note d analyste",
        "note analyste",
        "analyst note",
        "analyst s note",
        "faits cles",
        "key facts",
        "observation de l analyste",
        "inference de l analyste",
        "piste de l analyste",
    }
)


def _strip_redundant_analyst_note_heading(
    text: str,
    displayed_heading: str,
    citation_aliases: Sequence[str] = (),
) -> str:
    lines = text.splitlines()
    if lines and citation_aliases:
        alias_pattern = "|".join(
            re.escape(alias)
            for alias in sorted(citation_aliases, key=len, reverse=True)
        )
        lines[0] = re.sub(rf"^\s*\[(?:{alias_pattern})\]\s*", "", lines[0])
    first_line = _normalize_analyst_note_heading(lines[0]) if lines else ""
    if not first_line and len(lines) > 1:
        first_line = _normalize_analyst_note_heading(lines[1])
        if first_line in _REDUNDANT_ANALYST_NOTE_HEADINGS or first_line == (
            _normalize_analyst_note_heading(displayed_heading)
        ):
            return "\n".join(lines[2:]).lstrip("\r\n")
    if lines and (
        first_line in _REDUNDANT_ANALYST_NOTE_HEADINGS
        or first_line == _normalize_analyst_note_heading(displayed_heading)
    ):
        return "\n".join(lines[1:]).lstrip("\r\n")
    return text


def _note_citation_render_references(
    *,
    note: AnalystObservationV1,
    investigation_id: UUID,
    findings: Sequence[InvestigationFinding],
    observations: Sequence[EvidenceObservation],
) -> list[dict[str, Any]]:
    projection = note.citation_projection
    if projection is None:
        return []
    findings_by_id = {item.id: item for item in findings}
    observations_by_id = {item.id: item for item in observations}
    references: list[dict[str, Any]] = []
    for mapping in projection.citation_references:
        if mapping.reference_kind is NoteCitationReferenceKind.OBSERVATION:
            observation = observations_by_id.get(mapping.reference_id)
            if (
                observation is None
                or observation.investigation_id != investigation_id
                or mapping.reference_id not in note.evidence_refs
                or (
                    mapping.reference_sha256 is not None
                    and mapping.reference_sha256 != observation.sha256
                )
            ):
                raise NoteContentBlockRenderError(
                    "note_citation_reference_stale",
                    "The canonical observation for a Note citation is unavailable or changed",
                )
            object_hash = (
                observation.object_id
                if re.fullmatch(r"[0-9a-f]{64}", observation.object_id, re.IGNORECASE)
                else observation.sha256
            )
            object_details = [
                value
                for value in (observation.object_type,)
                if value.strip()
            ]
            description = (
                f"{_opinion_observation_reader_label(observation)}"
                + (f" · {' — '.join(object_details)}" if object_details else "")
                + f" · {observation.observed_at.date().isoformat()}"
            )
            reference_kind = "observation"
        else:
            finding = findings_by_id.get(mapping.reference_id)
            if finding is None or mapping.reference_id not in note.finding_refs:
                raise NoteContentBlockRenderError(
                    "note_citation_reference_stale",
                    "The canonical finding for a Note citation is unavailable",
                )
            description = (
                f"{_opinion_finding_reader_label(finding)} · "
                f"{finding.created_at.date().isoformat()}"
            )
            reference_kind = "finding"
        references.append(
            {
                "number": mapping.citation_number,
                "description": description,
                "sha256": (
                    object_hash
                    if mapping.reference_kind is NoteCitationReferenceKind.OBSERVATION
                    else None
                ),
                "reference_kind": reference_kind,
                "reference_id": str(mapping.reference_id),
                "reference_id_short": str(mapping.reference_id)[:8],
            }
        )
    return references


def _reader_ioc_relevance_label(classification: object, reason_code: object) -> str:
    classification_label = _reader_enum_label(
        classification,
        _IOC_RELEVANCE_CLASSIFICATION_LABELS,
        "pertinence non précisée",
    )
    reason_label = _reader_enum_label(
        reason_code,
        _IOC_RELEVANCE_REASON_LABELS,
        "motif non précisé",
    )
    if classification is None:
        return reason_label
    if reason_code is None:
        return classification_label
    return f"{classification_label} — {reason_label}"


def _draft_finding_ioc_qualification(finding: Any) -> str:
    novelty = _reader_enum_label(
        finding.novelty,
        {item.value: label for item, label in _NOVELTY_CLASS_LABELS.items()},
        "nouveauté non précisée",
    )
    assessment = _reader_enum_label(
        finding.assessment,
        {item.value: label for item, label in _FINDING_ASSESSMENT_LABELS.items()},
        "statut du constat non précisé",
    )
    if finding.assessment is FindingAssessment.SUPPORTED:
        return f"Constat portant sur un élément {novelty}, étayé par les observations citées."
    return f"Piste non confirmée : constat {assessment} ({novelty}) au vu des observations citées."


def _breakable_typst_display_text(
    value: str,
    *,
    interval: int = _TYPOGRAPHIC_BREAK_INTERVAL,
    break_at_technical_separators: bool = False,
) -> dict[str, Any]:
    """Keep exact text and add wrap points only inside long unbroken tokens."""
    tokens = re.findall(r"\s+|\S+", value)

    def should_break(token: str) -> bool:
        if token.isspace() or len(token) <= interval:
            return False
        if (
            break_at_technical_separators
            and len(token) <= _TYPOGRAPHIC_BREAK_THRESHOLD
            and _SHORT_PUBLICATION_HOST.fullmatch(token.replace("[.]", "."))
        ):
            return False
        return len(token) > _TYPOGRAPHIC_BREAK_THRESHOLD or (
            break_at_technical_separators
            and any(character in _TECHNICAL_BREAK_SEPARATORS for character in token)
        )

    if not any(should_break(token) for token in tokens):
        return {"text": value, "break_chunks": []}

    chunks: list[str] = []
    break_after: list[bool] = []
    for token in tokens:
        if should_break(token):
            pieces = []
            start = 0
            while start < len(token):
                end = min(start + interval, len(token))
                if break_at_technical_separators and end < len(token):
                    separators = [
                        index + 1
                        for index in range(start, end)
                        if token[index] in _TECHNICAL_BREAK_SEPARATORS
                    ]
                    if separators:
                        end = separators[-1]
                    else:
                        lookahead_end = min(start + interval + 4, len(token))
                        next_separator = next(
                            (
                                index + 1
                                for index in range(end, lookahead_end)
                                if token[index] in _TECHNICAL_BREAK_SEPARATORS
                            ),
                            None,
                        )
                        if next_separator is not None:
                            end = next_separator
                pieces.append(token[start:end])
                start = end
        else:
            pieces = [token]
        for index, piece in enumerate(pieces):
            if chunks:
                break_after.append(index > 0)
            chunks.append(piece)

    return {"text": value, "break_chunks": chunks, "break_after": break_after}


def _opinion_traceability_refs(
    references: list[dict[str, Any]],
    cited_finding_ids: set[UUID],
    logical_finding_ids: Mapping[UUID, UUID] | None = None,
) -> list[dict[str, Any]]:
    """Keep one annex row per cited logical finding, while retaining evidence rows."""
    version_to_logical = logical_finding_ids or {}
    cited_logical_ids = {
        version_to_logical.get(reference_id, reference_id) for reference_id in cited_finding_ids
    }
    seen_logical_ids: set[UUID] = set()
    result: list[dict[str, Any]] = []
    for reference in references:
        reference_kind = reference.get("kind")
        is_finding = (
            reference_kind == "finding"
            if reference_kind is not None
            else reference.get("kind_label") in {"Finding", "Constat"}
        )
        if not is_finding:
            result.append(reference)
            continue
        try:
            version_id = UUID(reference["reference_id"])
        except (KeyError, TypeError, ValueError):
            continue
        logical_id = version_to_logical.get(version_id, version_id)
        if logical_id not in cited_logical_ids or logical_id in seen_logical_ids:
            continue
        seen_logical_ids.add(logical_id)
        logical_reference = dict(reference)
        logical_reference["reference_id"] = str(logical_id)
        logical_reference["reference_id_spans"] = _breakable_typst_display_text(
            str(logical_id), interval=8
        )
        result.append(logical_reference)
    return result


def _article_ioc_category(artifact_type: ArtifactType) -> str | None:
    if artifact_type is ArtifactType.IP:
        return "ips"
    if artifact_type is ArtifactType.URL:
        return "urls"
    if artifact_type is ArtifactType.DOMAIN:
        return "domains"
    if artifact_type in {ArtifactType.HASH, ArtifactType.FILENAME, ArtifactType.FILEPATH}:
        return "files"
    return None


def _article_ioc_identity(artifact_type: ArtifactType, normalized_value: str) -> str:
    if artifact_type in {ArtifactType.FILENAME, ArtifactType.FILEPATH}:
        return normalized_value
    return publication_indicator_identity_key(normalized_value, artifact_type)


def _display_article_ioc_value(
    value: str,
    normalized_value: str,
    artifact_type: ArtifactType,
) -> str | None:
    if artifact_type in {ArtifactType.FILENAME, ArtifactType.FILEPATH}:
        return value
    try:
        display_value = _projection_refang(normalized_value)
        if artifact_type is ArtifactType.URL:
            display_value = _validated_publication_url(display_value)
        return display_publication_indicator_value(
            display_value,
            artifact_type,
            defanged=False,
        )
    except ValueError:
        return None if artifact_type is ArtifactType.URL else value


_DEFANGED_DOT_WORD = re.compile(r"\[dot\]", re.IGNORECASE)
_DEFANGED_TOKEN_MARKER = re.compile(
    r"\[\.\]|\(\.\)|\{\.\}|\[dot\]|\[:\]|\[\s*://\s*\]|"
    r"hxxps?|\[@\]|\[at\]|\(@\)|\(at\)",
    re.IGNORECASE,
)
_PUBLICATION_REFANG_TYPES = frozenset(
    {ArtifactType.IP, ArtifactType.URL, ArtifactType.DOMAIN, ArtifactType.EMAIL}
)
_SVG_ELEMENT_OPEN = re.compile(r"<\s*(/?)\s*([A-Za-z_][\w:.-]*)")
_SVG_MARKUP_PART = re.compile(
    r"<!--.*?-->|<!\[CDATA\[.*?\]\]>|<(?:[^\"'>]|\"[^\"]*\"|'[^']*')*>",
    re.DOTALL,
)
_REFERENCE_URL_TEXT = re.compile(
    r"(?:(?:https?|hxxps?)(?::|\[:\])//|www\.)[^\s<>\"']+|"
    r"(?<![\w.-])(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}/[^\s<>\"']*",
    re.IGNORECASE,
)
_REFERENCE_ISO_DATE = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)")
_REFERENCE_NUMERIC_DATE = re.compile(
    r"(?<!\d)(?:\d{1,2}[./-]\d{1,2}[./-]\d{2,4}|"
    r"\d{4}[./-]\d{1,2}[./-]\d{1,2})(?!\d)"
)
_REFERENCE_FRENCH_DATE = re.compile(
    r"(?<!\d)(?:le\s+)?(?:1er|\d{1,2})\s+(?:janvier|février|mars|avril|mai|juin|juillet|août|"
    r"septembre|octobre|novembre|décembre)\s+\d{4}(?!\d)",
    re.IGNORECASE,
)
_REFERENCE_ENGLISH_DATE = re.compile(
    r"(?<!\d)(?:(?:1st|2nd|3rd|\d{1,2})(?:\s+of)?\s+"
    r"(?:January|February|March|April|May|June|July|August|September|October|November|December)"
    r"|(?:January|February|March|April|May|June|July|August|September|October|November|December)"
    r"\s+\d{1,2}(?:st|nd|rd|th)?[,]?)\s+\d{4}(?!\d)",
    re.IGNORECASE,
)


def _projection_refang(value: str) -> str:
    """Use the shared refanger, normalizing its supported publication aliases."""
    normalized = _DEFANGED_DOT_WORD.sub("[.]", value)
    normalized = re.sub(r"\[\s*://\s*\]", "://", normalized, flags=re.IGNORECASE)
    return refang(normalized)


def _publication_refang_pairs(
    document: PublicationDocumentV4,
    publication_v5: PublicationDocumentV5 | None,
    publication_v8: PublicationDocumentV8 | None,
) -> tuple[tuple[ArtifactType, str, str], ...]:
    """Collect projected network IOCs that may authorize a display refang."""
    indicators: list[tuple[ArtifactType, str, str]] = []
    for group in document.indicators:
        indicators.extend(
            (item.artifact_type, item.value, item.normalized_value) for item in group.indicators
        )
    if publication_v5 is not None:
        for group in publication_v5.original_indicators:
            indicators.extend(
                (item.artifact_type, item.value, item.normalized_value) for item in group.indicators
            )
        indicators.extend(
            (item.artifact_type, item.value, item.normalized_value)
            for item in publication_v5.ioc_details
        )
    if publication_v8 is not None and publication_v8.article_format is not None:
        categories = publication_v8.article_format.ioc_categories
        indicators.extend(
            (ArtifactType.IP, item.value, item.normalized_value) for item in categories.ips
        )
        indicators.extend(
            (ArtifactType.URL, item.value, item.normalized_value) for item in categories.urls
        )
        indicators.extend(
            (ArtifactType.DOMAIN, item.value, item.normalized_value) for item in categories.domains
        )
        indicators.extend(
            (ArtifactType.HASH, item.value, item.normalized_value) for item in categories.files
        )

    replacements: set[tuple[ArtifactType, str, str]] = set()
    for artifact_type, value, normalized_value in indicators:
        if artifact_type not in _PUBLICATION_REFANG_TYPES:
            continue
        replacements.add((artifact_type, value, normalized_value))
    return tuple(
        sorted(
            replacements,
            key=lambda item: (item[0].value, item[2].casefold(), item[1].casefold(), item[1]),
        )
    )


def _network_token_parts(value: str) -> tuple[str, str, int | None, str, str, str] | None:
    """Parse a URL or schemeless endpoint while preserving path/query case."""
    has_scheme = re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", value) is not None
    try:
        parts = urlsplit(value if has_scheme else f"//{value}")
        hostname = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if hostname is None or parts.username is not None or parts.password is not None:
        return None
    return (
        parts.scheme.casefold(),
        hostname.rstrip(".").casefold(),
        port,
        parts.path,
        parts.query,
        parts.fragment,
    )


def _ip_token_host(value: str) -> str | None:
    parts = _network_token_parts(value)
    if parts is None:
        candidate = value
    else:
        candidate = parts[1]
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return None


def _matches_known_publication_ioc(
    restored: str,
    known_iocs: tuple[tuple[ArtifactType, str, str], ...],
) -> bool:
    for artifact_type, value, normalized_value in known_iocs:
        if artifact_type is not ArtifactType.EMAIL:
            continue
        try:
            candidate_email = normalize_publication_indicator_value(restored, ArtifactType.EMAIL)
        except ValueError:
            continue
        for raw_known in (value, normalized_value):
            try:
                known_email = normalize_publication_indicator_value(
                    _projection_refang(raw_known), ArtifactType.EMAIL
                )
            except ValueError:
                continue
            if candidate_email == known_email:
                return True

    candidate = _network_token_parts(restored)
    if candidate is None:
        return False
    (
        candidate_scheme,
        candidate_host,
        candidate_port,
        candidate_path,
        candidate_query,
        candidate_fragment,
    ) = candidate
    candidate_ip = _ip_token_host(restored)

    for artifact_type, value, normalized_value in known_iocs:
        for raw_known in (value, normalized_value):
            known = _projection_refang(raw_known)
            if artifact_type is ArtifactType.IP:
                try:
                    known_ip = normalize_publication_indicator_value(known, ArtifactType.IP)
                except ValueError:
                    continue
                if candidate_ip == known_ip:
                    return True
            elif artifact_type is ArtifactType.DOMAIN:
                known_parts = _network_token_parts(known)
                known_host = (
                    known_parts[1] if known_parts is not None else known.rstrip(".").casefold()
                )
                if candidate_host == known_host:
                    return True
            elif artifact_type is ArtifactType.URL:
                known_parts = _network_token_parts(known)
                if known_parts is None:
                    continue
                known_scheme, known_host, known_port, known_path, known_query, known_fragment = (
                    known_parts
                )
                if (
                    candidate_host == known_host
                    and candidate_port == known_port
                    and candidate_path == known_path
                    and candidate_query == known_query
                    and candidate_fragment == known_fragment
                    and (
                        not candidate_scheme or not known_scheme or candidate_scheme == known_scheme
                    )
                ):
                    return True
    return False


def _replacement_offset_map(before: str, after: str) -> tuple[int, ...]:
    """Map every old string boundary to a deterministic boundary in new text."""
    mapping: list[int | None] = [None] * (len(before) + 1)
    matcher = SequenceMatcher(a=before, b=after, autojunk=False)
    for operation, old_start, old_end, new_start, new_end in matcher.get_opcodes():
        if operation == "equal":
            for offset in range(old_end - old_start + 1):
                mapping[old_start + offset] = new_start + offset
        elif operation == "delete":
            for boundary in range(old_start, old_end + 1):
                mapping[boundary] = new_start
        elif operation == "insert":
            mapping[old_start] = new_end
        else:
            old_width = old_end - old_start
            new_width = new_end - new_start
            for offset in range(old_width + 1):
                mapping[old_start + offset] = new_start + round(offset * new_width / old_width)
    mapping[0] = 0
    mapping[-1] = len(after)
    resolved: list[int] = []
    previous = 0
    for value in mapping:
        if value is None:
            value = previous
        else:
            previous = value
        resolved.append(value)
    return tuple(resolved)


def _semantic_span_with_text(span: Mapping[str, Any], text: str) -> dict[str, Any] | None:
    if not text:
        return None
    projected: dict[str, Any] = {"style": span["style"], "text": text}
    if "break_chunks" in span:
        breakable = _breakable_typst_display_text(text)
        projected["break_chunks"] = breakable["break_chunks"]
        if "break_after" in breakable:
            projected["break_after"] = breakable["break_after"]
    return projected


def _clip_semantic_spans(
    source_text: str,
    spans: list[dict[str, Any]] | None,
    start: int,
    end: int,
) -> list[dict[str, Any]] | None:
    if spans is None:
        return None
    if "".join(str(span["text"]) for span in spans) != source_text:
        raise ValueError("Semantic spans do not cover their source text")
    clipped: list[dict[str, Any]] = []
    offset = 0
    for span in spans:
        span_text = str(span["text"])
        span_start = offset
        span_end = offset + len(span_text)
        offset = span_end
        overlap_start = max(start, span_start)
        overlap_end = min(end, span_end)
        if overlap_start >= overlap_end:
            continue
        projected = _semantic_span_with_text(
            span,
            span_text[overlap_start - span_start : overlap_end - span_start],
        )
        if projected is not None:
            clipped.append(projected)
    return clipped


def _remap_semantic_spans(
    before: str,
    spans: list[dict[str, Any]] | None,
    after: str,
) -> list[dict[str, Any]] | None:
    if spans is None:
        return None
    if "".join(str(span["text"]) for span in spans) != before:
        raise ValueError("Semantic spans do not cover their source text")
    offsets = _replacement_offset_map(before, after)
    remapped: list[dict[str, Any]] = []
    source_start = 0
    for span in spans:
        source_end = source_start + len(str(span["text"]))
        target_start = offsets[source_start]
        target_end = offsets[source_end]
        projected = _semantic_span_with_text(span, after[target_start:target_end])
        if projected is not None:
            remapped.append(projected)
        source_start = source_end
    return remapped


def _refang_known_iocs(
    text: str,
    known_iocs: tuple[tuple[ArtifactType, str, str], ...],
) -> tuple[str, tuple[int, ...]]:
    """Refang defanged network tokens only when their IOC identity is known."""
    if not known_iocs:
        return text, tuple(range(len(text) + 1))
    matches: list[tuple[int, int, str]] = []
    for token_match in re.finditer(r"""[^\s<>"'“”\u2018\u2019]+""", text):
        token = token_match.group(0)
        start = 0
        while start < len(token) and token[start] in "([{«“":
            start += 1
        full_token = token[start:]
        if not full_token or _DEFANGED_TOKEN_MARKER.search(full_token) is None:
            continue
        trimmed_end = len(token)
        while trimmed_end > start and token[trimmed_end - 1] in ".,;:!?)]}»”":
            trimmed_end -= 1
        candidate_ends = (len(token), trimmed_end) if trimmed_end != len(token) else (len(token),)
        for end in candidate_ends:
            defanged_token = token[start:end]
            restored = _projection_refang(defanged_token)
            if restored != defanged_token and _matches_known_publication_ioc(restored, known_iocs):
                matches.append((token_match.start() + start, token_match.start() + end, restored))
                break
    if not matches:
        return text, tuple(range(len(text) + 1))

    output: list[str] = []
    offsets: list[int | None] = [None] * (len(text) + 1)
    old_cursor = 0
    new_cursor = 0
    for match_start, match_end, restored in matches:
        prefix = text[old_cursor:match_start]
        output.append(prefix)
        for index in range(len(prefix) + 1):
            offsets[old_cursor + index] = new_cursor + index
        new_cursor += len(prefix)
        original = text[match_start:match_end]
        output.append(restored)
        local_offsets = _replacement_offset_map(original, restored)
        for index, new_offset in enumerate(local_offsets):
            offsets[match_start + index] = new_cursor + new_offset
        old_cursor = match_end
        new_cursor += len(restored)
    suffix = text[old_cursor:]
    output.append(suffix)
    for index in range(len(suffix) + 1):
        offsets[old_cursor + index] = new_cursor + index
    offsets[0] = 0
    offsets[-1] = new_cursor + len(suffix)
    resolved_offsets: list[int] = []
    previous = 0
    for offset in offsets:
        if offset is None:
            offset = previous
        else:
            previous = offset
        resolved_offsets.append(offset)
    return "".join(output), tuple(resolved_offsets)


def refang_svg_text_nodes(
    svg_bytes: bytes,
    known_iocs: tuple[tuple[ArtifactType, str, str], ...],
) -> bytes:
    """Refang only XML character data inside SVG ``text`` elements.

    Tags, attributes, comments, and all content outside ``text`` nodes are
    copied byte-for-byte. The original canonical blob is never modified.
    """
    if not known_iocs or not _DEFANGED_TOKEN_MARKER.search(
        svg_bytes.decode("utf-8", errors="ignore")
    ):
        return svg_bytes
    try:
        svg_text = svg_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return svg_bytes
    output: list[str] = []
    cursor = 0
    element_stack: list[str] = []

    def is_svg_text_content() -> bool:
        return bool(element_stack) and element_stack[-1].rsplit(":", 1)[-1] in {
            "text",
            "tspan",
        }

    for match in _SVG_MARKUP_PART.finditer(svg_text):
        raw_text = svg_text[cursor : match.start()]
        if is_svg_text_content():
            output.append(_refang_known_iocs(raw_text, known_iocs)[0])
        else:
            output.append(raw_text)
        markup = match.group(0)
        if markup.startswith("<![CDATA["):
            if is_svg_text_content():
                cdata_text = markup[9:-3]
                output.append(f"<![CDATA[{_refang_known_iocs(cdata_text, known_iocs)[0]}]]>")
            else:
                output.append(markup)
        else:
            output.append(markup)
            tag_match = _SVG_ELEMENT_OPEN.match(markup)
            if tag_match is not None:
                is_closing, raw_name = tag_match.groups()
                name = raw_name.casefold()
                if is_closing:
                    for index in range(len(element_stack) - 1, -1, -1):
                        if element_stack[index] == name:
                            del element_stack[index:]
                            break
                elif not markup.rstrip().endswith("/>"):
                    element_stack.append(name)
        cursor = match.end()
    trailing = svg_text[cursor:]
    output.append(
        _refang_known_iocs(trailing, known_iocs)[0] if is_svg_text_content() else trailing
    )
    projected = "".join(output)
    return projected.encode("utf-8") if projected != svg_text else svg_bytes


def _reader_reference_note(value: str, source: PublicationSourceV1 | None = None) -> str:
    """Remove display-only dates and literal links from a source-note sentence."""
    text = value
    if source is not None:
        bare_url = re.sub(r"^https?://", "", source.canonical_url, flags=re.IGNORECASE)
        for candidate in (source.canonical_url, bare_url):
            text = re.sub(re.escape(candidate), " ", text, flags=re.IGNORECASE)
    text = _REFERENCE_URL_TEXT.sub(" ", text)
    text = _REFERENCE_ISO_DATE.sub(" ", text)
    text = _REFERENCE_NUMERIC_DATE.sub(" ", text)
    text = _REFERENCE_FRENCH_DATE.sub(" ", text)
    text = _REFERENCE_ENGLISH_DATE.sub(" ", text)
    text = re.sub(r"\s+([,;:!?])", r"\1", text)
    text = re.sub(r"(?:\s*[.,;:!?]){2,}", ".", text)
    text = re.sub(r"\s+([.])\s*$", r"\1", text)
    text = " ".join(text.split()).strip(" ,;:")
    if len(text) > 260:
        text = text[:259].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"
    return text


def _reader_reference_fallback(source: PublicationSourceV1) -> str:
    """Sanitize the canonical fallback into a short sentence for reader JSON."""
    title = (source.title or "").strip()
    if not title or _REFERENCE_URL_TEXT.fullmatch(title):
        publisher = (source.publisher or "").strip()
        if not publisher:
            publisher = (urlsplit(source.canonical_url).hostname or "").removeprefix("www.")
        publisher = _reader_reference_note(publisher, source) or "la source"
        return f"Publication par {publisher}."
    return _reader_reference_note(publication_reference_fallback_text(source), source)


def _publication_timeline_from_synthesis(entries: Any) -> tuple[PublicationTimelineEntryV1, ...]:
    """Adapt draft synthesis events to publication evidence refs for projection."""
    return tuple(
        PublicationTimelineEntryV1(
            event_date=entry.event_date,
            date_text=entry.date_text,
            text=entry.text,
            evidence_refs=tuple(
                PublicationEvidenceRefV1(
                    source_document_id=ref.source_document_id,
                    kind=PublicationEvidenceKind(ref.kind.value),
                    evidence_key=ref.evidence_key,
                )
                for ref in entry.evidence_refs
            ),
        )
        for entry in entries
    )


def _project_article_overview_render_data(
    *,
    document: PublicationDocumentV4,
    overview: Any,
    refang_replacements: tuple[tuple[ArtifactType, str, str], ...],
    project_text: Callable[[str, str], tuple[str, list[dict[str, Any]] | None]],
) -> dict[str, Any] | None:
    if overview is None:
        return None

    def overview_field(value: Any, label: str) -> dict[str, Any]:
        text, _offsets = _refang_known_iocs(value.text, refang_replacements)
        if not document.sections:
            return {"text": text}
        for paragraph_index, paragraph in enumerate(document.sections[0].paragraphs, start=1):
            source_label, separator, source_value = paragraph.text.partition(":")
            if (
                not separator
                or source_label.strip().casefold() != label.casefold()
                or source_value.strip() != value.text
            ):
                continue
            anchor = section_paragraph_anchor(0, paragraph_index)
            display_source, spans = project_text(anchor, paragraph.text)
            _display_source, offsets = _refang_known_iocs(paragraph.text, refang_replacements)
            source_start = paragraph.text.index(":") + 1
            while source_start < len(paragraph.text) and paragraph.text[source_start].isspace():
                source_start += 1
            source_end = source_start + len(value.text)
            display_start = offsets[source_start]
            display_end = offsets[source_end]
            text = display_source[display_start:display_end]
            semantic_spans = _clip_semantic_spans(display_source, spans, display_start, display_end)
            return {
                "text": text,
                **({"semantic_spans": semantic_spans} if semantic_spans is not None else {}),
            }
        return {"text": text}

    return {
        "victimology": overview_field(overview.victimology, "Victimologie")
        if overview.victimology is not None
        else None,
        "arsenal": overview_field(overview.arsenal, "Arsenal")
        if overview.arsenal is not None
        else None,
        "main_objective": overview_field(overview.main_objective, "Objectif principal")
        if overview.main_objective is not None
        else None,
    }


def _project_article_format_render_data(
    *,
    document: PublicationDocumentV4,
    publication_v5: PublicationDocumentV5 | None,
    publication_v8: PublicationDocumentV8 | None,
    brief: bool,
    refang_replacements: tuple[tuple[ArtifactType, str, str], ...] = (),
    project_text: Callable[[str, str], tuple[str, list[dict[str, Any]] | None]],
) -> dict[str, Any] | None:
    """Project ArticleFormatV1 with a deterministic V4-V7 fallback."""
    if brief:
        return None
    canonical = publication_v8.article_format if publication_v8 is not None else None
    if canonical is not None:
        overview = canonical.overview
        # V8 stores its policy-selected events. Reading them directly preserves
        # the exact selector result for already persisted publications.
        timeline = canonical.timeline_key_events
        category_values: dict[str, list[tuple[str, str, ArtifactType | None]]] = {
            "ips": [
                (item.value, item.normalized_value, ArtifactType.IP)
                for item in canonical.ioc_categories.ips
            ],
            "urls": [
                (item.value, item.normalized_value, ArtifactType.URL)
                for item in canonical.ioc_categories.urls
            ],
            "domains": [
                (item.value, item.normalized_value, ArtifactType.DOMAIN)
                for item in canonical.ioc_categories.domains
            ],
            "files": [
                (item.value, item.normalized_value, ArtifactType.HASH)
                for item in canonical.ioc_categories.files
                if is_supported_publication_ioc_hash(ArtifactType.HASH, item.normalized_value)
            ],
        }
    else:
        overview = extract_article_overview(document.sections)
        timeline = select_article_timeline_key_events(
            document.timeline,
            publication_v5.document.sources if publication_v5 is not None else (),
        )
        category_candidates: dict[tuple[str, str], tuple[str, str, ArtifactType]] = {}

        def add_legacy_ioc(artifact_type: ArtifactType, value: str, normalized_value: str) -> None:
            category = _article_ioc_category(artifact_type)
            if category is None:
                return
            key = (category, _article_ioc_identity(artifact_type, normalized_value))
            previous = category_candidates.get(key)
            if previous is None or (value.casefold(), value) < (
                previous[0].casefold(),
                previous[0],
            ):
                category_candidates[key] = (value, normalized_value, artifact_type)

        groups = [*document.indicators]
        if publication_v5 is not None:
            groups.extend(publication_v5.original_indicators)
        for group in groups:
            for indicator in group.indicators:
                add_legacy_ioc(
                    indicator.artifact_type,
                    indicator.value,
                    indicator.normalized_value,
                )
        if publication_v5 is not None:
            for detail in publication_v5.ioc_details:
                is_reader_file = (
                    detail.artifact_type
                    in {
                        ArtifactType.FILENAME,
                        ArtifactType.FILEPATH,
                    }
                    and detail.disposition_reason == "unsupported_artifact_type"
                )
                if detail.disposition is PublicationIOCDisposition.EXCLUDED and not is_reader_file:
                    continue
                add_legacy_ioc(
                    detail.artifact_type,
                    detail.value,
                    detail.normalized_value,
                )
        category_values = {"ips": [], "urls": [], "domains": [], "files": []}
        for (category, _identity), (
            value,
            normalized,
            artifact_type,
        ) in category_candidates.items():
            if category == "files" and artifact_type is not ArtifactType.HASH:
                continue
            category_values[category].append((value, normalized, artifact_type))
        for values in category_values.values():
            values.sort(key=lambda item: (item[1].casefold(), item[0].casefold(), item[0]))

    overview_render = _project_article_overview_render_data(
        document=document,
        overview=overview,
        refang_replacements=refang_replacements,
        project_text=project_text,
    )

    source_timeline = (
        publication_v5.document.timeline if publication_v5 is not None else document.timeline
    )
    timeline_date_text_by_event = {
        (entry.event_date, entry.text): entry.date_text
        for entry in source_timeline
        if entry.event_date is not None and entry.date_text is not None
    }
    source_anchor_by_event = {
        (entry.event_date, entry.text): timeline_anchor(index)
        for index, entry in enumerate(source_timeline, start=1)
    }
    timeline_render = []
    for event in timeline:
        display_text, spans = project_text(
            source_anchor_by_event.get((event.event_date, event.text), ""), event.text
        )
        timeline_row: dict[str, Any] = {
            "date_iso": event.event_date.isoformat(),
            "display_date_fr": _display_date(
                timeline_date_text_by_event.get((event.event_date, event.text)),
                event.event_date,
            ),
            "text": display_text,
        }
        if spans is not None:
            timeline_row["semantic_spans"] = spans
        timeline_render.append(timeline_row)
    ioc_render: dict[str, list[dict[str, Any]]] = {
        "ips": [],
        "urls": [],
        "domains": [],
        "files": [],
    }
    category_types = {
        "ips": ArtifactType.IP,
        "urls": ArtifactType.URL,
        "domains": ArtifactType.DOMAIN,
    }
    for category, values in category_values.items():
        for value, normalized_value, category_artifact_type in values:
            resolved_type = category_artifact_type or category_types.get(category)
            display_value = (
                value
                if resolved_type is None
                else _display_article_ioc_value(value, normalized_value, resolved_type)
            )
            if display_value is None:
                continue
            ioc_render[category].append(
                {
                    "value": _breakable_typst_display_text(
                        display_value,
                        interval=8,
                        break_at_technical_separators=True,
                    )
                }
            )
    return {
        "overview": overview_render,
        "timeline_key_events": timeline_render,
        "ioc_categories": ioc_render,
    }


def _statusless_brief_ioc_section(section: dict[str, Any]) -> dict[str, Any]:
    """Keep brief IOC values while removing statuses, citations and provenance."""
    grouped: dict[str, dict[str, dict[str, Any]]] = {}
    for group_key in ("source_indicators", "original_indicators", "candidate_indicators"):
        groups = section.get(group_key, [])
        if not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict):
                continue
            heading = group.get("heading")
            if not isinstance(heading, str) or not heading.strip():
                continue
            rows = group.get("items", [])
            if not isinstance(rows, list):
                continue
            by_value = grouped.setdefault(heading, {})
            for row in rows:
                if not isinstance(row, dict):
                    continue
                value = row.get("value")
                if not isinstance(value, dict) or not isinstance(value.get("text"), str):
                    continue
                identity = value["text"]
                clean: dict[str, Any] = {"value": value}
                if isinstance(row.get("value_spans"), list):
                    clean["value_spans"] = row["value_spans"]
                by_value.setdefault(identity, clean)
    return {
        "type": "ioc",
        "heading": "IOC",
        "source_indicators": [
            {"heading": heading, "items": [items[key] for key in sorted(items, key=str.casefold)]}
            for heading, items in sorted(grouped.items(), key=lambda item: item[0].casefold())
        ],
    }


def _strip_render_provenance(value: Any) -> Any:
    if isinstance(value, list):
        return [_strip_render_provenance(item) for item in value]
    if isinstance(value, dict):
        return {
            key: _strip_render_provenance(item)
            for key, item in value.items()
            if "provenance" not in key.casefold()
            and not key.casefold().endswith("_sha256")
            and key.casefold() not in {"document_label", "document_label_display"}
        }
    return value


def _indicator_values(groups: tuple[Any, ...]) -> dict[str, list[dict[str, Any]]]:
    """Merge display IOC values and deduplicate without changing canonical records."""
    result: dict[str, list[dict[str, Any]]] = {
        key: [] for key in ("ips", "domains", "urls", "emails", "hashes")
    }
    seen: dict[str, set[str]] = {key: set() for key in result}
    for group in groups:
        key = _INDICATOR_KEYS[group.artifact_type]
        for indicator in group.indicators:
            normalized_value = publication_indicator_identity_key(
                indicator.normalized_value, group.artifact_type
            )
            if normalized_value in seen[key]:
                continue
            seen[key].add(normalized_value)
            result[key].append(_breakable_typst_display_text(indicator.value))
    return result


def _valid_publication_url_host(hostname: str) -> bool:
    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        pass
    try:
        ascii_hostname = hostname.rstrip(".").encode("idna").decode("ascii")
    except UnicodeError:
        return False
    if (
        not ascii_hostname
        or len(ascii_hostname) > 253
        or ("." not in ascii_hostname and ascii_hostname.casefold() != "localhost")
    ):
        return False
    labels = ascii_hostname.split(".")
    return all(
        label and len(label) <= 63 and _PUBLICATION_HOST_LABEL.fullmatch(label) is not None
        for label in labels
    )


def _validated_publication_url(value: str) -> str:
    """Validate a publication URL while leaving unknown schemes uninferred."""
    canonical = normalize_publication_indicator_value(value, ArtifactType.URL)
    if any(character.isspace() for character in canonical) or "\\" in canonical:
        raise ValueError("invalid publication URL")
    has_explicit_scheme = "://" in canonical
    parts = urlsplit(canonical if has_explicit_scheme else f"//{canonical}")
    if (
        (has_explicit_scheme and parts.scheme.casefold() not in {"http", "https"})
        or not parts.netloc
        or parts.hostname is None
        or parts.netloc.endswith(":")
        or (not has_explicit_scheme and parts.username is not None)
    ):
        raise ValueError("invalid publication URL")
    port = parts.port
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("invalid publication URL port")
    if not _valid_publication_url_host(parts.hostname):
        raise ValueError("invalid publication URL host")
    return canonical


_DETECTION_REASON_LABELS = {
    PublicationDetectionReason.CORPUS_EMPTY: "corpus de test vide",
    PublicationDetectionReason.EXPLICIT_TEST_REQUIRED: "test explicite requis",
    PublicationDetectionReason.POSITIVES_MISSING: "positifs réels indisponibles",
    PublicationDetectionReason.GOODWARE_MISSING: "corpus bénin vide",
    PublicationDetectionReason.SAMPLE_BYTES_MISSING: "octets d'échantillon indisponibles",
    PublicationDetectionReason.SYNTHETIC_POSITIVES: "positifs uniquement synthétiques",
    PublicationDetectionReason.FALSE_NEGATIVES: "positifs réels non tous détectés",
    PublicationDetectionReason.FALSE_POSITIVES: "faux positifs observés dans le corpus bénin",
    PublicationDetectionReason.EXECUTION_INCOMPLETE: "tests incomplets",
    PublicationDetectionReason.VALIDATED: "positifs réels et corpus bénin testés",
}


def _publication_detection_section(detection: PublicationDetectionV1) -> dict[str, Any]:
    if not detection.validation_status_is_coherent:
        raise ValueError("Published YARA validation status differs from its canonical report")
    if detection.validation_status is PublicationDetectionStatus.VALIDATED:
        banner = "VALIDÉE (positifs réels et corpus bénin testés)"
        reason = None
    else:
        banner = "CANDIDATE — NON VALIDÉE"
        reason = _DETECTION_REASON_LABELS[detection.validation_reason]
    code_lines = detection.source.splitlines()
    if not code_lines:
        code_lines = [""]
    result: dict[str, Any] = {
        "type": "detection",
        "heading": "DÉTECTION",
        "candidate_id": str(detection.candidate_id),
        "version_id": str(detection.version_id),
        "version": f"v{detection.version}",
        "source_sha256": _breakable_typst_display_text(
            detection.source_sha256, break_at_technical_separators=True
        ),
        "validation_status": detection.validation_status.value,
        "validation_banner": banner,
        "validation_reason": reason,
        "rule_validation_status": detection.rule_validation_status.value,
        "positive_real_count": detection.positive_real_count,
        "positive_synthetic_count": detection.positive_synthetic_count,
        "goodware_tested_count": detection.goodware_tested_count,
        "false_positive_count": detection.false_positive_count,
        "engine_version": detection.engine_version,
        "coverage_statement": detection.coverage_statement,
        "limitations": list(detection.limitations),
        "created_date": _display_date(None, detection.created_at.date()),
        "tested_date": (
            _display_date(None, detection.tested_at.date())
            if detection.tested_at is not None
            else None
        ),
        "retrohunt_submitted": detection.retrohunt_submitted,
        "code_lines": [
            _breakable_typst_display_text(
                line,
                interval=48,
                break_at_technical_separators=True,
            )
            for line in code_lines
        ],
    }
    if detection.test_report_observation_id is not None:
        result["test_report_observation_id"] = str(detection.test_report_observation_id)
        result["test_report_sha256"] = _breakable_typst_display_text(
            detection.test_report_sha256 or "", break_at_technical_separators=True
        )
    return result


def publication_content_section_types(
    value: CanonicalPublicationDocument | TypstDraftPreviewDocument,
    *,
    include_brief_chronology: bool = False,
    brief_timeline_policy_version: str | None = None,
) -> tuple[str, ...]:
    """Return the ordered sections projected from canonical publication data."""
    draft_preview = value if isinstance(value, TypstDraftPreviewDocument) else None
    publication_v8 = value if isinstance(value, PublicationDocumentV8) else None
    publication_v7 = (
        publication_v8.base_publication
        if publication_v8 is not None
        else value
        if isinstance(value, PublicationDocumentV7)
        else None
    )
    publication_v6 = (
        publication_v7.base_publication
        if publication_v7 is not None
        else value
        if isinstance(value, PublicationDocumentV6)
        else None
    )
    publication_v5 = (
        publication_v6.base_publication
        if publication_v6 is not None
        else draft_preview.base_publication
        if draft_preview is not None
        else value
    )
    if isinstance(publication_v5, PublicationDocumentV5):
        document = publication_v5.document
    elif isinstance(value, PublicationDocumentV4):
        document = value
    else:
        raise ValueError("Unsupported canonical publication document")

    opinion = (
        publication_v6.analyst_opinion
        if publication_v6 is not None
        else draft_preview.analyst_opinion
        if draft_preview is not None
        else None
    )
    opinion_document = draft_preview is not None or (
        isinstance(value, (PublicationDocumentV6, PublicationDocumentV7, PublicationDocumentV8))
        and opinion is not None
    )
    brief_document = (
        is_brief(value.base_publication)
        if isinstance(value, TypstDraftPreviewDocument)
        else is_brief(value)
    )
    section_types = ["references"]
    timeline_figure = (
        build_publication_timeline_figure(publication_v5)
        if isinstance(publication_v5, PublicationDocumentV5)
        and not (
            draft_preview is not None
            and draft_preview.synthesis is not None
            and draft_preview.synthesis.timeline
        )
        else None
    )
    timeline_entries = document.timeline
    if draft_preview is not None and draft_preview.synthesis is not None:
        timeline_entries = _publication_timeline_from_synthesis(draft_preview.synthesis.timeline)
        has_limitations = bool(draft_preview.synthesis.uncertainties)
    else:
        has_limitations = False
    if opinion_document and not brief_document:
        has_legacy_chronology = bool(timeline_entries) or timeline_figure is not None
    elif brief_document:
        brief_selector = (
            select_publication_timeline_key_events_v3
            if brief_timeline_policy_version in _BRIEF_PUBLICATION_EVENT_POLICIES
            else select_publication_timeline_key_events_v2
        )
        has_month_precision_events = (
            brief_timeline_policy_version == _BRIEF_MONTH_PRECISION_POLICY_VERSION
            and any(
                entry.event_date is None and brief_month_precision_date(entry.date_text) is not None
                for entry in timeline_entries
            )
        )
        has_legacy_chronology = bool(
            brief_selector(timeline_entries, document.sources) or has_month_precision_events
        )
    else:
        has_legacy_chronology = bool(
            select_publication_timeline_key_events_v2(timeline_entries, document.sources)
        )
    # Articles use article_format; opinions and requested BRIEF renders keep
    # this legacy chronology section.
    if has_legacy_chronology and (
        (opinion_document and not brief_document) or (brief_document and include_brief_chronology)
    ):
        section_types.append("chronology")
    section_types.append("synthesis")

    rendered_opinion = publication_v6.rendered_opinion if publication_v6 is not None else None
    attached_figure_ids = {item.asset_id for item in opinion.protocol_figures} if opinion else set()
    body_anchor_names = set(
        publication_renderable_body_anchors(document)
        if draft_preview is not None
        else publication_note_body_anchors(cast(CanonicalPublicationDocument, value))
    )
    has_unanchored_observations = bool(
        opinion is not None
        and any(item.anchor not in body_anchor_names for item in opinion.observations)
    )
    has_renderable_opinion = bool(opinion and opinion.renderable_blocks)
    has_rendered_opinion_content = bool(
        rendered_opinion
        and (
            rendered_opinion.blocks
            or rendered_opinion.unresolved_points
            or any(
                item.asset_id in attached_figure_ids for item in rendered_opinion.protocol_figures
            )
        )
    )
    has_opinion_figures = bool(
        opinion
        and (
            opinion.operator_figures
            or
            any(
                item.asset_id in attached_figure_ids
                and item.compiler_policy_version == PROTOCOL_DIAGRAM_FIGURE_POLICY_VERSION
                for item in opinion.protocol_figures
            )
            or opinion.unresolved_points
        )
    )
    has_approved_observation_chain = bool(
        publication_v6
        and opinion
        and opinion.status is AnalystOpinionStatus.APPROVED
        and opinion.observations
    )
    if has_limitations:
        section_types.append("limitations")
    if (
        has_unanchored_observations
        or has_renderable_opinion
        or has_rendered_opinion_content
        or has_opinion_figures
        or has_approved_observation_chain
        or (draft_preview is not None and opinion is not None)
    ):
        section_types.append("analyst_opinion")
    original_indicator_groups = (
        publication_v5.original_indicators
        if isinstance(publication_v5, PublicationDocumentV5)
        else ()
    )
    draft_iocs = _draft_opinion_iocs(draft_preview) if draft_preview is not None else ()
    ioc_details = (
        publication_v5.ioc_details if isinstance(publication_v5, PublicationDocumentV5) else ()
    )
    has_iocs = (
        any(group.indicators for group in document.indicators)
        or any(group.indicators for group in original_indicator_groups)
        or ioc_details
        or draft_iocs
    )
    has_opinion_provenance = bool(
        opinion
        and (
            opinion.protocol_figures
            or any(block.finding_refs or block.evidence_refs for block in opinion.blocks)
            or any(note.finding_refs or note.evidence_refs for note in opinion.observations)
        )
    )
    if publication_v6 is not None and publication_v6.detection is not None:
        section_types.append("detection")
    if has_iocs and (brief_document or opinion_document):
        section_types.append("ioc")
    if opinion_document and not brief_document and (has_iocs or has_opinion_provenance):
        section_types.append("technical_annex")
    return tuple(section_types)


def _table_cell_typst_spans(value: str) -> list[dict[str, Any]]:
    """Format exact technical table values and add invisible wrap points to long cells."""
    style = "semantic-plain"
    if _TABLE_SHA256.fullmatch(value):
        style = "semantic-table-technical"
    elif (
        value.startswith(("/", "\\"))
        or _TABLE_WINDOWS_PATH.fullmatch(value)
        or _TABLE_WINDOWS_REGISTRY_PATH.match(value)
    ):
        style = "semantic-table-path"
    elif value.startswith(("http://", "https://")) and not any(char.isspace() for char in value):
        style = "semantic-table-ioc"
    elif _TABLE_DOMAIN.fullmatch(value):
        style = "semantic-table-ioc"
    else:
        try:
            ipaddress.ip_address(value)
        except ValueError:
            pass
        else:
            style = "semantic-table-ioc"
    return [
        {
            "style": style,
            **_breakable_typst_display_text(
                value,
                interval=_TABLE_TYPOGRAPHIC_BREAK_INTERVAL,
                break_at_technical_separators=True,
            ),
        }
    ]


def _table_cell_render_spans(
    value: str,
    semantic_cell_spans: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    if semantic_cell_spans is None:
        return _table_cell_typst_spans(value)
    return [
        {
            "style": _TABLE_SEMANTIC_STYLE_BY_STYLE.get(span["style"], span["style"]),
            **_breakable_typst_display_text(
                span["text"],
                interval=_TABLE_TYPOGRAPHIC_BREAK_INTERVAL,
                break_at_technical_separators=True,
            ),
        }
        for span in semantic_cell_spans
    ]


@dataclass(frozen=True, slots=True)
class TypstMediaRef:
    asset_id: UUID
    expected_kind: MediaAssetKind
    expected_mime_type: str
    expected_sha256: str | None
    expected_byte_size: int | None
    media_path: str


class NoteContentBlockRenderError(ValueError):
    """A typed refusal to render one note content block from canonical state."""

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(f"{code}: {message}" if message else code)


@dataclass(frozen=True, slots=True)
class NoteBlockRenderContext:
    """Canonical facts a note content block needs beyond the rendered document.

    A ``canonical_code`` excerpt is sliced from its observation blob and an
    ``ioc_table`` row comes from the canonical observation identity; neither is
    present in the publication document, so the renderer receives exactly the
    facts its blocks cite.  ``element_facts`` lets a draft preview resolve the
    pinned V9/V10 element anchors even though it renders the V5 body.
    """

    observations: tuple[EvidenceObservation, ...] = ()
    blobs: Mapping[UUID, bytes] = field(default_factory=dict)
    element_facts: tuple[NoteArticleElementFactV1, ...] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "observations", tuple(self.observations))
        object.__setattr__(self, "blobs", dict(self.blobs))
        if self.element_facts is not None:
            object.__setattr__(self, "element_facts", tuple(self.element_facts))


@dataclass(frozen=True, slots=True)
class TypstRenderSource:
    source_bytes: bytes
    source_sha256: str
    render_data_bytes: bytes
    render_data_sha256: str
    media_refs: tuple[TypstMediaRef, ...]
    entrypoint_relative_path: str = "RENDERER/publication.typ"
    render_data_relative_path: str = "RENDERER/render-data.json"
    mapping_targets: tuple[dict[str, Any], ...] = ()
    mapping_unmapped: tuple[dict[str, Any], ...] = ()
    media_refang_iocs: tuple[tuple[ArtifactType, str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class TypstPublicationModelV2:
    title: str
    content_sections: list[dict[str, Any]]
    media_refs: tuple[TypstMediaRef, ...]
    article_format: dict[str, Any] | None = None
    article_overview: dict[str, Any] | None = None
    draft_watermark: str | None = None
    media_refang_iocs: tuple[tuple[ArtifactType, str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class TypstDraftPreviewDocument:
    """Ephemeral V5 plus draft opinion projection; it is never a canonical V6.

    ``publication_v9`` carries the pinned V9/V10 envelope of the exact same V5
    body so the preview resolves ``after_paragraph`` placements like the
    publication instead of refusing them.  It never replaces the projected V5
    body; it only supplies the resolved anchors and article format.
    """

    base_publication: PublicationDocumentV5
    analyst_opinion: AnalystOpinionV1
    synthesis: ProductionSynthesisV1 | None = None
    infrastructure_graph: InvestigationGraph | None = None
    findings: tuple[InvestigationFinding, ...] = ()
    evidence_observations: tuple[EvidenceObservation, ...] = ()
    base_publication_body_sha256: str | None = None
    base_publication_artifact: ProductionArtifact | None = None
    title_proof: TitleCorrectionProof | None = None
    publication_v9: PublicationDocumentV9 | PublicationDocumentV10 | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self.base_publication, name)

    def __post_init__(self) -> None:
        object.__setattr__(self, "findings", tuple(self.findings))
        object.__setattr__(self, "evidence_observations", tuple(self.evidence_observations))
        if any(not isinstance(item, InvestigationFinding) for item in self.findings):
            raise ValueError("Draft preview findings have an invalid type")
        if any(not isinstance(item, EvidenceObservation) for item in self.evidence_observations):
            raise ValueError("Draft preview observations have an invalid type")
        if self.analyst_opinion.status is not AnalystOpinionStatus.DRAFT:
            raise ValueError("Only draft opinions can use the draft preview projection")
        if any(
            item.investigation_id != self.analyst_opinion.investigation_id for item in self.findings
        ) or any(
            item.investigation_id != self.analyst_opinion.investigation_id
            for item in self.evidence_observations
        ):
            raise ValueError("Draft preview evidence belongs to another investigation")
        if self.synthesis is not None and (
            self.synthesis.subject_id != self.base_publication.subject_id
            or not publication_title_matches_synthesis(
                self.base_publication_artifact,
                self.base_publication,
                self.synthesis,
                title_proof=self.title_proof,
            )
            or self.synthesis.publication_language != self.base_publication.publication_language
        ):
            raise ValueError("Draft preview synthesis does not match the pinned publication")
        expected_body_sha256 = (
            self.base_publication_body_sha256 or self.analyst_opinion.base_publication_sha256
        )
        if self.infrastructure_graph is not None and (
            self.infrastructure_graph.investigation_id != self.analyst_opinion.investigation_id
            or self.infrastructure_graph.publication_sha256 != expected_body_sha256
        ):
            raise ValueError("Draft preview infrastructure graph is not pinned to its V5 opinion")
        if publication_document_v5_sha256(self.base_publication) != expected_body_sha256:
            raise ValueError("Draft opinion does not identify this exact V5 publication")
        if self.publication_v9 is not None:
            envelope_body = publication_document_article_v5_body(self.publication_v9)
            if envelope_body is None or publication_document_v5_sha256(
                envelope_body
            ) != publication_document_v5_sha256(self.base_publication):
                raise ValueError("Draft preview V9 base does not wrap the projected V5 body")
            anchors = publication_note_body_anchors(self.publication_v9)
        else:
            anchors = publication_renderable_body_anchors(self.base_publication.document)
        if any(
            item.anchor not in anchors or not item.anchor.startswith(("lead:", "section:"))
            for item in self.analyst_opinion.observations
        ):
            raise ValueError("Draft opinion observation anchor is stale or unsupported")


@dataclass(frozen=True, slots=True)
class _DraftIOC:
    artifact_type: ArtifactType
    value: str
    normalized_value: str
    status: str
    context: str
    finding_refs: tuple[UUID, ...]
    observation_refs: tuple[UUID, ...]
    qualification: str


_SUBJECT_REF_SCOPE_PREFIX = "Subject reference: "
_SAMPLE_HASH_PATTERN = re.compile(r"^(?:[0-9a-f]{32}|[0-9a-f]{40}|[0-9a-f]{64})$", re.IGNORECASE)
_DEFANGED_URL_PATTERN = re.compile(r"\bhxxps?://[^\s\"'<>]+", re.IGNORECASE)
_DEFANGED_IP_PATTERN = re.compile(r"(?<!\d)\d{1,3}(?:(?:\[\.\]|\.)\d{1,3}){3}(?!\d)")
_DEFANGED_DOMAIN_PATTERN = re.compile(
    r"(?<![\w.-])[A-Za-z0-9-]+(?:(?:\[\.\]|\.)[A-Za-z0-9-]+)+(?![\w.-])"
)
_OPINION_TECHNICAL_TOKEN = re.compile(
    r"(?<![0-9a-f])(?:[0-9a-f]{64}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
    r"[0-9a-f]{4}-[0-9a-f]{12})(?![0-9a-f])",
    re.IGNORECASE,
)
_OPINION_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_OPINION_FENCED_CODE_OPEN = re.compile(
    r"(?m)^[ \t]*```(?:[A-Za-z][A-Za-z0-9_+#.-]{0,23})?[ \t]*\r?\n"
)
_OPINION_FENCED_CODE_CLOSE = re.compile(r"(?m)^[ \t]*```[ \t]*(?:\r?\n|$)")
_PIPE_TABLE_SEPARATOR_CELL = re.compile(r":?-{3,}:?")
_PIPE_TABLE_SHA256 = re.compile(r"(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])", re.IGNORECASE)


def _opinion_text_spans(
    value: str,
    *,
    parse_fenced_code: bool = False,
    known_iocs: tuple[tuple[ArtifactType, str, str], ...] = (),
) -> list[dict[str, Any]]:
    """Project opinion literals and balanced fenced code for inert Typst rendering."""
    spans: list[dict[str, Any]] = []

    def add_plain_text(plain_text: str) -> None:
        display_text, _offsets = _refang_known_iocs(plain_text, known_iocs)
        cursor = 0

        def append_plain(value: str) -> None:
            breakable = _breakable_typst_display_text(
                value,
                interval=24,
                break_at_technical_separators=True,
            )
            spans.append(
                {**breakable, "technical": False}
                if breakable.get("break_chunks")
                else {"text": value, "technical": False}
            )

        for match in _OPINION_TECHNICAL_TOKEN.finditer(display_text):
            if match.start() > cursor:
                append_plain(display_text[cursor : match.start()])
            spans.append(
                {
                    **_breakable_typst_display_text(
                        match.group(0), interval=8, break_at_technical_separators=True
                    ),
                    "technical": True,
                }
            )
            cursor = match.end()
        if cursor < len(display_text):
            append_plain(display_text[cursor:])

    def add_inline_and_plain_text(plain_text: str) -> None:
        cursor = 0
        for match in _OPINION_INLINE_CODE.finditer(plain_text):
            add_plain_text(plain_text[cursor : match.start()])
            display_code, _offsets = _refang_known_iocs(match.group(1), known_iocs)
            spans.append(
                {
                    **_breakable_typst_display_text(
                        display_code, interval=8, break_at_technical_separators=True
                    ),
                    "technical": True,
                }
            )
            cursor = match.end()
        add_plain_text(plain_text[cursor:])

    if not parse_fenced_code:
        add_inline_and_plain_text(value)
    else:
        cursor = 0
        while cursor < len(value):
            opening = _OPINION_FENCED_CODE_OPEN.search(value, cursor)
            if opening is None:
                add_inline_and_plain_text(value[cursor:])
                break

            closing = _OPINION_FENCED_CODE_CLOSE.search(value, opening.end())
            add_inline_and_plain_text(value[cursor : opening.start()])
            if closing is None:
                # An unclosed fence and its contents remain ordinary, unparsed text.
                spans.append({"text": value[opening.start() :], "technical": False})
                cursor = len(value)
                break

            code_text = value[opening.end() : closing.start()]
            code_lines = code_text.split("\n")
            spans.append(
                {
                    **_breakable_typst_display_text(
                        code_text, interval=8, break_at_technical_separators=True
                    ),
                    "technical": True,
                    "code_block": True,
                    "code_lines": [
                        _breakable_typst_display_text(
                            line, interval=8, break_at_technical_separators=True
                        )
                        for line in code_lines
                    ],
                }
            )
            cursor = closing.end()

    if not spans:
        spans.append({"text": "", "technical": False})
    return spans


def _pipe_table_cell(text: str) -> dict[str, Any] | None:
    """Project a strict inline-code subset without turning cell data into markup."""
    pieces = text.split("`")
    if len(pieces) % 2 == 0:
        return None
    segments: list[dict[str, Any]] = []
    for index, piece in enumerate(pieces):
        is_code = index % 2 == 1
        if is_code and not piece:
            return None
        if piece:
            segments.append(
                {
                    "text": piece,
                    "code": is_code,
                    "display": _breakable_typst_display_text(
                        piece,
                        interval=12,
                        break_at_technical_separators=True,
                    ),
                }
            )
    return {"segments": segments, "text": text}


def _opinion_pipe_table(value: str) -> dict[str, Any] | None:
    """Parse a bounded GitHub-style pipe table; malformed input stays plain text."""
    original_lines = value.splitlines(keepends=True)
    lines = [line.removesuffix("\n").removesuffix("\r") for line in original_lines]
    runs: list[tuple[int, int]] = []
    run_start: int | None = None
    for index, line in enumerate(lines):
        is_pipe_line = line.startswith("|") and line.endswith("|")
        if is_pipe_line and run_start is None:
            run_start = index
        elif not is_pipe_line and run_start is not None:
            runs.append((run_start, index))
            run_start = None
    if run_start is not None:
        runs.append((run_start, len(lines)))
    if len(runs) != 1:
        return None
    start, end = runs[0]
    table_lines = lines[start:end]
    if len(table_lines) < 2:
        return None

    rows = [[cell.strip() for cell in line[1:-1].split("|")] for line in table_lines]
    column_count = len(rows[0])
    if not 1 <= column_count <= 8 or any(len(row) != column_count for row in rows):
        return None
    if len(rows) - 2 > 200:
        return None

    alignment: list[str] = []
    for cell in rows[1]:
        if not _PIPE_TABLE_SEPARATOR_CELL.fullmatch(cell):
            return None
        has_left = cell.startswith(":")
        has_right = cell.endswith(":")
        alignment.append("center" if has_left and has_right else "right" if has_right else "left")

    projected_rows: list[list[dict[str, Any]]] = []
    for row in (rows[0], *rows[2:]):
        projected_row = [_pipe_table_cell(cell) for cell in row]
        if any(cell is None for cell in projected_row):
            return None
        projected_rows.append([cell for cell in projected_row if cell is not None])

    hash_columns = {
        column_index
        for column_index in range(column_count)
        if any(_PIPE_TABLE_SHA256.search(row[column_index]) for row in rows)
    }
    has_sha256 = bool(hash_columns)
    column_weights = [
        5.0
        if index in hash_columns
        else max(0.75, min(3.0, max(len(row[index]) for row in rows) / 15))
        for index in range(column_count)
    ]
    return {
        "column_count": column_count,
        "column_weights": column_weights,
        "alignment": alignment,
        "header": projected_rows[0],
        "rows": projected_rows[1:],
        "wide": column_count >= 4 or has_sha256,
        "prefix": "".join(original_lines[:start]),
        "suffix": "".join(original_lines[end:]),
    }


_NOTE_ELEMENT_KIND_LABELS: dict[str, str] = {
    "table": "Tableau",
    "chart": "Graphique",
    "diagram": "Schéma",
    "figure": "Figure",
}
_NOTE_IOC_COLUMNS = ("Observation", "Type", "Valeur", "Source", "Observé le", "Empreinte")
# The observed-at column holds an ISO timestamp; at 1.1fr its longest line
# overflowed into the fingerprint column.  Keep enough width for the date to
# wrap inside its own cell (avis and bulletin share this layout).
_NOTE_IOC_COLUMN_WEIGHTS = (1.6, 0.9, 1.8, 1.2, 2.2, 2.6)


def _note_display_part(text: str, *, technical: bool) -> dict[str, Any]:
    """One deterministic provenance segment; technical values stay exact."""
    return {
        "text": text,
        "technical": technical,
        "display": (
            _breakable_typst_display_text(text, interval=8, break_at_technical_separators=True)
            if technical
            else {"text": text}
        ),
    }


def _note_cell(value: str, *, technical: bool) -> dict[str, Any]:
    return {
        "segments": [
            {
                "text": value,
                "code": technical,
                "display": _breakable_typst_display_text(
                    value, interval=12, break_at_technical_separators=True
                ),
            }
        ],
        "text": value,
    }


def _note_ioc_pipe_table(block: ResolvedIocTableBlockV1) -> dict[str, Any]:
    """Build the existing opinion pipe-table from canonical observation identities."""
    return {
        "column_count": len(_NOTE_IOC_COLUMNS),
        "column_weights": list(_NOTE_IOC_COLUMN_WEIGHTS),
        "alignment": ["left"] * len(_NOTE_IOC_COLUMNS),
        "header": [_note_cell(label, technical=False) for label in _NOTE_IOC_COLUMNS],
        "rows": [
            [
                _note_cell(str(row.observation_id), technical=True),
                _note_cell(row.object_type, technical=False),
                _note_cell(row.object_id, technical=True),
                _note_cell(row.source, technical=True),
                _note_cell(row.observed_at, technical=False),
                _note_cell(row.blob_sha256, technical=True),
            ]
            for row in block.rows
        ],
    }


def _short_ioc_source_label(source: str) -> str:
    labels = {
        "native_analysis": "Analyse native",
        "urlhaus": "URLhaus",
        "virustotal": "VirusTotal",
    }
    label = labels.get(source.casefold())
    if label is None:
        label = source.replace("_", " ").replace(".", " ").strip().title()
    return label if len(label) <= 28 else label[:25].rstrip() + "…"


def _technical_ioc_annex(
    content_sections: list[dict[str, Any]], *, first_reference: int = 1
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Project exact note IOC rows into a numbered, end-of-document annex.

    The canonical row remains in the render data and the reference table is a
    separate presentation view. This keeps the source observation, exact IOC,
    timestamp and evidence fingerprint available without squeezing them into
    the anchored note table.
    """
    next_reference = first_reference
    annex_rows: list[dict[str, Any]] = []

    def visit(value: Any) -> Any:
        nonlocal next_reference
        if isinstance(value, list):
            return [visit(item) for item in value]
        if not isinstance(value, dict):
            return value

        projected = {key: visit(item) for key, item in value.items()}
        if value.get("block_type") != "ioc_table":
            return projected

        pipe_table = value.get("pipe_table")
        rows = pipe_table.get("rows") if isinstance(pipe_table, dict) else None
        if not isinstance(rows, list):
            raise TemplateBundleInvalidError("IOC note table is missing its canonical rows")

        reference_rows: list[list[dict[str, Any]]] = []
        for row in rows:
            if (
                not isinstance(row, list)
                or len(row) != 6
                or any(
                    not isinstance(cell, dict) or not isinstance(cell.get("text"), str)
                    for cell in row
                )
            ):
                raise TemplateBundleInvalidError("IOC note table has an invalid canonical row")
            observation_id, object_type, object_id, source, observed_at, fingerprint = (
                cell["text"] for cell in row
            )
            reference = f"[{next_reference}]"
            reference_rows.append(
                [
                    _note_cell(reference, technical=False),
                    _note_cell(object_type, technical=False),
                    _note_cell(_short_ioc_source_label(source), technical=False),
                ]
            )
            annex_rows.append(
                {
                    "reference": reference,
                    "object_type": object_type,
                    "object_id": object_id,
                    "object_id_display": _breakable_typst_display_text(
                        object_id, interval=32, break_at_technical_separators=True
                    ),
                    "observation_id": observation_id,
                    "observation_id_display": _breakable_typst_display_text(
                        observation_id, interval=18, break_at_technical_separators=True
                    ),
                    "source": source,
                    "observed_at": observed_at,
                    "fingerprint": fingerprint,
                    "fingerprint_display": _breakable_typst_display_text(
                        fingerprint, interval=32, break_at_technical_separators=True
                    ),
                }
            )
            next_reference += 1

        projected["display_mode"] = "technical-annex-v1"
        projected["reference_range"] = (
            f"[{next_reference - len(reference_rows)}]\u2013[{next_reference - 1}]"
        )
        projected["reference_table"] = {
            "column_count": 3,
            "column_weights": [0.7, 1.0, 1.5],
            "alignment": ["left", "left", "left"],
            "header": [
                _note_cell("Réf.", technical=False),
                _note_cell("Type", technical=False),
                _note_cell("Source", technical=False),
            ],
            "rows": reference_rows,
        }
        return projected

    projected_sections = visit(content_sections)
    return projected_sections, annex_rows


def _note_block_render_data(block: Any) -> dict[str, Any]:
    """Project one resolved block; captions stay deterministic (no human prose)."""
    if isinstance(block, ResolvedArticleElementBlockV1):
        return {
            "block_type": "article_element",
            "kind": block.kind.value,
            "kind_label": _NOTE_ELEMENT_KIND_LABELS[block.kind.value],
            "element_key": block.element_key,
            "element_sha256": block.element_sha256,
            "anchor": block.anchor,
            "element_text": block.title or block.caption,
            "provenance": [
                _note_display_part("Référence d'article — ", technical=False),
                _note_display_part(_NOTE_ELEMENT_KIND_LABELS[block.kind.value], technical=False),
                _note_display_part(" — empreinte ", technical=False),
                _note_display_part(block.element_sha256, technical=True),
                _note_display_part(" — ancre ", technical=False),
                _note_display_part(block.anchor, technical=True),
            ],
        }
    if isinstance(block, ResolvedCanonicalCodeBlockV1):
        return {
            "block_type": "canonical_code",
            "language": block.language,
            "excerpt": block.excerpt,
            "code_lines": [
                _breakable_typst_display_text(line, interval=8, break_at_technical_separators=True)
                for line in block.excerpt.split("\n")
            ],
            "provenance": [
                _note_display_part("Observation ", technical=False),
                _note_display_part(block.observation_source, technical=True),
                _note_display_part(" — ", technical=False),
                _note_display_part(block.observation_object_type, technical=True),
                _note_display_part(" ", technical=False),
                _note_display_part(block.observation_object_id, technical=True),
                _note_display_part(" — blob SHA-256 ", technical=False),
                _note_display_part(block.blob_sha256, technical=True),
                _note_display_part(" — octets ", technical=False),
                _note_display_part(
                    f"{block.offset}-{block.offset + block.length}", technical=False
                ),
                _note_display_part(" — extrait SHA-256 ", technical=False),
                _note_display_part(block.excerpt_sha256, technical=True),
            ],
        }
    if isinstance(block, ResolvedIocTableBlockV1):
        return {
            "block_type": "ioc_table",
            "title": block.title,
            "pipe_table": _note_ioc_pipe_table(block),
            "provenance": [
                _note_display_part("Observations canoniques de cette enquête : ", technical=False),
                _note_display_part(str(len(block.rows)), technical=False),
                _note_display_part(
                    " — lignes construites par identité d'observation, empreintes vérifiées.",
                    technical=False,
                ),
            ],
        }
    if isinstance(block, ResolvedProtocolFigureBlockV1):
        return {
            "block_type": "protocol_figure",
            "kind": block.kind.value,
            "kind_label": _PROTOCOL_FIGURE_TITLES[block.kind.value],
            "asset_sha256": block.asset_sha256,
            "caption": block.caption,
            "provenance": [
                _note_display_part(
                    "Figure de protocole rendue en annexe — empreinte ", technical=False
                ),
                _note_display_part(block.asset_sha256, technical=True),
            ],
        }
    raise NoteContentBlockRenderError(
        "invalid_note_content_block", "The note content block type is unsupported"
    )


def _note_content_blocks_render_data(
    *,
    opinion: AnalystOpinionV1,
    base_document: CanonicalPublicationDocument,
    observations: Sequence[EvidenceObservation],
    blobs: Mapping[UUID, bytes],
    element_facts: tuple[NoteArticleElementFactV1, ...] | None,
) -> dict[UUID, list[dict[str, Any]]]:
    """Resolve every note block through the single B5a validator, then project it.

    A stale or foreign reference refuses the whole render before compilation;
    there is no partial or silent rendering of note blocks.
    """
    observation_facts = {
        observation.id: NoteObservationFactV1(
            observation_id=observation.id,
            blob_sha256=observation.sha256,
            object_type=observation.object_type,
            object_id=observation.object_id,
            source=observation.source,
            observed_at=observation.observed_at,
            in_investigation=observation.investigation_id == opinion.investigation_id,
            advisory=is_advisory_observation(observation),
        )
        for observation in observations
    }
    facts = (
        element_facts if element_facts is not None else note_article_element_facts(base_document)
    )
    rendered: dict[UUID, list[dict[str, Any]]] = {}
    for note in opinion.observations:
        if not note.content_blocks:
            continue
        context = NoteContentBlockContextV1(
            investigation_id=opinion.investigation_id,
            anchor=note.anchor,
            elements=facts,
            observations=observation_facts,
            blobs=blobs,
            protocol_figures=opinion.protocol_figures,
        )
        try:
            resolved = validate_note_content_blocks(note.content_blocks, context)
        except NoteProposalError as exc:
            raise NoteContentBlockRenderError(exc.code.value, str(exc)) from exc
        rendered[note.id] = [_note_block_render_data(block) for block in resolved]
    return rendered


def _finalize_note_block_references(
    notes: Sequence[dict[str, Any]],
    *,
    element_blocks: Mapping[tuple[str, str], Mapping[str, Any]],
    protocol_figures: Sequence[Mapping[str, Any]],
) -> None:
    """Attach the article placement number/label once figure numbering is known."""
    protocol_by_key = {str(item.get("key")): item for item in protocol_figures}
    for note in notes:
        for block in note.get("blocks", ()):
            block_type = block.get("block_type")
            if block_type == "article_element":
                element = element_blocks.get((block["kind"], block["element_key"]))
                if element is None:
                    raise NoteContentBlockRenderError(
                        "note_block_ref_stale",
                        "The referenced article element is not rendered in the article body",
                    )
                element_text = block.get("element_text")
                if block["kind"] == "table":
                    block["reference_label"] = "Tableau" + (
                        f" — {element_text}" if element_text else ""
                    )
                    continue
                figure_number = element.get("figure_number")
                if not isinstance(figure_number, int):
                    raise NoteContentBlockRenderError(
                        "note_block_ref_stale",
                        "The referenced article element carries no rendered figure number",
                    )
                block["reference_label"] = f"Figure {figure_number}" + (
                    f" — {element_text}" if element_text else ""
                )
            elif block_type == "protocol_figure":
                figure = protocol_by_key.get(f"protocol-{block['kind']}")
                figure_number = figure.get("figure_number") if figure is not None else None
                if not isinstance(figure_number, int):
                    raise NoteContentBlockRenderError(
                        "note_block_ref_stale",
                        "The referenced protocol figure is not rendered in the opinion annex",
                    )
                block["reference_label"] = (
                    f"Figure {figure_number} — {block['kind_label']}, en annexe"
                )


def _bounded_ioc_context(value: str, limit: int = 320) -> str:
    cleaned = re.sub(r"^\[UNTRUSTED ARTICLE OR TOOL DATA\]\s*", "", value.strip())
    cleaned = re.sub(r"\s*\[END UNTRUSTED DATA\]\s*$", "", cleaned)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) <= limit:
        return cleaned
    prefix = cleaned[: limit - 1].rsplit(" ", 1)[0]
    return (prefix or cleaned[: limit - 1]).rstrip(" ,;:") + "…"


def _supported_subject_hashes(
    finding: InvestigationFinding,
    observations_by_id: Mapping[UUID, EvidenceObservation],
) -> tuple[str, ...]:
    first_line = finding.scope.partition("\n")[0]
    subject_ref = (
        first_line[len(_SUBJECT_REF_SCOPE_PREFIX) :].strip()
        if first_line.startswith(_SUBJECT_REF_SCOPE_PREFIX)
        else ""
    )
    cited = [observations_by_id.get(reference) for reference in finding.observation_refs]
    if not cited or any(item is None for item in cited):
        return ()
    persisted = [item for item in cited if item is not None]
    cited_file_hashes = {
        item.object_id.casefold()
        for item in persisted
        if item.object_type in {"file", "sample_sha256"}
        and _SAMPLE_HASH_PATTERN.fullmatch(item.object_id)
    }
    if subject_ref:
        normalized_subject_ref = subject_ref.casefold()
        if normalized_subject_ref not in cited_file_hashes:
            return ()
    else:
        # Older findings may carry the subject only on one persisted file
        # observation; refuse to choose when those observations disagree.
        if len(cited_file_hashes) != 1:
            return ()
        normalized_subject_ref = next(iter(cited_file_hashes))

    # A composite finding can cite multiple decoded files. Include another
    # subject only when its hash is present in the statement AND matches a
    # persisted file identity among the finding's observation refs. The prose
    # can therefore select evidence-backed subjects but cannot create an IOC.
    statement_hashes = {
        match.group(0).casefold()
        for match in re.finditer(
            r"(?<![0-9a-f])(?:[0-9a-f]{32}|[0-9a-f]{40}|[0-9a-f]{64})(?![0-9a-f])",
            finding.statement,
            re.IGNORECASE,
        )
    }
    related_subjects = cited_file_hashes.intersection(statement_hashes)
    return tuple(sorted({normalized_subject_ref, *related_subjects}))


def _defanged_note_indicators(text: str) -> tuple[tuple[ArtifactType, str, str], ...]:
    candidates: list[tuple[int, int, ArtifactType, str]] = []
    occupied: list[tuple[int, int]] = []
    for pattern, artifact_type in (
        (_DEFANGED_URL_PATTERN, ArtifactType.URL),
        (_DEFANGED_IP_PATTERN, ArtifactType.IP),
        (_DEFANGED_DOMAIN_PATTERN, ArtifactType.DOMAIN),
    ):
        for match in pattern.finditer(text):
            if any(match.start() < end and match.end() > start for start, end in occupied):
                continue
            raw = match.group(0).rstrip(".,;:)]}")
            if "[.]" not in raw and "hxxp" not in raw.casefold():
                continue
            candidates.append((match.start(), match.end(), artifact_type, raw))
            occupied.append((match.start(), match.end()))

    projected: dict[tuple[ArtifactType, str], tuple[ArtifactType, str, str]] = {}
    for _start, _end, artifact_type, raw in candidates:
        refanged = raw.replace("hxxps://", "https://").replace("hxxp://", "http://")
        refanged = refanged.replace("[.]", ".").replace("(.)", ".").replace("[:]", ":")
        try:
            normalized = normalize_indicator_value(refanged, artifact_type)
            display = display_indicator_value(normalized, artifact_type, defanged=True)
        except ValueError:
            continue
        projected[(artifact_type, normalized.casefold())] = (artifact_type, display, normalized)
    return tuple(
        projected[key] for key in sorted(projected, key=lambda item: (item[0].value, item[1]))
    )


def _draft_opinion_iocs(value: TypstDraftPreviewDocument) -> tuple[_DraftIOC, ...]:
    opinion = value.analyst_opinion
    observations_by_id = {
        item.id: item
        for item in value.evidence_observations
        if item.investigation_id == opinion.investigation_id
    }
    projected: dict[tuple[ArtifactType, str, str], _DraftIOC] = {}

    for finding in value.findings:
        if (
            finding.kind is not FindingKind.NEW_SAMPLE
            or finding.novelty is not NoveltyClass.NEW_TO_ARTICLE
            or not finding.observation_refs
            or any(reference not in observations_by_id for reference in finding.observation_refs)
        ):
            continue
        subject_hashes = _supported_subject_hashes(finding, observations_by_id)
        if not subject_hashes:
            continue
        if finding.assessment is FindingAssessment.REFUTED:
            continue
        if finding.assessment is FindingAssessment.SUPPORTED:
            status = "originals"
        else:
            status = "candidates"
        qualification = _draft_finding_ioc_qualification(finding)
        for subject_hash in subject_hashes:
            item = _DraftIOC(
                artifact_type=ArtifactType.HASH,
                value=subject_hash,
                normalized_value=subject_hash,
                status=status,
                context=_bounded_ioc_context(finding.statement),
                finding_refs=(finding.id,),
                observation_refs=finding.observation_refs,
                qualification=qualification,
            )
            projected[(item.artifact_type, item.normalized_value.casefold(), status)] = item

    valid_anchors = publication_document_text_anchors(
        value.base_publication.document,
        references=value.base_publication.references,
    )
    for note in opinion.observations:
        if (
            note.anchor not in valid_anchors
            or not note.evidence_refs
            or any(reference not in observations_by_id for reference in note.evidence_refs)
            or note.relation is AnalystObservationRelation.REFUTES
        ):
            continue
        status = (
            "originals"
            if note.state is AnalystObservationState.OBSERVED
            and note.relation is AnalystObservationRelation.CONFIRMS
            else "candidates"
        )
        for artifact_type, display_value, normalized_value in _defanged_note_indicators(note.text):
            item = _DraftIOC(
                artifact_type=artifact_type,
                value=display_value,
                normalized_value=normalized_value,
                status=status,
                context=_bounded_ioc_context(note.text),
                finding_refs=note.finding_refs,
                observation_refs=note.evidence_refs,
                qualification=(
                    "Indicateur observé dans une note ancrée et confirmée."
                    if status == "originals"
                    else "Candidat non confirmé extrait d'une note ancrée."
                ),
            )
            key = (artifact_type, normalized_value.casefold(), status)
            previous = projected.get(key)
            if previous is not None:
                item = _DraftIOC(
                    artifact_type=item.artifact_type,
                    value=item.value,
                    normalized_value=item.normalized_value,
                    status=item.status,
                    context=" / ".join(dict.fromkeys((previous.context, item.context))),
                    finding_refs=tuple(dict.fromkeys(previous.finding_refs + item.finding_refs)),
                    observation_refs=tuple(
                        dict.fromkeys(previous.observation_refs + item.observation_refs)
                    ),
                    qualification=previous.qualification,
                )
            projected[key] = item
    return tuple(
        projected[key]
        for key in sorted(projected, key=lambda item: (item[0].value, item[1], item[2]))
    )


@dataclass(frozen=True, slots=True)
class TemplateFile:
    relative_path: str
    content: bytes


@dataclass(frozen=True, slots=True)
class TypstTemplateBundle:
    template_version: str
    sha256: str
    files: tuple[TemplateFile, ...]


class TypstRenderer:
    """Build deterministic data and return the fixed production entrypoint."""

    def render(
        self,
        document: CanonicalPublicationDocument | TypstDraftPreviewDocument,
        template_bundle: TypstTemplateBundle,
        *,
        document_label: str | None = None,
        target_artifact_identities: Mapping[str, Mapping[str, Any]] | None = None,
        infrastructure_graph_media_ref: TypstMediaRef | None = None,
        brief_timeline_policy_version: str | None = None,
        note_block_context: NoteBlockRenderContext | None = None,
    ) -> TypstRenderSource:
        return self._render_with_data(
            document,
            template_bundle,
            document_label=document_label,
            target_artifact_identities=target_artifact_identities,
            infrastructure_graph_media_ref=infrastructure_graph_media_ref,
            brief_timeline_policy_version=brief_timeline_policy_version,
            note_block_context=note_block_context,
        )[0]

    def build_draft_preview_inputs(
        self,
        document: TypstDraftPreviewDocument,
        template_bundle: TypstTemplateBundle,
        *,
        document_label: str,
        note_block_context: NoteBlockRenderContext | None = None,
    ) -> tuple[PublicationDocumentV5, dict[str, Any]]:
        """Return the canonical base document and Typst render data without compiling."""
        _render_source, render_data = self._render_with_data(
            document,
            template_bundle,
            document_label=document_label,
            note_block_context=note_block_context,
        )
        return document.base_publication, render_data

    def _render_with_data(
        self,
        document: CanonicalPublicationDocument | TypstDraftPreviewDocument,
        template_bundle: TypstTemplateBundle,
        *,
        document_label: str | None = None,
        target_artifact_identities: Mapping[str, Mapping[str, Any]] | None = None,
        infrastructure_graph_media_ref: TypstMediaRef | None = None,
        brief_timeline_policy_version: str | None = None,
        note_block_context: NoteBlockRenderContext | None = None,
    ) -> tuple[TypstRenderSource, dict[str, Any]]:
        """Project a publication using its exact service-supplied nature and identity label."""
        if not isinstance(document_label, str) or not document_label.strip():
            raise TemplateBundleInvalidError("Publication render requires document_label")
        entrypoint = next(
            (
                file
                for file in template_bundle.files
                if file.relative_path == "RENDERER/publication.typ"
            ),
            None,
        )
        if entrypoint is None:
            raise TemplateBundleInvalidError(
                "Typst renderer manifest does not include RENDERER/publication.typ"
            )
        source_bytes = entrypoint.content
        model = project_publication_to_typst_model(
            document,
            infrastructure_graph_media_ref=infrastructure_graph_media_ref,
            include_brief_chronology=(
                is_brief(document.base_publication)
                if isinstance(document, TypstDraftPreviewDocument)
                else is_brief(document)
            ),
            brief_timeline_policy_version=brief_timeline_policy_version,
            note_block_context=note_block_context,
        )
        target_descriptors: tuple[dict[str, Any], ...] = ()
        unmapped: tuple[dict[str, Any], ...] = ()
        article_title_target_id: str | None = None
        if target_artifact_identities is not None:
            target_descriptors, unmapped, article_title_target_id = instrument_publication_targets(
                model,
                article_title_identity=target_artifact_identities.get("article_title"),
                enrichment_identity=target_artifact_identities.get("enrichment"),
            )
        content_sections, technical_ioc_annex = _technical_ioc_annex(model.content_sections)

        normalized_document_label = document_label.strip()
        classification_document = (
            document.publication_v9 or document.base_publication
            if isinstance(document, TypstDraftPreviewDocument)
            else document
        )
        adopted_source_figure_present = any(
            block.get("type") == "figure"
            and isinstance(block.get("key"), str)
            and block["key"].startswith(ADOPTED_SOURCE_FIGURE_KEY_PREFIX)
            for section in model.content_sections
            for block in section.get("blocks", [])
            if isinstance(block, dict)
        )
        operator_screenshot_figure_present = any(
            section.get("operator_figures")
            for section in model.content_sections
            if section.get("type") == "analyst_opinion"
        )
        render_data: dict[str, Any] = {
            "schema_version": (
                _RENDER_DATA_SCHEMA_VERSION_OPERATOR_FIGURE
                if operator_screenshot_figure_present
                else _RENDER_DATA_SCHEMA_VERSION_V10
                if isinstance(classification_document, PublicationDocumentV10)
                else _RENDER_DATA_SCHEMA_VERSION_ADOPTED_FIGURE
                if adopted_source_figure_present
                else _RENDER_DATA_SCHEMA_VERSION_V9
                if isinstance(classification_document, PublicationDocumentV9)
                else _RENDER_DATA_SCHEMA_VERSION
            ),
            "kind": "brief" if is_brief(classification_document) else "article",
            "opinion_document": isinstance(document, TypstDraftPreviewDocument)
            or (
                isinstance(
                    document,
                    (
                        PublicationDocumentV6,
                        PublicationDocumentV7,
                        PublicationDocumentV8,
                        PublicationDocumentV10,
                    ),
                )
                and document.analyst_opinion is not None
            ),
            "document_label": normalized_document_label,
            "document_label_display": _breakable_typst_display_text(
                normalized_document_label,
                interval=8,
                break_at_technical_separators=True,
            ),
            "document_header": _publication_document_header(document),
            "language": document.publication_language,
            "title": model.title,
            "overview": {
                "status_label": model.draft_watermark or _publication_document_header(document),
                "source_count": len(document.sources),
            },
            "brand_logo_available": any(
                file.relative_path == "UTILS/chap.png" for file in template_bundle.files
            ),
            "content_sections": content_sections,
            "article_format": model.article_format,
            "article_overview": model.article_overview,
        }
        if technical_ioc_annex:
            render_data["technical_ioc_annex_version"] = 1
            render_data["technical_ioc_annex"] = technical_ioc_annex
        if article_title_target_id is not None:
            render_data["article_title_target_id"] = article_title_target_id
        if target_descriptors or unmapped:
            render_data["mapping_instrumentation_version"] = MAPPING_RENDERER_VERSION
        if model.draft_watermark is not None:
            render_data["draft_watermark"] = model.draft_watermark
        guard_publication_render_data(render_data)
        render_data_bytes = json.dumps(
            render_data,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return (
            TypstRenderSource(
                source_bytes=source_bytes,
                source_sha256=hashlib.sha256(source_bytes).hexdigest(),
                render_data_bytes=render_data_bytes,
                render_data_sha256=hashlib.sha256(render_data_bytes).hexdigest(),
                media_refs=model.media_refs,
                mapping_targets=target_descriptors,
                mapping_unmapped=unmapped,
                media_refang_iocs=model.media_refang_iocs,
            ),
            render_data,
        )


def _publication_document_header(
    document: CanonicalPublicationDocument | TypstDraftPreviewDocument,
) -> str:
    if isinstance(document, TypstDraftPreviewDocument):
        return f"Avis — aperçu non approuvé v{document.analyst_opinion.version}"
    if isinstance(document, PublicationDocumentV8):
        document = document.base_publication
    if isinstance(document, PublicationDocumentV7):
        document = document.base_publication
    if isinstance(document, PublicationDocumentV6) and document.analyst_opinion is not None:
        return f"Avis — publication approuvée v{document.analyst_opinion.version}"
    return "Publication"


def instrument_publication_targets(
    model: TypstPublicationModelV2,
    *,
    article_title_identity: Mapping[str, Any] | None,
    enrichment_identity: Mapping[str, Any] | None,
) -> tuple[tuple[dict[str, Any], ...], tuple[dict[str, Any], ...], str | None]:
    """Attach target IDs using the canonical artifact that owns each element."""
    descriptors: list[dict[str, Any]] = []
    unmapped_counts: dict[tuple[str, str], int] = {}

    def record_unmapped(block_type: str, reason: str, count: int = 1) -> None:
        key = (block_type, reason)
        unmapped_counts[key] = unmapped_counts.get(key, 0) + count

    def descriptor_for(
        identity: Mapping[str, Any] | None, block_type: str, block_key: str
    ) -> dict[str, Any] | None:
        if identity is None:
            return None
        subject_id = identity.get("subject_id")
        artifact_id = identity.get("artifact_id")
        artifact_version = identity.get("artifact_version")
        artifact_input_hash = identity.get("artifact_input_hash")
        if (
            not isinstance(subject_id, str)
            or not isinstance(artifact_id, str)
            or not isinstance(artifact_version, int)
            or not isinstance(artifact_input_hash, str)
        ):
            return None
        return target_descriptor(
            subject_id=subject_id,
            artifact_id=artifact_id,
            artifact_version=artifact_version,
            artifact_input_hash=artifact_input_hash,
            block_type=block_type,
            block_key=block_key,
        )

    title = descriptor_for(article_title_identity, "article_title", "title")
    if title is None:
        article_title_target_id = None
        record_unmapped("article_title", "canonical_owner_unavailable")
    else:
        descriptors.append(title)
        article_title_target_id = str(title["target_id"])

    for section in model.content_sections:
        blocks = section.get("blocks", [])
        if not isinstance(blocks, list):
            continue
        for block in blocks:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type in {"table", "diagram", "figure", "chart"}:
                key = block.get("key")
                canonical_type = "source_figure" if block_type == "figure" else block_type
                if isinstance(key, str) and key:
                    descriptor = descriptor_for(enrichment_identity, canonical_type, key)
                    if descriptor is None:
                        record_unmapped(canonical_type, "canonical_owner_unavailable")
                    else:
                        block["target_id"] = descriptor["target_id"]
                        descriptors.append(descriptor)
                    if block_type == "table":
                        rows = block.get("rows", [])
                        columns = block.get("columns", [])
                        cell_count = len(columns) if isinstance(columns, list) else 0
                        if isinstance(rows, list):
                            cell_count += sum(len(row) for row in rows if isinstance(row, list))
                        record_unmapped("table_cell", "no_stable_identity", cell_count)
                else:
                    record_unmapped("enrichment_block", "no_stable_identity")
            elif block_type == "paragraph":
                record_unmapped("paragraph", "no_stable_identity")
            elif block_type == "section_heading":
                record_unmapped("section", "no_stable_identity")
    unmapped = tuple(
        {
            "block_type": block_type,
            "reason": reason,
            "count": count,
        }
        for (block_type, reason), count in sorted(unmapped_counts.items())
        if count > 0
    )
    return tuple(descriptors), unmapped, article_title_target_id


def project_publication_to_typst_model(
    value: CanonicalPublicationDocument | TypstDraftPreviewDocument,
    *,
    infrastructure_graph_media_ref: TypstMediaRef | None = None,
    include_brief_chronology: bool = False,
    brief_timeline_policy_version: str | None = None,
    note_block_context: NoteBlockRenderContext | None = None,
) -> TypstPublicationModelV2:
    """Project a canonical publication while keeping semantic content as data."""
    draft_preview = value if isinstance(value, TypstDraftPreviewDocument) else None
    publication_v9 = (
        value
        if isinstance(value, (PublicationDocumentV9, PublicationDocumentV10))
        else draft_preview.publication_v9
        if draft_preview is not None
        else None
    )
    publication_v8 = value if isinstance(value, PublicationDocumentV8) else None
    publication_v7 = (
        publication_v8.base_publication
        if publication_v8 is not None
        else value
        if isinstance(value, PublicationDocumentV7)
        else None
    )
    publication_v6 = (
        publication_v7.base_publication
        if publication_v7 is not None
        else value
        if isinstance(value, PublicationDocumentV6)
        else None
    )
    publication_v5 = (
        publication_v6.base_publication
        if publication_v6 is not None
        else draft_preview.base_publication
        if draft_preview is not None
        else value
    )
    rendered_opinion = publication_v6.rendered_opinion if publication_v6 is not None else None
    infrastructure_graph = (
        publication_v6.infrastructure_graph
        if publication_v6 is not None
        else draft_preview.infrastructure_graph
        if draft_preview is not None
        else None
    )
    opinion = (
        publication_v6.analyst_opinion
        if publication_v6 is not None
        else draft_preview.analyst_opinion
        if draft_preview is not None
        else None
    )
    finding_version_logical_ids: Mapping[UUID, UUID] = (
        dict(publication_v6.provenance.finding_version_logical_ids)
        if publication_v6 is not None
        else logical_finding_id_by_version(draft_preview.findings)
        if draft_preview is not None
        else {}
    )
    opinion_document = draft_preview is not None or (
        isinstance(value, (PublicationDocumentV6, PublicationDocumentV7, PublicationDocumentV8))
        and opinion is not None
    )
    brief_document = (
        is_brief(value.base_publication)
        if isinstance(value, TypstDraftPreviewDocument)
        else is_brief(value)
    )
    detection = publication_v6.detection if publication_v6 is not None else None
    draft_iocs = _draft_opinion_iocs(draft_preview) if draft_preview is not None else ()
    if isinstance(publication_v5, PublicationDocumentV5):
        document = publication_v5.document
        semantic_by_anchor = {item.anchor: item for item in publication_v5.semantic_text.paragraphs}
        reference_entries = publication_v5.references
        original_indicator_groups = publication_v5.original_indicators
        ioc_details = publication_v5.ioc_details
    elif isinstance(value, PublicationDocumentV4):
        document = value
        semantic_by_anchor = {}
        reference_entries = ()
        original_indicator_groups = ()
        ioc_details = ()
    else:
        raise ValueError("Unsupported canonical publication document")

    publication_refang_replacements = _publication_refang_pairs(
        document,
        publication_v5 if isinstance(publication_v5, PublicationDocumentV5) else None,
        publication_v8,
    )
    opinion_texts = (
        tuple(block.text for block in opinion.blocks)
        + tuple(item.text for item in opinion.observations)
        + opinion.unresolved_points
        if opinion is not None
        else ()
    )
    opinion_refang_replacements = tuple(
        sorted(
            {
                *publication_refang_replacements,
                *(
                    candidate
                    for opinion_text in opinion_texts
                    for candidate in _defanged_note_indicators(opinion_text)
                ),
            },
            key=lambda item: (item[0].value, item[2].casefold(), item[1].casefold(), item[1]),
        )
    )
    # Keep the underlying publication text stable; only opinion display spans
    # use the opinion-local refang candidates below.
    refang_replacements = () if opinion_document else publication_refang_replacements

    def project_text(anchor: str, text: str) -> tuple[str, list[dict[str, Any]] | None]:
        paragraph = semantic_by_anchor.get(anchor)
        if paragraph is None:
            display_text, _offsets = _refang_known_iocs(text, refang_replacements)
            return display_text, None
        if paragraph.text != text:
            raise ValueError(f"Semantic text differs from publication content at {anchor}")
        display_text, offsets = _refang_known_iocs(text, refang_replacements)
        result: list[dict[str, Any]] = []
        source_offset = 0
        for span in paragraph.spans:
            source_start = source_offset
            source_offset += len(span.text)
            projected_text = display_text[offsets[source_start] : offsets[source_offset]]
            projected_span: dict[str, Any] = {
                "style": SEMANTIC_ROLE_TYPST_FUNCTION_V1[span.role],
                "text": projected_text,
            }
            if span.role.value in _BREAKABLE_SEMANTIC_ROLES:
                breakable_text = _breakable_typst_display_text(projected_text)
                projected_span["break_chunks"] = breakable_text["break_chunks"]
                if "break_after" in breakable_text:
                    projected_span["break_after"] = breakable_text["break_after"]
            result.append(projected_span)
        return display_text, result

    article_format_render = _project_article_format_render_data(
        document=document,
        publication_v5=(
            publication_v5 if isinstance(publication_v5, PublicationDocumentV5) else None
        ),
        publication_v8=publication_v8,
        brief=(
            is_brief(value.base_publication)
            if isinstance(value, TypstDraftPreviewDocument)
            else is_brief(value)
        )
        or opinion_document,
        refang_replacements=refang_replacements,
        project_text=project_text,
    )

    def rich_block(block: dict[str, Any], field_name: str, anchor: str, text: str) -> None:
        display_text, spans = project_text(anchor, text)
        base_field = field_name.removeprefix("semantic_")
        block[base_field] = display_text
        if spans is not None:
            block[field_name] = spans

    media_refs_by_id: dict[UUID, TypstMediaRef] = {}
    rich_by_placement: dict[
        tuple[EnrichmentPlacementKind, int | None],
        list[tuple[EnrichmentElementRef, dict[str, Any]]],
    ] = {}
    rich_after_paragraph: dict[str, list[tuple[int, str, str, dict[str, Any]]]] = {}
    element_blocks_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    rich_order_entries: list[EnrichmentOrderEntry] = []
    resolved_v9_placements = (
        {(item.element_kind, item.element_key): item for item in publication_v9.resolved_placements}
        if publication_v9 is not None
        else {}
    )
    pending_v9_placements = set(resolved_v9_placements)

    def media_ref(
        *,
        asset_id: UUID,
        expected_kind: MediaAssetKind,
        expected_mime_type: str,
        expected_sha256: str | None,
        expected_byte_size: int | None,
    ) -> TypstMediaRef:
        extension = _MEDIA_EXTENSIONS.get(expected_mime_type)
        if extension is None:
            raise ValueError(f"Unsupported Typst media MIME type: {expected_mime_type}")
        candidate = TypstMediaRef(
            asset_id=asset_id,
            expected_kind=expected_kind,
            expected_mime_type=expected_mime_type,
            expected_sha256=expected_sha256,
            expected_byte_size=expected_byte_size,
            media_path=f"media/{asset_id}{extension}",
        )
        existing = media_refs_by_id.get(asset_id)
        if existing is not None:
            if existing != candidate:
                raise ValueError(f"Publication asset {asset_id} has conflicting media metadata")
            return existing
        media_refs_by_id[asset_id] = candidate
        return candidate

    def add_rich(
        kind: EnrichmentPlacementKind,
        section_index: int | None,
        block: dict[str, Any],
        *,
        element_kind: str,
        element_key: str,
        anchor_block_id: UUID | None,
        family_index: int,
    ) -> None:
        if publication_v9 is not None and kind is EnrichmentPlacementKind.AFTER_PARAGRAPH:
            resolved = resolved_v9_placements.get((element_kind, element_key))
            if resolved is None or anchor_block_id != resolved.anchor_block_id:
                raise ValueError("editorial_anchor_stale")
            anchor = (
                lead_paragraph_anchor(resolved.paragraph_index + 1)
                if resolved.paragraph_kind == "lead"
                else section_paragraph_anchor(
                    resolved.section_index or 0,
                    resolved.paragraph_index + 1,
                )
            )
            rich_after_paragraph.setdefault(anchor, []).append(
                (resolved.element_position, resolved.element_key, element_kind, block)
            )
            return
        if kind is EnrichmentPlacementKind.AFTER_PARAGRAPH:
            raise ValueError("editorial_anchor_stale")
        if kind is EnrichmentPlacementKind.AFTER_SECTION and (
            section_index is None or section_index >= len(document.sections)
        ):
            raise ValueError(f"Enrichment placement refers to missing section {section_index}")
        typed_element_kind = EditorialEnrichmentElementKind(element_kind)
        element_ref = EnrichmentElementRef(typed_element_kind, element_key)
        rich_order_entries.append(
            EnrichmentOrderEntry(
                kind=typed_element_kind,
                key=element_key,
                placement=EnrichmentPlacementV1(kind=kind, section_index=section_index),
                family_index=family_index,
            )
        )
        rich_by_placement.setdefault((kind, section_index), []).append((element_ref, block))

    for table_index, table in enumerate(document.tables):
        block = _table_block(table)
        element_blocks_by_key[("table", table.key)] = block
        rich_block(block, "semantic_title", f"table:{table.key}:title", table.title)
        if table.caption is not None:
            rich_block(block, "semantic_caption", f"table:{table.key}:caption", table.caption)
        column_spans = []
        for column_index, column in enumerate(table.columns, start=1):
            display_label, spans = project_text(
                f"table:{table.key}:column:{column_index:04d}", column.label
            )
            block["columns"][column_index - 1] = display_label
            column_spans.append(spans)
        if column_spans and all(item is not None for item in column_spans):
            block["semantic_columns"] = column_spans
        cell_spans = []
        for row_index, table_row in enumerate(table.rows, start=1):
            for cell_index, cell in enumerate(table_row.cells, start=1):
                display_cell, spans = project_text(
                    f"table:{table.key}:row:{row_index:04d}:cell:{cell_index:04d}",
                    cell,
                )
                block["rows"][row_index - 1][cell_index - 1] = display_cell
                cell_spans.append(_table_cell_render_spans(display_cell, spans))
        if cell_spans:
            # Keep the renderer's flat row-cell sequence; each entry is one cell's
            # semantic spans, not a recursively flattened span array.
            block["semantic_cells"] = cell_spans
        if "card_display_cells" in block:
            block["card_display_cells"] = [
                [
                    _component_path_display_text(cell) if "/" in cell or "\\" in cell else None
                    for cell in row
                ]
                for row in block["rows"]
            ]
        add_rich(
            table.placement.kind,
            table.placement.section_index,
            block,
            element_kind="table",
            element_key=table.key,
            anchor_block_id=table.placement.anchor_block_id,
            family_index=table_index,
        )
    for diagram_index, diagram in enumerate(document.diagrams):
        block = _diagram_block(diagram, media_ref)
        element_blocks_by_key[("diagram", diagram.key)] = block
        rich_block(block, "semantic_title", f"diagram:{diagram.key}:title", diagram.title)
        if diagram.caption is not None:
            rich_block(block, "semantic_caption", f"diagram:{diagram.key}:caption", diagram.caption)
        add_rich(
            diagram.placement.kind,
            diagram.placement.section_index,
            block,
            element_kind="diagram",
            element_key=diagram.key,
            anchor_block_id=diagram.placement.anchor_block_id,
            family_index=diagram_index,
        )
    for chart_index, chart in enumerate(document.charts):
        block = _chart_block(chart, media_ref)
        element_blocks_by_key[("chart", chart.key)] = block
        rich_block(block, "semantic_title", f"chart:{chart.key}:title", chart.title)
        if chart.caption is not None:
            rich_block(block, "semantic_caption", f"chart:{chart.key}:caption", chart.caption)
        add_rich(
            chart.placement.kind,
            chart.placement.section_index,
            block,
            element_kind="chart",
            element_key=chart.key,
            anchor_block_id=chart.placement.anchor_block_id,
            family_index=chart_index,
        )
    sources_by_id = {source.source_document_id: source for source in document.sources}
    for figure_index, figure in enumerate(document.figures):
        source = sources_by_id.get(figure.source_document_id)
        if source is None:
            raise ValueError(
                "Publication figure identifies an unknown source document: "
                f"{figure.source_document_id}"
            )
        block = _figure_block(figure, source, media_ref)
        element_blocks_by_key[("figure", figure.key)] = block
        rich_block(block, "semantic_caption", f"figure:{figure.key}:caption", figure.caption)
        source_note = (
            _reader_facing_figure_source(figure, source)
            if figure.key.startswith(ADOPTED_SOURCE_FIGURE_KEY_PREFIX)
            else None
        )
        if source_note is not None:
            source_suffix = f" — Source : {source_note}"
            block["caption"] = f"{block['caption']}{source_suffix}"
            semantic_caption = block.get("semantic_caption")
            if isinstance(semantic_caption, list):
                semantic_caption.append(
                    {
                        "style": SEMANTIC_ROLE_TYPST_FUNCTION_V1[SemanticRole.TEXT],
                        "text": source_suffix,
                    }
                )
        add_rich(
            figure.placement.kind,
            figure.placement.section_index,
            block,
            element_kind="figure",
            element_key=figure.key,
            anchor_block_id=figure.placement.anchor_block_id,
            family_index=figure_index,
        )

    # The same domain rank that orders the workshop snapshot and publication
    # placements now orders every non-paragraph placement in the PDF body.
    rich_placement_rank = enrichment_order_rank_from_entries(rich_order_entries)

    def ordered_rich(
        kind: EnrichmentPlacementKind, section_index: int | None
    ) -> list[dict[str, Any]]:
        return [
            block
            for reference, block in sorted(
                rich_by_placement.get((kind, section_index), ()),
                key=lambda item: rich_placement_rank[item[0]],
            )
        ]

    reference_blocks = ordered_rich(EnrichmentPlacementKind.AFTER_TIMELINE, None)
    preview_findings_by_logical_id: dict[UUID, InvestigationFinding] = {}
    preview_evidence_by_id: dict[UUID, EvidenceObservation] = {}
    if draft_preview is not None:
        for preview_finding in draft_preview.findings:
            logical_id = finding_version_logical_ids.get(preview_finding.id, preview_finding.id)
            prior_preview_finding = preview_findings_by_logical_id.get(logical_id)
            if (
                prior_preview_finding is None
                or preview_finding.version > prior_preview_finding.version
            ):
                preview_findings_by_logical_id[logical_id] = preview_finding
        preview_evidence_by_id = {
            observation.id: observation for observation in draft_preview.evidence_observations
        }

    def opinion_citation(kind: str, reference_id: UUID) -> dict[str, Any]:
        noun = "Constat" if kind == "finding" else "Évidence"
        displayed_id = (
            finding_version_logical_ids.get(reference_id, reference_id)
            if kind == "finding"
            else reference_id
        )
        reference_text = str(displayed_id)
        display_label = (
            _opinion_finding_reader_label(preview_findings_by_logical_id.get(displayed_id))
            if kind == "finding"
            else _opinion_observation_reader_label(preview_evidence_by_id.get(displayed_id))
        )
        key = (kind, displayed_id)
        reference = opinion_reference_by_id.get(key)
        if reference is not None:
            return reference
        opinion_reference_numbers[kind] += 1
        short_label = f"[{kind[0].upper()}{opinion_reference_numbers[kind]}]"
        target_id = f"trace-{kind[0]}-{opinion_reference_numbers[kind]:03d}"
        note_number = len(opinion_provenance_entries) + 1
        reference = {
            "label": short_label,
            "target_id": target_id,
            "note_number": note_number,
            "reference_id": reference_text,
            "kind": kind,
            "display_label": display_label,
        }
        opinion_reference_by_id[key] = reference
        opinion_provenance_entries.append(
            {
                "label": short_label,
                "target_id": target_id,
                "note_number": note_number,
                "kind_label": noun,
                "kind": kind,
                "reference_id": reference_text,
                "reference_id_spans": _breakable_typst_display_text(reference_text, interval=8),
                "display_label": display_label,
            }
        )
        return reference

    opinion_provenance_entries: list[dict[str, Any]] = []
    opinion_cited_finding_ids: set[UUID] = set()
    opinion_reference_by_id: dict[tuple[str, UUID], dict[str, Any]] = {}
    opinion_reference_numbers = {"finding": 0, "evidence": 0}

    def collect_opinion_references(
        _context_label: str,
        kind: str,
        reference_ids: tuple[UUID, ...],
    ) -> list[dict[str, Any]]:
        references: list[dict[str, Any]] = []
        seen_labels: set[str] = set()
        for reference_id in reference_ids:
            reference = opinion_citation(kind, reference_id)
            if reference["label"] in seen_labels:
                continue
            seen_labels.add(reference["label"])
            references.append(reference)
        return references

    body_anchor_texts = (
        publication_note_body_anchors(publication_v9)
        if draft_preview is not None and publication_v9 is not None
        else publication_renderable_body_anchors(document)
        if draft_preview is not None
        else publication_note_body_anchors(cast(CanonicalPublicationDocument, value))
    )

    notes_by_anchor: dict[str, list[dict[str, Any]]] = {}
    unanchored_observations: list[dict[str, Any]] = []
    notes_with_content_blocks: list[dict[str, Any]] = []
    note_blocks_by_id: dict[UUID, list[dict[str, Any]]] = {}
    citation_observations_by_id = {
        item.id: item
        for item in (draft_preview.evidence_observations if draft_preview is not None else ())
    }
    if note_block_context is not None:
        citation_observations_by_id.update(
            {item.id: item for item in note_block_context.observations}
        )
    citation_findings = draft_preview.findings if draft_preview is not None else ()
    if opinion is not None and any(item.content_blocks for item in opinion.observations):
        context_observations = (
            note_block_context.observations
            if note_block_context is not None and note_block_context.observations
            else draft_preview.evidence_observations
            if draft_preview is not None
            else ()
        )
        note_blocks_by_id = _note_content_blocks_render_data(
            opinion=opinion,
            base_document=(
                value.publication_v9
                if isinstance(value, TypstDraftPreviewDocument) and value.publication_v9 is not None
                else value.base_publication
                if isinstance(value, TypstDraftPreviewDocument)
                else value
            ),
            observations=context_observations,
            blobs=note_block_context.blobs if note_block_context is not None else {},
            element_facts=(
                note_block_context.element_facts if note_block_context is not None else None
            ),
        )
    if opinion is not None:
        for observation in opinion.observations:
            if not observation.text.strip():
                continue
            heading = _analyst_observation_heading(observation.state)
            render_text = _strip_redundant_analyst_note_heading(
                observation.text,
                heading,
                tuple(
                    mapping.alias
                    for mapping in observation.citation_projection.mappings
                )
                if observation.citation_projection is not None
                else (),
            )
            opinion_cited_finding_ids.update(observation.finding_refs)
            note: dict[str, Any] = {
                "type": "analyst_observation",
                "heading": heading,
                "text": render_text,
                "text_spans": _opinion_text_spans(
                    render_text,
                    parse_fenced_code=True,
                    known_iocs=opinion_refang_replacements,
                ),
                "citation_references": _note_citation_render_references(
                    note=observation,
                    investigation_id=opinion.investigation_id,
                    findings=citation_findings,
                    observations=tuple(citation_observations_by_id.values()),
                ),
                "finding_refs": collect_opinion_references(
                    f"Note ancrée {observation.anchor}", "finding", observation.finding_refs
                ),
                "evidence_refs": collect_opinion_references(
                    f"Note ancrée {observation.anchor}", "evidence", observation.evidence_refs
                ),
            }
            blocks = note_blocks_by_id.get(observation.id)
            if blocks:
                note["blocks"] = blocks
                notes_with_content_blocks.append(note)
            anchor_text = body_anchor_texts.get(observation.anchor)
            if anchor_text is None:
                note["unanchored"] = True
                unanchored_observations.append(note)
                continue
            note["anchor_target"] = (
                "publication-paragraph-"
                + hashlib.sha256(observation.anchor.encode("utf-8")).hexdigest()[:20]
            )
            notes_by_anchor.setdefault(observation.anchor, []).append(note)

    def append_paragraph(text: str, anchor: str) -> None:
        display_text, spans = project_text(anchor, text)
        anchor_target = (
            "publication-paragraph-" + hashlib.sha256(anchor.encode("utf-8")).hexdigest()[:20]
            if anchor in body_anchor_texts
            else None
        )
        body_blocks.append(
            {
                "type": "paragraph",
                "text": display_text,
                **({"anchor_target": anchor_target} if anchor_target is not None else {}),
                **({"semantic_spans": spans} if spans is not None else {}),
            }
        )
        for _position, element_key, element_kind, block in sorted(
            rich_after_paragraph.get(anchor, ()), key=lambda item: item[:2]
        ):
            pending_v9_placements.discard((element_kind, element_key))
            body_blocks.append(block)
        body_blocks.extend(notes_by_anchor.get(anchor, ()))

    body_blocks: list[dict[str, Any]] = []
    for index, lead_paragraph in enumerate(document.lead, start=1):
        append_paragraph(lead_paragraph.text, lead_paragraph_anchor(index))
    body_blocks.extend(ordered_rich(EnrichmentPlacementKind.AFTER_LEAD, None))
    article_overview_render = (
        article_format_render.get("overview") if article_format_render is not None else None
    )
    if article_overview_render is None:
        canonical_article_format = (
            publication_v8.article_format
            if publication_v8 is not None
            else publication_v9.article_format
            if publication_v9 is not None
            else None
        )
        overview = (
            canonical_article_format.overview
            if canonical_article_format is not None
            else extract_article_overview(document.sections)
        )
        article_overview_render = _project_article_overview_render_data(
            document=document,
            overview=overview,
            refang_replacements=refang_replacements,
            project_text=project_text,
        )
    has_projected_overview = isinstance(article_overview_render, dict) and any(
        value is not None for value in article_overview_render.values()
    )
    for section_index, publication_section in enumerate(document.sections):
        if (
            has_projected_overview
            and publication_v9 is None
            and section_index == 0
            and is_article_overview_heading(publication_section.heading)
        ):
            continue
        paragraph_blocks = [
            (paragraph_index, paragraph)
            for paragraph_index, paragraph in enumerate(publication_section.paragraphs, start=1)
            if section_paragraph_anchor(section_index, paragraph_index) in body_anchor_texts
        ]
        if publication_section.heading and paragraph_blocks:
            display_heading, _heading_spans = project_text("", publication_section.heading)
            body_blocks.append({"type": "section_heading", "text": display_heading})
        for paragraph_index, paragraph in paragraph_blocks:
            append_paragraph(
                paragraph.text,
                section_paragraph_anchor(section_index, paragraph_index),
            )
        body_blocks.extend(ordered_rich(EnrichmentPlacementKind.AFTER_SECTION, section_index))
    body_blocks.extend(ordered_rich(EnrichmentPlacementKind.END, None))
    if brief_document and pending_v9_placements:
        # A resolved anchor that no rendered paragraph carries would silently
        # lose the element; a brief must refuse the render instead.
        raise ValueError("editorial_anchor_stale")

    figure_number = 0
    for block in (*reference_blocks, *body_blocks):
        if block.get("type") in {"diagram", "figure", "chart"}:
            figure_number += 1
            block["figure_number"] = figure_number

    source_timeline_entries = document.timeline
    if draft_preview is not None and draft_preview.synthesis is not None:
        source_timeline_entries = _publication_timeline_from_synthesis(
            draft_preview.synthesis.timeline
        )

    timeline: list[dict[str, Any]] = []
    if opinion_document:
        for index, entry in enumerate(source_timeline_entries, start=1):
            display_text, spans = project_text(timeline_anchor(index), entry.text)
            timeline_row: dict[str, Any] = {
                "display_date": _display_date(entry.date_text, entry.event_date),
                "text": display_text,
                "source_urls": _timeline_source_urls(entry.evidence_refs, sources_by_id),
                "source_document_ids": [
                    str(reference.source_document_id) for reference in entry.evidence_refs
                ],
            }
            if spans is not None:
                timeline_row["semantic_spans"] = spans
            timeline.append(timeline_row)
    elif brief_document:
        if brief_timeline_policy_version in _BRIEF_PUBLICATION_EVENT_POLICIES:
            selected_timeline = select_publication_timeline_key_events_v3(
                source_timeline_entries,
                document.sources,
            )
        else:
            # Missing and historical policy metadata use the frozen V2 selector so
            # persisted briefs retain their original reader projection on replay.
            selected_timeline = select_publication_timeline_key_events_v2(
                source_timeline_entries,
                document.sources,
            )
        source_anchor_by_event = {
            (entry.event_date, entry.text): timeline_anchor(index)
            for index, entry in enumerate(document.timeline, start=1)
        }
        rendered_timeline: list[tuple[tuple[int, int, int, int], dict[str, Any]]] = []
        for source_event in selected_timeline:
            anchor = source_anchor_by_event.get((source_event.event_date, source_event.text), "")
            display_text, spans = project_text(anchor, source_event.text)
            timeline_row = {
                "display_date": _display_date(None, source_event.event_date),
                "text": display_text,
                "source_urls": _timeline_source_urls(source_event.evidence_refs, sources_by_id),
                "source_document_ids": [
                    str(reference.source_document_id) for reference in source_event.evidence_refs
                ],
            }
            if spans is not None:
                timeline_row["semantic_spans"] = spans
            rendered_timeline.append(
                (
                    _brief_render_timeline_sort_key(source_event.event_date, None),
                    timeline_row,
                )
            )
        if brief_timeline_policy_version == _BRIEF_MONTH_PRECISION_POLICY_VERSION:
            for entry in source_timeline_entries:
                if (
                    entry.event_date is not None
                    or brief_month_precision_date(entry.date_text) is None
                ):
                    continue
                anchor = source_anchor_by_event.get((entry.event_date, entry.text), "")
                display_text, spans = project_text(anchor, entry.text)
                timeline_row = {
                    "display_date": _display_date(entry.date_text, entry.event_date),
                    "text": display_text,
                    "source_urls": _timeline_source_urls(entry.evidence_refs, sources_by_id),
                    "source_document_ids": [
                        str(reference.source_document_id) for reference in entry.evidence_refs
                    ],
                }
                if spans is not None:
                    timeline_row["semantic_spans"] = spans
                rendered_timeline.append(
                    (
                        _brief_render_timeline_sort_key(
                            entry.event_date,
                            entry.date_text,
                        ),
                        timeline_row,
                    )
                )
        timeline.extend(
            row for _sort_key, row in sorted(rendered_timeline, key=lambda item: item[0])
        )
    else:
        selected_timeline = select_publication_timeline_key_events_v2(
            source_timeline_entries,
            document.sources,
        )
        source_anchor_by_event = {
            (entry.event_date, entry.text): timeline_anchor(index)
            for index, entry in enumerate(document.timeline, start=1)
            if entry.event_date is not None
        }
        for source_event in selected_timeline:
            anchor = source_anchor_by_event.get((source_event.event_date, source_event.text), "")
            display_text, spans = project_text(anchor, source_event.text)
            timeline_row = {
                "display_date": _display_date(None, source_event.event_date),
                "text": display_text,
                "source_urls": _timeline_source_urls(source_event.evidence_refs, sources_by_id),
                "source_document_ids": [
                    str(reference.source_document_id) for reference in source_event.evidence_refs
                ],
            }
            if spans is not None:
                timeline_row["semantic_spans"] = spans
            timeline.append(timeline_row)

    def publisher_label(source: Any) -> str | None:
        if source.editorial_role is None or source.editorial_role.value != "context":
            return cast(str | None, source.publisher)
        publisher = (source.publisher or "").strip() or (
            urlsplit(source.canonical_url).hostname or "source"
        ).removeprefix("www.")
        return f"Contexte · {publisher}"

    def reader_source_note(
        source: PublicationSourceV1,
        value: str,
        anchor: str = "",
    ) -> tuple[str, list[dict[str, Any]] | None]:
        display_text, spans = project_text(anchor, value)
        clean_text = _reader_reference_note(display_text, source)
        if not clean_text:
            fallback = _reader_reference_fallback(source) or "Publication de la source."
            return fallback[:260], None
        bounded_text = clean_text[:260]
        return bounded_text, _remap_semantic_spans(display_text, spans, bounded_text)

    source_references: list[dict[str, Any]] = []
    for index, reference in enumerate(reference_entries, start=1):
        source = sources_by_id.get(reference.source_document_id)
        if source is None:
            raise ValueError(
                "Publication reference identifies an unknown source document: "
                f"{reference.source_document_id}"
            )
        note_text, note_spans = reader_source_note(source, reference.text, f"reference:{index:04d}")
        reference_row: dict[str, Any] = {
            "text": note_text,
            "title": source.title,
            "publisher": publisher_label(source),
            "date": source.published_at.isoformat() if source.published_at is not None else None,
            "url": source.canonical_url,
            "urls": [source.canonical_url],
            "source_urls": [source.canonical_url],
            "_source_id": reference.source_document_id,
            "_source_ids": tuple(
                dict.fromkeys(
                    (
                        reference.source_document_id,
                        *(item.source_document_id for item in reference.evidence_refs),
                    )
                )
            ),
        }
        if source.published_at is not None:
            reference_row["display_date"] = _display_date(None, source.published_at)
        if source.kind.value == "technical_resource":
            reference_row["role_label"] = "Contexte technique"
        if note_spans is not None:
            reference_row["semantic_spans"] = note_spans
        source_references.append(reference_row)

    sources = [
        {
            "title": source.title,
            "publisher": publisher_label(source),
            "date": source.published_at.isoformat() if source.published_at is not None else None,
            "url": source.canonical_url,
        }
        for source in sorted(
            document.sources,
            key=lambda item: (
                item.published_at is None,
                item.published_at or date.max,
                item.canonical_url,
                str(item.source_document_id),
            ),
        )
    ]

    # Merge canonical indicators and source detail rows by type-aware, refanged
    # value.  The compact inventory cites the reference list while the latter
    # carries the complete evidence/provenance once per distinct source record.
    ioc_by_key: dict[tuple[ArtifactType, str], dict[str, Any]] = {}

    def canonical_ioc_key(value: str, artifact_type: ArtifactType) -> str:
        try:
            return normalize_publication_indicator_value(value, artifact_type)
        except ValueError:
            # Preserve legacy/test literals rather than fabricating a normalized IP.
            return value.strip()

    def ioc_identity_key(value: str, artifact_type: ArtifactType) -> tuple[ArtifactType, str]:
        canonical = canonical_ioc_key(value, artifact_type)
        return artifact_type, publication_indicator_identity_key(canonical, artifact_type)

    omitted_invalid_urls: set[str] = set()

    def defanged_ioc_value(
        value: str, normalized_value: str, artifact_type: ArtifactType
    ) -> str | None:
        if artifact_type is ArtifactType.URL:
            try:
                canonical_url = _validated_publication_url(_projection_refang(normalized_value))
            except ValueError:
                omitted_invalid_urls.add(value)
                return None
            return display_publication_indicator_value(canonical_url, artifact_type, defanged=False)
        try:
            canonical = normalize_publication_indicator_value(
                _projection_refang(normalized_value), artifact_type
            )
            normalized_source_value = normalize_publication_indicator_value(value, artifact_type)
            if normalized_source_value != canonical:
                return value.strip()
            return display_publication_indicator_value(canonical, artifact_type, defanged=False)
        except ValueError:
            return value.strip()

    def ensure_ioc_row(
        artifact_type: ArtifactType,
        value: str,
        normalized_value: str,
    ) -> dict[str, Any] | None:
        key = ioc_identity_key(normalized_value, artifact_type)
        row = ioc_by_key.get(key)
        if row is None:
            displayed_value = defanged_ioc_value(value, normalized_value, artifact_type)
            if displayed_value is None:
                return None
            row = {
                "type": artifact_type.value,
                "value": displayed_value,
                "value_spans": _table_cell_typst_spans(displayed_value),
                "_source_ids": set(),
                "roles": set(),
                "statuses": set(),
                "provenance": [],
                "_provenance_keys": set(),
                "_draft_contexts": [],
                "_draft_references": [],
            }
            ioc_by_key[key] = row
        return row

    def source_for(source_id: UUID) -> Any:
        source = sources_by_id.get(source_id)
        if source is None:
            raise ValueError(f"Publication IOC identifies an unknown source: {source_id}")
        return source

    detail_source_keys = {
        (
            *ioc_identity_key(item.normalized_value, item.artifact_type),
            source_id,
        )
        for item in ioc_details
        for source_id in item.source_document_ids
    }

    def add_indicator_group(groups: tuple[Any, ...], status_label: str) -> None:
        for group in groups:
            for indicator in group.indicators:
                row = ensure_ioc_row(
                    indicator.artifact_type, indicator.value, indicator.normalized_value
                )
                if row is None:
                    continue
                row["_source_ids"].update(indicator.source_document_ids)
                row["statuses"].add(status_label)
                for source_id in indicator.source_document_ids:
                    key = (
                        *ioc_identity_key(indicator.normalized_value, indicator.artifact_type),
                        source_id,
                    )
                    if key in detail_source_keys:
                        continue
                    row["roles"].add(source_for(source_id).role.value)
                    row["provenance"].append(
                        {
                            "context": "",
                            "evidence_quote": "",
                            "reliability": "non précisée",
                            "status_label": status_label,
                            "status": status_label,
                            "status_reason": "",
                            "relevance_classification": None,
                            "relevance_reason_code": None,
                            "first_observed": None,
                            "last_observed": None,
                            "source_document_ids": (source_id,),
                            "source_role": source_for(source_id).role.value,
                            "value": row["value"],
                        }
                    )

    add_indicator_group(document.indicators, "Retenu")
    add_indicator_group(original_indicator_groups, "Lien non démontré")
    for item in ioc_details:
        detail_row = ensure_ioc_row(item.artifact_type, item.value, item.normalized_value)
        if detail_row is None:
            continue
        detail_row["_source_ids"].update(item.source_document_ids)
        detail_row["roles"].add(item.source_role.value)
        status_label = _IOC_DISPOSITION_LABELS[item.disposition]
        detail_row["statuses"].add(status_label)
        for source_id in item.source_document_ids:
            source_for(source_id)
        provenance = {
            "context": item.context,
            "evidence_quote": item.evidence_quote,
            "reliability": item.evidence_basis.value,
            "status_label": status_label,
            "status": item.disposition.value,
            "status_reason": item.disposition_reason,
            "relevance_classification": (
                item.relevance_classification.value
                if item.relevance_classification is not None
                else None
            ),
            "relevance_reason_code": (
                item.relevance_reason_code.value if item.relevance_reason_code is not None else None
            ),
            "first_observed": (
                item.first_observed.isoformat() if item.first_observed is not None else None
            ),
            "last_observed": (
                item.last_observed.isoformat() if item.last_observed is not None else None
            ),
            "source_document_ids": item.source_document_ids,
            "source_role": item.source_role.value,
            "value": detail_row["value"],
        }
        for source_id in item.source_document_ids:
            key = (
                source_id,
                tuple(
                    (field, str(value))
                    for field, value in sorted(provenance.items())
                    if field not in {"source_document_ids", "value"}
                ),
            )
            if key in detail_row["_provenance_keys"]:
                continue
            detail_row["_provenance_keys"].add(key)
            detail_row["provenance"].append(provenance)

    # Keep every evidence source addressable from citations, including technical
    # sources and references that have no editorial summary paragraph.
    reference_row_by_source_id: dict[UUID, dict[str, Any]] = {}
    for reference_row in source_references:
        reference_source_ids = reference_row.get("_source_ids", (reference_row.get("_source_id"),))
        for reference_source_id in reference_source_ids:
            if isinstance(reference_source_id, UUID):
                reference_row_by_source_id.setdefault(reference_source_id, reference_row)
    for source_id, source in sorted(sources_by_id.items(), key=lambda item: str(item[0])):
        if source_id in reference_row_by_source_id:
            continue
        note_text, _note_spans = reader_source_note(source, _reader_reference_fallback(source))
        reference_row = {
            "text": note_text,
            "title": source.title,
            "publisher": publisher_label(source),
            "date": source.published_at.isoformat() if source.published_at is not None else None,
            "url": source.canonical_url,
            "urls": [source.canonical_url],
            "source_urls": [source.canonical_url],
            "_source_id": source_id,
        }
        if source.published_at is not None:
            reference_row["display_date"] = _display_date(None, source.published_at)
        if source.kind.value == "technical_resource":
            reference_row["role_label"] = "Contexte technique"
        source_references.append(reference_row)
        reference_row_by_source_id[source_id] = reference_row

    # Reader references sort dated sources by date, then URL and stable source id;
    # undated sources follow in the same URL/id order.
    source_references.sort(
        key=lambda row: (
            sources_by_id[row["_source_id"]].published_at is None,
            sources_by_id[row["_source_id"]].published_at or date.max,
            sources_by_id[row["_source_id"]].canonical_url,
            str(row["_source_id"]),
        )
    )

    reference_target_by_source_id: dict[UUID, str] = {}
    reference_number_by_source_id: dict[UUID, int] = {}
    for index, reference_row in enumerate(source_references, start=1):
        reference_row["number"] = index
        reference_source_id = reference_row.get("_source_id")
        if isinstance(reference_source_id, UUID):
            target_id = f"publication-source-{index:04d}"
            reference_row["target_id"] = target_id
            reference_source_ids = reference_row.get("_source_ids", (reference_source_id,))
            for source_id in reference_source_ids:
                if isinstance(source_id, UUID):
                    reference_target_by_source_id[source_id] = target_id
                    reference_number_by_source_id[source_id] = index
    legacy_reference_rows = tuple(source_references)

    def source_links_for_ids(source_ids: Any) -> list[dict[str, Any]]:
        return [
            {
                "number": reference_number_by_source_id[source_id],
                "target_id": reference_target_by_source_id[source_id],
            }
            for source_id in dict.fromkeys(UUID(str(item)) for item in source_ids)
            if source_id in reference_number_by_source_id
        ]

    def add_source_links(event: dict[str, Any]) -> None:
        event["source_refs"] = source_links_for_ids(event.pop("source_document_ids", ()))

    for rendered_event in timeline:
        add_source_links(rendered_event)

    def abbreviated(value: str, limit: int) -> str:
        cleaned = " ".join(value.split())
        if len(cleaned) <= limit:
            return cleaned
        prefix = cleaned[: limit - 1].rsplit(" ", 1)[0]
        return (prefix or cleaned[: limit - 1]).rstrip(" ,;:") + "…"

    def compact_ioc_provenance(row: dict[str, Any]) -> str:
        provenance_rows = row["provenance"]
        decisions: dict[tuple[str, str], set[str]] = {}
        contexts: set[str] = set()
        evidence: set[str] = set()
        reliabilities: set[str] = set()
        relevance: set[str] = set()
        observations: set[str] = set()
        for item in provenance_rows:
            decision_key = (item["status_label"], item.get("status_reason") or "")
            decisions.setdefault(decision_key, set()).add(item["source_role"])
            if item.get("context"):
                contexts.add(abbreviated(item["context"], 30))
            if item.get("evidence_quote"):
                evidence.add(abbreviated(item["evidence_quote"], 28))
            if item.get("reliability"):
                reliabilities.add(
                    _reader_enum_label(
                        item["reliability"],
                        _IOC_EVIDENCE_BASIS_LABELS,
                        "fiabilité non précisée",
                    )
                )
            if item.get("relevance_classification"):
                relevance.add(
                    _reader_ioc_relevance_label(
                        item["relevance_classification"],
                        item.get("relevance_reason_code"),
                    )
                )
            observed = "-".join(
                value for value in (item.get("first_observed"), item.get("last_observed")) if value
            )
            if observed:
                observations.add(observed)

        parts = ["TLP non précisé"]
        for (status, reason), roles in sorted(decisions.items()):
            role_label = "/".join(
                _reader_enum_label(role, _IOC_SOURCE_ROLE_LABELS, "source non précisée")
                for role in sorted(roles, key=lambda role: (role != "primary", role.casefold()))
            )
            decision = f"{status} ({role_label}"
            if reason:
                reason_label = _reader_enum_label(
                    reason,
                    _IOC_DISPOSITION_REASON_LABELS,
                    "motif non précisé",
                )
                decision += f"; {reason_label}"
            parts.append(decision + ")")
        if contexts:
            parts.append("Contexte : " + " / ".join(sorted(contexts, key=str.casefold)))
        if evidence:
            parts.append("Extrait cité : " + " / ".join(sorted(evidence, key=str.casefold)))
        if reliabilities:
            parts.append("Fiabilité : " + "/".join(sorted(reliabilities, key=str.casefold)))
        if relevance:
            parts.append("Pertinence : " + "/".join(sorted(relevance, key=str.casefold)))
        if observations:
            parts.append("Période d'observation : " + "/".join(sorted(observations)))
        return " · ".join(parts)

    ioc_lists_by_status: dict[str, dict[tuple[ArtifactType, str], dict[str, Any]]] = {
        "retained": {},
        "originals": {},
        "candidates": {},
    }
    ioc_group_priority = {"retained": 0, "originals": 1, "candidates": 2}
    ioc_group_owner: dict[tuple[ArtifactType, str], str] = {}
    ioc_origins: dict[tuple[ArtifactType, str], set[str]] = {}

    def record_ioc_origin(artifact_type: ArtifactType, normalized_value: str, origin: str) -> None:
        key = ioc_identity_key(normalized_value, artifact_type)
        ioc_origins.setdefault(key, set()).add(origin)

    def ioc_type_heading(artifact_type: ArtifactType, value: str) -> str:
        if artifact_type is ArtifactType.IP:
            try:
                return "IPv4" if ipaddress.ip_address(value).version == 4 else "IPv6"
            except ValueError:
                return "Adresses IP — format à vérifier"
        return {
            ArtifactType.DOMAIN: "Domaines",
            ArtifactType.URL: "URLs",
            ArtifactType.HASH: "Fichiers",
            ArtifactType.EMAIL: "Adresses e-mail",
            ArtifactType.FILENAME: "Noms de fichiers",
            ArtifactType.FILEPATH: "Chemins de fichiers",
        }.get(artifact_type, "Autres indicateurs")

    def matching_ioc_details(
        artifact_type: ArtifactType, normalized_value: str, source_id: UUID
    ) -> list[Any]:
        key = ioc_identity_key(normalized_value, artifact_type)[1]
        return [
            detail
            for detail in ioc_details
            if detail.artifact_type is artifact_type
            and ioc_identity_key(detail.normalized_value, artifact_type)[1] == key
            and source_id in detail.source_document_ids
        ]

    def add_ioc_list_item(
        status: str,
        *,
        artifact_type: ArtifactType,
        value: str,
        normalized_value: str,
        source_id: UUID,
        details: list[Any],
        qualification: str,
    ) -> None:
        display_value = defanged_ioc_value(value, normalized_value, artifact_type)
        if display_value is None:
            return
        key = ioc_identity_key(normalized_value, artifact_type)
        owner = ioc_group_owner.get(key)
        if owner is None or ioc_group_priority[status] < ioc_group_priority[owner]:
            if owner is not None:
                existing = ioc_lists_by_status[owner].pop(key, None)
                if existing is not None:
                    ioc_lists_by_status[status][key] = existing
            owner = status
            ioc_group_owner[key] = owner
        grouped = ioc_lists_by_status[owner]
        item = grouped.get(key)
        if item is None:
            item = {
                "artifact_type": artifact_type.value,
                "type_label": ioc_type_heading(artifact_type, normalized_value),
                "value": _breakable_typst_display_text(
                    display_value, interval=8, break_at_technical_separators=True
                ),
                "_source_ids": set(),
                "_evidence": {},
                "_draft_contexts": [],
                "_draft_references": [],
                "qualifications": set(),
                "indicator_status_label": _IOC_GROUP_STATUS_LABELS.get(
                    owner, "Statut d'indicateur non précisé"
                ),
            }
            grouped[key] = item
        else:
            item["indicator_status_label"] = _IOC_GROUP_STATUS_LABELS.get(
                owner, "Statut d'indicateur non précisé"
            )
        item["_source_ids"].add(source_id)
        item["qualifications"].add(qualification)
        for detail in details:
            if not detail.evidence_quote.strip():
                continue
            evidence_key = (detail.context, detail.evidence_quote)
            item["_evidence"].setdefault(source_id, {})[evidence_key] = detail

    for group in document.indicators:
        for indicator in group.indicators:
            record_ioc_origin(indicator.artifact_type, indicator.normalized_value, "article")
            for source_id in indicator.source_document_ids:
                add_ioc_list_item(
                    "retained",
                    artifact_type=indicator.artifact_type,
                    value=indicator.value,
                    normalized_value=indicator.normalized_value,
                    source_id=source_id,
                    details=matching_ioc_details(
                        indicator.artifact_type, indicator.normalized_value, source_id
                    ),
                    qualification="Indicateur retenu dans la publication.",
                )

    for group in original_indicator_groups:
        for indicator in group.indicators:
            record_ioc_origin(indicator.artifact_type, indicator.normalized_value, "original")
            for source_id in indicator.source_document_ids:
                details = matching_ioc_details(
                    indicator.artifact_type, indicator.normalized_value, source_id
                )
                verified = [
                    detail
                    for detail in details
                    if detail.disposition is PublicationIOCDisposition.RETAINED
                    and detail.disposition_reason == "subject_relation_demonstrated"
                    and detail.evidence_quote.strip()
                ]
                add_ioc_list_item(
                    "originals",
                    artifact_type=indicator.artifact_type,
                    value=indicator.value,
                    normalized_value=indicator.normalized_value,
                    source_id=source_id,
                    details=verified or details,
                    qualification=(
                        "Association au sujet étayée par l'extrait cité."
                        if verified
                        else "Association au sujet non démontrée dans la source."
                    ),
                )

    for detail in ioc_details:
        if detail.disposition is not PublicationIOCDisposition.UNCERTAIN:
            continue
        record_ioc_origin(detail.artifact_type, detail.normalized_value, "candidate")
        for source_id in detail.source_document_ids:
            add_ioc_list_item(
                "candidates",
                artifact_type=detail.artifact_type,
                value=detail.value,
                normalized_value=detail.normalized_value,
                source_id=source_id,
                details=[detail],
                qualification=(
                    "Piste non confirmée : "
                    + _reader_enum_label(
                        detail.disposition_reason,
                        _IOC_DISPOSITION_REASON_LABELS,
                        "motif non précisé",
                    )
                    + "."
                ),
            )

    for draft_ioc in draft_iocs:
        status = draft_ioc.status
        list_key = ioc_identity_key(draft_ioc.normalized_value, draft_ioc.artifact_type)
        record_ioc_origin(
            draft_ioc.artifact_type,
            draft_ioc.normalized_value,
            "original" if status == "originals" else "candidate",
        )
        display_value = defanged_ioc_value(
            draft_ioc.value, draft_ioc.normalized_value, draft_ioc.artifact_type
        )
        if display_value is None:
            continue
        owner = ioc_group_owner.get(list_key)
        if owner is None or ioc_group_priority[status] < ioc_group_priority[owner]:
            if owner is not None:
                existing = ioc_lists_by_status[owner].pop(list_key, None)
                if existing is not None:
                    ioc_lists_by_status[status][list_key] = existing
            owner = status
            ioc_group_owner[list_key] = owner
        grouped = ioc_lists_by_status[owner]
        draft_ioc_item = grouped.get(list_key)
        if draft_ioc_item is None:
            draft_ioc_item = {
                "artifact_type": draft_ioc.artifact_type.value,
                "type_label": ioc_type_heading(draft_ioc.artifact_type, draft_ioc.normalized_value),
                "value": _breakable_typst_display_text(
                    display_value, interval=8, break_at_technical_separators=True
                ),
                "_source_ids": set(),
                "_evidence": {},
                "_draft_contexts": [],
                "_draft_references": [],
                "qualifications": set(),
                "indicator_status_label": _IOC_GROUP_STATUS_LABELS.get(
                    owner, "Statut d'indicateur non précisé"
                ),
            }
            grouped[list_key] = draft_ioc_item
        else:
            draft_ioc_item["indicator_status_label"] = _IOC_GROUP_STATUS_LABELS.get(
                owner, "Statut d'indicateur non précisé"
            )
        draft_ioc_item["_draft_contexts"].append(draft_ioc.context)
        opinion_cited_finding_ids.update(draft_ioc.finding_refs)
        provenance_context = (
            f"Indicateur découvert dans cette analyse : {display_value}"
            if draft_ioc.status == "originals"
            else f"Piste à vérifier : {display_value}"
        )
        draft_ioc_item["_draft_references"].extend(
            collect_opinion_references(
                provenance_context,
                "finding",
                draft_ioc.finding_refs,
            )
        )
        draft_ioc_item["_draft_references"].extend(
            collect_opinion_references(
                provenance_context,
                "evidence",
                draft_ioc.observation_refs,
            )
        )
        draft_ioc_item["qualifications"].add(draft_ioc.qualification)

        draft_ioc_row = ensure_ioc_row(
            draft_ioc.artifact_type, display_value, draft_ioc.normalized_value
        )
        if draft_ioc_row is not None:
            draft_ioc_row["statuses"].add(
                "Indicateur découvert dans cette analyse — constat étayé"
                if status == "originals"
                else "Piste non confirmée"
            )
            draft_ioc_row["_draft_contexts"].append(draft_ioc.context)
            reference_count = len(draft_ioc.finding_refs) + len(draft_ioc.observation_refs)
            draft_ioc_row["_draft_references"].extend(
                draft_ioc_item["_draft_references"][-reference_count:]
            )

    def project_ioc_list_groups(status: str) -> list[dict[str, Any]]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        items = sorted(
            ioc_lists_by_status[status].values(),
            key=lambda item: (item["type_label"], item["value"]["text"].casefold()),
        )
        for item in items:
            if brief_document and item["artifact_type"] in {
                ArtifactType.FILENAME.value,
                ArtifactType.FILEPATH.value,
            }:
                continue
            source_ids = sorted(item.pop("_source_ids"), key=lambda value: str(value))
            item["source_refs"] = [
                {
                    "number": reference_number_by_source_id[source_id],
                    "target_id": reference_target_by_source_id[source_id],
                }
                for source_id in source_ids
                if source_id in reference_number_by_source_id
            ]
            evidence_rows = []
            evidence_by_source = item.pop("_evidence")
            for source_id in source_ids:
                for evidence_detail in evidence_by_source.get(source_id, {}).values():
                    evidence_rows.append(
                        {
                            "source_number": reference_number_by_source_id.get(source_id),
                            "source_target": reference_target_by_source_id.get(source_id),
                            "context": abbreviated(evidence_detail.context, 180),
                            "quote": abbreviated(evidence_detail.evidence_quote, 56),
                            "quote_sha256": _breakable_typst_display_text(
                                hashlib.sha256(
                                    evidence_detail.evidence_quote.encode("utf-8")
                                ).hexdigest(),
                                interval=8,
                                break_at_technical_separators=True,
                            ),
                        }
                    )
            item["evidence"] = evidence_rows
            item["context"] = " / ".join(dict.fromkeys(item.pop("_draft_contexts")))
            item["draft_refs"] = list(
                {
                    (reference["kind"], reference["reference_id"]): reference
                    for reference in item.pop("_draft_references")
                }.values()
            )
            item["qualification"] = "; ".join(sorted(item.pop("qualifications"), key=str.casefold))
            item["relationship_status_label"] = item["qualification"]
            grouped.setdefault(item["type_label"], []).append(item)
        return [{"heading": heading, "items": values} for heading, values in grouped.items()]

    ioc_body = {
        "source_indicators": project_ioc_list_groups("retained"),
        "original_indicators": project_ioc_list_groups("originals"),
        "candidate_indicators": project_ioc_list_groups("candidates"),
        "omitted_invalid_url_count": len(omitted_invalid_urls),
    }

    # Keep the detailed inventory available to opinion previews, where the
    # legacy technical annex remains part of the document contract. Article and
    # brief PDFs do not render this section.
    ioc_rows: list[dict[str, Any]] = []
    for ioc_key, ioc_detail_row in sorted(
        ioc_by_key.items(),
        key=lambda item: (item[1]["type"], item[1]["value"].casefold()),
    ):
        context_summary = compact_ioc_provenance(ioc_detail_row)
        hash_context_summary = None
        if ioc_detail_row["type"] == ArtifactType.HASH.value:
            context_summary = abbreviated(context_summary, 120)
            contexts = tuple(
                dict.fromkeys(
                    item["context"] for item in ioc_detail_row["provenance"] if item.get("context")
                )
            )
            hash_context_summary = abbreviated(" / ".join(contexts), 36)
        origins = ioc_origins.get(ioc_key, set())
        indicator_status_label = (
            "Documenté par l'article"
            if "article" in origins
            else "Indicateur découvert dans cette analyse"
            if "original" in origins
            else "Piste non confirmée"
        )
        draft_contexts = tuple(dict.fromkeys(ioc_detail_row.pop("_draft_contexts")))
        draft_references = ioc_detail_row.pop("_draft_references")
        if draft_contexts:
            context_summary += " · Contexte du constat : " + " / ".join(draft_contexts)
        source_ids = sorted(ioc_detail_row.pop("_source_ids"), key=str)
        ioc_detail_row.pop("_provenance_keys")
        ioc_detail_row.pop("provenance")
        statuses = sorted(ioc_detail_row.pop("statuses"), key=str.casefold)
        source_links = []
        source_refs = []
        for source_id in source_ids:
            source = source_for(source_id)
            citation_number = reference_number_by_source_id.get(source_id)
            source_links.append(
                {
                    "label": source.title or source.publisher or source.canonical_url,
                    "url": source.canonical_url,
                }
            )
            if citation_number is not None:
                source_refs.append(
                    {
                        "number": citation_number,
                        "url": source.canonical_url,
                        "target_id": reference_target_by_source_id[source_id],
                    }
                )
        ioc_detail_row.update(
            {
                "source_role": ", ".join(
                    sorted(ioc_detail_row["roles"], key=lambda role: str(role).casefold())
                ),
                "roles": sorted(ioc_detail_row["roles"], key=lambda role: str(role).casefold()),
                "status": ", ".join(statuses),
                "status_label": ", ".join(statuses),
                "indicator_status_label": indicator_status_label,
                "indicator_status_short_label": (
                    "Article"
                    if "article" in origins
                    else "Analyse"
                    if "original" in origins
                    else "Piste"
                ),
                "relationship_status_label": ", ".join(statuses),
                "relationship_status_short_label": (
                    statuses[0] if len(statuses) == 1 else "Plusieurs statuts"
                ),
                "status_reason": "",
                "source_urls": source_links,
                "source_refs": source_refs,
                "context_summary": context_summary,
                "hash_context_summary": hash_context_summary,
                "value_spans": _breakable_typst_display_text(
                    ioc_detail_row["value"],
                    interval=8,
                    break_at_technical_separators=True,
                ),
                "context_summary_spans": _breakable_typst_display_text(
                    context_summary,
                    interval=24,
                    break_at_technical_separators=True,
                ),
                "hash_context_summary_spans": (
                    _breakable_typst_display_text(
                        hash_context_summary,
                        interval=20,
                        break_at_technical_separators=True,
                    )
                    if hash_context_summary is not None
                    else None
                ),
                "draft_refs": list(
                    {
                        (reference["kind"], reference["reference_id"]): reference
                        for reference in draft_references
                    }.values()
                ),
            }
        )
        ioc_rows.append(ioc_detail_row)

    ioc_group_titles = {
        "network": "Réseau — domaines, adresses IP, URL et courriels",
        "hashes": "Fichiers — empreintes cryptographiques",
        "files": "Fichiers — noms et chemins",
        "other": "Autres identifiants techniques",
    }
    grouped_ioc_rows: dict[str, list[dict[str, Any]]] = {key: [] for key in ioc_group_titles}
    for projected_ioc_row in ioc_rows:
        artifact_type = ArtifactType(projected_ioc_row["type"])
        group_key = (
            "network"
            if artifact_type
            in {ArtifactType.DOMAIN, ArtifactType.IP, ArtifactType.URL, ArtifactType.EMAIL}
            else "hashes"
            if artifact_type is ArtifactType.HASH
            else "files"
            if artifact_type in {ArtifactType.FILENAME, ArtifactType.FILEPATH}
            else "other"
        )
        projected_ioc_row["type_label"] = (
            "Fichiers" if artifact_type is ArtifactType.HASH else artifact_type.value
        )
        projected_ioc_row["group_label"] = ioc_group_titles[group_key]
        projected_ioc_row["source_numbers"] = ", ".join(
            f"[{ref['number']}]" for ref in projected_ioc_row["source_refs"]
        )
        grouped_ioc_rows[group_key].append(projected_ioc_row)
    ioc_row_groups = [
        {"heading": ioc_group_titles[key], "rows": grouped_ioc_rows[key]}
        for key in ioc_group_titles
        if grouped_ioc_rows[key]
    ]
    original_publishers = sorted(
        {
            (sources_by_id[source_id].publisher or "").strip()
            or (sources_by_id[source_id].canonical_url.partition("://")[2].split("/", 1)[0])
            for group in original_indicator_groups
            for indicator in group.indicators
            for source_id in indicator.source_document_ids
            if source_id in sources_by_id
        },
        key=str.casefold,
    )
    original_indicator_note = (
        "Le lien avec le sujet n\u2019est pas démontré. Sources : "
        f"{'; '.join(original_publishers)}."
        if original_publishers
        else "Le lien avec le sujet n\u2019est pas démontré."
    )

    for reference_row in source_references:
        reference_row.pop("_source_id", None)
        reference_row.pop("_source_ids", None)

    reference_section: dict[str, Any] = {
        "type": "references",
        "entries": source_references,
        # Kept as an additive alias for already-published V5/V6 payload readers.
        "timeline": list(legacy_reference_rows),
        "blocks": reference_blocks,
        "sources": sources,
    }
    content_sections: list[dict[str, Any]] = [reference_section]
    timeline_figure = (
        build_publication_timeline_figure(publication_v5)
        if isinstance(publication_v5, PublicationDocumentV5)
        and not (
            draft_preview is not None
            and draft_preview.synthesis is not None
            and draft_preview.synthesis.timeline
        )
        else None
    )
    expected_section_types = publication_content_section_types(
        value,
        include_brief_chronology=include_brief_chronology,
        brief_timeline_policy_version=brief_timeline_policy_version,
    )
    reference_section["show_heading"] = bool(
        reference_entries or sources or "chronology" in expected_section_types
    )
    if timeline_figure is not None:
        timeline_figure = {
            "figure_id": timeline_figure["figure_id"],
            "title": "Événements datés",
            "caption": "Dates reprises des événements cités dans les sources.",
            "publication_sha256": timeline_figure["publication_sha256"],
            "events": [
                {
                    "date": event["date"],
                    "text": event["text"],
                    "source_refs": source_links_for_ids(
                        source["source_document_id"] for source in event["sources"]
                    ),
                }
                for event in timeline_figure["events"]
            ],
        }

    chronology = timeline
    # ARTICLE timelines use article_format. Direct BRIEF projections keep the
    # legacy section shape; edition rendering opts back into its chronology row.
    if "chronology" in expected_section_types:
        chronology_section: dict[str, Any] = {
            "type": "chronology",
            "heading": "Chronologie",
            "timeline": chronology,
        }
        if timeline_figure is not None:
            chronology_section["derived_timeline_figure"] = timeline_figure
        content_sections.append(chronology_section)
    content_sections.append({"type": "synthesis", "blocks": body_blocks})
    investigation_chain_figure = (
        build_investigation_chain_figure(publication_v6) if publication_v6 is not None else None
    )
    if investigation_chain_figure is not None:
        investigation_chain_figure = {
            "figure_id": investigation_chain_figure["figure_id"],
            "title": "Références de l'avis",
            "caption": "Les appels du texte renvoient aux identifiants canoniques de l'annexe.",
            "opinion_id": investigation_chain_figure["opinion_id"],
            "opinion_version": investigation_chain_figure["opinion_version"],
            "opinion_sha256": investigation_chain_figure["opinion_sha256"],
            "base_publication_sha256": investigation_chain_figure["base_publication_sha256"],
            "rows": [
                {
                    "finding_refs": [
                        opinion_citation("finding", UUID(reference["id"]))
                        for reference in row["finding_refs"]
                    ],
                    "evidence_refs": [
                        opinion_citation("evidence", UUID(reference["id"]))
                        for reference in row["evidence_refs"]
                    ],
                }
                for row in investigation_chain_figure["rows"]
            ],
        }
    infrastructure_graph_figure = (
        build_investigation_graph_figure(publication_v5, infrastructure_graph)
        if isinstance(publication_v5, PublicationDocumentV5)
        else None
    )
    if infrastructure_graph_figure is not None:
        graph_nodes_by_id = {
            node["node_id"]: node for node in infrastructure_graph_figure.get("nodes", ())
        }
        for edge in infrastructure_graph_figure["edges"]:
            for side in ("source", "target"):
                node = graph_nodes_by_id.get(edge[f"{side}_node_id"])
                if (
                    node is not None
                    and node.get("kind") == InvestigationGraphNodeKind.FILE_SHA256.value
                ):
                    edge[f"{side}_value"] = "Fichier"
            edge["source_value_spans"] = _breakable_typst_display_text(
                edge["source_value"], interval=32, break_at_technical_separators=True
            )
            edge["target_value_spans"] = _breakable_typst_display_text(
                edge["target_value"], interval=32, break_at_technical_separators=True
            )
            edge["finding_refs"] = [
                opinion_citation("finding", UUID(reference_id))
                for reference_id in edge["finding_refs"]
            ]
            edge["evidence_refs"] = [
                opinion_citation("evidence", UUID(reference["observation_id"]))
                for reference in edge["evidence_refs"]
                if reference.get("observation_id") is not None
            ]
        if infrastructure_graph_media_ref is not None:
            if (
                infrastructure_graph_media_ref.expected_kind is not MediaAssetKind.DIAGRAM_SVG
                or infrastructure_graph_media_ref.expected_mime_type != "image/svg+xml"
                or infrastructure_graph_media_ref.expected_sha256 is None
                or infrastructure_graph_media_ref.expected_byte_size is None
            ):
                raise ValueError("Infrastructure graph media reference must be a pinned SVG")
            resolved_graph_media_ref = media_ref(
                asset_id=infrastructure_graph_media_ref.asset_id,
                expected_kind=infrastructure_graph_media_ref.expected_kind,
                expected_mime_type=infrastructure_graph_media_ref.expected_mime_type,
                expected_sha256=infrastructure_graph_media_ref.expected_sha256,
                expected_byte_size=infrastructure_graph_media_ref.expected_byte_size,
            )
            if resolved_graph_media_ref != infrastructure_graph_media_ref:
                raise ValueError("Infrastructure graph media path is not canonical")
            infrastructure_graph_figure["media_path"] = resolved_graph_media_ref.media_path
            infrastructure_graph_figure["svg_sha256"] = resolved_graph_media_ref.expected_sha256
    limitations: list[dict[str, Any]] = (
        [
            {
                "text": uncertainty.text,
                "source_urls": sorted(
                    {
                        sources_by_id[source_id].canonical_url
                        for source_id in uncertainty.source_document_ids
                        if source_id in sources_by_id
                    }
                ),
            }
            for uncertainty in draft_preview.synthesis.uncertainties
        ]
        if draft_preview is not None and draft_preview.synthesis is not None
        else []
    )
    limitation_source_urls = sorted(
        {url for limitation_item in limitations for url in limitation_item["source_urls"]}
    )
    limitation_source_numbers = {
        url: index for index, url in enumerate(limitation_source_urls, start=1)
    }
    for limitation_item in limitations:
        limitation_item["source_refs"] = [
            {"number": limitation_source_numbers[url], "url": url}
            for url in limitation_item["source_urls"]
        ]
    if "limitations" in expected_section_types:
        content_sections.append(
            {
                "type": "limitations",
                "heading": "Limites des preuves",
                "items": limitations,
                "source_list": [
                    {"number": index, "url": url}
                    for index, url in enumerate(limitation_source_urls, start=1)
                ],
            }
        )
    projected_opinion_section: dict[str, Any] | None = None
    opinion_figure_provenance: list[dict[str, Any]] = []
    attached_figure_ids = {item.asset_id for item in opinion.protocol_figures} if opinion else set()
    if "analyst_opinion" in expected_section_types:
        qualification_labels = {
            "fact": "Fait étayé",
            "inference": "Inférence de l'analyste",
            "hypothesis": "Hypothèse",
        }
        display_blocks: list[tuple[str, str, str, float, tuple[UUID, ...], tuple[UUID, ...]]] = []
        opinion_figures: tuple[OpinionProtocolFigureV1, ...] = ()
        unresolved_points: tuple[str, ...] = ()
        if opinion is None:
            pass
        elif rendered_opinion is not None:
            for rendered_block in rendered_opinion.blocks:
                display_blocks.append(
                    (
                        rendered_block.heading,
                        normalize_opinion_text(rendered_block.block_type, rendered_block.text),
                        rendered_block.qualification.value,
                        rendered_block.certainty,
                        rendered_block.finding_refs,
                        rendered_block.evidence_refs,
                    )
                )
            opinion_figures = tuple(
                item
                for item in rendered_opinion.protocol_figures
                if item.asset_id in attached_figure_ids
            )
            unresolved_points = rendered_opinion.unresolved_points
        else:
            for opinion_block in opinion.renderable_blocks:
                display_blocks.append(
                    (
                        _OPINION_BLOCK_HEADINGS[opinion_block.block_type],
                        normalize_opinion_text(opinion_block.block_type, opinion_block.text),
                        opinion_block.qualification.value,
                        opinion_block.certainty,
                        opinion_block.finding_refs,
                        opinion_block.evidence_refs,
                    )
                )
            opinion_figures = opinion.protocol_figures
            unresolved_points = opinion.unresolved_points
        visible_opinion_figures = tuple(
            item
            for item in opinion_figures
            if item.compiler_policy_version == PROTOCOL_DIAGRAM_FIGURE_POLICY_VERSION
            or draft_preview is not None
        )
        visible_operator_figures = opinion.operator_figures if opinion is not None else ()
        opinion_figure_provenance.extend(
            {
                "kind_label": _PROTOCOL_FIGURE_TITLES[item.kind.value],
                "asset_id": str(item.asset_id),
                "model_sha256": item.model_sha256,
                "spec_sha256": item.spec_sha256,
                "asset_sha256": item.asset_sha256,
                "preview_sha256": item.preview_sha256,
                "pin_sha256": item.pin_sha256,
                "compiler_name": item.compiler_name,
                "compiler_version": item.compiler_version,
                "compiler_policy_version": item.compiler_policy_version,
                "field_evidence": [evidence.to_payload() for evidence in item.field_evidence],
            }
            for item in opinion_figures
        )
        # The reader templates render this dated timeline as a rail, not a figure caption.
        next_figure_number = figure_number
        if investigation_chain_figure is not None:
            investigation_chain_figure["figure_number"] = (
                next_figure_number
                + len(visible_opinion_figures)
                + len(visible_operator_figures)
                + 1
            )
        if infrastructure_graph_figure is not None:
            infrastructure_graph_figure["figure_number"] = (
                next_figure_number
                + len(visible_opinion_figures)
                + len(visible_operator_figures)
                + (1 if investigation_chain_figure is not None else 0)
                + 1
            )
        projected_opinion_blocks: list[dict[str, Any]] = []
        for index, (
            heading,
            text,
            qualification,
            _certainty,
            finding_refs,
            evidence_refs,
        ) in enumerate(display_blocks):
            opinion_cited_finding_ids.update(finding_refs)
            context_label = f"Bloc 1.{index + 1} — {heading}"
            projected_opinion_blocks.append(
                {
                    "number": f"1.{index + 1}",
                    "heading": heading,
                    "text": text,
                    "text_spans": _opinion_text_spans(
                        text,
                        parse_fenced_code=True,
                        known_iocs=opinion_refang_replacements,
                    ),
                    "pipe_table": _opinion_pipe_table(text),
                    "qualification": qualification,
                    "qualification_label": qualification_labels[qualification],
                    "finding_refs": collect_opinion_references(
                        context_label, "finding", finding_refs
                    ),
                    "evidence_refs": collect_opinion_references(
                        context_label, "evidence", evidence_refs
                    ),
                }
            )

        projected_opinion_section = {
            "type": "analyst_opinion",
            # Reader-facing label, matching the CHP noteAnalyste title used by
            # the Typst templates and the extracted PDF text.
            "heading": "Note de l'analyste",
            "blocks": projected_opinion_blocks,
            "unresolved_points": list(unresolved_points),
            "unresolved_point_render_data": [
                {
                    "text": point,
                    "text_spans": _opinion_text_spans(
                        point,
                        parse_fenced_code=True,
                        known_iocs=opinion_refang_replacements,
                    ),
                }
                for point in unresolved_points
            ],
            "unanchored_observations": unanchored_observations,
            "has_anchored_observations": any(notes_by_anchor.values()),
        }
        if investigation_chain_figure is not None:
            projected_opinion_section["investigation_chain_figure"] = investigation_chain_figure
        if infrastructure_graph_figure is not None:
            projected_opinion_section["infrastructure_graph_figure"] = infrastructure_graph_figure
        if visible_operator_figures:
            projected_opinion_section["operator_figures"] = [
                {
                    "type": "figure",
                    "key": f"operator-screenshot-{figure.screenshot_id}",
                    "title": "Capture de l’opérateur",
                    "caption": figure.caption,
                    "status_label": "Capture fournie par l’opérateur · non probante",
                    "provenance": figure.provenance,
                    "probative": False,
                    "sha256": figure.sha256,
                    "author_id": figure.author_id,
                    "uploaded_at": figure.uploaded_at.isoformat(),
                    "figure_number": next_figure_number + len(visible_opinion_figures) + index,
                    "media_path": media_ref(
                        asset_id=figure.asset_id,
                        expected_kind=MediaAssetKind.OPERATOR_SCREENSHOT,
                        expected_mime_type=figure.mime_type,
                        expected_sha256=figure.sha256,
                        expected_byte_size=figure.byte_size,
                    ).media_path,
                }
                for index, figure in enumerate(visible_operator_figures, start=1)
            ]
        if visible_opinion_figures:

            def project_protocol_figure(
                index: int, protocol_figure: OpinionProtocolFigureV1
            ) -> dict[str, Any]:
                title, caption, status_label = _protocol_figure_brief(
                    protocol_figure,
                    is_draft_preview=draft_preview is not None,
                )
                return {
                    "type": "diagram",
                    "key": f"protocol-{protocol_figure.kind.value}",
                    "title": title,
                    "caption": caption,
                    "status_label": status_label,
                    "show_title": True,
                    "legacy_renderer": (
                        protocol_figure.compiler_policy_version
                        != PROTOCOL_DIAGRAM_FIGURE_POLICY_VERSION
                        and draft_preview is None
                    ),
                    "media_path": media_ref(
                        asset_id=protocol_figure.asset_id,
                        expected_kind=MediaAssetKind.DIAGRAM_SVG,
                        expected_mime_type="image/svg+xml",
                        expected_sha256=protocol_figure.asset_sha256,
                        expected_byte_size=None,
                    ).media_path,
                    # Keep canonical provenance fields in render-data; the template
                    # does not print them in the reader-facing figure.
                    "model_sha256": protocol_figure.model_sha256,
                    "spec_sha256": protocol_figure.spec_sha256,
                    "asset_sha256": protocol_figure.asset_sha256,
                    "preview_sha256": protocol_figure.preview_sha256,
                    "pin_sha256": protocol_figure.pin_sha256,
                    "compiler_name": protocol_figure.compiler_name,
                    "compiler_version": protocol_figure.compiler_version,
                    "compiler_policy_version": protocol_figure.compiler_policy_version,
                    "field_evidence": [
                        item.to_payload() for item in protocol_figure.field_evidence
                    ],
                    "figure_number": next_figure_number + index,
                }

            projected_opinion_section["protocol_figures"] = [
                project_protocol_figure(index, protocol_figure)
                for index, protocol_figure in enumerate(visible_opinion_figures, start=1)
            ]
        if not (
            projected_opinion_blocks
            or unresolved_points
            or unanchored_observations
            or investigation_chain_figure is not None
            or infrastructure_graph_figure is not None
            or visible_opinion_figures
            or visible_operator_figures
        ):
            projected_opinion_section = None
    if notes_with_content_blocks:
        _finalize_note_block_references(
            notes_with_content_blocks,
            element_blocks=element_blocks_by_key,
            protocol_figures=(
                projected_opinion_section.get("protocol_figures", ())
                if projected_opinion_section is not None
                else ()
            ),
        )
    if projected_opinion_section is not None:
        content_sections.append(projected_opinion_section)
    implant_material_rows: list[dict[str, Any]] = []
    implant_materials_section = opinion.implant_materials_section if opinion is not None else None
    if opinion is not None and opinion.implant_materials:
        material_labels = {
            "rc4_key": "Clé RC4",
            "aes_key": "Clé AES",
            "passphrase": "Phrase de passe",
            "xor_scheme": "Schéma XOR",
            "attacker_github_c2_token": "Jeton GitHub de l'attaquant (C2)",
            "other": "Autre matériel d'implant",
        }
        for material in opinion.implant_materials:
            implant_material_rows.append(
                {
                    "type": material.type.value,
                    "type_label": material_labels[material.type.value],
                    "value": material.value,
                    "role": material.role,
                    "sample_location": material.sample_location,
                    "evidence_ref": opinion_citation("evidence", material.evidence_observation_id),
                }
            )
            if not brief_document:
                implant_material_rows[-1]["sample_sha256"] = material.sample_sha256
        content_sections.append(
            {
                "type": "technical_materials",
                "heading": "Matériel cryptographique et identifiants de l'implant",
                "attacker_identifier_note": (
                    "Les identifiants C2 de l'attaquant sont des observables passifs; "
                    "ils ne servent jamais à l'authentification."
                ),
                "editorial_text": (
                    implant_materials_section.text
                    if implant_materials_section is not None
                    else None
                ),
                "items": implant_material_rows,
            }
        )
    if detection is not None and "detection" in expected_section_types:
        content_sections.append(_publication_detection_section(detection))
    if "ioc" in expected_section_types:
        content_sections.append({"type": "ioc", **ioc_body})
    if "technical_annex" in expected_section_types:
        technical_annex: dict[str, Any] = {
            "type": "technical_annex",
            "ioc_rows": ioc_rows,
            "ioc_row_groups": ioc_row_groups,
            "original_indicator_note": original_indicator_note,
            "opinion_refs": _opinion_traceability_refs(
                opinion_provenance_entries,
                opinion_cited_finding_ids,
                finding_version_logical_ids,
            ),
            "implant_identifier_rows": [
                item for item in implant_material_rows if item["type"] == "attacker_github_c2_token"
            ],
        }
        if opinion_figure_provenance:
            technical_annex["protocol_figure_provenance"] = opinion_figure_provenance
        content_sections.append(technical_annex)
    reader_sections: list[dict[str, Any]] = []
    for content_section in content_sections:
        section_type = content_section.get("type")
        if section_type in {"technical_annex", "provenance", "publication_provenance"} and (
            brief_document or not opinion_document
        ):
            continue
        if section_type == "chronology" and not (
            (opinion_document and not brief_document)
            or (brief_document and include_brief_chronology)
        ):
            continue
        if section_type == "ioc" and brief_document:
            reader_sections.append(_statusless_brief_ioc_section(content_section))
        elif opinion_document:
            reader_sections.append(content_section)
        else:
            clean_section = _strip_render_provenance(content_section)
            if isinstance(clean_section, dict):
                reader_sections.append(clean_section)
    # Legacy projection consumers index every section's block list directly.
    # Empty defaults are additive; renderers still decide visibility by type.
    for projected_section in reader_sections:
        projected_section.setdefault("blocks", [])

    return TypstPublicationModelV2(
        title=document.title,
        content_sections=reader_sections,
        media_refs=tuple(media_refs_by_id.values()),
        article_format=article_format_render,
        article_overview=(article_overview_render if article_format_render is None else None),
        draft_watermark=("BROUILLON NON APPROUVÉ" if draft_preview is not None else None),
        media_refang_iocs=refang_replacements,
    )


class TemplateBundleInvalidError(ValueError):
    """Raised when the renderer manifest or one of its listed files is invalid."""


def _load_renderer_manifest(
    chp_typst_root: Path, manifest_name: str = _PUBLICATION_RENDERER_MANIFEST
) -> tuple[Path, str, tuple[str, ...]]:
    """Read one renderer manifest, returning (resolved root, version, files)."""
    try:
        root = chp_typst_root.resolve(strict=True)
    except OSError as exc:
        raise TemplateBundleInvalidError(
            f"Typst template root is missing or unreadable: {chp_typst_root}"
        ) from exc
    if not root.is_dir():
        raise TemplateBundleInvalidError(f"Typst template root is not a directory: {root}")

    manifest_relative_path = PurePosixPath(manifest_name)
    if (
        manifest_relative_path.is_absolute()
        or "\\" in manifest_name
        or ".." in manifest_relative_path.parts
        or len(manifest_relative_path.parts) != 1
    ):
        raise TemplateBundleInvalidError("Typst renderer manifest name must be a relative filename")
    manifest_path = root / manifest_name
    try:
        manifest = json.loads(manifest_path.read_bytes())
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise TemplateBundleInvalidError(
            f"Typst renderer manifest is missing or invalid: {manifest_path}"
        ) from exc
    if not isinstance(manifest, dict):
        raise TemplateBundleInvalidError("Typst renderer manifest must be a JSON object")
    template_version = manifest.get("template_version")
    files = manifest.get("files")
    if not isinstance(template_version, str) or not template_version.strip():
        raise TemplateBundleInvalidError(
            "Typst renderer manifest requires a non-empty template_version"
        )
    if not isinstance(files, list) or any(
        not isinstance(path, str) or not path.strip() for path in files
    ):
        raise TemplateBundleInvalidError(
            "Typst renderer manifest files must be a list of non-empty relative paths"
        )
    if len(set(files)) != len(files):
        raise TemplateBundleInvalidError("Typst renderer manifest contains duplicate file paths")
    return root, template_version, tuple(files)


def load_template_bundle(
    chp_typst_root: Path,
    *,
    manifest_name: str = _PUBLICATION_RENDERER_MANIFEST,
) -> TypstTemplateBundle:
    """Read and hash the exact manifest-listed template bytes in one operation."""
    root, template_version, files = _load_renderer_manifest(chp_typst_root, manifest_name)
    resolved_files = resolve_bundle_files(root, files, error=TemplateBundleInvalidError)
    contents: list[TemplateFile] = []
    for relative_path, source_path in resolved_files:
        try:
            content = source_path.read_bytes()
        except OSError as exc:
            raise TemplateBundleInvalidError(
                f"Manifest-listed file cannot be read: {relative_path!r}"
            ) from exc
        contents.append(TemplateFile(relative_path=relative_path, content=content))
    return TypstTemplateBundle(
        template_version=template_version,
        sha256=hash_bundle_contents(tuple((file.relative_path, file.content) for file in contents)),
        files=tuple(contents),
    )


def compute_template_bundle_hash(
    chp_typst_root: Path,
    *,
    manifest_name: str = _PUBLICATION_RENDERER_MANIFEST,
) -> tuple[str, str]:
    """Return the manifest version and stable hash of exactly its listed files."""
    bundle = load_template_bundle(chp_typst_root, manifest_name=manifest_name)
    return bundle.template_version, bundle.sha256


def _is_full_date_text(date_text: str, event_date: date) -> bool:
    """Whether the text is just another rendering of the exact day (any language)."""
    numbers = {int(token) for token in re.findall(r"\d+", date_text)}
    return event_date.year in numbers and event_date.day in numbers


def _display_date(date_text: str | None, event_date: date | None) -> str:
    # A coarser label ("début janvier") is preserved; a full-date rendering in
    # another language is replaced by the French rendering of the exact date.
    if (
        date_text
        and (event_date is None or date_text != event_date.isoformat())
        and (event_date is None or not _is_full_date_text(date_text, event_date))
    ):
        return date_text
    if event_date is not None:
        day = "1er" if event_date.day == 1 else str(event_date.day)
        return f"{day} {_FRENCH_MONTH_NAMES[event_date.month - 1]} {event_date.year}"
    # The render-data contract requires text, and blank preserves the absence
    # of a date instead of inventing one.
    return ""


def _brief_render_timeline_sort_key(
    event_date: date | None,
    date_text: str | None,
) -> tuple[int, int, int, int]:
    month_date = brief_month_precision_date(date_text) if event_date is None else None
    sort_date = event_date or month_date or date.max
    month_only = month_date is not None
    return (
        sort_date.year,
        sort_date.month,
        int(month_only),
        0 if month_only else sort_date.day,
    )


def _timeline_source_urls(
    evidence_refs: tuple[PublicationEvidenceRefV1, ...],
    sources_by_id: Mapping[UUID, PublicationSourceV1],
) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()
    for evidence_ref in evidence_refs:
        source = sources_by_id.get(evidence_ref.source_document_id)
        if source is None:
            raise ValueError(
                "Timeline evidence references an unknown source document: "
                f"{evidence_ref.source_document_id}"
            )
        if source.canonical_url not in seen:
            seen.add(source.canonical_url)
            urls.append(source.canonical_url)
    return urls


def _table_block(table: PublicationTableV1) -> dict[str, Any]:
    block: dict[str, Any] = {
        "type": "table",
        "key": table.key,
        "title": table.title,
        "caption": table.caption,
        "columns": [column.label for column in table.columns],
        "column_weights": _table_column_weights(table),
        "rows": [list(row.cells) for row in table.rows],
    }
    if len(table.columns) > 2:
        block["card_display_cells"] = [
            [
                _component_path_display_text(cell) if "/" in cell or "\\" in cell else None
                for cell in row.cells
            ]
            for row in table.rows
        ]
    return block


def _component_path_display_text(value: str) -> dict[str, Any]:
    """Allow wrapping between path components while keeping each name intact."""
    chunks = re.split(r"(?<=[/\\])", value)
    if len(chunks) < 2:
        return {"text": value, "break_chunks": []}
    return {
        "text": value,
        "break_chunks": chunks,
        "break_after": [True] * (len(chunks) - 1),
    }


def _table_column_weights(table: PublicationTableV1) -> list[float]:
    """Use bounded Typst fractions that leave room for column labels and wider fields."""
    weights: list[float] = []
    for index, column in enumerate(table.columns):
        values = [column.label, *(row.cells[index] for row in table.rows)]
        longest = max((len(value.strip()) for value in values), default=1)
        label_floor = len(column.label.strip()) / 8
        weight = min(2.4, max(0.8, label_floor, longest / 16))
        weights.append(round(weight, 2))
    return weights


def _diagram_block(
    diagram: PublicationDiagramV1,
    media_ref_factory: Callable[..., TypstMediaRef],
) -> dict[str, Any]:
    media = media_ref_factory(
        asset_id=diagram.asset_id,
        expected_kind=MediaAssetKind.DIAGRAM_SVG,
        expected_mime_type="image/svg+xml",
        expected_sha256=None,
        expected_byte_size=None,
    )
    return {
        "type": "diagram",
        "key": diagram.key,
        "title": diagram.title,
        "caption": diagram.caption,
        "media_path": media.media_path,
    }


_PROTOCOL_FIGURE_TITLES = {
    "sequence": "Séquence réseau du protocole",
    "state_machine": "Machine à états du protocole",
    "message_format": "Format de message du protocole",
}
_PROTOCOL_FIGURE_EVIDENCE_LABELS = {
    "ARTICLE_DOCUMENTED": "documenté, non observé",
    "STATIC_INFERENCE": "inférence statique",
    "SANDBOX_CAPTURE_OBSERVED": "observation d'une capture isolée",
    "HYPOTHETICAL": "hypothèse",
    "VERIFIED_ON_HOLDOUT": "validé sur un jeu de contrôle",
}


def _protocol_figure_brief(
    protocol_figure: OpinionProtocolFigureV1,
    *,
    is_draft_preview: bool,
) -> tuple[str, str, str | None]:
    caption_lines = [line.strip() for line in protocol_figure.caption.splitlines() if line.strip()]

    def reader_caption(lines: list[str]) -> str:
        caption_text = "\n".join(lines).replace(
            "ARTICLE_DOCUMENTED — documenté, non observé",
            "documenté, non observé",
        )
        caption_text = caption_text.replace("Proof levels:", "Niveaux de preuve :")
        caption_text = caption_text.replace("Limits:", "Limites :")
        for enum_value, label in _PROTOCOL_FIGURE_EVIDENCE_LABELS.items():
            caption_text = caption_text.replace(enum_value, label)
        return caption_text

    source_title = caption_lines[0].rstrip(".") if caption_lines else ""
    has_legacy_proof_metadata = any(line.startswith("Limits: ") for line in caption_lines) and any(
        line.startswith("Proof levels: ") for line in caption_lines
    )
    title_prefix = _PROTOCOL_FIGURE_TITLES[protocol_figure.kind.value]

    if protocol_figure.compiler_policy_version != PROTOCOL_DIAGRAM_FIGURE_POLICY_VERSION:
        if is_draft_preview:
            proof_lines = [
                line
                for line in caption_lines
                if line.casefold().startswith(
                    ("niveau de preuve :", "proof levels:", "limits:", "limites :")
                )
            ]
            return title_prefix, reader_caption(proof_lines), None
        source_title = source_title.partition(". ")[0].rstrip(".").strip()
        title = f"{title_prefix} — {source_title}" if source_title else title_prefix
        return title, "", None

    if not has_legacy_proof_metadata:
        caption_content = caption_lines
        if caption_content and caption_content[0].casefold() == title_prefix.casefold():
            caption_content = caption_content[1:]
        return title_prefix, reader_caption(caption_content), None

    proof_line = next(
        line.removeprefix("Proof levels: ")
        for line in caption_lines
        if line.startswith("Proof levels: ")
    )
    raw_limit_line = next(
        line.removeprefix("Limits: ") for line in caption_lines if line.startswith("Limits: ")
    )
    limit_parts = [part.strip() for part in raw_limit_line.split(";")]
    limit_index = (
        1
        if len(limit_parts) > 1
        and ("ARTICLE_DOCUMENTED" in proof_line or proof_line == "INSUFFICIENT_EVIDENCE")
        else 0
    )
    limit_line = limit_parts[min(limit_index, len(limit_parts) - 1)]
    proof_levels = proof_line.partition(" — ")[0]
    raw_levels = proof_levels.removeprefix("Niveau de preuve : ").removeprefix("Proof levels: ")
    displayed_levels = ", ".join(
        _reader_enum_label(
            item.strip(),
            _PROTOCOL_FIGURE_EVIDENCE_LABELS,
            "niveau de preuve non précisé",
        )
        for item in raw_levels.split(",")
    )
    proof_label = (
        "Niveaux de preuve : " if "," in raw_levels else "Niveau de preuve : "
    ) + displayed_levels
    title = f"{title_prefix} — {source_title}"
    return title, f"Limites : {limit_line}.", proof_label


def _figure_block(
    figure: PublicationSourceFigureV1,
    source: PublicationSourceV1,
    media_ref_factory: Callable[..., TypstMediaRef],
) -> dict[str, Any]:
    media = media_ref_factory(
        asset_id=figure.asset_id,
        expected_kind=MediaAssetKind.SOURCE_FIGURE,
        expected_mime_type=figure.mime_type,
        expected_sha256=figure.sha256,
        expected_byte_size=figure.byte_size,
    )
    block = {
        "type": "figure",
        "key": figure.key,
        "caption": figure.caption,
        "sha256": figure.sha256,
        "sha256_spans": _breakable_typst_display_text(figure.sha256, interval=8),
        "byte_size": figure.byte_size,
        "media_path": media.media_path,
    }
    if figure.key.startswith(ADOPTED_SOURCE_FIGURE_KEY_PREFIX):
        block["width"] = figure.width
        block["height"] = figure.height
    return block


_INTERNAL_FIGURE_LOCATOR_TEXT = re.compile(
    r"(?:/html\[|\b(?:html|body|div|span|img|svg|section|article)\[\d+\]|"
    r"\bxpath\b|\bdom(?:\s|[_:-])|\banchor\s*:|https?://|"
    r"\bhtml\s+image\s+\d+\b|\bblob(?:\s|[_-])?id\b|"
    r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b)",
    re.IGNORECASE,
)


def _reader_facing_editorial_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned or _INTERNAL_FIGURE_LOCATOR_TEXT.search(cleaned):
        return None
    return cleaned


def _reader_facing_figure_source(
    figure: PublicationSourceFigureV1,
    source: PublicationSourceV1,
) -> str | None:
    """Project technical figure metadata into a short, reader-facing source note."""
    parts: list[str] = []
    host = None
    for source_url in (figure.source_url, source.canonical_url):
        try:
            host = urlsplit(source_url).hostname
        except ValueError:
            host = None
        if host:
            break
    if host and not _INTERNAL_FIGURE_LOCATOR_TEXT.search(host):
        parts.append(host.removeprefix("www."))
    elif (title := _reader_facing_editorial_text(source.title)) is not None:
        parts.append(title)

    section = figure.locator.section
    if section is not None:
        section = _reader_facing_editorial_text(section)
        if section is not None:
            parts.append(section)

    if figure.locator.page is not None:
        parts.append(f"p. {figure.locator.page}")
    return " — ".join(parts) if parts else None


def _chart_block(
    chart: PublicationChartV1,
    media_ref_factory: Callable[..., TypstMediaRef],
) -> dict[str, Any]:
    media = media_ref_factory(
        asset_id=chart.asset_id,
        expected_kind=MediaAssetKind.CHART_SVG,
        expected_mime_type="image/svg+xml",
        expected_sha256=None,
        expected_byte_size=None,
    )
    return {
        "type": "chart",
        "key": chart.key,
        "kind": chart.kind.value,
        "title": chart.title,
        "caption": chart.caption,
        "media_path": media.media_path,
    }
