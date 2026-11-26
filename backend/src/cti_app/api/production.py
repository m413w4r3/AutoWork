from __future__ import annotations

import base64
import binascii
import hashlib
from collections.abc import Sequence
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Annotated, Any, Literal, NoReturn, cast
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Query, Request, status
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    model_validator,
)

from cti_app.application.bridge_identity import bridge_request_fingerprint
from cti_app.application.editorial_enrichment_revision import (
    EditorialEnrichmentRevisionValidationError,
)
from cti_app.application.editorial_legacy_read_only import (
    publication_kind_is_ambiguous,
    publication_read_only_reason,
)
from cti_app.application.editorial_revision_effects import EditorialRevisionEffects
from cti_app.application.editorial_workspace.service import EditorialWorkspaceService
from cti_app.application.identity import IdentityProvider
from cti_app.application.jobs import (
    DuplicateJobError,
    JobCancelledError,
    JobDispatcher,
    JobService,
)
from cti_app.application.persistence import (
    ProductionRoutingDecisionConflictError,
    StaleProductionRoutingGenerationError,
    StaleProductionRunVersionError,
    UnitOfWorkFactory,
)
from cti_app.application.production_artifact_resolver import current_publication_artifact
from cti_app.application.production_artifact_store import ProductionReuseStorageUnavailableError
from cti_app.application.production_editorial_enrichment import (
    EditorialEnrichmentRevisionConflictError,
    ProductionEditorialEnrichmentService,
)
from cti_app.application.production_enrichment_revision import (
    EditorialEnrichmentRevisionResult,
    ProductionEditorialEnrichmentRevisionService,
)
from cti_app.application.production_extraction import ProductionExtractionService
from cti_app.application.production_jobs import (
    PRODUCTION_STAGE_MAX_ATTEMPTS,
    ProductionBatchPausedError,
    ProductionStageChain,
    ProductionStageParameters,
    production_stage_idempotency_key,
    stage_job_kind,
)
from cti_app.application.production_pacing import ProductionPacingPolicy
from cti_app.application.production_read_model import (
    BatchStatusReadService,
    ProductionActivitySnapshot,
    ProductionRunSummary,
    derive_production_activity,
)
from cti_app.application.production_reconciliation import (
    ProductionReconciliationError,
    ProductionReconciliationService,
)
from cti_app.application.production_reconciliation_resolver import (
    ProductionReconciliationResolver,
    ReconciliationOutcome,
)
from cti_app.application.production_recovery import (
    ProductionRecoveryDisposition,
    ProductionRecoveryPolicyV1,
)
from cti_app.application.production_repair_factory import (
    create_production_repair_materialization_service,
)
from cti_app.application.production_repairs import (
    ProductionReferenceRepairError,
    ProductionReferenceRepairService,
    ProductionRepairActionInvalidError,
    ProductionRepairAdjudicationService,
    ProductionRepairAuditReasonRequiredError,
    ProductionRepairDecisionChangedError,
    ProductionRepairDecisionNoopError,
    ProductionRepairIssueNotFoundError,
    ProductionRepairIssueService,
    ProductionRepairMaterializationService,
    ProductionRepairProjectionError,
    ProductionRepairProjectionService,
    ProductionRepairSourceDiagnosticRequiredError,
    ProductionRepairStaleError,
    ProductionRepairStatusError,
    ProductionRepairValueNotVerifiableError,
    repair_issue_execution_state,
)
from cti_app.application.production_resume import (
    plan_production_resume,
)
from cti_app.application.production_review_recovery import ReviewRecoveryConflictError
from cti_app.application.production_routing import (
    ProductionRoutingRedecisionConflictError,
    get_adopted_production_routing_decision,
    redecide_production_routing,
)
from cti_app.application.production_source_additions import (
    SourceAdditionConflictError,
    SourceAdditionError,
    SourceAdditionPromotionBlockedError,
    SourceAdditionService,
)
from cti_app.application.production_stage_status import (
    build_stage_statuses,
    completed_stage_count,
)
from cti_app.application.production_stages import EditorialEnrichmentService, SynthesisService
from cti_app.application.production_state import (
    ProductionStateError,
    ProductionStateImportResult,
    ProductionStateService,
    ProductionStateSnapshotV5,
)
from cti_app.application.production_synthesis import ProductionSynthesisService
from cti_app.application.production_synthesis_revision import (
    ProductionSynthesisRevisionService,
    TargetedSynthesisRevisionValidationError,
    build_targeted_revision_target_catalog,
)
from cti_app.application.publication_text_correction import (
    MAX_PUBLICATION_TEXT_CORRECTION_SPANS,
    MAX_PUBLICATION_TEXT_CORRECTION_TEXT_LENGTH,
    PublicationTextCorrectionCommand,
    PublicationTextCorrectionError,
    PublicationTextCorrectionErrorCode,
    PublicationTextCorrectionService,
)
from cti_app.application.subject_content import analyst_opinion_view, resolve_publication_kind
from cti_app.application.subject_production import (
    EditionProductionBatchNotFoundError,
    EditionProductionBatchOwnershipError,
    ProductionBatchConflictError,
    ProductionBatchService,
    ProductionRunNotFoundError,
    RetryPrerequisiteMissingError,
    StaleEditionProductionBatchError,
    SubjectProductionService,
)
from cti_app.domain.discovery import SourceRole
from cti_app.domain.editions import EditionStatus
from cti_app.domain.entities import Subject
from cti_app.domain.jobs import JobStatus
from cti_app.domain.production import (
    PRODUCTION_RECONCILIATION_ERROR_CODE,
    ProductionArtifactStage,
    ProductionArtifactStatus,
    ProductionBatchCancellationConflictError,
    ProductionBatchPauseConflictError,
    ProductionBatchStatus,
    ProductionReconciliationRequiredError,
    ProductionRepairAction,
    ProductionRepairImpactKind,
    ProductionRepairIssueKind,
    ProductionReuseInvalidation,
    ProductionRun,
    ProductionRunStatus,
    ProductionStage,
    ProductionSubmissionReconciliation,
    SourceAdditionExtractionIntent,
)
from cti_app.domain.production_editorial_enrichment import (
    EditorialEnrichmentElementKind,
    EditorialEnrichmentRevisionAction,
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
    TargetedEditorialRevisionTransportError,
)
from cti_app.domain.production_pipeline import production_artifact_stages
from cti_app.domain.production_references import (
    ProductionEditorialRole,
    ProductionReferenceKind,
    ProductionReferenceTier,
)
from cti_app.domain.production_routing import (
    RoutingHumanWaiverPath,
    RoutingReasonCode,
    RoutingRemainingControlCode,
    RoutingStatus,
    RoutingWaiverUnavailableReason,
)
from cti_app.domain.production_source_additions import (
    SourceAdditionOrigin,
    promotion_plan_to_json,
    source_addition_to_json,
)
from cti_app.domain.publication import is_publication_ioc_artifact_type
from cti_app.domain.publication_document import (
    PublicationDocumentV6,
    parse_publication_document,
    serialize_publication_document,
)
from cti_app.domain.publication_kind import PublicationKind
from cti_app.domain.selection import SubjectDiscoveryOrigin
from cti_app.domain.semantic_annotation import SemanticRole, SemanticTextSpanV1
from cti_app.infrastructure.analytic_chart_renderer import AnalyticChartRenderer
from cti_app.infrastructure.d2_diagram_compiler import D2DiagramCompiler
from cti_app.logging import get_correlation_id

router = APIRouter(prefix="/api", tags=["production"])

# Collection states that count as "available for analysis".
_ARCHIVED_STATES = {"archived", "extracted", "completed"}


class EditorialEnrichmentRevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_artifact_id: UUID
    base_version: int = Field(ge=1)
    base_input_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    base_canonical_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    element_kind: EditorialEnrichmentElementKind
    element_key: str = Field(min_length=1, max_length=128)
    action: EditorialEnrichmentRevisionAction
    instruction: str = Field(min_length=1, max_length=2000)


class PublicationTextCorrectionSpanPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: SemanticRole
    text: StrictStr = Field(
        min_length=1,
        max_length=MAX_PUBLICATION_TEXT_CORRECTION_TEXT_LENGTH,
    )


class PublicationTextCorrectionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    artifact_id: UUID
    artifact_version: int = Field(ge=1)
    artifact_input_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    artifact_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    field_path: StrictStr = Field(min_length=1, max_length=512)
    expected_text: StrictStr = Field(max_length=MAX_PUBLICATION_TEXT_CORRECTION_TEXT_LENGTH)
    replacement_text: StrictStr = Field(max_length=MAX_PUBLICATION_TEXT_CORRECTION_TEXT_LENGTH)
    replacement_spans: list[PublicationTextCorrectionSpanPayload] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_PUBLICATION_TEXT_CORRECTION_SPANS,
    )
    reason: StrictStr = Field(min_length=1, max_length=4000)

    @model_validator(mode="after")
    def _validate_replacement_spans(self) -> PublicationTextCorrectionPayload:
        if self.replacement_spans is None:
            return self
        if "".join(span.text for span in self.replacement_spans) != self.replacement_text:
            raise ValueError("replacement_spans must concatenate to replacement_text")
        return self


class EditorialEnrichmentRevisionResponse(BaseModel):
    outcome: Literal["revised", "needs_new_evidence"]
    request_identity: str
    artifact_id: UUID
    artifact_version: int
    artifact_input_hash: str
    artifact_canonical_sha256: str
    publication_artifact_id: UUID | None
    publication_artifact_version: int | None
    previous_publication_artifact_id: UUID | None
    revision: dict[str, Any]


class StaleEnrichmentRestoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_artifact_id: UUID
    base_version: StrictInt = Field(ge=1)
    base_input_hash: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    base_canonical_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")


class StaleEnrichmentRestorePreviewResponse(BaseModel):
    base_artifact_id: UUID
    base_version: int
    base_input_hash: str
    base_canonical_sha256: str
    restorable_blocks: list[dict[str, Any]]
    non_restorable_blocks: list[dict[str, Any]]


class StaleEnrichmentRestoreResponse(BaseModel):
    artifact_id: UUID
    artifact_version: int
    artifact_input_hash: str
    artifact_canonical_sha256: str
    publication_artifact_id: UUID
    publication_artifact_version: int
    revision: dict[str, Any]
    restored_blocks: list[dict[str, Any]]


_Sha256String = Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{64}$")]


class TargetedEditorialRevisionTargetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: TargetedEditorialRevisionTargetKind
    stable_ids: list[_Sha256String] = Field(default_factory=list)
    parent_id: _Sha256String | None = None
    anchor_id: _Sha256String | None = None
    insert_after: StrictBool = False
    element_kind: EditorialEnrichmentElementKind | None = None
    element_key: StrictStr | None = Field(default=None, max_length=128)
    placement: TargetedEditorialRevisionPlacementRequest | None = None
    # Optional occurrence disambiguator, only meaningful for equal paragraphs
    # in one parent. Omitted by historical clients and persisted targets.
    occurrence_ordinal: StrictInt | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _occurrence_ordinal_on_paragraphs_only(self) -> TargetedEditorialRevisionTargetRequest:
        if self.occurrence_ordinal is not None and self.kind not in {
            TargetedEditorialRevisionTargetKind.LEAD_PARAGRAPH,
            TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH,
        }:
            raise ValueError("occurrence_ordinal is only valid for paragraph targets")
        return self


class TargetedEditorialRevisionPlacementRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: TargetedEditorialRevisionPlacementKind
    section_id: _Sha256String | None = None


class TargetedEditorialRevisionRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_artifact_id: UUID
    base_version: StrictInt = Field(ge=1)
    base_input_hash: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    base_canonical_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    target: TargetedEditorialRevisionTargetRequest
    operation: TargetedEditorialRevisionOperation
    instruction: StrictStr = Field(min_length=1, max_length=2000)
    mode: TargetedEditorialRevisionMode = TargetedEditorialRevisionMode.EXISTING_EVIDENCE_ONLY
    source_addition_request_id: UUID | None = None
    source_additions_hash: _Sha256String | None = None
    before_hash: _Sha256String | None = None


class TargetedEditorialRevisionPreviewResponse(BaseModel):
    base_artifact_id: UUID
    base_version: int
    base_input_hash: str
    base_canonical_sha256: str
    target_path: str
    stages_preserved: list[str]
    stages_invalidated: list[str]
    stages_conditionally_rebased: list[str]
    source_extension: bool
    expected_model_calls: int
    enrichment_rebase: str
    before_hash: str | None = None
    source_additions: list[dict[str, Any]] = Field(default_factory=list)
    source_additions_hash: str | None = None
    source_addition_ready: bool | None = None
    source_addition_blockers: list[dict[str, Any]] = Field(default_factory=list)
    expected_model_calls_by_stage: dict[str, dict[str, int]] | None = None
    stages_rebased: list[str] = Field(default_factory=list)
    historical_artifacts_preserved: bool = True
    refusal: dict[str, Any] | None = None


class SourceAdditionCandidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    production_run_id: UUID
    request_id: UUID
    url: StrictStr
    origin: SourceAdditionOrigin = SourceAdditionOrigin.OPERATOR_URL
    title: StrictStr | None = None
    publisher: StrictStr | None = None
    published_at: date | None = None
    kind: ProductionReferenceKind = ProductionReferenceKind.TECHNICAL_RESOURCE
    tier: ProductionReferenceTier | None = None
    role: SourceRole = SourceRole.UNKNOWN
    editorial_role: ProductionEditorialRole = ProductionEditorialRole.CONTEXT
    extraction_intent: SourceAdditionExtractionIntent = (
        SourceAdditionExtractionIntent.INDICATORS_ONLY
    )


class SourceAdditionSelectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    production_run_id: UUID
    request_id: UUID
    url: StrictStr
    criterion: StrictStr = Field(min_length=1, max_length=1000)
    criterion_version: StrictStr | None = Field(default=None, max_length=120)


class SourceAdditionAcquireRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    production_run_id: UUID
    request_id: UUID
    url: StrictStr
    job_id: UUID | None = None
    manual_content_base64: StrictStr | None = None
    declared_mime_type: StrictStr | None = None
    final_url: StrictStr | None = None


class SourceAdditionBaseArtifactFenceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage: Literal["references", "extraction", "relevance_projection"]
    artifact_id: UUID
    canonical_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class SourceAdditionPromotionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    production_run_id: UUID
    request_id: UUID
    expected_pipeline_generation: StrictInt = Field(ge=0)
    base_artifacts: list[SourceAdditionBaseArtifactFenceRequest] = Field(min_length=3, max_length=3)
    manifest_hash: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def require_all_base_stages_once(self) -> SourceAdditionPromotionRequest:
        if {item.stage for item in self.base_artifacts} != {
            "references",
            "extraction",
            "relevance_projection",
        }:
            raise ValueError("source_addition_base_artifact_fences_incomplete")
        return self


class ProductionRoutingRedecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_routing_decision_id: UUID
    expected_decision_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_pipeline_generation: StrictInt = Field(ge=0)
    expected_run_version: StrictInt = Field(ge=1)


class TargetedEditorialRevisionResponse(BaseModel):
    request_identity: str | None
    artifact_id: UUID | None
    artifact_version: int | None
    artifact_input_hash: str | None
    artifact_canonical_sha256: str | None
    publication_artifact_id: UUID | None
    revision: dict[str, Any] | None
    refusal: dict[str, Any] | None


class TargetedEditorialRevisionLineageResponse(BaseModel):
    artifact_id: str
    production_run_id: str
    revisions: list[dict[str, Any]]
    paragraph_provenance: dict[str, Any]
    element_provenance: dict[str, Any] = Field(default_factory=dict)


class StartEditionProductionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject_ids: list[UUID] = Field(min_length=1)


class RetryProductionStageRequest(BaseModel):
    stage: ProductionStage


class ProductionReuseInvalidationRequest(BaseModel):
    from_stage: ProductionStage


class ReconciliationAdoptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_sha256: str = Field(..., min_length=64, max_length=64, pattern="^[0-9a-f]{64}$")


class ManualReconciliationRequest(ReconciliationAdoptRequest):
    markdown: str = Field(..., min_length=1, max_length=10_000_000)


class ManualReconciliationPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    markdown: str = Field(..., min_length=1, max_length=10_000_000)


class DeclareReconciliationLostRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirm: bool
    reason: str = ""


class RebuildReferencesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resume: bool = False


class SupplementalRepairDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["continue_without_source"]
    observed_artifact_id: UUID
    observed_pipeline_generation: int = Field(ge=0)
    reason: str | None = Field(default=None, max_length=500)


class ProductionRepairDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["include", "exclude", "replace", "continue_without_source"]
    observed_artifact_id: UUID
    observed_pipeline_generation: int = Field(ge=0)
    # Optimistic fence: null for a first decision, the displayed decision id
    # when the analyst revises an existing one.
    expected_effective_decision_id: UUID | None = None
    reason: str | None = Field(default=None, max_length=500)
    replacement_value: str | None = Field(default=None, max_length=10_000_000)
    force_override: bool = False


class ProductionRepairReplacementVerificationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    replacement_value: str = Field(min_length=1, max_length=10_000_000)


class ApplyProductionRepairsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resume: bool = False


class StageStatus(BaseModel):
    status: str  # pending, running, succeeded, needs_review, failed
    version: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    reused: bool = False
    reused_from_artifact_id: UUID | None = None
    reused_from_created_at: str | None = None
    research_date: str | None = None


class ExtractionRejections(BaseModel):
    q2_rejected_rules: list[dict[str, Any]] = Field(default_factory=list)
    q2_rejected_rule_count: int = 0
    q2_rejected_artifact_count: int = 0
    q2_rejected_ioc_count: int = 0
    q2_rejected_other_artifact_count: int = 0
    q2_source_evidence_rejections: list[dict[str, Any]] = Field(default_factory=list)


class ProductionResumePlanView(BaseModel):
    """What resuming a cancelled run would reuse, run, and cost."""

    previous_status: str
    resume_from_stage: ProductionStage
    reused_artifacts: list[str]
    model_calls_expected: int


class ProductionStatus(BaseModel):
    subject_id: str
    edition_id: str
    title: str
    status: str  # queued, running, ready, needs_review, failed, cancelled
    current_stage: str
    progress_current: int
    progress_total: int
    run_id: str
    pipeline_generation: int = 0
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    error_details: dict[str, Any] | None = None
    recovery_disposition: ProductionRecoveryDisposition
    routing: ProductionRoutingView
    extraction_progress: dict[str, Any] | None = None
    extraction_rejections: ExtractionRejections = Field(default_factory=ExtractionRejections)
    reconciliation: ProductionReconciliationView | None = None
    # Set when this run belongs to an edition production batch: such a run is
    # only ever resumed through the batch, never restarted standalone.
    batch_id: str | None = None
    # Present exactly when the run is cancelled: cancellation destroys nothing,
    # so the UI offers a resume rather than a fresh production.
    resume_plan: ProductionResumePlanView | None = None
    # Parser recoveries worth showing to an analyst, never blocking.
    warnings: list[str] = []
    stages: dict[str, StageStatus]


class BatchItemDetail(BaseModel):
    # Lets the UI show "1/23" with names.
    position: int
    subject_id: str
    title: str
    run_id: str
    status: ProductionRunStatus
    current_stage: ProductionStage
    paused: bool = False
    paused_stage: ProductionStage | None = None
    pipeline_generation: int
    auto_recovery_count: int
    error_code: str | None = None
    error_message: str | None = None
    extraction_progress: dict[str, Any] | None = None
    reconciliation: ProductionReconciliationView | None = None
    activity: ProductionActivityView | None = None
    routing: ProductionRoutingView


class ProductionRoutingSourceView(BaseModel):
    source_id: str | None
    source_url: str
    failure_code: str
    tier: str
    criticality: str
    criticality_reason: str
    policy_version: str
    editorial_role: str | None = None
    acquisition_method: str | None = None
    collection_state: str | None = None
    error_code: str | None = None
    repair_key: str | None = None
    observed_artifact_id: UUID | None = None
    observed_pipeline_generation: int | None = None
    expected_effective_decision_id: UUID | None = None
    repair_decision_id: UUID | None = None
    repair_decision_actor_id: str | None = None
    repair_decision_reason: str | None = None
    waiver_unavailable_reason: RoutingWaiverUnavailableReason | None = None
    remaining_control_code: str = RoutingRemainingControlCode.HUMAN_REVIEW_REQUIRED.value
    human_waiver_path: str = RoutingHumanWaiverPath.NOT_CONSUMED_BY_ROUTING.value


ProductionRoutingExtractionState = Literal["verified", "needs_review", "stale", "not_yet"]


class ProductionRoutingView(BaseModel):
    """The current persisted route and its verification inputs for one run."""

    status: Literal["decided", "needs_review", "not_yet"]
    decision_id: UUID | None = None
    decision_hash: str | None = None
    pipeline_generation: int = 0
    run_version: int = 0
    publication_kind: PublicationKind | None
    reason_code: RoutingReasonCode | None
    policy_version: str | None
    confirmed_ioc_count: int | None
    contextual_ioc_count: int | None
    ambiguous_ioc_count: int | None
    extraction_verification_state: ProductionRoutingExtractionState
    sources: list[ProductionRoutingSourceView] = Field(default_factory=list)


class ProductionReconciliationView(BaseModel):
    production_run_id: str
    model_run_id: str
    bridge_response_id: str | None
    bridge_request_id: str | None = Field(
        description="Truncated SHA-256 fingerprint of the internal Bridge request key."
    )
    submission_state: str
    phase: str
    stage: ProductionStage
    pipeline_generation: int
    output_sha256: str | None = None
    provenance: str | None = None
    visible_available: bool
    batch_id: str | None = None


ProductionActivityKind = Literal[
    "model_call",
    "reconciliation_probe",
    "retry_scheduled",
    "waiting_batch",
    "deterministic_stage",
    "idle",
]


class ProductionActivityView(BaseModel):
    kind: ProductionActivityKind
    stage: ProductionStage | None = None
    started_at: str | None = None
    since_seconds: int | None = None
    detail: str | None = None
    attempt: int | None = None


ProductionStatus.model_rebuild()
BatchItemDetail.model_rebuild()


class BatchStatus(BaseModel):
    batch_id: str
    edition_id: str
    status: ProductionBatchStatus
    items: int
    completed: int
    needs_review: int
    failed: int
    cancelled: int = 0
    item_details: list[BatchItemDetail] = []
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    paused_at: str | None = None
    paused_by: str | None = None
    phase: str
    next_dispatch_at: str | None
    reactivated_by_retry: bool = False


class ProductionSubject(BaseModel):
    subject_id: str
    title: str
    tlp: str
    latest_run_id: str | None = None
    latest_run_number: int | None = None
    latest_status: ProductionRunStatus | None = None
    latest_stage: ProductionStage | None = None
    active_run_id: str | None = None
    can_start: bool
    blocking_reason: str | None = None
    activity: ProductionActivityView | None = None
    routing: ProductionRoutingView


class ProductionBoard(BaseModel):
    edition_id: str
    active_batch: BatchStatus | None = None
    subjects: list[ProductionSubject]
    recent_batches: list[BatchStatus]


def _runtime(request: Request) -> tuple[UnitOfWorkFactory, JobService, JobDispatcher]:
    return (
        request.app.state.uow_factory,
        request.app.state.job_service,
        request.app.state.job_dispatcher,
    )


async def _selected_subject(
    request: Request, subject_id: UUID
) -> tuple[Subject, SubjectDiscoveryOrigin]:
    async with request.app.state.uow_factory() as uow:
        subject = await uow.subjects.get(subject_id)
        if subject is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No subject found for {subject_id}",
            )
        origin = await uow.subject_discovery_origins.get_by_subject(subject_id)
        if (
            origin is None
            or origin.subject_id != subject_id
            or origin.edition_id != subject.edition_id
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Subject has no discovery origin",
            )
        return subject, origin


async def _actor_id(request: Request) -> str:
    provider: IdentityProvider = request.app.state.identity_provider
    return (await provider.current()).actor_id


def _production_state_error(exc: ProductionStateError) -> HTTPException:
    code_to_status = {
        "production_state_not_found": status.HTTP_404_NOT_FOUND,
        "production_state_active_run": status.HTTP_409_CONFLICT,
        "production_state_incomplete": status.HTTP_409_CONFLICT,
        "production_state_unverified": status.HTTP_409_CONFLICT,
        "production_state_too_large": status.HTTP_413_CONTENT_TOO_LARGE,
        "production_state_invalid_format": status.HTTP_400_BAD_REQUEST,
        "production_state_version_unsupported": status.HTTP_400_BAD_REQUEST,
        "production_state_invalid": status.HTTP_400_BAD_REQUEST,
        "production_state_checksum_mismatch": status.HTTP_400_BAD_REQUEST,
        "production_state_research_date_required": status.HTTP_400_BAD_REQUEST,
        "production_input_snapshot_missing": status.HTTP_409_CONFLICT,
    }
    return HTTPException(
        status_code=code_to_status[exc.code],
        detail={"code": exc.code, "message": exc.message},
    )


def _production_state_service(request: Request) -> ProductionStateService:
    artifact_store = getattr(request.app.state, "production_artifact_store", None)
    if artifact_store is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "production_state_storage_unavailable",
                "message": "Le stockage des artefacts de production est indisponible.",
            },
        )
    return ProductionStateService(request.app.state.uow_factory, artifact_store)


def _production_enrichment_revision_service(
    request: Request,
) -> ProductionEditorialEnrichmentRevisionService:
    artifact_store = getattr(request.app.state, "production_artifact_store", None)
    render_service = getattr(request.app.state, "publication_render_service", None)
    if artifact_store is None or render_service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "editorial_enrichment_revision_unavailable"},
        )
    from cti_app.config import get_settings

    uow_factory = request.app.state.uow_factory
    revision_effects = EditorialRevisionEffects(
        workspace_service=EditorialWorkspaceService(
            uow_factory=uow_factory,
            artifact_store=artifact_store,
        )
    )
    collection_service = getattr(request.app.state, "collection_service", None)
    enrichment_service = ProductionEditorialEnrichmentService(
        uow_factory=uow_factory,
        artifact_store=artifact_store,
        model_gateway=request.app.state.model_gateway,
        editorial_enrichment_service=EditorialEnrichmentService(uow_factory, artifact_store),
        media_asset_store=getattr(request.app.state, "media_asset_store", None),
        diagram_compiler=D2DiagramCompiler(),
        chart_compiler=AnalyticChartRenderer(),
        source_media_archiver=getattr(collection_service, "source_media_archiver", None),
        resource_search_enabled=get_settings().production_editorial_resource_search_enabled,
    )
    return ProductionEditorialEnrichmentRevisionService(
        enrichment_service=enrichment_service,
        persistence_service=EditorialEnrichmentService(uow_factory, artifact_store),
        publication_render_service=render_service,
        revision_effects=revision_effects,
    )


def _production_source_addition_service(request: Request) -> SourceAdditionService:
    artifact_store = getattr(request.app.state, "production_artifact_store", None)
    collection_service = getattr(request.app.state, "collection_service", None)
    model_gateway = getattr(request.app.state, "model_gateway", None)
    uow_factory = getattr(request.app.state, "uow_factory", None)
    if (
        artifact_store is None
        or collection_service is None
        or model_gateway is None
        or uow_factory is None
    ):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "source_addition_service_unavailable"},
        )
    return SourceAdditionService(
        uow_factory=uow_factory,
        collection_service=collection_service,
        extraction_service=ProductionExtractionService(
            uow_factory=uow_factory,
            model_gateway=model_gateway,
            artifact_store=artifact_store,
        ),
        artifact_store=artifact_store,
    )


def _production_synthesis_revision_service(
    request: Request,
) -> ProductionSynthesisRevisionService:
    artifact_store = getattr(request.app.state, "production_artifact_store", None)
    render_service = getattr(request.app.state, "publication_render_service", None)
    model_gateway = getattr(request.app.state, "model_gateway", None)
    if artifact_store is None or render_service is None or model_gateway is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "targeted_synthesis_revision_unavailable"},
        )
    from cti_app.config import get_settings

    uow_factory = request.app.state.uow_factory
    revision_effects = EditorialRevisionEffects(
        workspace_service=EditorialWorkspaceService(
            uow_factory=uow_factory,
            artifact_store=artifact_store,
        )
    )
    synthesis_persistence = SynthesisService(uow_factory, artifact_store)
    synthesis_service = ProductionSynthesisService(
        uow_factory=uow_factory,
        artifact_store=artifact_store,
        model_gateway=model_gateway,
        synthesis_service=synthesis_persistence,
    )
    source_addition_service = (
        _production_source_addition_service(request)
        if getattr(request.app.state, "collection_service", None) is not None
        else None
    )
    return ProductionSynthesisRevisionService(
        synthesis_service=synthesis_service,
        synthesis_persistence=synthesis_persistence,
        enrichment_persistence=EditorialEnrichmentService(uow_factory, artifact_store),
        publication_render_service=render_service,
        enrichment_revision_service=_production_enrichment_revision_service(request),
        source_addition_service=source_addition_service,
        revision_effects=revision_effects,
        resource_search_enabled=get_settings().production_editorial_resource_search_enabled,
    )


def _production_reconciliation_service(request: Request) -> ProductionReconciliationService:
    return ProductionReconciliationService(
        request.app.state.uow_factory,
        request.app.state.model_gateway,
        request.app.state.job_service,
        request.app.state.job_dispatcher,
        getattr(request.app.state, "bridge_capabilities_provider", None),
    )


def _production_reconciliation_resolver(request: Request) -> ProductionReconciliationResolver:
    return ProductionReconciliationResolver(
        request.app.state.uow_factory,
        transport=getattr(request.app.state, "bridge_capabilities_provider", None),
        model_gateway=getattr(request.app.state, "model_gateway", None),
        diagnostics=getattr(request.app.state, "production_diagnostics", None),
    )


def _production_repair_issue_service(request: Request) -> ProductionRepairIssueService:
    service = getattr(request.app.state, "production_repair_issue_service", None)
    if service is None:
        service = ProductionRepairIssueService(
            request.app.state.uow_factory,
            getattr(request.app.state, "production_artifact_store", None),
            getattr(request.app.state, "production_repair_payload_resolver", None),
        )
    return service


def _production_reference_repair_service(
    request: Request,
) -> ProductionReferenceRepairService:
    service = getattr(request.app.state, "production_reference_repair_service", None)
    if service is None:
        service = ProductionReferenceRepairService(
            request.app.state.uow_factory,
            getattr(request.app.state, "production_artifact_store", None),
        )
    return service


def _production_repair_adjudication_service(
    request: Request,
) -> ProductionRepairAdjudicationService:
    service = getattr(request.app.state, "production_repair_adjudication_service", None)
    if service is None:
        service = ProductionRepairAdjudicationService(
            request.app.state.uow_factory,
            _production_repair_issue_service(request),
            getattr(request.app.state, "production_repair_decision_service", None),
            getattr(request.app.state, "production_artifact_store", None),
        )
    return cast(ProductionRepairAdjudicationService, service)


def _production_repair_projection_service(
    request: Request,
) -> ProductionRepairProjectionService:
    service = getattr(request.app.state, "production_repair_projection_service", None)
    if service is None:
        service = ProductionRepairProjectionService(
            request.app.state.uow_factory,
            getattr(request.app.state, "production_artifact_store", None),
            payload_resolver=getattr(request.app.state, "production_repair_payload_resolver", None),
        )
    return service


def _production_repair_materialization_service(
    request: Request,
) -> ProductionRepairMaterializationService:
    service = getattr(request.app.state, "production_repair_materialization_service", None)
    if service is None:
        artifact_store = getattr(request.app.state, "production_artifact_store", None)
        service = create_production_repair_materialization_service(
            request.app.state.uow_factory,
            artifact_store=artifact_store,
            projection_service=_production_repair_projection_service(request),
            checkpoint_service=getattr(request.app.state, "production_checkpoint", None),
            diagnostics=getattr(request.app.state, "production_diagnostics", None),
        )
    return cast(ProductionRepairMaterializationService, service)


def _repair_decision_view(decision: Any | None) -> dict[str, Any] | None:
    if decision is None:
        return None
    return {
        "id": str(decision.id),
        "action": decision.action.value,
        "actor_id": decision.actor_id,
        "reason": decision.reason,
        "source_criticality": (
            decision.source_criticality.value if decision.source_criticality is not None else None
        ),
        "criticality_reason": (
            decision.criticality_reason.value if decision.criticality_reason is not None else None
        ),
        "failure_code": decision.failure_code,
        "criticality_policy_version": decision.criticality_policy_version,
        "created_at": decision.created_at.isoformat(),
        "observed_artifact_id": str(decision.observed_artifact_id),
        "observed_pipeline_generation": decision.observed_pipeline_generation,
        "correction_id": str(decision.correction_id) if decision.correction_id else None,
    }


def _supplemental_repair_issue_view(issue: Any) -> dict[str, Any]:
    execution = repair_issue_execution_state(issue)
    return {
        "repair_key": issue.repair_key,
        "kind": issue.kind.value,
        "source_id": issue.source_id,
        "source_title": issue.source_title,
        "source_url": issue.source_url,
        "publisher": issue.publisher,
        "collection_id": (str(issue.collection_id) if issue.collection_id is not None else None),
        "collection_state": issue.collection_state,
        "repair_state": getattr(
            getattr(issue, "repair_state", None), "value", getattr(issue, "repair_state", None)
        ),
        "rebuild_required": bool(getattr(issue, "rebuild_required", False)),
        "error_reason": issue.error_reason,
        "attempt_count": issue.attempt_count,
        "production_run_id": str(issue.production_run_id),
        "observed_artifact_id": str(issue.observed_artifact_id),
        "observed_artifact_version": issue.observed_artifact_version,
        "observed_pipeline_generation": issue.observed_pipeline_generation,
        "effective_decision": _repair_decision_view(issue.effective_decision),
        "recommended_action": issue.recommended_action,
        "source_criticality": issue.source_criticality.value,
        "criticality_reason": issue.criticality_reason.value,
        "failure_code": issue.failure_code,
        "criticality_policy_version": issue.criticality_policy_version,
        "resolved": execution.resolved,
        "blocking": execution.blocking,
        "application_state": execution.application_state.value,
    }


def _source_extraction_failure_issue_view(issue: Any) -> dict[str, Any]:
    execution = repair_issue_execution_state(issue)
    return {
        "repair_key": issue.repair_key,
        "kind": issue.kind.value,
        "source_id": issue.source_id,
        "source_title": issue.source_title,
        "source_url": issue.source_url,
        "publisher": issue.publisher,
        "collection_id": str(issue.collection_id) if issue.collection_id is not None else None,
        "content_replaceable": bool(issue.content_replaceable),
        "failure_code": issue.failure_code,
        "extraction_warnings": list(issue.extraction_warnings),
        "source_criticality": issue.source_criticality.value,
        "criticality_reason": issue.criticality_reason.value,
        "criticality_policy_version": issue.criticality_policy_version,
        "production_run_id": str(issue.production_run_id),
        "observed_artifact_id": str(issue.observed_artifact_id),
        "observed_artifact_version": issue.observed_artifact_version,
        "observed_pipeline_generation": issue.observed_pipeline_generation,
        "effective_decision": _repair_decision_view(issue.effective_decision),
        "resolved": execution.resolved,
        "blocking": execution.blocking,
        "application_state": execution.application_state.value,
        "recommended_stage": execution.recommended_stage,
        "recommended_action": (
            "review_source_loss" if execution.blocking else "continue_without_source"
        ),
    }


def _repair_issue_view(issue: Any) -> dict[str, Any]:
    return {
        "repair_key": issue.repair_key,
        "kind": issue.kind.value,
        "artifact_type": issue.artifact_type,
        "source_id": issue.source_id,
        "source_title": issue.source_title,
        "is_publication_ioc": issue.is_publication_ioc,
        "source_url": issue.source_url,
        "reason_code": issue.reason_code,
        "value_sha256": issue.value_sha256,
        "preview": issue.preview,
        "payload_available": issue.payload_available,
        "payload_origin": issue.payload_origin.value,
        "legacy_evidence": issue.legacy_evidence,
        "production_run_id": str(issue.production_run_id),
        "observed_artifact_id": str(issue.observed_artifact_id),
        "observed_artifact_version": issue.observed_artifact_version,
        "observed_pipeline_generation": issue.observed_pipeline_generation,
        "model_run_id": issue.model_run_id,
        "batch_id": issue.batch_id,
        "effective_decision": _repair_decision_view(issue.effective_decision),
    }


def _repair_cursor(offset: int) -> str:
    raw = str(offset).encode("ascii")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _repair_cursor_offset(cursor: str | None) -> int:
    if not cursor:
        return 0
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        offset = int(base64.urlsafe_b64decode(padded.encode("ascii")).decode("ascii"))
    except (ValueError, UnicodeError, binascii.Error) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "invalid_repair_cursor"},
        ) from exc
    if offset < 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "invalid_repair_cursor"},
        )
    return offset


async def _ensure_reconciliation_required(request: Request, run_id: UUID) -> None:
    async with request.app.state.uow_factory() as uow:
        run = await uow.production_runs.get(run_id)
    if run is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "production_run_not_found",
                "message": "Le run de production est introuvable.",
            },
        )
    if not run.requires_reconciliation:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "production_reconciliation_not_required",
                "message": "Ce run n'attend pas de réconciliation.",
            },
        )


async def _probe_production_reconciliation(
    request: Request, run_id: UUID
) -> tuple[ProductionReconciliationResolver, dict[str, object]]:
    await _ensure_reconciliation_required(request, run_id)
    resolver = _production_reconciliation_resolver(request)
    outcome = await resolver.resolve(run_id)
    result: dict[str, object] = {
        "outcome": outcome.value,
        "bridge_status": getattr(resolver, "_last_bridge_status", None),
    }
    if outcome is ReconciliationOutcome.RESUMED:
        # The resolver reopened the run; nothing else will dispatch its stage.
        try:
            job_id = await _production_reconciliation_service(
                request
            ).schedule_resume_after_automatic_adoption(run_id)
        except ProductionReconciliationError as exc:
            raise _reconciliation_error(exc) from exc
        if job_id is not None:
            result["job_id"] = str(job_id)
    return resolver, result


def _reconciliation_error(exc: ProductionReconciliationError) -> HTTPException:
    not_found = {
        "production_run_not_found",
        "production_reconciliation_model_run_missing",
        "production_reconciliation_batch_missing",
    }
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND
        if exc.code in not_found
        else status.HTTP_409_CONFLICT,
        detail={"code": exc.code, "message": exc.message},
    )


def _production_pacing(request: Request) -> ProductionPacingPolicy:
    return getattr(request.app.state, "production_pacing", ProductionPacingPolicy.zero())


def _collect_warnings(artifacts: Sequence[Any]) -> list[str]:
    """Parser warnings recorded by each stage, in stage order."""
    out: list[str] = []
    for artifact in artifacts:
        for warning in artifact.metadata.get("warnings", []):
            if warning not in out:
                out.append(str(warning))
    return out


def _rejection_entries(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [cast(dict[str, Any], entry) for entry in value if isinstance(entry, dict)]


def _extraction_rejections(artifact: Any | None) -> ExtractionRejections:
    if artifact is None:
        return ExtractionRejections()

    metadata = getattr(artifact, "metadata", {})
    verification = (
        metadata.get("deterministic_verification", {}) if isinstance(metadata, dict) else {}
    )
    if not isinstance(verification, dict):
        return ExtractionRejections()

    rejections = _rejection_entries(verification.get("q2_source_evidence_rejections"))
    rules = _rejection_entries(verification.get("q2_rejected_rules"))
    if not rules:
        rules = [entry for entry in rejections if entry.get("proposal_kind") == "rule"]

    rule_count = verification.get("q2_rejected_rule_count")
    if not isinstance(rule_count, int):
        rule_count = len(rules)
    artifact_count = verification.get("q2_rejected_artifact_count")
    if not isinstance(artifact_count, int):
        artifact_count = len(rejections) - len(rules)
    ioc_count = verification.get("q2_rejected_ioc_count")
    if not isinstance(ioc_count, int):
        ioc_count = sum(
            is_publication_ioc_artifact_type(entry.get("artifact_type"))
            for entry in rejections
            if entry.get("proposal_kind") == "artifact"
        )
    other_artifact_count = verification.get("q2_rejected_other_artifact_count")
    if not isinstance(other_artifact_count, int):
        other_artifact_count = max(0, artifact_count - ioc_count)

    return ExtractionRejections(
        q2_rejected_rules=rules,
        q2_rejected_rule_count=rule_count,
        q2_rejected_artifact_count=artifact_count,
        q2_rejected_ioc_count=ioc_count,
        q2_rejected_other_artifact_count=other_artifact_count,
        q2_source_evidence_rejections=rejections[:200],
    )


def _run_view(run: ProductionRun, edition_id: UUID, *, job_id: UUID | None) -> dict[str, Any]:
    return {
        "run_id": str(run.id),
        "subject_id": str(run.subject_id),
        "edition_id": str(edition_id),
        "status": run.status.value,
        "stage": run.current_stage.value,
        "job_id": str(job_id) if job_id else None,
        "created_at": run.created_at.isoformat(),
        "error_code": run.error_code,
        "error_message": run.error_message,
        "error_details": run.error_details,
    }


def _not_yet_production_routing_view(
    extraction_state: ProductionRoutingExtractionState = "not_yet",
    *,
    pipeline_generation: int = 0,
    run_version: int = 0,
) -> ProductionRoutingView:
    return ProductionRoutingView(
        status="not_yet",
        pipeline_generation=pipeline_generation,
        run_version=run_version,
        publication_kind=None,
        reason_code=None,
        policy_version=None,
        confirmed_ioc_count=None,
        contextual_ioc_count=None,
        ambiguous_ioc_count=None,
        extraction_verification_state=extraction_state,
    )


def _enum_value(value: StrEnum | None) -> str | None:
    return None if value is None else value.value


def _safe_routing_source_url(source_url: str) -> str:
    parsed = urlsplit(source_url)
    # Diagnostic URLs may carry credentials or signed query parameters. The
    # cockpit needs the source location, not access material or fragments.
    public_netloc = parsed.netloc.rsplit("@", 1)[-1]
    return urlunsplit(parsed._replace(netloc=public_netloc, query="", fragment=""))


async def _production_routing_view(uow: Any, run: ProductionRun) -> ProductionRoutingView:
    """Project only the routing decision currently adopted by this run."""
    extraction_artifact = await uow.production_artifacts.get_current(
        run.id, ProductionArtifactStage.EXTRACTION.value
    )
    if extraction_artifact is None:
        extraction_state: ProductionRoutingExtractionState = "not_yet"
    elif extraction_artifact.status is ProductionArtifactStatus.VERIFIED:
        extraction_state = "verified"
    elif extraction_artifact.status is ProductionArtifactStatus.NEEDS_REVIEW:
        extraction_state = "needs_review"
    else:
        extraction_state = "stale"

    decision = None
    if run.routing_decision_id is not None:
        repository = getattr(uow, "production_routing_decisions", None)
        get_decision = getattr(repository, "get", None)
        if callable(get_decision):
            decision = await get_decision(run.routing_decision_id)

    if decision is None:
        return _not_yet_production_routing_view(
            extraction_state,
            pipeline_generation=run.pipeline_generation,
            run_version=run.version,
        )

    return ProductionRoutingView(
        status=("decided" if decision.status is RoutingStatus.DECIDED else "needs_review"),
        decision_id=getattr(decision, "decision_id", None),
        decision_hash=getattr(decision, "decision_hash", None),
        pipeline_generation=getattr(decision, "pipeline_generation", run.pipeline_generation),
        run_version=run.version,
        publication_kind=decision.publication_kind,
        reason_code=decision.reason_code,
        policy_version=decision.policy_version,
        confirmed_ioc_count=decision.confirmed_ioc_count,
        contextual_ioc_count=decision.contextual_ioc_count,
        ambiguous_ioc_count=decision.ambiguous_ioc_count,
        extraction_verification_state=extraction_state,
        sources=[
            ProductionRoutingSourceView(
                source_id=diagnostic.source_id,
                source_url=_safe_routing_source_url(diagnostic.source_url),
                failure_code=diagnostic.failure_code,
                tier=diagnostic.tier,
                criticality=diagnostic.criticality.value,
                criticality_reason=diagnostic.criticality_reason,
                policy_version=diagnostic.policy_version,
                editorial_role=_enum_value(diagnostic.editorial_role),
                acquisition_method=_enum_value(diagnostic.acquisition_method),
                collection_state=_enum_value(diagnostic.omission_collection_state),
                error_code=diagnostic.omission_error_code,
                repair_key=getattr(diagnostic, "repair_key", None),
                observed_artifact_id=getattr(diagnostic, "observed_artifact_id", None),
                observed_pipeline_generation=getattr(
                    diagnostic, "observed_pipeline_generation", None
                ),
                expected_effective_decision_id=getattr(
                    diagnostic, "expected_effective_decision_id", None
                ),
                repair_decision_id=getattr(diagnostic, "repair_decision_id", None),
                repair_decision_actor_id=getattr(diagnostic, "repair_decision_actor_id", None),
                repair_decision_reason=getattr(diagnostic, "repair_decision_reason", None),
                waiver_unavailable_reason=getattr(
                    diagnostic,
                    "waiver_unavailable_reason",
                    (
                        RoutingWaiverUnavailableReason.NO_CURRENT_REPAIR_ISSUE
                        if getattr(diagnostic.criticality, "value", None) == "critical"
                        else None
                    ),
                ),
                remaining_control_code=diagnostic.remaining_control_code.value,
                human_waiver_path=diagnostic.human_waiver_path.value,
            )
            for diagnostic in decision.critical_source_diagnostics
        ],
    )


def reconciliation_view(
    run_id: UUID,
    reconciliation: ProductionSubmissionReconciliation | None,
    *,
    pipeline_generation: int,
    batch_id: UUID | None = None,
) -> ProductionReconciliationView | None:
    if reconciliation is None:
        return None
    return ProductionReconciliationView(
        production_run_id=str(run_id),
        model_run_id=str(reconciliation.model_run_id),
        bridge_response_id=reconciliation.bridge_response_id,
        bridge_request_id=(
            bridge_request_fingerprint(reconciliation.bridge_request_id)
            if reconciliation.bridge_request_id
            else None
        ),
        submission_state=reconciliation.submission_state.value,
        phase=reconciliation.phase,
        stage=reconciliation.stage,
        pipeline_generation=pipeline_generation,
        output_sha256=reconciliation.output_sha256,
        provenance=reconciliation.provenance,
        visible_available=reconciliation.bridge_response_id is not None,
        batch_id=str(batch_id) if batch_id else None,
    )


async def _batch_status_view(
    uow: Any,
    batch: Any,
    *,
    activity_by_subject: dict[UUID, ProductionActivityView] | None = None,
) -> BatchStatus:
    """Build a batch response from the UI-optimized read model."""
    items = await BatchStatusReadService(uow.batch_status_read_model).list_items(batch.id)
    completed = needs_review = failed = cancelled = 0
    details: list[BatchItemDetail] = []
    for item in items:
        if item.status is ProductionRunStatus.READY:
            completed += 1
        elif item.status is ProductionRunStatus.NEEDS_REVIEW:
            needs_review += 1
        elif item.status is ProductionRunStatus.FAILED:
            failed += 1
        elif item.status is ProductionRunStatus.CANCELLED:
            cancelled += 1

        details.append(
            BatchItemDetail(
                position=item.position,
                subject_id=str(item.subject_id),
                title=item.title,
                run_id=str(item.run_id),
                status=item.status,
                current_stage=item.current_stage,
                paused=(
                    batch.status is ProductionBatchStatus.PAUSED
                    and item.status in {ProductionRunStatus.QUEUED, ProductionRunStatus.RUNNING}
                ),
                paused_stage=(
                    item.current_stage
                    if batch.status is ProductionBatchStatus.PAUSED
                    and item.status is ProductionRunStatus.RUNNING
                    else None
                ),
                pipeline_generation=item.pipeline_generation,
                auto_recovery_count=item.auto_recovery_count,
                error_code=item.error_code,
                error_message=item.error_message,
                extraction_progress=item.extraction_progress,
                reconciliation=(
                    reconciliation_view(
                        item.run_id,
                        item.reconciliation
                        if item.status is ProductionRunStatus.NEEDS_REVIEW
                        and item.error_code == PRODUCTION_RECONCILIATION_ERROR_CODE
                        else None,
                        pipeline_generation=item.pipeline_generation,
                        batch_id=batch.id,
                    )
                ),
                activity=(activity_by_subject or {}).get(item.subject_id),
                routing=(
                    await _production_routing_view(uow, run)
                    if (run := await uow.production_runs.get(item.run_id)) is not None
                    else _not_yet_production_routing_view()
                ),
            )
        )
    reactivated_by_retry = (
        batch.status is ProductionBatchStatus.RUNNING
        and batch.phase.value == "review"
        and any(
            item.status in {ProductionRunStatus.QUEUED, ProductionRunStatus.RUNNING}
            and item.pipeline_generation > 0
            and item.auto_recovery_count == 0
            for item in items
        )
    )
    return BatchStatus(
        batch_id=str(batch.id),
        edition_id=str(batch.edition_id),
        status=batch.status,
        items=len(details),
        completed=completed,
        needs_review=needs_review,
        failed=failed,
        cancelled=cancelled,
        item_details=details,
        created_at=batch.created_at.isoformat(),
        started_at=batch.started_at.isoformat() if batch.started_at else None,
        finished_at=batch.finished_at.isoformat() if batch.finished_at else None,
        paused_at=batch.paused_at.isoformat() if batch.paused_at else None,
        paused_by=batch.paused_by,
        phase=batch.phase.value,
        next_dispatch_at=(batch.next_dispatch_at.isoformat() if batch.next_dispatch_at else None),
        reactivated_by_retry=reactivated_by_retry,
    )


async def _production_activity_for_runs(
    uow: Any, runs: Sequence[ProductionRun]
) -> dict[UUID, ProductionActivityView]:
    """Fetch one activity projection for the latest runs in this edition."""
    if not runs:
        return {}
    repository = getattr(uow, "batch_status_read_model", None)
    list_activity = getattr(repository, "list_activity_for_runs", None)
    snapshots: Sequence[ProductionActivitySnapshot] = (
        await list_activity([run.id for run in runs]) if callable(list_activity) else ()
    )
    snapshots_by_run = {snapshot.run_id: snapshot for snapshot in snapshots}
    now = datetime.now(UTC)
    activities: dict[UUID, ProductionActivityView] = {}
    for run in runs:
        snapshot = snapshots_by_run.get(run.id) or ProductionActivitySnapshot(
            subject_id=run.subject_id,
            run_id=run.id,
            stage=run.current_stage,
            run_status=run.status,
        )
        derived = derive_production_activity(snapshot, now=now)
        activities[run.subject_id] = ProductionActivityView(
            kind=derived.kind,
            stage=derived.stage,
            started_at=derived.started_at.isoformat() if derived.started_at else None,
            since_seconds=derived.since_seconds,
            detail=derived.detail,
            attempt=derived.attempt,
        )
    return activities


async def ensure_initial_dispatch(
    request: Request,
    batch_id: UUID,
    *,
    actor_id: str,
) -> UUID | None:
    """Repair the first SOURCES dispatch after a committed batch creation."""
    uow_factory, jobs, dispatcher = _runtime(request)
    service = ProductionBatchService(uow_factory, _production_pacing(request))
    started = await service.start_next(batch_id)
    if started is None:
        async with uow_factory() as uow:
            batch = await uow.edition_production_batches.get(batch_id)
            if batch is None or batch.status not in {
                ProductionBatchStatus.QUEUED,
                ProductionBatchStatus.RUNNING,
            }:
                return None
            items = await uow.edition_production_batch_items.list_for_batch(batch_id)
            started = None
            for item in items:
                candidate = await uow.production_runs.get(item.production_run_id)
                if candidate is not None and candidate.status is ProductionRunStatus.RUNNING:
                    started = candidate
                    break
    if started is None or not await _production_run_can_dispatch(
        uow_factory, started.id, batch_id=batch_id
    ):
        return None

    parameters = ProductionStageParameters(
        run_id=started.id,
        expected_stage=ProductionStage.SOURCES.value,
        pipeline_generation=started.pipeline_generation,
    )
    try:
        job = await jobs.submit(
            kind="production.subject.sources",
            aggregate_type="subject",
            aggregate_id=started.subject_id,
            idempotency_key=production_stage_idempotency_key(started, ProductionStage.SOURCES),
            correlation_id=get_correlation_id(),
            input_parameters=parameters.model_dump(mode="json"),
            max_attempts=PRODUCTION_STAGE_MAX_ATTEMPTS,
            actor_id=actor_id,
        )
    except DuplicateJobError as exc:
        job = await jobs.get(exc.existing_job_id)
    if job.status is JobStatus.QUEUED:
        await dispatcher.dispatch(job.id)
    return job.id


async def _start_production_run(
    uow_factory: UnitOfWorkFactory,
    jobs: JobService,
    dispatcher: JobDispatcher,
    *,
    run: ProductionRun,
    actor_id: str,
) -> tuple[ProductionRun, UUID | None]:
    """Start one queued run and submit exactly its SOURCES job."""
    service = SubjectProductionService(uow_factory)
    if run.status is ProductionRunStatus.RUNNING:
        return run, None
    if run.status is not ProductionRunStatus.QUEUED:
        return run, None

    # start_run persists and returns the RUNNING run; keep that object, not
    # the stale QUEUED one returned by create_run.
    run = await service.start_run(run.id)

    # This is the final standalone dispatch fence.  Keep the Edition row lock
    # until the job has been handed to the dispatcher: an archive that wins
    # first is rejected here, while an archive racing behind this fence waits.
    async with uow_factory() as uow:
        edition = await uow.editions.get_for_update(run.edition_id)
        if edition is None:
            raise ValueError("edition_not_found")
        if edition.state is EditionStatus.ARCHIVED:
            raise ValueError("production_edition_archived")

        latest = await uow.production_runs.get_for_update(run.id)
        if latest is None:
            return run, None
        if latest.edition_id != edition.id:
            raise ValueError("production_run_edition_changed")
        if latest.status is not ProductionRunStatus.RUNNING:
            await uow.commit()
            return latest, None

        # The idempotency key makes a concurrent duplicate POST reuse this job.
        parameters = ProductionStageParameters(
            run_id=latest.id,
            expected_stage=ProductionStage.SOURCES.value,
            pipeline_generation=latest.pipeline_generation,
        )
        try:
            job = await jobs.submit(
                kind="production.subject.sources",
                aggregate_type="subject",
                aggregate_id=latest.subject_id,
                idempotency_key=production_stage_idempotency_key(latest, ProductionStage.SOURCES),
                correlation_id=get_correlation_id(),
                input_parameters=parameters.model_dump(mode="json"),
                max_attempts=PRODUCTION_STAGE_MAX_ATTEMPTS,
                actor_id=actor_id,
            )
        except DuplicateJobError as exc:
            await uow.commit()
            return latest, exc.existing_job_id
        await dispatcher.dispatch(job.id)
        await uow.commit()
        return latest, job.id


async def _production_run_can_dispatch(
    uow_factory: UnitOfWorkFactory,
    run_id: UUID,
    *,
    batch_id: UUID | None = None,
) -> bool:
    """Re-read the exact run (and batch, when applicable) before dispatch."""
    async with uow_factory() as uow:
        run = await uow.production_runs.get(run_id)
        if run is None or run.status is not ProductionRunStatus.RUNNING:
            return False
        edition = await uow.editions.get(run.edition_id)
        if edition is None or edition.state is EditionStatus.ARCHIVED:
            return False
        if batch_id is None:
            return True
        batch = await uow.edition_production_batches.get(batch_id)
        return batch is not None and batch.status in {
            ProductionBatchStatus.QUEUED,
            ProductionBatchStatus.RUNNING,
        }


async def _production_batch_is_paused(
    uow_factory: UnitOfWorkFactory,
    batch_id: UUID,
) -> bool:
    async with uow_factory() as uow:
        batch = await uow.edition_production_batches.get(batch_id)
        return batch is not None and batch.status is ProductionBatchStatus.PAUSED


async def _batch_diagnostics_identity(
    uow_factory: UnitOfWorkFactory,
    batch_id: UUID,
) -> tuple[UUID, UUID | None]:
    async with uow_factory() as uow:
        items = await uow.edition_production_batch_items.list_for_batch(batch_id)
        if items:
            return items[0].production_run_id, items[0].subject_id
    return batch_id, None


async def _dispatch_handed_off_production_run(
    request: Request,
    started: ProductionRun,
    batch_id: UUID,
    *,
    actor_id: str,
) -> None:
    """Submit a hand-off stage only after revalidating the exact run/batch."""
    uow_factory, jobs, dispatcher = _runtime(request)
    async with uow_factory() as uow:
        latest = await uow.production_runs.get(started.id)
    if latest is None or latest.status is ProductionRunStatus.CANCELLED:
        return
    if not await _production_run_can_dispatch(uow_factory, latest.id, batch_id=batch_id):
        return

    pacing = _production_pacing(request)
    batch_service = ProductionBatchService(uow_factory, pacing)
    delay_ms = await batch_service.next_dispatch_delay_ms(batch_id)
    if latest.current_stage in {
        ProductionStage.REFERENCES,
        ProductionStage.SYNTHESIS,
    }:
        delay_ms += pacing.model_delay_ms(latest.current_stage)

    chain = ProductionStageChain(pacing)
    chain.bind(jobs, dispatcher)
    try:

        async def before_dispatch() -> bool:
            return await _production_run_can_dispatch(uow_factory, latest.id, batch_id=batch_id)

        async def pause_check() -> bool:
            return await _production_batch_is_paused(uow_factory, batch_id)

        if (
            latest.status is ProductionRunStatus.RUNNING
            and latest.error_code is None
            and latest.reconciliation is not None
            and latest.reconciliation.output_sha256 is not None
        ):
            await chain.submit_reconciliation_resume(
                run=latest,
                correlation_id=get_correlation_id(),
                actor_id=actor_id,
                delay_ms=delay_ms,
                before_dispatch=before_dispatch,
                pause_check=pause_check,
            )
        else:
            await chain.submit(
                run=latest,
                stage=latest.current_stage,
                correlation_id=get_correlation_id(),
                actor_id=actor_id,
                delay_ms=delay_ms,
                before_dispatch=before_dispatch,
                pause_check=pause_check,
            )
    except (DuplicateJobError, JobCancelledError, ProductionBatchPausedError):
        # Another worker may have completed this hand-off, or cancellation may
        # have won the final fence.  Both outcomes are already persisted.
        return


async def _dispatch_resumed_batch(
    request: Request,
    batch_id: UUID,
    *,
    actor_id: str,
) -> None:
    """Resume the exact active stage or the first queued item in editorial order."""
    uow_factory, jobs, dispatcher = _runtime(request)
    async with uow_factory() as uow:
        batch = await uow.edition_production_batches.get(batch_id)
        items = await uow.edition_production_batch_items.list_for_batch(batch_id)
    if batch is None or batch.status not in {
        ProductionBatchStatus.QUEUED,
        ProductionBatchStatus.RUNNING,
    }:
        return
    if not items:
        return

    service = ProductionBatchService(uow_factory, _production_pacing(request))
    # This transaction serializes resumed dispatch with the batch pause guard.
    started = await service.on_subject_terminal(
        batch_id,
        items[0].production_run_id,
        actor_id=actor_id,
        correlation_id=get_correlation_id(),
    )
    if started is not None:
        await _dispatch_handed_off_production_run(
            request,
            started,
            batch_id,
            actor_id=actor_id,
        )

    async with uow_factory() as uow:
        latest_batch = await uow.edition_production_batches.get(batch_id)
    if latest_batch is None or latest_batch.status not in {
        ProductionBatchStatus.QUEUED,
        ProductionBatchStatus.RUNNING,
    }:
        return

    # Resume any already-persisted auxiliary or stage jobs for members of this
    # batch. Their idempotency keys and run/stage checks reject stale work.
    list_for_aggregate = getattr(jobs, "list_for_aggregate", None)
    if list_for_aggregate is None:
        return
    for item in items:
        async with uow_factory() as uow:
            run = await uow.production_runs.get(item.production_run_id)
        if run is None:
            continue
        for job in await list_for_aggregate("subject", run.subject_id):
            if job.input_parameters.get("run_id") != str(run.id):
                continue
            if job.status is JobStatus.WAITING_HUMAN:
                resume_waiting_human = getattr(jobs, "resume_waiting_human", None)
                if resume_waiting_human is not None:
                    job = await resume_waiting_human(job.id, actor_id=actor_id)
            if job.status is JobStatus.QUEUED:
                await dispatcher.dispatch(job.id)


# A refused retry is an operational instruction, not a stack trace.  The code
# stays the machine identity the frontend switches on; the message is what the
# Review console renders when it has nothing better to say.
_RETRY_CONFLICT_MESSAGES: dict[str, str] = {
    "production_run_cancelled": (
        "Cette production a été arrêtée. Utilisez « Reprendre la production »."
    ),
    "retry_not_allowed_while_running": (
        "Une tentative est déjà en cours pour cet article. Attendez qu'elle se termine."
    ),
    "retry_stage_not_in_pipeline": "Cette étape ne fait pas partie du pipeline de production.",
    "production_edition_archived": (
        "L'édition est archivée : plus aucune production ne peut être modifiée."
    ),
    "edition_not_found": "L'édition de cet article est introuvable.",
    "production_run_edition_changed": (
        "Cet article a changé d'édition depuis l'ouverture de la revue. Rechargez la page."
    ),
    "automatic_recovery_not_allowed": (
        "La reprise automatique n'est pas autorisée pour cet article."
    ),
    "production_batch_missing": "Le lot de production de cet article est introuvable.",
    "production_run_superseded": (
        "Une tentative plus récente existe pour cet article. Rechargez la revue."
    ),
    "production_batch_cancelled": ("Le lot de production a été annulé : il n'est jamais rouvert."),
    "production_batch_superseded": (
        "Une production plus récente existe pour cette édition. Rechargez la revue."
    ),
    "production_active_sibling": (
        "Un autre article du lot est en cours de production. Réessayez quand il sera terminé."
    ),
    "production_batch_not_recoverable": "Le lot de production ne peut pas être rouvert.",
    "production_batch_paused": "Le lot de production est en pause. Reprenez-le avant cette action.",
}

_STAGE_LABELS: dict[str, str] = {
    "sources": "Collecte des sources",
    "references": "Références",
    "extraction": "Extraction",
    "synthesis": "Synthèse",
    "assembly": "Assemblage",
}


def _retry_conflict_detail(exc: ValueError) -> dict[str, Any]:
    """Turn a refused retry into something an analyst can act on."""
    if isinstance(exc, RetryPrerequisiteMissingError):
        runnable = exc.runnable_stage
        detail: dict[str, Any] = {
            "code": exc.code,
            "requested_stage": exc.requested_stage.value,
            "missing_artifact": exc.missing_artifact,
        }
        if runnable is not None and runnable is not exc.requested_stage:
            detail["retry_stage"] = runnable.value
            detail["message"] = (
                "La publication doit être reconstruite après la réparation en amont. "
                f"Étape requise : {_STAGE_LABELS.get(runnable.value, runnable.value)}."
            )
        else:
            detail["message"] = (
                "L'étape demandée ne peut pas être relancée : ses entrées ne sont plus disponibles."
            )
        return detail
    code = str(exc)
    message = _RETRY_CONFLICT_MESSAGES.get(code)
    return {"code": code} | ({"message": message} if message else {})


async def _retry_production_run(
    request: Request,
    run_id: UUID,
    payload: RetryProductionStageRequest,
    actor_id: str,
) -> dict[str, Any]:
    """Retry exactly one persisted production run and enqueue its stage."""
    uow_factory, jobs, dispatcher = _runtime(request)

    service = SubjectProductionService(uow_factory)
    try:
        retry = await service.retry_from_stage(run_id, payload.stage)
    except ProductionRunNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No production run found for run {run_id}",
        ) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_retry_conflict_detail(e),
        ) from e
    run = retry.run
    old_generation = retry.old_generation
    staled = retry.staled_artifacts

    parameters = ProductionStageParameters(
        run_id=run.id,
        expected_stage=payload.stage.value,
        pipeline_generation=run.pipeline_generation,
    )
    job = await jobs.submit(
        kind=stage_job_kind(payload.stage),
        aggregate_type="subject",
        aggregate_id=run.subject_id,
        idempotency_key=production_stage_idempotency_key(run, payload.stage),
        correlation_id=get_correlation_id(),
        input_parameters=parameters.model_dump(mode="json"),
        max_attempts=PRODUCTION_STAGE_MAX_ATTEMPTS,
        actor_id=actor_id,
    )
    await dispatcher.dispatch(
        job.id,
        delay_ms=_production_pacing(request).model_delay_ms(payload.stage),
    )
    diagnostics = getattr(request.app.state, "production_diagnostics", None)
    if diagnostics is not None:
        diagnostics.record(
            event="production.stage_retry_requested",
            run_id=run.id,
            subject_id=run.subject_id,
            stage=payload.stage.value,
            correlation_id=get_correlation_id(),
            requested_stage=payload.stage.value,
            previous_status=retry.previous_status.value,
            previous_stage=retry.previous_stage.value,
            old_generation=old_generation,
            new_generation=run.pipeline_generation,
            staled_artifacts=staled,
            job_id=str(job.id),
            actor_id=actor_id,
        )

    view = _run_view(run, run.edition_id, job_id=job.id)
    view["action"] = "stage_retry_requested"
    view["requested_stage"] = payload.stage.value
    view["old_generation"] = old_generation
    view["pipeline_generation"] = run.pipeline_generation
    view["staled_artifacts"] = staled
    return view


async def _cancel_non_terminal_run_jobs(
    jobs: JobService,
    runs: Sequence[tuple[UUID, UUID]],
    *,
    actor_id: str,
) -> None:
    """Request cancellation only for jobs carrying an exact production run ID."""
    list_jobs = getattr(jobs, "list_for_aggregate", None)
    cancel_job = getattr(jobs, "cancel", None)
    if list_jobs is None or cancel_job is None:
        return
    for run_id, subject_id in runs:
        for job in await list_jobs("subject", subject_id):
            if str(job.input_parameters.get("run_id")) == str(run_id) and not job.is_terminal:
                try:
                    await cancel_job(job.id, actor_id=actor_id)
                except (LookupError, ValueError):
                    pass


async def _resume_plan_view(
    uow: Any,
    run: ProductionRun,
    *,
    archived_sources: int,
) -> ProductionResumePlanView:
    """Preview the resume of a cancelled run, without changing anything."""
    current: dict[str, Any] = {}
    for artifact_stage in production_artifact_stages():
        current[artifact_stage.value] = await uow.production_artifacts.get_current(
            run.id, artifact_stage.value
        )
    plan = plan_production_resume(
        run,
        artifacts=current,
        archived_source_count=archived_sources,
    )
    return ProductionResumePlanView(
        previous_status=plan.previous_status.value,
        resume_from_stage=plan.resume_from_stage,
        reused_artifacts=list(plan.reused_artifacts),
        model_calls_expected=plan.model_calls_expected,
    )


async def _resume_production_run(
    request: Request,
    run_id: UUID,
    actor_id: str,
) -> dict[str, Any]:
    """Continue a cancelled run at its first incomplete stage."""
    uow_factory, jobs, dispatcher = _runtime(request)

    service = SubjectProductionService(uow_factory)
    try:
        resumed = await service.resume_cancelled_run(run_id)
    except ProductionRunNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No production run found for run {run_id}",
        ) from exc
    except ReviewRecoveryConflictError as exc:
        code = f"production_{exc.reason}"
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": code}
            | (
                {"message": _RETRY_CONFLICT_MESSAGES[code]}
                if code in _RETRY_CONFLICT_MESSAGES
                else {}
            ),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_retry_conflict_detail(exc),
        ) from exc

    run = resumed.run
    plan = resumed.plan
    stage = plan.resume_from_stage
    parameters = ProductionStageParameters(
        run_id=run.id,
        expected_stage=stage.value,
        pipeline_generation=run.pipeline_generation,
    )
    job = await jobs.submit(
        kind=stage_job_kind(stage),
        aggregate_type="subject",
        aggregate_id=run.subject_id,
        idempotency_key=production_stage_idempotency_key(run, stage),
        correlation_id=get_correlation_id(),
        input_parameters=parameters.model_dump(mode="json"),
        max_attempts=PRODUCTION_STAGE_MAX_ATTEMPTS,
        actor_id=actor_id,
    )
    await dispatcher.dispatch(
        job.id,
        delay_ms=_production_pacing(request).model_delay_ms(stage),
    )
    diagnostics = getattr(request.app.state, "production_diagnostics", None)
    if diagnostics is not None:
        diagnostics.record(
            event="production.resume.plan",
            run_id=run.id,
            subject_id=run.subject_id,
            stage=stage.value,
            correlation_id=get_correlation_id(),
            old_generation=resumed.old_generation,
            new_generation=run.pipeline_generation,
            batch_id=str(resumed.batch_id) if resumed.batch_id else None,
            job_id=str(job.id),
            actor_id=actor_id,
            **plan.as_log_fields(),
        )

    view = _run_view(run, run.edition_id, job_id=job.id)
    view["action"] = "production_resume_requested"
    view["resume_plan"] = plan.as_log_fields()
    view["old_generation"] = resumed.old_generation
    view["pipeline_generation"] = run.pipeline_generation
    return view


async def _cancel_production_run(
    request: Request,
    run_id: UUID,
    *,
    actor_id: str,
) -> dict[str, Any]:
    """Cancel one exact run, then request cancellation of its exact jobs."""
    uow_factory, jobs, _ = _runtime(request)
    service = SubjectProductionService(uow_factory)
    try:
        cancellation = await service.cancel_run_with_result(run_id)
    except ProductionRunNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No production run found for run {run_id}",
        ) from exc
    except ValueError as exc:
        if str(exc) in {"edition_archived", "production_edition_archived"}:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "production_edition_archived"},
            ) from exc
        if str(exc) != "production_run_not_cancellable":
            raise
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "production_run_not_cancellable",
                "message": "Cette tentative de production n'est plus active.",
            },
        ) from exc

    await _cancel_non_terminal_run_jobs(
        jobs,
        [(cancellation.run.id, cancellation.run.subject_id)],
        actor_id=actor_id,
    )
    if cancellation.changed and cancellation.batch_id is not None:
        batch_service = ProductionBatchService(uow_factory, _production_pacing(request))
        started = await batch_service.on_subject_terminal(
            cancellation.batch_id,
            cancellation.run.id,
            actor_id=actor_id,
            correlation_id=get_correlation_id(),
        )
        if started is not None:
            await _dispatch_handed_off_production_run(
                request,
                started,
                cancellation.batch_id,
                actor_id=actor_id,
            )
    return {
        "action": "cancel",
        "run_id": str(cancellation.run.id),
        "status": ProductionRunStatus.CANCELLED.value,
    }


# Subject Production Endpoints


@router.post("/production/subjects/{subject_id}/production/restart-with-new-sources")
async def restart_subject_with_new_sources(
    subject_id: UUID,
    request: Request,
) -> dict[str, str]:
    """Create a fresh-input run after an analyst replaced a discovery URL."""
    uow_factory, jobs, dispatcher = _runtime(request)
    async with uow_factory() as uow:
        current = await uow.production_runs.get_current_for_subject(subject_id)
        if current is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No production run found for subject {subject_id}",
            )
        if current.status in {
            ProductionRunStatus.QUEUED,
            ProductionRunStatus.RUNNING,
        }:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "production_run_active",
                    "message": "Cette tentative de production est encore en cours.",
                },
            )
        replaced_run_id = current.id
        edition_id = current.edition_id

    actor_id = await _actor_id(request)
    service = SubjectProductionService(uow_factory)
    try:
        run, created = await service.create_run(
            subject_id=subject_id,
            edition_id=edition_id,
            replaced_run_id=replaced_run_id,
        )
    except ReviewRecoveryConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_retry_conflict_detail(exc),
        ) from exc
    except ValueError as exc:
        if str(exc) in {"edition_archived", "production_edition_archived"}:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "production_edition_archived"},
            ) from exc
        if str(exc) == "production_run_superseded":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=_retry_conflict_detail(exc),
            ) from exc
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    # A concurrent restart may have won after the initial read; never attach a
    # second request to an active run or submit its SOURCES job twice.
    if not created and run.status in {
        ProductionRunStatus.QUEUED,
        ProductionRunStatus.RUNNING,
    }:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "production_run_active",
                "message": "Cette tentative de production est encore en cours.",
            },
        )

    try:
        async with uow_factory() as uow:
            edition = await uow.editions.get_for_update(edition_id)
            if edition is None:
                raise ValueError("edition_not_found")
            if edition.state is EditionStatus.ARCHIVED:
                raise ValueError("production_edition_archived")
            await uow.commit()
    except ValueError as exc:
        if str(exc) in {"edition_archived", "production_edition_archived"}:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "production_edition_archived"},
            ) from exc
        raise

    try:
        await _start_production_run(
            uow_factory,
            jobs,
            dispatcher,
            run=run,
            actor_id=actor_id,
        )
    except ValueError as exc:
        if str(exc) in {"edition_archived", "production_edition_archived"}:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "production_edition_archived"},
            ) from exc
        raise

    return {"run_id": str(run.id), "replaced_run_id": str(replaced_run_id)}


@router.get("/subjects/{subject_id}/production/state/export")
async def export_subject_production_state(
    subject_id: UUID,
    request: Request,
) -> ProductionStateSnapshotV5:
    await _selected_subject(request, subject_id)
    async with request.app.state.uow_factory() as uow:
        subject = await uow.subjects.get(subject_id)
    if subject is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No subject found for {subject_id}",
        )
    service = _production_state_service(request)
    try:
        return await service.export_state(subject_id=subject_id)
    except ProductionStateError as exc:
        raise _production_state_error(exc) from exc


@router.post("/subjects/{subject_id}/production/state/import")
async def import_subject_production_state(
    subject_id: UUID,
    request: Request,
    payload: dict[str, Any],
) -> ProductionStateImportResult:
    await _selected_subject(request, subject_id)
    async with request.app.state.uow_factory() as uow:
        subject = await uow.subjects.get(subject_id)
    if subject is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No subject found for {subject_id}",
        )
    service = _production_state_service(request)
    try:
        return await service.import_state(
            subject_id=subject_id,
            edition_id=subject.edition_id,
            payload=payload,
        )
    except ProductionStateError as exc:
        raise _production_state_error(exc) from exc


@router.get("/subjects/{subject_id}/production")
async def get_subject_production(
    subject_id: UUID,
    request: Request,
) -> ProductionStatus:
    # Shortcut to the latest ProductionRun; it never creates anything.  A
    # Subject without any run answers 404.
    uow_factory, _, _ = _runtime(request)

    async with uow_factory() as uow:
        run = await uow.production_runs.get_current_for_subject(subject_id)
        if not run:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No production run found for subject {subject_id}",
            )

        subject = await uow.subjects.get(subject_id)
        if subject is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No subject found for {subject_id}",
            )
        batch_item = await uow.edition_production_batch_items.get_by_run(run.id)
        snapshot = await uow.production_input_snapshots.get_by_run(run.id)
        if snapshot is None:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={"code": "production_input_snapshot_missing"},
            )

        # Artifacts evidence the stages that produce one; SOURCES does not.
        artifacts = await uow.production_artifacts.list_for_run(run.id)
        extraction_artifact = await uow.production_artifacts.get_current(
            run.id, ProductionArtifactStage.EXTRACTION.value
        )
        artifacts_by_stage = {a.stage.value: a for a in artifacts}
        collections = await uow.source_collections.list_for_subject(subject_id)
        archived_sources = sum(1 for c in collections if c.state in _ARCHIVED_STATES)
        routing = await _production_routing_view(uow, run)

        stages = build_stage_statuses(
            run,
            artifacts_by_stage,
            archived_sources=archived_sources,
            research_date=snapshot.research_date,
            publication_kind=routing.publication_kind,
        )
        completed_stages = completed_stage_count(stages)
        resume_plan = (
            await _resume_plan_view(uow, run, archived_sources=archived_sources)
            if run.status is ProductionRunStatus.CANCELLED
            else None
        )

        return ProductionStatus(
            subject_id=str(run.subject_id),
            edition_id=str(run.edition_id),
            title=subject.title,
            status=run.status.value,
            current_stage=run.current_stage.value,
            progress_current=completed_stages,
            progress_total=len(stages),
            run_id=str(run.id),
            pipeline_generation=run.pipeline_generation,
            created_at=run.created_at.isoformat(),
            started_at=run.started_at.isoformat() if run.started_at else None,
            finished_at=run.finished_at.isoformat() if run.finished_at else None,
            error_code=run.error_code,
            error_message=run.error_message,
            error_details=run.error_details,
            recovery_disposition=ProductionRecoveryPolicyV1.disposition_for_run(run),
            extraction_progress=run.extraction_progress,
            extraction_rejections=_extraction_rejections(extraction_artifact),
            routing=routing,
            reconciliation=(
                reconciliation_view(
                    run.id,
                    run.reconciliation
                    if run.status is ProductionRunStatus.NEEDS_REVIEW
                    and run.error_code == PRODUCTION_RECONCILIATION_ERROR_CODE
                    else None,
                    pipeline_generation=run.pipeline_generation,
                )
            ),
            batch_id=str(batch_item.batch_id) if batch_item is not None else None,
            resume_plan=resume_plan,
            warnings=_collect_warnings(artifacts),
            stages={name: StageStatus(**stage) for name, stage in stages.items()},
        )


async def _production_run_summary(uow: Any, run: ProductionRun) -> dict[str, Any]:
    summary = ProductionRunSummary(
        run_id=run.id,
        edition_id=run.edition_id,
        subject_id=run.subject_id,
        run_number=run.run_number,
        status=run.status,
        current_stage=run.current_stage,
        pipeline_generation=run.pipeline_generation,
        research_date=run.research_date,
        created_at=run.created_at,
        started_at=run.started_at,
        finished_at=run.finished_at,
        error_code=run.error_code,
        error_message=run.error_message,
    )
    return {
        "run_id": str(summary.run_id),
        "edition_id": str(summary.edition_id),
        "subject_id": str(summary.subject_id),
        "run_number": summary.run_number,
        "status": summary.status.value,
        "current_stage": summary.current_stage.value,
        "pipeline_generation": summary.pipeline_generation,
        "research_date": summary.research_date.isoformat() if summary.research_date else None,
        "created_at": summary.created_at.isoformat(),
        "started_at": summary.started_at.isoformat() if summary.started_at else None,
        "finished_at": summary.finished_at.isoformat() if summary.finished_at else None,
        "error_code": summary.error_code,
        "error_message": summary.error_message,
        "routing": await _production_routing_view(uow, run),
    }


@router.get("/production/runs/{run_id}")
async def get_production_run(run_id: UUID, request: Request) -> dict[str, Any]:
    async with request.app.state.uow_factory() as uow:
        run = await uow.production_runs.get(run_id)
        if run is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Production run not found"
            )
        return await _production_run_summary(uow, run)


@router.get("/subjects/{subject_id}/production/runs")
async def list_production_runs_for_subject(
    subject_id: UUID, request: Request
) -> list[dict[str, Any]]:
    async with request.app.state.uow_factory() as uow:
        subject = await uow.subjects.get(subject_id)
        if subject is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subject not found")
        # Newest attempt first: run numbers are the subject-local history.
        runs = sorted(
            await uow.production_runs.list_for_subject(subject_id),
            key=lambda run: run.run_number,
            reverse=True,
        )
        return [await _production_run_summary(uow, run) for run in runs]


@router.get("/subjects/{subject_id}/investigation")
async def get_subject_investigation(subject_id: UUID, request: Request) -> dict[str, Any]:
    """Read-only visibility into the manual major-assisted checkpoint."""
    uow_factory, _, _ = _runtime(request)
    async with uow_factory() as uow:
        run = await uow.production_runs.get_current_for_subject(subject_id)
        if run is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="No production run found"
            )
        investigation = await uow.analyst_investigations.get_for_run(run.id)
        if investigation is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="No investigation found"
            )
        result: dict[str, Any] = {
            "investigation_id": str(investigation.id),
            "production_run_id": str(investigation.production_run_id),
            "status": investigation.status.value,
            "stage": investigation.current_stage.value,
            "cycle_number": investigation.cycle_number,
            "synthesis_artifact_id": str(investigation.synthesis_artifact_id),
            "input_pack_blob_id": str(investigation.input_pack_blob_id)
            if investigation.input_pack_blob_id
            else None,
            "input_sha256": investigation.input_sha256,
            "file_indicators": None,
        }
        store = getattr(request.app.state, "production_artifact_store", None)
        if store is not None and investigation.input_pack_blob_id is not None:
            result["file_indicators"] = (
                await store.read_json(investigation.input_pack_blob_id)
            ).get("file_indicators", [])
        return result


@router.get("/subjects/{subject_id}/production/repairs")
async def get_subject_production_repairs(
    subject_id: UUID,
    request: Request,
    kind: ProductionRepairIssueKind | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=100),
) -> dict[str, Any]:
    """List current Repair Desk issues with cursor pagination."""
    uow_factory = request.app.state.uow_factory
    async with uow_factory() as uow:
        run = await uow.production_runs.get_current_for_subject(subject_id)
        if run is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No production run found for subject {subject_id}",
            )
        edition_id = run.edition_id

    issue_service = _production_repair_issue_service(request)
    supplemental = await issue_service.list_supplemental_source_issues(edition_id, subject_id)
    source_failure_getter = getattr(issue_service, "list_source_extraction_failure_issues", None)
    source_failures = (
        await source_failure_getter(edition_id, subject_id)
        if callable(source_failure_getter)
        else ()
    )
    light_getter = getattr(issue_service, "list_issue_views", None)
    extraction_issues = (
        await light_getter(edition_id, subject_id)
        if callable(light_getter)
        else await issue_service.list_issues(edition_id, subject_id)
    )
    if kind is ProductionRepairIssueKind.REJECTED_INDICATOR:
        supplemental = ()
        source_failures = ()
        extraction_issues = tuple(issue for issue in extraction_issues if issue.kind is kind)
    elif kind is ProductionRepairIssueKind.REJECTED_RULE:
        supplemental = ()
        source_failures = ()
        extraction_issues = tuple(issue for issue in extraction_issues if issue.kind is kind)
    elif kind is ProductionRepairIssueKind.SUPPLEMENTAL_SOURCE_UNARCHIVED:
        extraction_issues = ()
        source_failures = ()
    elif kind is ProductionRepairIssueKind.SOURCE_EXTRACTION_FAILED:
        supplemental = ()
        extraction_issues = ()

    all_issues = [
        *[_repair_issue_view(issue) for issue in extraction_issues],
        *[_supplemental_repair_issue_view(issue) for issue in supplemental],
        *[_source_extraction_failure_issue_view(issue) for issue in source_failures],
    ]
    all_issues.sort(key=lambda item: (item.get("kind", ""), item.get("repair_key", "")))
    offset = _repair_cursor_offset(cursor)
    page = all_issues[offset : offset + limit]
    next_offset = offset + len(page)
    next_cursor = _repair_cursor(next_offset) if next_offset < len(all_issues) else None
    return {
        "subject_id": str(subject_id),
        "edition_id": str(edition_id),
        "production_run_id": str(run.id),
        "issues": page,
        "supplemental_source_issues": [
            item
            for item in page
            if item.get("kind") == ProductionRepairIssueKind.SUPPLEMENTAL_SOURCE_UNARCHIVED.value
        ],
        "has_more": next_cursor is not None,
        "next_cursor": next_cursor,
    }


@router.get("/subjects/{subject_id}/production/repairs/{repair_key}")
async def get_subject_production_repair_detail(
    subject_id: UUID, repair_key: str, request: Request
) -> dict[str, Any]:
    """Return the complete inert value for one rejected Q2 object."""
    uow_factory = request.app.state.uow_factory
    async with uow_factory() as uow:
        run = await uow.production_runs.get_current_for_subject(subject_id)
        if run is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No production run found for subject {subject_id}",
            )
        edition_id = run.edition_id
    issue_service = _production_repair_issue_service(request)
    source_failure_getter = getattr(issue_service, "get_source_extraction_failure_issue", None)
    source_failure = (
        await source_failure_getter(edition_id, repair_key, subject_id)
        if callable(source_failure_getter)
        else None
    )
    if source_failure is not None:
        result = _source_extraction_failure_issue_view(source_failure)
        history = await issue_service.decision_history(edition_id, repair_key, subject_id)
        result["decision_history"] = [
            view for view in (_repair_decision_view(item) for item in history) if view is not None
        ]
        return result
    detail = await _production_repair_issue_service(request).get_issue(
        edition_id, repair_key, subject_id
    )
    if detail is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "production_repair_issue_not_found"},
        )
    result = _repair_issue_view(detail.issue)
    result["value"] = detail.value
    result["body"] = (
        detail.value if detail.issue.kind is ProductionRepairIssueKind.REJECTED_RULE else None
    )
    result["provenance_model_run_id"] = detail.issue.model_run_id
    result["effective_decision"] = _repair_decision_view(detail.issue.effective_decision)
    result["decision_history"] = [
        view
        for view in (_repair_decision_view(item) for item in detail.decision_history)
        if view is not None
    ]
    return result


@router.post("/subjects/{subject_id}/production/repairs/rebuild-references")
async def rebuild_subject_references(
    subject_id: UUID,
    request: Request,
    payload: RebuildReferencesRequest | None = None,
) -> dict[str, Any]:
    """Rebuild Q1's canonical report from its already archived raw answer."""
    uow_factory = request.app.state.uow_factory
    async with uow_factory() as uow:
        run = await uow.production_runs.get_current_for_subject(subject_id)
        if run is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No production run found for subject {subject_id}",
            )
        run_id = run.id

    try:
        result = await _production_reference_repair_service(request).rebuild_from_archived_q1(
            run_id,
            actor_id=await _actor_id(request),
        )
    except ProductionReconciliationRequiredError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "production_reconciliation_required",
                "message": "La réconciliation ChatGPT doit être résolue avant réparation.",
            },
        ) from exc
    except ProductionReferenceRepairError as exc:
        not_found = {"production_run_not_found", "references_artifact_not_found"}
        code = exc.code
        raise HTTPException(
            status_code=(
                status.HTTP_404_NOT_FOUND if code in not_found else status.HTTP_409_CONFLICT
            ),
            detail={"code": code, "message": str(exc)},
        ) from exc

    response: dict[str, Any] = {
        "references_artifact_id": str(result.artifact.id),
        "changed": result.changed,
        "restored_source_count": len(result.restored_source_ids),
        "restored_event_count": len(result.restored_event_ids),
        "recommended_retry_stage": ProductionStage.EXTRACTION.value,
    }
    if (payload or RebuildReferencesRequest()).resume:
        try:
            response["resume"] = await _retry_production_run(
                request,
                run_id,
                RetryProductionStageRequest(stage=ProductionStage.EXTRACTION),
                await _actor_id(request),
            )
        except Exception as exc:
            # The rebuild transaction has already committed.  A queue or
            # dispatcher failure is reported without turning durable repair
            # state back into an apparent upload failure.
            response["resume_error"] = {
                "code": str(getattr(exc, "code", None) or type(exc).__name__),
                "message": str(exc),
            }
    return response


@router.post("/subjects/{subject_id}/production/repairs/{repair_key}/verify-replacement")
async def verify_subject_production_replacement(
    subject_id: UUID,
    repair_key: str,
    payload: ProductionRepairReplacementVerificationRequest,
    request: Request,
) -> dict[str, Any]:
    uow_factory, _, _ = _runtime(request)
    async with uow_factory() as uow:
        run = await uow.production_runs.get_current_for_subject(subject_id)
        if run is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No production run found for subject",
            )
        edition_id = run.edition_id
    try:
        verification = await _production_repair_adjudication_service(
            request
        ).verify_current_issue_replacement(
            edition_id=edition_id,
            subject_id=subject_id,
            repair_key=repair_key,
            replacement_value=payload.replacement_value,
        )
    except Exception as exc:
        _production_repair_decision_error(exc, repair_key)
    return {
        "verified": verification.verified,
        "format_valid": verification.format_valid,
        "normalized_value": verification.normalized_value,
        "artifact_type": verification.artifact_type,
        "source_id": verification.source_id,
        "source_url": verification.source_url,
        "reason_code": verification.reason_code,
        "verification_state": (
            verification.verification_state.value
            if verification.verification_state is not None
            else None
        ),
        "verification_method": verification.verification_method,
        "context_spans": [
            {"kind": span.kind.value, "text": span.text} for span in verification.context_spans
        ],
    }


@router.post("/subjects/{subject_id}/production/repairs/{repair_key}/decision")
async def decide_subject_production_repair(
    subject_id: UUID,
    repair_key: str,
    payload: ProductionRepairDecisionRequest,
    request: Request,
) -> dict[str, Any]:
    """Append a new decision for a rejected Q2 object or Q1 source issue.

    This route owns no repair rule of its own: it delegates to the exact
    adjudication service the edition-scoped endpoint uses, so an INCLUDE the
    projection could never rebuild is refused here too.
    """
    uow_factory, _, _ = _runtime(request)
    async with uow_factory() as uow:
        run = await uow.production_runs.get_current_for_subject(subject_id)
        if run is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No production run found",
            )
        edition_id = run.edition_id

    try:
        decision = await _production_repair_adjudication_service(request).decide_current_issue(
            edition_id=edition_id,
            subject_id=subject_id,
            repair_key=repair_key,
            action=ProductionRepairAction(payload.action),
            observed_artifact_id=payload.observed_artifact_id,
            observed_pipeline_generation=payload.observed_pipeline_generation,
            expected_effective_decision_id=payload.expected_effective_decision_id,
            actor_id=await _actor_id(request),
            reason=payload.reason,
            replacement_value=payload.replacement_value,
            force_override=payload.force_override,
        )
    except Exception as exc:
        _production_repair_decision_error(exc, repair_key)

    return {
        "repair_key": repair_key,
        "action": decision.action.value,
        "decision_id": str(decision.id),
        "resolved": True,
        "archive_created": False,
        "retry_required": decision.issue_kind
        in {
            ProductionRepairIssueKind.REJECTED_INDICATOR,
            ProductionRepairIssueKind.REJECTED_RULE,
        },
    }


def _production_repair_decision_error(exc: Exception, repair_key: str) -> NoReturn:
    """Map the shared adjudication vocabulary to HTTP, one code per cause."""
    if isinstance(exc, ProductionRepairIssueNotFoundError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": ProductionRepairIssueNotFoundError.code,
                "repair_key": repair_key,
            },
        ) from exc
    if isinstance(exc, ProductionRepairValueNotVerifiableError):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": ProductionRepairValueNotVerifiableError.code,
                "repair_key": repair_key,
            },
        ) from exc
    if isinstance(exc, ProductionRepairAuditReasonRequiredError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": ProductionRepairAuditReasonRequiredError.code,
                "repair_key": repair_key,
            },
        ) from exc
    if isinstance(exc, ProductionRepairSourceDiagnosticRequiredError):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": ProductionRepairSourceDiagnosticRequiredError.code,
                "repair_key": repair_key,
            },
        ) from exc
    if isinstance(exc, ProductionRepairDecisionChangedError):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": ProductionRepairDecisionChangedError.code,
                "repair_key": repair_key,
            },
        ) from exc
    if isinstance(exc, ProductionRepairDecisionNoopError):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": ProductionRepairDecisionNoopError.code,
                "repair_key": repair_key,
            },
        ) from exc
    if isinstance(exc, ProductionRepairActionInvalidError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": ProductionRepairActionInvalidError.code},
        ) from exc
    if isinstance(exc, ProductionRepairStaleError):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": ProductionRepairStaleError.code},
        ) from exc
    if isinstance(exc, ProductionRepairStatusError):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": str(exc)},
        ) from exc
    raise exc


@router.post("/subjects/{subject_id}/production/repairs/apply")
async def apply_subject_production_repairs(
    subject_id: UUID,
    request: Request,
    payload: ApplyProductionRepairsRequest | None = None,
) -> dict[str, Any]:
    """Persist the effective extraction, then optionally resume SYNTHESIS."""
    uow_factory = request.app.state.uow_factory
    async with uow_factory() as uow:
        run = await uow.production_runs.get_current_for_subject(subject_id)
        if run is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No production run found for subject {subject_id}",
            )
        run_id = run.id

    try:
        result = await _production_repair_materialization_service(request).apply(
            edition_id=run.edition_id,
            subject_id=subject_id,
            actor_id=await _actor_id(request),
            observed_run_id=run_id,
            observed_pipeline_generation=run.pipeline_generation,
        )
    except ProductionReconciliationRequiredError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "production_reconciliation_required"},
        ) from exc
    except ProductionRepairProjectionError as exc:
        code = str(exc)
        not_found = {"production_run_not_found", "extraction_artifact_not_found"}
        raise HTTPException(
            status_code=(
                status.HTTP_404_NOT_FOUND if code in not_found else status.HTTP_409_CONFLICT
            ),
            detail={"code": code, "message": code},
        ) from exc
    except (ProductionRepairStaleError, ProductionRepairStatusError) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": str(getattr(exc, "code", None) or exc)},
        ) from exc

    response: dict[str, Any] = {
        "changed": result.projection.changed,
        "action": result.action,
        "extraction_artifact_id": str(result.artifact.id),
        "accepted_indicator_count": result.projection.accepted_indicator_count,
        "accepted_rule_count": result.projection.accepted_rule_count,
        "unresolved_count": result.projection.unresolved_count,
        "recommended_retry_stage": result.retry_stage,
        "resumed": False,
        "repair_materialization": result.repair_materialization,
    }
    if (
        payload or ApplyProductionRepairsRequest()
    ).resume and result.projection.impact.kind is ProductionRepairImpactKind.NARRATIVE:
        try:
            await _retry_production_run(
                request,
                run_id,
                RetryProductionStageRequest(stage=ProductionStage.SYNTHESIS),
                await _actor_id(request),
            )
            response["resumed"] = True
        except Exception as exc:
            # Projection persistence is committed independently. A dispatcher
            # failure must not make the analyst believe the projection vanished.
            response["resume_error"] = {
                "code": str(getattr(exc, "code", None) or type(exc).__name__),
                "message": str(exc),
            }
    return response


async def _resume_routing_blocked_run(
    request: Request,
    *,
    run_id: UUID,
    decision: Any,
    expected_generation: int,
) -> tuple[bool, dict[str, Any] | None]:
    """Continue a route-blocked run on its existing generation when routing clears."""
    uow_factory, jobs, dispatcher = _runtime(request)
    async with uow_factory() as uow:
        current = await uow.production_runs.get(run_id)
        blocked_for_routing = (
            current is not None
            and current.status is ProductionRunStatus.NEEDS_REVIEW
            and current.error_code == "publication_routing_needs_review"
        )
        recovering_dispatch = (
            current is not None
            and current.status is ProductionRunStatus.RUNNING
            and current.current_stage is ProductionStage.RELEVANCE_PROJECTION
            and current.error_code is None
            and current.routing_decision_id == decision.decision_id
        )
    if (
        current is None
        or not (blocked_for_routing or recovering_dispatch)
        or decision.status is not RoutingStatus.DECIDED
    ):
        return False, None
    try:
        resumed_run = await SubjectProductionService(uow_factory).resume_after_routing_decision(
            run_id,
            expected_decision_id=decision.decision_id,
            expected_decision_hash=decision.decision_hash,
            expected_pipeline_generation=expected_generation,
            expected_run_version=current.version,
        )
    except (ReviewRecoveryConflictError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": str(getattr(exc, "reason", None) or exc)},
        ) from exc

    stage = resumed_run.current_stage
    parameters = ProductionStageParameters(
        run_id=resumed_run.id,
        expected_stage=stage.value,
        pipeline_generation=resumed_run.pipeline_generation,
    )
    idempotency_key = f"production-routing-resume-{resumed_run.id}-{decision.decision_id}"
    try:
        try:
            job = await jobs.submit(
                kind=stage_job_kind(stage),
                aggregate_type="subject",
                aggregate_id=resumed_run.subject_id,
                idempotency_key=idempotency_key,
                correlation_id=get_correlation_id(),
                input_parameters=parameters.model_dump(mode="json"),
                max_attempts=PRODUCTION_STAGE_MAX_ATTEMPTS,
                actor_id=await _actor_id(request),
            )
        except DuplicateJobError as exc:
            job = await jobs.get(exc.existing_job_id)
        if job.status not in {JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED}:
            await dispatcher.dispatch(
                job.id,
                delay_ms=_production_pacing(request).model_delay_ms(stage),
            )
        return True, {
            "status": job.status.value,
            "stage": stage.value,
            "pipeline_generation": resumed_run.pipeline_generation,
            "job_id": str(job.id),
        }
    except Exception as exc:
        return True, {
            "status": "dispatch_failed",
            "stage": stage.value,
            "pipeline_generation": resumed_run.pipeline_generation,
            "code": str(getattr(exc, "code", None) or type(exc).__name__),
        }


@router.post("/subjects/{subject_id}/production/routing/redecide")
async def redecide_subject_production_routing(
    subject_id: UUID,
    payload: ProductionRoutingRedecisionRequest,
    request: Request,
) -> dict[str, Any]:
    """Recompute routing from current artifacts and audited source decisions."""
    uow_factory, _, _ = _runtime(request)
    recovery_decision: Any | None = None
    async with uow_factory() as uow:
        run = await uow.production_runs.get_current_for_subject(subject_id)
        if run is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "production_run_not_found"},
            )
        run_id = run.id
        generation = run.pipeline_generation
        should_resume = (
            run.status is ProductionRunStatus.NEEDS_REVIEW
            and run.error_code == "publication_routing_needs_review"
        )
        should_recover_dispatch = (
            run.status is ProductionRunStatus.RUNNING
            and run.current_stage is ProductionStage.RELEVANCE_PROJECTION
            and run.error_code is None
            and run.routing_decision_id == payload.expected_routing_decision_id
            and run.pipeline_generation == payload.expected_pipeline_generation
            and run.version == payload.expected_run_version
        )
        if should_recover_dispatch:
            candidate = await uow.production_routing_decisions.get(
                payload.expected_routing_decision_id
            )
            if (
                candidate is not None
                and candidate.production_run_id == run.id
                and candidate.pipeline_generation == run.pipeline_generation
                and candidate.decision_hash == payload.expected_decision_hash
                and candidate.status is RoutingStatus.DECIDED
                and candidate.publication_kind is not None
            ):
                recovery_decision = candidate
            else:
                should_recover_dispatch = False

    if recovery_decision is not None:
        decision = recovery_decision
    else:
        try:
            decision = await redecide_production_routing(
                uow_factory=uow_factory,
                artifact_store=request.app.state.production_artifact_store,
                production_run_id=run_id,
                expected_routing_decision_id=payload.expected_routing_decision_id,
                expected_decision_hash=payload.expected_decision_hash,
                expected_pipeline_generation=payload.expected_pipeline_generation,
                expected_run_version=payload.expected_run_version,
            )
        except (
            ProductionRoutingRedecisionConflictError,
            StaleProductionRoutingGenerationError,
            StaleProductionRunVersionError,
            ProductionRoutingDecisionConflictError,
        ) as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "production_routing_redecision_stale"},
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": str(exc) or "production_routing_redecision_conflict"},
            ) from exc

    resumed, resume = (
        await _resume_routing_blocked_run(
            request,
            run_id=run_id,
            decision=decision,
            expected_generation=generation,
        )
        if should_resume or should_recover_dispatch
        else (False, None)
    )

    async with uow_factory() as uow:
        current = await uow.production_runs.get(run_id)
        if current is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "production_routing_run_missing_after_decision"},
            )
        routing = await _production_routing_view(uow, current)
    return {"routing": routing.model_dump(mode="json"), "resumed": resumed, "resume": resume}


@router.post("/subjects/{subject_id}/production/retry")
async def retry_production_stage(
    subject_id: UUID,
    payload: RetryProductionStageRequest,
    request: Request,
) -> dict[str, Any]:
    """Deliberately recompute a stage in the current run and chain onward."""
    uow_factory, _, _ = _runtime(request)
    async with uow_factory() as uow:
        current = await uow.production_runs.get_current_for_subject(subject_id)
        if not current:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No production run found for subject {subject_id}",
            )
        current_run_id = current.id

    return await _retry_production_run(request, current_run_id, payload, await _actor_id(request))


@router.post("/production/runs/{run_id}/reconciliation/visible/preview")
async def preview_visible_production_reconciliation(
    run_id: UUID,
    request: Request,
) -> dict[str, Any]:
    try:
        preview = await _production_reconciliation_service(request).preview_visible(run_id)
    except ProductionReconciliationError as exc:
        raise _reconciliation_error(exc) from exc
    return preview.as_dict()


@router.post("/production/runs/{run_id}/reconciliation/probe")
async def probe_production_reconciliation(
    run_id: UUID,
    request: Request,
) -> dict[str, object]:
    _, result = await _probe_production_reconciliation(request, run_id)
    return result


@router.post("/production/runs/{run_id}/reconciliation/declare-lost")
async def declare_lost_production_reconciliation(
    run_id: UUID,
    payload: DeclareReconciliationLostRequest,
    request: Request,
) -> dict[str, object]:
    if payload.confirm is not True:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "production_reconciliation_confirmation_required",
                "message": "La confirmation explicite est requise.",
            },
        )

    resolver, probe = await _probe_production_reconciliation(request, run_id)
    if probe["outcome"] == ReconciliationOutcome.RESUMED.value:
        # A response was found: never discard it in favor of a new submission.
        return probe
    if probe["outcome"] == ReconciliationOutcome.RELEASED.value:
        # The probe already made the terminal negative decision.
        return probe

    outcome = await resolver.release_declared_lost(
        run_id,
        payload.reason,
        actor_id=await _actor_id(request),
    )
    if outcome is not ReconciliationOutcome.RELEASED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "production_reconciliation_not_required",
                "message": "Ce run n'attend plus de réconciliation.",
            },
        )
    return {"outcome": ReconciliationOutcome.RELEASED.value, "declared_lost": True}


@router.post("/production/runs/{run_id}/reconciliation/visible/adopt")
async def adopt_visible_production_reconciliation(
    run_id: UUID,
    payload: ReconciliationAdoptRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        return await _production_reconciliation_service(request).adopt_visible(
            run_id, payload.expected_sha256, actor_id=await _actor_id(request)
        )
    except ProductionReconciliationError as exc:
        raise _reconciliation_error(exc) from exc


@router.post("/production/runs/{run_id}/reconciliation/manual/preview")
async def preview_manual_production_reconciliation(
    run_id: UUID,
    payload: ManualReconciliationPreviewRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        preview = await _production_reconciliation_service(request).preview_manual(
            run_id, payload.markdown
        )
    except ProductionReconciliationError as exc:
        raise _reconciliation_error(exc) from exc
    return preview.as_dict()


@router.post("/production/runs/{run_id}/reconciliation/manual/adopt")
async def adopt_manual_production_reconciliation(
    run_id: UUID,
    payload: ManualReconciliationRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        return await _production_reconciliation_service(request).adopt_manual(
            run_id,
            payload.markdown,
            payload.expected_sha256,
            actor_id=await _actor_id(request),
        )
    except ProductionReconciliationError as exc:
        raise _reconciliation_error(exc) from exc


@router.post("/production/runs/{run_id}/reconciliation/visible/abandon")
async def abandon_visible_production_reconciliation(
    run_id: UUID,
    request: Request,
) -> dict[str, Any]:
    try:
        return await _production_reconciliation_service(request).abandon_visible(run_id)
    except ProductionReconciliationError as exc:
        raise _reconciliation_error(exc) from exc


@router.post("/subjects/{subject_id}/production/reuse/invalidate")
async def invalidate_production_reuse(
    subject_id: UUID,
    payload: ProductionReuseInvalidationRequest,
    request: Request,
) -> dict[str, Any]:
    """Prevent future cross-run reuse from one costly stage onward."""
    if payload.from_stage not in {
        ProductionStage.REFERENCES,
        ProductionStage.EXTRACTION,
        ProductionStage.RELEVANCE_PROJECTION,
        ProductionStage.SYNTHESIS,
        ProductionStage.EDITORIAL_ENRICHMENT,
    }:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "reuse_invalidation_stage_not_allowed"},
        )

    actor_id = await _actor_id(request)
    uow_factory, _, _ = _runtime(request)
    async with uow_factory() as uow:
        await uow.production_runs.lock_creation_for_subject(subject_id)
        run = await uow.production_runs.get_current_for_subject(subject_id)
        if run is None:
            raise HTTPException(status_code=404, detail="No production run found")
        if run.status in {ProductionRunStatus.QUEUED, ProductionRunStatus.RUNNING}:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "reuse_invalidation_run_active"},
            )
        occurred_at = datetime.now(UTC)
        invalidation = ProductionReuseInvalidation(
            edition_id=run.edition_id,
            subject_id=subject_id,
            from_stage=payload.from_stage,
            actor_id=actor_id,
            correlation_id=get_correlation_id(),
            occurred_at=occurred_at,
        )
        await uow.production_reuse_invalidations.add(invalidation)
        await uow.commit()

    return {
        "action": "production_reuse_invalidated",
        "subject_id": str(subject_id),
        "edition_id": str(run.edition_id),
        "from_stage": payload.from_stage.value,
        "occurred_at": occurred_at.isoformat(),
    }


@router.post("/production/runs/{run_id}/retry")
async def retry_production_run(
    run_id: UUID,
    payload: RetryProductionStageRequest,
    request: Request,
) -> dict[str, Any]:
    return await _retry_production_run(request, run_id, payload, await _actor_id(request))


@router.post("/production/runs/{run_id}/resume")
async def resume_production_run(
    run_id: UUID,
    request: Request,
) -> dict[str, Any]:
    """Resume one cancelled run, reusing everything it already produced."""
    return await _resume_production_run(request, run_id, await _actor_id(request))


@router.post("/subjects/{subject_id}/production/resume")
async def resume_production(
    subject_id: UUID,
    request: Request,
) -> dict[str, Any]:
    uow_factory, _, _ = _runtime(request)

    async with uow_factory() as uow:
        run = await uow.production_runs.get_current_for_subject(subject_id)
        if not run:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No production run found for subject {subject_id}",
            )
        current_run_id = run.id

    return await _resume_production_run(request, current_run_id, await _actor_id(request))


@router.post("/production/runs/{run_id}/cancel")
async def cancel_production_run(
    run_id: UUID,
    request: Request,
) -> dict[str, Any]:
    return await _cancel_production_run(request, run_id, actor_id=await _actor_id(request))


@router.post("/subjects/{subject_id}/production/cancel")
async def cancel_production(
    subject_id: UUID,
    request: Request,
) -> dict[str, Any]:
    uow_factory, _, _ = _runtime(request)

    async with uow_factory() as uow:
        run = await uow.production_runs.get_current_for_subject(subject_id)
        if not run:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No production run found for subject {subject_id}",
            )
        current_run_id = run.id

    return await _cancel_production_run(
        request,
        current_run_id,
        actor_id=await _actor_id(request),
    )


async def _artifact_view(
    request: Request,
    subject_id: UUID,
    stage: str,
) -> dict[str, Any]:
    uow_factory, _, _ = _runtime(request)

    async with uow_factory() as uow:
        run = await uow.production_runs.get_current_for_subject(subject_id)
        if not run:
            raise HTTPException(status_code=404, detail="No production run found")

    return await _artifact_view_for_run(request, run.id, stage)


async def _artifact_view_for_run(
    request: Request,
    run_id: UUID,
    stage: str,
) -> dict[str, Any]:
    uow_factory, _, _ = _runtime(request)

    async with uow_factory() as uow:
        run = await uow.production_runs.get(run_id)
        if not run:
            raise HTTPException(status_code=404, detail="No production run found")

        artifact = (
            await current_publication_artifact(uow.production_artifacts, run_id)
            if stage == ProductionArtifactStage.PUBLICATION.value
            else await uow.production_artifacts.get_current(run_id, stage)
        )
        if not artifact:
            raise HTTPException(status_code=404, detail=f"{stage} artifact not found")
        routing_decision = (
            await get_adopted_production_routing_decision(uow=uow, run=run)
            if artifact.stage is ProductionArtifactStage.PUBLICATION
            else None
        )

        store = getattr(request.app.state, "production_artifact_store", None)
        rendered = None
        canonical = None
        canonical_sha256 = None
        if store is not None:
            if artifact.rendered_blob_id is not None:
                rendered = await store.read_text(artifact.rendered_blob_id)
            if artifact.canonical_blob_id is not None:
                canonical_bytes = await store.read_bytes(artifact.canonical_blob_id)
                canonical_sha256 = hashlib.sha256(canonical_bytes).hexdigest()
                canonical = await store.read_json(artifact.canonical_blob_id)

        publication_v6_extras: dict[str, Any] = {}
        publication_kind = None
        read_only_reason = None
        if artifact.stage is ProductionArtifactStage.PUBLICATION:
            publication_kind, _routing_hash = resolve_publication_kind(routing_decision, canonical)
            reason = publication_read_only_reason(
                canonical,
                publication_kind,
                ambiguous_kind=publication_kind_is_ambiguous(routing_decision, canonical),
            )
            read_only_reason = reason.value if reason is not None else None
        if (
            artifact.stage is ProductionArtifactStage.PUBLICATION
            and isinstance(canonical, dict)
            and canonical.get("schema_version") == "6"
        ):
            # A V6 wrapper keeps its V5 base readable for every existing consumer
            # (canonical_content); the approved opinion is exposed additively.
            v6_document = parse_publication_document(canonical)
            if isinstance(v6_document, PublicationDocumentV6):
                publication_v6_extras = {
                    "document_version": v6_document.schema_version,
                    "analyst_opinion": analyst_opinion_view(v6_document),
                }
                canonical = serialize_publication_document(v6_document.base_publication)

        response = {
            "artifact_id": str(artifact.id),
            "production_run_id": str(run.id),
            "stage": artifact.stage.value,
            "version": artifact.version,
            "input_hash": artifact.input_hash,
            "canonical_sha256": canonical_sha256,
            "status": artifact.status.value,
            "reused": artifact.reused_from_artifact_id is not None,
            "reused_from_artifact_id": (
                str(artifact.reused_from_artifact_id)
                if artifact.reused_from_artifact_id is not None
                else None
            ),
            "reused_from_created_at": artifact.metadata.get("reused_from_created_at"),
            "metadata": artifact.metadata,
            "canonical_content": canonical,
            "revision_targets": build_targeted_revision_target_catalog(
                artifact.stage.value, canonical
            ),
        }
        if artifact.stage is ProductionArtifactStage.PUBLICATION:
            response["publication_kind"] = (
                publication_kind.value if publication_kind is not None else None
            )
            response["read_only_reason"] = read_only_reason
        if artifact.stage is not ProductionArtifactStage.PUBLICATION:
            response["rendered_content"] = rendered
        response.update(publication_v6_extras)
        return response


@router.get("/subjects/{subject_id}/production/artifacts/references")
async def get_references_artifact(subject_id: UUID, request: Request) -> dict[str, Any]:
    return await _artifact_view(request, subject_id, "references")


@router.get("/subjects/{subject_id}/production/artifacts/extraction")
async def get_extraction_artifact(subject_id: UUID, request: Request) -> dict[str, Any]:
    return await _artifact_view(request, subject_id, "extraction")


@router.get("/subjects/{subject_id}/production/artifacts/relevance_projection")
async def get_relevance_projection_artifact(subject_id: UUID, request: Request) -> dict[str, Any]:
    return await _artifact_view(
        request, subject_id, ProductionArtifactStage.RELEVANCE_PROJECTION.value
    )


@router.get("/subjects/{subject_id}/production/artifacts/synthesis")
async def get_synthesis_artifact(subject_id: UUID, request: Request) -> dict[str, Any]:
    return await _artifact_view(request, subject_id, "synthesis")


@router.get("/subjects/{subject_id}/production/artifacts/editorial_enrichment")
async def get_editorial_enrichment_artifact(subject_id: UUID, request: Request) -> dict[str, Any]:
    return await _artifact_view(
        request, subject_id, ProductionArtifactStage.EDITORIAL_ENRICHMENT.value
    )


@router.get("/subjects/{subject_id}/production/artifacts/editorial_enrichment/{artifact_id}")
async def get_editorial_enrichment_artifact_version(
    subject_id: UUID,
    artifact_id: UUID,
    request: Request,
) -> dict[str, Any]:
    async with request.app.state.uow_factory() as uow:
        artifact = await uow.production_artifacts.get(artifact_id)
        if (
            artifact is None
            or artifact.subject_id != subject_id
            or artifact.stage is not ProductionArtifactStage.EDITORIAL_ENRICHMENT
        ):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "editorial_enrichment_artifact_not_found"},
            )
    store = request.app.state.production_artifact_store
    canonical = None
    canonical_sha256 = None
    if artifact.canonical_blob_id is not None:
        canonical_bytes = await store.read_bytes(artifact.canonical_blob_id)
        canonical_sha256 = hashlib.sha256(canonical_bytes).hexdigest()
        canonical = await store.read_json(artifact.canonical_blob_id)
    return {
        "artifact_id": str(artifact.id),
        "stage": artifact.stage.value,
        "version": artifact.version,
        "input_hash": artifact.input_hash,
        "canonical_sha256": canonical_sha256,
        "status": artifact.status.value,
        "reused": artifact.reused_from_artifact_id is not None,
        "metadata": artifact.metadata,
        "canonical_content": canonical,
    }


@router.post(
    "/subjects/{subject_id}/production/artifacts/editorial_enrichment/revisions",
    response_model=EditorialEnrichmentRevisionResponse,
)
async def revise_editorial_enrichment_artifact(
    subject_id: UUID,
    payload: EditorialEnrichmentRevisionRequest,
    request: Request,
) -> EditorialEnrichmentRevisionResponse:
    service = _production_enrichment_revision_service(request)
    try:
        result = cast(
            EditorialEnrichmentRevisionResult,
            await service.revise(
                subject_id=subject_id,
                base_artifact_id=payload.base_artifact_id,
                base_version=payload.base_version,
                base_input_hash=payload.base_input_hash,
                base_canonical_sha256=payload.base_canonical_sha256,
                element_kind=payload.element_kind,
                element_key=payload.element_key,
                action=payload.action,
                instruction=payload.instruction,
                actor=await _actor_id(request) if hasattr(request, "app") else None,
            ),
        )
    except TargetedEditorialRevisionTransportError as exc:
        raise HTTPException(
            status_code=(
                status.HTTP_503_SERVICE_UNAVAILABLE if exc.retryable else status.HTTP_409_CONFLICT
            ),
            detail=exc.to_json(),
        ) from exc
    except EditorialEnrichmentRevisionConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": exc.code,
                "message": (
                    "L'artifact de base a changé. Rechargez l'enrichissement avant de réessayer."
                ),
            },
        ) from exc
    except EditorialEnrichmentRevisionValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": exc.code, "rejections": exc.rejections},
        ) from exc
    except ValueError as exc:
        code = str(exc) or "editorial_enrichment_revision_invalid"
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": code},
        ) from exc
    if result.artifact.canonical_blob_id is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"code": "editorial_enrichment_revision_artifact_missing"},
        )
    canonical_bytes = await request.app.state.production_artifact_store.read_bytes(
        result.artifact.canonical_blob_id
    )
    return EditorialEnrichmentRevisionResponse(
        outcome=result.outcome.value,
        request_identity=str(result.revision["request_identity"]),
        artifact_id=result.artifact.id,
        artifact_version=result.artifact.version,
        artifact_input_hash=result.artifact.input_hash,
        artifact_canonical_sha256=hashlib.sha256(canonical_bytes).hexdigest(),
        publication_artifact_id=(
            result.publication_artifact.id if result.publication_artifact is not None else None
        ),
        publication_artifact_version=(
            result.publication_artifact.version if result.publication_artifact is not None else None
        ),
        previous_publication_artifact_id=result.previous_publication_artifact_id,
        revision=result.revision,
    )


@router.post(
    "/subjects/{subject_id}/production/artifacts/editorial_enrichment/restore/preview",
    response_model=StaleEnrichmentRestorePreviewResponse,
)
async def preview_restore_stale_editorial_enrichment_blocks(
    subject_id: UUID,
    payload: StaleEnrichmentRestoreRequest,
    request: Request,
) -> StaleEnrichmentRestorePreviewResponse:
    service = _production_enrichment_revision_service(request)
    try:
        preview = await service.preview_restore_stale_enrichment_blocks(
            subject_id=subject_id,
            base_artifact_id=payload.base_artifact_id,
            base_version=payload.base_version,
            base_input_hash=payload.base_input_hash,
            base_canonical_sha256=payload.base_canonical_sha256,
        )
    except EditorialEnrichmentRevisionConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "editorial_enrichment_revision_conflict", "message": str(exc)},
        ) from exc
    except EditorialEnrichmentRevisionValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": exc.code, "rejections": exc.rejections},
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": str(exc) or "editorial_enrichment_restore_invalid"},
        ) from exc
    return StaleEnrichmentRestorePreviewResponse(
        base_artifact_id=preview.base_artifact_id,
        base_version=preview.base_version,
        base_input_hash=preview.base_input_hash,
        base_canonical_sha256=preview.base_canonical_sha256,
        restorable_blocks=[dict(item) for item in preview.restorable_blocks],
        non_restorable_blocks=[dict(item) for item in preview.non_restorable_blocks],
    )


@router.post(
    "/subjects/{subject_id}/production/artifacts/editorial_enrichment/restore",
    response_model=StaleEnrichmentRestoreResponse,
)
async def restore_stale_editorial_enrichment_blocks(
    subject_id: UUID,
    payload: StaleEnrichmentRestoreRequest,
    request: Request,
) -> StaleEnrichmentRestoreResponse:
    service = _production_enrichment_revision_service(request)
    try:
        result = await service.restore_stale_enrichment_blocks(
            subject_id=subject_id,
            base_artifact_id=payload.base_artifact_id,
            base_version=payload.base_version,
            base_input_hash=payload.base_input_hash,
            base_canonical_sha256=payload.base_canonical_sha256,
            actor=await _actor_id(request),
        )
    except EditorialEnrichmentRevisionConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "editorial_enrichment_revision_conflict", "message": str(exc)},
        ) from exc
    except EditorialEnrichmentRevisionValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": exc.code, "rejections": exc.rejections},
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": str(exc) or "editorial_enrichment_restore_invalid"},
        ) from exc
    if result.artifact.canonical_blob_id is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"code": "editorial_enrichment_restore_artifact_missing"},
        )
    canonical_bytes = await request.app.state.production_artifact_store.read_bytes(
        result.artifact.canonical_blob_id
    )
    return StaleEnrichmentRestoreResponse(
        artifact_id=result.artifact.id,
        artifact_version=result.artifact.version,
        artifact_input_hash=result.artifact.input_hash,
        artifact_canonical_sha256=hashlib.sha256(canonical_bytes).hexdigest(),
        publication_artifact_id=result.publication_artifact.id,
        publication_artifact_version=result.publication_artifact.version,
        revision=result.revision,
        restored_blocks=[dict(item) for item in result.restorable_blocks],
    )


def _targeted_revision_domain_request(
    subject_id: UUID,
    payload: TargetedEditorialRevisionRequestBody,
    requester: str,
) -> TargetedEditorialRevisionRequest:
    return TargetedEditorialRevisionRequest(
        subject_id=subject_id,
        base_artifact_id=payload.base_artifact_id,
        base_version=payload.base_version,
        base_input_hash=payload.base_input_hash,
        base_canonical_sha256=payload.base_canonical_sha256,
        target=TargetedEditorialRevisionTarget(
            kind=payload.target.kind,
            stable_ids=tuple(payload.target.stable_ids),
            parent_id=payload.target.parent_id,
            anchor_id=payload.target.anchor_id,
            insert_after=payload.target.insert_after,
            element_kind=payload.target.element_kind,
            element_key=payload.target.element_key,
            placement=(
                TargetedEditorialRevisionPlacement(
                    kind=payload.target.placement.kind,
                    section_id=payload.target.placement.section_id,
                )
                if payload.target.placement is not None
                else None
            ),
            occurrence_ordinal=payload.target.occurrence_ordinal,
        ),
        operation=payload.operation,
        instruction=payload.instruction,
        mode=payload.mode,
        requester=requester,
        source_addition_request_id=payload.source_addition_request_id,
        source_additions_hash=(
            str(payload.source_additions_hash)
            if payload.source_additions_hash is not None
            else None
        ),
        before_hash=str(payload.before_hash) if payload.before_hash is not None else None,
    )


async def _require_current_source_addition_run(
    request: Request, subject_id: UUID, production_run_id: UUID
) -> None:
    async with request.app.state.uow_factory() as uow:
        run = await uow.production_runs.get_current_for_subject(subject_id)
    if run is None or run.id != production_run_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "source_addition_run_not_current"},
        )


@router.post("/subjects/{subject_id}/production/source-additions/candidates")
async def record_source_addition_candidate(
    subject_id: UUID, payload: SourceAdditionCandidateRequest, request: Request
) -> dict[str, Any]:
    await _require_current_source_addition_run(request, subject_id, payload.production_run_id)
    service = _production_source_addition_service(request)
    try:
        addition = await service.record_candidate(
            production_run_id=payload.production_run_id,
            request_id=payload.request_id,
            url=payload.url,
            origin=payload.origin,
            title=payload.title,
            publisher=payload.publisher,
            published_at=payload.published_at,
            kind=payload.kind,
            tier=payload.tier,
            role=payload.role,
            editorial_role=payload.editorial_role,
            extraction_intent=payload.extraction_intent,
        )
    except SourceAdditionConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except (SourceAdditionError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": str(exc) or "source_addition_candidate_invalid"},
        ) from exc
    return {"addition": source_addition_to_json(addition)}


@router.post("/subjects/{subject_id}/production/source-additions/select")
async def select_source_addition(
    subject_id: UUID, payload: SourceAdditionSelectionRequest, request: Request
) -> dict[str, Any]:
    await _require_current_source_addition_run(request, subject_id, payload.production_run_id)
    service = _production_source_addition_service(request)
    try:
        addition = await service.select(
            production_run_id=payload.production_run_id,
            request_id=payload.request_id,
            url=payload.url,
            criterion=payload.criterion,
            actor_id=await _actor_id(request),
            criterion_version=payload.criterion_version,
        )
    except SourceAdditionConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except (SourceAdditionError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": str(exc) or "source_addition_selection_invalid"},
        ) from exc
    return {"addition": source_addition_to_json(addition)}


@router.post("/subjects/{subject_id}/production/source-additions/acquire")
async def acquire_source_addition(
    subject_id: UUID, payload: SourceAdditionAcquireRequest, request: Request
) -> dict[str, Any]:
    await _require_current_source_addition_run(request, subject_id, payload.production_run_id)
    manual_content = None
    if payload.manual_content_base64 is not None:
        try:
            manual_content = base64.b64decode(payload.manual_content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={"code": "source_addition_manual_archive_base64_invalid"},
            ) from exc
    service = _production_source_addition_service(request)
    try:
        result = await service.acquire(
            production_run_id=payload.production_run_id,
            request_id=payload.request_id,
            url=payload.url,
            job_id=payload.job_id,
            manual_content=manual_content,
            declared_mime_type=payload.declared_mime_type,
            final_url=payload.final_url,
        )
    except SourceAdditionConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except (SourceAdditionError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": str(exc) or "source_addition_acquisition_invalid"},
        ) from exc
    return {
        "addition": source_addition_to_json(result.addition),
        "model_calls": result.model_calls,
        "reused_checkpoints": result.reused_checkpoints,
        "promotion_plan": promotion_plan_to_json(result.promotion_plan),
        "refusal": (
            {
                "code": result.refusal.code.value,
                "recommended_restart_stage": (
                    result.refusal.recommended_restart_stage.value
                    if result.refusal.recommended_restart_stage is not None
                    else None
                ),
                "reason": result.refusal.reason,
                "details": dict(result.refusal.details),
            }
            if result.refusal is not None
            else None
        ),
    }


@router.post("/subjects/{subject_id}/production/source-additions/promote")
async def promote_source_additions_for_routing(
    subject_id: UUID,
    payload: SourceAdditionPromotionRequest,
    request: Request,
) -> dict[str, Any]:
    await _require_current_source_addition_run(request, subject_id, payload.production_run_id)
    uow_factory = request.app.state.uow_factory
    async with uow_factory() as uow:
        initial = await uow.production_runs.get_current_for_subject(subject_id)
        if initial is None or initial.id != payload.production_run_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "source_addition_run_not_current"},
            )
        should_resume = (
            initial.status is ProductionRunStatus.NEEDS_REVIEW
            and initial.error_code == "publication_routing_needs_review"
        )

    expected_base_artifacts = {
        ProductionArtifactStage(item.stage): (item.artifact_id, item.canonical_sha256)
        for item in payload.base_artifacts
    }
    try:
        promoted, decision = await _production_source_addition_service(request).promote_for_routing(
            production_run_id=payload.production_run_id,
            request_id=payload.request_id,
            expected_pipeline_generation=payload.expected_pipeline_generation,
            expected_base_artifacts=expected_base_artifacts,
            manifest_hash=payload.manifest_hash,
        )
    except SourceAdditionPromotionBlockedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": exc.code,
                "blockers": [
                    {
                        "repair_key": item.repair_key or None,
                        "criticality": item.criticality.value,
                        "criticality_reason": item.criticality_reason.value,
                        "failure_code": item.failure_code,
                    }
                    for item in exc.blockers
                ],
            },
        ) from exc
    except SourceAdditionConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except (SourceAdditionError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": str(exc) or "source_addition_promotion_invalid"},
        ) from exc

    resumed, resume = (
        await _resume_routing_blocked_run(
            request,
            run_id=payload.production_run_id,
            decision=decision,
            expected_generation=payload.expected_pipeline_generation,
        )
        if should_resume
        else (False, None)
    )
    plan = promoted.promotion_plan
    if plan is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"code": "source_addition_promotion_plan_missing"},
        )
    projected_by_stage = {item.stage: item for item in plan.projected_artifacts}
    async with uow_factory() as uow:
        current = await uow.production_runs.get(payload.production_run_id)
        if current is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "source_addition_run_missing_after_promotion"},
            )
        routing = await _production_routing_view(uow, current)
    return {
        "production_run_id": str(payload.production_run_id),
        "request_id": str(payload.request_id),
        "source_additions_hash": promoted.source_additions_hash,
        "already_promoted": promoted.already_promoted,
        "artifacts": [
            {
                "stage": artifact.stage.value,
                "artifact_id": str(artifact.id),
                "version": artifact.version,
                "input_hash": artifact.input_hash,
                "canonical_sha256": projected_by_stage[artifact.stage].canonical_sha256,
            }
            for artifact in promoted.artifacts
        ],
        "routing": routing.model_dump(mode="json"),
        "resumed": resumed,
        "resume": resume,
    }


@router.post(
    "/subjects/{subject_id}/production/artifacts/synthesis/revisions/preview",
    response_model=TargetedEditorialRevisionPreviewResponse,
)
async def preview_targeted_synthesis_revision(
    subject_id: UUID,
    payload: TargetedEditorialRevisionRequestBody,
    request: Request,
) -> TargetedEditorialRevisionPreviewResponse:
    service = _production_synthesis_revision_service(request)
    domain_request = _targeted_revision_domain_request(
        subject_id, payload, await _actor_id(request)
    )
    try:
        preview = await service.preview(domain_request)
    except TargetedEditorialRevisionTransportError as exc:
        raise HTTPException(
            status_code=(
                status.HTTP_503_SERVICE_UNAVAILABLE if exc.retryable else status.HTTP_409_CONFLICT
            ),
            detail=exc.to_json(),
        ) from exc
    except TargetedEditorialRevisionConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except SourceAdditionConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except SourceAdditionError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": str(exc) or "targeted_synthesis_revision_invalid"},
        ) from exc
    return TargetedEditorialRevisionPreviewResponse(
        base_artifact_id=preview.base_artifact_id,
        base_version=preview.base_version,
        base_input_hash=preview.base_input_hash,
        base_canonical_sha256=preview.base_canonical_sha256,
        target_path=preview.target_path,
        stages_preserved=list(preview.stages_preserved),
        stages_invalidated=list(preview.stages_invalidated),
        stages_conditionally_rebased=list(preview.stages_conditionally_rebased),
        source_extension=preview.source_extension,
        expected_model_calls=preview.expected_model_calls,
        enrichment_rebase=preview.enrichment_rebase,
        before_hash=preview.before_hash,
        source_additions=[dict(item) for item in preview.source_additions],
        source_additions_hash=preview.source_additions_hash,
        source_addition_ready=preview.source_addition_ready,
        source_addition_blockers=[dict(item) for item in preview.source_addition_blockers],
        expected_model_calls_by_stage=(
            {key: dict(value) for key, value in preview.expected_model_calls_by_stage.items()}
            if preview.expected_model_calls_by_stage is not None
            else None
        ),
        stages_rebased=list(preview.stages_rebased),
        historical_artifacts_preserved=preview.historical_artifacts_preserved,
        refusal=preview.refusal.to_json() if preview.refusal is not None else None,
    )


@router.post(
    "/subjects/{subject_id}/production/artifacts/synthesis/revisions",
    response_model=TargetedEditorialRevisionResponse,
)
async def revise_synthesis_artifact(
    subject_id: UUID,
    payload: TargetedEditorialRevisionRequestBody,
    request: Request,
) -> TargetedEditorialRevisionResponse:
    service = _production_synthesis_revision_service(request)
    domain_request = _targeted_revision_domain_request(
        subject_id, payload, await _actor_id(request)
    )
    try:
        result = await service.revise(domain_request)
    except TargetedEditorialRevisionTransportError as exc:
        raise HTTPException(
            status_code=(
                status.HTTP_503_SERVICE_UNAVAILABLE if exc.retryable else status.HTTP_409_CONFLICT
            ),
            detail=exc.to_json(),
        ) from exc
    except TargetedEditorialRevisionConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except SourceAdditionConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except TargetedSynthesisRevisionValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": exc.code, "reason_code": exc.reason_code, **exc.details},
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": str(exc) or "targeted_synthesis_revision_invalid"},
        ) from exc

    artifact = result.artifact
    canonical_hash = None
    if artifact is not None:
        if artifact.canonical_blob_id is None:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={"code": "targeted_synthesis_revision_artifact_missing"},
            )
        canonical = await request.app.state.production_artifact_store.read_bytes(
            artifact.canonical_blob_id
        )
        canonical_hash = hashlib.sha256(canonical).hexdigest()
    return TargetedEditorialRevisionResponse(
        request_identity=(
            str(result.revision["request_identity"]) if result.revision is not None else None
        ),
        artifact_id=artifact.id if artifact is not None else None,
        artifact_version=artifact.version if artifact is not None else None,
        artifact_input_hash=artifact.input_hash if artifact is not None else None,
        artifact_canonical_sha256=canonical_hash,
        publication_artifact_id=(
            result.publication_artifact.id if result.publication_artifact is not None else None
        ),
        revision=result.revision,
        refusal=result.refusal.to_json() if result.refusal is not None else None,
    )


@router.get(
    "/production/artifacts/{artifact_id}/revision-lineage",
    response_model=TargetedEditorialRevisionLineageResponse,
)
async def get_targeted_synthesis_revision_lineage(
    artifact_id: UUID, request: Request
) -> TargetedEditorialRevisionLineageResponse:
    service = _production_synthesis_revision_service(request)
    try:
        lineage = await service.lineage(artifact_id)
    except ValueError as exc:
        code = str(exc) or "targeted_synthesis_revision_lineage_invalid"
        raise HTTPException(
            status_code=(
                status.HTTP_404_NOT_FOUND
                if code == "targeted_synthesis_revision_artifact_not_found"
                else status.HTTP_422_UNPROCESSABLE_CONTENT
            ),
            detail={"code": code},
        ) from exc
    return TargetedEditorialRevisionLineageResponse(**lineage)


@router.get("/subjects/{subject_id}/production/artifacts/publication")
async def get_publication_artifact(subject_id: UUID, request: Request) -> dict[str, Any]:
    return await _artifact_view(request, subject_id, ProductionArtifactStage.PUBLICATION.value)


@router.get("/subjects/{subject_id}/production/artifacts/publication/{artifact_id}")
async def get_publication_artifact_version(
    subject_id: UUID,
    artifact_id: UUID,
    request: Request,
) -> dict[str, Any]:
    async with request.app.state.uow_factory() as uow:
        run = await uow.production_runs.get_current_for_subject(subject_id)
        artifact = await uow.production_artifacts.get(artifact_id)
        if (
            run is None
            or artifact is None
            or artifact.stage is not ProductionArtifactStage.PUBLICATION
            or artifact.subject_id != subject_id
            or artifact.production_run_id != run.id
        ):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "publication_artifact_not_found"},
            )
        current_artifact = await current_publication_artifact(uow.production_artifacts, run.id)
        is_historical = current_artifact is None or current_artifact.id != artifact.id
        routing_decision = await get_adopted_production_routing_decision(uow=uow, run=run)

    canonical = None
    canonical_sha256 = None
    store = getattr(request.app.state, "production_artifact_store", None)
    if store is not None and artifact.canonical_blob_id is not None:
        canonical_bytes = await store.read_bytes(artifact.canonical_blob_id)
        canonical_sha256 = hashlib.sha256(canonical_bytes).hexdigest()
        canonical = await store.read_json(artifact.canonical_blob_id)
    publication_kind, _routing_hash = resolve_publication_kind(routing_decision, canonical)
    reason = publication_read_only_reason(
        canonical,
        publication_kind,
        ambiguous_kind=publication_kind_is_ambiguous(routing_decision, canonical),
        historical=is_historical,
    )
    return {
        "artifact_id": str(artifact.id),
        "production_run_id": str(artifact.production_run_id),
        "subject_id": str(artifact.subject_id),
        "stage": artifact.stage.value,
        "version": artifact.version,
        "input_hash": artifact.input_hash,
        "canonical_sha256": canonical_sha256,
        "status": artifact.status.value,
        "reused": artifact.reused_from_artifact_id is not None,
        "reused_from_artifact_id": (
            str(artifact.reused_from_artifact_id)
            if artifact.reused_from_artifact_id is not None
            else None
        ),
        "metadata": artifact.metadata,
        "publication_kind": publication_kind.value if publication_kind is not None else None,
        "read_only_reason": reason.value if reason is not None else None,
        "canonical_content": canonical,
    }


@router.post("/subjects/{subject_id}/production/artifacts/publication/text-correction")
async def correct_publication_text(
    subject_id: UUID,
    request: Request,
    payload: PublicationTextCorrectionPayload,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    if idempotency_key is None or not idempotency_key.strip() or len(idempotency_key) > 128:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "production_idempotency_key_required"},
        )
    service = PublicationTextCorrectionService(
        uow_factory=request.app.state.uow_factory,
        artifact_store=request.app.state.production_artifact_store,
    )
    command = PublicationTextCorrectionCommand(
        subject_id=subject_id,
        artifact_id=payload.artifact_id,
        artifact_version=payload.artifact_version,
        artifact_input_hash=payload.artifact_input_hash,
        artifact_sha256=payload.artifact_sha256,
        field_path=payload.field_path,
        expected_text=payload.expected_text,
        replacement_text=payload.replacement_text,
        replacement_spans=(
            tuple(SemanticTextSpanV1(span.role, span.text) for span in payload.replacement_spans)
            if payload.replacement_spans is not None
            else None
        ),
        actor_id=await _actor_id(request),
        reason=payload.reason,
        idempotency_key=idempotency_key.strip(),
    )
    try:
        result = await service.correct(command)
    except PublicationTextCorrectionError as exc:
        status_code = {
            PublicationTextCorrectionErrorCode.ARTIFACT_NOT_FOUND: status.HTTP_404_NOT_FOUND,
            PublicationTextCorrectionErrorCode.INVALID_ARTIFACT: status.HTTP_409_CONFLICT,
            PublicationTextCorrectionErrorCode.STALE_ARTIFACT: status.HTTP_409_CONFLICT,
            PublicationTextCorrectionErrorCode.CANONICAL_SHA_MISMATCH: status.HTTP_409_CONFLICT,
            PublicationTextCorrectionErrorCode.EXPECTED_TEXT_MISMATCH: status.HTTP_409_CONFLICT,
            PublicationTextCorrectionErrorCode.FIELD_NOT_TEXT: (
                status.HTTP_422_UNPROCESSABLE_CONTENT
            ),
            PublicationTextCorrectionErrorCode.SEMANTIC_SPAN_CONFLICT: (
                status.HTTP_422_UNPROCESSABLE_CONTENT
            ),
            PublicationTextCorrectionErrorCode.REPLACEMENT_SPANS_INVALID: (
                status.HTTP_422_UNPROCESSABLE_CONTENT
            ),
            PublicationTextCorrectionErrorCode.DOCUMENT_INVALID: (
                status.HTTP_422_UNPROCESSABLE_CONTENT
            ),
            PublicationTextCorrectionErrorCode.PUBLICATION_QA_UNAVAILABLE: (
                status.HTTP_409_CONFLICT
            ),
            PublicationTextCorrectionErrorCode.PUBLICATION_QA_FAILED: (
                status.HTTP_422_UNPROCESSABLE_CONTENT
            ),
            PublicationTextCorrectionErrorCode.NO_CHANGE: status.HTTP_422_UNPROCESSABLE_CONTENT,
            PublicationTextCorrectionErrorCode.IDEMPOTENCY_CONFLICT: status.HTTP_409_CONFLICT,
        }[exc.code]
        raise HTTPException(
            status_code=status_code,
            detail={"code": exc.code.value},
        ) from exc
    except ProductionReuseStorageUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": exc.code},
        ) from exc
    return result.to_payload()


@router.get("/production/runs/{run_id}/artifacts/publication")
async def get_run_publication_artifact(run_id: UUID, request: Request) -> dict[str, Any]:
    return await _artifact_view_for_run(request, run_id, ProductionArtifactStage.PUBLICATION.value)


_BATCH_ERROR_STATUS = {
    "production_idempotency_key_required": status.HTTP_422_UNPROCESSABLE_CONTENT,
    "production_subject_ids_required": status.HTTP_422_UNPROCESSABLE_CONTENT,
    "production_subject_ids_duplicate": status.HTTP_422_UNPROCESSABLE_CONTENT,
    "edition_not_found": status.HTTP_404_NOT_FOUND,
    "production_subject_not_found": status.HTTP_404_NOT_FOUND,
}


@router.post("/editions/{edition_id}/production/batches")
async def start_edition_production(
    edition_id: UUID,
    request: Request,
    body: StartEditionProductionRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> BatchStatus:
    if idempotency_key is None or not idempotency_key.strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "production_idempotency_key_required"},
        )
    uow_factory, jobs, dispatcher = _runtime(request)
    del jobs, dispatcher
    service = ProductionBatchService(uow_factory, _production_pacing(request))
    actor_id = await _actor_id(request)

    try:
        result = await service.create(
            edition_id=edition_id,
            subject_ids=body.subject_ids,
            idempotency_key=idempotency_key,
            actor_id=actor_id,
            correlation_id=get_correlation_id(),
        )
    except ProductionBatchConflictError as e:
        raise HTTPException(
            status_code=_BATCH_ERROR_STATUS.get(e.code, status.HTTP_409_CONFLICT),
            detail={"code": e.code, "subject_ids": [str(item) for item in e.subject_ids]},
        ) from e

    await ensure_initial_dispatch(request, result.batch.id, actor_id=actor_id)

    async with uow_factory() as uow:
        persisted_batch = await uow.edition_production_batches.get(result.batch.id)
        return await _batch_status_view(uow, persisted_batch or result.batch)


@router.get("/editions/{edition_id}/production")
async def get_edition_production(
    edition_id: UUID,
    request: Request,
) -> ProductionBoard:
    uow_factory, _, _ = _runtime(request)

    async with uow_factory() as uow:
        edition = await uow.editions.get(edition_id)
        if edition is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No edition found for {edition_id}",
            )
        active_batch = await uow.edition_production_batches.get_active_for_edition(edition_id)
        recent_batches = await uow.edition_production_batches.list_recent_for_edition(
            edition_id, 10
        )
        origins = await uow.subject_discovery_origins.list_for_edition(edition_id)
        runs = await uow.production_runs.list_for_edition(edition_id)
        runs_by_subject: dict[UUID, list[ProductionRun]] = {}
        for run in runs:
            runs_by_subject.setdefault(run.subject_id, []).append(run)

        latest_runs = [
            max(subject_runs, key=lambda run: (run.run_number, run.created_at))
            for subject_runs in runs_by_subject.values()
            if subject_runs
        ]
        activity_by_subject = await _production_activity_for_runs(uow, latest_runs)

        subjects: list[ProductionSubject] = []
        archived = edition.state is EditionStatus.ARCHIVED
        for origin in origins:
            if origin.edition_id != edition_id:
                continue
            subject = await uow.subjects.get(origin.subject_id)
            if subject is None or subject.edition_id != edition_id:
                continue
            subject_runs = sorted(
                runs_by_subject.get(subject.id, []),
                key=lambda run: (run.run_number, run.created_at),
                reverse=True,
            )
            latest = subject_runs[0] if subject_runs else None
            active = next(
                (
                    run
                    for run in subject_runs
                    if run.status in {ProductionRunStatus.QUEUED, ProductionRunStatus.RUNNING}
                ),
                None,
            )
            reason = (
                "production_edition_archived"
                if archived
                else "production_batch_active"
                if active_batch is not None
                else "production_subject_active"
                if active is not None
                else None
            )
            subjects.append(
                ProductionSubject(
                    subject_id=str(subject.id),
                    title=subject.title,
                    tlp=subject.tlp.value,
                    latest_run_id=str(latest.id) if latest else None,
                    latest_run_number=latest.run_number if latest else None,
                    latest_status=latest.status if latest else None,
                    latest_stage=latest.current_stage if latest else None,
                    active_run_id=str(active.id) if active else None,
                    can_start=reason is None,
                    blocking_reason=reason,
                    activity=activity_by_subject.get(subject.id)
                    or ProductionActivityView(
                        kind="idle", stage=latest.current_stage if latest else None
                    ),
                    routing=(
                        await _production_routing_view(uow, latest)
                        if latest is not None
                        else _not_yet_production_routing_view()
                    ),
                )
            )
        return ProductionBoard(
            edition_id=str(edition_id),
            active_batch=(
                await _batch_status_view(uow, active_batch, activity_by_subject=activity_by_subject)
                if active_batch
                else None
            ),
            subjects=subjects,
            recent_batches=[
                await _batch_status_view(uow, batch, activity_by_subject=activity_by_subject)
                for batch in recent_batches
            ],
        )


@router.post("/editions/{edition_id}/production/{batch_id}/pause")
async def pause_edition_batch(
    edition_id: UUID,
    batch_id: UUID,
    request: Request,
) -> dict[str, Any]:
    uow_factory, _, _ = _runtime(request)
    actor_id = await _actor_id(request)
    service = ProductionBatchService(uow_factory, _production_pacing(request))
    try:
        result = await service.pause_batch_with_result(
            edition_id,
            batch_id,
            actor_id=actor_id,
        )
    except EditionProductionBatchNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Batch {batch_id} not found",
        ) from exc
    except EditionProductionBatchOwnershipError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except StaleEditionProductionBatchError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "stale_production_batch", "message": str(exc)},
        ) from exc
    except ProductionBatchPauseConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "status": exc.status.value},
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": str(exc)},
        ) from exc

    diagnostics = getattr(request.app.state, "production_diagnostics", None)
    if diagnostics is not None:
        run_id, subject_id = await _batch_diagnostics_identity(uow_factory, batch_id)
        diagnostics.record(
            event="production.batch_paused",
            run_id=run_id,
            subject_id=subject_id,
            batch_id=result.batch.id,
            edition_id=edition_id,
            actor_id=actor_id,
            changed=result.changed,
            phase=result.batch.phase.value,
        )
    return {
        "action": "pause",
        "batch_id": str(result.batch.id),
        "status": result.batch.status.value,
        "paused_at": result.batch.paused_at.isoformat() if result.batch.paused_at else None,
        "paused_by": result.batch.paused_by,
        "changed": result.changed,
    }


@router.post("/editions/{edition_id}/production/{batch_id}/resume")
async def resume_edition_batch(
    edition_id: UUID,
    batch_id: UUID,
    request: Request,
) -> dict[str, Any]:
    uow_factory, _, _ = _runtime(request)
    actor_id = await _actor_id(request)
    service = ProductionBatchService(uow_factory, _production_pacing(request))
    try:
        result = await service.resume_batch_with_result(edition_id, batch_id)
    except EditionProductionBatchNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Batch {batch_id} not found",
        ) from exc
    except EditionProductionBatchOwnershipError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except StaleEditionProductionBatchError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "stale_production_batch", "message": str(exc)},
        ) from exc
    except ProductionBatchPauseConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "status": exc.status.value},
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": str(exc)},
        ) from exc

    # Dispatch is repeated for an idempotent replay. The stage key is the
    # existing job identity, so this repairs a lost post-commit dispatch
    # without creating a second model submission.
    await _dispatch_resumed_batch(request, batch_id, actor_id=actor_id)
    async with uow_factory() as uow:
        persisted_batch = await uow.edition_production_batches.get(batch_id)
    if persisted_batch is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Batch {batch_id} not found",
        )
    diagnostics = getattr(request.app.state, "production_diagnostics", None)
    if diagnostics is not None:
        run_id, subject_id = await _batch_diagnostics_identity(uow_factory, batch_id)
        diagnostics.record(
            event="production.batch_resumed",
            run_id=run_id,
            subject_id=subject_id,
            batch_id=result.batch.id,
            edition_id=edition_id,
            actor_id=actor_id,
            changed=result.changed,
            phase=persisted_batch.phase.value,
        )
    return {
        "action": "resume",
        "batch_id": str(result.batch.id),
        "status": persisted_batch.status.value,
        "changed": result.changed,
    }


@router.post("/editions/{edition_id}/production/{batch_id}/cancel")
async def cancel_edition_batch(
    edition_id: UUID,
    batch_id: UUID,
    request: Request,
) -> dict[str, Any]:
    uow_factory, jobs, _ = _runtime(request)
    actor_id = await _actor_id(request)

    service = ProductionBatchService(uow_factory, _production_pacing(request))
    try:
        cancellation = await service.cancel_batch_with_result(
            edition_id,
            batch_id,
            actor_id=actor_id,
            correlation_id=get_correlation_id(),
        )
    except EditionProductionBatchNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Batch {batch_id} not found",
        ) from exc
    except EditionProductionBatchOwnershipError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        ) from exc
    except StaleEditionProductionBatchError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "stale_production_batch",
                "message": str(exc),
            },
        ) from exc
    except ProductionBatchCancellationConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": exc.code,
                "message": str(exc),
                "status": exc.status.value,
            },
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": str(exc)},
        ) from exc

    await _cancel_non_terminal_run_jobs(
        jobs,
        cancellation.cancelled_runs,
        actor_id=actor_id,
    )

    return {
        "action": "cancel",
        "batch_id": str(cancellation.batch.id),
        "status": cancellation.batch.status.value,
        "edition_state": cancellation.edition.state.value,
        "edition_version": cancellation.edition.version,
    }
