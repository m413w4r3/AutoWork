"""Versioned editorial drafts and review decisions for analyst opinions."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol, cast
from uuid import UUID, uuid5

from pydantic import ValidationError

from cti_app.application.analyst_opinion_inputs import ImplantMaterialEdit
from cti_app.application.identity import is_human_actor_id
from cti_app.application.investigation_article_anchors import (
    ArticleBaseUnavailable,
    resolve_current_publication_base,
    resolve_pinned_publication_base,
)
from cti_app.application.investigation_contracts import (
    OperatorOpinionProtocolFigureSelectionV1,
    OperatorOpinionProtocolFiguresV1,
)
from cti_app.application.investigation_tools import (
    ToolConfidentiality,
    ToolDefinition,
    ToolEffect,
    ToolExecutionContext,
    ToolRegistry,
    ToolResult,
)
from cti_app.application.opinion_note_proposals import (
    NoteProposalError,
    is_manifestly_non_note_text,
    resolve_note_citation_aliases,
    resolve_note_content_blocks,
)
from cti_app.application.persistence import UnitOfWork, UnitOfWorkFactory
from cti_app.application.production_artifact_store import (
    ProductionArtifactStore,
    ProductionReuseStorageUnavailableError,
)
from cti_app.application.research_context_builder import ArticleSnapshotPort
from cti_app.domain.analyst_opinion import (
    AnalystObservationRelation,
    AnalystObservationState,
    AnalystObservationV1,
    AnalystOpinionStatus,
    AnalystOpinionV1,
    BridgeDraftReferenceV1,
    BridgeReviewReferenceV1,
    CitationViolation,
    CitationViolationCode,
    HumanNoteEditProvenanceV1,
    ImplantMaterialEditorialV1,
    ImplantMaterialType,
    NoteCitationAliasV1,
    NoteCitationProjectionV1,
    NoteCitationReferenceKind,
    OpinionBlock,
    OpinionBlockType,
    OpinionClaimQualification,
    OpinionOperatorFigureV1,
    OpinionProtocolFigureV1,
    OpinionWriterKind,
    opinion_blocks_with_implant_materials,
    opinion_blocks_with_observations,
    opinion_bridge_drafting_summary,
    opinion_internal_text_markers,
    project_note_citation_text,
    verify_opinion_citations,
)
from cti_app.domain.editorial import (
    AnalystDecision,
    AnalystDecisionTargetType,
    AnalystDecisionType,
)
from cti_app.domain.investigation import (
    EvidenceKind,
    EvidenceObservation,
    FindingAssessment,
    FindingKind,
    InvestigationFinding,
    NoveltyClass,
    TLPLevel,
    ToolInvocationStatus,
    is_advisory_observation,
)
from cti_app.domain.opinion_note_proposal import (
    NoteProposalAcceptanceV1,
    NoteProposalConsultationType,
    NoteProposalStatus,
    NoteProposalV1,
    note_draft_text_from_sentences,
    note_proposal_note_id,
)
from cti_app.domain.production import (
    AnalystInvestigation,
    ProductionArtifact,
    ProductionArtifactStage,
    ProductionArtifactStatus,
    ProseAuthority,
)
from cti_app.domain.protocol_model import ProtocolDiagramKind
from cti_app.domain.media_assets import MediaAssetKind
from cti_app.domain.publication_document import (
    publication_document_article_v5_body,
    publication_document_from_json,
    publication_note_body_anchors,
    serialize_publication_document,
)

_OPINION_NAMESPACE = UUID("f141ae8e-999c-4a7f-b07d-5ffb0bd7b86d")
_DECISION_NAMESPACE = UUID("6fd4bf30-7369-4c64-9bf4-d5bd17c67ce2")
_NOTE_PROPOSAL_DECISION_NAMESPACE = UUID("c7f0a2e4-5b3d-5a61-9e2f-47d8b0c6f193")
_NOTE_ACCEPTANCE_AUTHOR = "system:note-acceptance"
_OPERATOR_NOTE_NAMESPACE = UUID("a6088d45-c437-4d6c-9d7b-0cc75a789410")
OPERATOR_OPINION_SCHEMA_VERSION = "operator-opinion.v1"
_OPERATOR_BLOCK_TYPES = tuple(
    item
    for item in OpinionBlockType
    if item not in {OpinionBlockType.ANALYST_OBSERVATIONS, OpinionBlockType.IMPLANT_MATERIALS}
)


def _is_projection_drift_check_profile(checks: Mapping[str, Any]) -> bool:
    return (
        bool(checks)
        and checks.get("exact_projection") is False
        and all(value is True for name, value in checks.items() if name != "exact_projection")
    )


def _accepted_text_correction_validation(validation: Any) -> bool:
    if not isinstance(validation, Mapping) or validation.get("passed") is not True:
        return False
    if validation.get("accepted_exception") != "exact_projection":
        return False
    method = validation.get("method")
    checks_before = validation.get("checks_before")
    checks_after = validation.get("checks_after")
    if (
        not isinstance(checks_before, Mapping)
        or not isinstance(checks_after, Mapping)
        or set(checks_before) != set(checks_after)
        or not isinstance(validation.get("warnings"), list)
    ):
        return False
    if not _is_projection_drift_check_profile(checks_after):
        return False
    if method == "canonical_publication_qa_v5_with_declared_text_edit":
        return checks_before.get("exact_projection") is True and all(
            value is True for value in checks_before.values()
        )
    if method == "canonical_publication_qa_v5_with_declared_text_edit_chained":
        return checks_before == checks_after and _is_projection_drift_check_profile(checks_before)
    return False


_CONFIRMED_VERDICTS = frozenset({"confirmed", "confirmé"})


class OpinionErrorCode(StrEnum):
    OPINION_NOT_FOUND = "opinion_not_found"
    INVESTIGATION_NOT_FOUND = "investigation_not_found"
    STALE_VERSION = "stale_version"
    VERSION_HASH_MISMATCH = "version_hash_mismatch"
    CITATIONS_INVALID = "citations_invalid"
    TLP_FORBIDDEN = "tlp_forbidden"
    DO_NOT_SUBMIT = "do_not_submit"
    STALE_BASE = "stale_base"
    BASE_INVALID = "base_publication_invalid"
    BASE_IDENTITY_MISMATCH = "base_identity_mismatch"
    SYNTHESIS_IDENTITY_MISMATCH = "synthesis_identity_mismatch"
    OPINION_NOT_APPROVED = "opinion_not_approved"
    OPINION_NOT_DRAFT = "opinion_not_draft"
    BRIDGE_DRAFTING_ACK_REQUIRED = "bridge_drafting_ack_required"
    OPINION_TEXT_MARKERS_FOUND = "opinion_text_markers_found"
    INVALID_SELECTION = "invalid_selection"
    REVIEW_TEXT_STALE = "review_text_stale"
    INVALID_OBSERVATION_ANCHOR = "invalid_observation_anchor"
    INVALID_STATE = "invalid_opinion_state"
    REBASE_BASE_INVALID = "opinion_rebase_base_invalid"
    REBASE_CURRENT_BASE_INVALID = "opinion_rebase_current_base_invalid"
    REBASE_SOURCE_BASE_INVALID = "opinion_rebase_source_base_invalid"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    PROTOCOL_FIGURES_INVALID = "invalid_protocol_figures"
    PROTOCOL_FIGURES_NOT_IN_INVESTIGATION = "protocol_figures_not_in_investigation"
    PROTOCOL_FIGURES_UNAVAILABLE = "protocol_figures_unavailable"
    OPERATOR_FIGURES_INVALID = "invalid_operator_figures"
    OPERATOR_FIGURES_NOT_IN_INVESTIGATION = "operator_figures_not_in_investigation"
    OPERATOR_FIGURES_UNAVAILABLE = "operator_figures_unavailable"
    BRIDGE_AUTHORSHIP_REQUIRED = "bridge_authorship_required"
    BRIDGE_PROSE_FORBIDDEN = "bridge_prose_forbidden"
    BRIDGE_MODIFIED_PROSE_FORBIDDEN = "bridge_modified_prose_forbidden"
    NOTE_PROPOSAL_NOT_FOUND = "note_proposal_not_found"
    NOTE_NOT_FOUND = "note_not_found"
    STALE_NOTE_PROPOSAL = "stale_note_proposal"
    NOTE_ANCHOR_TEXT_CHANGED = "note_anchor_text_changed"
    BRIDGE_PROVENANCE_INVALID = "bridge_provenance_invalid"
    BRIDGE_RESPONSE_UNUSABLE = "bridge_response_unusable"
    NOTE_CONTENT_BLOCK_INVALID = "invalid_note_content_block"
    NOTE_BLOCK_REF_STALE = "note_block_ref_stale"
    NOTE_CHART_WITHOUT_EVIDENCE = "note_chart_without_evidence"
    NOTE_FIGURE_SOURCE_MISSING = "note_figure_source_missing"
    NOTE_CODE_REF_STALE = "note_code_ref_stale"
    NOTE_IOC_REF_UNRESOLVED = "note_ioc_ref_unresolved"


class OpinionError(ValueError):
    """Typed refusal for invalid opinion state, evidence, or review operations."""

    def __init__(
        self,
        code: OpinionErrorCode,
        *,
        citation_violations: tuple[CitationViolation, ...] = (),
        publication_text_markers: tuple[dict[str, str], ...] = (),
        field_path: str | None = None,
        message: str | None = None,
    ) -> None:
        self.code = code
        self.citation_violations = citation_violations
        self.publication_text_markers = publication_text_markers
        self.field_path = field_path
        super().__init__(message or code.value)


class _OperatorOpinionInputError(ValueError):
    def __init__(self, code: str, field_path: str) -> None:
        self.code = code
        self.field_path = field_path
        super().__init__(f"{code}: {field_path}")


_PROJECTION_BLOCK_TYPES = frozenset(
    {OpinionBlockType.ANALYST_OBSERVATIONS, OpinionBlockType.IMPLANT_MATERIALS}
)


def _require_bridge_provenanced_text(*, draft_ref: BridgeDraftReferenceV1 | None) -> None:
    """Require one publishable text to be the exact text a Bridge draft produced."""
    if draft_ref is None:
        raise OpinionError(
            OpinionErrorCode.BRIDGE_AUTHORSHIP_REQUIRED,
            message=(
                "bridge_only publishable prose requires a persisted Bridge draft "
                "reference; Bridge authorship must be proven, not declared."
            ),
        )
    if draft_ref.operator_modified:
        raise OpinionError(
            OpinionErrorCode.BRIDGE_MODIFIED_PROSE_FORBIDDEN,
            message="Prose modified after Bridge is forbidden in a bridge_only investigation.",
        )


def _require_complete_bridge_provenance(opinion: AnalystOpinionV1) -> None:
    """Require verified Bridge origin, allowing only an audited human note edit."""
    for block in opinion.blocks:
        if block.block_type in _PROJECTION_BLOCK_TYPES:
            continue
        _require_bridge_provenanced_text(draft_ref=block.bridge_draft_ref)
    for note in opinion.observations:
        if note.human_edit is not None:
            if note.bridge_draft_ref is None or note.bridge_draft_ref.source_observation_id is None:
                raise OpinionError(OpinionErrorCode.BRIDGE_PROVENANCE_INVALID)
        elif note.citation_projection is not None:
            if (
                note.bridge_draft_ref is None
                or note.bridge_draft_ref.source_text_sha256 is None
                or note.bridge_draft_ref.source_observation_id is None
            ):
                raise OpinionError(OpinionErrorCode.BRIDGE_PROVENANCE_INVALID)
        else:
            _require_bridge_provenanced_text(draft_ref=note.bridge_draft_ref)
    material_section = opinion.implant_materials_section
    if material_section is not None and material_section.text.strip():
        _require_bridge_provenanced_text(draft_ref=material_section.bridge_draft_ref)
    if opinion.unresolved_points:
        raise OpinionError(
            OpinionErrorCode.BRIDGE_PROSE_FORBIDDEN,
            message=(
                "unresolved_points must be empty in a bridge_only investigation; report "
                "Bridge limits through a provenanced block or note instead."
            ),
        )


async def require_bridge_only_provenance(
    investigation: AnalystInvestigation,
    opinion: AnalystOpinionV1 | None,
    *,
    writer_kind: OpinionWriterKind,
    verify_bridge_provenance: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """The single ADR-0011 D4 prose-authority gate for opinion-version writers.

    ``legacy`` investigations retain the deprecated behaviour and this gate does
    nothing.  In ``bridge_only`` an operator-tool or Bridge-led writer can never
    author opinion prose. Human and system writers must present verified Bridge
    provenance; only a human-authored, audited edit of an existing Bridge note
    may differ from its source text. The persisted consultation is re-verified
    by ``verify_bridge_provenance``.
    """
    authority = investigation.prose_authority
    if not isinstance(authority, ProseAuthority):
        authority = ProseAuthority(authority)
    if authority is not ProseAuthority.BRIDGE_ONLY:
        return
    if writer_kind in {OpinionWriterKind.OPERATOR_TOOL, OpinionWriterKind.BRIDGE_LED}:
        raise OpinionError(
            OpinionErrorCode.BRIDGE_AUTHORSHIP_REQUIRED,
            message=(
                f"A {writer_kind.value} writer cannot author opinion prose in a "
                "bridge_only investigation."
            ),
        )
    if opinion is None:
        raise TypeError("A human or system opinion writer requires the opinion being written")
    _require_complete_bridge_provenance(opinion)
    if verify_bridge_provenance is None:
        raise TypeError("bridge_only provenance verification requires the persisted observations")
    await verify_bridge_provenance()


class ClaimKnowledgeView(Protocol):
    """Small structural view consumed from FindingService without coupling to its module."""

    @property
    def claim_id(self) -> str: ...

    @property
    def claim_statement(self) -> str: ...

    @property
    def verdict(self) -> str: ...

    @property
    def current_findings(self) -> tuple[InvestigationFinding, ...]: ...

    @property
    def favorable_observations(self) -> tuple[EvidenceObservation, ...]: ...

    @property
    def contradictory_observations(self) -> tuple[EvidenceObservation, ...]: ...

    @property
    def qualified_observations(self) -> tuple[EvidenceObservation, ...]: ...

    @property
    def absence_of_evidence(self) -> bool: ...


class ClaimKnowledgeProvider(Protocol):
    async def knowledge_of_claim(
        self, investigation_id: UUID, claim_id: str
    ) -> ClaimKnowledgeView: ...


class FindingServiceClaimKnowledgeProvider:
    """Adapt the public FindingService method to the local claim-knowledge port."""

    def __init__(
        self,
        *,
        uow_factory: UnitOfWorkFactory,
        article_snapshots: ArticleSnapshotPort,
    ) -> None:
        self._uow_factory = uow_factory
        self._article_snapshots = article_snapshots

    async def knowledge_of_claim(self, investigation_id: UUID, claim_id: str) -> ClaimKnowledgeView:
        from cti_app.application.investigation_findings import FindingService

        async with self._uow_factory() as uow:
            service = FindingService(
                findings=uow.investigation_findings,
                observations=uow.evidence_observations,
                article_snapshots=self._article_snapshots,
            )
            return await service.knowledge_of_claim(investigation_id, claim_id)


@dataclass(frozen=True, slots=True)
class OpinionCompositionSelection:
    """Optional finding, claim, and block filters for deterministic composition."""

    finding_ids: tuple[UUID, ...] = ()
    claim_ids: tuple[str, ...] = ()
    block_types: tuple[OpinionBlockType, ...] = tuple(
        item
        for item in OpinionBlockType
        if item not in {OpinionBlockType.ANALYST_OBSERVATIONS, OpinionBlockType.IMPLANT_MATERIALS}
    )

    def __post_init__(self) -> None:
        if any(not isinstance(item, UUID) for item in self.finding_ids):
            raise TypeError("finding_ids must contain UUID values")
        if any(not item.strip() for item in self.claim_ids):
            raise ValueError("claim_ids must not contain empty values")
        if any(not isinstance(item, OpinionBlockType) for item in self.block_types):
            raise TypeError("block_types must contain OpinionBlockType values")
        object.__setattr__(self, "finding_ids", tuple(dict.fromkeys(self.finding_ids)))
        object.__setattr__(self, "claim_ids", tuple(dict.fromkeys(self.claim_ids)))
        object.__setattr__(self, "block_types", tuple(dict.fromkeys(self.block_types)))


@dataclass(frozen=True, slots=True)
class OpinionOperatorFigureSelection:
    screenshot_id: UUID
    caption: str

    def __post_init__(self) -> None:
        if not isinstance(self.screenshot_id, UUID):
            raise TypeError("Operator screenshot selections require UUID identities")
        if not isinstance(self.caption, str) or not self.caption.strip() or len(self.caption) > 500:
            raise ValueError("Operator screenshot captions must contain 1 to 500 characters")


@dataclass(frozen=True, slots=True)
class OpinionRevisionEdits:
    blocks: tuple[OpinionBlock, ...]
    unresolved_points: tuple[str, ...] = ()
    protocol_figures: tuple[OpinionProtocolFigureV1, ...] | None = None
    operator_figures: tuple[OpinionOperatorFigureSelection, ...] | None = None
    observations: tuple[AnalystObservationV1, ...] | None = None
    implant_materials: tuple[ImplantMaterialEditorialV1, ...] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "blocks", tuple(self.blocks))
        object.__setattr__(self, "unresolved_points", tuple(self.unresolved_points))
        if any(not isinstance(item, OpinionBlock) for item in self.blocks):
            raise TypeError("Opinion edits must contain OpinionBlock values")
        if self.protocol_figures is not None:
            object.__setattr__(self, "protocol_figures", tuple(self.protocol_figures))
            if any(not isinstance(item, OpinionProtocolFigureV1) for item in self.protocol_figures):
                raise TypeError("Opinion edits must contain OpinionProtocolFigureV1 values")
        if self.operator_figures is not None:
            object.__setattr__(self, "operator_figures", tuple(self.operator_figures))
            if any(
                not isinstance(item, OpinionOperatorFigureSelection)
                for item in self.operator_figures
            ):
                raise TypeError("Opinion edits must contain operator screenshot selections")
            if len({item.screenshot_id for item in self.operator_figures}) != len(
                self.operator_figures
            ):
                raise ValueError("Opinion edits must not repeat operator screenshots")
        if self.observations is not None:
            object.__setattr__(self, "observations", tuple(self.observations))
            if any(not isinstance(item, AnalystObservationV1) for item in self.observations):
                raise TypeError("Opinion edits must contain AnalystObservationV1 values")
        if self.implant_materials is not None:
            object.__setattr__(self, "implant_materials", tuple(self.implant_materials))
            if any(
                not isinstance(item, ImplantMaterialEditorialV1) for item in self.implant_materials
            ):
                raise TypeError("Opinion edits must contain ImplantMaterialEditorialV1 values")


async def _resolve_operator_figure_selections(
    uow: UnitOfWork,
    investigation_id: UUID,
    selections: tuple[OpinionOperatorFigureSelection, ...],
) -> tuple[OpinionOperatorFigureV1, ...]:
    figures: list[OpinionOperatorFigureV1] = []
    for selection in selections:
        screenshot = await uow.workspace_screenshots.get_for_investigation(
            investigation_id, selection.screenshot_id
        )
        if screenshot is None:
            raise OpinionError(OpinionErrorCode.OPERATOR_FIGURES_NOT_IN_INVESTIGATION)
        manifest = await uow.media_assets.get(screenshot.asset_id)
        if (
            manifest is None
            or manifest.kind is not MediaAssetKind.OPERATOR_SCREENSHOT
            or manifest.sha256 != screenshot.sha256
            or manifest.mime_type != screenshot.mime_type
            or manifest.byte_size != screenshot.byte_size
            or manifest.decision != "non_probative"
            or manifest.provenance != "screenshot fourni par l’opérateur"
            or (manifest.locator or {}).get("evidence_class") != "non_probative"
        ):
            raise OpinionError(OpinionErrorCode.OPERATOR_FIGURES_UNAVAILABLE)
        try:
            figures.append(
                OpinionOperatorFigureV1.from_screenshot(screenshot, selection.caption.strip())
            )
        except (TypeError, ValueError) as exc:
            raise OpinionError(OpinionErrorCode.OPERATOR_FIGURES_INVALID) from exc
    return tuple(figures)


@dataclass(frozen=True, slots=True)
class AnalystOpinionDraftView:
    opinion: AnalystOpinionV1 | None
    history: tuple[AnalystOpinionV1, ...]
    citation_violations: tuple[CitationViolation, ...]


@dataclass(frozen=True, slots=True)
class OpinionRebaseResult:
    opinion: AnalystOpinionV1
    corrected_anchor: str | None
    analyst_observation_ids_requiring_review: tuple[UUID, ...]


class AnalystOpinionService:
    """Compose, revise, and review immutable opinion versions."""

    def __init__(
        self,
        *,
        uow_factory: UnitOfWorkFactory,
        artifact_store: ProductionArtifactStore,
        claim_knowledge_provider: ClaimKnowledgeProvider | None = None,
        author_id: str = "analyst:opinion-composer",
    ) -> None:
        if not author_id.strip():
            raise ValueError("Opinion composer author identity must not be empty")
        self._uow_factory = uow_factory
        self._artifact_store = artifact_store
        self._claim_knowledge_provider = claim_knowledge_provider
        self._author_id = author_id

    async def get_draft(self, investigation_id: UUID) -> AnalystOpinionDraftView:
        opinion_id = uuid5(_OPINION_NAMESPACE, str(investigation_id))
        async with self._uow_factory() as uow:
            if await uow.analyst_investigations.get(investigation_id) is None:
                raise OpinionError(OpinionErrorCode.INVESTIGATION_NOT_FOUND)
            current = await uow.analyst_opinions.get(opinion_id)
            if current is None:
                return AnalystOpinionDraftView(None, (), ())
            history_items = []
            for version in range(1, current.version + 1):
                item = await uow.analyst_opinions.get(opinion_id, version=version)
                if item is not None:
                    history_items.append(item)
            history = tuple(history_items)
            findings = tuple(
                await uow.investigation_findings.list_for_investigation(investigation_id)
            )
            observations = tuple(
                await uow.evidence_observations.list_for_investigation(investigation_id)
            )
            violations = verify_opinion_citations(current, findings, observations)
            return AnalystOpinionDraftView(current, history, violations)

    async def compose_from_findings(
        self,
        investigation_id: UUID,
        selection: OpinionCompositionSelection | Mapping[str, object] | None = None,
        *,
        protocol_figures: tuple[OpinionProtocolFigureV1, ...] | None = None,
        draft_blocks: tuple[OpinionBlock, ...] | None = None,
        implant_materials: tuple[ImplantMaterialEditorialV1, ...] | None = None,
        writer_kind: OpinionWriterKind = OpinionWriterKind.HUMAN,
    ) -> AnalystOpinionV1:
        normalized = self._normalize_selection(selection)
        opinion_id = uuid5(_OPINION_NAMESPACE, str(investigation_id))
        async with self._uow_factory() as uow:
            investigation = await uow.analyst_investigations.get(investigation_id)
            if investigation is None:
                raise OpinionError(OpinionErrorCode.INVESTIGATION_NOT_FOUND)
            findings = tuple(
                await uow.investigation_findings.list_for_investigation(investigation_id)
            )
            observations = tuple(
                await uow.evidence_observations.list_for_investigation(investigation_id)
            )
            current_findings = self._current_findings(findings)
            if normalized.finding_ids:
                current_by_id = {item.id: item for item in current_findings}
                missing = set(normalized.finding_ids).difference(current_by_id)
                if missing:
                    raise OpinionError(OpinionErrorCode.INVALID_SELECTION)
                selected = tuple(current_by_id[item] for item in normalized.finding_ids)
            else:
                selected = current_findings
            current = await uow.analyst_opinions.get(opinion_id)
            base_artifact, base_sha256, synthesis_sha256 = await self._resolve_base(
                uow, investigation
            )
            if current is not None and (
                current.base_publication_artifact_id != base_artifact.id
                or current.base_publication_sha256 != base_sha256
                or current.synthesis_sha256 != synthesis_sha256
            ):
                raise OpinionError(OpinionErrorCode.STALE_BASE)

            if draft_blocks is None:
                blocks, unresolved = await self._compose_blocks(
                    investigation_id=investigation_id,
                    findings=selected,
                    observations=observations,
                    selection=normalized,
                )
            else:
                blocks = tuple(draft_blocks)
                if any(not isinstance(item, OpinionBlock) for item in blocks):
                    raise OpinionError(OpinionErrorCode.INVALID_SELECTION)
                unresolved = ()
            composed_materials = (
                implant_materials
                if implant_materials is not None
                else current.implant_materials
                if current is not None
                else ()
            )
            material_section = next(
                (
                    block
                    for block in blocks
                    if block.block_type is OpinionBlockType.IMPLANT_MATERIALS
                ),
                None,
            )
            if (
                material_section is None
                and current is not None
                and (implant_materials is None or composed_materials == current.implant_materials)
            ):
                material_section = current.implant_materials_section
            blocks = opinion_blocks_with_implant_materials(
                blocks, composed_materials, section=material_section
            )
            next_version = (current.version if current else 0) + 1
            opinion = AnalystOpinionV1(
                id=opinion_id,
                version=next_version,
                investigation_id=investigation_id,
                synthesis_artifact_id=investigation.synthesis_artifact_id,
                synthesis_sha256=synthesis_sha256,
                base_publication_artifact_id=base_artifact.id,
                base_publication_sha256=base_sha256,
                blocks=blocks,
                unresolved_points=unresolved,
                protocol_figures=(
                    protocol_figures
                    if protocol_figures is not None
                    else current.protocol_figures
                    if current is not None
                    else ()
                ),
                operator_figures=current.operator_figures if current is not None else (),
                author_id=current.author_id if current is not None else self._author_id,
                status=AnalystOpinionStatus.DRAFT,
            )
            if current is not None and (
                current.status is AnalystOpinionStatus.DRAFT
                and current.blocks == opinion.blocks
                and current.unresolved_points == opinion.unresolved_points
                and current.protocol_figures == opinion.protocol_figures
                and current.operator_figures == opinion.operator_figures
            ):
                return current
            await self._validate_bridge_provenance(uow, opinion)
            await self.require_bridge_only_provenance(uow, opinion, writer_kind=writer_kind)
            await self._validate_citations(uow, opinion)
            appended = await uow.analyst_opinions.append_version(
                opinion, expected_version=current.version if current else 0
            )
            await uow.commit()
            return appended

    async def revise(
        self,
        opinion_id: UUID,
        expected_version: int,
        edits: OpinionRevisionEdits | Iterable[OpinionBlock],
        actor: str,
        *,
        expected_sha256: str | None = None,
        writer_kind: OpinionWriterKind = OpinionWriterKind.HUMAN,
    ) -> AnalystOpinionV1:
        actor_id = self._require_actor(actor)
        revision = (
            edits if isinstance(edits, OpinionRevisionEdits) else OpinionRevisionEdits(tuple(edits))
        )
        async with self._uow_factory() as uow:
            current = await self._require_current(uow, opinion_id)
            if expected_sha256 is not None:
                self._require_expected_sha(current, expected_sha256)
            edited_observations = (
                revision.observations if revision.observations is not None else current.observations
            )
            edited_materials = (
                revision.implant_materials
                if revision.implant_materials is not None
                else current.implant_materials
            )
            edited_operator_figures = (
                await _resolve_operator_figure_selections(
                    uow, current.investigation_id, revision.operator_figures
                )
                if revision.operator_figures is not None
                else current.operator_figures
            )
            revised_material_section = next(
                (
                    block
                    for block in revision.blocks
                    if block.block_type is OpinionBlockType.IMPLANT_MATERIALS
                ),
                None,
            )
            if revised_material_section is None and (
                revision.implant_materials is None or edited_materials == current.implant_materials
            ):
                revised_material_section = current.implant_materials_section
            edited_blocks = opinion_blocks_with_implant_materials(
                opinion_blocks_with_observations(revision.blocks, edited_observations),
                edited_materials,
                section=revised_material_section,
            )
            if current.version != expected_version:
                replay = await uow.analyst_opinions.get(opinion_id, version=expected_version + 1)
                if (
                    replay is not None
                    and replay.status is AnalystOpinionStatus.DRAFT
                    and replay.author_id == actor_id
                    and replay.blocks == edited_blocks
                    and replay.unresolved_points == revision.unresolved_points
                    and replay.protocol_figures
                    == (
                        revision.protocol_figures
                        if revision.protocol_figures is not None
                        else current.protocol_figures
                    )
                    and replay.operator_figures == edited_operator_figures
                ):
                    return replay
                raise OpinionError(OpinionErrorCode.STALE_VERSION)
            if current.status is AnalystOpinionStatus.APPROVED:
                raise OpinionError(OpinionErrorCode.INVALID_STATE)
            candidate = AnalystOpinionV1(
                id=current.id,
                version=current.version + 1,
                investigation_id=current.investigation_id,
                synthesis_artifact_id=current.synthesis_artifact_id,
                synthesis_sha256=current.synthesis_sha256,
                base_publication_artifact_id=current.base_publication_artifact_id,
                base_publication_sha256=current.base_publication_sha256,
                blocks=edited_blocks,
                unresolved_points=revision.unresolved_points,
                protocol_figures=(
                    revision.protocol_figures
                    if revision.protocol_figures is not None
                    else current.protocol_figures
                ),
                operator_figures=edited_operator_figures,
                author_id=actor_id,
                status=AnalystOpinionStatus.DRAFT,
            )
            await self._validate_bridge_provenance(uow, candidate)
            await self.require_bridge_only_provenance(uow, candidate, writer_kind=writer_kind)
            await self._validate_citations(uow, candidate)
            try:
                result = await uow.analyst_opinions.append_version(
                    candidate, expected_version=expected_version
                )
            except Exception as exc:
                concurrent = await uow.analyst_opinions.get(opinion_id)
                if (
                    concurrent is not None
                    and concurrent.status is AnalystOpinionStatus.DRAFT
                    and concurrent.version == candidate.version
                    and concurrent.author_id == actor_id
                    and concurrent.blocks == candidate.blocks
                    and concurrent.unresolved_points == candidate.unresolved_points
                    and concurrent.protocol_figures == candidate.protocol_figures
                    and concurrent.operator_figures == candidate.operator_figures
                ):
                    return concurrent
                if type(exc).__name__ in {"VersionConflictError", "IntegrityError"}:
                    raise OpinionError(OpinionErrorCode.STALE_VERSION) from exc
                raise
            await uow.commit()
            return result

    async def rebase(
        self,
        opinion_id: UUID,
        expected_version: int,
        expected_sha256: str,
        base_publication_artifact_id: UUID,
        expected_base_publication_sha256: str,
        actor: str,
    ) -> OpinionRebaseResult:
        """Append a draft version pinned to a verified correction of the current base."""
        actor_id = self._require_actor(actor)
        async with self._uow_factory() as uow:
            current = await self._require_current(uow, opinion_id)
            self._require_expected_sha(current, expected_sha256)
            if current.version != expected_version:
                raise OpinionError(OpinionErrorCode.STALE_VERSION)
            if current.status not in {
                AnalystOpinionStatus.DRAFT,
                AnalystOpinionStatus.APPROVED,
            }:
                raise OpinionError(OpinionErrorCode.INVALID_STATE)

            investigation = await uow.analyst_investigations.get(current.investigation_id)
            if investigation is None:
                raise OpinionError(OpinionErrorCode.INVESTIGATION_NOT_FOUND)
            # Keep the selected base current until this append commits. Run
            # creation uses the same subject lock before allocating a new run.
            await uow.production_runs.lock_creation_for_subject(investigation.subject_id)
            base = await uow.production_artifacts.get(base_publication_artifact_id)
            latest = await uow.production_artifacts.get_current_for_revision(
                investigation.production_run_id,
                ProductionArtifactStage.PUBLICATION.value,
            )
            history = tuple(
                await uow.production_artifacts.list_for_run(investigation.production_run_id)
            )
            latest_version = max(
                (
                    item.version
                    for item in history
                    if item.stage is ProductionArtifactStage.PUBLICATION
                ),
                default=0,
            )
            current_run = await uow.production_runs.get_current_for_subject(
                investigation.subject_id
            )
            if (
                base is None
                or base.stage is not ProductionArtifactStage.PUBLICATION
                or base.status is not ProductionArtifactStatus.VERIFIED
                or base.production_run_id != investigation.production_run_id
                or base.subject_id != investigation.subject_id
                or base.canonical_blob_id is None
                or latest is None
                or latest.id != base.id
                or latest_version != base.version
                or current_run is None
                or current_run.id != base.production_run_id
            ):
                raise OpinionError(OpinionErrorCode.REBASE_BASE_INVALID)

            previous_base = await uow.production_artifacts.get(current.base_publication_artifact_id)
            if previous_base is None or previous_base.canonical_blob_id is None:
                raise OpinionError(OpinionErrorCode.STALE_BASE)
            try:
                previous_bytes = await self._artifact_store.read_bytes(
                    previous_base.canonical_blob_id
                )
                corrected_bytes = await self._artifact_store.read_bytes(base.canonical_blob_id)
            except ProductionReuseStorageUnavailableError:
                raise
            if hashlib.sha256(previous_bytes).hexdigest() != current.base_publication_sha256:
                raise OpinionError(OpinionErrorCode.STALE_BASE)
            if hashlib.sha256(corrected_bytes).hexdigest() != expected_base_publication_sha256:
                raise OpinionError(OpinionErrorCode.REBASE_BASE_INVALID)

            correction_chain: list[Mapping[str, Any]] = []
            cursor = base
            cursor_bytes = corrected_bytes
            visited: set[UUID] = set()
            while cursor.id != previous_base.id:
                if cursor.id in visited:
                    raise OpinionError(OpinionErrorCode.REBASE_BASE_INVALID)
                visited.add(cursor.id)
                correction = cursor.metadata.get("manual_publication_text_correction")
                if (
                    not isinstance(correction, Mapping)
                    or not isinstance(correction.get("target_anchor"), str)
                    or not correction.get("target_anchor")
                    or not _accepted_text_correction_validation(correction.get("validation"))
                ):
                    raise OpinionError(OpinionErrorCode.REBASE_BASE_INVALID)

                parent_id_value = correction.get("parent_artifact_id")
                if not isinstance(parent_id_value, str):
                    raise OpinionError(OpinionErrorCode.REBASE_BASE_INVALID)
                try:
                    parent_id = UUID(parent_id_value)
                except ValueError as exc:
                    raise OpinionError(OpinionErrorCode.REBASE_BASE_INVALID) from exc
                if str(parent_id) != parent_id_value:
                    raise OpinionError(OpinionErrorCode.REBASE_BASE_INVALID)
                parent = await uow.production_artifacts.get(parent_id)
                if (
                    parent is None
                    or parent.id in visited
                    or parent.version >= cursor.version
                    or parent.stage is not ProductionArtifactStage.PUBLICATION
                    or parent.status is not ProductionArtifactStatus.VERIFIED
                    or parent.production_run_id != investigation.production_run_id
                    or parent.subject_id != investigation.subject_id
                    or parent.canonical_blob_id is None
                ):
                    raise OpinionError(OpinionErrorCode.REBASE_BASE_INVALID)

                validation = correction["validation"]
                chained = (
                    validation.get("method")
                    == "canonical_publication_qa_v5_with_declared_text_edit_chained"
                )
                parent_is_correction = isinstance(
                    parent.metadata.get("manual_publication_text_correction"), Mapping
                )
                if chained != parent_is_correction or (
                    chained and correction.get("parent_correction_artifact_id") != str(parent.id)
                ):
                    raise OpinionError(OpinionErrorCode.REBASE_BASE_INVALID)

                try:
                    parent_bytes = (
                        previous_bytes
                        if parent.id == previous_base.id
                        else await self._artifact_store.read_bytes(parent.canonical_blob_id)
                    )
                except ProductionReuseStorageUnavailableError:
                    raise
                if (
                    correction.get("before_sha256") != hashlib.sha256(parent_bytes).hexdigest()
                    or correction.get("after_sha256") != hashlib.sha256(cursor_bytes).hexdigest()
                ):
                    raise OpinionError(OpinionErrorCode.REBASE_BASE_INVALID)
                correction_chain.append(correction)
                cursor = parent
                cursor_bytes = parent_bytes
                if len(correction_chain) > latest_version:
                    raise OpinionError(OpinionErrorCode.REBASE_BASE_INVALID)
            if not correction_chain:
                raise OpinionError(OpinionErrorCode.REBASE_BASE_INVALID)
            try:
                corrected_payload = json.loads(corrected_bytes)
                if not isinstance(corrected_payload, dict):
                    raise ValueError("Corrected publication must be an object")
                corrected_envelope = publication_document_from_json(corrected_payload)
                corrected_document = publication_document_article_v5_body(corrected_envelope)
                if (
                    ProductionArtifactStore.canonical_json_bytes(
                        serialize_publication_document(corrected_envelope)
                    )
                    != corrected_bytes
                    or corrected_document is None
                    or corrected_document.subject_id != investigation.subject_id
                ):
                    raise ValueError("Corrected publication identity is invalid")
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                raise OpinionError(OpinionErrorCode.REBASE_BASE_INVALID) from exc

            rebased = AnalystOpinionV1(
                id=current.id,
                version=current.version + 1,
                investigation_id=current.investigation_id,
                synthesis_artifact_id=current.synthesis_artifact_id,
                synthesis_sha256=current.synthesis_sha256,
                base_publication_artifact_id=base.id,
                base_publication_sha256=expected_base_publication_sha256,
                blocks=current.blocks,
                unresolved_points=current.unresolved_points,
                protocol_figures=current.protocol_figures,
                operator_figures=current.operator_figures,
                author_id=actor_id,
                status=AnalystOpinionStatus.DRAFT,
                reviewer_id=None,
                bridge_drafting_gap_acknowledged=current.bridge_drafting_gap_acknowledged,
            )
            await self._validate_bridge_provenance(uow, rebased)
            await self.require_bridge_only_provenance(uow, rebased)
            await self._validate_citations(uow, rebased)
            try:
                appended = await uow.analyst_opinions.append_rebased_version(
                    rebased, expected_version=expected_version
                )
            except Exception as exc:
                if type(exc).__name__ in {"VersionConflictError", "IntegrityError"}:
                    raise OpinionError(OpinionErrorCode.STALE_VERSION) from exc
                raise
            await uow.commit()
            target_anchor = correction_chain[0]["target_anchor"]
            changed_anchors = {item["target_anchor"] for item in correction_chain}
            affected_notes = tuple(
                note.id for note in current.observations if note.anchor in changed_anchors
            )
            return OpinionRebaseResult(appended, target_anchor, affected_notes)

    @staticmethod
    def _current_publication_rebase_candidate(
        source: AnalystOpinionV1,
        *,
        base_publication_artifact_id: UUID,
        base_publication_sha256: str,
        source_anchors: Mapping[str, str],
        current_anchors: Mapping[str, str],
        actor_id: str,
        created_at: datetime | None = None,
    ) -> tuple[AnalystOpinionV1, tuple[UUID, ...]]:
        review_ids = tuple(
            note.id
            for note in source.observations
            if note.anchor_review_required
            or source_anchors.get(note.anchor) is None
            or source_anchors.get(note.anchor) != current_anchors.get(note.anchor)
        )
        review_id_set = frozenset(review_ids)
        observations = tuple(
            replace(note, anchor_review_required=note.id in review_id_set)
            for note in source.observations
        )
        candidate = AnalystOpinionV1(
            id=source.id,
            version=source.version + 1,
            investigation_id=source.investigation_id,
            synthesis_artifact_id=source.synthesis_artifact_id,
            synthesis_sha256=source.synthesis_sha256,
            base_publication_artifact_id=base_publication_artifact_id,
            base_publication_sha256=base_publication_sha256,
            blocks=opinion_blocks_with_observations(source.blocks, observations),
            unresolved_points=source.unresolved_points,
            protocol_figures=source.protocol_figures,
            operator_figures=source.operator_figures,
            author_id=actor_id,
            status=AnalystOpinionStatus.DRAFT,
            reviewer_id=None,
            bridge_drafting_gap_acknowledged=source.bridge_drafting_gap_acknowledged,
            **({"created_at": created_at} if created_at is not None else {}),
        )
        return candidate, review_ids

    async def rebase_current_publication(
        self,
        opinion_id: UUID,
        expected_version: int,
        expected_sha256: str,
        actor: str,
    ) -> OpinionRebaseResult:
        """Append a draft pinned to the current verified publication, preserving note anchors."""
        actor_id = self._require_actor(actor)
        async with self._uow_factory() as uow:
            latest_opinion = await self._require_current(uow, opinion_id)

            # A replay returns its already-appended successor only when the full
            # immutable candidate still matches. This keeps retries idempotent
            # without hiding an intervening edit.
            if latest_opinion.version == expected_version + 1:
                source = await uow.analyst_opinions.get(opinion_id, version=expected_version)
                if source is not None:
                    self._require_expected_sha(source, expected_sha256)
                if source is not None and latest_opinion.status is AnalystOpinionStatus.DRAFT:
                    investigation = await uow.analyst_investigations.get(source.investigation_id)
                    if investigation is not None:
                        try:
                            source_base = await resolve_pinned_publication_base(
                                uow,
                                self._artifact_store,
                                artifact_id=source.base_publication_artifact_id,
                                sha256=source.base_publication_sha256,
                            )
                            rebased_base = await resolve_pinned_publication_base(
                                uow,
                                self._artifact_store,
                                artifact_id=latest_opinion.base_publication_artifact_id,
                                sha256=latest_opinion.base_publication_sha256,
                            )
                        except ArticleBaseUnavailable as exc:
                            raise OpinionError(OpinionErrorCode.STALE_VERSION) from exc
                        if (
                            source_base.artifact.stage is ProductionArtifactStage.PUBLICATION
                            and rebased_base.artifact.stage is ProductionArtifactStage.PUBLICATION
                            and source_base.artifact.production_run_id
                            == investigation.production_run_id
                            and rebased_base.artifact.production_run_id
                            == investigation.production_run_id
                            and source_base.artifact.subject_id == investigation.subject_id
                            and rebased_base.artifact.subject_id == investigation.subject_id
                            and source_base.artifact.id != rebased_base.artifact.id
                        ):
                            candidate, review_ids = self._current_publication_rebase_candidate(
                                source,
                                base_publication_artifact_id=rebased_base.artifact.id,
                                base_publication_sha256=rebased_base.sha256,
                                source_anchors=publication_note_body_anchors(source_base.document),
                                current_anchors=publication_note_body_anchors(
                                    rebased_base.document
                                ),
                                actor_id=actor_id,
                                created_at=latest_opinion.created_at,
                            )
                            if candidate == latest_opinion:
                                await self._validate_bridge_provenance(uow, candidate)
                                await self.require_bridge_only_provenance(uow, candidate)
                                await self._validate_citations(uow, candidate)
                                return OpinionRebaseResult(candidate, None, review_ids)
                raise OpinionError(OpinionErrorCode.STALE_VERSION)

            self._require_expected_sha(latest_opinion, expected_sha256)
            if latest_opinion.version != expected_version:
                raise OpinionError(OpinionErrorCode.STALE_VERSION)
            if latest_opinion.status not in {
                AnalystOpinionStatus.DRAFT,
                AnalystOpinionStatus.APPROVED,
            }:
                raise OpinionError(OpinionErrorCode.INVALID_STATE)

            investigation = await uow.analyst_investigations.get(latest_opinion.investigation_id)
            if investigation is None:
                raise OpinionError(OpinionErrorCode.INVESTIGATION_NOT_FOUND)
            await uow.production_runs.lock_creation_for_subject(investigation.subject_id)

            try:
                current_base = await resolve_current_publication_base(
                    uow, self._artifact_store, investigation
                )
            except ProductionReuseStorageUnavailableError:
                raise
            except (ArticleBaseUnavailable, OSError, TypeError, ValueError) as exc:
                raise OpinionError(OpinionErrorCode.REBASE_CURRENT_BASE_INVALID) from exc

            history = tuple(
                await uow.production_artifacts.list_for_run(investigation.production_run_id)
            )
            latest_publication_version = max(
                (
                    item.version
                    for item in history
                    if item.stage is ProductionArtifactStage.PUBLICATION
                ),
                default=0,
            )
            current_run = await uow.production_runs.get_current_for_subject(
                investigation.subject_id
            )
            current_article = publication_document_article_v5_body(current_base.document)
            if (
                current_base.artifact.stage is not ProductionArtifactStage.PUBLICATION
                or current_base.artifact.status is not ProductionArtifactStatus.VERIFIED
                or current_base.artifact.production_run_id != investigation.production_run_id
                or current_base.artifact.subject_id != investigation.subject_id
                or current_base.artifact.canonical_blob_id is None
                or current_base.artifact.version != latest_publication_version
                or current_run is None
                or current_run.id != investigation.production_run_id
                or current_article is None
                or current_article.subject_id != investigation.subject_id
                or current_base.artifact.id == latest_opinion.base_publication_artifact_id
            ):
                raise OpinionError(OpinionErrorCode.REBASE_CURRENT_BASE_INVALID)

            try:
                source_base = await resolve_pinned_publication_base(
                    uow,
                    self._artifact_store,
                    artifact_id=latest_opinion.base_publication_artifact_id,
                    sha256=latest_opinion.base_publication_sha256,
                )
            except ProductionReuseStorageUnavailableError:
                raise
            except (ArticleBaseUnavailable, OSError, TypeError, ValueError) as exc:
                raise OpinionError(OpinionErrorCode.REBASE_SOURCE_BASE_INVALID) from exc
            source_article = publication_document_article_v5_body(source_base.document)
            if (
                source_base.artifact.stage is not ProductionArtifactStage.PUBLICATION
                or source_base.artifact.production_run_id != investigation.production_run_id
                or source_base.artifact.subject_id != investigation.subject_id
                or source_article is None
                or source_article.subject_id != investigation.subject_id
            ):
                raise OpinionError(OpinionErrorCode.REBASE_SOURCE_BASE_INVALID)

            candidate, review_ids = self._current_publication_rebase_candidate(
                latest_opinion,
                base_publication_artifact_id=current_base.artifact.id,
                base_publication_sha256=current_base.sha256,
                source_anchors=publication_note_body_anchors(source_base.document),
                current_anchors=publication_note_body_anchors(current_base.document),
                actor_id=actor_id,
            )
            await self._validate_bridge_provenance(uow, candidate)
            await self.require_bridge_only_provenance(uow, candidate)
            await self._validate_citations(uow, candidate)
            try:
                appended = await uow.analyst_opinions.append_rebased_version(
                    candidate, expected_version=expected_version
                )
            except Exception as exc:
                if type(exc).__name__ in {"VersionConflictError", "IntegrityError"}:
                    raise OpinionError(OpinionErrorCode.STALE_VERSION) from exc
                raise
            await uow.commit()
            return OpinionRebaseResult(appended, None, review_ids)

    async def approve(
        self,
        opinion_id: UUID,
        version: int,
        expected_sha256: str,
        actor: str,
        reason: str,
        *,
        correlation_id: str = "",
        idempotency_key: str = "",
        bridge_drafting_gap_acknowledged: bool = False,
    ) -> AnalystOpinionV1:
        actor_id = self._require_actor(actor)
        self._require_reason(reason)
        async with self._uow_factory() as uow:
            reviewed = await self._require_version(uow, opinion_id, version)
            self._require_expected_sha(reviewed, expected_sha256)
            current = await self._require_current(uow, opinion_id)
            drafting = opinion_bridge_drafting_summary(reviewed)
            gap_acknowledged = (
                current.bridge_drafting_gap_acknowledged or bridge_drafting_gap_acknowledged
            )
            if current.status is AnalystOpinionStatus.APPROVED:
                if drafting["requires_acknowledgement"] and not gap_acknowledged:
                    raise OpinionError(OpinionErrorCode.BRIDGE_DRAFTING_ACK_REQUIRED)
                if (
                    current.version == version + 1
                    and current.reviewer_id == actor_id
                    and self._same_opinion_text(current, reviewed)
                ):
                    expected_gap_acknowledgement = (
                        bool(drafting["requires_acknowledgement"]) and gap_acknowledged
                    )
                    if current.bridge_drafting_gap_acknowledged != expected_gap_acknowledgement:
                        raise OpinionError(
                            OpinionErrorCode.INVALID_STATE,
                            message=(
                                "An existing approval cannot be amended by retry; "
                                "acknowledge the drafting gap with the separate "
                                "publication decision"
                            ),
                        )
                    return current
                raise OpinionError(OpinionErrorCode.STALE_VERSION)
            if current.version != version or current.status is not AnalystOpinionStatus.DRAFT:
                raise OpinionError(OpinionErrorCode.STALE_VERSION)
            await self._validate_review_preconditions(uow, reviewed)
            if drafting["requires_acknowledgement"] and not gap_acknowledged:
                raise OpinionError(OpinionErrorCode.BRIDGE_DRAFTING_ACK_REQUIRED)
            approved = AnalystOpinionV1(
                id=reviewed.id,
                version=reviewed.version + 1,
                investigation_id=reviewed.investigation_id,
                synthesis_artifact_id=reviewed.synthesis_artifact_id,
                synthesis_sha256=reviewed.synthesis_sha256,
                base_publication_artifact_id=reviewed.base_publication_artifact_id,
                base_publication_sha256=reviewed.base_publication_sha256,
                blocks=reviewed.blocks,
                unresolved_points=reviewed.unresolved_points,
                protocol_figures=reviewed.protocol_figures,
                operator_figures=reviewed.operator_figures,
                author_id=reviewed.author_id,
                reviewer_id=actor_id,
                status=AnalystOpinionStatus.APPROVED,
                bridge_drafting_gap_acknowledged=(
                    bool(drafting["requires_acknowledgement"]) and gap_acknowledged
                ),
            )
            # Re-run the strict provenance check on the full rendered content
            # immediately before the approval version is written.
            await self.require_bridge_only_provenance(uow, approved)
            await self._validate_citations(uow, approved)
            try:
                saved = await uow.analyst_opinions.append_version(
                    approved, expected_version=version
                )
            except Exception as exc:
                concurrent = await uow.analyst_opinions.get(opinion_id)
                if (
                    concurrent is not None
                    and concurrent.version == approved.version
                    and concurrent.status is AnalystOpinionStatus.APPROVED
                    and concurrent.reviewer_id == actor_id
                    and concurrent.bridge_drafting_gap_acknowledged
                    == approved.bridge_drafting_gap_acknowledged
                    and self._same_opinion_text(concurrent, reviewed)
                ):
                    return concurrent
                if type(exc).__name__ in {"VersionConflictError", "IntegrityError"}:
                    raise OpinionError(OpinionErrorCode.STALE_VERSION) from exc
                raise
            await self._append_decision(
                uow,
                opinion=saved,
                decision_type=AnalystDecisionType.NOTE_APPROVE,
                actor=actor_id,
                reason=reason,
                reviewed_version=version,
                reviewed_sha256=expected_sha256,
                correlation_id=correlation_id,
                idempotency_key=idempotency_key,
            )
            await uow.commit()
            return saved

    async def request_changes(
        self,
        opinion_id: UUID,
        version: int,
        expected_sha256: str,
        actor: str,
        reason: str,
        *,
        correlation_id: str = "",
        idempotency_key: str = "",
    ) -> AnalystOpinionV1:
        actor_id = self._require_actor(actor)
        self._require_reason(reason)
        async with self._uow_factory() as uow:
            reviewed = await self._require_version(uow, opinion_id, version)
            self._require_expected_sha(reviewed, expected_sha256)
            current = await self._require_current(uow, opinion_id)
            if current.status is AnalystOpinionStatus.REJECTED and current.version == version + 1:
                if current.reviewer_id != actor_id or not self._same_opinion_text(
                    current, reviewed
                ):
                    raise OpinionError(OpinionErrorCode.STALE_VERSION)
                return current
            if current.version != version or current.status is not AnalystOpinionStatus.DRAFT:
                raise OpinionError(OpinionErrorCode.STALE_VERSION)
            await self._validate_citations(uow, reviewed)
            rejected = AnalystOpinionV1(
                id=reviewed.id,
                version=reviewed.version + 1,
                investigation_id=reviewed.investigation_id,
                synthesis_artifact_id=reviewed.synthesis_artifact_id,
                synthesis_sha256=reviewed.synthesis_sha256,
                base_publication_artifact_id=reviewed.base_publication_artifact_id,
                base_publication_sha256=reviewed.base_publication_sha256,
                blocks=reviewed.blocks,
                unresolved_points=reviewed.unresolved_points,
                protocol_figures=reviewed.protocol_figures,
                operator_figures=reviewed.operator_figures,
                author_id=reviewed.author_id,
                reviewer_id=actor_id,
                status=AnalystOpinionStatus.REJECTED,
            )
            await self.require_bridge_only_provenance(uow, rejected)
            saved = await uow.analyst_opinions.append_version(rejected, expected_version=version)
            await self._append_decision(
                uow,
                opinion=saved,
                decision_type=AnalystDecisionType.NOTE_CHANGES_REQUESTED,
                actor=actor_id,
                reason=reason,
                reviewed_version=version,
                reviewed_sha256=expected_sha256,
                correlation_id=correlation_id,
                idempotency_key=idempotency_key,
            )
            await uow.commit()
            return saved

    async def accept_note_proposal(
        self,
        investigation_id: UUID,
        proposal_id: UUID,
        *,
        expected_status_version: int,
        expected_base_version: int | None,
        expected_base_sha256: str | None,
        actor: str,
        reason: str,
        correlation_id: str = "",
        idempotency_key: str = "",
    ) -> NoteProposalAcceptanceV1:
        """Write the stored Bridge note text into a new canonical opinion version.

        ADR-0011 D4/E7: the human is recorded only as the accepter
        (``note_approve`` targeting ``note``); the opinion version is written by
        the system writer from the persisted ``advisor_response_received`` text
        byte for byte, through the same ``require_bridge_only_provenance`` gate
        as every other writer.  An acceptance never calls Bridge.
        """
        actor_id = self._require_actor(actor)
        self._require_reason(reason)
        operation = idempotency_key.strip() or f"{proposal_id}:{expected_status_version}"
        decision_id = uuid5(
            _NOTE_PROPOSAL_DECISION_NAMESPACE,
            f"{investigation_id}:{proposal_id}:note_accept:{operation}",
        )
        async with self._uow_factory() as uow:
            investigation = await uow.analyst_investigations.get(investigation_id)
            if investigation is None:
                raise OpinionError(OpinionErrorCode.INVESTIGATION_NOT_FOUND)
            proposal = await uow.investigation_note_proposals.get(proposal_id)
            if proposal is None or proposal.investigation_id != investigation_id:
                raise OpinionError(OpinionErrorCode.NOTE_PROPOSAL_NOT_FOUND)

            decisions = await uow.analyst_decisions.list_for_investigation(investigation_id)
            prior = next((item for item in decisions if item.id == decision_id), None)
            if prior is not None:
                details = prior.details if isinstance(prior.details, Mapping) else {}
                accepted_version = details.get("opinion_version")
                if (
                    prior.decision_type is not AnalystDecisionType.NOTE_APPROVE
                    or prior.target_type is not AnalystDecisionTargetType.NOTE
                    or details.get("proposal_id") != str(proposal_id)
                    or not isinstance(accepted_version, int)
                    or isinstance(accepted_version, bool)
                ):
                    raise OpinionError(OpinionErrorCode.IDEMPOTENCY_CONFLICT)
                accepted = await uow.analyst_opinions.get(
                    proposal.opinion_id, version=accepted_version
                )
                if accepted is None:
                    raise OpinionError(OpinionErrorCode.STALE_NOTE_PROPOSAL)
                return NoteProposalAcceptanceV1(proposal, accepted, prior, True)

            if proposal.status is NoteProposalStatus.ACCEPTED:
                raise OpinionError(OpinionErrorCode.STALE_NOTE_PROPOSAL)
            if proposal.status is not NoteProposalStatus.PROPOSED:
                raise OpinionError(
                    OpinionErrorCode.STALE_NOTE_PROPOSAL
                    if proposal.status is NoteProposalStatus.STALE
                    else OpinionErrorCode.INVALID_STATE
                )
            if proposal.status_version != expected_status_version:
                raise OpinionError(OpinionErrorCode.STALE_NOTE_PROPOSAL)
            if (
                proposal.base_opinion_version,
                proposal.base_opinion_sha256,
            ) != (expected_base_version, expected_base_sha256):
                raise OpinionError(OpinionErrorCode.STALE_NOTE_PROPOSAL)
            if not proposal.materialised:
                raise OpinionError(
                    OpinionErrorCode.BRIDGE_PROVENANCE_INVALID,
                    message=(
                        "The note proposal has no stored Bridge answer yet; an acceptance "
                        "never creates its own text."
                    ),
                )
            proposed_text = proposal.proposed_text
            proposed_text_sha256 = proposal.proposed_text_sha256
            bridge_invocation_id = proposal.bridge_invocation_id
            bridge_output_sha256 = proposal.bridge_output_sha256
            bridge_response_observation_id = proposal.bridge_response_observation_id
            if (
                proposed_text is None
                or proposed_text_sha256 is None
                or bridge_invocation_id is None
                or bridge_output_sha256 is None
                or bridge_response_observation_id is None
            ):
                raise OpinionError(OpinionErrorCode.BRIDGE_PROVENANCE_INVALID)
            if is_manifestly_non_note_text(proposed_text):
                raise OpinionError(
                    OpinionErrorCode.BRIDGE_RESPONSE_UNUSABLE,
                    message="A clarification or refusal cannot be accepted as note text.",
                )

            head = await uow.analyst_opinions.get(proposal.opinion_id)
            base_matches = (
                head is None
                and proposal.base_opinion_version is None
                and proposal.base_opinion_sha256 is None
            ) or (
                head is not None
                and proposal.base_opinion_version == head.version
                and proposal.base_opinion_sha256 == head.content_sha256
            )
            if not base_matches:
                await uow.investigation_note_proposals.update_if_version(
                    proposal.with_status(NoteProposalStatus.STALE),
                    expected_status_version=proposal.status_version,
                )
                await uow.commit()
                raise OpinionError(
                    OpinionErrorCode.STALE_NOTE_PROPOSAL,
                    message="The opinion head moved after the drafting request.",
                )

            response_observation_id = proposal.bridge_response_observation_id
            if response_observation_id is None:
                raise OpinionError(OpinionErrorCode.BRIDGE_PROVENANCE_INVALID)
            response_observation = await uow.evidence_observations.get(response_observation_id)
            tool_invocation = (
                await uow.tool_invocations.get(proposal.tool_invocation_id)
                if proposal.tool_invocation_id is not None
                else None
            )
            if (
                response_observation is None
                or response_observation.investigation_id != investigation_id
                or response_observation.source != "advisor.consult.response"
                or response_observation.object_type != "advisor_response_received"
                or tool_invocation is None
                or tool_invocation.investigation_id != investigation_id
                or tool_invocation.tool_name != "advisor.consult"
                or response_observation.id not in tool_invocation.response_refs
            ):
                raise OpinionError(
                    OpinionErrorCode.BRIDGE_PROVENANCE_INVALID,
                    message=(
                        "The proposal is not backed by the persisted Bridge response "
                        "of this investigation."
                    ),
                )
            try:
                raw_link = await self._artifact_store.read_bytes(
                    response_observation.blob_id, max_bytes=None
                )
            except ProductionReuseStorageUnavailableError:
                raise
            except (OSError, TypeError, ValueError) as exc:
                raise OpinionError(OpinionErrorCode.BRIDGE_PROVENANCE_INVALID) from exc
            if hashlib.sha256(raw_link).hexdigest() != response_observation.sha256:
                raise OpinionError(OpinionErrorCode.BRIDGE_PROVENANCE_INVALID)
            try:
                link_payload = json.loads(raw_link)
            except (ValueError, TypeError) as exc:
                raise OpinionError(OpinionErrorCode.BRIDGE_PROVENANCE_INVALID) from exc
            raw_blob_value = (
                link_payload.get("raw_response_blob_id")
                if isinstance(link_payload, Mapping)
                else None
            )
            if (
                not isinstance(link_payload, Mapping)
                or link_payload.get("schema") != "operator-advisor-response-link.v1"
                or link_payload.get("stage") != "response_received"
                or link_payload.get("raw_response_sha256") != proposal.bridge_output_sha256
                or not isinstance(raw_blob_value, str)
            ):
                raise OpinionError(OpinionErrorCode.BRIDGE_PROVENANCE_INVALID)
            try:
                raw_response = await self._artifact_store.read_bytes(
                    UUID(raw_blob_value), max_bytes=None
                )
            except ProductionReuseStorageUnavailableError:
                raise
            except (OSError, TypeError, ValueError) as exc:
                raise OpinionError(OpinionErrorCode.BRIDGE_PROVENANCE_INVALID) from exc
            if hashlib.sha256(raw_response).hexdigest() != proposal.bridge_output_sha256:
                raise OpinionError(OpinionErrorCode.BRIDGE_PROVENANCE_INVALID)
            try:
                raw_response.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise OpinionError(OpinionErrorCode.BRIDGE_PROVENANCE_INVALID) from exc

            # The D4 draft reference names the persisted advisor_call
            # observation of the consultation, while the proposal stores the
            # advisor_response_received observation.  Re-derive the call
            # identity from the persisted invocation, never from the request.
            call_observation_ids: list[UUID] = []
            source_call_payload: Mapping[str, Any] | None = None
            for observation in await uow.evidence_observations.list_for_investigation(
                investigation_id
            ):
                if (
                    observation.source != "advisor.consult"
                    or observation.object_type != "advisor_call"
                    or observation.id == response_observation.id
                ):
                    continue
                try:
                    raw_call = await self._artifact_store.read_bytes(
                        observation.blob_id, max_bytes=None
                    )
                except ProductionReuseStorageUnavailableError:
                    raise
                except (KeyError, OSError, TypeError, ValueError):
                    continue
                if hashlib.sha256(raw_call).hexdigest() != observation.sha256:
                    continue
                try:
                    call_payload = json.loads(raw_call)
                except (ValueError, TypeError):
                    continue
                if (
                    isinstance(call_payload, Mapping)
                    and call_payload.get("schema") == "operator-advisor-call.v1"
                    and call_payload.get("bridge_invocation_id") == proposal.bridge_invocation_id
                ):
                    call_observation_ids.append(observation.id)
                    source_call_payload = call_payload
            if (
                proposal.consultation_type is NoteProposalConsultationType.DRAFT_TEXT
                and len(call_observation_ids) != 1
            ):
                raise OpinionError(OpinionErrorCode.BRIDGE_PROVENANCE_INVALID)
            source_observation_id = call_observation_ids[0] if call_observation_ids else None

            if head is None:
                base_artifact, base_sha256, synthesis_sha256 = await self._resolve_base(
                    uow, investigation
                )
                synthesis_artifact_id = investigation.synthesis_artifact_id
                base_blocks: tuple[OpinionBlock, ...] = ()
                base_notes: tuple[AnalystObservationV1, ...] = ()
                base_materials: tuple[ImplantMaterialEditorialV1, ...] = ()
                base_material_section: OpinionBlock | None = None
                unresolved: tuple[str, ...] = ()
                figures: tuple[OpinionProtocolFigureV1, ...] = ()
                operator_figures: tuple[OpinionOperatorFigureV1, ...] = ()
                expected_version = 0
                opinion_id = proposal.opinion_id
            else:
                if head.status is AnalystOpinionStatus.APPROVED:
                    raise OpinionError(OpinionErrorCode.INVALID_STATE)
                head_base_artifact = await uow.production_artifacts.get(
                    head.base_publication_artifact_id
                )
                if (
                    head_base_artifact is None
                    or head_base_artifact.canonical_blob_id is None
                    or head_base_artifact.id != head.base_publication_artifact_id
                ):
                    raise OpinionError(OpinionErrorCode.BASE_INVALID)
                base_artifact = head_base_artifact
                base_sha256 = head.base_publication_sha256
                synthesis_artifact_id = head.synthesis_artifact_id
                synthesis_sha256 = head.synthesis_sha256
                base_blocks = head.blocks
                base_notes = head.observations
                base_materials = head.implant_materials
                base_material_section = head.implant_materials_section
                unresolved = head.unresolved_points
                figures = head.protocol_figures
                operator_figures = head.operator_figures
                expected_version = head.version
                opinion_id = head.id

            base_blob_id = base_artifact.canonical_blob_id
            if base_blob_id is None:
                raise OpinionError(OpinionErrorCode.BASE_INVALID)
            try:
                base_bytes = await self._artifact_store.read_bytes(base_blob_id, max_bytes=None)
            except ProductionReuseStorageUnavailableError:
                raise
            except (OSError, TypeError, ValueError) as exc:
                raise OpinionError(OpinionErrorCode.BASE_INVALID) from exc
            if hashlib.sha256(base_bytes).hexdigest() != base_sha256:
                raise OpinionError(OpinionErrorCode.BASE_INVALID)
            if proposal.base_publication_artifact_id is not None and (
                proposal.base_publication_artifact_id != base_artifact.id
                or proposal.base_publication_version != base_artifact.version
                or proposal.base_publication_sha256 != base_sha256
            ):
                raise OpinionError(
                    OpinionErrorCode.STALE_BASE,
                    message="The publication base changed after the drafting request.",
                )
            try:
                base_document = publication_document_from_json(json.loads(base_bytes))
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                raise OpinionError(OpinionErrorCode.BASE_INVALID) from exc
            base_document_v5 = publication_document_article_v5_body(base_document)
            if base_document_v5 is None:
                raise OpinionError(OpinionErrorCode.BASE_INVALID)
            anchors = publication_note_body_anchors(base_document)
            if proposal.anchor not in anchors:
                raise OpinionError(
                    OpinionErrorCode.INVALID_OBSERVATION_ANCHOR,
                    message="The anchor is not a paragraph rendered in the article body",
                )
            if proposal.anchor_before_sha256 is not None and (
                hashlib.sha256(anchors[proposal.anchor].encode("utf-8")).hexdigest()
                != proposal.anchor_before_sha256
            ):
                raise OpinionError(
                    OpinionErrorCode.NOTE_ANCHOR_TEXT_CHANGED,
                    message="The anchored paragraph text changed after the drafting request.",
                )
            # F4-D B5a: every block reference is re-verified against the exact
            # pinned publication base and the current canonical observations.
            # An acceptance never materialises a stale or foreign reference.
            if proposal.content_blocks:
                try:
                    await resolve_note_content_blocks(
                        uow=uow,
                        artifact_store=self._artifact_store,
                        investigation_id=investigation_id,
                        document=base_document,
                        anchor=proposal.anchor,
                        protocol_figures=figures,
                        blocks=proposal.content_blocks,
                    )
                except NoteProposalError as exc:
                    raise OpinionError(OpinionErrorCode(exc.code.value), message=str(exc)) from exc

            existing_note = next(
                (item for item in base_notes if item.anchor == proposal.anchor), None
            )
            if proposal.consultation_type is NoteProposalConsultationType.DRAFT_TEXT:
                accepted_text = proposed_text
                accepted_text_sha256 = proposed_text_sha256
                citation_projection: NoteCitationProjectionV1 | None = None
                raw_manifest = (
                    source_call_payload.get("dossier_manifest")
                    if source_call_payload is not None
                    else None
                )
                citation_mappings = await resolve_note_citation_aliases(
                    uow,
                    investigation_id,
                    proposed_text,
                    raw_manifest if isinstance(raw_manifest, list) else None,
                    selected_finding_refs=proposal.cited_finding_refs,
                    selected_observation_refs=proposal.cited_observation_refs,
                )
                if citation_mappings and all(item.resolved for item in citation_mappings):
                    if any(
                        item.citation_number is None
                        or item.reference_kind not in {"finding", "observation"}
                        or item.reference_id is None
                        for item in citation_mappings
                    ):
                        raise OpinionError(OpinionErrorCode.BRIDGE_PROVENANCE_INVALID)
                    citation_projection = NoteCitationProjectionV1(
                        tuple(
                            NoteCitationAliasV1(
                                alias=item.alias,
                                citation_number=cast(int, item.citation_number),
                                reference_kind=NoteCitationReferenceKind(
                                    cast(str, item.reference_kind)
                                ),
                                reference_id=cast(UUID, item.reference_id),
                                reference_sha256=(
                                    item.reference_sha256
                                    if item.reference_sha256 is not None
                                    and re.fullmatch(r"[0-9a-f]{64}", item.reference_sha256)
                                    else None
                                ),
                            )
                            for item in citation_mappings
                        )
                    )
                    accepted_text = project_note_citation_text(proposed_text, citation_projection)
                    accepted_text_sha256 = hashlib.sha256(accepted_text.encode("utf-8")).hexdigest()
                target_note_id = note_proposal_note_id(proposal.id)
                note = AnalystObservationV1(
                    id=target_note_id,
                    anchor=proposal.anchor,
                    text=accepted_text,
                    state=proposal.note_state,
                    relation=proposal.note_relation,
                    finding_refs=proposal.cited_finding_refs,
                    evidence_refs=proposal.cited_observation_refs,
                    bridge_block_type=proposal.bridge_block_type,
                    bridge_draft_ref=BridgeDraftReferenceV1(
                        invocation_id=bridge_invocation_id,
                        text_sha256=accepted_text_sha256,
                        source_text_sha256=(
                            proposed_text_sha256 if citation_projection is not None else None
                        ),
                        source_observation_id=source_observation_id,
                    ),
                    content_blocks=proposal.content_blocks,
                    citation_projection=citation_projection,
                )
                notes = (
                    *(item for item in base_notes if item.anchor != proposal.anchor),
                    note,
                )
            else:
                if (
                    existing_note is None
                    or existing_note.id != proposal.base_note_id
                    or existing_note.text != proposed_text
                    or hashlib.sha256(existing_note.text.encode("utf-8")).hexdigest()
                    != proposed_text_sha256
                    or existing_note.bridge_draft_ref is None
                ):
                    raise OpinionError(OpinionErrorCode.STALE_NOTE_PROPOSAL)
                target_note_id = existing_note.id
                note = replace(
                    existing_note,
                    bridge_review_ref=BridgeReviewReferenceV1(
                        invocation_id=bridge_invocation_id,
                        output_sha256=bridge_output_sha256,
                        reviewed_text_sha256=proposed_text_sha256,
                    ),
                )
                notes = tuple(note if item.id == existing_note.id else item for item in base_notes)
            blocks = opinion_blocks_with_implant_materials(
                opinion_blocks_with_observations(base_blocks, notes),
                base_materials,
                section=base_material_section,
            )
            candidate = AnalystOpinionV1(
                id=opinion_id,
                version=expected_version + 1,
                investigation_id=investigation_id,
                synthesis_artifact_id=synthesis_artifact_id,
                synthesis_sha256=synthesis_sha256,
                base_publication_artifact_id=base_artifact.id,
                base_publication_sha256=base_sha256,
                blocks=blocks,
                unresolved_points=unresolved,
                protocol_figures=figures,
                operator_figures=operator_figures,
                author_id=_NOTE_ACCEPTANCE_AUTHOR,
                status=AnalystOpinionStatus.DRAFT,
            )
            try:
                await self._validate_bridge_provenance(uow, candidate)
            except OpinionError as exc:
                if exc.code in {
                    OpinionErrorCode.INVALID_SELECTION,
                    OpinionErrorCode.REVIEW_TEXT_STALE,
                }:
                    raise OpinionError(
                        OpinionErrorCode.BRIDGE_PROVENANCE_INVALID,
                        message=str(exc),
                    ) from exc
                raise
            await self.require_bridge_only_provenance(
                uow, candidate, writer_kind=OpinionWriterKind.SYSTEM_FROM_BRIDGE
            )
            inline_alias_violations = await self._unresolved_inline_citation_violations(
                uow,
                proposal,
                proposed_text,
                source_call_payload,
            )
            try:
                await self._validate_citations(uow, candidate)
            except OpinionError as exc:
                if exc.code is OpinionErrorCode.CITATIONS_INVALID and inline_alias_violations:
                    raise OpinionError(
                        OpinionErrorCode.CITATIONS_INVALID,
                        citation_violations=(
                            *exc.citation_violations,
                            *inline_alias_violations,
                        ),
                        field_path=exc.field_path,
                    ) from exc
                raise
            if inline_alias_violations:
                raise OpinionError(
                    OpinionErrorCode.CITATIONS_INVALID,
                    citation_violations=inline_alias_violations,
                )
            try:
                saved = await uow.analyst_opinions.append_version(
                    candidate, expected_version=expected_version
                )
            except Exception as exc:
                if type(exc).__name__ in {"VersionConflictError", "IntegrityError"}:
                    raise OpinionError(OpinionErrorCode.STALE_NOTE_PROPOSAL) from exc
                raise
            decision = AnalystDecision(
                id=decision_id,
                investigation_id=investigation_id,
                decision_type=AnalystDecisionType.NOTE_APPROVE,
                target_type=AnalystDecisionTargetType.NOTE,
                target_id=target_note_id,
                actor_id=actor_id,
                reason=reason,
                correlation_id=(correlation_id.strip() or f"note_accept:{proposal_id}:{operation}")[
                    :128
                ],
                details={
                    "proposal_id": str(proposal.id),
                    "opinion_id": str(saved.id),
                    "opinion_version": saved.version,
                    "opinion_sha256": saved.content_sha256,
                    "proposed_text_sha256": proposal.proposed_text_sha256,
                    "bridge_invocation_id": proposal.bridge_invocation_id,
                    "bridge_response_observation_id": str(proposal.bridge_response_observation_id),
                    "anchor": proposal.anchor,
                },
            )
            await uow.analyst_decisions.append(decision)
            updated_proposal = await uow.investigation_note_proposals.update_if_version(
                proposal.with_status(
                    NoteProposalStatus.ACCEPTED,
                    accepted_opinion_version=saved.version,
                    analyst_decision_id=decision_id,
                ),
                expected_status_version=proposal.status_version,
            )
            if updated_proposal is None:
                raise OpinionError(OpinionErrorCode.STALE_NOTE_PROPOSAL)
            await uow.commit()
            return NoteProposalAcceptanceV1(updated_proposal, saved, decision, False)

    async def edit_analyst_observation(
        self,
        opinion_id: UUID,
        observation_id: UUID,
        *,
        expected_version: int,
        text: str,
        reason: str,
        actor: str,
        idempotency_key: str,
    ) -> AnalystOpinionV1:
        """Append a human-authored draft version while preserving Bridge origin."""
        actor_id = self._require_actor(actor)
        if not is_human_actor_id(actor_id):
            raise OpinionError(OpinionErrorCode.INVALID_STATE)
        self._require_reason(reason)
        if not isinstance(text, str) or not text.strip() or len(text) > 6000:
            raise OpinionError(OpinionErrorCode.INVALID_SELECTION)
        operation = idempotency_key.strip()
        if not operation or len(operation) > 128:
            raise OpinionError(OpinionErrorCode.IDEMPOTENCY_CONFLICT)
        normalized_reason = reason.strip()
        text_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
        request_sha256 = hashlib.sha256(
            json.dumps(
                {
                    "actor_id": actor_id,
                    "expected_version": expected_version,
                    "observation_id": str(observation_id),
                    "opinion_id": str(opinion_id),
                    "reason": normalized_reason,
                    "text_sha256": text_sha256,
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()

        async def replay_for_key(uow: UnitOfWork, through_version: int) -> AnalystOpinionV1 | None:
            for version in range(1, through_version + 1):
                prior = await uow.analyst_opinions.get(opinion_id, version=version)
                if prior is None:
                    continue
                for prior_note in prior.observations:
                    provenance = prior_note.human_edit
                    if provenance is None or provenance.idempotency_key != operation:
                        continue
                    if (
                        provenance.actor_id != actor_id
                        or provenance.reason != normalized_reason
                        or provenance.edited_text_sha256 != text_sha256
                        or provenance.request_sha256 != request_sha256
                        or prior_note.id != observation_id
                    ):
                        raise OpinionError(OpinionErrorCode.IDEMPOTENCY_CONFLICT)
                    return prior
            return None

        async with self._uow_factory() as uow:
            current = await self._require_current(uow, opinion_id)
            replay = await replay_for_key(uow, current.version)
            if replay is not None:
                return replay

            if current.version != expected_version:
                raise OpinionError(OpinionErrorCode.STALE_VERSION)
            if current.status not in {
                AnalystOpinionStatus.DRAFT,
                AnalystOpinionStatus.APPROVED,
            }:
                raise OpinionError(OpinionErrorCode.INVALID_STATE)
            source_note = next(
                (item for item in current.observations if item.id == observation_id), None
            )
            if source_note is None:
                raise OpinionError(OpinionErrorCode.NOTE_NOT_FOUND)
            if (
                not source_note.bridge_authored
                or source_note.bridge_draft_ref is None
                or source_note.bridge_block_type is None
            ):
                raise OpinionError(OpinionErrorCode.BRIDGE_PROVENANCE_INVALID)

            if source_note.human_edit is not None:
                bridge_origin_version = source_note.human_edit.bridge_origin_opinion_version
                bridge_note_sha256 = source_note.human_edit.bridge_note_text_sha256
                bridge_source_sha256 = source_note.human_edit.bridge_source_text_sha256
            else:
                bridge_origin_version = 0
                for version in range(1, current.version + 1):
                    historical = await uow.analyst_opinions.get(opinion_id, version=version)
                    if historical is None:
                        continue
                    historical_note = next(
                        (item for item in historical.observations if item.id == observation_id),
                        None,
                    )
                    if (
                        historical_note is not None
                        and historical_note.human_edit is None
                        and historical_note.bridge_draft_ref == source_note.bridge_draft_ref
                    ):
                        bridge_origin_version = version
                        break
                if bridge_origin_version == 0:
                    raise OpinionError(OpinionErrorCode.BRIDGE_PROVENANCE_INVALID)
                bridge_note_sha256 = source_note.bridge_draft_ref.text_sha256
                bridge_source_sha256 = source_note.bridge_draft_ref.original_text_sha256

            edited_at = datetime.now(UTC)
            provenance = HumanNoteEditProvenanceV1(
                actor_id=actor_id,
                reason=normalized_reason,
                edited_text_sha256=text_sha256,
                edited_at=edited_at,
                bridge_origin_opinion_version=bridge_origin_version,
                bridge_note_text_sha256=bridge_note_sha256,
                bridge_source_text_sha256=bridge_source_sha256,
                idempotency_key=operation,
                request_sha256=request_sha256,
            )
            edited_note = replace(
                source_note,
                text=text,
                bridge_review_ref=None,
                human_edit=provenance,
            )
            notes = tuple(
                edited_note if item.id == observation_id else item for item in current.observations
            )
            blocks = opinion_blocks_with_implant_materials(
                opinion_blocks_with_observations(current.blocks, notes),
                current.implant_materials,
                section=current.implant_materials_section,
            )
            candidate = AnalystOpinionV1(
                id=current.id,
                version=current.version + 1,
                investigation_id=current.investigation_id,
                synthesis_artifact_id=current.synthesis_artifact_id,
                synthesis_sha256=current.synthesis_sha256,
                base_publication_artifact_id=current.base_publication_artifact_id,
                base_publication_sha256=current.base_publication_sha256,
                blocks=blocks,
                unresolved_points=current.unresolved_points,
                protocol_figures=current.protocol_figures,
                operator_figures=current.operator_figures,
                author_id=actor_id,
                status=AnalystOpinionStatus.DRAFT,
                created_at=edited_at,
            )
            await self._validate_bridge_provenance(uow, candidate)
            await self.require_bridge_only_provenance(uow, candidate)
            await self._validate_citations(uow, candidate)
            try:
                saved = await uow.analyst_opinions.append_version(
                    candidate, expected_version=expected_version
                )
            except Exception as exc:
                append_conflict = type(exc).__name__ in {
                    "VersionConflictError",
                    "IntegrityError",
                } or (isinstance(exc, ValueError) and str(exc) == "Opinion version is append-only")
                if append_conflict:
                    await uow.rollback()
                    latest = await self._require_current(uow, opinion_id)
                    replay = await replay_for_key(uow, latest.version)
                    if replay is not None:
                        return replay
                    raise OpinionError(OpinionErrorCode.STALE_VERSION) from exc
                raise
            await uow.commit()
            return saved

    async def _compose_blocks(
        self,
        *,
        investigation_id: UUID,
        findings: tuple[InvestigationFinding, ...],
        observations: tuple[EvidenceObservation, ...],
        selection: OpinionCompositionSelection,
    ) -> tuple[tuple[OpinionBlock, ...], tuple[str, ...]]:
        allowed_observations = {
            item.id: item for item in observations if item.investigation_id == investigation_id
        }
        supported = tuple(
            item
            for item in findings
            if item.assessment is FindingAssessment.SUPPORTED
            and item.observation_refs
            and all(ref in allowed_observations for ref in item.observation_refs)
        )
        uncertain = tuple(item for item in findings if item not in supported)
        blocks: list[OpinionBlock] = []
        unresolved: list[str] = []

        for block_type in selection.block_types:
            if block_type is OpinionBlockType.CLAIM_VERIFICATION:
                claim_block, missing = await self._claim_verification_block(
                    investigation_id=investigation_id,
                    findings=findings,
                    observations=allowed_observations,
                    claim_ids=selection.claim_ids,
                )
                if claim_block is not None:
                    blocks.append(claim_block)
                unresolved.extend(missing)
                continue
            if block_type is OpinionBlockType.UNCERTAINTIES_AND_NEXT_LEADS:
                if uncertain:
                    blocks.append(
                        self._finding_block(
                            block_type,
                            uncertain,
                            allowed_observations,
                            qualification=OpinionClaimQualification.HYPOTHESIS,
                        )
                    )
                continue
            candidates = tuple(
                finding
                for finding in supported
                if block_type is OpinionBlockType.KEY_FINDINGS
                or self._block_for_finding(finding) is block_type
            )
            if candidates:
                blocks.append(
                    self._finding_block(
                        block_type,
                        candidates,
                        allowed_observations,
                        qualification=OpinionClaimQualification.FACT,
                    )
                )
        for finding in findings:
            if finding not in supported:
                if finding.limitations:
                    unresolved.extend(finding.limitations)
                elif finding.assessment is not FindingAssessment.SUPPORTED:
                    unresolved.append(
                        f"À vérifier : {finding.statement} ({finding.assessment.value})."
                    )
                elif any(ref not in allowed_observations for ref in finding.observation_refs):
                    unresolved.append(
                        f"Références d'observation manquantes pour : {finding.statement}."
                    )
        if self._claim_knowledge_provider is None and (
            selection.claim_ids or any(finding.claim_refs for finding in findings)
        ):
            unresolved.append(
                "La vérification des affirmations est indisponible pour cette composition."
            )
        return tuple(blocks), tuple(dict.fromkeys(item for item in unresolved if item.strip()))

    async def _claim_verification_block(
        self,
        *,
        investigation_id: UUID,
        findings: tuple[InvestigationFinding, ...],
        observations: Mapping[UUID, EvidenceObservation],
        claim_ids: tuple[str, ...],
    ) -> tuple[OpinionBlock | None, tuple[str, ...]]:
        provider = self._claim_knowledge_provider
        if provider is None:
            return None, ()
        claims = claim_ids or tuple(
            dict.fromkeys(ref for item in findings for ref in item.claim_refs)
        )
        if not claims:
            return None, ()
        lines: list[str] = []
        finding_refs: list[UUID] = []
        evidence_refs: list[UUID] = []
        all_confirmed = True
        missing: list[str] = []
        for claim_id in claims:
            try:
                knowledge = await provider.knowledge_of_claim(investigation_id, claim_id)
            except (ValueError, LookupError):
                missing.append(f"Affirmation {claim_id} absente du snapshot de l'article.")
                continue
            verdict = getattr(knowledge.verdict, "value", str(knowledge.verdict))
            if verdict in _CONFIRMED_VERDICTS:
                eligible = tuple(
                    item
                    for item in knowledge.current_findings
                    if item.assessment is FindingAssessment.SUPPORTED
                    and item.observation_refs
                    and all(ref in observations for ref in item.observation_refs)
                )
                if not eligible:
                    all_confirmed = False
                    lines.append(
                        f"{claim_id} — {knowledge.claim_statement}: éléments insuffisants "
                        "pour confirmer."
                    )
                    continue
                finding_refs.extend(item.id for item in eligible)
                evidence_refs.extend(
                    ref for item in eligible for ref in item.observation_refs if ref in observations
                )
                lines.append(
                    f"{claim_id} — {knowledge.claim_statement}: confirmé par les findings cités."
                )
            else:
                all_confirmed = False
                lines.append(
                    f"{claim_id} — {knowledge.claim_statement}: "
                    f"{self._claim_verdict_text(verdict)}."
                )
                for finding in knowledge.current_findings:
                    finding_refs.append(finding.id)
                    evidence_refs.extend(
                        ref for ref in finding.observation_refs if ref in observations
                    )
                for item in (
                    *knowledge.favorable_observations,
                    *knowledge.contradictory_observations,
                    *knowledge.qualified_observations,
                ):
                    if item.id in observations:
                        evidence_refs.append(item.id)
        if not lines:
            return None, tuple(missing)
        return (
            OpinionBlock(
                block_type=OpinionBlockType.CLAIM_VERIFICATION,
                text="\n".join(lines),
                finding_refs=tuple(dict.fromkeys(finding_refs)),
                evidence_refs=tuple(dict.fromkeys(evidence_refs)),
                qualification=(
                    OpinionClaimQualification.FACT
                    if all_confirmed and finding_refs
                    else OpinionClaimQualification.INFERENCE
                ),
                certainty=0.8 if all_confirmed else 0.55,
            ),
            tuple(missing),
        )

    @staticmethod
    def _claim_verdict_text(verdict: str) -> str:
        # `ClaimVerdict` (investigation_findings) uses the editorial French values;
        # the English identifiers are accepted for provider fakes.
        return {
            "contradicted": "les éléments cités contredisent l'affirmation",
            "contredit": "les éléments cités contredisent l'affirmation",
            "qualified": "l'affirmation doit être nuancée",
            "nuancé": "l'affirmation doit être nuancée",
            "not_established": "l'affirmation n'est pas établie",
            "non établi": "l'affirmation n'est pas établie",
        }.get(verdict, "le verdict reste indéterminé")

    @staticmethod
    def _finding_block(
        block_type: OpinionBlockType,
        findings: tuple[InvestigationFinding, ...],
        observations: Mapping[UUID, EvidenceObservation],
        *,
        qualification: OpinionClaimQualification,
    ) -> OpinionBlock:
        lines: list[str] = []
        for finding in findings:
            line = f"• {finding.statement}"
            if block_type is OpinionBlockType.ADDITIONAL_SAMPLES:
                novelty = finding.novelty or NoveltyClass.NOT_CONFIRMED
                line += f"\n  Nouveauté relative à l'article : {novelty.value}."
            if finding.limitations:
                line += f"\n  Réserves : {'; '.join(finding.limitations)}."
            lines.append(line)
        refs = tuple(dict.fromkeys(ref for item in findings for ref in item.observation_refs))
        return OpinionBlock(
            block_type=block_type,
            text="\n".join(lines),
            finding_refs=tuple(item.id for item in findings),
            evidence_refs=tuple(ref for ref in refs if ref in observations),
            qualification=qualification,
            certainty=0.8 if qualification is OpinionClaimQualification.FACT else 0.45,
        )

    @staticmethod
    def _block_for_finding(finding: InvestigationFinding) -> OpinionBlockType:
        return {
            FindingKind.NEW_SAMPLE: OpinionBlockType.ADDITIONAL_SAMPLES,
            FindingKind.INFECTION_CHAIN: OpinionBlockType.INFECTION_CHAIN_AND_CAPABILITIES,
            FindingKind.CAPABILITY: OpinionBlockType.INFECTION_CHAIN_AND_CAPABILITIES,
            FindingKind.NETWORK_BEHAVIOUR: OpinionBlockType.NETWORK_AND_INFRASTRUCTURE,
            FindingKind.CLAIM_VERIFICATION: OpinionBlockType.CLAIM_VERIFICATION,
            FindingKind.DETECTION: OpinionBlockType.PROPOSED_DETECTIONS,
        }[finding.kind]

    async def _validate_review_preconditions(
        self, uow: UnitOfWork, opinion: AnalystOpinionV1
    ) -> None:
        markers = opinion_internal_text_markers(opinion)
        if markers:
            raise OpinionError(
                OpinionErrorCode.OPINION_TEXT_MARKERS_FOUND,
                publication_text_markers=markers,
                message="Reader-facing opinion text contains internal markers.",
            )
        await self._validate_citations(uow, opinion)
        investigation = await uow.analyst_investigations.get(opinion.investigation_id)
        if investigation is None:
            raise OpinionError(OpinionErrorCode.INVESTIGATION_NOT_FOUND)
        await self._validate_policy(uow, opinion.investigation_id)
        base_artifact, base_sha256, synthesis_sha256 = await self._resolve_base(uow, investigation)
        if (
            base_artifact.id != opinion.base_publication_artifact_id
            or base_sha256 != opinion.base_publication_sha256
        ):
            raise OpinionError(OpinionErrorCode.STALE_BASE)
        if (
            investigation.synthesis_artifact_id != opinion.synthesis_artifact_id
            or synthesis_sha256 != opinion.synthesis_sha256
        ):
            raise OpinionError(OpinionErrorCode.SYNTHESIS_IDENTITY_MISMATCH)

    async def _validate_policy(self, uow: UnitOfWork, investigation_id: UUID) -> None:
        envelope = await uow.investigation_envelopes.get(investigation_id)
        if envelope is None:
            raise OpinionError(OpinionErrorCode.TLP_FORBIDDEN)
        if envelope.disclosure.do_not_submit:
            raise OpinionError(OpinionErrorCode.DO_NOT_SUBMIT)
        if envelope.disclosure.tlp is TLPLevel.RED:
            raise OpinionError(OpinionErrorCode.TLP_FORBIDDEN)

    async def _unresolved_inline_citation_violations(
        self,
        uow: UnitOfWork,
        proposal: NoteProposalV1,
        text: str,
        call_payload: Mapping[str, Any] | None,
    ) -> tuple[CitationViolation, ...]:
        """Keep server acceptance closed on inline ``[E…]`` aliases.

        The review screen already displays an alias absent from the persisted
        Bridge dossier as non-verifiable and disables acceptance. The same rule
        is enforced here so an API acceptance can never promote a note citing
        an unverifiable alias.
        """
        if proposal.consultation_type is not NoteProposalConsultationType.DRAFT_TEXT:
            return ()
        manifest = call_payload.get("dossier_manifest") if call_payload is not None else None
        mappings = await resolve_note_citation_aliases(
            uow,
            proposal.investigation_id,
            text,
            manifest if isinstance(manifest, list) else None,
            selected_finding_refs=proposal.cited_finding_refs,
            selected_observation_refs=proposal.cited_observation_refs,
        )
        return tuple(
            CitationViolation(
                (
                    CitationViolationCode.FINDING_NOT_FOUND
                    if item.reference_kind == "finding"
                    else CitationViolationCode.OBSERVATION_NOT_FOUND
                ),
                OpinionBlockType.KEY_FINDINGS,
                None,
                f"The inline citation [{item.alias}] does not resolve in the source dossier.",
            )
            for item in mappings
            if not item.resolved
        )

    async def _validate_citations(self, uow: UnitOfWork, opinion: AnalystOpinionV1) -> None:
        findings = tuple(
            await uow.investigation_findings.list_for_investigation(opinion.investigation_id)
        )
        observations = tuple(
            await uow.evidence_observations.list_for_investigation(opinion.investigation_id)
        )
        violations = verify_opinion_citations(opinion, findings, observations)
        finding_by_id = {item.id: item for item in findings}
        observation_by_id = {item.id: item for item in observations}
        advisory_observation_ids = {
            item.id for item in observations if is_advisory_observation(item)
        }
        material_observation_refs = {
            item.evidence_observation_id for item in opinion.implant_materials
        }
        missing_material_evidence = material_observation_refs - observation_by_id.keys()
        invalid_material_index = next(
            (
                index
                for index, item in enumerate(opinion.implant_materials)
                if (observation := observation_by_id.get(item.evidence_observation_id)) is None
                or observation.investigation_id != opinion.investigation_id
                or item.evidence_observation_id in advisory_observation_ids
            ),
            None,
        )
        foreign_violations: list[CitationViolation] = []
        for block in opinion.blocks:
            for ref in block.finding_refs:
                finding = finding_by_id.get(ref)
                if finding is not None and finding.investigation_id != opinion.investigation_id:
                    foreign_violations.append(
                        CitationViolation(
                            CitationViolationCode.FINDING_NOT_FOUND,
                            block.block_type,
                            ref,
                            "The cited finding belongs to another investigation.",
                        )
                    )
            for ref in block.evidence_refs:
                observation = observation_by_id.get(ref)
                if (
                    observation is not None
                    and observation.investigation_id != opinion.investigation_id
                ):
                    foreign_violations.append(
                        CitationViolation(
                            CitationViolationCode.OBSERVATION_NOT_FOUND,
                            block.block_type,
                            ref,
                            "The cited observation belongs to another investigation.",
                        )
                    )
        if violations or foreign_violations or missing_material_evidence:
            citation_violations = (*violations, *foreign_violations)
            field_path = None
            if invalid_material_index is not None:
                invalid_item = opinion.implant_materials[invalid_material_index]
                material_is_advisory = (
                    invalid_item.evidence_observation_id in advisory_observation_ids
                )
                citation_violations = (
                    *violations,
                    CitationViolation(
                        (
                            CitationViolationCode.ADVISORY_OBSERVATION_NOT_EVIDENCE
                            if material_is_advisory
                            else CitationViolationCode.OBSERVATION_NOT_FOUND
                        ),
                        OpinionBlockType.IMPLANT_MATERIALS,
                        invalid_item.evidence_observation_id,
                        (
                            "Bridge advisory material cannot be cited as evidence."
                            if material_is_advisory
                            else "The cited implant-material observation does not exist "
                            "in this investigation."
                        ),
                    ),
                )
                field_path = f"implant_materials[{invalid_material_index}].evidence_observation_id"
            raise OpinionError(
                OpinionErrorCode.CITATIONS_INVALID,
                citation_violations=citation_violations,
                field_path=field_path,
            )
        if opinion.observations:
            base = await uow.production_artifacts.get(opinion.base_publication_artifact_id)
            if base is None or base.canonical_blob_id is None:
                raise OpinionError(OpinionErrorCode.BASE_INVALID)
            try:
                base_bytes = await self._artifact_store.read_bytes(base.canonical_blob_id)
                base_document = publication_document_from_json(json.loads(base_bytes))
            except Exception as exc:
                raise OpinionError(OpinionErrorCode.BASE_INVALID) from exc
            base_document_v5 = publication_document_article_v5_body(base_document)
            if base_document_v5 is None:
                raise OpinionError(OpinionErrorCode.BASE_INVALID)
            anchors = publication_note_body_anchors(base_document)
            if any(
                (note.anchor not in anchors and not note.anchor_review_required)
                or not note.anchor.startswith(("lead:", "section:"))
                for note in opinion.observations
            ):
                raise OpinionError(
                    OpinionErrorCode.INVALID_OBSERVATION_ANCHOR,
                    message="The anchor is not a paragraph rendered in the article body",
                )

    async def require_bridge_only_provenance(
        self,
        uow: UnitOfWork,
        opinion: AnalystOpinionV1,
        *,
        writer_kind: OpinionWriterKind = OpinionWriterKind.HUMAN,
    ) -> None:
        """Apply the single ADR-0011 D4 prose-authority gate to one writer.

        Delegates to the module-level predicate so every writer, including the
        internal investigation loop, is checked by exactly one rule.
        """
        investigation = await uow.analyst_investigations.get(opinion.investigation_id)
        if investigation is None:
            raise OpinionError(OpinionErrorCode.INVESTIGATION_NOT_FOUND)
        await require_bridge_only_provenance(
            investigation,
            opinion,
            writer_kind=writer_kind,
            verify_bridge_provenance=lambda: self._validate_bridge_provenance(uow, opinion),
        )

    async def _validate_bridge_provenance(self, uow: UnitOfWork, opinion: AnalystOpinionV1) -> None:
        requested: list[
            tuple[
                str,
                str,
                str | None,
                BridgeDraftReferenceV1 | None,
                BridgeReviewReferenceV1 | None,
                NoteCitationProjectionV1 | None,
                HumanNoteEditProvenanceV1 | None,
            ]
        ] = []
        for block in opinion.blocks:
            if block.block_type in {
                OpinionBlockType.ANALYST_OBSERVATIONS,
                OpinionBlockType.IMPLANT_MATERIALS,
            }:
                continue
            if block.bridge_authored or block.bridge_draft_ref or block.bridge_review_ref:
                requested.append(
                    (
                        block.text,
                        block.block_type.value,
                        None,
                        block.bridge_draft_ref,
                        block.bridge_review_ref,
                        None,
                        None,
                    )
                )
        for note in opinion.observations:
            if note.bridge_authored or note.bridge_draft_ref or note.bridge_review_ref:
                requested.append(
                    (
                        note.text,
                        (
                            note.bridge_block_type.value
                            if note.bridge_block_type is not None
                            else OpinionBlockType.ANALYST_OBSERVATIONS.value
                        ),
                        note.anchor,
                        note.bridge_draft_ref,
                        note.bridge_review_ref,
                        note.citation_projection,
                        note.human_edit,
                    )
                )
        material_section = opinion.implant_materials_section
        if material_section is not None and (
            material_section.bridge_authored
            or material_section.bridge_draft_ref
            or material_section.bridge_review_ref
        ):
            requested.append(
                (
                    material_section.text,
                    OpinionBlockType.IMPLANT_MATERIALS.value,
                    None,
                    material_section.bridge_draft_ref,
                    material_section.bridge_review_ref,
                    None,
                    None,
                )
            )
        if not requested:
            return

        persisted = await uow.evidence_observations.list_for_investigation(opinion.investigation_id)
        advisor_calls: dict[str, Mapping[str, Any]] = {}
        advisor_observation_ids: dict[str, UUID] = {}
        referenced_invocations: dict[str, set[str]] = {"draft_text": set(), "review_text": set()}
        observation_failures: dict[str, list[tuple[UUID, str, str | None]]] = {
            "draft_text": [],
            "review_text": [],
        }
        for _, _, _, draft_ref, review_ref, _, _ in requested:
            draft_invocation_id = getattr(draft_ref, "invocation_id", None)
            if isinstance(draft_invocation_id, str):
                referenced_invocations["draft_text"].add(draft_invocation_id)
            review_invocation_id = getattr(review_ref, "invocation_id", None)
            if isinstance(review_invocation_id, str):
                referenced_invocations["review_text"].add(review_invocation_id)
        for observation in persisted:
            if observation.investigation_id != opinion.investigation_id:
                continue
            if observation.source != "advisor.consult" or observation.object_type != "advisor_call":
                continue
            expected_ids = referenced_invocations.get(observation.object_id, set())
            if not expected_ids:
                continue
            try:
                # None asks BlobCatalogService to use the canonical descriptor size.
                raw = await self._artifact_store.read_bytes(observation.blob_id, max_bytes=None)
            except ProductionReuseStorageUnavailableError:
                observation_failures[observation.object_id].append(
                    (observation.blob_id, "temporarily unavailable", None)
                )
                continue
            except (OSError, ValueError, TypeError) as exc:
                observation_failures[observation.object_id].append(
                    (observation.blob_id, f"unreadable ({type(exc).__name__})", None)
                )
                continue
            actual_sha256 = hashlib.sha256(raw).hexdigest()
            if actual_sha256 != observation.sha256:
                try:
                    unverified_payload = json.loads(raw)
                except (ValueError, TypeError):
                    unverified_payload = None
                unverified_id = (
                    unverified_payload.get("bridge_invocation_id")
                    if isinstance(unverified_payload, Mapping)
                    else None
                )
                reason = "observation SHA-256 mismatch"
                if isinstance(unverified_id, str) and unverified_id in expected_ids:
                    raise OpinionError(
                        OpinionErrorCode.INVALID_SELECTION,
                        message=f"Bridge invocation {unverified_id}: {reason}",
                    )
                observation_failures[observation.object_id].append(
                    (
                        observation.blob_id,
                        reason,
                        unverified_id if isinstance(unverified_id, str) else None,
                    )
                )
                continue
            try:
                payload = json.loads(raw)
            except (ValueError, TypeError) as exc:
                observation_failures[observation.object_id].append(
                    (observation.blob_id, f"invalid JSON ({exc})", None)
                )
                continue
            if (
                not isinstance(payload, Mapping)
                or payload.get("schema") != "operator-advisor-call.v1"
                or payload.get("consultation_type") != observation.object_id
            ):
                payload_invocation = (
                    payload.get("bridge_invocation_id") if isinstance(payload, Mapping) else None
                )
                if isinstance(payload_invocation, str) and payload_invocation in expected_ids:
                    raise OpinionError(
                        OpinionErrorCode.INVALID_SELECTION,
                        message=(
                            f"Bridge invocation {payload_invocation}: payload consultation "
                            "type/schema does not match observation"
                        ),
                    )
                if not isinstance(payload_invocation, str):
                    observation_failures[observation.object_id].append(
                        (
                            observation.blob_id,
                            "payload schema/consultation type mismatch",
                            None,
                        )
                    )
                continue
            invocation_id = payload.get("bridge_invocation_id")
            if isinstance(invocation_id, str):
                advisor_calls[invocation_id] = payload
                advisor_observation_ids[invocation_id] = observation.id

        for consultation_type, invocation_ids in referenced_invocations.items():
            for invocation_id in invocation_ids - advisor_calls.keys():
                failures = observation_failures[consultation_type]
                if failures:
                    retryable_failure = next(
                        (
                            failure
                            for failure in failures
                            if failure[1].startswith("temporarily unavailable")
                            and failure[2] in {None, invocation_id}
                        ),
                        None,
                    )
                    if retryable_failure is not None:
                        blob_id, reason, _ = retryable_failure
                        raise ProductionReuseStorageUnavailableError(
                            f"Bridge invocation {invocation_id}: candidate observation "
                            f"blob {blob_id} was {reason}"
                        )
                    identified_failure = next(
                        (failure for failure in failures if failure[2] == invocation_id),
                        None,
                    )
                    if identified_failure is not None:
                        blob_id, reason, _ = identified_failure
                        raise OpinionError(
                            OpinionErrorCode.INVALID_SELECTION,
                            message=(
                                f"Bridge invocation {invocation_id}: observation blob "
                                f"{blob_id} could not be validated ({reason})"
                            ),
                        )
                    blob_id, reason, _ = failures[0]
                    raise OpinionError(
                        OpinionErrorCode.INVALID_SELECTION,
                        message=(
                            f"Bridge invocation {invocation_id}: no matching persisted call "
                            f"was found; candidate observation blob {blob_id} could not be "
                            f"attributed because it was {reason}"
                        ),
                    )
                raise OpinionError(
                    OpinionErrorCode.INVALID_SELECTION,
                    message=(
                        f"Bridge invocation {invocation_id}: no persisted advisor_call "
                        "payload matched this invocation"
                    ),
                )

        for (
            text_value,
            block_type,
            anchor,
            draft_ref,
            review_ref,
            citation_projection,
            human_edit,
        ) in requested:
            text_sha256 = hashlib.sha256(text_value.encode("utf-8")).hexdigest()
            if review_ref is not None and review_ref.reviewed_text_sha256 != text_sha256:
                raise OpinionError(OpinionErrorCode.REVIEW_TEXT_STALE)
            if draft_ref is None or (
                draft_ref.text_sha256 != text_sha256
                if human_edit is None
                else (
                    human_edit.edited_text_sha256 != text_sha256
                    or human_edit.bridge_note_text_sha256 != draft_ref.text_sha256
                    or human_edit.bridge_source_text_sha256 != draft_ref.original_text_sha256
                )
            ):
                raise OpinionError(OpinionErrorCode.INVALID_SELECTION)
            draft_call = advisor_calls.get(draft_ref.invocation_id)
            source_observation_id = draft_ref.source_observation_id
            if draft_ref.operator_modified and source_observation_id is None:
                raise OpinionError(
                    OpinionErrorCode.INVALID_SELECTION,
                    message=(
                        f"Bridge invocation {draft_ref.invocation_id}: an operator-adapted "
                        "section must retain its source observation reference"
                    ),
                )
            if (
                source_observation_id is not None
                and advisor_observation_ids.get(draft_ref.invocation_id) != source_observation_id
            ):
                raise OpinionError(
                    OpinionErrorCode.INVALID_SELECTION,
                    message=(
                        f"Bridge invocation {draft_ref.invocation_id}: source observation "
                        "reference does not match the persisted consultation"
                    ),
                )
            if citation_projection is not None:
                source_text = self._bridge_call_draft_text(
                    draft_call,
                    source_text_sha256=draft_ref.original_text_sha256,
                    block_type=block_type,
                    anchor=anchor,
                )
                try:
                    projected_text = (
                        project_note_citation_text(source_text, citation_projection)
                        if source_text is not None
                        else None
                    )
                    projection_matches = projected_text is not None and (
                        hashlib.sha256(projected_text.encode("utf-8")).hexdigest()
                        == human_edit.bridge_note_text_sha256
                        if human_edit is not None
                        else projected_text == text_value
                    )
                except ValueError:
                    projection_matches = False
                if not projection_matches:
                    raise OpinionError(OpinionErrorCode.INVALID_SELECTION)
            elif not self._bridge_call_contains_draft(
                draft_call,
                source_text_sha256=draft_ref.original_text_sha256,
                block_type=block_type,
                anchor=anchor,
            ):
                raise OpinionError(OpinionErrorCode.INVALID_SELECTION)
            if review_ref is not None:
                review_call = advisor_calls.get(review_ref.invocation_id)
                if not self._bridge_call_reviews_text(
                    review_call,
                    review_ref=review_ref,
                    text_sha256=text_sha256,
                    block_type=block_type,
                    anchor=anchor,
                ):
                    raise OpinionError(OpinionErrorCode.INVALID_SELECTION)

    @staticmethod
    def _bridge_call_contains_draft(
        call: Mapping[str, Any] | None,
        *,
        source_text_sha256: str,
        block_type: str,
        anchor: str | None,
    ) -> bool:
        return (
            AnalystOpinionService._bridge_call_draft_text(
                call,
                source_text_sha256=source_text_sha256,
                block_type=block_type,
                anchor=anchor,
            )
            is not None
        )

    @staticmethod
    def _bridge_call_draft_text(
        call: Mapping[str, Any] | None,
        *,
        source_text_sha256: str,
        block_type: str,
        anchor: str | None,
    ) -> str | None:
        if call is None or call.get("consultation_type") != "draft_text":
            return None
        if not AnalystOpinionService._bridge_call_has_real_provenance(call):
            return None
        output = call.get("output")
        if not isinstance(output, Mapping):
            return None
        if output.get("schema") != "advisor-response.v3":
            return None
        for block in output.get("blocks", ()):
            if not isinstance(block, Mapping):
                continue
            if (
                block.get("block_type") != block_type
                or block.get("form") != ("analyst_note" if anchor is not None else "body")
                or block.get("anchor") != anchor
            ):
                continue
            sentences = block.get("sentences")
            if not isinstance(sentences, list) or not sentences:
                continue
            sentence_texts: list[str] = []
            for item in sentences:
                if not isinstance(item, Mapping):
                    continue
                sentence_text = item.get("text")
                if isinstance(sentence_text, str):
                    sentence_texts.append(sentence_text)
            if len(sentence_texts) == len(sentences) and (
                block.get("usable") is True
                or (
                    "usable" not in block
                    and output.get("usable") is True
                    and call.get("advisor_status") == "succeeded"
                )
            ):
                materialised = note_draft_text_from_sentences(sentence_texts)
                if hashlib.sha256(materialised.encode("utf-8")).hexdigest() == source_text_sha256:
                    return materialised
                legacy = " ".join(sentence_texts)
                if legacy != materialised and (
                    hashlib.sha256(legacy.encode("utf-8")).hexdigest() == source_text_sha256
                ):
                    return legacy
        return None

    @staticmethod
    def _sentence_text_matches_source(sentence_texts: list[str], source_text_sha256: str) -> bool:
        """Match the stored note text, retaining the pre-R07 space-only join.

        R07 preserves newline boundaries already present in stored sentence
        texts.  Notes materialised before that fix used ``" ".join`` and must
        keep verifying against their immutable Bridge call.
        """
        materialised = note_draft_text_from_sentences(sentence_texts)
        if hashlib.sha256(materialised.encode("utf-8")).hexdigest() == source_text_sha256:
            return True
        legacy = " ".join(sentence_texts)
        return legacy != materialised and (
            hashlib.sha256(legacy.encode("utf-8")).hexdigest() == source_text_sha256
        )

    @staticmethod
    def _bridge_call_reviews_text(
        call: Mapping[str, Any] | None,
        *,
        review_ref: BridgeReviewReferenceV1,
        text_sha256: str,
        block_type: str,
        anchor: str | None,
    ) -> bool:
        if call is None or call.get("consultation_type") != "review_text":
            return False
        if not AnalystOpinionService._bridge_call_has_real_provenance(call):
            return False
        if call.get("output_sha256") != review_ref.output_sha256:
            return False
        output = call.get("output")
        if not isinstance(output, Mapping) or output.get("schema") not in {
            "advisor-response.v3",
            "advisor-response.v4",
        }:
            return False
        expected_form = "analyst_note" if anchor is not None else "body"
        review_units = call.get("review_units")
        if isinstance(review_units, list):
            reviews = output.get("reviews", ())
            if not isinstance(reviews, (list, tuple)):
                return False
            for unit in review_units:
                if not (
                    isinstance(unit, Mapping)
                    and unit.get("reviewed_text_sha256") == text_sha256
                    and unit.get("form") == expected_form
                    and unit.get("block_type") == block_type
                    and unit.get("anchor") == anchor
                ):
                    continue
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
                        and output.get("usable") is True
                        and call.get("advisor_status") == "succeeded"
                    ):
                        return True
            return False
        if call.get("reviewed_text_sha256") != text_sha256:
            return False
        reviews = output.get("reviews", ())
        if not isinstance(reviews, (list, tuple)):
            return False
        if not any(
            isinstance(review, Mapping)
            and isinstance(review.get("remarks"), list)
            and review.get("remarks")
            and (
                review.get("usable") is True
                or (
                    "usable" not in review
                    and output.get("usable") is True
                    and call.get("advisor_status") == "succeeded"
                )
            )
            for review in reviews
        ):
            return False
        review_target = call.get("review_target")
        return bool(
            isinstance(review_target, Mapping)
            and review_target.get("form") == expected_form
            and review_target.get("block_type") == block_type
            and review_target.get("anchor") == anchor
        )

    @staticmethod
    def _bridge_call_has_real_provenance(call: Mapping[str, Any]) -> bool:
        invocation_id = call.get("bridge_invocation_id")
        output_sha256 = call.get("output_sha256")
        output = call.get("output")
        provenance = output.get("bridge_provenance") if isinstance(output, Mapping) else None
        if (
            call.get("advisor_status") not in {"succeeded", "partial"}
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

    async def _resolve_base(
        self, uow: UnitOfWork, investigation: AnalystInvestigation
    ) -> tuple[ProductionArtifact, str, str]:
        try:
            base = await resolve_current_publication_base(uow, self._artifact_store, investigation)
        except ArticleBaseUnavailable as exc:
            raise OpinionError(OpinionErrorCode.BASE_INVALID) from exc
        synthesis = await uow.production_artifacts.get(investigation.synthesis_artifact_id)
        if (
            synthesis is None
            or synthesis.stage is not ProductionArtifactStage.SYNTHESIS
            or synthesis.status is not ProductionArtifactStatus.VERIFIED
            or synthesis.production_run_id != investigation.production_run_id
            or synthesis.canonical_blob_id is None
        ):
            raise OpinionError(OpinionErrorCode.BASE_INVALID)
        synthesis_bytes = await self._artifact_store.read_bytes(synthesis.canonical_blob_id)
        synthesis_sha256 = hashlib.sha256(synthesis_bytes).hexdigest()
        return base.artifact, base.sha256, synthesis_sha256

    async def _append_decision(
        self,
        uow: UnitOfWork,
        *,
        opinion: AnalystOpinionV1,
        decision_type: AnalystDecisionType,
        actor: str,
        reason: str,
        reviewed_version: int,
        reviewed_sha256: str,
        correlation_id: str,
        idempotency_key: str,
    ) -> None:
        operation = idempotency_key.strip() or (
            f"{decision_type.value}:{opinion.id}:{reviewed_version}:{reviewed_sha256}:{actor}"
        )
        decision_id = uuid5(
            _DECISION_NAMESPACE,
            f"{opinion.investigation_id}:{opinion.id}:{decision_type.value}:{operation}",
        )
        existing = await uow.analyst_decisions.list_for_investigation(opinion.investigation_id)
        prior = next((item for item in existing if item.id == decision_id), None)
        expected_correlation = correlation_id.strip() or operation
        if prior is not None:
            if (
                prior.target_id != opinion.id
                or prior.decision_type is not decision_type
                or prior.actor_id != actor
                or prior.reason != reason
            ):
                raise OpinionError(OpinionErrorCode.IDEMPOTENCY_CONFLICT)
            return
        await uow.analyst_decisions.append(
            AnalystDecision(
                id=decision_id,
                investigation_id=opinion.investigation_id,
                decision_type=decision_type,
                target_type=AnalystDecisionTargetType.NOTE,
                target_id=opinion.id,
                actor_id=actor,
                reason=reason,
                correlation_id=expected_correlation[:128],
            )
        )

    async def _require_current(self, uow: UnitOfWork, opinion_id: UUID) -> AnalystOpinionV1:
        opinion = await uow.analyst_opinions.get(opinion_id)
        if opinion is None:
            raise OpinionError(OpinionErrorCode.OPINION_NOT_FOUND)
        return opinion

    async def _require_version(
        self, uow: UnitOfWork, opinion_id: UUID, version: int
    ) -> AnalystOpinionV1:
        opinion = await uow.analyst_opinions.get(opinion_id, version=version)
        if opinion is None:
            raise OpinionError(OpinionErrorCode.OPINION_NOT_FOUND)
        return opinion

    @staticmethod
    def _require_expected_sha(opinion: AnalystOpinionV1, expected_sha256: str) -> None:
        if opinion.content_sha256 != expected_sha256:
            raise OpinionError(OpinionErrorCode.VERSION_HASH_MISMATCH)

    @staticmethod
    def _require_actor(actor: str) -> str:
        if not actor.strip():
            raise OpinionError(OpinionErrorCode.INVALID_STATE)
        return actor.strip()

    @staticmethod
    def _require_reason(reason: str) -> None:
        if not reason.strip():
            raise OpinionError(OpinionErrorCode.INVALID_STATE)

    @staticmethod
    def _same_opinion_text(left: AnalystOpinionV1, right: AnalystOpinionV1) -> bool:
        return (
            left.investigation_id == right.investigation_id
            and left.synthesis_artifact_id == right.synthesis_artifact_id
            and left.synthesis_sha256 == right.synthesis_sha256
            and left.base_publication_artifact_id == right.base_publication_artifact_id
            and left.base_publication_sha256 == right.base_publication_sha256
            and left.blocks == right.blocks
            and left.unresolved_points == right.unresolved_points
            and left.protocol_figures == right.protocol_figures
            and left.operator_figures == right.operator_figures
            and left.author_id == right.author_id
        )

    @staticmethod
    def _current_findings(
        findings: tuple[InvestigationFinding, ...],
    ) -> tuple[InvestigationFinding, ...]:
        superseded = {item.supersedes for item in findings if item.supersedes is not None}
        return tuple(item for item in findings if item.id not in superseded)

    @staticmethod
    def _normalize_selection(
        value: OpinionCompositionSelection | Mapping[str, object] | None,
    ) -> OpinionCompositionSelection:
        if value is None:
            return OpinionCompositionSelection()
        if isinstance(value, OpinionCompositionSelection):
            return value
        try:
            finding_ids = tuple(
                UUID(str(item)) for item in cast(Iterable[object], value.get("finding_ids", ()))
            )
            claim_ids = tuple(
                str(item) for item in cast(Iterable[object], value.get("claim_ids", ()))
            )
            raw_blocks = cast(
                Iterable[object],
                value.get(
                    "block_types",
                    tuple(
                        item
                        for item in OpinionBlockType
                        if item
                        not in {
                            OpinionBlockType.ANALYST_OBSERVATIONS,
                            OpinionBlockType.IMPLANT_MATERIALS,
                        }
                    ),
                ),
            )
            block_types = tuple(
                item if isinstance(item, OpinionBlockType) else OpinionBlockType(str(item))
                for item in raw_blocks
            )
            return OpinionCompositionSelection(finding_ids, claim_ids, block_types)
        except (TypeError, ValueError) as exc:
            raise OpinionError(OpinionErrorCode.INVALID_SELECTION) from exc


class OperatorProtocolFigureAttachmentBuilder:
    """Validate observed protocol render provenance and compile opinion attachments."""

    def __init__(
        self,
        *,
        uow_factory: UnitOfWorkFactory,
        artifact_store: ProductionArtifactStore,
    ) -> None:
        self._uow_factory = uow_factory
        self._artifact_store = artifact_store

    async def build(
        self,
        investigation_id: UUID,
        selection: OperatorOpinionProtocolFigureSelectionV1,
    ) -> tuple[tuple[OpinionProtocolFigureV1, ...], tuple[UUID, ...]]:
        from cti_app.application.diagram_compilation import DiagramCompilationError
        from cti_app.application.evidence_recorder import _sanitize_json
        from cti_app.application.investigation_protocol_tools import (
            PROTOCOL_RENDER_OBSERVATION_SCHEMA_VERSION,
            _protocol_render_observation_identity,
        )
        from cti_app.application.media_assets import MediaAssetStore
        from cti_app.application.network_protocol_model import (
            NETWORK_PROTOCOL_RENDERER_VERSION,
            render_protocol_model,
        )
        from cti_app.application.protocol_diagram_projection import (
            PROTOCOL_DIAGRAM_FIGURE_POLICY_VERSION,
            PROTOCOL_DIAGRAM_PROJECTION_VERSION,
            ProtocolDiagramProjectionError,
            compile_protocol_render_result,
            opinion_protocol_figures,
        )
        from cti_app.domain.protocol_model import ProtocolModelV1
        from cti_app.infrastructure.d2_diagram_compiler import D2DiagramCompiler

        if set(selection.views) != set(ProtocolDiagramKind):
            raise OpinionError(OpinionErrorCode.PROTOCOL_FIGURES_INVALID)

        async with self._uow_factory() as uow:
            investigation = await uow.analyst_investigations.get(investigation_id)
            blob = await uow.blobs.get(selection.protocol_model_blob_id)
            observations = tuple(
                await uow.evidence_observations.list_for_investigation(investigation_id)
            )
            model_observations = tuple(
                item
                for item in observations
                if blob is not None
                and item.investigation_id == investigation_id
                and item.kind is EvidenceKind.OTHER
                and item.source == "network.protocol.document"
                and item.object_type == "protocol_model"
                and item.object_id == blob.descriptor.sha256
            )
            render_observation = next(
                (item for item in observations if item.id == selection.render_observation_id),
                None,
            )
            if (
                investigation is None
                or blob is None
                or blob.descriptor.logical_bucket != "network-protocol-models"
                or not model_observations
                or render_observation is None
                or render_observation.investigation_id != investigation_id
                or render_observation.kind is not EvidenceKind.OTHER
                or render_observation.source != "network.protocol.render"
                or render_observation.source_version != PROTOCOL_RENDER_OBSERVATION_SCHEMA_VERSION
                or render_observation.object_type != "protocol_diagram_specs"
            ):
                raise OpinionError(OpinionErrorCode.PROTOCOL_FIGURES_NOT_IN_INVESTIGATION)
            production_run_id = investigation.production_run_id
            subject_id = investigation.subject_id
            blob_sha256 = blob.descriptor.sha256

        try:
            model = ProtocolModelV1.from_dict(
                await self._artifact_store.read_json(selection.protocol_model_blob_id)
            )
        except Exception as exc:
            raise OpinionError(OpinionErrorCode.PROTOCOL_FIGURES_INVALID) from exc
        if (
            model.investigation_id != investigation_id
            or model.subject_id != str(subject_id)
            or model.canonical_sha256 != blob_sha256
        ):
            raise OpinionError(OpinionErrorCode.PROTOCOL_FIGURES_NOT_IN_INVESTIGATION)

        render_result = render_protocol_model(model)
        render_identity = _protocol_render_observation_identity(model, render_result)
        expected_render_payload = {
            **render_result.to_dict(),
            "render_identity": render_identity,
            "renderer_version": NETWORK_PROTOCOL_RENDERER_VERSION,
            "projection_version": PROTOCOL_DIAGRAM_PROJECTION_VERSION,
            "figure_policy_version": PROTOCOL_DIAGRAM_FIGURE_POLICY_VERSION,
        }
        expected_render_payload = _sanitize_json(expected_render_payload)
        try:
            render_observation_bytes = await self._artifact_store.read_bytes(
                render_observation.blob_id
            )
            render_observation_payload = json.loads(render_observation_bytes)
        except ProductionReuseStorageUnavailableError as exc:
            raise OpinionError(OpinionErrorCode.PROTOCOL_FIGURES_UNAVAILABLE) from exc
        except (OSError, TypeError, ValueError) as exc:
            raise OpinionError(
                OpinionErrorCode.PROTOCOL_FIGURES_INVALID,
                message="Protocol render observation payload is unreadable.",
            ) from exc
        if (
            hashlib.sha256(render_observation_bytes).hexdigest() != render_observation.sha256
            or render_observation.object_id != render_identity
            or render_observation_payload != expected_render_payload
            or render_result.model_sha256 != model.canonical_sha256
        ):
            raise OpinionError(
                OpinionErrorCode.PROTOCOL_FIGURES_INVALID,
                message=(
                    "Protocol render observation hash or versioned identity does not match "
                    "the selected model."
                ),
            )

        try:
            rendered = await compile_protocol_render_result(
                render_result,
                compiler=D2DiagramCompiler(),
                media_asset_store=MediaAssetStore(self._artifact_store, self._uow_factory),
                production_run_id=production_run_id,
            )
            figures = opinion_protocol_figures(rendered)
        except (DiagramCompilationError, ProtocolDiagramProjectionError) as exc:
            raise OpinionError(OpinionErrorCode.PROTOCOL_FIGURES_UNAVAILABLE) from exc
        return figures, tuple(dict.fromkeys((model_observations[0].id, render_observation.id)))


class OperatorOpinionToolAdapter:
    """Create and revise draft opinion content from typed, cited operator input."""

    def __init__(
        self,
        *,
        service: AnalystOpinionService,
        investigations: Any,
        article_snapshots: ArticleSnapshotPort,
        protocol_figure_builder: OperatorProtocolFigureAttachmentBuilder | None = None,
    ) -> None:
        self._service = service
        self._investigations = investigations
        self._article_snapshots = article_snapshots
        self._protocol_figure_builder = protocol_figure_builder

    async def execute(
        self, arguments: Mapping[str, Any], context: ToolExecutionContext
    ) -> ToolResult:
        action = str(arguments["action"])
        get_investigation = getattr(self._investigations, "get", None)
        investigation = (
            await get_investigation(context.investigation_id)
            if callable(get_investigation)
            else None
        )
        if investigation is not None:
            authority = getattr(investigation, "prose_authority", ProseAuthority.LEGACY)
            if not isinstance(authority, ProseAuthority):
                authority = ProseAuthority(authority)
            if authority is ProseAuthority.BRIDGE_ONLY:
                # Server-side authority refusal (ADR-0011 D4): an operator tool is
                # never a prose author, regardless of which client token calls it.
                return _operator_opinion_failure(OpinionErrorCode.BRIDGE_AUTHORSHIP_REQUIRED.value)
        try:
            if action == "compose":
                return await self._compose(arguments, context)
            if action == "revise":
                return await self._revise(arguments, context)
            return await self._note(arguments, context)
        except _OperatorOpinionInputError as exc:
            return _operator_opinion_input_failure(exc.code, exc.field_path)
        except OpinionError as exc:
            code = exc.code.value
            if exc.field_path is not None:
                return _operator_opinion_input_failure(code, exc.field_path)
            return ToolResult(
                ToolInvocationStatus.FAILED,
                error_code=code,
                output={"error_code": code},
                message=str(exc),
            )
        except (TypeError, ValueError) as exc:
            code = "invalid_note_anchor" if "anchor" in str(exc).casefold() else "invalid_opinion"
            # Domain validation messages are fixed sentences about the contract, never content.
            detail = " ".join(str(exc).split())[:200]
            return ToolResult(
                ToolInvocationStatus.FAILED,
                error_code=code,
                output={"error_code": code, **({"detail": detail} if detail else {})},
                message=f"{code}: {detail}" if detail else code,
            )

    async def _compose(
        self, arguments: Mapping[str, Any], context: ToolExecutionContext
    ) -> ToolResult:
        current = (await self._service.get_draft(context.investigation_id)).opinion
        if current is not None and current.status is not AnalystOpinionStatus.DRAFT:
            return _operator_opinion_failure("opinion_draft_required")
        materials = _operator_implant_materials(arguments.get("implant_materials"))
        raw = arguments["selection"]
        if not isinstance(raw, Mapping):
            return _operator_opinion_failure("invalid_opinion_selection")
        selection = OpinionCompositionSelection(
            finding_ids=tuple(UUID(str(item)) for item in raw.get("finding_ids", ())),
            claim_ids=tuple(str(item) for item in raw.get("claim_ids", ())),
            block_types=tuple(OpinionBlockType(str(item)) for item in raw.get("block_types", ())),
        )
        protocol_figures, figure_observation_refs = await self._protocol_figures(
            context.investigation_id, arguments.get("protocol_figures")
        )
        draft_blocks = (
            tuple(
                _operator_opinion_block(item, allow_implant_materials=True)
                for item in arguments["blocks"]
            )
            if "blocks" in arguments
            else None
        )
        if (
            draft_blocks is not None
            and any(
                block.block_type is OpinionBlockType.IMPLANT_MATERIALS for block in draft_blocks
            )
            and not (
                materials if materials is not None else getattr(current, "implant_materials", ())
            )
        ):
            raise _OperatorOpinionInputError("implant_materials_required", "implant_materials")
        opinion = await self._service.compose_from_findings(
            context.investigation_id,
            selection,
            protocol_figures=protocol_figures,
            draft_blocks=draft_blocks,
            implant_materials=materials,
            writer_kind=OpinionWriterKind.OPERATOR_TOOL,
        )
        return _operator_opinion_result(
            opinion,
            message="Opinion composed as a draft.",
            additional_observation_refs=figure_observation_refs,
        )

    async def _revise(
        self, arguments: Mapping[str, Any], context: ToolExecutionContext
    ) -> ToolResult:
        opinion_id = UUID(str(arguments["opinion_id"]))
        current = (await self._service.get_draft(context.investigation_id)).opinion
        if (
            current is None
            or current.id != opinion_id
            or current.status is not AnalystOpinionStatus.DRAFT
        ):
            return _operator_opinion_failure("opinion_draft_required")
        materials = _operator_implant_materials(arguments.get("implant_materials"))
        protocol_figures, figure_observation_refs = await self._protocol_figures(
            context.investigation_id, arguments.get("protocol_figures")
        )
        blocks = tuple(
            _operator_opinion_block(item, allow_implant_materials=True)
            for item in arguments["blocks"]
        )
        if any(block.block_type is OpinionBlockType.IMPLANT_MATERIALS for block in blocks) and not (
            materials if materials is not None else getattr(current, "implant_materials", ())
        ):
            raise _OperatorOpinionInputError("implant_materials_required", "implant_materials")
        edits = OpinionRevisionEdits(
            blocks=blocks,
            unresolved_points=tuple(str(item) for item in arguments["unresolved_points"]),
            protocol_figures=protocol_figures,
            implant_materials=materials,
        )
        opinion = await self._service.revise(
            opinion_id,
            int(arguments["expected_opinion_version"]),
            edits,
            "operator:claude-client",
            expected_sha256=str(arguments["expected_opinion_sha256"]),
            writer_kind=OpinionWriterKind.OPERATOR_TOOL,
        )
        return _operator_opinion_result(
            opinion,
            message="Opinion revised as a draft.",
            additional_observation_refs=figure_observation_refs,
        )

    async def _protocol_figures(
        self, investigation_id: UUID, raw: object
    ) -> tuple[tuple[OpinionProtocolFigureV1, ...] | None, tuple[UUID, ...]]:
        if raw is None:
            return None, ()
        try:
            selections: list[OperatorOpinionProtocolFigureSelectionV1] = []
            if not isinstance(raw, (list, tuple)):
                raise ValueError("protocol_figures must be a list")
            for item in raw:
                if not isinstance(item, Mapping) or set(item) != {
                    "protocol_model_blob_id",
                    "render_observation_id",
                    "views",
                }:
                    raise ValueError("protocol figure selection has invalid fields")
                views = item["views"]
                if not isinstance(views, (list, tuple)):
                    raise ValueError("protocol figure views must be a list")
                selections.append(
                    OperatorOpinionProtocolFigureSelectionV1(
                        protocol_model_blob_id=UUID(str(item["protocol_model_blob_id"])),
                        render_observation_id=UUID(str(item["render_observation_id"])),
                        views=tuple(ProtocolDiagramKind(str(view)) for view in views),
                    )
                )
            request = OperatorOpinionProtocolFiguresV1(protocol_figures=tuple(selections))
        except (TypeError, ValueError) as exc:
            raise OpinionError(OpinionErrorCode.PROTOCOL_FIGURES_INVALID) from exc
        if not request.protocol_figures:
            return (), ()
        if self._protocol_figure_builder is None:
            raise OpinionError(OpinionErrorCode.PROTOCOL_FIGURES_UNAVAILABLE)
        return await self._protocol_figure_builder.build(
            investigation_id, request.protocol_figures[0]
        )

    async def _note(
        self, arguments: Mapping[str, Any], context: ToolExecutionContext
    ) -> ToolResult:
        investigation = await self._investigations.get(context.investigation_id)
        if investigation is None:
            return _operator_opinion_failure("investigation_not_found")
        snapshot = await self._article_snapshots.resolve(investigation.synthesis_artifact_id)
        anchor = str(arguments["anchor"])
        valid_anchors = {item.anchor for item in snapshot.article.publication_anchors}
        if anchor not in valid_anchors:
            return _operator_opinion_failure("invalid_note_anchor")

        current = (await self._service.get_draft(context.investigation_id)).opinion
        if current is None or current.status is not AnalystOpinionStatus.DRAFT:
            return _operator_opinion_failure("opinion_draft_required")
        if current.version != int(
            arguments["expected_opinion_version"]
        ) or current.content_sha256 != str(arguments["expected_opinion_sha256"]):
            return _operator_opinion_failure("stale_opinion_version")

        note = AnalystObservationV1(
            id=uuid5(_OPERATOR_NOTE_NAMESPACE, context.idempotency_key),
            anchor=anchor,
            text=str(arguments["text"]),
            state=AnalystObservationState(str(arguments["state"])),
            relation=AnalystObservationRelation(str(arguments["relation"])),
            finding_refs=tuple(UUID(str(item)) for item in arguments["finding_refs"]),
            evidence_refs=tuple(UUID(str(item)) for item in arguments["evidence_refs"]),
            bridge_authored=arguments.get("bridge_authored", False),
            bridge_block_type=(
                OpinionBlockType(str(arguments["bridge_block_type"]))
                if arguments.get("bridge_block_type") is not None
                else None
            ),
            bridge_draft_ref=_operator_bridge_draft_ref(arguments.get("bridge_draft_ref")),
            bridge_review_ref=_operator_bridge_review_ref(arguments.get("bridge_review_ref")),
        )
        notes = (*[item for item in current.observations if item.anchor != anchor], note)
        opinion = await self._service.revise(
            current.id,
            current.version,
            OpinionRevisionEdits(
                blocks=current.blocks,
                unresolved_points=current.unresolved_points,
                protocol_figures=current.protocol_figures,
                observations=notes,
            ),
            "operator:claude-client",
            expected_sha256=current.content_sha256,
            writer_kind=OpinionWriterKind.OPERATOR_TOOL,
        )
        return _operator_opinion_result(opinion, message="Anchored note saved in the draft.")


def register_operator_opinion_tools(
    registry: ToolRegistry,
    *,
    service: AnalystOpinionService,
    investigations: Any,
    article_snapshots: ArticleSnapshotPort,
    protocol_figure_builder: OperatorProtocolFigureAttachmentBuilder | None = None,
) -> None:
    adapter = OperatorOpinionToolAdapter(
        service=service,
        investigations=investigations,
        article_snapshots=article_snapshots,
        protocol_figure_builder=protocol_figure_builder,
    )
    uuid_schema = {
        "type": "string",
        "pattern": r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$",
    }
    string_list = {
        "type": "array",
        "maxItems": 128,
        "items": {"type": "string", "minLength": 1, "maxLength": 128},
    }
    uuid_list = {"type": "array", "maxItems": 128, "items": uuid_schema}
    bridge_draft_ref_schema = {
        "type": "object",
        "description": (
            "Reference a persisted advisor.consult draft_text call in this investigation. "
            "invocation_id is its Bridge conversation-turn UUID. text_sha256 is SHA-256 of the "
            "exact final block text encoded as UTF-8. For operator-edited text, also provide "
            "source_text_sha256 (SHA-256 of the source block's sentence texts joined with one "
            "space) and source_observation_id (the consultation observation_ref). The persisted "
            "usable output block must match this block_type and, for notes, its form and anchor. "
            "A partially parsed consultation is accepted only when that exact output block is "
            "usable and its persisted observation and Bridge provenance verify."
        ),
        "properties": {
            "invocation_id": {
                "type": "string",
                "pattern": r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
                "description": "bridge_invocation_id from the persisted advisor.consult call.",
            },
            "text_sha256": {
                "type": "string",
                "pattern": r"^[0-9a-f]{64}$",
                "description": "SHA-256 of the final exact opinion text, UTF-8 encoded.",
            },
            "source_text_sha256": {
                "type": "string",
                "pattern": r"^[0-9a-f]{64}$",
                "description": (
                    "For edited text, SHA-256 of the matching persisted output block's sentence "
                    "texts joined with one space, UTF-8 encoded."
                ),
            },
            "source_observation_id": {
                **uuid_schema,
                "description": "observation_ref returned by the matching advisor.consult call.",
            },
        },
        "required": ["invocation_id", "text_sha256"],
        "additionalProperties": False,
    }
    bridge_review_ref_schema = {
        "type": "object",
        "properties": {
            "invocation_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "output_sha256": {"type": "string", "pattern": r"^[0-9a-f]{64}$"},
            "reviewed_text_sha256": {"type": "string", "pattern": r"^[0-9a-f]{64}$"},
        },
        "required": ["invocation_id", "output_sha256", "reviewed_text_sha256"],
        "additionalProperties": False,
    }
    blocks_schema = {
        "type": "array",
        "maxItems": 32,
        "items": {
            "type": "object",
            "properties": {
                "block_type": {
                    "type": "string",
                    "enum": [item.value for item in _OPERATOR_BLOCK_TYPES],
                },
                "text": {"type": "string", "maxLength": 12000},
                "finding_refs": uuid_list,
                "evidence_refs": uuid_list,
                "qualification": {
                    "type": "string",
                    "enum": [item.value for item in OpinionClaimQualification],
                },
                "certainty": {"type": "number", "minimum": 0, "maximum": 1},
                "bridge_authored": {
                    "type": "boolean",
                    "description": (
                        "If true, bridge_draft_ref must point to the matching persisted usable "
                        "draft_text block from this investigation."
                    ),
                },
                "bridge_draft_ref": bridge_draft_ref_schema,
                "bridge_review_ref": bridge_review_ref_schema,
            },
            "required": [
                "block_type",
                "text",
                "finding_refs",
                "evidence_refs",
                "qualification",
                "certainty",
            ],
            "additionalProperties": False,
        },
    }

    def editorial_blocks_schema() -> dict[str, Any]:
        schema = cast(dict[str, Any], json.loads(json.dumps(blocks_schema)))
        items = cast(dict[str, Any], schema["items"])
        properties = cast(dict[str, Any], items["properties"])
        properties["block_type"] = {
            "type": "string",
            "enum": [
                *(item.value for item in _OPERATOR_BLOCK_TYPES),
                OpinionBlockType.IMPLANT_MATERIALS.value,
            ],
        }
        return schema

    composition_blocks_schema = editorial_blocks_schema()
    revision_blocks_schema = editorial_blocks_schema()
    implant_materials_schema = {
        "type": "array",
        "maxItems": 100,
        "description": (
            "Lignes typées des matériaux d'implant. Chaque evidence_observation_id doit désigner "
            "une observation enregistrée dans cette enquête. Fournissez ces lignes pour tout "
            "bloc implant_materials; un bloc de texte seul ne crée pas de ligne typée."
        ),
        "items": {
            "type": "object",
            "properties": {
                "type": {
                    "type": "string",
                    "enum": [item.value for item in ImplantMaterialType],
                },
                "value": {"type": "string", "minLength": 1, "maxLength": 4096},
                "role": {"type": "string", "minLength": 1, "maxLength": 300},
                "sample_location": {"type": "string", "minLength": 1, "maxLength": 500},
                "sample_sha256": {"type": "string", "pattern": r"^[0-9a-f]{64}$"},
                "evidence_observation_id": uuid_schema,
            },
            "required": [
                "type",
                "value",
                "role",
                "sample_location",
                "sample_sha256",
                "evidence_observation_id",
            ],
            "additionalProperties": False,
        },
    }
    protocol_figures_schema = {
        "type": "array",
        "maxItems": 1,
        "description": (
            "Optionnel : joindre les trois vues D2 d'un modèle de protocole déjà rendu dans cette "
            "enquête. Indiquez son protocol_model_blob_id, le render_observation_id renvoyé par "
            "network.protocol.render, et les trois vues sequence, state_machine et message_format "
            "ensemble. Utilisez l'observation exacte du rendu de ce modèle; son identité "
            "versionnée et son SHA-256 sont vérifiés. Un modèle documenté reste marqué "
            "« documenté, non observé »."
        ),
        "items": {
            "type": "object",
            "properties": {
                "protocol_model_blob_id": uuid_schema,
                "render_observation_id": uuid_schema,
                "views": {
                    "type": "array",
                    "minItems": 3,
                    "maxItems": 3,
                    "uniqueItems": True,
                    "items": {
                        "type": "string",
                        "enum": [item.value for item in ProtocolDiagramKind],
                    },
                    "description": (
                        "Les vues sequence, state_machine et message_format "
                        "doivent être fournies ensemble."
                    ),
                },
            },
            "required": ["protocol_model_blob_id", "render_observation_id", "views"],
            "additionalProperties": False,
        },
    }
    registry.register(
        ToolDefinition(
            name="opinion.compose",
            schema_version=OPERATOR_OPINION_SCHEMA_VERSION,
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"const": "compose"},
                    "protocol_figures": protocol_figures_schema,
                    "implant_materials": implant_materials_schema,
                    "blocks": composition_blocks_schema,
                    "selection": {
                        "type": "object",
                        "properties": {
                            "finding_ids": uuid_list,
                            "claim_ids": string_list,
                            "block_types": {
                                "type": "array",
                                "maxItems": 7,
                                "items": {
                                    "type": "string",
                                    "enum": [item.value for item in _OPERATOR_BLOCK_TYPES],
                                },
                            },
                        },
                        "required": ["finding_ids", "claim_ids", "block_types"],
                        "additionalProperties": False,
                    },
                },
                "required": ["action", "selection"],
                "additionalProperties": False,
            },
            effect=ToolEffect.LOCAL_COMPUTE,
            cost_model={},
            confidentiality=ToolConfidentiality.CONFIDENTIAL,
            limitations=("Composition creates an unapproved draft only.",),
            capability_key="operator.write",
        ),
        adapter,
    )
    registry.register(
        ToolDefinition(
            name="opinion.revise",
            schema_version=OPERATOR_OPINION_SCHEMA_VERSION,
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"const": "revise"},
                    "opinion_id": uuid_schema,
                    "expected_opinion_version": {"type": "integer", "minimum": 1},
                    "expected_opinion_sha256": {"type": "string", "pattern": r"^[0-9a-f]{64}$"},
                    "blocks": revision_blocks_schema,
                    "implant_materials": implant_materials_schema,
                    "unresolved_points": {
                        "type": "array",
                        "maxItems": 128,
                        "items": {"type": "string", "maxLength": 2000},
                    },
                    "protocol_figures": protocol_figures_schema,
                },
                "required": [
                    "action",
                    "opinion_id",
                    "expected_opinion_version",
                    "expected_opinion_sha256",
                    "blocks",
                    "unresolved_points",
                ],
                "additionalProperties": False,
            },
            effect=ToolEffect.LOCAL_COMPUTE,
            cost_model={},
            confidentiality=ToolConfidentiality.CONFIDENTIAL,
            limitations=("Revisions remain unapproved and must cite persisted findings/evidence.",),
            capability_key="operator.write",
        ),
        adapter,
    )
    registry.register(
        ToolDefinition(
            name="opinion.note",
            schema_version=OPERATOR_OPINION_SCHEMA_VERSION,
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"const": "note"},
                    "anchor": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 128,
                        "description": (
                            "Copy an exact article paragraph anchor from the current publication: "
                            "lead:0001 or section:<zero-based-section-index>:paragraph:0001. "
                            "The value must exist in the article snapshot; S6P7.1 and block types "
                            "such as claim_verification are not anchors."
                        ),
                    },
                    "state": {
                        "type": "string",
                        "enum": [item.value for item in AnalystObservationState],
                    },
                    "relation": {
                        "type": "string",
                        "enum": [item.value for item in AnalystObservationRelation],
                    },
                    "text": {"type": "string", "minLength": 1, "maxLength": 6000},
                    "expected_opinion_version": {"type": "integer", "minimum": 1},
                    "expected_opinion_sha256": {"type": "string", "pattern": r"^[0-9a-f]{64}$"},
                    "finding_refs": {"type": "array", "maxItems": 16, "items": uuid_schema},
                    "evidence_refs": {"type": "array", "maxItems": 16, "items": uuid_schema},
                    "bridge_authored": {
                        "type": "boolean",
                        "description": (
                            "If true, bridge_draft_ref must point to the matching persisted usable "
                            "draft_text block from this investigation."
                        ),
                    },
                    "bridge_block_type": {
                        "type": "string",
                        "enum": [item.value for item in _OPERATOR_BLOCK_TYPES],
                    },
                    "bridge_draft_ref": bridge_draft_ref_schema,
                    "bridge_review_ref": bridge_review_ref_schema,
                },
                "required": [
                    "action",
                    "anchor",
                    "state",
                    "relation",
                    "text",
                    "expected_opinion_version",
                    "expected_opinion_sha256",
                    "finding_refs",
                    "evidence_refs",
                ],
                "additionalProperties": False,
            },
            effect=ToolEffect.LOCAL_COMPUTE,
            cost_model={},
            confidentiality=ToolConfidentiality.CONFIDENTIAL,
            limitations=("Notes are anchored drafts and never create evidence observations.",),
            capability_key="operator.write",
        ),
        adapter,
    )


def _operator_opinion_block(
    value: object, *, allow_implant_materials: bool = False
) -> OpinionBlock:
    if not isinstance(value, Mapping):
        raise ValueError("Opinion block is invalid")
    block_type = OpinionBlockType(str(value["block_type"]))
    if block_type is OpinionBlockType.ANALYST_OBSERVATIONS or (
        block_type is OpinionBlockType.IMPLANT_MATERIALS and not allow_implant_materials
    ):
        raise ValueError("Editorial projection blocks are not direct operator edits")
    return OpinionBlock(
        block_type=block_type,
        text=str(value["text"]),
        finding_refs=tuple(UUID(str(item)) for item in value["finding_refs"]),
        evidence_refs=tuple(UUID(str(item)) for item in value["evidence_refs"]),
        qualification=OpinionClaimQualification(str(value["qualification"])),
        certainty=float(value["certainty"]),
        bridge_authored=value.get("bridge_authored", False),
        bridge_draft_ref=_operator_bridge_draft_ref(value.get("bridge_draft_ref")),
        bridge_review_ref=_operator_bridge_review_ref(value.get("bridge_review_ref")),
    )


def _operator_implant_materials(
    value: object,
) -> tuple[ImplantMaterialEditorialV1, ...] | None:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        raise _OperatorOpinionInputError("invalid_implant_materials", "implant_materials")
    if len(value) > 100:
        raise _OperatorOpinionInputError("invalid_implant_materials", "implant_materials")
    result: list[ImplantMaterialEditorialV1] = []
    for index, item in enumerate(value):
        try:
            validated = ImplantMaterialEdit.model_validate(item)
        except ValidationError as exc:
            errors = exc.errors(include_input=False)
            suffix = ".".join(str(part) for part in errors[0]["loc"]) if errors else ""
            field_path = f"implant_materials[{index}]"
            if suffix:
                field_path = f"{field_path}.{suffix}"
            raise _OperatorOpinionInputError("invalid_implant_materials", field_path) from exc
        result.append(validated.to_domain())
    return tuple(result)


def _operator_bridge_draft_ref(value: object) -> BridgeDraftReferenceV1 | None:
    if value is None:
        return None
    expected_fields = {"invocation_id", "text_sha256"}
    optional_fields = {"source_text_sha256", "source_observation_id"}
    if (
        not isinstance(value, Mapping)
        or not expected_fields.issubset(value)
        or set(value) - (expected_fields | optional_fields)
    ):
        raise ValueError("Bridge draft reference is invalid")
    if (
        not isinstance(value["invocation_id"], str)
        or not isinstance(value["text_sha256"], str)
        or ("source_text_sha256" in value and not isinstance(value["source_text_sha256"], str))
        or (
            "source_observation_id" in value
            and not isinstance(value["source_observation_id"], (str, UUID))
        )
    ):
        raise ValueError("Bridge draft reference is invalid")
    try:
        source_observation_id = (
            UUID(str(value["source_observation_id"]))
            if value.get("source_observation_id") is not None
            else None
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("Bridge source observation identity is invalid") from exc
    return BridgeDraftReferenceV1(
        value["invocation_id"],
        value["text_sha256"],
        value.get("source_text_sha256"),
        source_observation_id,
    )


def _operator_bridge_review_ref(value: object) -> BridgeReviewReferenceV1 | None:
    if value is None:
        return None
    expected = {"invocation_id", "output_sha256", "reviewed_text_sha256"}
    if not isinstance(value, Mapping) or set(value) != expected:
        raise ValueError("Bridge review reference is invalid")
    if any(not isinstance(value[key], str) for key in expected):
        raise ValueError("Bridge review reference is invalid")
    return BridgeReviewReferenceV1(
        value["invocation_id"], value["output_sha256"], value["reviewed_text_sha256"]
    )


def _operator_opinion_failure(code: str) -> ToolResult:
    return ToolResult(
        ToolInvocationStatus.FAILED,
        output={"error_code": code},
        error_code=code,
        message=code,
    )


def _operator_opinion_input_failure(code: str, field_path: str) -> ToolResult:
    return ToolResult(
        ToolInvocationStatus.FAILED,
        output={"error_code": code, "field": field_path},
        error_code=code,
        message=f"{code}: {field_path}",
    )


def _operator_opinion_result(
    opinion: AnalystOpinionV1,
    *,
    message: str,
    additional_observation_refs: tuple[UUID, ...] = (),
) -> ToolResult:
    evidence_refs = tuple(
        dict.fromkeys(ref for block in opinion.blocks for ref in block.evidence_refs)
    )
    evidence_refs = tuple(
        dict.fromkeys(
            (
                *evidence_refs,
                *(ref for note in opinion.observations for ref in note.evidence_refs),
                *additional_observation_refs,
            )
        )
    )
    return ToolResult(
        ToolInvocationStatus.SUCCEEDED,
        observation_refs=evidence_refs,
        output={
            "opinion_id": str(opinion.id),
            "opinion_version": opinion.version,
            "status": opinion.status.value,
            "content_sha256": opinion.content_sha256,
        },
        message=message,
    )


__all__ = [
    "AnalystOpinionDraftView",
    "AnalystOpinionService",
    "ClaimKnowledgeProvider",
    "FindingServiceClaimKnowledgeProvider",
    "OperatorOpinionToolAdapter",
    "OpinionCompositionSelection",
    "OpinionError",
    "OpinionErrorCode",
    "OpinionRevisionEdits",
    "register_operator_opinion_tools",
    "require_bridge_only_provenance",
]
