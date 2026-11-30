"""Targeted Bridge drafting of analyst notes as non-canonical proposals.

ADR-0011 D2/D4 (M24-08B).  A proposal never invents its text: ``request``
sends the drafting question through the existing ``advisor.consult`` path and
the proposal is materialised only from the persisted ``advisor_response_received``
observation, byte for byte.  A Bridge outage leaves the request pending and
unacceptable.  Human acceptance lives in
:meth:`AnalystOpinionService.accept_note_proposal`; this service never writes a
canonical opinion version.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID, uuid4

from cti_app.application.investigation_article_anchors import (
    ArticleBaseUnavailable,
    resolve_current_publication_base,
    resolve_pinned_publication_base,
)
from cti_app.application.investigation_persistence import (
    VersionConflictError,
    same_note_proposal_request,
)
from cti_app.application.persistence import UnitOfWork, UnitOfWorkFactory
from cti_app.application.production_artifact_store import (
    ProductionArtifactStore,
    ProductionReuseStorageUnavailableError,
)
from cti_app.application.research_context_builder import ArticleSnapshotPort
from cti_app.domain.analyst_opinion import (
    MAX_CANONICAL_CODE_EXCERPT_BYTES,
    MAX_NOTE_CONTENT_BLOCKS,
    AnalystObservationRelation,
    AnalystObservationState,
    AnalystOpinionV1,
    ArticleElementNoteBlockV1,
    CanonicalCodeNoteBlockV1,
    CitationViolation,
    IocTableNoteBlockV1,
    NoteArticleElementKind,
    NoteContentBlockV1,
    OpinionBlockType,
    OpinionProtocolFigureV1,
    ProtocolFigureNoteBlockV1,
    investigation_opinion_id,
    note_content_blocks_to_payload,
    verify_analyst_observation_citations,
    verify_citation_references,
)
from cti_app.domain.investigation import (
    EvidenceObservation,
    ToolInvocation,
    ToolInvocationActorKind,
    ToolInvocationStatus,
    is_advisory_observation,
)
from cti_app.domain.opinion_note_proposal import (
    PROSE_BLOCK_TYPES,
    NoteProposalConsultationType,
    NoteProposalStatus,
    NoteProposalV1,
    NoteTargetBlockType,
    anchor_target_block_type,
    note_draft_text_from_sentences,
    note_proposal_note_id,
)
from cti_app.domain.production_editorial_enrichment import EnrichmentPlacementKind
from cti_app.domain.protocol_model import ProtocolDiagramKind
from cti_app.domain.publication_document import (
    CanonicalPublicationDocument,
    publication_document_article_v5_body,
    publication_element_sha256,
    publication_note_body_anchors,
)
from cti_app.domain.semantic_annotation import lead_paragraph_anchor, section_paragraph_anchor

_ADVISOR_TOOL_NAME = "advisor.consult"
_ADVISOR_CALL_SOURCE = "advisor.consult"
_ADVISOR_CALL_OBJECT_TYPE = "advisor_call"
_ADVISOR_RESPONSE_SOURCE = "advisor.consult.response"
_ADVISOR_RESPONSE_OBJECT_TYPE = "advisor_response_received"
_ADVISOR_CALL_SCHEMA = "operator-advisor-call.v1"
_ADVISOR_RESPONSE_LINK_SCHEMA = "operator-advisor-response-link.v1"
_ACCEPTED_ADVISOR_STATUSES = frozenset({"succeeded", "partial"})
_MAX_QUESTION_CHARS = 8_000
MAX_NOTE_REVISION_CHARS = 20_000
_NOTE_REVISION_REFERENCE = re.compile(r"\[E([1-9][0-9]*)\]")
_NON_NOTE_REPLY_MARKERS = re.compile(
    r"(?:\bmerci de (?:fournir|transmettre|communiquer|préciser|specifier|indiquer|"
    r"confirmer)\b|\bveuillez (?:fournir|transmettre|préciser|specifier|indiquer)\b|"
    r"\b(?:pourriez|pourrais|pouvez|peux)-vous\b|\bje ne peux pas (?:répondre|"
    r"rediger|rédiger|corriger|continuer|aider)\b|\bje ne peux pas .*? sans\b|"
    r"\bil me manque\b|\bj['\u2019]ai besoin de\b|\bmerci de bien vouloir\b)",
    re.IGNORECASE | re.DOTALL,
)


class CanonicalCodeSourceUnavailableError(RuntimeError):
    """The canonical blob store could not be read while resolving code evidence."""


@dataclass(frozen=True, slots=True)
class CanonicalCodeObservationBlobV1:
    observation: EvidenceObservation
    raw: bytes
    blob_sha256: str
    total_size: int


async def resolve_canonical_code_observation_blob(
    *,
    artifact_store: ProductionArtifactStore,
    investigation_id: UUID,
    observation: EvidenceObservation,
    max_bytes: int | None = None,
) -> CanonicalCodeObservationBlobV1 | None:
    """Read the same bounded, non-advisory observation blob used by note verification.

    The caller must first obtain the observation by its canonical ID. A source is
    admissible only when it belongs to this investigation, is not advisory, its
    stored bytes match the observation SHA. ``max_bytes`` is an optional caller
    bound; neither note verification nor the excerpt route sets one.
    """
    if observation.investigation_id != investigation_id or is_advisory_observation(observation):
        return None
    try:
        raw = await artifact_store.read_bytes(observation.blob_id, max_bytes=max_bytes)
    except ProductionReuseStorageUnavailableError as exc:
        raise CanonicalCodeSourceUnavailableError from exc
    except (KeyError, OSError, TypeError, ValueError):
        return None
    blob_sha256 = hashlib.sha256(raw).hexdigest()
    if (max_bytes is not None and len(raw) > max_bytes) or blob_sha256 != observation.sha256:
        return None
    return CanonicalCodeObservationBlobV1(
        observation=observation,
        raw=raw,
        blob_sha256=blob_sha256,
        total_size=len(raw),
    )


def canonical_code_excerpt_bytes(
    raw: bytes,
    *,
    offset: int,
    length: int,
    expected_sha256: str | None = None,
    enforce_read_limits: bool = False,
) -> bytes:
    """Return one exact byte range.

    ``enforce_read_limits`` applies the bounds of the excerpt READ endpoint only;
    note verification keeps the unbounded semantics of blocks stored before M24.2.
    """
    if type(offset) is not int or offset < 0:
        raise ValueError("Canonical code offset must be a non-negative integer")
    if (
        type(length) is not int
        or length < 1
        or (enforce_read_limits and length > MAX_CANONICAL_CODE_EXCERPT_BYTES)
    ):
        raise ValueError("Canonical code excerpt length is outside the allowed range")
    end = offset + length
    if end > len(raw):
        raise ValueError("Canonical code excerpt range extends beyond the observation")
    excerpt = raw[offset:end]
    if len(excerpt) != length:
        raise ValueError("Canonical code excerpt range is incomplete")
    if expected_sha256 is not None and hashlib.sha256(excerpt).hexdigest() != expected_sha256:
        raise ValueError("Canonical code excerpt SHA-256 does not match")
    return excerpt


class NoteProposalErrorCode(StrEnum):
    INVESTIGATION_NOT_FOUND = "investigation_not_found"
    NOTE_PROPOSAL_NOT_FOUND = "note_proposal_not_found"
    INVALID_ANCHOR = "invalid_note_anchor"
    INVALID_TARGET = "invalid_note_target"
    INVALID_CITATION = "invalid_note_citation"
    ADVISORY_NOT_EVIDENCE = "advisory_observation_not_evidence"
    STALE_PROPOSAL = "stale_note_proposal"
    PROVENANCE_INVALID = "bridge_provenance_invalid"
    RESPONSE_PENDING = "bridge_response_pending"
    RESPONSE_UNUSABLE = "bridge_response_unusable"
    REVISION_SOURCE_INVALID = "note_revision_source_invalid"
    REVISION_TEXT_TOO_LONG = "note_revision_text_too_long"
    REVISION_REFERENCE_UNRESOLVED = "note_revision_reference_unresolved"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    INVALID_STATUS = "invalid_note_proposal_status"
    NOTE_CONTENT_BLOCK_INVALID = "invalid_note_content_block"
    NOTE_BLOCK_REF_STALE = "note_block_ref_stale"
    NOTE_CHART_WITHOUT_EVIDENCE = "note_chart_without_evidence"
    NOTE_FIGURE_SOURCE_MISSING = "note_figure_source_missing"
    NOTE_CODE_REF_STALE = "note_code_ref_stale"
    NOTE_IOC_REF_UNRESOLVED = "note_ioc_ref_unresolved"


class NoteProposalError(ValueError):
    """Typed refusal for a proposal request, ingestion or transition."""

    def __init__(
        self,
        code: NoteProposalErrorCode,
        *,
        status_code: int = 422,
        message: str | None = None,
    ) -> None:
        self.code = code
        self.status_code = status_code
        super().__init__(message or code.value)


@dataclass(frozen=True, slots=True)
class NoteArticleElementFactV1:
    """One rendered article element as resolved from the pinned publication."""

    kind: str
    key: str
    element_sha256: str
    anchor: str | None
    evidence_ref_count: int
    source_document_known: bool
    title: str | None
    caption: str | None


@dataclass(frozen=True, slots=True)
class NoteObservationFactV1:
    """The canonical identity of one observation referenced by a note block."""

    observation_id: UUID
    blob_sha256: str
    object_type: str
    object_id: str
    source: str
    observed_at: datetime
    in_investigation: bool
    advisory: bool


@dataclass(frozen=True, slots=True)
class NoteContentBlockContextV1:
    """Everything a pure block validation may inspect; no I/O happens below."""

    investigation_id: UUID
    anchor: str
    elements: tuple[NoteArticleElementFactV1, ...]
    observations: Mapping[UUID, NoteObservationFactV1]
    blobs: Mapping[UUID, bytes]
    protocol_figures: tuple[OpinionProtocolFigureV1, ...]


@dataclass(frozen=True, slots=True)
class ResolvedArticleElementBlockV1:
    kind: NoteArticleElementKind
    element_key: str
    element_sha256: str
    anchor: str
    title: str | None
    caption: str | None

    def to_payload(self) -> dict[str, object]:
        return {
            "block_type": "article_element",
            "kind": self.kind.value,
            "element_key": self.element_key,
            "element_sha256": self.element_sha256,
            "anchor": self.anchor,
            "title": self.title,
            "caption": self.caption,
        }


@dataclass(frozen=True, slots=True)
class ResolvedCanonicalCodeBlockV1:
    observation_id: UUID
    blob_sha256: str
    offset: int
    length: int
    excerpt_sha256: str
    language: str
    excerpt: str
    observation_source: str
    observation_object_type: str
    observation_object_id: str

    def to_payload(self) -> dict[str, object]:
        return {
            "block_type": "canonical_code",
            "observation_id": str(self.observation_id),
            "blob_sha256": self.blob_sha256,
            "offset": self.offset,
            "length": self.length,
            "excerpt_sha256": self.excerpt_sha256,
            "language": self.language,
            "excerpt": self.excerpt,
            "observation_source": self.observation_source,
            "observation_object_type": self.observation_object_type,
            "observation_object_id": self.observation_object_id,
        }


@dataclass(frozen=True, slots=True)
class ResolvedIocTableRowV1:
    """One deterministic table row: the canonical identity of one observation.

    The row never parses provider payloads or model text; the observed object
    and its provenance are exactly the fields persisted with the observation.
    """

    observation_id: UUID
    object_type: str
    object_id: str
    source: str
    observed_at: str
    blob_sha256: str

    def to_payload(self) -> dict[str, object]:
        return {
            "observation_id": str(self.observation_id),
            "object_type": self.object_type,
            "object_id": self.object_id,
            "source": self.source,
            "observed_at": self.observed_at,
            "blob_sha256": self.blob_sha256,
        }


@dataclass(frozen=True, slots=True)
class ResolvedIocTableBlockV1:
    observation_ids: tuple[UUID, ...]
    title: str
    rows: tuple[ResolvedIocTableRowV1, ...]

    def to_payload(self) -> dict[str, object]:
        return {
            "block_type": "ioc_table",
            "observation_ids": [str(item) for item in self.observation_ids],
            "title": self.title,
            "rows": [row.to_payload() for row in self.rows],
        }


@dataclass(frozen=True, slots=True)
class ResolvedProtocolFigureBlockV1:
    kind: ProtocolDiagramKind
    asset_sha256: str
    caption: str

    def to_payload(self) -> dict[str, object]:
        return {
            "block_type": "protocol_figure",
            "kind": self.kind.value,
            "asset_sha256": self.asset_sha256,
            "caption": self.caption,
        }


ResolvedNoteContentBlockV1 = (
    ResolvedArticleElementBlockV1
    | ResolvedCanonicalCodeBlockV1
    | ResolvedIocTableBlockV1
    | ResolvedProtocolFigureBlockV1
)


def _resolved_element_anchor(
    resolved: Mapping[tuple[str, str], object],
    *,
    kind: str,
    key: str,
) -> str | None:
    placement = resolved.get((kind, key))
    if placement is None:
        return None
    paragraph_kind = getattr(placement, "paragraph_kind", None)
    paragraph_index = getattr(placement, "paragraph_index", None)
    section_index = getattr(placement, "section_index", None)
    if paragraph_kind == "lead" and isinstance(paragraph_index, int):
        return lead_paragraph_anchor(paragraph_index + 1)
    if not isinstance(paragraph_index, int):
        return None
    return section_paragraph_anchor(section_index or 0, paragraph_index + 1)


def note_article_element_facts(
    document: CanonicalPublicationDocument,
) -> tuple[NoteArticleElementFactV1, ...]:
    """Project the rendered M23 elements of one pinned publication base."""
    body = publication_document_article_v5_body(document)
    if body is None:
        return ()
    source_ids = {source.source_document_id for source in body.document.sources}
    resolved = {
        (item.element_kind, item.element_key): item
        for item in getattr(document, "resolved_placements", ())
    }
    families: tuple[tuple[str, tuple[Any, ...]], ...] = (
        ("table", body.document.tables),
        ("chart", body.document.charts),
        ("diagram", body.document.diagrams),
        ("figure", body.document.figures),
    )
    facts: list[NoteArticleElementFactV1] = []
    for kind, elements in families:
        for element in elements:
            key = element.key
            anchor: str | None = None
            placement = element.placement
            if placement.kind is EnrichmentPlacementKind.AFTER_PARAGRAPH:
                anchor = _resolved_element_anchor(resolved, kind=kind, key=key)
            if kind == "figure":
                evidence_ref_count = 0
                source_document_known = element.source_document_id in source_ids
            else:
                evidence_ref_count = len(getattr(element, "evidence_refs", ()))
                source_document_known = True
            facts.append(
                NoteArticleElementFactV1(
                    kind=kind,
                    key=key,
                    element_sha256=publication_element_sha256(body.document, kind=kind, key=key),
                    anchor=anchor,
                    evidence_ref_count=evidence_ref_count,
                    source_document_known=source_document_known,
                    title=getattr(element, "title", None),
                    caption=getattr(element, "caption", None),
                )
            )
    return tuple(facts)


def note_article_element_refusal(
    fact: NoteArticleElementFactV1,
) -> NoteProposalErrorCode | None:
    """Return the typed code a note block on this fact would be refused with.

    The article-anchor catalog exposes this exact decision so the UI can hide
    what the server would refuse; the block validator applies the same rules.
    """
    if fact.anchor is None:
        return NoteProposalErrorCode.NOTE_BLOCK_REF_STALE
    if fact.kind == NoteArticleElementKind.CHART.value and fact.evidence_ref_count == 0:
        return NoteProposalErrorCode.NOTE_CHART_WITHOUT_EVIDENCE
    if fact.kind == NoteArticleElementKind.FIGURE.value and not fact.source_document_known:
        return NoteProposalErrorCode.NOTE_FIGURE_SOURCE_MISSING
    return None


def validate_note_content_blocks(
    blocks: Sequence[NoteContentBlockV1],
    context: NoteContentBlockContextV1,
) -> tuple[ResolvedNoteContentBlockV1, ...]:
    """Validate every block reference against its canonical context, purely.

    The server never accepts text from the requester: code bytes are sliced
    from the referenced observation blob and the IOC rows are the canonical
    observation identities.  A stale or foreign reference is refused with the
    typed code of its rule.
    """
    if len(blocks) > MAX_NOTE_CONTENT_BLOCKS:
        raise NoteProposalError(
            NoteProposalErrorCode.NOTE_CONTENT_BLOCK_INVALID,
            message="A note is limited to 32 content blocks",
        )
    resolved_blocks: list[ResolvedNoteContentBlockV1] = []
    for block in blocks:
        if isinstance(block, ArticleElementNoteBlockV1):
            element = next(
                (
                    item
                    for item in context.elements
                    if item.kind == block.kind.value and item.key == block.element_key
                ),
                None,
            )
            if element is None or element.element_sha256 != block.element_sha256:
                raise NoteProposalError(
                    NoteProposalErrorCode.NOTE_BLOCK_REF_STALE,
                    message="The referenced article element changed or disappeared",
                )
            if (
                element.anchor is None
                or block.anchor != context.anchor
                or element.anchor != block.anchor
            ):
                raise NoteProposalError(
                    NoteProposalErrorCode.NOTE_BLOCK_REF_STALE,
                    message="The referenced article element is not rendered at the note anchor",
                )
            refusal = note_article_element_refusal(element)
            if refusal is NoteProposalErrorCode.NOTE_CHART_WITHOUT_EVIDENCE:
                raise NoteProposalError(
                    NoteProposalErrorCode.NOTE_CHART_WITHOUT_EVIDENCE,
                    message="A note chart requires evidence on every plotted point",
                )
            if refusal is NoteProposalErrorCode.NOTE_FIGURE_SOURCE_MISSING:
                raise NoteProposalError(
                    NoteProposalErrorCode.NOTE_FIGURE_SOURCE_MISSING,
                    message="A note figure requires a source document known to the article",
                )
            resolved_blocks.append(
                ResolvedArticleElementBlockV1(
                    kind=block.kind,
                    element_key=block.element_key,
                    element_sha256=block.element_sha256,
                    anchor=block.anchor,
                    title=element.title,
                    caption=element.caption,
                )
            )
            continue
        if isinstance(block, CanonicalCodeNoteBlockV1):
            observation = context.observations.get(block.observation_id)
            if (
                observation is None
                or not observation.in_investigation
                or observation.advisory
                or observation.blob_sha256 != block.blob_sha256
            ):
                raise NoteProposalError(
                    NoteProposalErrorCode.NOTE_CODE_REF_STALE,
                    message=(
                        "The referenced observation is not a canonical source of this investigation"
                    ),
                )
            raw = context.blobs.get(block.observation_id)
            if raw is None or hashlib.sha256(raw).hexdigest() != block.blob_sha256:
                raise NoteProposalError(
                    NoteProposalErrorCode.NOTE_CODE_REF_STALE,
                    message="The observation blob does not match its recorded hash",
                )
            try:
                excerpt = canonical_code_excerpt_bytes(
                    raw,
                    offset=block.offset,
                    length=block.length,
                    expected_sha256=block.excerpt_sha256,
                )
            except ValueError as exc:
                raise NoteProposalError(
                    NoteProposalErrorCode.NOTE_CODE_REF_STALE,
                    message="The code excerpt does not match the observation bytes",
                ) from exc
            try:
                excerpt_text = excerpt.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise NoteProposalError(
                    NoteProposalErrorCode.NOTE_CODE_REF_STALE,
                    message="The code excerpt is not UTF-8 text",
                ) from exc
            resolved_blocks.append(
                ResolvedCanonicalCodeBlockV1(
                    observation_id=block.observation_id,
                    blob_sha256=block.blob_sha256,
                    offset=block.offset,
                    length=block.length,
                    excerpt_sha256=block.excerpt_sha256,
                    language=block.language,
                    excerpt=excerpt_text,
                    observation_source=observation.source,
                    observation_object_type=observation.object_type,
                    observation_object_id=observation.object_id,
                )
            )
            continue
        if isinstance(block, IocTableNoteBlockV1):
            rows: list[ResolvedIocTableRowV1] = []
            for observation_id in block.observation_ids:
                observation = context.observations.get(observation_id)
                if observation is None or not observation.in_investigation or observation.advisory:
                    raise NoteProposalError(
                        NoteProposalErrorCode.NOTE_IOC_REF_UNRESOLVED,
                        message=(
                            "An IOC table observation is not canonical evidence of this "
                            "investigation"
                        ),
                    )
                rows.append(
                    ResolvedIocTableRowV1(
                        observation_id=observation.observation_id,
                        object_type=observation.object_type,
                        object_id=observation.object_id,
                        source=observation.source,
                        observed_at=observation.observed_at.isoformat(),
                        blob_sha256=observation.blob_sha256,
                    )
                )
            resolved_blocks.append(
                ResolvedIocTableBlockV1(
                    observation_ids=block.observation_ids,
                    title=block.title,
                    rows=tuple(rows),
                )
            )
            continue
        if isinstance(block, ProtocolFigureNoteBlockV1):
            figure = next(
                (item for item in context.protocol_figures if item.kind is block.kind), None
            )
            if figure is None or figure.asset_sha256 != block.asset_sha256:
                raise NoteProposalError(
                    NoteProposalErrorCode.NOTE_BLOCK_REF_STALE,
                    message="The protocol figure is not carried by this opinion",
                )
            resolved_blocks.append(
                ResolvedProtocolFigureBlockV1(
                    kind=block.kind,
                    asset_sha256=block.asset_sha256,
                    caption=figure.caption,
                )
            )
            continue
        raise NoteProposalError(
            NoteProposalErrorCode.NOTE_CONTENT_BLOCK_INVALID,
            message="The note content block type is unsupported",
        )
    return tuple(resolved_blocks)


async def load_note_content_block_context(
    *,
    uow: UnitOfWork,
    artifact_store: ProductionArtifactStore,
    investigation_id: UUID,
    document: CanonicalPublicationDocument,
    anchor: str,
    protocol_figures: Sequence[OpinionProtocolFigureV1],
    blocks: Sequence[NoteContentBlockV1],
) -> NoteContentBlockContextV1:
    """Read exactly the observations and blobs the requested blocks cite."""
    observation_ids: set[UUID] = set()
    code_observation_ids: set[UUID] = set()
    for block in blocks:
        if isinstance(block, IocTableNoteBlockV1):
            observation_ids.update(block.observation_ids)
        elif isinstance(block, CanonicalCodeNoteBlockV1):
            observation_ids.add(block.observation_id)
            code_observation_ids.add(block.observation_id)
    observations: dict[UUID, NoteObservationFactV1] = {}
    stored_observations: dict[UUID, EvidenceObservation] = {}
    for observation_id in observation_ids:
        observation = await uow.evidence_observations.get(observation_id)
        if observation is None:
            continue
        stored_observations[observation_id] = observation
        observations[observation_id] = NoteObservationFactV1(
            observation_id=observation.id,
            blob_sha256=observation.sha256,
            object_type=observation.object_type,
            object_id=observation.object_id,
            source=observation.source,
            observed_at=observation.observed_at,
            in_investigation=observation.investigation_id == investigation_id,
            advisory=is_advisory_observation(observation),
        )
    blobs: dict[UUID, bytes] = {}
    for observation_id in code_observation_ids:
        fact = observations.get(observation_id)
        stored = stored_observations.get(observation_id)
        if fact is None or stored is None or not fact.in_investigation or fact.advisory:
            continue
        try:
            source = await resolve_canonical_code_observation_blob(
                artifact_store=artifact_store,
                investigation_id=investigation_id,
                observation=stored,
                max_bytes=None,
            )
        except CanonicalCodeSourceUnavailableError:
            continue
        if source is not None:
            blobs[observation_id] = source.raw
    return NoteContentBlockContextV1(
        investigation_id=investigation_id,
        anchor=anchor,
        elements=note_article_element_facts(document),
        observations=observations,
        blobs=blobs,
        protocol_figures=tuple(protocol_figures),
    )


async def resolve_note_content_blocks(
    *,
    uow: UnitOfWork,
    artifact_store: ProductionArtifactStore,
    investigation_id: UUID,
    document: CanonicalPublicationDocument,
    anchor: str,
    protocol_figures: Sequence[OpinionProtocolFigureV1],
    blocks: Sequence[NoteContentBlockV1],
) -> tuple[ResolvedNoteContentBlockV1, ...]:
    """Resolve and verify every note content block against canonical state."""
    context = await load_note_content_block_context(
        uow=uow,
        artifact_store=artifact_store,
        investigation_id=investigation_id,
        document=document,
        anchor=anchor,
        protocol_figures=protocol_figures,
        blocks=blocks,
    )
    return validate_note_content_blocks(blocks, context)


@dataclass(frozen=True, slots=True)
class AdvisorDraftingRequestV1:
    """One targeted drafting question routed through ``advisor.consult``."""

    investigation_id: UUID
    consultation_type: NoteProposalConsultationType
    anchor: str
    bridge_block_type: OpinionBlockType
    question: str
    evidence_refs: tuple[UUID, ...]
    finding_refs: tuple[UUID, ...]
    expected_working_state_version: int
    expected_working_state_sha256: str | None
    actor_id: str
    requester_actor_kind: ToolInvocationActorKind
    idempotency_key: str
    purpose: str
    context_task_id: UUID | None = None
    revision_source_proposal_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class AdvisorDraftingOutcomeV1:
    invocation_id: UUID
    invocation_status: ToolInvocationStatus
    response_observation_ids: tuple[UUID, ...]
    idempotent_replay: bool


class AdvisorDraftingPort(Protocol):
    async def request_draft(
        self, uow: UnitOfWork, request: AdvisorDraftingRequestV1
    ) -> AdvisorDraftingOutcomeV1: ...


@dataclass(frozen=True, slots=True)
class NoteProposalRequestResultV1:
    proposal: NoteProposalV1
    invocation_id: UUID
    invocation_status: str
    idempotent_replay: bool
    materialised: bool


@dataclass(frozen=True, slots=True)
class NoteProposalDiffV1:
    """The review-screen projection: current note text versus the stored proposal."""

    proposal: NoteProposalV1
    current_opinion_version: int | None
    current_opinion_sha256: str | None
    current_note_id: UUID | None
    current_note_text: str | None
    anchor_excerpt: str | None
    stale: bool
    accept_ready: bool
    limits: tuple[str, ...]
    resolved_content_blocks: tuple[ResolvedNoteContentBlockV1, ...] = ()
    content_block_error: str | None = None
    bridge_reply_status: str = "pending"
    bridge_reply_text: str | None = None
    bridge_failure_code: str | None = None
    citation_mappings: tuple[NoteProposalCitationMappingV1, ...] = ()
    accept_blockers: tuple[CitationViolation, ...] = ()

    @property
    def content_blocks_valid(self) -> bool:
        return self.content_block_error is None

    @property
    def proposed_text(self) -> str | None:
        return self.proposal.proposed_text

    @property
    def text_changed(self) -> bool:
        return self.current_note_text != self.proposal.proposed_text

    def to_payload(self) -> dict[str, object]:
        return {
            "proposal": self.proposal.to_payload(),
            "current_opinion_version": self.current_opinion_version,
            "current_opinion_sha256": self.current_opinion_sha256,
            "current_note_id": (
                str(self.current_note_id) if self.current_note_id is not None else None
            ),
            "current_note_text": self.current_note_text,
            "proposed_text": self.proposal.proposed_text,
            "text_changed": self.text_changed,
            "anchor": self.proposal.anchor,
            "target_block_type": self.proposal.target_block_type.value,
            "anchor_excerpt": self.anchor_excerpt,
            "cited_finding_refs": [str(item) for item in self.proposal.cited_finding_refs],
            "cited_observation_refs": [str(item) for item in self.proposal.cited_observation_refs],
            "content_blocks": note_content_blocks_to_payload(self.proposal.content_blocks),
            "resolved_content_blocks": [
                block.to_payload() for block in self.resolved_content_blocks
            ],
            "content_blocks_valid": self.content_blocks_valid,
            "content_block_error": self.content_block_error,
            "limits": list(self.limits),
            "stale": self.stale,
            "accept_ready": self.accept_ready,
            "bridge_reply_status": self.bridge_reply_status,
            "bridge_reply_text": self.bridge_reply_text,
            "bridge_failure_code": self.bridge_failure_code,
            "citation_mappings": [item.to_payload() for item in self.citation_mappings],
            "accept_blockers": [
                {
                    "code": item.code.value,
                    "block_type": item.block_type.value,
                    "reference_id": (
                        str(item.reference_id) if item.reference_id is not None else None
                    ),
                    "message": item.message,
                }
                for item in self.accept_blockers
            ],
        }


@dataclass(frozen=True, slots=True)
class NoteProposalCitationMappingV1:
    """Read-only resolution of an inline Bridge citation against its dossier."""

    alias: str
    resolved: bool
    reference_kind: str | None = None
    reference_id: UUID | None = None
    reference_type: str | None = None
    object_id: str | None = None
    observed_at: str | None = None
    reference_sha256: str | None = None
    citation_number: int | None = None

    def to_payload(self) -> dict[str, object]:
        return {
            "alias": self.alias,
            "resolved": self.resolved,
            "reference_kind": self.reference_kind,
            "reference_id": str(self.reference_id) if self.reference_id is not None else None,
            "reference_type": self.reference_type,
            "object_id": self.object_id,
            "observed_at": self.observed_at,
            "reference_sha256": self.reference_sha256,
            "citation_number": self.citation_number,
        }


def number_note_citation_mappings(
    mappings: Sequence[NoteProposalCitationMappingV1],
) -> tuple[NoteProposalCitationMappingV1, ...]:
    """Assign reader numbers by first appearance, sharing numbers for repeated refs."""
    numbers: dict[tuple[str, UUID], int] = {}
    result: list[NoteProposalCitationMappingV1] = []
    for mapping in mappings:
        number: int | None = None
        if (
            mapping.resolved
            and mapping.reference_kind in {"finding", "observation"}
            and mapping.reference_id is not None
        ):
            key = (mapping.reference_kind, mapping.reference_id)
            number = numbers.setdefault(key, len(numbers) + 1)
        result.append(replace(mapping, citation_number=number))
    return tuple(result)


@dataclass(frozen=True, slots=True)
class NoteProposalReplyInfoV1:
    """Transient UI state derived from persisted invocation and response records."""

    status: str
    text: str | None = None
    failure_code: str | None = None


@dataclass(frozen=True, slots=True)
class NoteRevisionSourceV1:
    """Stored, untrusted Bridge prose and its canonical citation mapping.

    ``references`` keeps one row per inline alias. A resolved row carries the
    canonical ``kind``/``id``/``sha256``; a row the source dossier cannot
    resolve carries ``resolved: False`` and no canonical identity, so the
    correction prompt can mark it non-verifiable without inventing evidence.
    """

    proposal_id: UUID
    anchor: str
    bridge_block_type: str
    text: str
    text_sha256: str
    observation_refs: tuple[UUID, ...]
    finding_refs: tuple[UUID, ...]
    references: tuple[dict[str, object], ...]


def is_manifestly_non_note_text(text: str) -> bool:
    """Reject reply-like clarification/refusal text from the publishable-note path."""
    return bool(_NON_NOTE_REPLY_MARKERS.search(text))


@dataclass(frozen=True, slots=True)
class _MaterialisedAnswer:
    proposed_text: str
    proposed_text_sha256: str
    bridge_invocation_id: str
    bridge_output_sha256: str
    response_observation_id: UUID


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _uuid_list(payload: object) -> tuple[UUID, ...]:
    if not isinstance(payload, (list, tuple)):
        return ()
    result: list[UUID] = []
    for item in payload:
        try:
            result.append(item if isinstance(item, UUID) else UUID(str(item)))
        except (TypeError, ValueError):
            continue
    return tuple(dict.fromkeys(result))


def default_drafting_question(
    *,
    anchor: str,
    bridge_block_type: OpinionBlockType,
    finding_refs: Sequence[UUID],
    observation_refs: Sequence[UUID],
) -> str:
    """Build the bounded drafting question; cited ids stay explicit for the dossier."""
    lines = [
        f"Rédige le texte exact d'une note de l'analyste ancrée en {anchor} "
        f"(bloc {bridge_block_type.value}, forme analyst_note, unité U1).",
        "Fonde chaque affirmation sur les références citées ci-dessous et n'invente "
        "aucune mesure, aucun octet et aucune relation absente du dossier.",
        "Retourne uniquement le texte de la note, sans préambule ni commentaire.",
    ]
    if finding_refs:
        lines.append("Findings cités : " + ", ".join(f"finding {item}" for item in finding_refs))
    if observation_refs:
        lines.append(
            "Observations citées : " + ", ".join(f"observation {item}" for item in observation_refs)
        )
    return "\n".join(lines)[:_MAX_QUESTION_CHARS]


def default_review_question(*, anchor: str, bridge_block_type: OpinionBlockType) -> str:
    return (
        "Vérifie la note de l'analyste existante à l'ancre "
        f"{anchor} (bloc {bridge_block_type.value}, forme analyst_note). "
        "Signale les affirmations non soutenues, les confusions entre observation et "
        "inférence, et les limites manquantes. Ne réécris pas le texte."
    )


def advisor_consult_arguments(request: AdvisorDraftingRequestV1) -> dict[str, Any]:
    """The exact ``advisor.consult`` arguments; no text field is ever accepted."""
    arguments: dict[str, Any] = {
        "consultation_type": request.consultation_type.value,
        "question": request.question,
        "form": "analyst_note",
        "anchor": request.anchor,
        "block_type": request.bridge_block_type.value,
    }
    arguments["evidence_refs"] = [str(item) for item in request.evidence_refs]
    if request.finding_refs:
        arguments["finding_refs"] = [str(item) for item in request.finding_refs]
    if request.revision_source_proposal_id is not None:
        arguments["revision_source_proposal_id"] = str(request.revision_source_proposal_id)
    return arguments


def _block_text(block: Mapping[str, Any]) -> str | None:
    sentences = block.get("sentences")
    if not isinstance(sentences, list) or not sentences:
        return None
    texts: list[str] = []
    for item in sentences:
        if not isinstance(item, Mapping):
            return None
        text = item.get("text")
        if not isinstance(text, str):
            return None
        texts.append(text)
    return note_draft_text_from_sentences(texts)


def _draft_reply_text(call: Mapping[str, Any], proposal: NoteProposalV1) -> str | None:
    output = call.get("output")
    if not isinstance(output, Mapping):
        return None
    candidates: list[str] = []
    blocks = output.get("blocks")
    if isinstance(blocks, (tuple, list)):
        for block in blocks:
            if not isinstance(block, Mapping):
                continue
            if (
                block.get("block_type") == proposal.bridge_block_type.value
                and block.get("form") == "analyst_note"
                and block.get("anchor") == proposal.anchor
            ):
                text = _block_text(block)
                if text and text.strip():
                    candidates.append(text)
    if not candidates:
        raw = output.get("raw_output")
        if isinstance(raw, str) and raw.strip():
            candidates.append(raw.strip())
    if not candidates:
        return None
    text = "\n\n".join(dict.fromkeys(candidates))
    if len(text) > MAX_NOTE_REVISION_CHARS:
        return text[:MAX_NOTE_REVISION_CHARS] + "…"
    return text


_SAFE_FAILURE_CODES = frozenset(
    {
        "network_error",
        "g2_context_budget_exhausted",
        "external_disclosure_denied",
        "advisor_timeout_or_ambiguous",
        "bridge_response_unusable",
        "bridge_provenance_invalid",
        "operator_mode_required",
        "investigation_not_started",
    }
)


def _safe_bridge_failure_code(
    raw_code: object,
    *,
    advisor_status: object,
    failure_reason: object,
) -> str:
    if advisor_status in {"policy_denied", "disclosure_restricted"}:
        return "external_disclosure_denied"
    if advisor_status == "budget_refused" or failure_reason in {
        "g2_bridge_budget_exhausted",
        "approved_g2_budget_cannot_cover_measured_prompt",
        "bridge_turn_reservation_insufficient_for_editorial_batches",
    }:
        return "g2_context_budget_exhausted"
    code = raw_code.casefold() if isinstance(raw_code, str) else ""
    return code if code in _SAFE_FAILURE_CODES else "network_error"


async def resolve_note_citation_aliases(
    uow: UnitOfWork,
    investigation_id: UUID,
    text: str,
    manifest: Sequence[object] | None,
    *,
    selected_finding_refs: Sequence[UUID] | None = None,
    selected_observation_refs: Sequence[UUID] | None = None,
) -> tuple[NoteProposalCitationMappingV1, ...]:
    aliases = tuple(
        dict.fromkeys(f"E{number}" for number in _NOTE_REVISION_REFERENCE.findall(text))
    )
    if not aliases:
        return ()
    findings = tuple(await uow.investigation_findings.list_for_investigation(investigation_id))
    observations = tuple(await uow.evidence_observations.list_for_investigation(investigation_id))
    finding_by_id = {item.id: item for item in findings}
    observation_by_id = {item.id: item for item in observations}

    def unresolved(
        alias: str,
        *,
        kind: str | None = None,
        reference_id: UUID | None = None,
        reference_type: str | None = None,
        object_id: str | None = None,
        observed_at: str | None = None,
        sha256: str | None = None,
    ) -> NoteProposalCitationMappingV1:
        return NoteProposalCitationMappingV1(
            alias=alias,
            resolved=False,
            reference_kind=kind,
            reference_id=reference_id,
            reference_type=reference_type,
            object_id=object_id,
            observed_at=observed_at,
            reference_sha256=sha256,
        )

    result: list[NoteProposalCitationMappingV1] = []
    for alias in aliases:
        entries: list[Mapping[str, Any]] = [
            item
            for item in manifest or ()
            if isinstance(item, Mapping) and item.get("alias") == alias
        ]
        if len(entries) != 1:
            result.append(unresolved(alias))
            continue
        entry: Mapping[str, Any] = entries[0]
        original_kind: object = entry.get("kind")
        kind: object = original_kind
        identifier = entry.get("id")
        if kind not in {"finding", "observation"}:
            identifier = entry.get("evidence_id")
            kind = "observation" if identifier is not None else kind
        try:
            canonical_id = UUID(str(identifier))
        except (TypeError, ValueError):
            result.append(unresolved(alias))
            continue
        if kind not in {"finding", "observation"}:
            result.append(unresolved(alias))
            continue
        violations = verify_citation_references(
            block_type=OpinionBlockType.KEY_FINDINGS,
            finding_refs=(canonical_id,) if kind == "finding" else (),
            observation_refs=(canonical_id,) if kind == "observation" else (),
            findings=findings,
            observations=observations,
            analyst_observation=True,
        )
        if violations:
            observation = observation_by_id.get(canonical_id)
            finding = finding_by_id.get(canonical_id)
            result.append(
                unresolved(
                    alias,
                    kind=kind,
                    reference_id=canonical_id,
                    reference_type=(
                        observation.object_type
                        if observation is not None
                        else finding.kind.value
                        if finding is not None
                        else None
                    ),
                    object_id=(
                        observation.object_id
                        if observation is not None
                        else finding.statement
                        if finding is not None
                        else None
                    ),
                    observed_at=(
                        observation.observed_at.isoformat()
                        if observation is not None
                        else finding.created_at.isoformat()
                        if finding is not None
                        else None
                    ),
                    sha256=(
                        observation.sha256
                        if observation is not None
                        else str(entry.get("sha256"))
                        if isinstance(entry.get("sha256"), str)
                        else None
                    ),
                )
            )
            continue
        if kind == "observation":
            observation = observation_by_id.get(canonical_id)
            expected_sha256 = (
                entry.get("sha256")
                if original_kind == "observation"
                else entry.get("evidence_sha256")
            )
            if (
                observation is None
                or observation.investigation_id != investigation_id
                or (isinstance(expected_sha256, str) and expected_sha256 != observation.sha256)
            ):
                result.append(
                    unresolved(
                        alias,
                        kind="observation",
                        reference_id=canonical_id,
                        reference_type=(
                            observation.object_type if observation is not None else None
                        ),
                        object_id=observation.object_id if observation is not None else None,
                        observed_at=(
                            observation.observed_at.isoformat() if observation is not None else None
                        ),
                        sha256=observation.sha256 if observation is not None else None,
                    )
                )
                continue
            if (
                selected_observation_refs is not None
                and canonical_id not in selected_observation_refs
            ):
                result.append(
                    unresolved(
                        alias,
                        kind="observation",
                        reference_id=canonical_id,
                        reference_type=observation.object_type,
                        object_id=observation.object_id,
                        observed_at=observation.observed_at.isoformat(),
                        sha256=observation.sha256,
                    )
                )
                continue
            result.append(
                NoteProposalCitationMappingV1(
                    alias=alias,
                    resolved=True,
                    reference_kind="observation",
                    reference_id=canonical_id,
                    reference_type=observation.object_type,
                    object_id=observation.object_id,
                    observed_at=observation.observed_at.isoformat(),
                    reference_sha256=observation.sha256,
                )
            )
            continue
        finding = finding_by_id.get(canonical_id)
        if finding is None or finding.investigation_id != investigation_id:
            result.append(
                unresolved(
                    alias,
                    kind="finding",
                    reference_id=canonical_id,
                    reference_type=finding.kind.value if finding is not None else None,
                    object_id=finding.statement if finding is not None else None,
                    observed_at=(finding.created_at.isoformat() if finding is not None else None),
                    sha256=(
                        str(entry.get("sha256")) if isinstance(entry.get("sha256"), str) else None
                    ),
                )
            )
            continue
        if selected_finding_refs is not None and canonical_id not in selected_finding_refs:
            result.append(
                unresolved(
                    alias,
                    kind="finding",
                    reference_id=canonical_id,
                    reference_type=finding.kind.value,
                    object_id=finding.statement,
                    observed_at=finding.created_at.isoformat(),
                    sha256=(
                        str(entry.get("sha256")) if isinstance(entry.get("sha256"), str) else None
                    ),
                )
            )
            continue
        result.append(
            NoteProposalCitationMappingV1(
                alias=alias,
                resolved=True,
                reference_kind="finding",
                reference_id=canonical_id,
                reference_type=finding.kind.value,
                object_id=finding.statement,
                observed_at=finding.created_at.isoformat(),
                reference_sha256=(
                    str(entry.get("sha256")) if isinstance(entry.get("sha256"), str) else None
                ),
            )
        )
    return number_note_citation_mappings(result)


class OpinionNoteProposalService:
    """List, diff, request, ingest, reject and cancel non-canonical note proposals."""

    def __init__(
        self,
        *,
        uow_factory: UnitOfWorkFactory,
        artifact_store: ProductionArtifactStore,
        article_snapshots: ArticleSnapshotPort | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._artifact_store = artifact_store
        self._article_snapshots = article_snapshots

    async def list(
        self,
        investigation_id: UUID,
        *,
        status: NoteProposalStatus | None = None,
    ) -> tuple[NoteProposalV1, ...]:
        async with self._uow_factory() as uow:
            await self._require_investigation(uow, investigation_id)
            return await uow.investigation_note_proposals.list_for_investigation(
                investigation_id, status=status
            )

    async def reply_info_for_many(
        self, proposals: Sequence[NoteProposalV1]
    ) -> dict[UUID, NoteProposalReplyInfoV1]:
        """Derive list labels from stored replies and invocations in one read unit."""
        if not proposals:
            return {}
        async with self._uow_factory() as uow:
            return {proposal.id: await self._reply_info(uow, proposal) for proposal in proposals}

    async def load_revision_source(
        self, investigation_id: UUID, proposal_id: UUID
    ) -> NoteRevisionSourceV1:
        """Read and verify a proposal only for a policy-approved revision handoff."""
        async with self._uow_factory() as uow:
            await self._require_investigation(uow, investigation_id)
            return await self._load_revision_source(uow, investigation_id, proposal_id)

    async def get(self, investigation_id: UUID, proposal_id: UUID) -> NoteProposalDiffV1:
        async with self._uow_factory() as uow:
            investigation = await self._require_investigation(uow, investigation_id)
            proposal = await self._require_proposal(uow, investigation_id, proposal_id)
            head = await uow.analyst_opinions.get(proposal.opinion_id)
            current_note = (
                next(
                    (item for item in head.observations if item.anchor == proposal.anchor),
                    None,
                )
                if head is not None
                else None
            )
            stale = proposal.status is NoteProposalStatus.PROPOSED and not self._base_matches(
                proposal, head
            )
            resolved_blocks, block_error = await self._resolve_blocks_for_display(
                uow, investigation, proposal, head
            )
            limits: tuple[str, ...] = ()
            if proposal.bridge_response_observation_id is not None:
                response_observation = await uow.evidence_observations.get(
                    proposal.bridge_response_observation_id
                )
                if response_observation is not None:
                    limits = response_observation.limitations
            reply_info = await self._reply_info(uow, proposal)
            citation_mappings = await self._citation_mappings_for_review(
                uow, investigation_id, proposal
            )
            findings = tuple(
                await uow.investigation_findings.list_for_investigation(investigation_id)
            )
            observations = tuple(
                await uow.evidence_observations.list_for_investigation(investigation_id)
            )
            accept_blockers = verify_analyst_observation_citations(
                investigation_id=investigation_id,
                note_id=note_proposal_note_id(proposal.id),
                state=proposal.note_state,
                finding_refs=proposal.cited_finding_refs,
                observation_refs=proposal.cited_observation_refs,
                findings=findings,
                observations=observations,
            )
            unresolved_citations = any(not item.resolved for item in citation_mappings)
            return NoteProposalDiffV1(
                proposal=proposal,
                current_opinion_version=head.version if head is not None else None,
                current_opinion_sha256=head.content_sha256 if head is not None else None,
                current_note_id=current_note.id if current_note is not None else None,
                current_note_text=current_note.text if current_note is not None else None,
                anchor_excerpt=await self._anchor_excerpt(uow, investigation, proposal),
                stale=stale,
                accept_ready=(
                    proposal.status is NoteProposalStatus.PROPOSED
                    and proposal.materialised
                    and not is_manifestly_non_note_text(proposal.proposed_text or "")
                    and not stale
                    and block_error is None
                    and not unresolved_citations
                    and not accept_blockers
                ),
                limits=limits,
                resolved_content_blocks=resolved_blocks,
                content_block_error=block_error,
                bridge_reply_status=reply_info.status,
                bridge_reply_text=reply_info.text,
                bridge_failure_code=reply_info.failure_code,
                citation_mappings=citation_mappings,
                accept_blockers=accept_blockers,
            )

    async def _reply_info(
        self, uow: UnitOfWork, proposal: NoteProposalV1
    ) -> NoteProposalReplyInfoV1:
        if proposal.materialised and proposal.proposed_text is not None:
            if is_manifestly_non_note_text(proposal.proposed_text):
                return NoteProposalReplyInfoV1("no_note_text", proposal.proposed_text)
            return NoteProposalReplyInfoV1("text_received", proposal.proposed_text)
        if proposal.tool_invocation_id is None:
            return NoteProposalReplyInfoV1("failed_before_send", failure_code="network_error")
        invocation = await uow.tool_invocations.get(proposal.tool_invocation_id)
        if invocation is None:
            return NoteProposalReplyInfoV1("failed_before_send", failure_code="network_error")
        responses = await self._response_observations(uow, invocation)
        calls: tuple[tuple[EvidenceObservation, Mapping[str, Any]], ...] = ()
        try:
            calls = await self._call_observations(uow, invocation)
        except NoteProposalError:
            return NoteProposalReplyInfoV1("failed", failure_code="bridge_provenance_invalid")
        if responses:
            if len(calls) != 1:
                return NoteProposalReplyInfoV1("no_note_text")
            _observation, payload = calls[0]
            text = _draft_reply_text(payload, proposal)
            if text is None:
                return NoteProposalReplyInfoV1("no_note_text")
            if is_manifestly_non_note_text(text):
                return NoteProposalReplyInfoV1("no_note_text", text)
            try:
                self._draft_text_for_target(payload, proposal)
            except NoteProposalError:
                return NoteProposalReplyInfoV1("no_note_text", text)
            return NoteProposalReplyInfoV1("text_received", text)
        if invocation.status in {ToolInvocationStatus.PENDING, ToolInvocationStatus.RUNNING}:
            return NoteProposalReplyInfoV1("pending")
        payload = calls[0][1] if len(calls) == 1 else {}
        raw_output = payload.get("output")
        output: Mapping[str, Any] = raw_output if isinstance(raw_output, Mapping) else {}
        advisor_status = (
            payload.get("advisor_status")
            or output.get("advisor_status")
            or (
                "policy_denied" if invocation.status is ToolInvocationStatus.POLICY_DENIED else None
            )
        )
        failure_stage = payload.get("failure_stage") or output.get("failure_stage")
        failure_reason = payload.get("failure_reason") or output.get("failure_reason")
        error_code = _safe_bridge_failure_code(
            payload.get("error_code")
            or output.get("error_code")
            or invocation.normalized_parameters.get("error_code"),
            advisor_status=advisor_status,
            failure_reason=failure_reason,
        )
        before_send = (
            failure_stage in {"budget_admission", "g2_context_reservation"}
            or advisor_status in {"budget_refused", "policy_denied", "disclosure_restricted"}
            or payload.get("confirmed_non_execution") is True
            or output.get("confirmed_non_execution") is True
            or invocation.status is ToolInvocationStatus.POLICY_DENIED
        )
        return NoteProposalReplyInfoV1(
            "failed_before_send" if before_send else "failed",
            failure_code=error_code,
        )

    async def request(
        self,
        investigation_id: UUID,
        *,
        anchor: str,
        target_block_type: NoteTargetBlockType,
        bridge_block_type: OpinionBlockType,
        consultation_type: NoteProposalConsultationType,
        note_state: AnalystObservationState,
        note_relation: AnalystObservationRelation,
        finding_refs: Sequence[UUID] = (),
        observation_refs: Sequence[UUID] = (),
        content_blocks: Sequence[NoteContentBlockV1] = (),
        base_opinion_version: int | None,
        base_opinion_sha256: str | None,
        task_id: UUID | None,
        question: str | None,
        revision_source_proposal_id: UUID | None = None,
        expected_working_state_version: int,
        expected_working_state_sha256: str | None,
        actor_id: str,
        requester_actor_kind: ToolInvocationActorKind,
        idempotency_key: str,
        advisor: AdvisorDraftingPort,
        now: datetime | None = None,
    ) -> NoteProposalRequestResultV1:
        timestamp = now or datetime.now(UTC)
        if not idempotency_key.strip():
            raise NoteProposalError(
                NoteProposalErrorCode.IDEMPOTENCY_CONFLICT,
                status_code=422,
                message="A note proposal request requires an idempotency key",
            )
        if expected_working_state_version < 1:
            raise NoteProposalError(NoteProposalErrorCode.INVALID_STATUS, status_code=422)
        if bridge_block_type not in PROSE_BLOCK_TYPES:
            raise NoteProposalError(
                NoteProposalErrorCode.INVALID_TARGET,
                message="A note proposal must target a publishable opinion block",
            )
        self._require_anchor_target(anchor, target_block_type)
        self._require_base_pair(base_opinion_version, base_opinion_sha256)
        blocks = tuple(content_blocks)
        if len(blocks) > MAX_NOTE_CONTENT_BLOCKS:
            raise NoteProposalError(
                NoteProposalErrorCode.NOTE_CONTENT_BLOCK_INVALID,
                message="A note is limited to 32 content blocks",
            )
        if consultation_type is NoteProposalConsultationType.REVIEW_TEXT and blocks:
            raise NoteProposalError(
                NoteProposalErrorCode.NOTE_CONTENT_BLOCK_INVALID,
                message="A review proposal cannot add note content blocks",
            )
        cited_findings = tuple(dict.fromkeys(finding_refs))
        cited_observations = tuple(dict.fromkeys(observation_refs))
        note_state_for_request = note_state
        note_relation_for_request = note_relation
        blocks_for_request = blocks
        draft_question = question.strip() if isinstance(question, str) else ""
        if revision_source_proposal_id is not None:
            if (
                consultation_type is not NoteProposalConsultationType.DRAFT_TEXT
                or not draft_question
            ):
                raise NoteProposalError(
                    NoteProposalErrorCode.REVISION_SOURCE_INVALID,
                    message="A correction requires a source proposal and a separate instruction",
                )
        elif not draft_question:
            draft_question = (
                default_drafting_question(
                    anchor=anchor,
                    bridge_block_type=bridge_block_type,
                    finding_refs=cited_findings,
                    observation_refs=cited_observations,
                )
                if consultation_type is NoteProposalConsultationType.DRAFT_TEXT
                else default_review_question(anchor=anchor, bridge_block_type=bridge_block_type)
            )
        draft_question = draft_question[:_MAX_QUESTION_CHARS]
        async with self._uow_factory() as uow:
            investigation = await self._require_investigation(uow, investigation_id)
            opinion_id = investigation_opinion_id(investigation_id)
            revision_source = (
                await self._load_revision_source(uow, investigation_id, revision_source_proposal_id)
                if revision_source_proposal_id is not None
                else None
            )
            if revision_source is not None:
                source = await self._require_proposal(
                    uow, investigation_id, revision_source.proposal_id
                )
                if (
                    anchor != source.anchor
                    or target_block_type is not source.target_block_type
                    or bridge_block_type is not source.bridge_block_type
                ):
                    raise NoteProposalError(NoteProposalErrorCode.REVISION_SOURCE_INVALID)
                cited_findings = revision_source.finding_refs
                cited_observations = revision_source.observation_refs
                note_state_for_request = source.note_state
                note_relation_for_request = source.note_relation
                blocks_for_request = source.content_blocks
            existing = await uow.investigation_note_proposals.get_by_idempotency(
                investigation_id, idempotency_key
            )
            if existing is not None:
                invocation = (
                    await uow.tool_invocations.get(existing.tool_invocation_id)
                    if existing.tool_invocation_id is not None
                    else None
                )
                stored_parameters = (
                    invocation.normalized_parameters if invocation is not None else {}
                )
                expected_revision_source = (
                    str(revision_source_proposal_id)
                    if revision_source_proposal_id is not None
                    else None
                )
                if stored_parameters.get("revision_source_proposal_id") != expected_revision_source:
                    raise NoteProposalError(
                        NoteProposalErrorCode.IDEMPOTENCY_CONFLICT,
                        status_code=409,
                        message="The idempotency key records another revision source",
                    )
                if revision_source_proposal_id is not None and (
                    stored_parameters.get("question") != draft_question
                ):
                    raise NoteProposalError(
                        NoteProposalErrorCode.IDEMPOTENCY_CONFLICT,
                        status_code=409,
                        message="The idempotency key records another correction instruction",
                    )
                # A replay compares the body against the stored request identity.
                # The pinned base pair and the reviewed note are derived at first
                # request time, so they come from the stored row, never from the
                # (possibly moved) current head.
                candidate = self._build_proposal(
                    investigation_id=investigation_id,
                    opinion_id=opinion_id,
                    anchor=anchor,
                    target_block_type=target_block_type,
                    bridge_block_type=bridge_block_type,
                    consultation_type=consultation_type,
                    base_note_id=existing.base_note_id,
                    note_state=note_state_for_request,
                    note_relation=note_relation_for_request,
                    cited_findings=cited_findings,
                    cited_observations=cited_observations,
                    base_opinion_version=existing.base_opinion_version,
                    base_opinion_sha256=existing.base_opinion_sha256,
                    base_publication_artifact_id=existing.base_publication_artifact_id,
                    base_publication_version=existing.base_publication_version,
                    base_publication_sha256=existing.base_publication_sha256,
                    anchor_before_sha256=existing.anchor_before_sha256,
                    content_blocks=blocks_for_request,
                    task_id=task_id,
                    idempotency_key=idempotency_key,
                    now=timestamp,
                )
                if not same_note_proposal_request(existing, candidate):
                    raise NoteProposalError(
                        NoteProposalErrorCode.IDEMPOTENCY_CONFLICT,
                        status_code=409,
                        message="The idempotency key records a different proposal request",
                    )
                return NoteProposalRequestResultV1(
                    proposal=existing,
                    invocation_id=(invocation.id if invocation is not None else existing.id),
                    invocation_status=(
                        invocation.status.value if invocation is not None else "unknown"
                    ),
                    idempotent_replay=True,
                    materialised=existing.materialised,
                )

            await self._validate_citations(
                uow, investigation_id, cited_findings, cited_observations
            )
            head = await uow.analyst_opinions.get(opinion_id)
            self._require_base_matches_head(base_opinion_version, base_opinion_sha256, head)
            pinned_base_version, pinned_base_sha256 = (
                (head.version, head.content_sha256)
                if base_opinion_version is None and head is not None
                else (base_opinion_version, base_opinion_sha256)
            )
            # The article base is pinned now and validated against exactly this
            # base: a later publication revision makes the proposal unacceptable
            # (``stale_base``) instead of silently moving the note.
            try:
                base = (
                    await resolve_pinned_publication_base(
                        uow,
                        self._artifact_store,
                        artifact_id=head.base_publication_artifact_id,
                        sha256=head.base_publication_sha256,
                    )
                    if head is not None
                    else await resolve_current_publication_base(
                        uow, self._artifact_store, investigation
                    )
                )
            except ArticleBaseUnavailable as exc:
                raise NoteProposalError(
                    NoteProposalErrorCode.INVALID_ANCHOR,
                    message="The article anchors are unavailable",
                ) from exc
            anchor_text = publication_note_body_anchors(base.document).get(anchor)
            if anchor_text is None:
                raise NoteProposalError(
                    NoteProposalErrorCode.INVALID_ANCHOR,
                    message="The anchor does not exist in the pinned publication base",
                )
            anchor_before_sha256 = hashlib.sha256(anchor_text.encode("utf-8")).hexdigest()
            # Blocks are verified against exactly this pinned base and the
            # current canonical observations before Bridge is ever called.
            if blocks:
                await resolve_note_content_blocks(
                    uow=uow,
                    artifact_store=self._artifact_store,
                    investigation_id=investigation_id,
                    document=base.document,
                    anchor=anchor,
                    protocol_figures=head.protocol_figures if head is not None else (),
                    blocks=blocks,
                )
            base_note_id: UUID | None = None
            if consultation_type is NoteProposalConsultationType.REVIEW_TEXT:
                if head is None:
                    raise NoteProposalError(
                        NoteProposalErrorCode.PROVENANCE_INVALID,
                        message="A review proposal requires an existing analyst note",
                    )
                base_note = next(
                    (item for item in head.observations if item.anchor == anchor), None
                )
                if base_note is None:
                    raise NoteProposalError(
                        NoteProposalErrorCode.INVALID_ANCHOR,
                        message="A review proposal requires an existing note at its anchor",
                    )
                if base_note.bridge_draft_ref is None:
                    raise NoteProposalError(
                        NoteProposalErrorCode.PROVENANCE_INVALID,
                        message="A review proposal requires a Bridge-drafted note",
                    )
                base_note_id = base_note.id

            outcome = await advisor.request_draft(
                uow,
                AdvisorDraftingRequestV1(
                    investigation_id=investigation_id,
                    consultation_type=consultation_type,
                    anchor=anchor,
                    bridge_block_type=bridge_block_type,
                    question=draft_question,
                    evidence_refs=cited_observations,
                    finding_refs=cited_findings,
                    expected_working_state_version=expected_working_state_version,
                    expected_working_state_sha256=expected_working_state_sha256,
                    actor_id=actor_id,
                    requester_actor_kind=requester_actor_kind,
                    idempotency_key=idempotency_key,
                    purpose=("Demande ciblée de rédaction d'une note de l'analyste (M24)."),
                    # F4-D B3: the human request is linked to its task context;
                    # the proposal's own task_id stays a proposal field.
                    context_task_id=task_id,
                    revision_source_proposal_id=revision_source_proposal_id,
                ),
            )
            proposal = self._build_proposal(
                investigation_id=investigation_id,
                opinion_id=opinion_id,
                anchor=anchor,
                target_block_type=target_block_type,
                bridge_block_type=bridge_block_type,
                consultation_type=consultation_type,
                base_note_id=base_note_id,
                note_state=note_state_for_request,
                note_relation=note_relation_for_request,
                cited_findings=cited_findings,
                cited_observations=cited_observations,
                base_opinion_version=pinned_base_version,
                base_opinion_sha256=pinned_base_sha256,
                base_publication_artifact_id=base.artifact.id,
                base_publication_version=base.artifact.version,
                base_publication_sha256=base.sha256,
                anchor_before_sha256=anchor_before_sha256,
                content_blocks=blocks_for_request,
                task_id=task_id,
                idempotency_key=idempotency_key,
                now=timestamp,
                tool_invocation_id=outcome.invocation_id,
            )
            try:
                stored, created = await uow.investigation_note_proposals.append_if_absent(proposal)
            except VersionConflictError as exc:
                raise NoteProposalError(
                    NoteProposalErrorCode.IDEMPOTENCY_CONFLICT,
                    status_code=409,
                    message=str(exc),
                ) from exc
            if not created:
                invocation = await uow.tool_invocations.get(outcome.invocation_id)
                return NoteProposalRequestResultV1(
                    proposal=stored,
                    invocation_id=outcome.invocation_id,
                    invocation_status=(
                        invocation.status.value if invocation is not None else "unknown"
                    ),
                    idempotent_replay=True,
                    materialised=stored.materialised,
                )
            materialised = await self._try_materialise(uow, stored, head=head)
            if materialised is not None:
                stored = materialised
            await uow.commit()
            return NoteProposalRequestResultV1(
                proposal=stored,
                invocation_id=outcome.invocation_id,
                invocation_status=outcome.invocation_status.value,
                idempotent_replay=outcome.idempotent_replay,
                materialised=stored.materialised,
            )

    async def ingest_response(
        self,
        investigation_id: UUID,
        proposal_id: UUID,
        *,
        expected_status_version: int,
        actor: str,
        now: datetime | None = None,
    ) -> NoteProposalV1:
        """Materialise the proposal from the persisted Bridge answer, exactly."""
        del actor  # ingestion is a system write; the actor is audited by the caller
        timestamp = now or datetime.now(UTC)
        async with self._uow_factory() as uow:
            await self._require_investigation(uow, investigation_id)
            proposal = await self._require_proposal(uow, investigation_id, proposal_id)
            self._require_proposed(proposal, expected_status_version)
            if proposal.materialised:
                return proposal
            head = await uow.analyst_opinions.get(proposal.opinion_id)
            if not self._base_matches(proposal, head):
                await self._mark_stale(uow, proposal, timestamp)
                await uow.commit()
                raise NoteProposalError(
                    NoteProposalErrorCode.STALE_PROPOSAL,
                    status_code=409,
                    message="The opinion head moved after the drafting request",
                )
            answer = await self._materialised_answer(uow, proposal, head=head)
            updated = await uow.investigation_note_proposals.update_if_version(
                proposal.with_materialisation(
                    proposed_text=answer.proposed_text,
                    proposed_text_sha256=answer.proposed_text_sha256,
                    bridge_invocation_id=answer.bridge_invocation_id,
                    bridge_output_sha256=answer.bridge_output_sha256,
                    bridge_response_observation_id=answer.response_observation_id,
                    now=timestamp,
                ),
                expected_status_version=proposal.status_version,
            )
            if updated is None:
                raise NoteProposalError(NoteProposalErrorCode.STALE_PROPOSAL, status_code=409)
            await uow.commit()
            return updated

    async def reject(
        self,
        investigation_id: UUID,
        proposal_id: UUID,
        *,
        expected_status_version: int,
        actor: str,
        reason: str,
        now: datetime | None = None,
    ) -> NoteProposalV1:
        del actor
        if not reason.strip():
            raise NoteProposalError(
                NoteProposalErrorCode.INVALID_STATUS,
                message="A rejection requires a reason",
            )
        return await self._transition(
            investigation_id,
            proposal_id,
            expected_status_version=expected_status_version,
            status=NoteProposalStatus.REJECTED,
            now=now,
        )

    async def cancel(
        self,
        investigation_id: UUID,
        proposal_id: UUID,
        *,
        expected_status_version: int,
        actor: str,
        reason: str,
        now: datetime | None = None,
    ) -> NoteProposalV1:
        del actor
        if not reason.strip():
            raise NoteProposalError(
                NoteProposalErrorCode.INVALID_STATUS,
                message="A cancellation requires a reason",
            )
        return await self._transition(
            investigation_id,
            proposal_id,
            expected_status_version=expected_status_version,
            status=NoteProposalStatus.CANCELLED,
            now=now,
        )

    async def _transition(
        self,
        investigation_id: UUID,
        proposal_id: UUID,
        *,
        expected_status_version: int,
        status: NoteProposalStatus,
        now: datetime | None,
    ) -> NoteProposalV1:
        timestamp = now or datetime.now(UTC)
        async with self._uow_factory() as uow:
            await self._require_investigation(uow, investigation_id)
            proposal = await self._require_proposal(uow, investigation_id, proposal_id)
            self._require_proposed(proposal, expected_status_version)
            updated = await uow.investigation_note_proposals.update_if_version(
                proposal.with_status(status, now=timestamp),
                expected_status_version=proposal.status_version,
            )
            if updated is None:
                raise NoteProposalError(NoteProposalErrorCode.STALE_PROPOSAL, status_code=409)
            await uow.commit()
            return updated

    async def _try_materialise(
        self,
        uow: UnitOfWork,
        proposal: NoteProposalV1,
        *,
        head: AnalystOpinionV1 | None,
        now: datetime | None = None,
    ) -> NoteProposalV1 | None:
        try:
            answer = await self._materialised_answer(uow, proposal, head=head)
        except NoteProposalError:
            return None
        updated = await uow.investigation_note_proposals.update_if_version(
            proposal.with_materialisation(
                proposed_text=answer.proposed_text,
                proposed_text_sha256=answer.proposed_text_sha256,
                bridge_invocation_id=answer.bridge_invocation_id,
                bridge_output_sha256=answer.bridge_output_sha256,
                bridge_response_observation_id=answer.response_observation_id,
                now=now or datetime.now(UTC),
            ),
            expected_status_version=proposal.status_version,
        )
        if updated is None:
            raise NoteProposalError(NoteProposalErrorCode.STALE_PROPOSAL, status_code=409)
        return updated

    async def _materialised_answer(
        self,
        uow: UnitOfWork,
        proposal: NoteProposalV1,
        *,
        head: AnalystOpinionV1 | None,
    ) -> _MaterialisedAnswer:
        if proposal.tool_invocation_id is None:
            raise NoteProposalError(
                NoteProposalErrorCode.RESPONSE_PENDING,
                status_code=202,
                message="The drafting request has no advisor invocation yet",
            )
        invocation = await uow.tool_invocations.get(proposal.tool_invocation_id)
        if (
            invocation is None
            or invocation.investigation_id != proposal.investigation_id
            or invocation.tool_name != _ADVISOR_TOOL_NAME
        ):
            raise NoteProposalError(
                NoteProposalErrorCode.PROVENANCE_INVALID,
                status_code=422,
                message="The proposal does not reference a persisted advisor consultation",
            )
        responses = await self._response_observations(uow, invocation)
        if not responses:
            raise NoteProposalError(
                NoteProposalErrorCode.RESPONSE_PENDING,
                status_code=202,
                message="Bridge has not returned a persisted answer yet",
            )
        calls = await self._call_observations(uow, invocation)
        if len(calls) != 1:
            raise NoteProposalError(
                NoteProposalErrorCode.PROVENANCE_INVALID,
                status_code=422,
                message="The advisor consultation must have exactly one persisted call",
            )
        _call, call_payload = calls[0]
        if call_payload.get("consultation_type") != proposal.consultation_type.value:
            raise NoteProposalError(
                NoteProposalErrorCode.PROVENANCE_INVALID,
                status_code=422,
                message="The persisted consultation type does not match the proposal",
            )
        response, response_payload = await self._verified_response_link(uow, responses[-1])
        output_sha256 = call_payload.get("output_sha256")
        if not isinstance(output_sha256, str):
            raise NoteProposalError(NoteProposalErrorCode.PROVENANCE_INVALID)
        if response_payload.get("raw_response_sha256") != output_sha256:
            raise NoteProposalError(
                NoteProposalErrorCode.PROVENANCE_INVALID,
                status_code=422,
                message="The archived Bridge answer hash does not match the consultation",
            )
        bridge_invocation_id = call_payload.get("bridge_invocation_id")
        if not isinstance(bridge_invocation_id, str) or not self._bridge_call_has_real_provenance(
            call_payload
        ):
            raise NoteProposalError(
                NoteProposalErrorCode.PROVENANCE_INVALID,
                status_code=422,
                message="The persisted consultation does not carry real Bridge provenance",
            )
        if proposal.consultation_type is NoteProposalConsultationType.DRAFT_TEXT:
            proposed_text = self._draft_text_for_target(call_payload, proposal)
        else:
            proposed_text = await self._reviewed_text_for_target(proposal, call_payload, head=head)
        return _MaterialisedAnswer(
            proposed_text=proposed_text,
            proposed_text_sha256=_sha256_text(proposed_text),
            bridge_invocation_id=bridge_invocation_id,
            bridge_output_sha256=output_sha256,
            response_observation_id=response.id,
        )

    async def _response_observations(
        self, uow: UnitOfWork, invocation: ToolInvocation
    ) -> tuple[EvidenceObservation, ...]:
        result: list[EvidenceObservation] = []
        for observation_id in invocation.response_refs:
            observation = await uow.evidence_observations.get(observation_id)
            if (
                observation is not None
                and observation.investigation_id == invocation.investigation_id
                and observation.source == _ADVISOR_RESPONSE_SOURCE
                and observation.object_type == _ADVISOR_RESPONSE_OBJECT_TYPE
            ):
                result.append(observation)
        return tuple(sorted(result, key=lambda item: (item.observed_at, str(item.id))))

    async def _call_observations(
        self, uow: UnitOfWork, invocation: ToolInvocation
    ) -> tuple[tuple[EvidenceObservation, Mapping[str, Any]], ...]:
        result: list[tuple[EvidenceObservation, Mapping[str, Any]]] = []
        for observation_id in invocation.response_refs:
            observation = await uow.evidence_observations.get(observation_id)
            if (
                observation is None
                or observation.investigation_id != invocation.investigation_id
                or observation.source != _ADVISOR_CALL_SOURCE
                or observation.object_type != _ADVISOR_CALL_OBJECT_TYPE
            ):
                continue
            payload = await self._verified_json(observation)
            if not isinstance(payload, Mapping) or payload.get("schema") != _ADVISOR_CALL_SCHEMA:
                raise NoteProposalError(
                    NoteProposalErrorCode.PROVENANCE_INVALID,
                    status_code=422,
                    message="The persisted advisor call payload is unsupported",
                )
            result.append((observation, payload))
        return tuple(result)

    async def _load_revision_source(
        self,
        uow: UnitOfWork,
        investigation_id: UUID,
        proposal_id: UUID,
    ) -> NoteRevisionSourceV1:
        source = await self._require_proposal(uow, investigation_id, proposal_id)
        if (
            source.status is not NoteProposalStatus.PROPOSED
            or not source.materialised
            or source.proposed_text is None
            or source.proposed_text_sha256 is None
            or _sha256_text(source.proposed_text) != source.proposed_text_sha256
        ):
            raise NoteProposalError(
                NoteProposalErrorCode.REVISION_SOURCE_INVALID,
                message="The source proposal has no verified stored Bridge text",
            )
        text = source.proposed_text
        if len(text) > MAX_NOTE_REVISION_CHARS:
            raise NoteProposalError(
                NoteProposalErrorCode.REVISION_TEXT_TOO_LONG,
                message="A correction source is limited to 20,000 characters",
            )
        manifest = await self._verified_source_dossier_manifest(uow, investigation_id, source)
        citation_mappings = await resolve_note_citation_aliases(
            uow, investigation_id, text, manifest
        )
        mapped: list[dict[str, object]] = []
        finding_refs: list[UUID] = list(source.cited_finding_refs)
        observation_refs: list[UUID] = list(source.cited_observation_refs)
        for citation in citation_mappings:
            if not citation.resolved or citation.reference_id is None:
                # The correction path is the only repair route for a note whose
                # Bridge text cites an unverifiable alias. The alias stays in
                # the correspondence table as explicitly non-verifiable; no
                # canonical observation or finding is invented for it.
                mapped.append({"old_alias": citation.alias, "resolved": False})
                continue
            kind = citation.reference_kind
            if kind == "observation":
                observation_refs.append(citation.reference_id)
            elif kind == "finding":
                finding_refs.append(citation.reference_id)
            else:
                raise NoteProposalError(
                    NoteProposalErrorCode.REVISION_REFERENCE_UNRESOLVED,
                    message=f"The citation {citation.alias} is not a canonical evidence reference",
                )
            mapped.append(
                {
                    "old_alias": citation.alias,
                    "kind": kind,
                    "id": str(citation.reference_id),
                    "sha256": citation.reference_sha256 or "",
                    "resolved": True,
                }
            )
        findings = tuple(dict.fromkeys(finding_refs))
        observations = tuple(dict.fromkeys(observation_refs))
        await self._validate_citations(uow, investigation_id, findings, observations)
        return NoteRevisionSourceV1(
            proposal_id=source.id,
            anchor=source.anchor,
            bridge_block_type=source.bridge_block_type.value,
            text=text,
            text_sha256=source.proposed_text_sha256,
            observation_refs=observations,
            finding_refs=findings,
            references=tuple(mapped),
        )

    async def _citation_mappings_for_review(
        self,
        uow: UnitOfWork,
        investigation_id: UUID,
        proposal: NoteProposalV1,
    ) -> tuple[NoteProposalCitationMappingV1, ...]:
        text = proposal.proposed_text
        if not proposal.materialised or text is None:
            return ()
        try:
            manifest = await self._verified_source_dossier_manifest(uow, investigation_id, proposal)
        except NoteProposalError:
            manifest = None
        return await resolve_note_citation_aliases(
            uow,
            investigation_id,
            text,
            manifest,
            selected_finding_refs=proposal.cited_finding_refs,
            selected_observation_refs=proposal.cited_observation_refs,
        )

    async def _verified_source_dossier_manifest(
        self,
        uow: UnitOfWork,
        investigation_id: UUID,
        source: NoteProposalV1,
    ) -> Sequence[object]:
        if (
            source.proposed_text is None
            or source.proposed_text_sha256 is None
            or _sha256_text(source.proposed_text) != source.proposed_text_sha256
            or source.tool_invocation_id is None
        ):
            raise NoteProposalError(NoteProposalErrorCode.REVISION_SOURCE_INVALID)
        invocation = await uow.tool_invocations.get(source.tool_invocation_id)
        if (
            invocation is None
            or invocation.investigation_id != investigation_id
            or invocation.tool_name != _ADVISOR_TOOL_NAME
        ):
            raise NoteProposalError(NoteProposalErrorCode.REVISION_SOURCE_INVALID)
        calls = await self._call_observations(uow, invocation)
        if len(calls) != 1:
            raise NoteProposalError(NoteProposalErrorCode.REVISION_SOURCE_INVALID)
        _call, call_payload = calls[0]
        if (
            call_payload.get("consultation_type") != NoteProposalConsultationType.DRAFT_TEXT.value
            or call_payload.get("output_sha256") != source.bridge_output_sha256
            or not self._bridge_call_has_real_provenance(call_payload)
        ):
            raise NoteProposalError(NoteProposalErrorCode.REVISION_SOURCE_INVALID)
        responses = await self._response_observations(uow, invocation)
        if not responses or source.bridge_response_observation_id not in {
            item.id for item in responses
        }:
            raise NoteProposalError(NoteProposalErrorCode.REVISION_SOURCE_INVALID)
        _response, response_payload = await self._verified_response_link(uow, responses[-1])
        if response_payload.get("raw_response_sha256") != call_payload.get("output_sha256"):
            raise NoteProposalError(NoteProposalErrorCode.REVISION_SOURCE_INVALID)
        if self._draft_text_for_target(call_payload, source) != source.proposed_text:
            raise NoteProposalError(NoteProposalErrorCode.REVISION_SOURCE_INVALID)
        manifest = call_payload.get("dossier_manifest")
        if not isinstance(manifest, list):
            raise NoteProposalError(
                NoteProposalErrorCode.REVISION_REFERENCE_UNRESOLVED,
                message="The source dossier has no verifiable reference mapping",
            )
        return manifest

    async def _verified_response_link(
        self, uow: UnitOfWork, observation: EvidenceObservation
    ) -> tuple[EvidenceObservation, Mapping[str, Any]]:
        payload = await self._verified_json(observation)
        if (
            not isinstance(payload, Mapping)
            or payload.get("schema") != _ADVISOR_RESPONSE_LINK_SCHEMA
            or payload.get("stage") != "response_received"
        ):
            raise NoteProposalError(
                NoteProposalErrorCode.PROVENANCE_INVALID,
                status_code=422,
                message="The persisted Bridge response link is unsupported",
            )
        raw_sha256 = payload.get("raw_response_sha256")
        raw_blob_id = payload.get("raw_response_blob_id")
        if not isinstance(raw_sha256, str) or not isinstance(raw_blob_id, str):
            raise NoteProposalError(NoteProposalErrorCode.PROVENANCE_INVALID, status_code=422)
        try:
            raw_bytes = await self._artifact_store.read_bytes(UUID(raw_blob_id), max_bytes=None)
        except (KeyError, OSError, TypeError, ValueError) as exc:
            raise NoteProposalError(
                NoteProposalErrorCode.RESPONSE_UNUSABLE,
                status_code=422,
                message="The archived Bridge answer is no longer readable",
            ) from exc
        if _sha256_bytes(raw_bytes) != raw_sha256:
            raise NoteProposalError(
                NoteProposalErrorCode.PROVENANCE_INVALID,
                status_code=422,
                message="The archived Bridge answer does not match its recorded hash",
            )
        return observation, payload

    async def _verified_json(self, observation: EvidenceObservation) -> object:
        try:
            raw = await self._artifact_store.read_bytes(observation.blob_id, max_bytes=None)
        except (KeyError, OSError, TypeError, ValueError) as exc:
            raise NoteProposalError(
                NoteProposalErrorCode.RESPONSE_UNUSABLE,
                status_code=422,
                message="The persisted advisor observation is no longer readable",
            ) from exc
        if _sha256_bytes(raw) != observation.sha256:
            raise NoteProposalError(
                NoteProposalErrorCode.PROVENANCE_INVALID,
                status_code=422,
                message="The persisted advisor observation does not match its hash",
            )
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise NoteProposalError(
                NoteProposalErrorCode.PROVENANCE_INVALID,
                status_code=422,
                message="The persisted advisor observation is not valid JSON",
            ) from exc

    @staticmethod
    def _bridge_call_has_real_provenance(call: Mapping[str, Any]) -> bool:
        """Mirror the ADR-0011 D4 provenance predicate for a persisted call."""
        invocation_id = call.get("bridge_invocation_id")
        output_sha256 = call.get("output_sha256")
        output = call.get("output")
        provenance = output.get("bridge_provenance") if isinstance(output, Mapping) else None
        if (
            call.get("advisor_status") not in _ACCEPTED_ADVISOR_STATUSES
            or call.get("bridge_invocation_id_kind") != "conversation_turn"
            or not isinstance(invocation_id, str)
            or not isinstance(output_sha256, str)
            or len(output_sha256) != 64
            or any(character not in "0123456789abcdef" for character in output_sha256)
            or not isinstance(output, Mapping)
            or not isinstance(provenance, Mapping)
            or provenance.get("bridge_invocation_id") != invocation_id
            or provenance.get("bridge_invocation_id_kind") != "conversation_turn"
            or provenance.get("output_sha256") != output_sha256
            or output.get("output_sha256") != output_sha256
            or not isinstance(call.get("input_refs"), list)
            or provenance.get("input_refs") != call.get("input_refs")
        ):
            return False
        try:
            return str(UUID(invocation_id)) == invocation_id
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _draft_text_for_target(call: Mapping[str, Any], proposal: NoteProposalV1) -> str:
        output = call.get("output")
        if not isinstance(output, Mapping):
            raise NoteProposalError(NoteProposalErrorCode.PROVENANCE_INVALID)
        usable_output = output.get("usable") is True
        matched: set[str] = set()
        for block in output.get("blocks", ()):
            if not isinstance(block, Mapping):
                continue
            if (
                block.get("block_type") != proposal.bridge_block_type.value
                or block.get("form") != "analyst_note"
                or block.get("anchor") != proposal.anchor
            ):
                continue
            block_usable = block.get("usable") is True or (
                "usable" not in block
                and usable_output
                and call.get("advisor_status") == "succeeded"
            )
            if not block_usable:
                continue
            text = _block_text(block)
            if text is None or not text.strip():
                continue
            matched.add(text)
        if not matched:
            raise NoteProposalError(
                NoteProposalErrorCode.RESPONSE_UNUSABLE,
                status_code=422,
                message="The Bridge answer contains no usable note draft for this anchor",
            )
        if len(matched) > 1:
            raise NoteProposalError(
                NoteProposalErrorCode.PROVENANCE_INVALID,
                status_code=422,
                message="The Bridge answer contains ambiguous note drafts for this anchor",
            )
        proposed_text = matched.pop()
        if is_manifestly_non_note_text(proposed_text):
            raise NoteProposalError(
                NoteProposalErrorCode.RESPONSE_UNUSABLE,
                status_code=422,
                message="The Bridge reply asks for clarification or refuses drafting",
            )
        return proposed_text

    async def _reviewed_text_for_target(
        self,
        proposal: NoteProposalV1,
        call: Mapping[str, Any],
        *,
        head: AnalystOpinionV1 | None,
    ) -> str:
        if head is None or proposal.base_note_id is None:
            raise NoteProposalError(
                NoteProposalErrorCode.PROVENANCE_INVALID,
                status_code=422,
                message="The reviewed note is no longer available",
            )
        note = next((item for item in head.observations if item.id == proposal.base_note_id), None)
        if note is None or note.anchor != proposal.anchor:
            raise NoteProposalError(
                NoteProposalErrorCode.STALE_PROPOSAL,
                status_code=409,
                message="The reviewed note is no longer in the current opinion",
            )
        reviewed_sha256 = _sha256_text(note.text)
        units = call.get("review_units")
        review_units = units if isinstance(units, list) else []
        matching_units = [
            unit
            for unit in review_units
            if isinstance(unit, Mapping)
            and unit.get("reviewed_text_sha256") == reviewed_sha256
            and unit.get("form") == "analyst_note"
            and unit.get("block_type") == proposal.bridge_block_type.value
            and unit.get("anchor") == proposal.anchor
        ]
        output = call.get("output")
        reviews = output.get("reviews", ()) if isinstance(output, Mapping) else ()
        usable = False
        if isinstance(reviews, (list, tuple)):
            for unit in matching_units:
                for review in reviews:
                    if not (
                        isinstance(review, Mapping)
                        and review.get("unit_id") == unit.get("unit_id")
                        and isinstance(review.get("remarks"), list)
                        and review.get("remarks")
                    ):
                        continue
                    if review.get("usable") is True or (
                        "usable" not in review
                        and isinstance(output, Mapping)
                        and output.get("usable") is True
                        and call.get("advisor_status") == "succeeded"
                    ):
                        usable = True
        if not usable:
            raise NoteProposalError(
                NoteProposalErrorCode.RESPONSE_UNUSABLE,
                status_code=422,
                message="The Bridge answer contains no usable review for this note",
            )
        return note.text

    @staticmethod
    def _base_matches(proposal: NoteProposalV1, head: AnalystOpinionV1 | None) -> bool:
        if head is None:
            return proposal.base_opinion_version is None and proposal.base_opinion_sha256 is None
        return (
            proposal.base_opinion_version == head.version
            and proposal.base_opinion_sha256 == head.content_sha256
        )

    async def _mark_stale(self, uow: UnitOfWork, proposal: NoteProposalV1, now: datetime) -> None:
        updated = await uow.investigation_note_proposals.update_if_version(
            proposal.with_status(NoteProposalStatus.STALE, now=now),
            expected_status_version=proposal.status_version,
        )
        if updated is None:
            raise NoteProposalError(NoteProposalErrorCode.STALE_PROPOSAL, status_code=409)

    @staticmethod
    def _require_anchor_target(anchor: str, target_block_type: NoteTargetBlockType) -> None:
        try:
            expected = anchor_target_block_type(anchor)
        except ValueError as exc:
            raise NoteProposalError(NoteProposalErrorCode.INVALID_ANCHOR, message=str(exc)) from exc
        if target_block_type is not expected:
            raise NoteProposalError(
                NoteProposalErrorCode.INVALID_TARGET,
                message="The target block type does not match the anchor",
            )

    @staticmethod
    def _require_base_pair(
        base_opinion_version: int | None, base_opinion_sha256: str | None
    ) -> None:
        if (base_opinion_version is None) != (base_opinion_sha256 is None):
            raise NoteProposalError(
                NoteProposalErrorCode.PROVENANCE_INVALID,
                message="The base opinion version and hash are a pair",
            )
        if base_opinion_version is not None and base_opinion_version < 1:
            raise NoteProposalError(
                NoteProposalErrorCode.PROVENANCE_INVALID,
                message="The base opinion version must be >= 1",
            )

    @staticmethod
    def _require_base_matches_head(
        base_opinion_version: int | None,
        base_opinion_sha256: str | None,
        head: AnalystOpinionV1 | None,
    ) -> None:
        if base_opinion_version is None:
            return
        if (
            head is None
            or head.version != base_opinion_version
            or head.content_sha256 != base_opinion_sha256
        ):
            raise NoteProposalError(
                NoteProposalErrorCode.STALE_PROPOSAL,
                status_code=409,
                message="The requested base opinion is not the current head",
            )

    @staticmethod
    def _require_proposed(proposal: NoteProposalV1, expected_status_version: int) -> None:
        if proposal.status is not NoteProposalStatus.PROPOSED:
            raise NoteProposalError(
                NoteProposalErrorCode.INVALID_STATUS,
                status_code=409,
                message=f"The proposal is already {proposal.status.value}",
            )
        if proposal.status_version != expected_status_version:
            raise NoteProposalError(
                NoteProposalErrorCode.STALE_PROPOSAL,
                status_code=409,
                message="The proposal status version changed",
            )

    async def _require_investigation(self, uow: UnitOfWork, investigation_id: UUID) -> Any:
        investigation = await uow.analyst_investigations.get(investigation_id)
        if investigation is None:
            raise NoteProposalError(NoteProposalErrorCode.INVESTIGATION_NOT_FOUND, status_code=404)
        return investigation

    async def _require_proposal(
        self, uow: UnitOfWork, investigation_id: UUID, proposal_id: UUID
    ) -> NoteProposalV1:
        proposal = await uow.investigation_note_proposals.get(proposal_id)
        if proposal is None or proposal.investigation_id != investigation_id:
            raise NoteProposalError(NoteProposalErrorCode.NOTE_PROPOSAL_NOT_FOUND, status_code=404)
        return proposal

    async def _validate_citations(
        self,
        uow: UnitOfWork,
        investigation_id: UUID,
        finding_refs: tuple[UUID, ...],
        observation_refs: tuple[UUID, ...],
    ) -> None:
        findings = await uow.investigation_findings.list_for_investigation(investigation_id)
        superseded = {
            item.supersedes for item in findings if getattr(item, "supersedes", None) is not None
        }
        current = {
            item.id: item
            for item in findings
            if item.investigation_id == investigation_id and item.id not in superseded
        }
        observations = {
            item.id: item
            for item in await uow.evidence_observations.list_for_investigation(investigation_id)
            if item.investigation_id == investigation_id
        }
        missing_findings = [item for item in finding_refs if item not in current]
        if missing_findings:
            raise NoteProposalError(
                NoteProposalErrorCode.INVALID_CITATION,
                message="A cited finding is absent from the investigation",
            )
        for item in observation_refs:
            observation = observations.get(item)
            if observation is None:
                raise NoteProposalError(
                    NoteProposalErrorCode.INVALID_CITATION,
                    message="A cited observation is absent from the investigation",
                )
            if is_advisory_observation(observation):
                raise NoteProposalError(
                    NoteProposalErrorCode.ADVISORY_NOT_EVIDENCE,
                    message="Bridge advisory material cannot be cited as note evidence",
                )

    async def _resolve_blocks_for_display(
        self,
        uow: UnitOfWork,
        investigation: Any,
        proposal: NoteProposalV1,
        head: AnalystOpinionV1 | None,
    ) -> tuple[tuple[ResolvedNoteContentBlockV1, ...], str | None]:
        """Resolve the review-screen preview; a refusal is reported, never hidden."""
        if not proposal.content_blocks:
            return (), None
        try:
            base = (
                await resolve_pinned_publication_base(
                    uow,
                    self._artifact_store,
                    artifact_id=proposal.base_publication_artifact_id,
                    sha256=proposal.base_publication_sha256,
                )
                if proposal.base_publication_artifact_id is not None
                and proposal.base_publication_sha256 is not None
                else await resolve_current_publication_base(
                    uow, self._artifact_store, investigation
                )
            )
        except ArticleBaseUnavailable:
            return (), NoteProposalErrorCode.NOTE_BLOCK_REF_STALE.value
        try:
            resolved = await resolve_note_content_blocks(
                uow=uow,
                artifact_store=self._artifact_store,
                investigation_id=proposal.investigation_id,
                document=base.document,
                anchor=proposal.anchor,
                protocol_figures=head.protocol_figures if head is not None else (),
                blocks=proposal.content_blocks,
            )
        except NoteProposalError as exc:
            return (), exc.code.value
        return resolved, None

    async def _anchor_excerpt(
        self, uow: UnitOfWork, investigation: Any, proposal: NoteProposalV1
    ) -> str | None:
        if (
            proposal.base_publication_artifact_id is not None
            and proposal.base_publication_sha256 is not None
        ):
            try:
                base = await resolve_pinned_publication_base(
                    uow,
                    self._artifact_store,
                    artifact_id=proposal.base_publication_artifact_id,
                    sha256=proposal.base_publication_sha256,
                )
                text = publication_note_body_anchors(base.document).get(proposal.anchor)
            except ArticleBaseUnavailable:
                return None
            if text is None:
                return None
            return " ".join(text.split())[:160].rstrip() or None
        # Proposals created before the identity pin have no base to read; keep
        # their historical excerpt from the current article snapshot.
        if self._article_snapshots is None:
            return None
        try:
            snapshot = await self._article_snapshots.resolve(investigation.synthesis_artifact_id)
        except Exception:
            return None
        for item in snapshot.article.publication_anchors:
            if item.anchor == proposal.anchor:
                return item.excerpt
        return None

    @staticmethod
    def _build_proposal(
        *,
        investigation_id: UUID,
        opinion_id: UUID,
        anchor: str,
        target_block_type: NoteTargetBlockType,
        bridge_block_type: OpinionBlockType,
        consultation_type: NoteProposalConsultationType,
        base_note_id: UUID | None,
        note_state: AnalystObservationState,
        note_relation: AnalystObservationRelation,
        cited_findings: tuple[UUID, ...],
        cited_observations: tuple[UUID, ...],
        base_opinion_version: int | None,
        base_opinion_sha256: str | None,
        base_publication_artifact_id: UUID | None,
        base_publication_version: int | None,
        base_publication_sha256: str | None,
        anchor_before_sha256: str | None,
        content_blocks: tuple[NoteContentBlockV1, ...],
        task_id: UUID | None,
        idempotency_key: str,
        now: datetime,
        tool_invocation_id: UUID | None = None,
    ) -> NoteProposalV1:
        return NoteProposalV1(
            id=uuid4(),
            investigation_id=investigation_id,
            opinion_id=opinion_id,
            anchor=anchor,
            target_block_type=target_block_type,
            bridge_block_type=bridge_block_type,
            consultation_type=consultation_type,
            base_note_id=base_note_id,
            note_state=note_state,
            note_relation=note_relation,
            cited_finding_refs=cited_findings,
            cited_observation_refs=cited_observations,
            base_opinion_version=base_opinion_version,
            base_opinion_sha256=base_opinion_sha256,
            base_publication_artifact_id=base_publication_artifact_id,
            base_publication_version=base_publication_version,
            base_publication_sha256=base_publication_sha256,
            anchor_before_sha256=anchor_before_sha256,
            content_blocks=content_blocks,
            task_id=task_id,
            idempotency_key=idempotency_key,
            status=NoteProposalStatus.PROPOSED,
            status_version=1,
            tool_invocation_id=tool_invocation_id,
            created_at=now,
            updated_at=now,
        )


__all__ = [
    "AdvisorDraftingOutcomeV1",
    "AdvisorDraftingPort",
    "AdvisorDraftingRequestV1",
    "CanonicalCodeObservationBlobV1",
    "CanonicalCodeSourceUnavailableError",
    "NoteArticleElementFactV1",
    "NoteContentBlockContextV1",
    "NoteObservationFactV1",
    "NoteProposalDiffV1",
    "NoteProposalError",
    "NoteProposalErrorCode",
    "NoteProposalRequestResultV1",
    "OpinionNoteProposalService",
    "ResolvedArticleElementBlockV1",
    "ResolvedCanonicalCodeBlockV1",
    "ResolvedIocTableBlockV1",
    "ResolvedIocTableRowV1",
    "ResolvedNoteContentBlockV1",
    "ResolvedProtocolFigureBlockV1",
    "advisor_consult_arguments",
    "canonical_code_excerpt_bytes",
    "default_drafting_question",
    "default_review_question",
    "load_note_content_block_context",
    "note_article_element_facts",
    "note_article_element_refusal",
    "resolve_canonical_code_observation_blob",
    "resolve_note_content_blocks",
    "validate_note_content_blocks",
]
