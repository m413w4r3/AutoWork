from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import date, datetime, timedelta
from types import TracebackType
from typing import TYPE_CHECKING, Any, Protocol, Self
from uuid import UUID

from cti_app.application.investigation_persistence import (
    AgentSessionRepository,
    AnalystOpinionRepository,
    EvidenceObservationRepository,
    FindingRepository,
    InvestigationBudgetRepository,
    InvestigationEnvelopeRepository,
    InvestigationHandoffRepository,
    InvestigationPlanRepository,
    InvestigationTaskRepository,
    NoteProposalRepository,
    SampleAssociationRepository,
    ToolInvocationRepository,
    WorkContributionRepository,
    WorkspaceBindingRepository,
    WorkspaceFileEventRepository,
    WorkspaceFileRevisionRepository,
    WorkspaceNoteAnnotationRepository,
    WorkspaceScreenshotRepository,
    WorkspaceSyncCursorRepository,
)
from cti_app.application.investigation_persistence import (
    DetectionCandidateRepository as InvestigationDetectionCandidateRepository,
)
from cti_app.application.investigation_state import InvestigationStateRepository
from cti_app.application.production_read_model import BatchStatusReadRepository
from cti_app.domain.analysis import SampleFeatureSetV1
from cti_app.domain.blobs import BlobRecord
from cti_app.domain.capabilities import CapabilitySet
from cti_app.domain.code_features import CodeFeatureSet
from cti_app.domain.collection import (
    Claim,
    CollectionAttempt,
    CollectionPolicySnapshot,
    DerivedArtifact,
    Indicator,
    RejectedModelProposal,
    SourceCollection,
)
from cti_app.domain.discovery import (
    DiscoveryBatch,
    DiscoveryCandidate,
    DiscoveryRun,
    DiscoveryRunInputMode,
)
from cti_app.domain.discovery_cumulative import (
    DiscoveryIntake,
    DiscoveryMergeRun,
    DiscoverySnapshot,
    DiscoverySubjectIdentity,
    SubjectContribution,
    SubjectMergeEvent,
)
from cti_app.domain.edition_publication import (
    EditionRelease,
    PublicationManifest,
    PublicationManifestEntryV1,
    PublicationManifestEntryV2,
    PublicationManifestExclusionV1,
)
from cti_app.domain.edition_render import EditionRender
from cti_app.domain.editions import Edition, EditionAuditEvent, EditionStatus
from cti_app.domain.editorial import AnalystDecision, HumanDecision
from cti_app.domain.editorial_bridge_generation_slot import (
    BridgeGenerationPreviousOutcome,
    BridgeGenerationSlot,
    BridgeGenerationSlotAcquireResult,
)
from cti_app.domain.editorial_draft import EditorialDraft
from cti_app.domain.editorial_proposal import (
    EditorialProposal,
    EditorialProposalEvent,
    EditorialProposalModelRun,
    EditorialProposalState,
)
from cti_app.domain.editorial_proposal_impact import (
    EditorialProposalImpact,
    EditorialProposalImpactState,
)
from cti_app.domain.editorial_thread import (
    EditorialBridgeStatus,
    EditorialThread,
    EditorialThreadEvent,
    EditorialThreadEventKind,
    EditorialThreadJob,
    EditorialThreadJobState,
    EditorialThreadReconciliationOutcome,
    EditorialThreadRecord,
)
from cti_app.domain.entities import ProvenanceEvent, Sample, SourceDocument, Subject
from cti_app.domain.goodware import GoodwareBaseline, GoodwareIndexArtifact, GoodwareSource
from cti_app.domain.invariants import (
    CandidateInvariant,
    FeatureMeasurements,
    InvariantCategory,
    InvariantProvenance,
    InvariantRejection,
    InvariantRejectionCause,
    InvariantStatus,
    InvariantTransition,
    InvariantType,
    ResolvedFeature,
)
from cti_app.domain.jobs import Job, JobEvent, JobOperationalMetrics
from cti_app.domain.media_assets import MediaAssetManifest
from cti_app.domain.model_conversations import (
    ConversationPurpose,
    ConversationStatus,
    ModelConversation,
    ModelConversationTurn,
)
from cti_app.domain.model_runs import ModelOutputRejection, ModelProvider, ModelRun
from cti_app.domain.production import (
    AnalystInputPack,
    AnalystInvestigation,
    EditionProductionBatch,
    EditionProductionBatchItem,
    ProductionArtifact,
    ProductionInputSnapshot,
    ProductionRepairCorrection,
    ProductionRepairDecision,
    ProductionReuseInvalidation,
    ProductionRun,
    SampleAcquisitionAttempt,
    SampleAcquisitionDispatchAttempt,
    SampleAcquisitionDispatchState,
    SourceExtraction,
)
from cti_app.domain.production_routing import ProductionRoutingDecisionV1
from cti_app.domain.production_source_additions import SourceAdditionJournalEntryV1
from cti_app.domain.publication_render import PublicationRender
from cti_app.domain.publication_review import PublicationReviewDecision
from cti_app.domain.reference_corpus import ReferenceMember, ReferenceMemberDispute
from cti_app.domain.retrohunt import RetrohuntReservation
from cti_app.domain.selection import (
    SelectionDecision,
    SelectionIdempotencyRecord,
    SubjectDiscoveryOrigin,
)
from cti_app.domain.source_media import SourceMediaRecord
from cti_app.domain.typst_render import TypstRenderAcquisition
from cti_app.domain.virustotal import VirusTotalFileView, VirusTotalObservation


class ActiveSubjectProductionRunConflictError(RuntimeError):
    """The database rejected a second active run for one subject."""


class ProductionRoutingDecisionConflictError(RuntimeError):
    """One routing input identity produced contradictory immutable decisions."""


class StaleProductionRoutingGenerationError(RuntimeError):
    """A routing decision no longer targets the run's current generation."""


class StaleProductionRunVersionError(RuntimeError):
    """A production run write used an obsolete optimistic-lock version."""


PRODUCTION_ROUTING_DECISION_STALE_CODE = "production_routing_decision_stale"


class StaleProductionRoutingDecisionError(RuntimeError):
    """A worker result was built for a route the run no longer adopts."""


if TYPE_CHECKING:
    from cti_app.application.edition_composition import (
        EditionCompositionEventRepository,
        EditionCompositionRepository,
    )
    from cti_app.application.edition_review import EditionReviewReadRepository
    from cti_app.application.editorial_workspace.registry import WorkspaceSnapshotRecord


class BlobRepository(Protocol):
    async def lock_address(self, logical_bucket: str, sha256: str) -> None: ...

    async def add(self, blob: BlobRecord) -> None: ...

    async def add_if_absent(self, blob: BlobRecord) -> BlobRecord: ...

    async def get(self, blob_id: UUID) -> BlobRecord | None: ...

    async def get_many(self, blob_ids: Sequence[UUID]) -> Mapping[UUID, BlobRecord]: ...

    async def get_by_address(self, logical_bucket: str, sha256: str) -> BlobRecord | None: ...

    async def count_references(self, blob_id: UUID) -> int: ...

    async def delete(self, blob_id: UUID) -> None: ...


class EditorialWorkspaceSnapshotRepository(Protocol):
    async def get_by_pin(
        self, production_run_id: UUID, workspace_pin_hash: str
    ) -> WorkspaceSnapshotRecord | None: ...

    async def get_by_id(self, snapshot_id: UUID) -> WorkspaceSnapshotRecord | None: ...

    async def latest_for_run(self, production_run_id: UUID) -> WorkspaceSnapshotRecord | None: ...

    async def list_for_run(self, production_run_id: UUID) -> Sequence[WorkspaceSnapshotRecord]: ...

    async def append_if_absent(
        self, record: WorkspaceSnapshotRecord
    ) -> WorkspaceSnapshotRecord: ...


class EditorialDraftRepository(Protocol):
    async def lock_for_key(self, subject_id: UUID, occurrence_id: UUID) -> None: ...

    async def get_for_update(
        self, subject_id: UUID, occurrence_id: UUID
    ) -> EditorialDraft | None: ...

    async def save(self, draft: EditorialDraft) -> EditorialDraft: ...

    async def delete(self, draft_id: UUID) -> EditorialDraft | None: ...

    async def delete_for_occurrence(
        self, subject_id: UUID, occurrence_id: UUID
    ) -> Sequence[EditorialDraft]: ...

    async def purge_expired(self, now: datetime, *, limit: int) -> int: ...


class EditorialThreadRepository(Protocol):
    async def get_current_by_occurrence(
        self, subject_id: UUID, production_run_id: UUID, occurrence_id: UUID
    ) -> EditorialThreadRecord | None: ...

    async def get(self, thread_id: UUID) -> EditorialThreadRecord | None: ...

    async def list_previous_sessions(
        self,
        subject_id: UUID,
        production_run_id: UUID,
        occurrence_id: UUID,
        *,
        before_session_number: int,
    ) -> tuple[int, ...]: ...

    async def create_if_absent(self, thread: EditorialThread) -> EditorialThread: ...

    async def append_event(
        self,
        *,
        thread_id: UUID,
        kind: EditorialThreadEventKind,
        actor_id: UUID | None,
        idempotency_key: str,
        request_sha256: str,
        payload_blob_ref: UUID | None = None,
        payload_sha256: str | None = None,
        proposal_id: UUID | None = None,
        model_turn_id: UUID | None = None,
    ) -> EditorialThreadEvent: ...

    async def enqueue_message(
        self,
        *,
        job_id: UUID,
        thread_id: UUID,
        actor_id: UUID,
        idempotency_key: str,
        request_sha256: str,
        payload_blob_ref: UUID,
        payload_sha256: str,
    ) -> tuple[EditorialThreadEvent, EditorialThreadJob, bool]: ...

    async def get_job(self, job_id: UUID) -> EditorialThreadJob | None: ...

    async def get_job_for_update(self, job_id: UUID) -> EditorialThreadJob | None: ...

    async def is_current_worker_lease(
        self, *, job_id: UUID, thread_id: UUID, lease_token: UUID
    ) -> bool: ...

    async def get_job_for_event(self, event_id: UUID) -> EditorialThreadJob | None: ...

    async def latest_job_for_thread(self, thread_id: UUID) -> EditorialThreadJob | None: ...

    async def claim_job(
        self, job_id: UUID, *, lease_token: UUID, lease_duration: timedelta
    ) -> EditorialThreadJob | None: ...

    async def set_job_state(
        self,
        job_id: UUID,
        state: EditorialThreadJobState,
        *,
        lease_token: UUID | None = None,
        lease_until: datetime | None = None,
    ) -> None: ...

    async def set_bridge_status(self, thread_id: UUID, status: EditorialBridgeStatus) -> None: ...

    async def list_dispatchable_jobs(
        self, *, now: datetime, limit: int = 100
    ) -> Sequence[UUID]: ...


class EditorialProposalRepository(Protocol):
    async def list_for_subject(
        self,
        subject_id: UUID,
        *,
        occurrence_id: UUID | None,
        before: tuple[datetime, UUID] | None,
        limit: int,
    ) -> Sequence[EditorialProposal]: ...

    async def lock_adoption_for_run(self, production_run_id: UUID) -> None: ...

    async def get_by_idempotency_key(
        self, subject_id: UUID, actor_id: UUID, idempotency_key: str
    ) -> EditorialProposal | None: ...

    async def add_if_absent(
        self,
        proposal: EditorialProposal,
        *,
        event: EditorialProposalEvent,
        model_run: EditorialProposalModelRun | None,
    ) -> tuple[EditorialProposal, bool]: ...

    async def get_for_occurrence(
        self, subject_id: UUID, occurrence_id: UUID, proposal_id: UUID
    ) -> EditorialProposal | None: ...

    async def get_for_occurrence_for_update(
        self, subject_id: UUID, occurrence_id: UUID, proposal_id: UUID
    ) -> EditorialProposal | None: ...

    async def get_event_by_idempotency(
        self, proposal_id: UUID, idempotency_key: str
    ) -> EditorialProposalEvent | None: ...

    async def list_proposed_for_run_for_update(
        self, production_run_id: UUID
    ) -> Sequence[EditorialProposal]: ...

    async def list_proposed_variants_for_update(
        self, variant_group_id: UUID
    ) -> Sequence[EditorialProposal]: ...

    async def transition_if_current(
        self,
        *,
        subject_id: UUID,
        occurrence_id: UUID,
        proposal_id: UUID,
        expected_state: EditorialProposalState,
        expected_state_version: int,
        state: EditorialProposalState,
        event: EditorialProposalEvent,
        decision_id: UUID | None = None,
        accepted_artifact_id: UUID | None = None,
    ) -> tuple[EditorialProposal | None, bool]: ...


class EditorialProposalImpactRepository(Protocol):
    async def add(self, impact: EditorialProposalImpact) -> None: ...

    async def get_by_proposal(self, proposal_id: UUID) -> EditorialProposalImpact | None: ...

    async def get_by_id(self, impact_id: UUID) -> EditorialProposalImpact | None: ...

    async def latest_for_run(self, production_run_id: UUID) -> EditorialProposalImpact | None: ...

    async def next_sequence_for_run(self, production_run_id: UUID) -> int: ...

    async def claim(
        self,
        impact_id: UUID,
        *,
        now: datetime,
        stale_running_before: datetime,
    ) -> EditorialProposalImpact | None: ...

    async def list_dispatchable(
        self,
        *,
        now: datetime,
        stale_running_before: datetime,
        dispatch_before: datetime,
        limit: int,
    ) -> Sequence[UUID]: ...

    async def reserve_dispatch(
        self,
        impact_id: UUID,
        *,
        now: datetime,
        stale_running_before: datetime,
        dispatch_before: datetime,
    ) -> bool: ...

    async def set_state(
        self,
        impact_id: UUID,
        *,
        state: EditorialProposalImpactState,
        expected_claimed_at: datetime,
        now: datetime,
        available_at: datetime,
        last_error_code: str | None,
    ) -> EditorialProposalImpact | None: ...


class BridgeGenerationSlotRepository(Protocol):
    async def get(self) -> BridgeGenerationSlot: ...

    async def is_held_unknown_for(
        self, *, lease_token: int, thread_id: UUID, job_id: UUID
    ) -> bool: ...

    async def is_held_for(self, *, lease_token: int, thread_id: UUID, job_id: UUID) -> bool: ...

    async def try_acquire(
        self,
        *,
        expected_token: int,
        previous_outcome: BridgeGenerationPreviousOutcome,
        holder_thread_id: UUID,
        holder_job_id: UUID,
        lease_duration: timedelta,
        allow_reentry: bool,
        test_now: datetime | None = None,
    ) -> BridgeGenerationSlotAcquireResult: ...

    async def mark_unknown(
        self,
        *,
        lease_token: int,
        thread_id: UUID,
        job_id: UUID,
        turn_id: UUID | None,
    ) -> bool: ...

    async def release_after_terminal(
        self,
        *,
        lease_token: int,
        thread_id: UUID,
        job_id: UUID,
        turn_id: UUID | None,
    ) -> bool: ...

    async def release_after_reconciliation(
        self,
        *,
        lease_token: int,
        thread_id: UUID,
        job_id: UUID,
        turn_id: UUID | None,
        outcome: EditorialThreadReconciliationOutcome,
    ) -> bool: ...


class MediaAssetRepository(Protocol):
    async def add_if_absent(self, asset: MediaAssetManifest) -> MediaAssetManifest: ...

    async def get(self, asset_id: UUID) -> MediaAssetManifest | None: ...

    async def get_by_identity(self, sha256: str, mime_type: str) -> MediaAssetManifest | None: ...


class PublicationRenderRepository(Protocol):
    async def get(self, render_id: UUID) -> PublicationRender | None: ...

    async def get_by_input_hash(self, input_hash: str) -> PublicationRender | None: ...

    async def get_latest_for_artifact(self, artifact_id: UUID) -> PublicationRender | None: ...

    async def get_pinned_succeeded_for_artifact(
        self, artifact_id: UUID
    ) -> PublicationRender | None: ...

    async def list_latest_for_artifacts(
        self, artifact_ids: Sequence[UUID]
    ) -> Sequence[PublicationRender]: ...

    async def acquire_for_render(
        self, proposed: PublicationRender, *, stale_running_before: datetime
    ) -> TypstRenderAcquisition[PublicationRender]: ...

    async def reacquire_invalid_succeeded(
        self,
        proposed: PublicationRender,
        *,
        observed_output_blob_id: UUID,
        observed_output_sha256: str,
    ) -> TypstRenderAcquisition[PublicationRender]: ...

    async def add(self, render: PublicationRender) -> PublicationRender: ...

    async def mark_succeeded(
        self,
        render_id: UUID,
        *,
        output_blob_id: UUID,
        output_sha256: str,
        output_byte_size: int,
        source_blob_id: UUID | None = None,
        render_data_blob_id: UUID | None = None,
    ) -> PublicationRender: ...

    async def mark_failed(
        self,
        render_id: UUID,
        *,
        error_code: str,
        error_message: str | None = None,
        source_blob_id: UUID | None = None,
        render_data_blob_id: UUID | None = None,
    ) -> PublicationRender: ...


class EditionRenderRepository(Protocol):
    async def get(self, render_id: UUID) -> EditionRender | None: ...

    async def get_by_input_hash(self, input_hash: str) -> EditionRender | None: ...

    async def get_latest_for_release(self, edition_release_id: UUID) -> EditionRender | None: ...

    async def get_latest_succeeded_for_release(
        self, edition_release_id: UUID
    ) -> EditionRender | None: ...

    async def get_pinned_succeeded_for_release(
        self, edition_release_id: UUID
    ) -> EditionRender | None: ...

    async def acquire_for_render(
        self, proposed: EditionRender, *, stale_running_before: datetime
    ) -> TypstRenderAcquisition[EditionRender]: ...

    async def reacquire_invalid_succeeded(
        self,
        proposed: EditionRender,
        *,
        observed_output_blob_id: UUID,
        observed_output_sha256: str,
    ) -> TypstRenderAcquisition[EditionRender]: ...

    async def mark_succeeded(
        self,
        render_id: UUID,
        *,
        output_blob_id: UUID,
        output_sha256: str,
        output_byte_size: int,
        source_blob_id: UUID | None = None,
        render_data_blob_id: UUID | None = None,
    ) -> EditionRender: ...

    async def mark_failed(
        self,
        render_id: UUID,
        *,
        error_code: str,
        error_message: str | None = None,
        source_blob_id: UUID | None = None,
        render_data_blob_id: UUID | None = None,
    ) -> EditionRender: ...


class GoodwareBaselineRepository(Protocol):
    async def list_all(self) -> Sequence[GoodwareBaseline]: ...

    async def get_by_baseline_fingerprint_sha256(
        self, baseline_fingerprint_sha256: str
    ) -> GoodwareBaseline | None: ...

    async def get(self, baseline_id: UUID) -> GoodwareBaseline | None: ...

    async def get_index_artifact(
        self,
        baseline_id: UUID,
        *,
        index_format_version: str,
        key_version: str,
    ) -> GoodwareIndexArtifact | None: ...

    async def add_if_absent(self, baseline: GoodwareBaseline) -> bool: ...
    async def add_sources(self, baseline_id: UUID, sources: Sequence[GoodwareSource]) -> None: ...
    async def add_index_artifact(self, artifact: GoodwareIndexArtifact) -> None: ...


class InvestigationGoodwareBaselineRepository(Protocol):
    async def get(self, investigation_id: UUID) -> UUID | None: ...
    async def add_if_absent(self, investigation_id: UUID, baseline_id: UUID) -> bool: ...


class ReferenceMemberRepository(Protocol):
    async def append(self, member: ReferenceMember) -> ReferenceMember: ...
    async def get(self, member_id: UUID) -> ReferenceMember | None: ...
    async def list(self) -> Sequence[ReferenceMember]: ...
    async def append_dispute(self, dispute: ReferenceMemberDispute) -> None: ...
    async def get_dispute(self, member_id: UUID) -> ReferenceMemberDispute | None: ...
    async def list_disputes(self, member_id: UUID) -> Sequence[ReferenceMemberDispute]: ...
    async def list_feature_members(
        self, feature_kind: str, normalized_value: str
    ) -> Sequence[tuple[UUID, str]]: ...
    async def count_benign_feature_occurrences(
        self, feature_kind: str, normalized_value: str
    ) -> int: ...
    async def list_feature_members_bulk(
        self, feature_kind: str, normalized_values: Sequence[str]
    ) -> Mapping[str, Sequence[tuple[UUID, str]]]: ...
    async def count_benign_feature_occurrences_bulk(
        self, feature_kind: str, normalized_values: Sequence[str]
    ) -> Mapping[str, int]: ...
    async def count_eligible_malware_samples(self) -> int: ...
    async def count_eligible_malware_samples_by_family(self) -> Mapping[str, int]: ...


class CapabilitySetRepository(Protocol):
    async def get(
        self, sample_id: UUID, tool_version: str, ruleset_sha256: str, parameters_sha256: str
    ) -> CapabilitySet | None: ...
    async def add_if_absent(self, capability_set: CapabilitySet, blob_id: UUID) -> bool: ...
    async def index(self, capability_set: CapabilitySet) -> None: ...

    async def list_for_samples(
        self, sample_ids: Sequence[UUID]
    ) -> Sequence[Mapping[str, object]]: ...


class CodeFeatureSetRepository(Protocol):
    async def get(
        self,
        sample_id: UUID,
        tool_version: str,
        escaper_compatibility_version: str,
        intel_pic_hash_escape_version: str,
        parameters_sha256: str,
    ) -> CodeFeatureSet | None: ...

    async def add_if_absent(self, feature_set: CodeFeatureSet, feature_blob_id: UUID) -> bool: ...

    async def index(self, feature_set: CodeFeatureSet) -> None: ...

    async def list_for_samples(
        self, sample_ids: Sequence[UUID]
    ) -> Sequence[Mapping[str, object]]: ...


class InvariantRepository(Protocol):
    async def lock_proposal(self, proposal_key: str) -> None: ...

    async def get_proposal_outcome(
        self, proposal_key: str
    ) -> tuple[CandidateInvariant | None, InvariantRejection | None]: ...

    async def resolve_provenance(
        self,
        *,
        provenance: InvariantProvenance,
        invariant_type: InvariantType,
        pattern: str,
    ) -> ResolvedFeature | None: ...

    async def measure_feature(
        self,
        *,
        feature_kind: str,
        normalized_value: str,
        snapshot_sample_ids: Sequence[UUID],
    ) -> FeatureMeasurements: ...

    async def measure_features_bulk(
        self,
        descriptors: Sequence[tuple[str, str]],
        snapshot_sample_ids: Sequence[UUID],
    ) -> Mapping[tuple[str, str], FeatureMeasurements]: ...

    async def add_invariant(self, invariant: CandidateInvariant) -> CandidateInvariant: ...

    async def get_invariant(self, invariant_id: UUID) -> CandidateInvariant | None: ...

    async def get_invariant_by_proposal_key(
        self, proposal_key: str
    ) -> CandidateInvariant | None: ...

    async def list_invariants(
        self,
        *,
        investigation_id: UUID | None = None,
        status: InvariantStatus | None = None,
        invariant_type: InvariantType | None = None,
        category: InvariantCategory | None = None,
    ) -> Sequence[CandidateInvariant]: ...

    async def add_rejection(self, rejection: InvariantRejection) -> InvariantRejection: ...

    async def transition(
        self,
        *,
        invariant_id: UUID,
        to_status: InvariantStatus,
        actor_id: str,
        occurred_at: datetime,
        reason: str,
    ) -> CandidateInvariant: ...

    async def list_transitions(self, invariant_id: UUID) -> Sequence[InvariantTransition]: ...

    async def list_rejections(
        self,
        *,
        investigation_id: UUID | None = None,
        cycle_number: int | None = None,
        cause: InvariantRejectionCause | None = None,
    ) -> Sequence[InvariantRejection]: ...

    async def rejection_statistics(
        self, *, investigation_id: UUID | None = None, cycle_number: int | None = None
    ) -> Mapping[str, int]: ...


class SubjectRepository(Protocol):
    async def add(self, subject: Subject) -> None: ...

    async def get(self, subject_id: UUID) -> Subject | None: ...

    async def list_for_edition(self, edition_id: UUID) -> Sequence[Subject]: ...

    async def list_page_for_edition(
        self, edition_id: UUID, *, after_id: UUID | None, limit: int
    ) -> tuple[Sequence[Subject], int]: ...

    async def update(self, subject: Subject, *, expected_version: int) -> bool: ...


class SelectionDecisionRepository(Protocol):
    async def append(self, decision: SelectionDecision) -> None: ...

    async def list_for_edition(self, edition_id: UUID) -> Sequence[SelectionDecision]: ...

    async def get_by_idempotency_key(
        self, edition_id: UUID, discovery_subject_id: UUID, idempotency_key: str
    ) -> SelectionDecision | None: ...


class SelectionIdempotencyRepository(Protocol):
    async def get_for_update(
        self, edition_id: UUID, idempotency_key: str
    ) -> SelectionIdempotencyRecord | None: ...

    async def add(self, record: SelectionIdempotencyRecord) -> None: ...


class SubjectDiscoveryOriginRepository(Protocol):
    async def add(self, origin: SubjectDiscoveryOrigin) -> None: ...

    async def get_by_subject(self, subject_id: UUID) -> SubjectDiscoveryOrigin | None: ...

    async def list_for_edition(self, edition_id: UUID) -> Sequence[SubjectDiscoveryOrigin]: ...


class SourceDocumentRepository(Protocol):
    async def add(self, document: SourceDocument) -> None: ...

    async def get(self, document_id: UUID) -> SourceDocument | None: ...

    async def save(self, document: SourceDocument) -> None: ...

    async def list_for_subject(self, subject_id: UUID) -> Sequence[SourceDocument]: ...


class SourceMediaRepository(Protocol):
    async def get(self, candidate_id: UUID) -> SourceMediaRecord | None: ...

    async def list_for_subject_policy(
        self, subject_id: UUID, policy_sha256: str
    ) -> Sequence[SourceMediaRecord]: ...

    async def add_if_absent(self, record: SourceMediaRecord) -> SourceMediaRecord: ...


class SampleRepository(Protocol):
    async def add(self, sample: Sample) -> None: ...

    async def add_if_absent(self, sample: Sample) -> Sample: ...

    async def get(self, sample_id: UUID) -> Sample | None: ...

    async def list_by_ids(self, sample_ids: Sequence[UUID]) -> Sequence[Sample]: ...

    async def list_for_subject(self, subject_id: UUID) -> Sequence[Sample]: ...

    async def get_by_subject_and_blob(self, subject_id: UUID, blob_id: UUID) -> Sample | None: ...

    async def list_by_subject_and_sha256(
        self, subject_id: UUID, sha256: str
    ) -> Sequence[Sample]: ...
    async def save(self, sample: Sample) -> None: ...


class SampleFeatureSetRepository(Protocol):
    async def get(
        self, sample_id: UUID, extractor_version: str, parameters_sha256: str
    ) -> SampleFeatureSetV1 | None: ...
    async def add_if_absent(
        self, feature_set: SampleFeatureSetV1, feature_blob_id: UUID
    ) -> bool: ...
    async def index(self, feature_set: SampleFeatureSetV1) -> None: ...

    async def list_for_samples(
        self, sample_ids: Sequence[UUID]
    ) -> Sequence[Mapping[str, object]]: ...


class SampleAcquisitionAttemptRepository(Protocol):
    async def find_successful(
        self, investigation_id: UUID, requested_hash: str
    ) -> SampleAcquisitionAttempt | None: ...

    async def find_latest_error(
        self, investigation_id: UUID, requested_hash: str
    ) -> SampleAcquisitionAttempt | None: ...

    async def append(self, attempt: SampleAcquisitionAttempt) -> None: ...

    async def prepare_dispatch(
        self, attempt: SampleAcquisitionDispatchAttempt
    ) -> tuple[SampleAcquisitionDispatchAttempt, bool]: ...

    async def get_dispatch(
        self, investigation_id: UUID, operation_key: str
    ) -> SampleAcquisitionDispatchAttempt | None: ...

    async def transition_dispatch(
        self,
        dispatch_attempt_id: UUID,
        *,
        expected: SampleAcquisitionDispatchState,
        target: SampleAcquisitionDispatchState,
    ) -> bool: ...


class ProvenanceRepository(Protocol):
    async def append(self, event: ProvenanceEvent) -> None: ...

    async def list_for_aggregate(
        self, aggregate_type: str, aggregate_id: UUID
    ) -> Sequence[ProvenanceEvent]: ...


class VirusTotalObservationRepository(Protocol):
    async def add(self, observation: VirusTotalObservation) -> None: ...

    async def find_file_report_checkpoint(
        self, checkpoint_id: str, file_hash: str
    ) -> VirusTotalObservation | None: ...


class VirusTotalFileViewRepository(Protocol):
    async def add_if_absent(self, view: VirusTotalFileView) -> bool: ...


class JobRepository(Protocol):
    async def add_if_absent(self, job: Job) -> bool: ...

    async def get(self, job_id: UUID) -> Job | None: ...

    async def get_for_update(self, job_id: UUID) -> Job | None: ...

    async def get_by_idempotency_key(self, idempotency_key: str) -> Job | None: ...

    async def save(self, job: Job) -> None: ...

    async def list_abandoned(self, heartbeat_before: datetime) -> Sequence[Job]: ...

    async def list_for_aggregate(
        self, aggregate_type: str, aggregate_id: UUID, *, kind: str | None = None
    ) -> Sequence[Job]: ...

    async def list_for_aggregates(
        self, aggregate_type: str, aggregate_ids: Sequence[UUID], *, kind: str | None = None
    ) -> Sequence[Job]: ...

    async def operational_metrics(self) -> JobOperationalMetrics: ...


class JobEventRepository(Protocol):
    async def append(self, event: JobEvent) -> None: ...

    async def list_for_job(self, job_id: UUID) -> Sequence[JobEvent]: ...


class EditionRepository(Protocol):
    async def add_if_absent(self, edition: Edition) -> bool: ...

    async def get(self, edition_id: UUID) -> Edition | None: ...

    async def get_for_update(self, edition_id: UUID) -> Edition | None: ...

    async def get_by_logical_key(
        self, country_code: str, period_start: date, period_end: date
    ) -> Edition | None: ...

    async def update(self, edition: Edition, expected_version: int) -> bool: ...

    async def list(
        self,
        *,
        offset: int,
        limit: int,
        country_code: str | None,
        period_start: date | None,
        period_end: date | None,
        state: EditionStatus | None,
    ) -> tuple[Sequence[Edition], int]: ...


class EditionAuditRepository(Protocol):
    async def append(self, event: EditionAuditEvent) -> None: ...

    async def list_for_edition(self, edition_id: UUID) -> Sequence[EditionAuditEvent]: ...


class ModelRunRepository(Protocol):
    async def add(self, run: ModelRun) -> None: ...

    async def get(self, run_id: UUID) -> ModelRun | None: ...

    async def get_for_update(self, run_id: UUID) -> ModelRun | None: ...

    async def find_successful_q2_checkpoint(
        self, checkpoint_key: str, *, not_before: datetime | None = None
    ) -> ModelRun | None: ...

    async def save(self, run: ModelRun) -> None: ...


class ModelOutputRejectionRepository(Protocol):
    async def append(self, rejection: ModelOutputRejection) -> None: ...

    async def list_for_run(self, run_id: UUID) -> Sequence[ModelOutputRejection]: ...


class ModelConversationRepository(Protocol):
    async def add(self, conversation: ModelConversation) -> None: ...

    async def get(self, conversation_id: UUID) -> ModelConversation | None: ...

    async def get_for_update(self, conversation_id: UUID) -> ModelConversation | None: ...

    async def save(self, conversation: ModelConversation) -> None: ...

    async def list(
        self,
        *,
        edition_id: UUID | None,
        subject_id: UUID | None,
        purpose: ConversationPurpose | None,
        status: ConversationStatus | None,
        provider: ModelProvider | None,
    ) -> Sequence[ModelConversation]: ...


class ModelConversationTurnRepository(Protocol):
    async def add(self, turn: ModelConversationTurn) -> None: ...

    async def get(self, turn_id: UUID) -> ModelConversationTurn | None: ...

    async def get_by_idempotency_key(self, key: str) -> ModelConversationTurn | None: ...

    async def get_by_model_run_id(self, model_run_id: UUID) -> ModelConversationTurn | None: ...

    async def list_for_conversation(
        self, conversation_id: UUID
    ) -> Sequence[ModelConversationTurn]: ...

    async def save(self, turn: ModelConversationTurn) -> None: ...


class DiscoveryBatchRepository(Protocol):
    async def add_if_absent(self, batch: DiscoveryBatch) -> bool: ...

    async def get(self, batch_id: UUID) -> DiscoveryBatch | None: ...

    async def get_for_update(self, batch_id: UUID) -> DiscoveryBatch | None: ...

    async def list_for_edition(self, edition_id: UUID) -> Sequence[DiscoveryBatch]: ...

    async def list_for_run(self, discovery_run_id: UUID) -> Sequence[DiscoveryBatch]: ...

    async def save(self, batch: DiscoveryBatch) -> None: ...


class DiscoveryCandidateRepository(Protocol):
    async def add_many(self, candidates: Sequence[DiscoveryCandidate]) -> None: ...

    async def get(self, candidate_id: UUID) -> DiscoveryCandidate | None: ...

    async def get_for_update(self, candidate_id: UUID) -> DiscoveryCandidate | None: ...

    async def list_for_batch(self, discovery_batch_id: UUID) -> Sequence[DiscoveryCandidate]: ...

    async def list_for_run(
        self, discovery_run_id: UUID, *, include_replaced: bool = False
    ) -> Sequence[DiscoveryCandidate]: ...

    async def list_for_edition(
        self, edition_id: UUID, *, include_replaced: bool = False
    ) -> Sequence[DiscoveryCandidate]: ...

    async def save_evidence(self, candidate: DiscoveryCandidate) -> None:
        """Persist mutable source-verification annotations without changing candidate metadata."""
        ...

    async def mark_supersedes(self, candidate_id: UUID, superseded_candidate_id: UUID) -> None:
        """Record that a manual correction published a replacement for a candidate."""
        ...


class DiscoveryRunRepository(Protocol):
    async def add_if_absent(self, run: DiscoveryRun) -> bool: ...

    async def get(self, run_id: UUID) -> DiscoveryRun | None: ...

    async def get_by_idempotency_key(
        self, edition_id: UUID, input_mode: DiscoveryRunInputMode, idempotency_key: str
    ) -> DiscoveryRun | None: ...

    async def list_for_edition(self, edition_id: UUID) -> Sequence[DiscoveryRun]: ...


class DiscoveryIntakeRepository(Protocol):
    async def add_if_absent(self, intake: DiscoveryIntake) -> bool: ...

    async def get(self, intake_id: UUID) -> DiscoveryIntake | None: ...

    async def get_by_batch(self, batch_id: UUID) -> DiscoveryIntake | None: ...

    async def list_for_edition(self, edition_id: UUID) -> Sequence[DiscoveryIntake]: ...

    async def next_sequence(self, edition_id: UUID) -> int: ...


class DiscoverySubjectIdentityRepository(Protocol):
    async def add_many_if_absent(self, identities: Sequence[DiscoverySubjectIdentity]) -> None: ...

    async def get(self, subject_id: UUID) -> DiscoverySubjectIdentity | None: ...

    async def get_for_update(self, subject_id: UUID) -> DiscoverySubjectIdentity | None: ...

    async def list_for_edition(self, edition_id: UUID) -> Sequence[DiscoverySubjectIdentity]: ...

    async def resolve_canonical_subject(self, subject_id: UUID) -> UUID: ...

    async def contribution_closure(self, subject_id: UUID) -> Sequence[SubjectContribution]: ...


class SubjectMergeEventRepository(Protocol):
    async def append_many(self, events: Sequence[SubjectMergeEvent]) -> None: ...

    async def list_for_edition(self, edition_id: UUID) -> Sequence[SubjectMergeEvent]: ...


class DiscoverySnapshotRepository(Protocol):
    async def append(self, snapshot: DiscoverySnapshot) -> None: ...

    async def get(self, snapshot_id: UUID) -> DiscoverySnapshot | None: ...

    async def get_for_intake(self, intake_id: UUID) -> DiscoverySnapshot | None: ...

    async def get_active(self, edition_id: UUID) -> DiscoverySnapshot | None: ...

    async def get_active_for_update(self, edition_id: UUID) -> DiscoverySnapshot | None: ...

    async def deactivate(self, snapshot_id: UUID) -> None: ...


class DiscoveryMergeRunRepository(Protocol):
    async def add_if_absent(self, run: DiscoveryMergeRun) -> bool: ...

    async def mark_resolved(self, run_id: UUID) -> None: ...

    async def get(self, run_id: UUID) -> DiscoveryMergeRun | None: ...

    async def get_by_input_hash(self, merge_input_hash: str) -> DiscoveryMergeRun | None: ...

    async def list_for_edition(self, edition_id: UUID) -> Sequence[DiscoveryMergeRun]: ...


class SubjectContributionRepository(Protocol):
    async def append_many(self, contributions: Sequence[SubjectContribution]) -> None: ...

    async def list_for_subject(self, subject_id: UUID) -> Sequence[SubjectContribution]: ...

    async def list_recent_subject_ids(
        self, edition_id: UUID, *, minimum_snapshot_version: int
    ) -> Sequence[UUID]: ...


class HumanDecisionRepository(Protocol):
    async def append(self, decision: HumanDecision) -> None: ...

    async def list_for_edition(self, edition_id: UUID) -> Sequence[HumanDecision]: ...


class SourceCollectionRepository(Protocol):
    async def add_if_absent(self, collection: SourceCollection) -> bool: ...

    async def get(self, collection_id: UUID) -> SourceCollection | None: ...

    async def get_for_update(self, collection_id: UUID) -> SourceCollection | None: ...

    async def get_by_candidate(
        self, subject_id: UUID, source_candidate_id: UUID
    ) -> SourceCollection | None: ...

    async def get_by_canonical_url(
        self, subject_id: UUID, canonical_url: str
    ) -> SourceCollection | None: ...

    async def list_for_subject(self, subject_id: UUID) -> Sequence[SourceCollection]: ...

    async def list_for_subjects(
        self, subject_ids: Sequence[UUID]
    ) -> Sequence[SourceCollection]: ...

    async def save(self, collection: SourceCollection) -> None: ...


class CollectionAttemptRepository(Protocol):
    async def append(self, attempt: CollectionAttempt) -> None: ...

    async def list_for_collection(self, collection_id: UUID) -> Sequence[CollectionAttempt]: ...


class CollectionPolicySnapshotRepository(Protocol):
    async def add_if_absent(self, snapshot: CollectionPolicySnapshot) -> bool: ...

    async def get(self, snapshot_id: str) -> CollectionPolicySnapshot | None: ...


class DerivedArtifactRepository(Protocol):
    async def append(self, artifact: DerivedArtifact) -> None: ...

    async def get(self, artifact_id: UUID) -> DerivedArtifact | None: ...


class ClaimRepository(Protocol):
    async def append_many(self, claims: Sequence[Claim]) -> None: ...

    async def get(self, claim_id: UUID) -> Claim | None: ...

    async def list_for_subject(self, subject_id: UUID) -> Sequence[Claim]: ...


class IndicatorRepository(Protocol):
    async def append_many(self, indicators: Sequence[Indicator]) -> None: ...

    async def get(self, indicator_id: UUID) -> Indicator | None: ...

    async def list_for_subject(self, subject_id: UUID) -> Sequence[Indicator]: ...


class RejectedModelProposalRepository(Protocol):
    async def append_many(self, proposals: Sequence[RejectedModelProposal]) -> None: ...


class RetrohuntReservationRepository(Protocol):
    """Atomic per-subject reservation and optimistic state updates."""

    async def reserve(
        self, reservation: RetrohuntReservation
    ) -> tuple[RetrohuntReservation, bool] | None: ...

    async def get_for_subject(
        self, subject_id: UUID, reservation_id: UUID
    ) -> RetrohuntReservation | None: ...

    async def count_for_subject(self, subject_id: UUID) -> int: ...

    async def list_for_subject(self, subject_id: UUID) -> Sequence[RetrohuntReservation]: ...

    async def update_if_version(
        self, reservation: RetrohuntReservation, *, expected_version: int
    ) -> RetrohuntReservation | None: ...


class UnitOfWork(Protocol):
    blobs: BlobRepository
    media_assets: MediaAssetRepository
    publication_renders: PublicationRenderRepository
    edition_renders: EditionRenderRepository
    goodware_baselines: GoodwareBaselineRepository
    investigation_goodware_baselines: InvestigationGoodwareBaselineRepository
    reference_members: ReferenceMemberRepository
    capability_sets: CapabilitySetRepository
    code_feature_sets: CodeFeatureSetRepository
    invariants: InvariantRepository
    subjects: SubjectRepository
    selection_decisions: SelectionDecisionRepository
    selection_idempotency: SelectionIdempotencyRepository
    subject_discovery_origins: SubjectDiscoveryOriginRepository
    source_documents: SourceDocumentRepository
    source_media_candidates: SourceMediaRepository
    samples: SampleRepository
    sample_feature_sets: SampleFeatureSetRepository
    sample_acquisition_attempts: SampleAcquisitionAttemptRepository
    provenance: ProvenanceRepository
    virustotal_observations: VirusTotalObservationRepository
    virustotal_file_views: VirusTotalFileViewRepository
    retrohunt_reservations: RetrohuntReservationRepository
    analyst_investigations: AnalystInvestigationRepository
    analyst_decisions: AnalystDecisionRepository
    analyst_input_packs: AnalystInputPackRepository
    jobs: JobRepository
    job_events: JobEventRepository
    editions: EditionRepository
    edition_audit: EditionAuditRepository
    model_runs: ModelRunRepository
    model_output_rejections: ModelOutputRejectionRepository
    model_conversations: ModelConversationRepository
    model_conversation_turns: ModelConversationTurnRepository
    discovery_runs: DiscoveryRunRepository
    discovery_batches: DiscoveryBatchRepository
    discovery_candidates: DiscoveryCandidateRepository
    discovery_intakes: DiscoveryIntakeRepository
    discovery_subject_identities: DiscoverySubjectIdentityRepository
    subject_merge_events: SubjectMergeEventRepository
    discovery_snapshots: DiscoverySnapshotRepository
    discovery_merge_runs: DiscoveryMergeRunRepository
    subject_contributions: SubjectContributionRepository
    human_decisions: HumanDecisionRepository
    source_collections: SourceCollectionRepository
    collection_attempts: CollectionAttemptRepository
    collection_policy_snapshots: CollectionPolicySnapshotRepository
    derived_artifacts: DerivedArtifactRepository
    claims: ClaimRepository
    indicators: IndicatorRepository
    rejected_model_proposals: RejectedModelProposalRepository
    tool_invocations: ToolInvocationRepository
    evidence_observations: EvidenceObservationRepository
    investigation_findings: FindingRepository
    sample_associations: SampleAssociationRepository
    detection_candidates: InvestigationDetectionCandidateRepository
    analyst_opinions: AnalystOpinionRepository
    investigation_envelopes: InvestigationEnvelopeRepository
    osint_open_policies: Any
    investigation_budgets: InvestigationBudgetRepository
    investigation_states: InvestigationStateRepository
    workspace_bindings: WorkspaceBindingRepository
    workspace_file_revisions: WorkspaceFileRevisionRepository
    workspace_screenshots: WorkspaceScreenshotRepository
    workspace_file_events: WorkspaceFileEventRepository
    workspace_sync_cursors: WorkspaceSyncCursorRepository
    investigation_plans: InvestigationPlanRepository
    investigation_tasks: InvestigationTaskRepository
    investigation_handoffs: InvestigationHandoffRepository
    agent_sessions: AgentSessionRepository
    work_contributions: WorkContributionRepository
    investigation_note_proposals: NoteProposalRepository
    workspace_note_annotations: WorkspaceNoteAnnotationRepository
    # Defined further down in this module.
    production_runs: ProductionRunRepository
    production_routing_decisions: ProductionRoutingDecisionRepository
    editorial_workspace_snapshots: EditorialWorkspaceSnapshotRepository
    editorial_drafts: EditorialDraftRepository
    editorial_threads: EditorialThreadRepository
    editorial_proposals: EditorialProposalRepository
    editorial_proposal_impacts: EditorialProposalImpactRepository
    bridge_generation_slots: BridgeGenerationSlotRepository
    production_input_snapshots: ProductionInputSnapshotRepository
    production_artifacts: ProductionArtifactRepository
    production_source_additions: ProductionSourceAdditionRepository
    production_reuse_invalidations: ProductionReuseInvalidationRepository
    production_repair_decisions: ProductionRepairDecisionRepository
    production_repair_corrections: ProductionRepairCorrectionRepository
    source_extractions: SourceExtractionRepository
    edition_production_batches: EditionProductionBatchRepository
    edition_production_batch_items: EditionProductionBatchItemRepository
    edition_compositions: EditionCompositionRepository
    edition_composition_events: EditionCompositionEventRepository
    batch_status_read_model: BatchStatusReadRepository
    edition_review_read_model: EditionReviewReadRepository
    publication_review_decisions: PublicationReviewDecisionRepository
    publication_manifests: PublicationManifestRepository
    publication_manifest_entries: PublicationManifestEntryRepository
    publication_manifest_exclusions: PublicationManifestExclusionRepository
    edition_releases: EditionReleaseRepository

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...


class UnitOfWorkFactory(Protocol):
    def __call__(self) -> UnitOfWork: ...


class JobUnitOfWork(Protocol):
    jobs: JobRepository
    job_events: JobEventRepository

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...


class JobUnitOfWorkFactory(Protocol):
    def __call__(self) -> JobUnitOfWork: ...


class PublicationRenderUnitOfWork(Protocol):
    production_artifacts: ProductionArtifactRepository
    publication_renders: PublicationRenderRepository

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...


class PublicationRenderUnitOfWorkFactory(Protocol):
    def __call__(self) -> PublicationRenderUnitOfWork: ...


class EditionUnitOfWork(Protocol):
    editions: EditionRepository
    edition_audit: EditionAuditRepository

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...


class EditionUnitOfWorkFactory(Protocol):
    def __call__(self) -> EditionUnitOfWork: ...


class DiscoveryUnitOfWork(Protocol):
    discovery_runs: DiscoveryRunRepository
    discovery_batches: DiscoveryBatchRepository
    discovery_candidates: DiscoveryCandidateRepository

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...


class DiscoveryUnitOfWorkFactory(Protocol):
    def __call__(self) -> DiscoveryUnitOfWork: ...


class DiscoveryRunUnitOfWork(Protocol):
    editions: EditionRepository
    discovery_runs: DiscoveryRunRepository
    discovery_batches: DiscoveryBatchRepository
    discovery_candidates: DiscoveryCandidateRepository
    jobs: JobRepository
    job_events: JobEventRepository

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...


class DiscoveryRunUnitOfWorkFactory(Protocol):
    def __call__(self) -> DiscoveryRunUnitOfWork: ...


class ProductionRunRepository(Protocol):
    async def add(self, run: ProductionRun) -> None: ...

    async def get(self, run_id: UUID) -> ProductionRun | None: ...

    async def get_for_update(self, run_id: UUID) -> ProductionRun | None: ...

    async def save(self, run: ProductionRun) -> None: ...

    async def get_current_for_subject(self, subject_id: UUID) -> ProductionRun | None: ...

    async def get_latest_terminal_for_edition_subject(
        self, edition_id: UUID, subject_id: UUID
    ) -> ProductionRun | None: ...

    async def lock_creation_for_subject(self, subject_id: UUID) -> None: ...

    async def list_for_edition(self, edition_id: UUID) -> Sequence[ProductionRun]: ...

    async def list_for_subject(self, subject_id: UUID) -> Sequence[ProductionRun]: ...

    async def list_for_subjects(self, subject_ids: Sequence[UUID]) -> Sequence[ProductionRun]: ...

    async def allocate_next_run_number(self, subject_id: UUID) -> int: ...


class ProductionRoutingDecisionRepository(Protocol):
    async def append_and_adopt(
        self,
        decision: ProductionRoutingDecisionV1,
        *,
        expected_version: int,
    ) -> ProductionRoutingDecisionV1: ...

    async def get(self, decision_id: UUID) -> ProductionRoutingDecisionV1 | None: ...

    async def list_for_run(self, run_id: UUID) -> Sequence[ProductionRoutingDecisionV1]: ...


class ProductionArtifactRepository(Protocol):
    async def append(self, artifact: ProductionArtifact) -> None: ...

    async def get(self, artifact_id: UUID) -> ProductionArtifact | None: ...

    async def get_for_update(self, artifact_id: UUID) -> ProductionArtifact | None: ...

    async def get_current(self, run_id: UUID, stage: str) -> ProductionArtifact | None: ...

    async def get_current_for_revision(
        self, run_id: UUID, stage: str
    ) -> ProductionArtifact | None: ...

    async def list_current_for_edition(
        self, edition_id: UUID, stage: str
    ) -> Sequence[ProductionArtifact]: ...

    async def find_reusable(
        self,
        *,
        edition_id: UUID,
        subject_id: UUID,
        stage: str,
        input_hash: str,
        not_before: datetime | None = None,
    ) -> ProductionArtifact | None: ...

    async def list_for_run(self, run_id: UUID) -> Sequence[ProductionArtifact]: ...

    async def list_for_runs(self, run_ids: Sequence[UUID]) -> Sequence[ProductionArtifact]: ...

    async def mark_downstream_stale(self, run_id: UUID, stage: str) -> None: ...

    async def mark_stages_stale(self, run_id: UUID, stages: Collection[str]) -> list[str]: ...

    async def mark_from_stage_stale(self, run_id: UUID, stage: str) -> list[str]: ...


class ProductionSourceAdditionRepository(Protocol):
    async def get_latest_for_identity(
        self, production_run_id: UUID, request_id: UUID, source_key: str
    ) -> SourceAdditionJournalEntryV1 | None: ...

    async def list_latest_for_request(
        self, production_run_id: UUID, request_id: UUID
    ) -> Sequence[SourceAdditionJournalEntryV1]: ...

    async def append(self, entry: SourceAdditionJournalEntryV1) -> None: ...


class SourceExtractionRepository(Protocol):
    """Persistent, subject-independent Q2 source checkpoint catalog."""

    async def get_by_identity(
        self,
        *,
        source_content_sha256: str,
        profile: str,
        contract_version: str,
        prompt_version: str,
        parser_version: str,
        verifier_version: str,
        source_text_contract_version: str,
        model_policy_version: str,
        routing_policy_version: str,
        profile_policy_version: str,
    ) -> SourceExtraction | None: ...

    async def list_for_url(self, canonical_url: str) -> Sequence[SourceExtraction]: ...

    async def claim(self, extraction: SourceExtraction, *, force: bool = False) -> bool: ...

    async def save(self, extraction: SourceExtraction) -> None: ...


class ProductionInputSnapshotRepository(Protocol):
    async def add(self, snapshot: ProductionInputSnapshot) -> None: ...

    async def get(self, snapshot_id: UUID) -> ProductionInputSnapshot | None: ...

    async def get_by_run(self, production_run_id: UUID) -> ProductionInputSnapshot | None: ...


class ProductionReuseInvalidationRepository(Protocol):
    async def add(self, invalidation: ProductionReuseInvalidation) -> None: ...

    async def list_for_subject(
        self, edition_id: UUID, subject_id: UUID
    ) -> Sequence[ProductionReuseInvalidation]: ...


class ProductionRepairDecisionRepository(Protocol):
    """Append-only persistence port for production repair decisions."""

    async def append(self, decision: ProductionRepairDecision) -> None: ...

    async def list_for_edition(
        self, edition_id: UUID, subject_id: UUID | None = None
    ) -> Sequence[ProductionRepairDecision]: ...

    async def effective_decisions(
        self, edition_id: UUID, subject_id: UUID | None = None
    ) -> Sequence[ProductionRepairDecision]: ...


class ProductionRepairCorrectionRepository(Protocol):
    """Append-only persistence port for immutable replacement evidence."""

    async def append(self, correction: ProductionRepairCorrection) -> None: ...

    async def get(self, correction_id: UUID) -> ProductionRepairCorrection | None: ...


class AnalystInvestigationRepository(Protocol):
    async def get(self, investigation_id: UUID) -> AnalystInvestigation | None: ...
    async def get_for_run(self, run_id: UUID) -> AnalystInvestigation | None: ...
    async def add(self, investigation: AnalystInvestigation) -> None: ...
    async def save(self, investigation: AnalystInvestigation) -> None: ...


class AnalystDecisionRepository(Protocol):
    async def append(self, decision: AnalystDecision) -> None: ...
    async def list_for_investigation(self, investigation_id: UUID) -> Sequence[AnalystDecision]: ...


class AnalystInputPackRepository(Protocol):
    async def get_for_investigation(self, investigation_id: UUID) -> AnalystInputPack | None: ...
    async def append(self, pack: AnalystInputPack) -> None: ...


class EditionProductionBatchRepository(Protocol):
    async def add(self, batch: EditionProductionBatch) -> None: ...

    async def get(self, batch_id: UUID) -> EditionProductionBatch | None: ...

    async def get_for_update(self, batch_id: UUID) -> EditionProductionBatch | None: ...

    async def save(self, batch: EditionProductionBatch) -> None: ...

    async def get_active_for_edition(self, edition_id: UUID) -> EditionProductionBatch | None: ...

    async def get_latest_for_edition(self, edition_id: UUID) -> EditionProductionBatch | None: ...

    async def get_by_idempotency_key(
        self, edition_id: UUID, idempotency_key: str
    ) -> EditionProductionBatch | None: ...

    async def list_recent_for_edition(
        self, edition_id: UUID, limit: int = 10
    ) -> Sequence[EditionProductionBatch]: ...


class EditionProductionBatchItemRepository(Protocol):
    async def append_many(self, items: Sequence[EditionProductionBatchItem]) -> None: ...

    async def list_for_batch(self, batch_id: UUID) -> Sequence[EditionProductionBatchItem]: ...

    async def get_by_run(self, run_id: UUID) -> EditionProductionBatchItem | None: ...

    async def save(self, item: EditionProductionBatchItem) -> None: ...


class ProductionUnitOfWork(Protocol):
    jobs: JobRepository
    job_events: JobEventRepository
    publication_renders: PublicationRenderRepository
    model_runs: ModelRunRepository
    editions: EditionRepository
    subjects: SubjectRepository
    # Production freezes its inputs from the Subject discovery lineage, so the
    # origin, the canonical identity and the active snapshot are part of this
    # contract.
    subject_discovery_origins: SubjectDiscoveryOriginRepository
    discovery_subject_identities: DiscoverySubjectIdentityRepository
    discovery_snapshots: DiscoverySnapshotRepository
    discovery_candidates: DiscoveryCandidateRepository
    edition_audit: EditionAuditRepository
    production_runs: ProductionRunRepository
    production_routing_decisions: ProductionRoutingDecisionRepository
    editorial_workspace_snapshots: EditorialWorkspaceSnapshotRepository
    production_input_snapshots: ProductionInputSnapshotRepository
    production_artifacts: ProductionArtifactRepository
    production_source_additions: ProductionSourceAdditionRepository
    source_extractions: SourceExtractionRepository
    production_reuse_invalidations: ProductionReuseInvalidationRepository
    production_repair_decisions: ProductionRepairDecisionRepository
    analyst_investigations: AnalystInvestigationRepository
    analyst_decisions: AnalystDecisionRepository
    analyst_input_packs: AnalystInputPackRepository
    discovery_batches: DiscoveryBatchRepository
    source_collections: SourceCollectionRepository
    edition_production_batches: EditionProductionBatchRepository
    edition_production_batch_items: EditionProductionBatchItemRepository
    edition_compositions: EditionCompositionRepository
    edition_review_read_model: EditionReviewReadRepository
    publication_review_decisions: PublicationReviewDecisionRepository
    publication_manifests: PublicationManifestRepository
    publication_manifest_entries: PublicationManifestEntryRepository
    publication_manifest_exclusions: PublicationManifestExclusionRepository
    edition_releases: EditionReleaseRepository
    edition_renders: EditionRenderRepository
    # A repair reads the archived source back to verify a corrected value,
    # so the archived document and its blob are part of this contract.
    source_documents: SourceDocumentRepository
    source_media_candidates: SourceMediaRepository
    blobs: BlobRepository

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...


class ProductionUnitOfWorkFactory(Protocol):
    def __call__(self) -> ProductionUnitOfWork: ...


class PublicationReviewDecisionRepository(Protocol):
    """Append-only persistence port for publication review events."""

    async def append(self, decision: PublicationReviewDecision) -> None: ...

    async def list_for_edition(self, edition_id: UUID) -> Sequence[PublicationReviewDecision]: ...


class PublicationManifestRepository(Protocol):
    async def add(self, manifest: PublicationManifest, manifest_blob_id: UUID) -> None: ...

    async def get(self, manifest_id: UUID) -> PublicationManifest | None: ...

    async def get_blob_id(self, manifest_id: UUID) -> UUID | None: ...

    async def get_for_edition_version(
        self, edition_id: UUID, edition_version: int
    ) -> PublicationManifest | None: ...

    async def get_latest_manifest_for_edition(
        self, edition_id: UUID
    ) -> PublicationManifest | None: ...


class PublicationManifestEntryRepository(Protocol):
    async def append_many(
        self,
        manifest_id: UUID,
        entries: Sequence[PublicationManifestEntryV1 | PublicationManifestEntryV2],
    ) -> None: ...

    async def list_for_manifest(
        self, manifest_id: UUID
    ) -> Sequence[PublicationManifestEntryV1 | PublicationManifestEntryV2]: ...


class PublicationManifestExclusionRepository(Protocol):
    async def append_many(
        self, manifest_id: UUID, exclusions: Sequence[PublicationManifestExclusionV1]
    ) -> None: ...

    async def list_for_manifest(
        self, manifest_id: UUID
    ) -> Sequence[PublicationManifestExclusionV1]: ...


class EditionReleaseRepository(Protocol):
    async def add_if_absent(self, release: EditionRelease) -> bool: ...

    async def get(self, release_id: UUID) -> EditionRelease | None: ...

    async def get_by_manifest(self, manifest_id: UUID) -> EditionRelease | None: ...

    async def get_for_edition(self, edition_id: UUID) -> EditionRelease | None: ...
