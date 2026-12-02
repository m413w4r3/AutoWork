from types import TracebackType
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cti_app.application.edition_review import EditionReviewReadRepository
from cti_app.application.investigation_persistence import (
    AgentSessionRepository,
    AnalystOpinionRepository,
    EvidenceObservationRepository,
    FindingRepository,
    InvestigationBudgetRepository,
    InvestigationEnvelopeRepository,
    InvestigationExperimentRepository,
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
from cti_app.application.persistence import (
    AnalystDecisionRepository,
    AnalystInputPackRepository,
    AnalystInvestigationRepository,
    BlobRepository,
    BridgeGenerationSlotRepository,
    CapabilitySetRepository,
    ClaimRepository,
    CodeFeatureSetRepository,
    CollectionAttemptRepository,
    CollectionPolicySnapshotRepository,
    DerivedArtifactRepository,
    DiscoveryBatchRepository,
    DiscoveryCandidateRepository,
    DiscoveryIntakeRepository,
    DiscoveryMergeRunRepository,
    DiscoveryRunRepository,
    DiscoverySnapshotRepository,
    DiscoverySubjectIdentityRepository,
    EditionAuditRepository,
    EditionProductionBatchItemRepository,
    EditionProductionBatchRepository,
    EditionReleaseRepository,
    EditionRenderRepository,
    EditionRepository,
    EditorialDraftRepository,
    EditorialProposalImpactRepository,
    EditorialProposalRepository,
    EditorialThreadRepository,
    EditorialWorkspaceSnapshotRepository,
    GoodwareBaselineRepository,
    HumanDecisionRepository,
    IndicatorRepository,
    InvariantRepository,
    InvestigationGoodwareBaselineRepository,
    JobEventRepository,
    JobRepository,
    MediaAssetRepository,
    ModelConversationRepository,
    ModelConversationTurnRepository,
    ModelOutputRejectionRepository,
    ModelRunRepository,
    ProductionArtifactRepository,
    ProductionInputSnapshotRepository,
    ProductionRepairCorrectionRepository,
    ProductionRepairDecisionRepository,
    ProductionReuseInvalidationRepository,
    ProductionRoutingDecisionRepository,
    ProductionRunRepository,
    ProductionSourceAdditionRepository,
    ProvenanceRepository,
    PublicationManifestEntryRepository,
    PublicationManifestExclusionRepository,
    PublicationManifestRepository,
    PublicationRenderRepository,
    PublicationReviewDecisionRepository,
    ReferenceMemberRepository,
    RejectedModelProposalRepository,
    RetrohuntReservationRepository,
    SampleAcquisitionAttemptRepository,
    SampleFeatureSetRepository,
    SampleRepository,
    SelectionDecisionRepository,
    SelectionIdempotencyRepository,
    SourceCollectionRepository,
    SourceDocumentRepository,
    SourceExtractionRepository,
    SourceMediaRepository,
    SubjectContributionRepository,
    SubjectDiscoveryOriginRepository,
    SubjectMergeEventRepository,
    SubjectRepository,
    VirusTotalFileViewRepository,
    VirusTotalObservationRepository,
)
from cti_app.application.production_read_model import BatchStatusReadRepository
from cti_app.infrastructure.database.models import (
    opinion_note_proposals as _opinion_note_proposal_models,  # noqa: F401
)
from cti_app.infrastructure.database.models import (
    osint_open_policy as _osint_open_policy_models,  # noqa: F401
)
from cti_app.infrastructure.database.models import (
    work_contributions as _work_contribution_models,  # noqa: F401
)
from cti_app.infrastructure.database.models import (
    workspace_note_annotations as _workspace_note_annotation_models,  # noqa: F401
)
from cti_app.infrastructure.database.repositories.agent_sessions import (
    SqlAlchemyAgentSessionRepository,
)
from cti_app.infrastructure.database.repositories.bridge_generation_slots import (
    SqlAlchemyBridgeGenerationSlotRepository,
)
from cti_app.infrastructure.database.repositories.collection import (
    SqlAlchemyClaimRepository,
    SqlAlchemyCollectionAttemptRepository,
    SqlAlchemyCollectionPolicySnapshotRepository,
    SqlAlchemyDerivedArtifactRepository,
    SqlAlchemyIndicatorRepository,
    SqlAlchemyRejectedModelProposalRepository,
    SqlAlchemySourceCollectionRepository,
)
from cti_app.infrastructure.database.repositories.core import (
    SqlAlchemyBlobRepository,
    SqlAlchemyCapabilitySetRepository,
    SqlAlchemyCodeFeatureSetRepository,
    SqlAlchemyGoodwareBaselineRepository,
    SqlAlchemyInvestigationGoodwareBaselineRepository,
    SqlAlchemyProvenanceRepository,
    SqlAlchemyReferenceMemberRepository,
    SqlAlchemySampleFeatureSetRepository,
    SqlAlchemySampleRepository,
    SqlAlchemySourceDocumentRepository,
    SqlAlchemySubjectRepository,
    SqlAlchemyVirusTotalFileViewRepository,
    SqlAlchemyVirusTotalObservationRepository,
)
from cti_app.infrastructure.database.repositories.discovery import (
    SqlAlchemyDiscoveryBatchRepository,
    SqlAlchemyDiscoveryCandidateRepository,
    SqlAlchemyDiscoveryRunRepository,
)
from cti_app.infrastructure.database.repositories.discovery_cumulative import (
    SqlAlchemyDiscoveryIntakeRepository,
    SqlAlchemyDiscoveryMergeRunRepository,
    SqlAlchemyDiscoverySnapshotRepository,
    SqlAlchemyDiscoverySubjectIdentityRepository,
    SqlAlchemySubjectContributionRepository,
    SqlAlchemySubjectMergeEventRepository,
)
from cti_app.infrastructure.database.repositories.edition_composition import (
    SqlAlchemyEditionCompositionEventRepository,
    SqlAlchemyEditionCompositionRepository,
)
from cti_app.infrastructure.database.repositories.edition_publication import (
    SqlAlchemyEditionReleaseRepository,
    SqlAlchemyPublicationManifestEntryRepository,
    SqlAlchemyPublicationManifestExclusionRepository,
    SqlAlchemyPublicationManifestRepository,
)
from cti_app.infrastructure.database.repositories.edition_render import (
    SqlAlchemyEditionRenderRepository,
)
from cti_app.infrastructure.database.repositories.editions import (
    SqlAlchemyEditionAuditRepository,
    SqlAlchemyEditionRepository,
)
from cti_app.infrastructure.database.repositories.editorial import SqlAlchemyHumanDecisionRepository
from cti_app.infrastructure.database.repositories.editorial_drafts import (
    SqlAlchemyEditorialDraftRepository,
)
from cti_app.infrastructure.database.repositories.editorial_proposal_impacts import (
    SqlAlchemyEditorialProposalImpactRepository,
)
from cti_app.infrastructure.database.repositories.editorial_proposals import (
    SqlAlchemyEditorialProposalRepository,
)
from cti_app.infrastructure.database.repositories.editorial_threads import (
    SqlAlchemyEditorialThreadRepository,
)
from cti_app.infrastructure.database.repositories.editorial_workspace import (
    SqlAlchemyEditorialWorkspaceSnapshotRepository,
)
from cti_app.infrastructure.database.repositories.external_effects import (
    SqlAlchemyAdvisorVisibleRecoveryClaimRepository,
)
from cti_app.infrastructure.database.repositories.invariants import (
    SqlAlchemyInvariantRepository,
)
from cti_app.infrastructure.database.repositories.investigation import (
    SqlAlchemyAnalystOpinionRepository,
    SqlAlchemyDetectionCandidateRepository,
    SqlAlchemyEvidenceObservationRepository,
    SqlAlchemyFindingRepository,
    SqlAlchemyInvestigationBudgetRepository,
    SqlAlchemyInvestigationEnvelopeRepository,
    SqlAlchemyInvestigationExperimentRepository,
    SqlAlchemyInvestigationStateRepository,
    SqlAlchemySampleAssociationRepository,
    SqlAlchemyToolInvocationRepository,
)
from cti_app.infrastructure.database.repositories.investigation_coordination import (
    SqlAlchemyInvestigationPlanRepository,
)
from cti_app.infrastructure.database.repositories.investigation_handoffs import (
    SqlAlchemyInvestigationHandoffRepository,
)
from cti_app.infrastructure.database.repositories.investigation_tasks import (
    SqlAlchemyInvestigationTaskRepository,
)
from cti_app.infrastructure.database.repositories.jobs import (
    SqlAlchemyJobEventRepository,
    SqlAlchemyJobRepository,
)
from cti_app.infrastructure.database.repositories.media_assets import (
    SqlAlchemyMediaAssetRepository,
)
from cti_app.infrastructure.database.repositories.model_conversations import (
    SqlAlchemyModelConversationRepository,
    SqlAlchemyModelConversationTurnRepository,
)
from cti_app.infrastructure.database.repositories.model_runs import (
    SqlAlchemyModelOutputRejectionRepository,
    SqlAlchemyModelRunRepository,
)
from cti_app.infrastructure.database.repositories.opinion_note_proposals import (
    SqlAlchemyNoteProposalRepository,
)
from cti_app.infrastructure.database.repositories.osint_open_policy import (
    SqlAlchemyOsintOpenPolicyRepository,
)
from cti_app.infrastructure.database.repositories.production import (
    SqlAlchemyAnalystDecisionRepository,
    SqlAlchemyAnalystInputPackRepository,
    SqlAlchemyAnalystInvestigationRepository,
    SqlAlchemyBatchStatusReadRepository,
    SqlAlchemyEditionProductionBatchItemRepository,
    SqlAlchemyEditionProductionBatchRepository,
    SqlAlchemyProductionArtifactRepository,
    SqlAlchemyProductionInputSnapshotRepository,
    SqlAlchemyProductionRepairCorrectionRepository,
    SqlAlchemyProductionRepairDecisionRepository,
    SqlAlchemyProductionReuseInvalidationRepository,
    SqlAlchemyProductionRunRepository,
    SqlAlchemySampleAcquisitionAttemptRepository,
    SqlAlchemySourceExtractionRepository,
)
from cti_app.infrastructure.database.repositories.production_routing import (
    SqlAlchemyProductionRoutingDecisionRepository,
)
from cti_app.infrastructure.database.repositories.production_source_additions import (
    SqlAlchemyProductionSourceAdditionRepository,
)
from cti_app.infrastructure.database.repositories.publication_render import (
    SqlAlchemyPublicationRenderRepository,
)
from cti_app.infrastructure.database.repositories.publication_review import (
    SqlAlchemyEditionReviewReadRepository,
    SqlAlchemyPublicationReviewDecisionRepository,
)
from cti_app.infrastructure.database.repositories.retrohunt import (
    SqlAlchemyRetrohuntReservationRepository,
)
from cti_app.infrastructure.database.repositories.selection import (
    SqlAlchemySelectionDecisionRepository,
    SqlAlchemySelectionIdempotencyRepository,
    SqlAlchemySubjectDiscoveryOriginRepository,
)
from cti_app.infrastructure.database.repositories.source_media import (
    SqlAlchemySourceMediaRepository,
)
from cti_app.infrastructure.database.repositories.work_contributions import (
    SqlAlchemyWorkContributionRepository,
)
from cti_app.infrastructure.database.repositories.workspace import (
    SqlAlchemyWorkspaceBindingRepository,
    SqlAlchemyWorkspaceFileEventRepository,
    SqlAlchemyWorkspaceFileRevisionRepository,
    SqlAlchemyWorkspaceSyncCursorRepository,
)
from cti_app.infrastructure.database.repositories.workspace_note_annotations import (
    SqlAlchemyWorkspaceNoteAnnotationRepository,
)
from cti_app.infrastructure.database.repositories.workspace_screenshots import (
    SqlAlchemyWorkspaceScreenshotRepository,
)


class SqlAlchemyUnitOfWork:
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
    investigation_experiments: InvestigationExperimentRepository
    sample_associations: SampleAssociationRepository
    detection_candidates: InvestigationDetectionCandidateRepository
    analyst_opinions: AnalystOpinionRepository
    investigation_envelopes: InvestigationEnvelopeRepository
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
    analyst_investigations: AnalystInvestigationRepository
    analyst_decisions: AnalystDecisionRepository
    analyst_input_packs: AnalystInputPackRepository
    osint_open_policies: Any
    edition_production_batches: EditionProductionBatchRepository
    edition_production_batch_items: EditionProductionBatchItemRepository
    edition_compositions: Any
    edition_composition_events: Any
    batch_status_read_model: BatchStatusReadRepository
    edition_review_read_model: EditionReviewReadRepository
    publication_review_decisions: PublicationReviewDecisionRepository
    publication_manifests: PublicationManifestRepository
    publication_manifest_entries: PublicationManifestEntryRepository
    publication_manifest_exclusions: PublicationManifestExclusionRepository
    edition_releases: EditionReleaseRepository

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory
        self._session: AsyncSession | None = None
        self._committed = False

    async def __aenter__(self) -> "SqlAlchemyUnitOfWork":
        self._session = self._session_factory()
        self.blobs = SqlAlchemyBlobRepository(self._session)
        self.media_assets = SqlAlchemyMediaAssetRepository(self._session)
        self.publication_renders = SqlAlchemyPublicationRenderRepository(self._session)
        self.edition_renders = SqlAlchemyEditionRenderRepository(self._session)
        self.goodware_baselines = SqlAlchemyGoodwareBaselineRepository(self._session)
        self.investigation_goodware_baselines = SqlAlchemyInvestigationGoodwareBaselineRepository(
            self._session
        )
        self.reference_members = SqlAlchemyReferenceMemberRepository(self._session)
        self.capability_sets = SqlAlchemyCapabilitySetRepository(self._session)
        self.code_feature_sets = SqlAlchemyCodeFeatureSetRepository(self._session)
        self.invariants = SqlAlchemyInvariantRepository(self._session)
        self.subjects = SqlAlchemySubjectRepository(self._session)
        self.selection_decisions = SqlAlchemySelectionDecisionRepository(self._session)
        self.selection_idempotency = SqlAlchemySelectionIdempotencyRepository(self._session)
        self.subject_discovery_origins = SqlAlchemySubjectDiscoveryOriginRepository(self._session)
        self.source_documents = SqlAlchemySourceDocumentRepository(self._session)
        self.source_media_candidates = SqlAlchemySourceMediaRepository(self._session)
        self.samples = SqlAlchemySampleRepository(self._session)
        self.sample_feature_sets = SqlAlchemySampleFeatureSetRepository(self._session)
        self.sample_acquisition_attempts = SqlAlchemySampleAcquisitionAttemptRepository(
            self._session
        )
        self.provenance = SqlAlchemyProvenanceRepository(self._session)
        self.virustotal_observations = SqlAlchemyVirusTotalObservationRepository(self._session)
        self.virustotal_file_views = SqlAlchemyVirusTotalFileViewRepository(self._session)
        self.retrohunt_reservations = SqlAlchemyRetrohuntReservationRepository(self._session)
        self.jobs = SqlAlchemyJobRepository(self._session)
        self.job_events = SqlAlchemyJobEventRepository(self._session)
        self.editions = SqlAlchemyEditionRepository(self._session)
        self.edition_audit = SqlAlchemyEditionAuditRepository(self._session)
        self.model_runs = SqlAlchemyModelRunRepository(self._session)
        self.model_output_rejections = SqlAlchemyModelOutputRejectionRepository(self._session)
        self.model_conversations = SqlAlchemyModelConversationRepository(self._session)
        self.model_conversation_turns = SqlAlchemyModelConversationTurnRepository(self._session)
        self.discovery_runs = SqlAlchemyDiscoveryRunRepository(self._session)
        self.discovery_batches = SqlAlchemyDiscoveryBatchRepository(self._session)
        self.discovery_candidates = SqlAlchemyDiscoveryCandidateRepository(self._session)
        self.discovery_intakes = SqlAlchemyDiscoveryIntakeRepository(self._session)
        self.discovery_subject_identities = SqlAlchemyDiscoverySubjectIdentityRepository(
            self._session
        )
        self.subject_merge_events = SqlAlchemySubjectMergeEventRepository(self._session)
        self.discovery_snapshots = SqlAlchemyDiscoverySnapshotRepository(self._session)
        self.discovery_merge_runs = SqlAlchemyDiscoveryMergeRunRepository(self._session)
        self.subject_contributions = SqlAlchemySubjectContributionRepository(self._session)
        self.human_decisions = SqlAlchemyHumanDecisionRepository(self._session)
        self.source_collections = SqlAlchemySourceCollectionRepository(self._session)
        self.collection_attempts = SqlAlchemyCollectionAttemptRepository(self._session)
        self.collection_policy_snapshots = SqlAlchemyCollectionPolicySnapshotRepository(
            self._session
        )
        self.derived_artifacts = SqlAlchemyDerivedArtifactRepository(self._session)
        self.claims = SqlAlchemyClaimRepository(self._session)
        self.indicators = SqlAlchemyIndicatorRepository(self._session)
        self.rejected_model_proposals = SqlAlchemyRejectedModelProposalRepository(self._session)
        self.tool_invocations = SqlAlchemyToolInvocationRepository(self._session)
        self.advisor_visible_recovery_claims = SqlAlchemyAdvisorVisibleRecoveryClaimRepository(
            self._session
        )
        self.evidence_observations = SqlAlchemyEvidenceObservationRepository(self._session)
        self.investigation_findings = SqlAlchemyFindingRepository(self._session)
        self.investigation_experiments = SqlAlchemyInvestigationExperimentRepository(self._session)
        self.sample_associations = SqlAlchemySampleAssociationRepository(self._session)
        self.detection_candidates = SqlAlchemyDetectionCandidateRepository(self._session)
        self.analyst_opinions = SqlAlchemyAnalystOpinionRepository(self._session)
        self.investigation_envelopes = SqlAlchemyInvestigationEnvelopeRepository(self._session)
        self.investigation_budgets = SqlAlchemyInvestigationBudgetRepository(self._session)
        self.investigation_states = SqlAlchemyInvestigationStateRepository(self._session)
        self.workspace_bindings = SqlAlchemyWorkspaceBindingRepository(self._session)
        self.workspace_file_revisions = SqlAlchemyWorkspaceFileRevisionRepository(self._session)
        self.workspace_screenshots = SqlAlchemyWorkspaceScreenshotRepository(self._session)
        self.workspace_file_events = SqlAlchemyWorkspaceFileEventRepository(self._session)
        self.workspace_sync_cursors = SqlAlchemyWorkspaceSyncCursorRepository(self._session)
        self.investigation_plans = SqlAlchemyInvestigationPlanRepository(self._session)
        self.investigation_tasks = SqlAlchemyInvestigationTaskRepository(self._session)
        self.investigation_handoffs = SqlAlchemyInvestigationHandoffRepository(self._session)
        self.agent_sessions = SqlAlchemyAgentSessionRepository(self._session)
        self.work_contributions = SqlAlchemyWorkContributionRepository(self._session)
        self.investigation_note_proposals = SqlAlchemyNoteProposalRepository(self._session)
        self.workspace_note_annotations = SqlAlchemyWorkspaceNoteAnnotationRepository(self._session)
        self.production_runs = SqlAlchemyProductionRunRepository(self._session)
        self.production_routing_decisions = SqlAlchemyProductionRoutingDecisionRepository(
            self._session
        )
        self.editorial_workspace_snapshots = SqlAlchemyEditorialWorkspaceSnapshotRepository(
            self._session
        )
        self.editorial_drafts = SqlAlchemyEditorialDraftRepository(self._session)
        self.editorial_threads = SqlAlchemyEditorialThreadRepository(self._session)
        self.editorial_proposals = SqlAlchemyEditorialProposalRepository(self._session)
        self.editorial_proposal_impacts = SqlAlchemyEditorialProposalImpactRepository(self._session)
        self.bridge_generation_slots = SqlAlchemyBridgeGenerationSlotRepository(self._session)
        self.production_input_snapshots = SqlAlchemyProductionInputSnapshotRepository(self._session)
        self.production_artifacts = SqlAlchemyProductionArtifactRepository(self._session)
        self.production_source_additions = SqlAlchemyProductionSourceAdditionRepository(
            self._session
        )
        self.production_repair_decisions = SqlAlchemyProductionRepairDecisionRepository(
            self._session
        )
        self.production_repair_corrections = SqlAlchemyProductionRepairCorrectionRepository(
            self._session
        )
        self.source_extractions = SqlAlchemySourceExtractionRepository(self._session)
        self.production_reuse_invalidations = SqlAlchemyProductionReuseInvalidationRepository(
            self._session
        )
        self.analyst_investigations = SqlAlchemyAnalystInvestigationRepository(self._session)
        self.analyst_decisions = SqlAlchemyAnalystDecisionRepository(self._session)
        self.osint_open_policies = SqlAlchemyOsintOpenPolicyRepository(self._session)
        self.analyst_input_packs = SqlAlchemyAnalystInputPackRepository(self._session)
        self.edition_production_batches = SqlAlchemyEditionProductionBatchRepository(self._session)
        self.edition_production_batch_items = SqlAlchemyEditionProductionBatchItemRepository(
            self._session
        )
        self.edition_compositions = SqlAlchemyEditionCompositionRepository(self._session)
        self.edition_composition_events = SqlAlchemyEditionCompositionEventRepository(self._session)
        self.batch_status_read_model = SqlAlchemyBatchStatusReadRepository(self._session)
        self.edition_review_read_model = SqlAlchemyEditionReviewReadRepository(self._session)
        self.publication_review_decisions = SqlAlchemyPublicationReviewDecisionRepository(
            self._session
        )
        self.publication_manifests = SqlAlchemyPublicationManifestRepository(self._session)
        self.publication_manifest_entries = SqlAlchemyPublicationManifestEntryRepository(
            self._session
        )
        self.publication_manifest_exclusions = SqlAlchemyPublicationManifestExclusionRepository(
            self._session
        )
        self.edition_releases = SqlAlchemyEditionReleaseRepository(self._session)
        self._committed = False
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        session = self._require_session()
        try:
            if exc_type is not None or not self._committed:
                await session.rollback()
        finally:
            await session.close()
            self._session = None

    async def commit(self) -> None:
        await self._require_session().commit()
        self._committed = True

    async def rollback(self) -> None:
        await self._require_session().rollback()
        self._committed = False

    def _require_session(self) -> AsyncSession:
        if self._session is None:
            raise RuntimeError("Unit of Work must be entered before use")
        return self._session
